"""Probe results belong only to the settings and credential tested."""
import asyncio

import httpx
import pytest

from app import db, jev, site_services, speech, tts
from app.crypto import encrypt


@pytest.mark.parametrize("change", ["url", "resave", "key"])
def test_a_passing_probe_cannot_enable_a_different_service(fresh_db, monkeypatch, change):
    original = dict(base_url="https://old.test", model="m", voice="v", verify=True, enabled=True)
    tts.save(**original, api_key="first")

    async def speak(cfg, key, text):
        assert key == "first" and cfg["base_url"] == original["base_url"]
        if change == "key":
            db.execute("UPDATE credentials SET secret=? WHERE source_id=?", (encrypt("next"), tts.ensure_source()))
        else:
            replacement = dict(original, base_url="https://new.test") if change == "url" else original
            tts.save(**replacement, api_key="")
        return b"audio", "audio/mpeg"

    monkeypatch.setattr(tts, "_post", speak)
    result = asyncio.run(tts.probe())
    assert not result["ok"] and "changed" in result["error"]
    assert not tts.available()
    if change == "url":
        assert tts.admin_view()["cfg"]["base_url"] == "https://new.test"


def test_a_failed_judge_probe_cannot_disable_a_newer_tested_key(fresh_db, monkeypatch):
    settings = dict(base_url="https://judge.test", model="m", verify=True, enabled=True)
    jev.save(**settings, api_key="first")
    seen = []

    async def judge(cfg, state, timeout):
        if not seen:
            jev.save(**settings, api_key="next")
            assert site_services.mark_tested(jev.TYPE, True)
        seen.append(cfg["key"])
        return {"dangerous": 0.9}

    monkeypatch.setattr(jev, "_ask_local", judge)
    assert not asyncio.run(jev.probe())["ok"]
    assert seen == ["first"] * 3
    assert jev.local_config()["key"] == "next"


def test_speech_uses_one_snapshot_and_reports_a_stale_probe(fresh_db, monkeypatch):
    settings = dict(base_url="https://speech.test", model="m", verify=True, enabled=True)
    speech.save(**settings, api_key="first")
    seen = []

    def handle(request):
        seen.append((request.url.host, request.headers["authorization"]))
        if request.method == "GET":
            speech.save(**dict(settings, base_url="https://new.test"), api_key="next")
            return httpx.Response(200, json={"data": [{"id": "m"}]})
        return httpx.Response(200, json={"text": ""})

    monkeypatch.setattr(speech, "_client", lambda cfg, timeout: httpx.AsyncClient(transport=httpx.MockTransport(handle)))
    result = asyncio.run(speech.probe())
    assert not result["ok"] and "changed" in result["error"]
    assert seen == [("speech.test", "Bearer first")] * 2
