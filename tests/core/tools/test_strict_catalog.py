"""Helper discovery, raw recall and skill batches at the normal tool entry point."""
import asyncio
import json

import pytest

from app import agent_catalog, chat_tools, chats, memory, permissions, skill_sync, skills, workspace
from app.config import settings
from tests.core.helpers import quick_user


def call(name, args, *, uid=1, **kwargs):
    return asyncio.run(chat_tools.execute_tool(name, json.dumps(args), user_id=uid, allowed_urls=set(),
                                               coding=True, **kwargs))


@pytest.mark.parametrize("only", [True, False])
def test_helper_lookup_never_loads_direct_tools_or_offers_unavailable_helpers(only):
    helpers = ("search_tools", "load_skill", "read_result", "read_file", "run_terminal_command", "recall")
    session = {"code_only": only, "code_helpers": helpers, "memory": "read"}
    loaded = []

    def lookup(**args):
        text, rec = call("search_tools", args, session=session, raw=not only, loaded=loaded)
        assert rec["status"] == "done" and loaded == []
        assert "call these tools directly" not in text.lower()
        return json.loads(text)

    index = lookup(query="index")
    assert {item["name"] for item in index["index"]} == set(helpers)
    assert index["packs"]["memory"] == ["recall"] and "agents" not in index["packs"]
    assert not lookup(query="tasks")["tools"]
    assert not lookup(query="artifact")["tools"]
    found = lookup(names=["recall", "remember", "read_result", "load_skill", "run_code"])["tools"]
    assert [item["name"] for item in found] == ["recall", "read_result", "load_skill"]
    assert found[-1]["parameters"]["properties"]["names"]["maxItems"] == 8
    shell, = lookup(query="shell")["tools"]
    assert shell["parameters"]["properties"]["host"]["type"] == "string"
    assert agent_catalog.schema("run_terminal_command")["function"]["parameters"]["properties"]["host"]["type"] == "array"


def test_nested_discovery_keeps_coding_artifact_parameters_and_can_find_meta_tools():
    helpers = ("create_artifact", "spawn_subagent", "search_tools", "todo_write", "find_chat", "web_search")
    text, _ = call("search_tools", {"names": helpers}, session={"code_only": True, "code_helpers": helpers})
    found = {item["name"]: item for item in json.loads(text)["tools"]}
    assert set(found) == set(helpers)
    assert "path" in found["create_artifact"]["parameters"]["properties"]
    assert "run_code" in found["search_tools"]["description"]


def test_helper_discovery_keeps_the_child_host_scope_and_skills_catalog(monkeypatch):
    from app import hosts

    session = {"depth": 1, "code_only": True, "code_helpers": ("search_tools", "load_skill")}
    monkeypatch.setattr(hosts, "catalog_for_prompt", lambda uid, **kwargs: "bound" if kwargs["only_bound"] else "all")
    monkeypatch.setattr(skills, "search_pack", lambda uid: '{"skills": []}')
    assert call("search_tools", {"query": "hosts"}, session=session)[0] == "bound"
    assert json.loads(call("search_tools", {"query": "skills"}, session=session)[0]) == {"skills": []}


def test_raw_recall_shares_the_direct_tools_visibility_and_errors(fresh_db):
    uid = quick_user()
    chats.set_user_context(uid, memory_mode="read")
    memory.save(uid, name="policy", type="feedback", description="Use this", body="A note")
    kwargs = {"uid": uid, "session": {"memory": "read"}}
    text, _ = call("recall", {}, raw=True, **kwargs)
    assert json.loads(text)["memories"] == [dict(name="policy", type="feedback", scope="global", description="Use this")]
    args = {"names": ["policy", "absent"]}
    result = json.loads(call("recall", args, raw=True, **kwargs)[0])
    assert result["memories"][0]["body"] == "A note" and result["missing"] == ["absent"]
    assert "## policy" in call("recall", args, **kwargs)[0]
    assert call("recall", args, uid=uid, raw=True, session={"memory": "off"})[1]["kind"] == "disabled"


@pytest.mark.parametrize("kind,status", [("permission_denied", "error"), ("interrupted", "interrupted")])
def test_a_tainted_websocket_monitor_needs_egress_permission_before_workspace(monkeypatch, kind, status):
    gate = object()
    args = {"url": "wss://socket.invalid", "description": "Watch status"}

    async def review(received_gate, name, received_args):
        assert received_gate is gate and name == "monitor" and received_args == args
        return permissions.ReviewResult(allowed=False, kind=kind, detail="read a secret")

    monkeypatch.setattr(permissions, "review_egress", review)
    monkeypatch.setattr(workspace, "execute", lambda *a, **kw: pytest.fail("unexpected workspace call"))
    text, trace = call("monitor", args, gate=gate)
    assert (trace["kind"], trace["status"], text) == (kind, status, "read a secret")


@pytest.fixture
def owner(fresh_db, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "skills_directory", str(tmp_path / "skills"))
    uid = quick_user()
    for name in ("alpha", "beta", "disabled"):
        body = f"---\nname: {name}\ndescription: Read me.\n---\n{name} content.\n"
        skills.install_files(uid, {"SKILL.md": body.encode(), "ref.md": b"A reference."}, origin="upload",
                             slug=name, enabled=name != "disabled")
    return uid


def test_skill_batch_keeps_order_and_each_authorized_skill_once(owner, monkeypatch):
    copies = []

    async def sync(uid, slug, **kwargs):
        copies.append((uid, slug, kwargs["host"], kwargs["gate"]))
        return f"Sync result for {slug}"

    monkeypatch.setattr(skill_sync, "sync", sync)
    gate = object()
    args = {"names": ["ALPHA", "disabled", " alpha ", "beta"], "host": "box"}
    text, trace = call("load_skill", args, uid=owner, gate=gate)
    assert trace["status"] == "done" and trace["_fuse_loaded_skills"] == ["alpha (host=box)", "beta (host=box)"]
    assert copies == [(owner, "alpha", "box", gate), (owner, "beta", "box", gate)]
    assert "Loaded 2 of 3" in text and "disabled content" not in text and "Sync result for beta" in text
    assert text.count("Untrusted skill content") == 2
    assert text.index("alpha content") < text.index("Unknown skill.") < text.index("beta content")
    _, trace = call("load_skill", {"names": ["disabled", "missing"]}, uid=owner)
    assert trace["status"] == "error" and not trace["_fuse_loaded_skills"]


def test_single_file_and_read_only_skill_batches_never_copy(owner, monkeypatch):
    monkeypatch.setattr(skill_sync, "sync", lambda *a, **kw: pytest.fail("unexpected copy"))
    args = {"name": "alpha", "file": "ref.md", "host": "box"}
    text, trace = call("load_skill", args, uid=owner)
    assert "A reference." in text and trace["_fuse_loaded_skills"] == ["alpha (file=ref.md, host=box)"]
    for kind in ("plan", "explore"):
        _, trace = call("load_skill", {"names": ["beta", "alpha"]}, uid=owner, session={"subagent_type": kind})
        assert trace["_fuse_loaded_skills"] == ["beta", "alpha"]


def test_stopping_a_batch_prevents_later_copies(owner, monkeypatch):
    cancel = asyncio.Event()
    copied = []

    async def sync(uid, slug, **kwargs):
        copied.append(slug)
        cancel.set()
        return "Tool interrupted."

    monkeypatch.setattr(skill_sync, "sync", sync)
    _, trace = call("load_skill", {"names": ["alpha", "beta"]}, uid=owner, cancel=cancel)
    assert trace["status"] == "interrupted" and copied == ["alpha"]


@pytest.mark.parametrize("args", [
    {"names": []}, {"names": "alpha"}, {"names": ["alpha", 3]}, {"names": ["alpha"] * 9},
    {"names": ["alpha"], "host": "a\nb"},
    {"names": ["alpha"], "file": "ref.md"}, {"names": ["alpha"], "name": "beta"},
])
def test_invalid_batches_never_start_loading(args, monkeypatch):
    monkeypatch.setattr(agent_catalog, "load_skill", lambda *a, **kw: pytest.fail("unexpected load"))
    assert call("load_skill", args)[1]["kind"] == "invalid_arguments"
