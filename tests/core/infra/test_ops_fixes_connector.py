"""A checkout can change while the previous process still serves connectors."""
import asyncio
import hashlib
import json
import os
import threading

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from app import agent_http


def test_only_matching_builds_are_advertised_and_downloadable(tmp_path, monkeypatch):
    version = agent_http.agent_version()
    release = tmp_path / agent_http.DIST.relative_to(agent_http.ROOT)
    release.mkdir(parents=True)
    version_file = tmp_path / "agent" / "VERSION"
    version_file.write_text("99.0.0\n")  # git pull, no restart yet
    monkeypatch.setattr(agent_http, "VERSION_FILE", version_file)
    monkeypatch.setattr(agent_http, "DIST", release)
    stale, current = "fuse-agent-linux-arm64", "fuse-agent-linux-amd64"
    flat = tmp_path / "agent" / "dist"
    (flat / stale).write_bytes(b"unversioned")
    (flat / "0.1.0").mkdir()
    (flat / "0.1.0" / stale).write_bytes(b"old build")
    (release / current).write_bytes(b"current build")
    app = FastAPI()
    app.include_router(agent_http.router)
    with TestClient(app) as client:
        payload = client.get("/agent/v1/manifest").json()
        assert payload["version"] == version
        assert set(payload["binaries"]) == {"linux-amd64"}
        assert client.get(f"/agent/dist/{stale}").status_code == 404
        assert client.get(f"/agent/dist/{stale}.sha256").status_code == 404
        assert client.get(f"/agent/dist/{current}").content == b"current build"


def test_manifest_and_checksum_share_one_cold_read_off_the_event_loop(tmp_path, monkeypatch):
    name = "fuse-agent-linux-amd64"
    (tmp_path / name).write_bytes(b"build")
    loop_thread = threading.get_ident()
    stats, opens = [], []
    both = threading.Barrier(2, timeout=5)

    class Dist(type(tmp_path)):
        def stat(self, **kwargs):
            assert threading.get_ident() != loop_thread
            if self.name == name:
                stats.append(self.name)
                both.wait()
            return super().stat(**kwargs)

        def open(self, *args, **kwargs):
            assert threading.get_ident() != loop_thread
            opens.append(self.name)
            return super().open(*args, **kwargs)

    monkeypatch.setattr(agent_http, "DIST", Dist(tmp_path))

    async def body():
        request = Request({"type": "http", "client": ("192.0.2.1", 1)})
        return await asyncio.gather(agent_http.manifest(request), agent_http.dist_file(name + ".sha256", request))

    manifest, checksum = asyncio.run(body())
    binary = json.loads(manifest.body)["binaries"]["linux-amd64"]
    digest = hashlib.sha256(b"build").hexdigest()
    assert binary["size"] == 5 and binary["sha256"] == digest
    assert checksum.body.decode() == f"{digest}  {name}\n"
    assert stats == [name, name] and opens == [name]


def test_replacing_a_binary_with_same_size_and_mtime_invalidates_checksum(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_http, "DIST", tmp_path)
    binary = tmp_path / "fuse-agent-linux-arm64"
    binary.write_bytes(b"old")
    assert agent_http.manifest_payload()["binaries"]["linux-arm64"]["sha256"] == hashlib.sha256(b"old").hexdigest()
    replacement = tmp_path / "new"
    replacement.write_bytes(b"new")
    os.utime(replacement, ns=(binary.stat().st_mtime_ns,) * 2)
    replacement.replace(binary)
    assert agent_http.manifest_payload()["binaries"]["linux-arm64"]["sha256"] == hashlib.sha256(b"new").hexdigest()
