"""run_code fixes on the parent side: secrets, code-only when run_code cannot run, the
kernel pool, search_tools, host order, no-match exits, exists(), background
aborts, role schemas, kept results and the read_result offset.

Most cases drive code_mode._Run with a fake kernel (records what would go to
the worker, starts nothing) and a recording runner; turn and round cases use
the fake provider and fake host like the other code-mode tests.
"""
import asyncio
import base64
import collections
import io
import json
from types import SimpleNamespace

from app import agent_catalog, chat_tools, code_mode, secret_guard
from app.chat_generation import tool_runner
from tests.core.helpers import fake_provider, run_async, run_turn, text_frames, tool_call_frames, wait_until_async
from tests.core.tools._support import new_thread
from tests.core.tools.test_code_mode import project_thread


class FakeKernel:
    """Stands in for a worker: records what the parent sends; ending a run settles it."""

    def __init__(self):
        self.count, self.runs, self.sent, self.web = 0, {}, [], False
        self.keeps, self.closing, self.used, self.killed = False, False, 0, ""

    def send(self, obj):
        self.sent.append(obj)
        if obj.get("end") in self.runs:
            self.runs[obj["end"]].settle({"ok": False, "error": "stopped"})

    async def drain(self):
        pass

    def active(self):
        return False

    def kill(self, reason):
        self.killed = reason

    def replies(self):
        return {m["reply"]: json.loads(m["body"]) for m in self.sent if "reply" in m}


def msg(n, name, args):
    return {"call": n, "name": name, "args": json.dumps(args), "pending": []}


async def settle(one):
    while one.tasks:
        await asyncio.gather(*list(one.tasks), return_exceptions=True)


class Recorder:
    """The runner's call(name, args, probe=...): records, answers by path, and may hold a path until released."""

    def __init__(self, answers=None, hold=()):
        self.calls, self.started, self.answers = [], [], answers or {}
        self.hold = {path: asyncio.Event() for path in hold}

    async def __call__(self, name, args, probe=False):
        self.calls.append((name, args, probe))
        self.started.append(args.get("path"))
        if args.get("path") in self.hold:
            await self.hold[args["path"]].wait()
        return self.answers.get(args.get("path"), ("From host box:\nok", {"name": name, "status": "done", "host": "box"}))


def test_a_secret_map_that_could_not_be_read_refuses_the_result_and_stops_the_run(monkeypatch):
    monkeypatch.setattr(secret_guard, "map_for", lambda _uid: secret_guard.SecretMap([], broken=True))

    async def go():
        k = FakeKernel()
        one = code_mode._Run(k, call=Recorder(), paused=lambda: False, owner=(1, 1))
        one.on_call(msg(1, "read_file", {"path": "a"}))
        await settle(one)
        return k.replies()[1], one

    reply, one = asyncio.run(go())
    assert reply == {"ok": False, "error": "read_file's result could not be returned."}
    assert one.abort.is_set() and one.crashed


def test_stopping_a_run_cancels_each_queued_call_once():
    # Each shell call waits for the earlier ones on its host. Waiting with gather passed one
    # cancel down every path of that chain: 2^N cancels for N queued calls, which froze the server.
    async def held(name, args, probe=False):
        await asyncio.Event().wait()

    async def go():
        k = FakeKernel()
        one = code_mode._Run(k, call=held, paused=lambda: False, owner=())
        for n in range(1, 13):
            one.on_call({**msg(n, "run_terminal_command", {"command": f"make {n}"}), "pending": list(range(1, n))})
        await asyncio.sleep(0)
        tasks = list(one.tasks)
        await one.wind_down()
        return [task.cancelling() for task in tasks]

    assert asyncio.run(go()) == [1] * 12


def test_a_code_only_turn_stays_code_only_when_run_code_cannot_run(ssh_host, monkeypatch):
    monkeypatch.setattr(code_mode.settings, "code_only_models", ".*")
    monkeypatch.setattr(code_mode, "available", lambda: True)
    told = []

    async def busy(arguments, only=False, **_):
        told.append(only)
        return "run_code is busy", {"name": "run_code", "status": "error", "kind": "busy", "error": "busy"}

    monkeypatch.setattr(code_mode, "run", busy)
    thread = project_thread(ssh_host)
    calls = tool_call_frames([("c1", "run_code", {"code": "1", "description": "Try"})])

    async def body():
        with fake_provider(calls, text_frames("done")) as provider:
            _, run = await run_turn(ssh_host.uid, "look around", thread=thread)
        return provider.bodies, run

    bodies, run = run_async(body())
    # The run was told it is code-only, and the next round offers the same tools: no direct file or shell ones.
    assert told == [True]
    assert bodies[1]["tools"] == bodies[0]["tools"]
    assert not {t["function"]["name"] for t in bodies[1]["tools"]} & set(code_mode.CODE_ONLY_HIDDEN)
    from app import db

    req = json.loads(db.fetchone("SELECT request FROM chat_runs WHERE id=?", (run["id"],))["request"])
    assert "code_fallback" not in req["agent"]
    assert not {t["function"]["name"] for t in req["prompt_snapshot"]["tools"]} & set(code_mode.CODE_ONLY_HIDDEN)


def test_a_code_only_run_whose_runner_died_says_why_and_never_points_at_direct_tools():
    async def go():
        k = FakeKernel()
        k.ended = "the server restarted"
        one = code_mode._Run(k, call=Recorder(), paused=lambda: False, owner=(1, 1), only=True)
        return code_mode._result("1", {"name": "run_code", "description": "Try"}, None, "worker", one, [], "")

    text, trace = asyncio.run(go())
    assert trace["kind"] == "worker" and "the code runner stopped (the server restarted)" in text
    assert "stop and tell the user" in text and "directly" not in text


def test_a_kernel_start_that_was_given_up_on_does_not_fail_when_it_settles(monkeypatch):
    async def refused(*a, **kw):
        raise OSError("no process here")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", refused)

    async def go():
        k = code_mode._Kernel(("u", 1, ""))
        k.ready.set_result(False)
        return await k.start()

    assert asyncio.run(go())["ok"] is False


def test_two_runs_of_a_chat_waiting_for_a_slot_share_one_kernel(monkeypatch):
    starts = []

    async def start(self):
        starts.append(self.key)
        self._ready(True)

    monkeypatch.setattr(code_mode._Kernel, "start", start)
    monkeypatch.setattr(code_mode, "KERNELS", 2)

    async def go():
        code_mode._pool_here()
        busy = []
        for n in (1, 2):
            other = code_mode._Kernel(("other", n, ""))
            other.runs[1] = SimpleNamespace(outcome=asyncio.get_running_loop().create_future())
            code_mode._pool[other.key] = other
            busy.append(other)
        waiting = [asyncio.ensure_future(code_mode._kernel(("u", 7, ""))) for _ in range(2)]
        await asyncio.sleep(0)  # both run up to their wait for a slot
        for other in busy:
            other.kill("")
        (a, _, _), (b, _, _) = await asyncio.gather(*waiting)
        a.kill("")
        return a, b

    a, b = asyncio.run(go())
    assert a is b and starts == [("u", 7, "")]


def test_search_tools_in_a_code_only_session_describes_helpers_without_loading_direct_tools():
    async def search(query, session):
        text, rec = await chat_tools.execute_tool(
            "search_tools", json.dumps({"query": query}), user_id=1, allowed_urls=set(), coding=True,
            loaded=list(agent_catalog.WORKSPACE_NAMES), session=session)
        return json.loads(text), rec

    def offered(payload):
        return ({t["name"] for t in payload.get("tools") or []} | set(payload.get("loaded") or [])
                | set(payload.get("already_loaded") or []))

    session = {"code_only": True, "code_helpers": agent_catalog.WORKSPACE_NAMES}
    for group in ("workspace", "files"):
        payload, rec = asyncio.run(search(group, session))
        assert offered(payload) == set(agent_catalog.PACKS[group])
        assert not payload.get("loaded") and not payload.get("already_loaded")
        assert "inside run_code" in payload["usage"] and rec["status"] == "done"
    payload, _ = asyncio.run(search("files", {}))
    assert "read_file" in offered(payload)


def test_a_change_on_the_bound_host_does_not_wait_for_one_on_another_host():
    async def go(bound):
        k = FakeKernel()
        runner = Recorder(hold=("a",))
        one = code_mode._Run(k, call=runner, paused=lambda: False, owner=(), bound=bound)
        one.on_call(msg(1, "write_file", {"path": "a", "content": "x"}))
        one.on_call(msg(2, "write_file", {"path": "b", "content": "x", "host": "other"}))
        one.on_call(msg(3, "write_file", {"path": "c", "content": "x", "host": "BOX"}))
        await asyncio.sleep(0)  # each call runs up to its tool call or its wait for an earlier change
        started = list(runner.started)
        runner.hold["a"].set()
        await settle(one)
        return started

    assert asyncio.run(go("box")) == ["a", "b"]
    # Without the bound host's alias, any named host may be it.
    assert asyncio.run(go("")) == ["a"]


def test_exit_1_of_a_lone_search_is_no_match_and_does_not_stop_later_changes():
    for command in ("grep foo a.txt", "cat a | grep x", "grep x a 2>&1", "grep 'a;b' f", 'grep "a|b" f',
                    "grep a\\;b f", "LC_ALL=C grep x f", "FOO='a b' rg x", "git diff --quiet", "[ -f a ]",
                    "test -f a", "diff a b", "fgrep x f", "git  grep x"):
        assert code_mode.no_match(command, 1), command
    for command in ("grep x a | wc -l", "grep x a && echo y", "grep x a; true", "grep x a || true", "grep x a &",
                    "grep x\nls", "make test", "grepx a", "git log", 'grep "x" a; grep y b',
                    "! test 2 -gt 1", "! LC_ALL=C grep x f", "! cat a | grep x", "find . -name x"):
        assert not code_mode.no_match(command, 1), command
    assert not code_mode.no_match("grep foo a.txt", 2) and not code_mode.no_match(None, 1)
    trace = {"status": "done", "exit_code": 1}
    assert code_mode._failure("run_terminal_command", trace, {"command": "grep x a"}) == ""
    assert code_mode._failure("run_terminal_command", trace, {"command": "! test 2 -gt 1"}) == "exited 1"
    assert code_mode._failure("run_terminal_command", trace, {"command": "find missing -name x"}) == "exited 1"
    assert code_mode._failure("run_terminal_command", trace, {"command": "make"}) == "exited 1"


def test_exists_is_a_one_line_read_that_answers_true_or_false():
    answers = {
        "missing": ("From host box:\nNo such file or directory: missing", {"name": "read_file", "status": "error", "host": "box"}),
        "dir": ("From host box:\nsrc is a directory", {"name": "read_file", "status": "error", "host": "box"}),
        "denied": ("The user denied it", {"name": "read_file", "status": "error", "kind": "permission_denied"}),
    }

    async def go():
        k = FakeKernel()
        runner = Recorder(answers)
        one = code_mode._Run(k, call=runner, paused=lambda: False, owner=())
        for n, args in enumerate(({"path": "a", "host": "box"}, {"path": "missing"}, {"path": "dir"},
                                  {"path": "denied"}, {"path": ""}, {"path": "a", "limit": 5}), 1):
            one.on_call(msg(n, "exists", args))
        await settle(one)
        return k.replies(), runner.calls, one.started

    replies, calls, started = asyncio.run(go())
    assert [replies[n].get("value") for n in (1, 2, 3)] == [True, False, True]
    assert replies[4]["ok"] is False and "denied" in replies[4]["error"]
    assert replies[5]["ok"] is False and replies[6]["ok"] is False and started == 4
    assert calls[0] == ("read_file", {"path": "a", "limit": 1, "host": "box"}, True)
    assert "exists" not in code_mode.PROVIDED


def _png() -> str:
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (8, 8), "red").save(out, format="PNG")
    return base64.b64encode(out.getvalue()).decode()


class _Connected:
    async def is_disconnected(self):
        return False


def _round(h, thread_id=None):
    async def picture(name, arguments, **kw):
        return "Image: PNG, 8×8", {"name": name, "status": "done", "image": {"mime": "image/png", "data": _png()}}

    call = {"id": "c1", "type": "function", "function": {"name": "run_code", "arguments": json.dumps(
        {"code": "1", "description": "Look"})}}

    async def go():
        async for item in tool_runner.run_tools(
                [call], user_id=h.uid, allowed_urls=set(), request=_Connected(), completion_i=0, budgets={},
                thread_id=thread_id, execute_tool=picture,
                session={"coding": True, "bound_host_id": h.host_id, "bound_cwd": h.root, "run_id": ""}):
            if isinstance(item, list):
                return item

    return asyncio.run(go())


def test_an_exists_probe_never_attaches_its_picture_for_the_model(ssh_host, monkeypatch):
    async def run(arguments, *, call, **_):
        await call("read_file", {"path": "a.png", "limit": 1}, probe=True)
        await call("read_file", {"path": "b.png"})
        return "ok", {"name": "run_code", "status": "done", "output": "ok"}

    monkeypatch.setattr(code_mode, "run", run)
    jobs = _round(ssh_host)
    probe, read = (j for j in jobs if j.parent)
    assert probe.probe and probe.image is None and read.image is not None


def test_a_picture_read_after_the_move_to_the_background_says_it_is_not_shown(ssh_host, monkeypatch):
    seen = []

    async def run(arguments, *, call, background, **_):
        seen.append(await background.call("read_file", {"path": "a.png"}))
        return "ok", {"name": "run_code", "status": "done", "output": "ok"}

    monkeypatch.setattr(code_mode, "run", run)
    _, thread_id = new_thread(ssh_host.uid)
    _round(ssh_host, thread_id)
    [(text, trace)] = seen
    assert "image" not in trace and "run_code moved to the background, so no picture is shown" in text


def test_a_background_run_whose_call_failed_inside_fuse_stops_with_an_error():
    async def go():
        k = FakeKernel()
        one = code_mode._Run(k, call=Recorder(), paused=lambda: False, owner=())
        jobs = {}

        async def launch(description, finish):
            jobs["j"] = asyncio.ensure_future(finish())
            return "j"

        background = code_mode.Background(call=Recorder(), launch=launch)
        await code_mode._detach(one, "code", {"name": "run_code", "description": "Slow"}, background, "", 0)
        one.crashed.append(RuntimeError("masking failed"))
        one.abort.set()
        return await asyncio.wait_for(jobs["j"], 5)

    text, ok = asyncio.run(go())
    assert not ok and "failed inside Fuse" in text


def test_explore_and_plan_get_a_run_code_without_the_helpers_they_may_not_use():
    assert code_mode.schema_for(False, "main") is code_mode.SCHEMA
    assert code_mode.schema_for(True, "general-purpose") is code_mode.SCHEMA_ONLY
    assert agent_catalog.schema("run_code") is code_mode.SCHEMA
    for only in (False, True):
        explore = code_mode.schema_for(only, "explore")["function"]["description"]
        plan = code_mode.schema_for(only, "plan")["function"]["description"]
        for text in (explore, plan):
            for gone in ("write_file(", "search_replace(", "edit(", "write(", "replaceLines(", "spawn_subagent"):
                assert gone not in text, (only, gone)
            lines = text.split("\n")
            # No helper's comment is left without its declaration.
            assert all(lines[i + 1].startswith("declare function") for i, line in enumerate(lines) if line.startswith("/**"))
        assert "run_terminal_command(" in explore and "sh(" in explore
        for gone in ("run_terminal_command", "sh(", "$`", "declare function $(", "ShellPromise"):
            assert gone not in plan, (only, gone)
        assert code_mode.schema_for(only, "plan")["function"]["parameters"] == code_mode.SCHEMA["function"]["parameters"]


def test_a_run_code_helper_is_not_suggested_where_code_mode_is_off():
    text, _ = chat_tools.unknown_tool_reply("sh", '{"command": "ls"}', coding=True, code=False)
    assert "inside run_code" not in text
    text, _ = asyncio.run(chat_tools.execute_tool("sh", '{"command": "ls"}', user_id=1, allowed_urls=set(), coding=True,
                                                  session={"code_mode": False}))
    assert "inside run_code" not in text


def test_read_result_reads_and_reports_a_float_offset_alike(monkeypatch):
    monkeypatch.setattr(code_mode, "_kept", collections.OrderedDict())
    monkeypatch.setattr(code_mode, "_kept_chars", 0)
    text = "".join(chr(65 + i % 26) for i in range(300))
    ident = code_mode.keep((1, 1), text)
    page, rec = code_mode.read_direct((1, 1), json.dumps({"id": ident, "offset": 100.0, "limit": 10}))
    assert page.startswith(text[100:110]) and "characters 100-110 of 300" in page and rec["status"] == "done"
    page, _ = code_mode.read_direct((1, 1), json.dumps({"id": ident, "offset": 1.5, "limit": 2}))
    assert page.startswith(text[1:3]) and "characters 1-3 of 300" in page
    for bad in ("100", True):
        _, rec = code_mode.read_direct((1, 1), json.dumps({"id": ident, "offset": bad}))
        assert rec["status"] == "error", bad


def test_read_result_limits_under_one_read_one_character_and_zero_the_default_page(monkeypatch):
    monkeypatch.setattr(code_mode, "_kept", collections.OrderedDict())
    monkeypatch.setattr(code_mode, "_kept_chars", 0)
    ident = code_mode.keep((1, 1), "abcdef")

    def page(limit):
        return code_mode._read_kept((1, 1), json.dumps({"id": ident, "offset": 1, "limit": limit}))

    assert [page(n)["value"] for n in (0.5, -0.5, -5, 1, 1.9)] == ["b"] * 5
    assert [page(n)["value"] for n in (0, 0.0, None)] == ["bcdef"] * 3
    assert not any(page(n)["ok"] for n in (float("nan"), float("inf"), float("-inf"), True, False, "1"))


def test_a_markdown_fence_with_crlf_lines_comes_off():
    for code in ("```js\r\nlet a = 1;\r\na\r\n```", "```JavaScript \r\nlet a = 1;\r\na\r\n  ```\r\n", "```\r\nlet a = 1;\r\na```"):
        assert code_mode._unfenced(code) == "let a = 1;\r\na"
    assert code_mode._unfenced("```python\r\nx\r\n```") is None


def test_a_kernel_keeps_one_idle_check_at_a_time():
    async def go():
        k = code_mode._Kernel(("u", 1, ""))
        code_mode._after_run(k)
        first = k.idle
        code_mode._after_run(k)
        second = k.idle
        k.kill("")
        return first, second

    first, second = asyncio.run(go())
    assert first.cancelled() and second.cancelled() and first is not second


def test_one_users_kept_results_do_not_evict_anothers(monkeypatch):
    monkeypatch.setattr(code_mode, "_kept", collections.OrderedDict())
    monkeypatch.setattr(code_mode, "_kept_chars", 0)
    monkeypatch.setattr(code_mode, "KEEP_USER_CHARS", 10)
    first = code_mode.keep((1, 1), "aaaaaa")
    other = code_mode.keep((2, 1), "xxxxxx")
    second = code_mode.keep((1, 2), "bbbbbb")
    assert first not in code_mode._kept and other in code_mode._kept and second in code_mode._kept
    assert code_mode._kept_chars == 12


def test_a_kept_value_the_worker_cut_is_named_as_its_first_part(monkeypatch):
    monkeypatch.setattr(code_mode, "_kept", collections.OrderedDict())
    monkeypatch.setattr(code_mode, "_kept_chars", 0)
    one = SimpleNamespace(done=[], web=False, k=SimpleNamespace(web=False), owner=(1, 1), detached=False, assistant=False, only=False)
    outcome = {"ok": True, "value": "v", "full": "x" * 10}
    text, _ = code_mode._result("1", {"name": "run_code"}, {**outcome, "full_cut": True}, "", one, [])
    assert f"The first {code_mode.RESULT_CHARS:,} characters of the value: " in text
    text, _ = code_mode._result("1", {"name": "run_code"}, outcome, "", one, [])
    assert "The whole value: " in text


def test_run_code_is_registered_always_and_offered_only_while_available(monkeypatch):
    assert "run_code" in agent_catalog.ALWAYS_ON_CODING and agent_catalog.schema("run_code") is code_mode.SCHEMA
    monkeypatch.setattr(code_mode, "available", lambda: False)
    names = {t["function"]["name"] for t in chat_tools.openai_tools([], coding=True)}
    assert "run_code" not in names and "search_tools" in names
    monkeypatch.setattr(code_mode, "available", lambda: True)
    assert "run_code" in {t["function"]["name"] for t in chat_tools.openai_tools([], coding=True)}


def test_a_kernel_that_ended_gets_no_idle_check():
    async def go():
        k = code_mode._Kernel(("u", 1, ""))
        code_mode._after_run(k)
        k._end("it stopped unexpectedly")
        left = k.idle.cancelled()
        k.idle = None
        code_mode._after_run(k)
        return left, k.idle

    assert asyncio.run(go()) == (True, None)


def test_read_result_pages_count_towards_the_result_budget_and_its_refusal_holds_back_one_host(monkeypatch):
    monkeypatch.setattr(code_mode, "RESULT_BUDGET", 10)
    ident = code_mode.keep((1, 1), "x" * 10)

    async def go():
        k = FakeKernel()
        one = code_mode._Run(k, call=Recorder(), paused=lambda: False, owner=(1, 1))
        one.on_call(msg(1, "read_result", {"id": ident}))
        one.on_call(msg(2, "read_result", {"id": ident}))
        one.on_call(msg(3, "write_file", {"path": "a", "content": "x", "host": "Box"}))
        return k.replies(), one.mutated

    replies, mutated = asyncio.run(go())
    assert replies[1] == {"ok": True, "value": "x" * 10}
    assert all("this run has received 10 characters" in replies[n]["error"] for n in (2, 3))
    assert mutated == [(None, "box", 3)]


def test_queued_children_stop_when_an_earlier_result_exhausts_the_budget(monkeypatch):
    monkeypatch.setattr(code_mode, "RESULT_BUDGET", 10)
    monkeypatch.setattr(code_mode, "CHILD_CONCURRENCY", 1)

    async def go():
        k, runner = FakeKernel(), Recorder({"a": ("x" * 10, {"status": "done"})})
        one = code_mode._Run(k, call=runner, paused=lambda: False, owner=())
        one.on_call(msg(1, "read_file", {"path": "a"}))
        one.on_call(msg(2, "read_file", {"path": "b"}))
        one.on_call(msg(3, "write_file", {"path": "c", "content": "x", "host": "box"}))
        one.on_call({**msg(4, "run_terminal_command", {"command": "make", "host": "box"}), "pending": [3]})
        await settle(one)
        assert runner.started == ["a"]
        return k.replies()

    replies = asyncio.run(go())
    assert all("received 10 characters" in replies[n]["error"] for n in (2, 3))
    assert "Not run: write_file was refused" in replies[4]["error"]


def test_a_chats_taint_is_cleared_once_its_last_kernel_ends(monkeypatch):
    from app import permissions

    cleared = []
    monkeypatch.setattr(permissions, "clear_taint", cleared.append)

    async def go():
        code_mode._pool_here()
        chat, seen = ("u", 1, ""), []
        kept, own, other, last = (code_mode._Kernel(chat), code_mode._Kernel(None, chat), code_mode._Kernel(("u", 2, "")),
                                  code_mode._Kernel(None, chat))
        for k in (kept, own, other):
            code_mode._pool[k.key] = k
        for k in (kept, own):
            k.kill("")
            seen.append(list(cleared))
        code_mode._pool[last.key] = last
        last.kill("")
        other.kill("")
        return [*seen, list(cleared)]

    assert asyncio.run(go()) == [[], ["repl:u:1:"], ["repl:u:1:", "repl:u:1:", "repl:u:2:"]]


def test_a_change_with_a_host_list_is_ordered_against_every_host():
    async def go(host):
        k = FakeKernel()
        runner = Recorder(hold=("a",))
        one = code_mode._Run(k, call=runner, paused=lambda: False, owner=(), bound="box")
        one.on_call(msg(1, "write_file", {"path": "a", "content": "x", "host": host}))
        one.on_call(msg(2, "write_file", {"path": "b", "content": "x", "host": "other"}))
        await asyncio.sleep(0)  # each call runs up to its tool call or its wait for an earlier change
        started = list(runner.started)
        runner.hold["a"].set()
        await settle(one)
        return started

    for host, started in ((["box", "other"], ["a"]), ({"alias": "other"}, ["a"]), (["box"], ["a", "b"]), (None, ["a", "b"])):
        assert asyncio.run(go(host)) == started, host


def test_exists_does_not_read_the_words_of_the_path():
    def said(path, text, kind=""):
        return code_mode._exists(path, text, {"status": "error", "kind": kind})

    assert said("binary/directory.txt", "permission denied: /srv/binary/directory.txt (read)") is None
    assert said("~/my binary dir/x", "permission denied: /home/dev/my binary dir/x (read)") is None
    assert said("a not found.txt", "permission denied: a not found.txt (read)") is None
    assert said("a.txt", "that folder is a directory outside the project", "permission_denied") is None
    assert said("binary/x", "/srv/binary/x: no such file or directory. Check the path with glob or list_dir") is False
    assert said("src", "path is a directory; use list_dir to list it") is True
    assert said("a.bin", "file is binary (not UTF-8 text; contains NUL bytes) and not a supported image") is True
