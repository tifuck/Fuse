"""The host bundle's project lists, read in two queries for every host, and a
project's sessions moved with it in one statement."""
from unittest.mock import patch

import pytest
from starlette.websockets import WebSocketDisconnect

from app import agent_hub, chats, db, host_events, hosts
from tests.core.auth._support import sign_in, web_client
from tests.core.helpers import quick_user

from ._support import make_host, unlock_vault


@pytest.fixture
def uid(fresh_db):
    user = quick_user()
    unlock_vault(user)
    return user


def session(uid, host_id, project):
    return chats.create_thread(uid, model="offline", kind="project", host_id=host_id, project_id=project["id"])


def test_each_host_lists_only_its_own_projects_in_name_order_with_their_counts(uid):
    first, second = make_host(uid, "alpha"), make_host(uid, "beta")
    zed = hosts.add_project(uid, first, {"name": "zed", "remote_path": "/srv/zed"})
    hosts.add_project(uid, first, {"name": "api", "remote_path": "/srv/api"})
    web = hosts.add_project(uid, second, {"name": "web", "remote_path": "/srv/web"})
    session(uid, first, zed)
    session(uid, second, web)
    newest = session(uid, second, web)
    chats.create_thread(uid, model="offline")  # a plain chat counts for no project
    other = quick_user("other@core.test")
    theirs = make_host(other, "alpha")
    session(other, theirs, hosts.add_project(other, theirs, {"name": "web", "remote_path": "/srv/web"}))

    listed = {h["alias"]: h for h in hosts.list_bundle(uid)["hosts"]}

    assert [(p["name"], p["sessions"]) for p in listed["alpha"]["projects"]] == [("api", 0), ("zed", 1)]
    assert [(p["name"], p["sessions"]) for p in listed["beta"]["projects"]] == [("web", 2)]
    assert listed["beta"]["projects"][0]["last_active_at"] == chats.get_thread(uid, newest["id"])["updated_at"]
    for host_id, alias in ((first, "alpha"), (second, "beta")):
        assert hosts.get_host(uid, host_id) == listed[alias]


def test_connector_test_returns_the_published_host_and_reads_projects_once(uid):
    hid = make_host(uid)
    hosts.add_project(uid, hid, {"name": "api", "remote_path": "/srv/api"})
    db.execute("UPDATE user_hosts SET agent_version='1.2.3' WHERE id=?", (hid,))
    with web_client() as client:
        sign_in(client, uid)
        with (patch.object(agent_hub, "call", return_value={"ok": True, "exit": 0, "out": "ok"}),
              patch.object(hosts, "_projects_by_host", wraps=hosts._projects_by_host) as projects,
              patch.object(host_events, "publish") as publish):
            response = client.post(f"/hosts/{hid}/test")
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["agent_version"] == "1.2.3" and result["host"]["last_ok_at"]
    assert [p["name"] for p in result["host"]["projects"]] == ["api"]
    projects.assert_called_once()
    publish.assert_called_once_with(uid, {"type": "host", "host": result["host"]})


def test_connector_test_does_not_return_a_host_removed_during_the_call(uid):
    hid = make_host(uid)

    async def removed(*args):
        assert hosts.delete_host(uid, hid)
        return {"ok": True, "exit": 0, "out": "ok"}

    with web_client() as client, patch.object(agent_hub, "call", removed):
        sign_in(client, uid)
        assert client.post(f"/hosts/{hid}/test").status_code == 404


def test_stats_authorizes_only_connectors_without_reading_projects(uid):
    agent, ssh = make_host(uid), make_host(uid, "ssh", auth_type="key")
    with web_client() as client:
        sign_in(client, uid)
        with (patch.object(hosts, "_projects_by_host", side_effect=AssertionError),
              patch.dict(host_events._stat_sockets, {uid: host_events.MAX_CONNECTIONS_PER_USER})):
            for hid, code in ((agent, 4429), (ssh, 4404)):
                with pytest.raises(WebSocketDisconnect) as closed:
                    with client.websocket_connect(f"/hosts/{hid}/stats", headers={"origin": "http://testserver"}) as ws:
                        ws.receive_json()
                assert closed.value.code == code


def test_machines_list_in_the_saved_order_and_new_ones_first(uid):
    alpha, beta, gamma = make_host(uid, "alpha"), make_host(uid, "beta"), make_host(uid, "gamma")
    other = quick_user("other@core.test")
    theirs = make_host(other, "theirs")

    hosts.set_host_order(uid, [gamma, alpha, beta, theirs])
    make_host(uid, "delta")

    assert [h["alias"] for h in hosts.list_bundle(uid)["hosts"]] == ["delta", "gamma", "alpha", "beta"]
    assert hosts.get_host(other, theirs)["sort_order"] == 0


def test_moving_a_project_moves_every_session_and_announces_each(uid):
    first, second = make_host(uid, "alpha"), make_host(uid, "beta")
    project = hosts.add_project(uid, first, {"name": "api", "remote_path": "/srv/api"})
    threads = [session(uid, first, project) for _ in range(3)]
    loose = session(uid, first, hosts.add_project(uid, first, {"name": "other", "remote_path": "/srv/other"}))
    before = {t["id"]: chats.get_thread(uid, t["id"])["revision"] for t in threads}
    last_event = db.fetchone("SELECT COALESCE(MAX(id), 0) AS n FROM chat_events WHERE user_id=?", (uid,))["n"]

    hosts.patch_project(uid, first, project["id"], {"host_id": second})

    for t in threads:
        after = chats.get_thread(uid, t["id"])
        assert (after["host_id"], after["revision"]) == (second, before[t["id"]] + 1)
    assert chats.get_thread(uid, loose["id"])["host_id"] == first
    announced = {r["thread_id"] for r in db.fetchall(
        "SELECT thread_id FROM chat_events WHERE user_id=? AND id>? AND type='thread.updated'", (uid, last_event))}
    pks = {chats.resolve_thread_pk(uid, t["id"]) for t in threads}
    assert pks <= announced
