"""Text to speech: off until an enabled, complete row passed its Test (a save
clears that); replies are cleaned for listening before they are sent; only
audio comes back. HTTP is faked with httpx.MockTransport."""
import asyncio
import json

import httpx
import pytest

from app import db, site_services, tts


@pytest.fixture
def server(monkeypatch):
    """The speech server: records each request, answers with state['reply']."""
    seen = []
    state = {"reply": lambda request: httpx.Response(200, content=b"ID3fake", headers={"content-type": "audio/mpeg"})}

    def handle(request):
        seen.append(request)
        return state["reply"](request)

    monkeypatch.setattr(tts, "_client", lambda cfg, timeout: httpx.AsyncClient(transport=httpx.MockTransport(handle)))
    return seen, state


def test_replies_are_cleaned_for_listening():
    said = tts.spoken(
        "## Done\n\nI changed `app/web/speech.py` and **reran** it, see [the docs](https://docs.example.com/x?y=1).\n\n"
        "```python\nprint('x' * 80)\n```\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n"
        "Commit 8d60873d4be1 is in /root/worktrees/fix-thing, token ghp_AbC123dEf456GhI789jKl012MnO345.\n"
    )
    assert said.startswith("Done\nI changed speech.py and reran it, see the docs.")
    assert "Code block omitted." in said and "Table omitted." in said
    for gone in ("print", "|", "https", "8d60873d4be1", "/root", "ghp_", "**", "##"):
        assert gone not in said, gone
    assert "fix-thing" in said
    assert len(tts.spoken("word " * 5000)) <= tts.MAX_CHARS


def test_read_aloud_is_off_until_a_test_passes_and_a_save_clears_it(fresh_db, server):
    assert tts.available() is False
    tts.save(base_url="https://tts.test/v1", model="kokoro", voice="af_heart", api_key="", verify=True, enabled=True)
    assert tts.available() is False  # not tested
    result = asyncio.run(tts.probe())
    assert result["ok"] is True and tts.available() is True
    tts.save(base_url="https://tts.test/v1", model="kokoro", voice="af_bella", api_key="", verify=True, enabled=True)
    assert tts.available() is False  # saved again: the Test vouches for the old settings only
    site_services.mark_tested(tts.TYPE, True)
    tts.save(base_url="https://tts.test/v1", model="kokoro", voice="af_bella", api_key="", verify=True, enabled=False)
    site_services.mark_tested(tts.TYPE, True)
    assert tts.available() is False  # switched off by the admin
    assert db.fetchone("SELECT COUNT(*) AS n FROM sources WHERE type='tts'")["n"] == 1


def test_a_failing_test_keeps_it_off(fresh_db, server):
    _, state = server
    tts.save(base_url="https://tts.test/v1", model="kokoro", voice="", api_key="", verify=True, enabled=True)
    state["reply"] = lambda request: httpx.Response(200, json={"not": "audio"})
    assert asyncio.run(tts.probe())["ok"] is False and tts.available() is False


def test_speak_sends_the_cleaned_text_with_voice_and_key(fresh_db, server):
    seen, state = server
    tts.save(base_url="https://tts.test:8000", model="kokoro", voice="af_heart", api_key="sk-tts-secret", verify=False, enabled=True)
    site_services.mark_tested(tts.TYPE, True)
    audio, kind = asyncio.run(tts.synthesize("Run `scripts/test.sh` now."))
    assert (audio, kind) == (b"ID3fake", "audio/mpeg")
    [request] = seen
    assert str(request.url) == "https://tts.test:8000/v1/audio/speech"
    assert request.headers["authorization"] == "Bearer sk-tts-secret"
    body = json.loads(request.content)
    assert body == {"model": "kokoro", "voice": "af_heart", "input": "Run test.sh now.", "response_format": "mp3"}
    state["reply"] = lambda request: httpx.Response(503)
    with pytest.raises(tts.SpeechError, match="503"):
        asyncio.run(tts.synthesize("hello"))


def test_text_built_to_stall_the_cleanup_is_read_at_once():
    from tests.core.helpers import quick

    for unit in ("-a", "a-", "[", "![", "*a ", "<a ", "\n", "<details>", "\r", "\xa0"):
        quick(tts.spoken, unit * (200_000 // len(unit)))
    assert tts.spoken("see [the *docs*](https://x.test/a), in `src/app/main.py`\n> [!NOTE]\n> **done** <b>now</b>") == \
        "see the docs, in main.py\ndone now"


def test_a_reply_that_never_ends_is_cut_by_size_and_by_time(fresh_db, server, monkeypatch):
    _, state = server
    tts.save(base_url="https://tts.test", model="kokoro", voice="", api_key="", verify=True, enabled=True)
    site_services.mark_tested(tts.TYPE, True)
    chunks = 0

    async def endless():
        nonlocal chunks
        while True:
            chunks += 1
            yield b"x" * 100

    async def stalled():
        yield b"x"
        await asyncio.Event().wait()

    def reply(stream):
        state["reply"] = lambda request: httpx.Response(200, content=stream(), headers={"content-type": "audio/mpeg"})

    reply(endless)
    monkeypatch.setattr(tts, "REPLY_BYTES", 1000)
    with pytest.raises(httpx.HTTPError, match="reply is over"):
        asyncio.run(tts.synthesize("hello"))
    assert chunks == 11
    reply(stalled)
    monkeypatch.setattr(tts, "REPLY_SECONDS", 0.05)
    with pytest.raises(httpx.ReadTimeout, match="no complete reply"):
        asyncio.run(tts.synthesize("hello"))


def test_each_user_hears_the_voice_they_picked_while_the_server_has_it(fresh_db, server):
    seen, state = server
    tts._voices.clear()
    listed = [{"name": "bf_emma", "language": "en-gb", "gender": "female", "id": "bf_emma"}, {"name": "am_adam", "language": "en-us", "gender": "male"},
              {"name": "af_heart", "language": "en-us", "gender": "female"}, "Easton", 7, {"name": ""}]
    state["reply"] = lambda request: (httpx.Response(200, json={"voices": listed}) if request.method == "GET" else
                                      httpx.Response(200, content=b"ID3", headers={"content-type": "audio/mpeg"}))
    tts.save(base_url="https://tts.test/v1", model="kokoro", voice="af_heart", api_key="", verify=True, enabled=True)
    site_services.mark_tested(tts.TYPE, True)
    uid, other = (db.fetchone("SELECT id FROM users WHERE email=?", (_user(e),))["id"] for e in ("a@voice.test", "b@voice.test"))

    def spoken_in(user_id):
        asyncio.run(tts.synthesize("Hello.", user_id=user_id))
        return json.loads(seen[-1].content)["voice"]

    found = asyncio.run(tts.voices())
    assert [(v["name"], v["group"]) for v in found] == [("Heart", "English (US)"), ("Adam", "English (US)"), ("Emma", "English (UK)"), ("Easton", "")]
    assert asyncio.run(tts.pick(uid, "nobody")) is None and spoken_in(uid) == "af_heart"
    assert asyncio.run(tts.pick(uid, "bf_emma"))["name"] == "Emma"
    assert (spoken_in(uid), spoken_in(other)) == ("bf_emma", "af_heart")
    del listed[0]  # another server, or model: a voice it lacks would fail every reply
    tts._voices.clear()
    assert spoken_in(uid) == "af_heart"


def _user(email):
    db.execute("INSERT INTO users (email, password_hash, created_at) VALUES (?,?,?)", (email, "x", "2026-01-01"))
    return email
