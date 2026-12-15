"""A checkout can change while the previous process still serves connectors."""
from fastapi import FastAPI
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
