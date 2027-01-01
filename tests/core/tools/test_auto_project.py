"""A plain chat's first edit, through the real tool runner on fake machines."""
import json

import pytest

from app import chats, hosts, permissions
from tests.core.helpers import fake_provider, run_async, run_turn, text_frames, tool_call_frames
from tests.core.tools._support import CardUser, make_host, new_thread
from tests.core.tools.test_tool_loading import run_tool


@pytest.fixture
def home(agent_host):
    h = agent_host
    h.alias = "sample"
    h.host_id = make_host(h.uid, h.alias, auth_type="agent", agent_os="linux", agent_version="1.9.0")
    return h


def write(h, path, *, child=False, answer=None, **args):
    thread, tid = new_thread(h.uid)
    gate = permissions.Gate(user_id=h.uid, thread_id=tid, run_id="", requester=None, unattended=False,
                            notify=CardUser(h.uid, tid, answer), cancel=None)
    session = {"requester": {"role": "subagent" if child else "main"}}
    _, result = run_tool("write_file", dict(host=h.alias, path=path, content="hi", **args),
                         uid=h.uid, thread_id=tid, gate=gate, session=session)
    return result, chats.get_thread(h.uid, thread["id"])


@pytest.mark.parametrize("via_code", [False, True])
def test_first_nested_write_binds_the_whole_project_and_next_step_uses_it(home, via_code):
    h = home
    hosts.set_settings(h.uid, agent_coding=True)
    folder = "~/Documents/example"
    h.fs.makedirs(h.home + "/Documents/example/src/parser")
    args = dict(host=h.alias, path=folder + "/src/parser/main.py", content="first")
    first = ("first", "write_file", args)
    if via_code:
        first = ("first", "run_code", dict(description="Write the entry point", code=f"await write_file({json.dumps(args)})"))
    second = ("second", "write_file", dict(path="README.md", content="second"))
    with fake_provider(tool_call_frames([first]), tool_call_frames([second]), text_frames("done")) as provider:
        tid, run = run_async(run_turn(h.uid, "Create the example project on sample"))
    assert run["status"] == "completed"
    project, = chats.list_sidebar_projects(h.uid)
    assert (project["remote_path"], project["name"], project["sessions"]) == (folder, "example", 1)
    assert chats.get_thread(h.uid, tid)["project_id"] == project["id"]
    assert h.fs.text(h.home + "/Documents/example/README.md") == "second"
    assert any("sample cwd=" + folder in str(m["content"]) for m in provider.bodies[1]["messages"] if m["role"] == "user")


@pytest.mark.parametrize("via_code", [False, True])
def test_paths_do_not_rebase_partway_through_a_step(ssh_host, via_code):
    h = ssh_host
    hosts.set_settings(h.uid, agent_coding=True)
    calls = [("a", "write_file", dict(host=h.alias, path="demo/src/main.py", content="one", project_root="demo")),
             ("b", "write_file", dict(host=h.alias, path="demo/README.md", content="two"))]
    if via_code:
        code = """
        await write('demo/src/main.py', 'one', {host: 'box', project_root: 'demo'});
        await write('demo/README.md', 'two', {host: 'box'});
        """
        calls = [("a", "run_code", dict(description="Write project files", code=code))]
    with fake_provider(tool_call_frames(calls), text_frames("done")):
        _, run = run_async(run_turn(h.uid, "Create demo on box"))
    assert run["status"] == "completed"
    assert h.fs.text(h.root + "/demo/README.md") == "two"
    assert not h.fs.exists(h.root + "/demo/demo/README.md")
    project, = chats.list_sidebar_projects(h.uid)
    assert project["remote_path"] == h.root + "/demo"


def test_hint_is_metadata_not_a_working_directory(home):
    home.fs.makedirs(home.home + "/work/rocket/modules/engine")
    result, thread = write(home, "~/work/rocket/modules/engine/new.py", project_root="work/rocket")
    assert result["status"] == "done"
    assert home.fs.text(home.home + "/work/rocket/modules/engine/new.py") == "hi"
    assert thread["project_name"] == "rocket"
    assert chats.list_sidebar_projects(home.uid)[0]["remote_path"] == "~/work/rocket"


@pytest.mark.parametrize("root", ["~", "/", "/tmp", "~/app", "~/apple/file", "../apple", 12])
def test_invalid_project_hint_never_writes_to_an_unintended_location(home, root):
    home.fs.makedirs(home.home + "/apple")
    result, thread = write(home, "~/apple/file", project_root=root)
    assert result["kind"] == "invalid_arguments" and "project_root" in result["error"]
    assert thread["kind"] == "chat" and not home.fs.exists(home.home + "/apple/file")


def test_existing_project_wins_over_host_default_and_hint(ssh_host):
    h = ssh_host
    for folder in ["core", "core/plugins"]:
        hosts.add_project(h.uid, h.host_id, {"name": "Saved " + folder, "remote_path": h.root + "/" + folder})
    result, thread = write(h, "core/plugins/lib/file", project_root="core")
    assert result["status"] == "done"
    assert thread["project_name"] == "Saved core/plugins"
    assert len(chats.list_sidebar_projects(h.uid)) == 2


@pytest.mark.parametrize("via_code", [False, True])
def test_editing_an_existing_file_in_a_new_project(home, via_code):
    h = home
    hosts.set_settings(h.uid, agent_coding=True)
    file = h.home + "/work/atlas/modules/api/file.txt"
    h.fs.write(file, "before")
    args = dict(host=h.alias, path="~/work/atlas/modules/api/file.txt", old_string="before", new_string="after",
                project_root="~/work/atlas")
    call = ("first", "search_replace", args)
    if via_code:
        call = ("first", "run_code", dict(description="Edit a file", code=f"await search_replace({json.dumps(args)})"))
    with fake_provider(tool_call_frames([call]), text_frames("done")):
        tid, run = run_async(run_turn(h.uid, "Edit the file on sample"))
    assert run["status"] == "completed" and h.fs.text(file) == "after"
    assert chats.get_thread(h.uid, tid)["project_name"] == "atlas"


def test_a_one_time_approval_can_join_but_not_create_a_project(ssh_host):
    h = ssh_host
    result, thread = write(h, "/srv/outside/file.txt", answer="allow")
    assert result["status"] == "done" and thread["kind"] == "chat"
    saved = hosts.add_project(h.uid, h.host_id, {"name": "Shared", "remote_path": "/srv/outside"})
    result, thread = write(h, "/srv/outside/another.txt", answer="allow")
    assert result["status"] == "done" and thread["project_id"] == saved["id"]


def test_a_link_into_temp_does_not_create_a_permanent_root(ssh_host):
    h = ssh_host
    h.fs.symlink("/tmp", h.root + "/link")
    result, thread = write(h, "link/file.txt", project_root="link")
    assert result["status"] == "done" and thread["kind"] == "chat", result
    assert h.fs.text("/tmp/file.txt") == "hi"


def test_failed_write_and_files_outside_project_folders_leave_chat_alone(home):
    h = home
    h.fs.makedirs(h.home + "/Documents")
    result, thread = write(h, "~/Documents")
    assert result["status"] == "error" and thread["kind"] == "chat"
    for path in ("~/notes.txt", "~/Documents/notes.txt", "/tmp/demo/src/main.py"):
        result, thread = write(h, path)
        assert result["status"] == "done" and thread["kind"] == "chat"
    assert not chats.list_sidebar_projects(h.uid)


@pytest.mark.parametrize("path", ["~/.local/share/applications/brave.desktop", "~/.config/editor/settings.json",
                                  "~/notes/personal/today.txt", "~/.local/lib/python/site.py"])
def test_one_off_writes_do_not_create_projects(home, path):
    result, thread = write(home, path)
    assert result["status"] == "done" and home.fs.text(home.home + path[1:]) == "hi"
    assert thread["kind"] == "chat" and not chats.list_sidebar_projects(home.uid)


def test_one_off_edit_leaves_the_chat_free_to_bind_later(home):
    hosts.set_settings(home.uid, agent_coding=True)
    home.fs.write(home.home + "/.config/editor/settings.json", "{}")
    edit = ("config", "search_replace", dict(host=home.alias, path="~/.config/editor/settings.json",
                                             old_string="{}", new_string='{"wrap": true}'))
    create = ("source", "write_file", dict(host=home.alias, path="~/work/demo/src/main.py", content="first"))
    with fake_provider(tool_call_frames([edit]), tool_call_frames([create]), text_frames("done")):
        tid, run = run_async(run_turn(home.uid, "Set up the editor and create the demo project"))
    assert run["status"] == "completed"
    assert home.fs.text(home.home + "/.config/editor/settings.json") == '{"wrap": true}'
    project, = chats.list_sidebar_projects(home.uid)
    assert project["remote_path"] == "~/work/demo"
    assert chats.get_thread(home.uid, tid)["project_id"] == project["id"]


def test_host_default_is_not_evidence_of_a_project(ssh_host):
    result, thread = write(ssh_host, "notes.txt")
    assert result["status"] == "done" and thread["kind"] == "chat"
    assert not chats.list_sidebar_projects(ssh_host.uid)


def test_marker_in_the_only_candidate_directory_still_binds(home):
    home.shell.on(lambda cmd: '"$d/.git"' in cmd and 'package.json' in cmd, out='0\n')
    result, thread = write(home, "~/demo/README.md")
    assert result["status"] == "done" and thread["project_name"] == "demo"


def test_verified_home_matches_a_saved_absolute_project(home):
    h = home
    saved = hosts.add_project(h.uid, h.host_id, {"name": "Custom name", "remote_path": h.home + "/docs/site"})
    result, thread = write(h, "~/docs/site/src/main.py")
    assert result["status"] == "done"
    assert thread["project_id"] == saved["id"]
    assert len(chats.list_sidebar_projects(h.uid)) == 1


def test_repository_marker_beats_a_layout_guess(home):
    h = home
    h.shell.on(lambda cmd: '"$d/.git"' in cmd and 'package.json' in cmd, out='2\n')
    result, thread = write(h, "~/work/repo/platform/src/one.py")
    assert result["status"] == "done"
    assert thread["project_name"] == "repo"


def test_run_code_edit_helpers_pass_the_root_only_to_mutations():
    from tests.core.tools.test_code_mode import Runner, run_code

    runner = Runner(lambda name, args: ("before", {"name": name, "status": "done"}))
    text, trace = run_code("""
        const opts = {host: 'box', project_root: 'demo'};
        await edit('demo/a/b', 'before', 'after', opts);
        await edit('demo/a/c', [['before', 'after']], opts);
        await replaceLines('demo/a/d', 1, 1, 'after', opts);
    """, runner)
    assert trace["status"] == "done", text
    assert [(name, args.get("project_root")) for name, args in runner.calls] == [
        ("search_replace", "demo"), ("search_replace", "demo"), ("read_file", None), ("search_replace", "demo")]


def test_child_cannot_move_its_parents_chat_even_to_a_saved_project(ssh_host):
    h = ssh_host
    hosts.add_project(h.uid, h.host_id, {"name": "Existing", "remote_path": h.root})
    result, thread = write(h, "src/files.py", child=True)
    assert result["status"] == "done" and thread["kind"] == "chat"
