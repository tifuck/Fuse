"""Generation-loop guards: repeated identical calls halt the tools, a run of
failing calls drops them, a tool call cut off by the output limit is
re-asked a bounded number of times, a model that ignores tool_choice=none
gets one more text-only round, and empty replies are retried a bounded
number of times."""
from contextlib import contextmanager
from unittest.mock import patch

from app import chat_runs, chat_runtime, chat_store, chats
from app.chat_output import Output
from tests.core.helpers import fake_provider, frame, quick_user, run_async, run_turn, text_frames, tool_call_frames, wait_run

from ._support import fake_tools, provider_messages, split_frames, status_provider, tool_thread


def _raw_call_frames(call_id, name, arguments):
    """A tool-call round whose arguments string is sent exactly as given."""
    delta = {"index": 0, "id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}
    return [
        frame({"choices": [{"index": 0, "delta": {"tool_calls": [delta]}}]}),
        frame({"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]}),
        b"data: [DONE]\n\n",
    ]


@contextmanager
def _notices():
    """Every run notice the worker received, in order (the stored reply keeps
    only the trailing ones: later output supersedes them)."""
    seen = []
    real = Output.apply

    def apply(self, obj):
        fuse = obj.get("fuse") if isinstance(obj, dict) else None
        if isinstance(fuse, dict) and fuse.get("event") == "notice":
            seen.append(fuse.get("message"))
        return real(self, obj)

    with patch.object(Output, "apply", apply):
        yield seen


def _long_budget():
    # A search chat's round budget, raised so only the guard under test stops it.
    return patch.object(chat_runtime, "MAX_COMPLETIONS", 40)


def _last_user(body):
    return next(m["content"] for m in reversed(body["messages"]) if m.get("role") == "user")


def test_identical_calls_differing_only_in_whitespace_halt_the_tools(fresh_db):
    uid = quick_user()
    # Fewer rounds than the real 8/12 keep the test fast; the guard is the same.
    halt = 4
    spellings = ('{"query": "same", "page": 1}', '{"page":1,"query":"same"}')
    script = [_raw_call_frames(f"c{i}", "web_search", spellings[i % 2]) for i in range(halt)]
    with _long_budget(), patch.object(chat_runtime, "STATIONARITY_NUDGE", 2), \
            patch.object(chat_runtime, "STATIONARITY_HALT", halt), _notices() as notices, fake_tools(), \
            fake_provider(*script, text_frames("Here is what I found.")) as provider:
        thread_id, run = run_async(run_turn(uid, "research", thread=tool_thread(uid)))

    assert run["status"] == "completed"
    assert "Stopped after repeating the same tool calls. Answer from the evidence you have." in notices
    assert len(provider.bodies) == halt + 1
    assert _last_user(provider.bodies[2]) == chat_runtime._STATIONARITY_NUDGE
    final = provider.bodies[-1]
    assert final.get("tool_choice") == "none"
    assert any(m.get("content") == chat_runtime._STALL_WRAP for m in final["messages"])
    assert chats.get_thread(uid, thread_id)["messages"][-1]["content"] == "Here is what I found."


def test_a_run_of_failing_calls_drops_the_tools(fresh_db):
    uid = quick_user()
    fails = 5

    def explode(name, args):
        raise RuntimeError("down")

    script = [tool_call_frames([(f"c{i}", "web_search", {"query": f"q{i}"})]) for i in range(fails)]
    with _long_budget(), patch.object(chat_runtime, "STALL_FAIL_CALLS", fails), _notices() as notices, \
            fake_tools(explode), \
            fake_provider(*script, text_frames("Nothing worked.")) as provider:
        thread_id, run = run_async(run_turn(uid, "research", thread=tool_thread(uid)))

    assert run["status"] == "completed"
    assert any("failed in a row" in str(n) for n in notices)
    assert len(provider.bodies) == fails + 1
    assert all(body.get("tool_choice") != "none" for body in provider.bodies[:-1])
    assert provider.bodies[-1].get("tool_choice") == "none"
    assert chats.get_thread(uid, thread_id)["messages"][-1]["content"] == "Nothing worked."


def test_calls_the_step_gate_held_back_do_not_count_as_failing_calls(fresh_db):
    uid = quick_user()
    skipped = chat_runtime.STALL_FAIL_CALLS

    def answer(name, args):
        if args.get("command") == "make":
            raise RuntimeError("down")
        return "ok"

    step = [("c0", "run_terminal_command", {"command": "make"})]
    step += [(f"c{i + 1}", "write_file", {"path": f"f{i}.txt", "content": "x"}) for i in range(skipped)]
    with _notices() as notices, fake_tools(answer) as tools, \
            fake_provider(tool_call_frames(step), text_frames("Make failed.")) as provider:
        thread_id, run = run_async(run_turn(uid, "build", thread=tool_thread(uid)))

    assert run["status"] == "completed"
    assert [name for name, _ in tools.calls] == ["run_terminal_command"]
    assert not any("failed in a row" in str(n) for n in notices)
    assert provider.bodies[1].get("tool_choice") != "none"
    results = [m["content"] for m in provider.bodies[1]["messages"] if m.get("role") == "tool"]
    assert len(results) == skipped + 1 and all(r.startswith("[Fuse] Not run:") for r in results[1:])


def test_runaway_edit_stops_before_execution_and_retries_smaller(fresh_db):
    uid = quick_user()
    now = 0
    read_past_limit = False

    def draft():
        nonlocal now, read_past_limit
        now = 600  # Time before the first tool delta does not count.
        yield _raw_call_frames("c1", "search_replace", '{"path":"a","old_string":"')[0]
        for i in range(1, 7):
            now += 60
            part = {"index": 0, "function": {"arguments": str(i) * 2000}}
            yield frame({"choices": [{"delta": {"tool_calls": [part]}}]})
        read_past_limit = True
        yield b"data: [DONE]\n\n"

    small = {"path": "a", "old_string": "one", "new_string": "two"}
    with patch("app.chat_generation.consume._now", lambda: now), _notices() as notices, fake_tools() as tools, \
            fake_provider(draft(), tool_call_frames([("c2", "search_replace", small)]), text_frames("done")) as provider:
        _, run = run_async(run_turn(uid, "edit", thread=tool_thread(uid)))

    assert not read_past_limit
    assert run["status"] == "completed"
    assert tools.calls == [("search_replace", small)]
    assert any("5 minutes" in n for n in notices)
    assert "smaller" in _last_user(provider.bodies[1])
    assert not any(m.get("tool_calls") for m in provider.bodies[1]["messages"])


def test_repeating_arguments_stop_after_one_recovery_without_running_siblings(fresh_db):
    uid = quick_user()
    calls = [{"index": 0, "id": "a", "function": {"name": "web_search", "arguments": '{"query":"ok"}'}},
             {"index": 1, "id": "b", "function": {"name": "search_replace", "arguments": '{"path":"b","old_string":"'}}]
    fragment = {"index": 1, "function": {"arguments": "abcde" * 1000}}
    loop = split_frames({"tool_calls": calls}, {"tool_calls": [fragment]}, {"tool_calls": [fragment]}, finish="tool_calls")
    with fake_tools() as tools, fake_provider(loop, loop) as provider:
        thread_id, run = run_async(run_turn(uid, "edit", thread=tool_thread(uid)))

    assert run["status"] == "failed" and not tools.calls
    assert len(provider.bodies) == 2
    assert "repeating" in chats.get_thread(uid, thread_id)["messages"][-1]["error"]


def test_overflow_closes_the_stream_before_another_delta(fresh_db):
    uid = quick_user()
    read_after_overflow = False

    def draft():
        nonlocal read_after_overflow
        yield _raw_call_frames("c1", "write_file", '{"content":"' + 'a' * 400_000)[0]
        read_after_overflow = True
        yield b"data: [DONE]\n\n"

    with fake_tools() as tools, fake_provider(draft(), text_frames("done")) as provider:
        _, run = run_async(run_turn(uid, "write", thread=tool_thread(uid)))
    assert not read_after_overflow and not tools.calls
    assert run["status"] == "completed"
    assert "400,000" in _last_user(provider.bodies[1])


def test_large_edit_with_similar_lines_is_not_a_repeating_draft(fresh_db):
    uid = quick_user()
    body = "".join(f"line {i};" for i in range(3000))
    parts = ['{"path":"a","old_string":"one","new_string":"', body, '"}']
    draft = split_frames(*({"tool_calls": [{"index": 0, "id": "c1", "function": {
        "name": "search_replace", "arguments": part}}]} for part in parts), finish="tool_calls")
    with fake_tools() as tools, fake_provider(draft, text_frames("done")):
        _, run = run_async(run_turn(uid, "edit", thread=tool_thread(uid)))
    assert run["status"] == "completed"
    assert tools.calls == [("search_replace", {"path": "a", "old_string": "one", "new_string": body})]


def test_a_cut_off_spawn_asks_for_a_shorter_brief(fresh_db):
    uid = quick_user()
    cut = _raw_call_frames("c1", "spawn_subagent", '{"description":"Audit","prompt":"large')
    with fake_tools() as tools, fake_provider(cut, text_frames("done")) as provider:
        _, run = run_async(run_turn(uid, "go", thread=tool_thread(uid)))
    assert run["status"] == "completed" and not tools.calls
    retry = _last_user(provider.bodies[1])
    assert "100,000" in retry and "400,000" in retry and "path" in retry and "NOT executed" in retry


def test_a_tool_call_cut_off_every_time_fails_after_the_salvages(fresh_db):
    uid = quick_user()
    salvages = chat_runtime.MAX_LENGTH_SALVAGES
    cut = '{"query": "a very long argu'
    script = [_raw_call_frames(f"c{i}", "web_search", cut) for i in range(salvages + 1)]
    with fake_tools() as tools, fake_provider(*script) as provider:
        thread_id, run = run_async(run_turn(uid, "go", thread=tool_thread(uid)))

    assert len(provider.bodies) == salvages + 1
    assert tools.calls == []
    assert all(_last_user(body) == chat_runtime._TOOL_CONTINUE for body in provider.bodies[1:])
    assert run["status"] == "failed"
    error = chats.get_thread(uid, thread_id)["messages"][-1]["error"]
    assert f"cut off by its output limit {salvages + 1} times" in error


def test_a_last_round_that_ignores_tool_choice_none_gets_one_text_round(fresh_db):
    uid = quick_user()
    rounds = chat_runtime.MAX_COMPLETIONS
    # Every round calls a tool, the forced last one included.
    script = [tool_call_frames([(f"c{i}", "web_search", {"query": f"q{i}"})]) for i in range(rounds)]
    with fake_tools() as tools, fake_provider(*script, text_frames("Wrapped up.")) as provider:
        thread_id, run = run_async(run_turn(uid, "research", thread=tool_thread(uid)))

    assert run["status"] == "completed"
    assert len(provider.bodies) == rounds + 1
    assert provider.bodies[rounds - 1].get("tool_choice") == "none"
    assert provider.bodies[rounds].get("tool_choice") == "none"
    # The ignored round's call still ran, and its result reached the wrap-up.
    assert len(tools.calls) == rounds
    assert any(m.get("role") == "tool" and m.get("tool_call_id") == f"c{rounds - 1}"
               for m in provider.bodies[rounds]["messages"])
    assert chats.get_thread(uid, thread_id)["messages"][-1]["content"] == "Wrapped up."


def test_empty_replies_after_tools_are_retried_a_bounded_number_of_times(fresh_db):
    uid = quick_user()
    retries = chat_runtime.MAX_EMPTY_RETRIES
    empties = [text_frames("") for _ in range(retries + 1)]
    with fake_tools(), fake_provider(
        tool_call_frames([("c1", "web_search", {"query": "x"})]), *empties,
    ) as provider:
        thread_id, run = run_async(run_turn(uid, "search", thread=tool_thread(uid)))

    assert len(provider.bodies) == retries + 2
    assert all(_last_user(body).startswith("[Fuse] The tools already ran.") for body in provider.bodies[2:])
    # The retries are spent: the turn ends on its tool round, without another call.
    assert run["status"] == "completed"
    assert chats.get_thread(uid, thread_id)["messages"][-1]["content"] == ""


def test_an_empty_reply_to_background_results_is_retried(fresh_db):
    uid = quick_user()
    thread = tool_thread(uid)

    async def wake():
        run = chat_store.start_turn(uid, thread["id"], "report", None, "wake-1", auto=True, wake=([], {}))["run"]
        await wait_run(await chat_runs.start(chat_runs.internal_request(uid), {"id": uid}, run), 30)

    with fake_provider(text_frames(""), text_frames("Both jobs passed.")) as provider:
        run_async(wake())

    assert len(provider.bodies) == 2
    assert chats.get_thread(uid, thread["id"])["messages"][-1]["content"] == "Both jobs passed."


def test_an_empty_reply_is_not_retried_for_an_earlier_turns_tools(fresh_db):
    uid = quick_user()
    thread = tool_thread(uid)
    with fake_tools(), fake_provider(
        tool_call_frames([("c1", "web_search", {"query": "x"})]), text_frames("found"), text_frames(""), text_frames("late"),
    ) as provider:
        run_async(run_turn(uid, "search", thread=thread))
        run_async(run_turn(uid, "thanks", thread=chats.get_thread(uid, thread["id"])))

    assert len(provider.bodies) == 3


def _explode(name, args):
    raise RuntimeError("down")


def test_text_beside_calls_the_wrap_up_round_ignored_is_saved(fresh_db):
    uid = quick_user()
    ignored = split_frames({"content": "Nothing worked."}, {"tool_calls": [
        {"index": 0, "id": "c1", "type": "function", "function": {"name": "web_search", "arguments": "{}"}}]},
        finish="tool_calls")
    with patch.object(chat_runtime, "STALL_FAIL_CALLS", 1), fake_tools(_explode), fake_provider(
        tool_call_frames([("c0", "web_search", {"query": "q"})]), ignored,
    ) as provider:
        _, run = run_async(run_turn(uid, "research", thread=tool_thread(uid)))

    assert run["status"] == "completed" and len(provider.bodies) == 2
    last = provider_messages(run["id"])[-1]
    assert (last["role"], last["content"]) == ("assistant", "Nothing worked.")


def test_a_rejected_tool_choice_after_a_halt_retries_without_it(fresh_db):
    uid = quick_user()
    with patch.object(chat_runtime, "STALL_FAIL_CALLS", 1), fake_tools(_explode), status_provider(
        tool_call_frames([("c0", "web_search", {"query": "q"})]),
        (400, {"error": {"message": "tool_choice is not supported"}}),
        text_frames("Nothing worked."),
    ) as provider:
        thread_id, run = run_async(run_turn(uid, "research", thread=tool_thread(uid)))

    assert run["status"] == "completed" and len(provider.bodies) == 3
    assert provider.bodies[1].get("tool_choice") == "none"
    assert "tool_choice" not in provider.bodies[2]
    assert chats.get_thread(uid, thread_id)["messages"][-1]["content"] == "Nothing worked."


def test_a_last_round_cut_off_by_the_length_limit_is_saved_once(fresh_db):
    uid = quick_user()
    with patch.object(chat_runtime, "MAX_COMPLETIONS", 1), \
            fake_provider(split_frames({"content": "The answer is"}, finish="length")) as provider:
        _, run = run_async(run_turn(uid, "explain"))

    assert run["status"] == "completed" and len(provider.bodies) == 1
    saved = provider_messages(run["id"])
    assert [m["content"] for m in saved if m.get("role") == "assistant"] == ["The answer is"]
    assert all(m.get("content") != chat_runtime._LENGTH_CONTINUE for m in saved)


def test_round_signature_ignores_argument_whitespace_and_key_order():
    from app.chat_generation.parsing import round_signature

    def call(arguments):
        return {"function": {"name": "web_search", "arguments": arguments}}

    assert round_signature([call('{"a": 1, "b": [1, 2]}')]) == round_signature([call('{"b":[1,2],"a":1}')])
    assert round_signature([call('{"a": 1}')]) != round_signature([call('{"a": 2}')])
    # Unparsable arguments still compare as written.
    assert round_signature([call('{"a": ')]) == round_signature([call('{"a": ')])
    assert round_signature([call('{"a": ')]) != round_signature([call('{"a":')])
