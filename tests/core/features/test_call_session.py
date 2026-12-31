"""Call mode: turn detection, the conversation's rules (talked over, noises,
handoffs, pause, hang up) and the /chat/call socket. The model, the handoff,
the chat snapshot and both speech servers are fakes."""
import asyncio
import json
import math
from array import array
from types import SimpleNamespace

import pytest
from starlette.websockets import WebSocketDisconnect

from app import call_session, chats, speech, tts
from app.web import call as routes
from tests.core.auth._support import sign_in, web_client
from tests.core.helpers import quick_user, wait_until_async

ORIGIN = {"origin": "https://testserver"}
SOCKET = "wss://testserver/chat/call"


def tone(ms, level=0.2):
    return array("h", (int(32767 * level * math.sin(i / 5)) for i in range(16 * ms))).tobytes()


def hush(ms):
    return bytes(32 * ms)


def talk(ms):
    """Speech without a pause: loud, with the dips between words."""
    return b"".join(tone(200) + tone(100, 0.005) for _ in range(ms // 300))


@pytest.fixture
def world(monkeypatch):
    """What the call reaches: scripted words, answers, handoffs and chat state."""
    w = SimpleNamespace(warmed=0, words=[], script=[], delivered=[], asked=[], spoken=[], out={"thread_id": "T1", "status": "queued"},
                        now={"pk": 1, "thread_id": "T1", "root_id": "r1", "waiting": False, "model": "m", "context": {}})

    async def transcribe(audio, cfg=None):
        if audio == speech.silence_wav():
            w.warmed += 1
            return ""
        return w.words.pop(0)

    async def synthesize(text, cfg=None, user_id=None):
        if text != "Ready.":
            w.spoken.append(text)
        return b"mp3:" + text.encode(), "audio/mpeg"

    async def respond(user, model, context, history, text, *, report=False):
        w.asked.append(("REPORT" if report else text, [dict(m) for m in history]))
        for step in w.script.pop(0):
            if isinstance(step, asyncio.Event):
                await step.wait()
            elif isinstance(step, Exception):
                raise step
            else:
                yield step

    async def deliver(user_id, snapshot, settings, mode, text, delivery_id):
        w.delivered.append((mode, text, delivery_id, snapshot["root_id"], settings))
        if isinstance(w.out, Exception):
            raise w.out
        return w.out

    monkeypatch.setattr(call_session, "backends", lambda: ({"base_url": "x"}, {"base_url": "x"}))
    monkeypatch.setattr(speech, "transcribe", transcribe)
    monkeypatch.setattr(tts, "synthesize", synthesize)
    monkeypatch.setattr(call_session.call_brain, "respond", respond)
    monkeypatch.setattr(call_session.call_brain, "safe_text", lambda uid, text: text)
    monkeypatch.setattr(call_session.call_delivery, "deliver", deliver)
    monkeypatch.setattr(call_session.call_context, "snapshot", lambda uid, thread, binding: dict(w.now))
    return w


class Client:
    def __init__(self, **start):
        self.got = []
        self.memory = call_session.Memory(start.get("thread_id", "T1"), {"kind": "chat", "host_id": None, "project_id": None})
        self.call = call_session.Call({"id": 1}, {"thread_id": "T1", "model": "m", **start}, self.memory, self.send)

    async def send(self, message, audio=None):
        self.got.append(message)

    def of(self, kind):
        return [m for m in self.got if m["type"] == kind]

    async def say(self, words, world, ms=600):
        world.words.append(words)
        await self.call.audio(tone(ms))
        await self.call.audio(hush(call_session.SOFT_PAUSE_MS + 40))

    async def hear(self, count):
        """Wait for `count` audio messages in all, and play them."""
        await wait_until_async(lambda: len(self.of("audio")) >= count)
        for message in self.of("audio"):
            await self.call.control({"type": "heard", "id": message["id"]})

    async def idle(self):
        await wait_until_async(lambda: self.call.reply is None)


def run(body):
    async def main():
        client = Client()
        await client.call.open()
        try:
            await body(client)
        finally:
            await client.call.close()
    asyncio.run(main())


def test_the_ear_finds_utterances_and_ignores_clicks_and_echo():
    ear = call_session.Ear()
    assert ear.push(hush(1000) + tone(60) + hush(1000)) == []
    assert ear.push(tone(400)) == ["start"]
    assert ear.push(hush(300) + tone(100)) == []
    assert ear.push(hush(500)) == ["pause"]
    assert ear.push(tone(100)) == ["resume"]
    assert ear.push(hush(1400)) == ["pause", "end"]
    assert len(ear.audio()) >= 32 * 2000
    ear.reset()
    assert ear.push(talk(25_200))[0] == "start" and len(ear.take()) == 32 * 25_200
    # What echo cancelling leaves of the companion's own voice is not the caller.
    quiet = call_session.Ear()
    assert quiet.push(tone(600, 0.02), over_playback=True) == []
    assert quiet.push(tone(600, 0.2), over_playback=True) == ["start"]


def test_steady_noise_neither_hides_a_pause_nor_counts_as_speech():
    ear = call_session.Ear()
    ear.push(tone(3000, 0.04))  # a car, from the start of the call
    ear.reset()
    assert ear.push(tone(3000, 0.04)) == []
    assert ear.push(talk(900)) == ["start"]
    assert ear.push(tone(600, 0.04)) == ["pause"]


def test_a_discussion_is_answered_aloud_and_hands_nothing_over(world):
    async def body(c):
        world.script += [[("say", "Yes."), ("say", "Redis fits.")], [("say", "About a day.")]]
        await c.say("Would Redis help?", world)
        await c.hear(2)
        await c.idle()
        assert [m["text"] for m in c.of("caption")] == ["Would Redis help?", "Yes.", "Redis fits."]
        assert [m["state"] for m in c.of("state")][:2] == ["listening", "thinking"]
        await c.say("How long would it take?", world)
        await c.hear(3)
        assert world.asked[1][1] == [{"role": "user", "content": "Would Redis help?"},
                                     {"role": "assistant", "content": "Yes. Redis fits.", "handoff": None, "cut": False}]
        assert world.delivered == []
    run(body)


def test_talking_over_a_reply_stops_it_and_keeps_only_what_was_heard(world):
    async def body(c):
        world.script += [[("say", "One."), ("say", "Two."), ("say", "Three.")], [("say", "Sure.")]]
        await c.say("Explain it.", world)
        await wait_until_async(lambda: len(c.of("audio")) == 3)
        await c.call.control({"type": "heard", "id": c.of("audio")[0]["id"]})
        await c.call.audio(tone(600))
        assert c.of("interrupt")
        world.words.append("Shorter please.")
        await c.call.audio(hush(600))
        await wait_until_async(lambda: len(world.asked) == 2)
        assert world.asked[1] == ("Shorter please.", [{"role": "user", "content": "Explain it."},
                                                      {"role": "assistant", "content": "One.", "handoff": None, "cut": False}])
    run(body)


@pytest.mark.parametrize("noise", ["", "Mm-hmm."])
def test_a_noise_over_a_reply_resumes_it(world, noise):
    async def body(c):
        world.script += [[("say", "One."), ("say", "Two.")]]
        await c.say("Explain it.", world)
        await wait_until_async(lambda: len(c.of("audio")) == 2)
        await c.call.control({"type": "heard", "id": c.of("audio")[0]["id"]})
        await c.say(noise, world)
        await wait_until_async(lambda: len(c.of("audio")) == 3)
        assert c.of("audio")[2]["id"] > c.of("audio")[1]["id"]
        await c.hear(3)
        await c.idle()
        assert c.memory.history[-1]["content"] == "One. Two." and len(world.asked) == 1
    run(body)


def test_more_words_before_the_answer_join_the_same_question(world):
    async def body(c):
        world.script += [[asyncio.Event()], [("say", "Done.")]]
        await c.say("Add a login page.", world)
        await wait_until_async(lambda: world.asked)
        await c.say("With Google sign-in.", world)
        await wait_until_async(lambda: len(world.asked) == 2)
        assert world.asked[1][0] == "Add a login page. With Google sign-in."
    run(body)


def test_an_unfinished_sentence_waits_for_its_end(world):
    async def body(c):
        world.script += [[("say", "Okay.")]]
        await c.say("I want a page and", world)
        await wait_until_async(lambda: not world.words)
        world.words.append("I want a page and a form.")
        await c.call.audio(tone(300))
        await c.call.audio(hush(600))
        await wait_until_async(lambda: world.asked)
        assert [a[0] for a in world.asked] == ["I want a page and a form."]
    run(body)


def test_an_instruction_is_handed_over_once_with_its_receipt(world):
    async def body(c):
        world.script += [[("queue", "Add OAuth.")]]
        await c.say("Tell it to add OAuth.", world)
        await c.hear(1)
        await c.idle()
        [(mode, text, delivery_id, root, chosen)] = world.delivered
        assert (mode, text, root) == ("queue", "Add OAuth.", "r1") and delivery_id.startswith("call-")
        assert chosen["tools"] is None and chosen["kind"] == "chat"
        assert world.spoken == [call_session.RECEIPTS["queued"]]
        assert c.of("notice") == [{"type": "notice"}]
        assert c.memory.history[-1]["handoff"] == {"when": "queue", "instruction": "Add OAuth.", "result": call_session.RECEIPTS["queued"]}
    run(body)


def test_words_during_a_handoff_never_lose_or_repeat_it(world, monkeypatch):
    async def body(c):
        gate = asyncio.Event()

        async def slow(user_id, snapshot, settings, mode, text, delivery_id):
            world.delivered.append(text)
            await gate.wait()
            return {"thread_id": "T9", "status": "sent"}

        monkeypatch.setattr(call_session.call_delivery, "deliver", slow)
        world.script += [[("queue", "Build it.")], [("say", "Yes.")]]
        await c.say("Go ahead and build it.", world)
        await wait_until_async(lambda: world.delivered)
        await c.say("Is it started?", world)
        await asyncio.sleep(0)
        gate.set()
        await wait_until_async(lambda: len(world.asked) == 2)
        assert world.delivered == ["Build it."]
        assert world.asked[1][0] == "Is it started?" and world.asked[1][1][-1]["handoff"]["instruction"] == "Build it."
        assert c.of("bound") == [{"type": "bound", "thread_id": "T9"}] and c.memory.thread_id == "T9"
    run(body)


def test_a_refused_handoff_is_never_called_done(world):
    async def body(c):
        world.out = chats.ChatValidationError("That task has ended.", 409)
        world.script += [[("steer", "Use SQLite.")]]
        await c.say("Change it to SQLite.", world)
        await c.hear(1)
        assert len(world.delivered) == 1 and "couldn't send" in world.spoken[0]
        assert c.of("notice")[0]["text"] == "Not sent: That task has ended."
    run(body)


def test_a_failed_model_says_so_and_the_call_goes_on(world):
    async def body(c):
        world.script += [[RuntimeError("secret detail")], [("say", "Hi.")]]
        await c.say("Hello.", world)
        await c.hear(1)
        await c.idle()
        assert "didn't answer" in world.spoken[0] and "secret" not in json.dumps(c.got)
        await c.say("Hello again.", world)
        await c.hear(2)
        assert world.spoken[1] == "Hi."
    run(body)


def test_pause_stops_listening_and_speaking_until_resume(world):
    async def body(c):
        world.script += [[("say", "One.")], [("say", "Back.")]]
        await c.say("Explain it.", world)
        await wait_until_async(lambda: c.of("audio"))
        await c.call.control({"type": "pause"})
        assert c.of("interrupt") and c.of("state")[-1]["state"] == "paused" and c.call.reply is None
        await c.call.audio(tone(600) + hush(1500))
        assert c.call.ear.audio() == b"" and not c.call.ended.is_set()
        await c.call.control({"type": "resume"})
        await c.say("Still there?", world)
        await c.hear(2)
        assert world.spoken[-1] == "Back."
    run(body)


def test_a_long_reply_is_sent_a_few_phrases_at_a_time(world):
    async def body(c):
        world.script += [[("say", f"Number {n}.") for n in range(40)]]
        await c.say("Count to forty.", world)
        await wait_until_async(lambda: len(world.spoken) == 40)
        assert len(c.of("audio")) == call_session.AHEAD_PHRASES
        for n in range(40):
            await wait_until_async(lambda: len(c.of("audio")) > n)
            await c.call.control({"type": "heard", "id": c.of("audio")[n]["id"]})
        await c.idle()
        assert len(c.of("audio")) == 40
    run(body)


def test_speaking_over_an_unfinished_answer_keeps_the_request_open(world):
    async def body(c):
        world.script += [[("say", "Sure."), asyncio.Event()], [("say", "Yes.")]]
        await c.say("Tell it to add tests.", world)
        await c.hear(1)
        await c.say("Great, thanks.", world)
        await wait_until_async(lambda: len(world.asked) == 2)
        assert world.asked[1][1][-1]["cut"] is True and world.asked[1][1][0]["content"] == "Tell it to add tests."
    run(body)


def test_a_dead_voice_turns_captions_on_before_the_words(world, monkeypatch):
    async def broken(text, cfg=None, user_id=None):
        raise tts.SpeechError("down")

    async def body(c):
        monkeypatch.setattr(tts, "synthesize", broken)
        world.script += [[("say", "One."), ("say", "Two.")]]
        await c.say("Explain it.", world)
        await wait_until_async(lambda: world.asked)
        await c.idle()
        shown = [m for m in c.got if m["type"] in ("notice", "caption")][1:]
        assert shown[0]["captions"] is True and [m["text"] for m in shown[1:]] == ["One.", "Two."]
    run(body)


def test_pausing_during_a_handoff_answers_nothing_more_and_remembers_it(world, monkeypatch):
    async def body(c):
        gate = asyncio.Event()

        async def slow(*args):
            world.delivered.append(args)
            await gate.wait()
            return {"thread_id": "T1", "status": "queued"}

        monkeypatch.setattr(call_session.call_delivery, "deliver", slow)
        world.script += [[("queue", "Build it.")]]
        await c.say("Go ahead and build it.", world)
        await wait_until_async(lambda: world.delivered)
        await c.say("And another thing.", world)
        await wait_until_async(lambda: not world.words and c.call.reply is None)
        await asyncio.wait_for(c.call.control({"type": "pause"}), 5)  # at once, not after the handoff
        assert c.of("state")[-1]["state"] == "paused"
        gate.set()
        await wait_until_async(lambda: c.memory.history)
        assert c.memory.history[-1]["handoff"]["instruction"] == "Build it." and len(world.asked) == 1
    run(body)


def test_a_chat_made_from_the_calls_blank_one_becomes_its_chat(world):
    async def body():
        c = Client(thread_id=None)
        await c.call.open()
        await c.call.control({"type": "bind", "thread_id": "T7"})
        await c.call.control({"type": "bind", "thread_id": "T8"})
        assert c.memory.thread_id == "T7"
        await c.call.close()
    asyncio.run(body())


def test_a_chat_typed_into_being_while_the_model_thinks_gets_the_instruction(world, monkeypatch):
    async def body():
        blank = {**world.now, "pk": None, "thread_id": None, "root_id": None}
        monkeypatch.setattr(call_session.call_context, "snapshot", lambda uid, thread, binding: dict(world.now if thread else blank))
        gate = asyncio.Event()
        world.script += [[gate, ("queue", "Add tests.")]]
        c = Client(thread_id=None)
        await c.call.open()
        await c.say("Tell it to add tests.", world)
        await wait_until_async(lambda: world.asked)
        await c.call.control({"type": "bind", "thread_id": "T1"})
        gate.set()
        await wait_until_async(lambda: world.delivered)
        assert world.delivered[0][3] == "r1"  # the chat's own run, not a second chat
        await c.call.close()
    asyncio.run(body())


def test_sound_that_never_pauses_is_answered_in_the_end(world):
    async def body(c):
        world.words += ["one", "two", "three"]
        world.script += [[("say", "Okay.")]]
        for _ in range(26):
            await c.call.audio(talk(3000))
        await wait_until_async(lambda: world.asked)
        assert world.asked[0][0] == "one two three"
    run(body)


def test_idle_speech_models_are_woken_before_they_are_needed(world, monkeypatch):
    async def body(c):
        await wait_until_async(lambda: world.warmed == 1)  # as the call opens
        await c.call.control({"type": "pause"})
        await c.call.control({"type": "resume"})
        assert world.warmed == 1  # used just now
        c.call._speech_used -= call_session.WARM_SECONDS
        await c.call.audio(tone(600))
        await wait_until_async(lambda: world.warmed == 2)  # as the caller starts to speak
    run(body)


def test_hang_up_by_voice_ends_the_call_without_asking_the_model(world):
    async def body(c):
        await c.say("Okay hang up.", world)
        await asyncio.wait_for(c.call.ended.wait(), 5)
        assert world.asked == []
    run(body)


def test_the_agents_result_is_told_once_when_it_finishes(world, monkeypatch):
    monkeypatch.setattr(call_session, "WATCH_SECONDS", 0.001)

    async def body(c):
        world.script += [[("say", "Forty gigs free.")]]
        watching = asyncio.create_task(c.call.watch())
        world.now["root_id"] = None
        await c.hear(1)
        await c.idle()
        for _ in range(20):
            await asyncio.sleep(0.001)
        watching.cancel()
        assert world.spoken == ["Forty gigs free."] and [a[0] for a in world.asked] == ["REPORT"]
        assert c.memory.history[-1]["content"] == "Forty gigs free."
    run(body)


def test_work_handed_over_and_done_between_two_looks_is_still_told(world, monkeypatch):
    monkeypatch.setattr(call_session, "WATCH_SECONDS", 0.001)

    async def body(c):
        world.now["root_id"] = None
        c.call._working = False
        world.out = {"thread_id": "T1", "status": "sent"}
        world.script += [[("queue", "Check the disks.")], [RuntimeError("down")]]
        await c.say("How much disk is free?", world)
        await c.hear(1)
        await c.idle()
        watching = asyncio.create_task(c.call.watch())
        await c.hear(2)
        await c.idle()
        watching.cancel()
        assert world.spoken == [call_session.RECEIPTS["sent"], "The agent is done."]
    run(body)


@pytest.mark.parametrize("text,voiced,asked,noise", [
    ("", 900, False, True), ("...", 900, False, True), ("Um.", 900, False, True), ("Uh, um...", 900, True, True), ("Hmm.", 900, True, True),
    ("F.", 900, False, True), ("a b", 900, False, True), ("Yeah.", 160, False, True), ("Mm-hmm.", 900, False, True),
    ("Mm-hmm.", 900, True, False), ("B.", 900, True, False), ("Yeah.", 160, True, False),  # an answer to a question
    ("Ok.", 400, False, False), ("No.", 400, False, False), ("Hi", 400, False, False), ("Stop.", 300, False, False),
    ("Um, what is it doing?", 900, False, False), ("Use C.", 400, False, False), ("是", 400, False, False),
])
def test_stray_sounds_are_not_taken_for_words(text, voiced, asked, noise):
    assert call_session.is_noise(text, voiced, asked) is noise


def test_a_stray_sound_while_listening_reaches_nobody(world):
    async def body(c):
        for sound in ("Um.", "F."):
            await c.say(sound, world)
            await c.call.audio(hush(1000))  # "um" may go on
            await wait_until_async(lambda: not world.words and c.of("state")[-1]["state"] == "listening" and not c.call._listening)
        assert world.asked == [] and c.of("caption") == []
    run(body)


def test_calls_need_the_flag_and_speech_on_a_private_address(fresh_db, monkeypatch):
    from app import site_services

    monkeypatch.setattr(call_session.settings, "call_enabled", True)

    def setup(stt, voice):
        call_session._hosted.clear()
        speech.save(base_url=stt, model="parakeet", api_key="", verify=True, enabled=True)
        tts.save(base_url=voice, model="kokoro", voice="", api_key="", verify=True, enabled=True)
        site_services.mark_tested(tts.TYPE, True)

    setup("https://10.0.0.9:8000/v1", "http://127.0.0.1:8000")
    assert call_session.available() is True
    assert speech.available() is False  # dictation keeps its own switch
    setup("https://10.0.0.9:8000/v1", "https://8.8.8.8/v1")
    assert call_session.available() is False
    setup("https://10.0.0.9:8000/v1", "http://127.0.0.1:8000")
    monkeypatch.setattr(call_session.settings, "call_enabled", False)
    assert call_session.available() is False


# --- the socket -----------------------------------------------------------

@pytest.fixture
def web(world, monkeypatch):
    monkeypatch.setattr(call_session, "available", lambda: True)
    monkeypatch.setattr(routes, "_closing", False)
    call_session._kept.clear()
    with web_client() as client:
        yield client


def _refused(web, headers=ORIGIN, first=None) -> int:
    with pytest.raises(WebSocketDisconnect) as closed:
        with web.websocket_connect(SOCKET, headers=headers) as ws:
            if first is not None:
                ws.send_text(first)
            while True:
                ws.receive_json()
    return closed.value.code


def test_the_socket_refuses_strangers_other_origins_and_bad_starts(fresh_db, web, monkeypatch):
    sign_in(web, quick_user())
    assert _refused(web, {"origin": "https://evil.test"}) == 4403
    for bad in ("nope", "[]", '{"type":"pause"}', '{"type":"start","thread_id":7}'):
        assert _refused(web, first=bad) == 4400
    monkeypatch.setattr(call_session, "available", lambda: False)
    assert _refused(web) == 4404
    web.cookies.clear()
    assert _refused(web) == 4401
    assert routes._live == {}


def _start(ws, **fields):
    ws.send_json({"type": "start", "thread_id": None, "call_id": "c1", **fields})
    return ws.receive_json(), ws.receive_json()


def test_a_dropped_call_comes_back_to_its_conversation_and_an_ended_one_does_not(fresh_db, web):
    uid = quick_user()
    sign_in(web, uid)
    with web.websocket_connect(SOCKET, headers=ORIGIN) as ws:
        assert _start(ws) == ({"type": "ready"}, {"type": "state", "state": "listening"})
        memory = routes._live[uid].memory
        memory.thread_id = "T5"
        memory.add("hi", "hello")
    with web.websocket_connect(SOCKET, headers=ORIGIN) as ws:
        assert _start(ws, paused=True)[1] == {"type": "bound", "thread_id": "T5"}
        assert ws.receive_json() == {"type": "state", "state": "paused"}
        assert routes._live[uid].memory is memory
        ws.send_json({"type": "end"})
        assert ws.receive_json() == {"type": "ended"}
    with web.websocket_connect(SOCKET, headers=ORIGIN) as ws:
        assert _start(ws)[1]["type"] == "state"
        assert routes._live[uid].memory.history == []
    with web.websocket_connect(SOCKET, headers=ORIGIN) as ws:
        _start(ws, thread_id="T6")  # the page made its chat while the line was down
        assert routes._live[uid].memory.thread_id == "T6"


def test_the_newest_window_takes_the_call_and_logout_ends_it(fresh_db, web):
    sign_in(web, quick_user())
    with web.websocket_connect(SOCKET, headers=ORIGIN) as first:
        _start(first)
        with web.websocket_connect(SOCKET, headers=ORIGIN) as second:
            _start(second, call_id="c2")
            assert first.receive_json()["text"] == "This call moved to another window."
            with pytest.raises(WebSocketDisconnect) as closed:
                first.receive_json()
            assert closed.value.code == 4409
            web.post("/logout", follow_redirects=False)
            with pytest.raises(WebSocketDisconnect) as closed:
                second.receive_json()
            assert closed.value.code == 4401


def test_a_picked_voice_introduces_itself_but_never_over_a_reply(world):
    async def body(c):
        await c.call.sample("Bella")
        await wait_until_async(lambda: c.of("audio"))
        await c.call.sample("Emma")  # trying the next one before the first has finished
        await wait_until_async(lambda: world.spoken[-1] == "Hi, this is Emma.")
        assert c.of("interrupt")
        await c.hear(2)
        await c.idle()
        assert c.memory.history == [] and c.memory.carry == ""
        hold = asyncio.Event()
        world.script.append([hold, ("say", "Sure.")])
        await c.say("What is it doing?", world)
        await wait_until_async(lambda: world.asked)
        await c.call.sample("Kore")
        hold.set()
        await wait_until_async(lambda: world.spoken[-1] == "Sure.")
        assert "Hi, this is Kore." not in world.spoken
    run(body)
