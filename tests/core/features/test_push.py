"""Web Push: only browser push services are stored, a subscription follows the
account its browser signs in to, gone subscriptions are pruned (404/410) and
others kept, redirects are never followed, VAPID
keys are never regenerated over an existing file, payloads are redacted,
a finished turn previews its final text block, none goes out while a page is
in front of the user, and the cap evicts the device longest unseen."""
import base64
import io
import json
import logging
import threading
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest

from app import chat_events, chats, cron, db, push
from tests.core.helpers import fake_provider, frame, quick_user, run_async, run_turn, text_frames

FCM = "https://fcm.googleapis.com/fcm/send/"


class _Response:
    def __init__(self, status_code):
        self.status_code = status_code


def subscribe(uid, name, key="k"):
    push.save_subscription(uid, FCM + name, key, "auth")
    return dict(db.fetchone("SELECT * FROM push_subscriptions WHERE endpoint=?", (FCM + name,)))


@pytest.fixture
def keys(tmp_path, monkeypatch):
    """No .env keys and an empty data dir: data/vapid.json lives in tmp_path."""
    monkeypatch.setattr(push.settings, "vapid_private_key", "")
    monkeypatch.setattr(push.settings, "vapid_public_key", "")
    monkeypatch.setattr(push, "_KEY_PATH", tmp_path / "vapid.json")
    return tmp_path / "vapid.json"


def test_only_browser_push_services_are_accepted():
    good = (FCM + "abc", "https://updates.push.services.mozilla.com/push/v1/x",
            "https://web.push.apple.com/x", "https://db5p.notify.windows.com/?token=t")
    bad = ("http://fcm.googleapis.com/x", "https://evil.test/push", "https://fcm.googleapis.com.evil.test/x",
           "https://fcm.googleapis.com:8443/x", "https://127.0.0.1/x", "https://evil.test@fcm.googleapis.com.evil.test/x",
           "ftp://fcm.googleapis.com/x", None, "https://" + "a" * 2050 + ".push.apple.com/")
    assert all(push.valid_endpoint(e) for e in good)
    assert not any(push.valid_endpoint(e) for e in bad)


# requests sends 'https://10.0.0.206:11435\\@fcm.googleapis.com/x' to
# 10.0.0.206 though urlsplit names fcm.googleapis.com as its host.
SMUGGLED = ("https://10.0.0.206:11435\\@fcm.googleapis.com/x", "https://evil.test\\@fcm.googleapis.com/",
            "https://u@fcm.googleapis.com/x", "https://fcm.googleapis.com/x y", "https://fcm.googleapis.com/x\ty",
            "https://fcm.googleapis.com /x", "https://\tfcm.googleapis.com/x", "https://fcm.googleapis.com/x\n")


def test_endpoints_parsers_could_read_differently_are_refused(fresh_db):
    uid = quick_user()
    for endpoint in SMUGGLED:
        assert not push.valid_endpoint(endpoint), endpoint
        with pytest.raises(ValueError):
            push.save_subscription(uid, endpoint, "k", "a")
    assert push.count_for(uid) == 0
    assert push.valid_endpoint(FCM + "abc:APA91b-x_y")
    assert push.valid_endpoint("https://updates.push.services.mozilla.com/wpush/v2/gAAAAAB")


def test_a_stored_smuggled_endpoint_is_never_posted_to():
    with patch.object(push, "webpush") as send:
        assert push._send_one({"id": 1, "endpoint": SMUGGLED[0], "p256dh": "k", "auth": "a"}, "{}") is False
    send.assert_not_called()


def test_a_subscription_follows_the_account_its_browser_signs_in_to(fresh_db):
    owner, other = quick_user(), quick_user("other@core.test")
    with pytest.raises(ValueError):
        push.save_subscription(owner, "https://evil.test/push", "k", "a")
    subscribe(owner, "take", "k1")
    subscribe(owner, "take", "k3")  # the owner may refresh its keys
    assert [(r["endpoint"], r["p256dh"]) for r in push.subscriptions_for(owner)] == [(FCM + "take", "k3")]
    # The browser holding it signed in to another account: it moves there.
    push.save_subscription(other, FCM + "take", "k2", "a2")
    assert push.count_for(owner) == 0
    assert [(r["endpoint"], r["p256dh"]) for r in push.subscriptions_for(other)] == [(FCM + "take", "k2")]


def test_unsubscribing_matches_the_stored_rebuilt_endpoint(fresh_db):
    uid = quick_user()
    subscribe(uid, "phone")
    assert push.owns(uid, "https://fcm.googleapis.com.:443/fcm/send/phone")
    push.remove_subscription(uid, "https://fcm.googleapis.com.:443/fcm/send/phone")
    assert push.count_for(uid) == 0


def test_a_redirecting_push_service_is_not_followed(monkeypatch):
    import requests
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    sent = []

    class Redirecting(requests.adapters.BaseAdapter):
        def send(self, request, **kwargs):
            sent.append(request.url)
            resp = requests.Response()
            resp.status_code, resp.url, resp.request = 307, request.url, request
            resp.headers["Location"] = "https://10.0.0.1/internal"
            resp.raw = io.BytesIO(b"")
            return resp

        def close(self):
            pass

    def b64(raw):
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    device = ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    server = ec.generate_private_key(ec.SECP256R1()).private_numbers().private_value.to_bytes(32, "big")
    monkeypatch.setitem(push._session.adapters, "https://", Redirecting())
    monkeypatch.setattr(push, "_keys", {"private_key": b64(server), "public_key": ""})
    monkeypatch.setattr(push.settings, "public_base_url", "https://fuse.example.test")
    row = {"id": 1, "endpoint": FCM + "device", "p256dh": b64(device), "auth": b64(b"0" * 16)}
    assert push._send_one(row, "{}") is False
    assert sent == [FCM + "device"]


def test_the_newest_subscriptions_are_kept_at_the_cap(fresh_db):
    uid = quick_user()
    with patch.object(push, "MAX_SUBSCRIPTIONS", 3):
        for n in range(5):
            subscribe(uid, f"cap{n}")
    assert {r["endpoint"] for r in push.subscriptions_for(uid)} == {FCM + "cap2", FCM + "cap3", FCM + "cap4"}


def test_the_cap_evicts_the_device_longest_unseen(fresh_db):
    uid = quick_user()
    with patch.object(push, "MAX_SUBSCRIPTIONS", 2):
        subscribe(uid, "phone")
        subscribe(uid, "laptop")
        db.execute("UPDATE push_subscriptions SET seen_at='2026-01-01T00:00:00Z'")
        assert push.owns(uid, FCM + "phone")  # the phone loads a page
        subscribe(uid, "tablet")
    assert {r["endpoint"] for r in push.subscriptions_for(uid)} == {FCM + "phone", FCM + "tablet"}


def test_a_password_change_drops_every_other_device(fresh_db):
    uid, other = quick_user(), quick_user("other@core.test")
    for name in ("phone", "laptop", "tablet"):
        subscribe(uid, name)
    subscribe(other, "theirs")
    push.remove_others(uid, keep="https://FCM.googleapis.com:443/fcm/send/laptop")  # stored rebuilt
    assert [r["endpoint"] for r in push.subscriptions_for(uid)] == [FCM + "laptop"]
    assert push.count_for(other) == 1


@pytest.mark.parametrize("status, kept", [(404, False), (410, False), (500, True), (429, True)])
def test_a_gone_subscription_is_pruned_and_a_failing_one_kept(fresh_db, status, kept):
    uid = quick_user()
    row = subscribe(uid, "device")
    db.execute("UPDATE push_subscriptions SET last_push_at='2026-11-01T00:00:00Z' WHERE id=?", (row["id"],))
    error = push.WebPushException("rejected", response=_Response(status))
    with patch.object(push, "webpush", side_effect=error):
        assert push._send_one(row, "{}") is False
    after = db.fetchone("SELECT last_push_at FROM push_subscriptions WHERE id=?", (row["id"],))
    assert (after is not None) is kept
    if kept:
        assert after["last_push_at"] == "2026-11-01T00:00:00Z"
    with patch.object(push, "webpush") as ok:
        if kept:
            assert push._send_one(row, "{}") is True
            assert db.fetchone("SELECT last_push_at FROM push_subscriptions WHERE id=?", (row["id"],))["last_push_at"] != "2026-11-01T00:00:00Z"
            assert ok.call_args.kwargs["timeout"]  # a stalled endpoint cannot pin a worker forever
            assert ok.call_args.kwargs["requests_session"] is push._session


def test_keys_are_generated_once_and_reused(keys):
    first = push.vapid_public_key()
    assert first and json.loads(keys.read_text())["public_key"] == first
    on_disk = keys.read_bytes()
    push._keys = None  # a restart
    with patch.object(push, "_generate_keys") as generate:
        assert push.vapid_public_key() == first
    generate.assert_not_called()
    assert keys.read_bytes() == on_disk


def test_settings_keys_win_and_half_a_pair_is_ignored(keys, monkeypatch):
    keys.write_text('{"private_key": "file", "public_key": "file-pub"}')
    monkeypatch.setattr(push.settings, "vapid_private_key", "priv")
    monkeypatch.setattr(push.settings, "vapid_public_key", "pub")
    assert push._load_keys() == {"private_key": "priv", "public_key": "pub"}
    monkeypatch.setattr(push.settings, "vapid_public_key", "")
    assert push._load_keys()["public_key"] == "file-pub"


def test_a_corrupt_key_file_disables_push_and_is_never_replaced(keys, monkeypatch):
    keys.write_text('{"x":1}')
    before = keys.read_bytes()
    monkeypatch.setattr(push.settings, "public_base_url", "https://fuse.example.test")
    with patch.object(push, "_generate_keys") as generate:
        assert push.vapid_public_key() == ""
        assert push.ready() is False
    generate.assert_not_called()
    assert keys.read_bytes() == before


def test_push_needs_a_contact_address(keys, monkeypatch):
    push.vapid_public_key()
    monkeypatch.setattr(push.settings, "public_base_url", "")
    assert push.ready() is False
    monkeypatch.setattr(push.settings, "public_base_url", "https://fuse.example.test")
    assert push.ready() is (push.HAVE_PYWEBPUSH is True)


def _saved_preferences(uid, **settings):
    db.execute("INSERT INTO assistant_profiles(user_id,settings,created_at,updated_at) VALUES(?,?,?,?)",
               (uid, json.dumps(settings), db.now(), db.now()))


def test_push_preferences_do_not_create_a_profile_or_send_when_off(fresh_db, monkeypatch):
    uid = quick_user()
    monkeypatch.setattr(push, "ready", lambda: True)
    monkeypatch.setattr(push, "subscriptions_for", lambda user_id: [{"id": "fake"}])
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(push, "_send_bounded", send)
    assert run_async(push.notify_user(uid, {"title": "ready"})) == 1
    assert db.fetchone("SELECT 1 FROM assistant_profiles WHERE user_id=?", (uid,)) is None
    _saved_preferences(uid, features={"push": False})
    assert run_async(push.notify_user(uid, {"status": "permission"})) == 0
    send.assert_awaited_once()


@pytest.mark.parametrize("start,end,hour,minute,allowed", [
    ("23:00", "07:00", 17, 30, False), ("23:00", "07:00", 0, 0, False),
    ("23:00", "07:00", 1, 30, True), ("10:00", "11:00", 5, 0, False),
    ("10:00", "10:00", 5, 0, True),
])
def test_quiet_hours_use_the_saved_zone_and_exclusive_end(fresh_db, monkeypatch, start, end, hour, minute, allowed):
    uid = quick_user()
    _saved_preferences(uid, quiet={"from": start, "to": end, "timezone": "Asia/Kolkata"})
    monkeypatch.setattr(cron, "utcnow", lambda: datetime(2026, 1, 1, hour, minute, tzinfo=timezone.utc))
    assert push._push_allowed(uid) is allowed


def test_payloads_are_redacted_and_storage_errors_never_escape(fresh_db):
    uid = quick_user()
    thread = chats.create_thread(uid, model="offline", title="deploy with password=hunter2")
    pk = chats.resolve_thread_pk(uid, thread["id"])
    subscribe(uid, "phone")
    sent = []
    with patch.object(push, "ready", return_value=True), \
            patch.object(push, "_send_one", side_effect=lambda row, payload: sent.append(json.loads(payload)) or True):
        content = "Done. Key sk-abc123def456ghi789jkl and ghp_0123456789abcdef0123456789abcdef0123 rotated."
        assert run_async(push.notify_run_done(uid, pk, "completed", content=content)) == 1
        assert run_async(push.notify_run_done(uid, pk, "failed", error="Bearer abcdefghijklmnopqrstuvwxyz")) == 1
        assert run_async(push.notify_run_done(uid, 10 ** 9, "completed", content="gone")) == 0
    text = json.dumps(sent)
    for secret in ("hunter2", "sk-abc123def456ghi789jkl", "ghp_0123456789abcdef", "abcdefghijklmnopqrstuvwxyz"):
        assert secret not in text
    assert sent[0]["url"] == f"/chat?t={thread['id']}" and sent[0]["status"] == "completed"
    assert sent[1]["status"] == "failed"
    with patch.object(push, "ready", return_value=True), \
            patch.object(push, "subscriptions_for", side_effect=RuntimeError("pool exhausted")):
        assert run_async(push.notify_user(uid, {"title": "t"})) == 0
    with patch.object(push, "ready", return_value=False), patch.object(push, "_send_one") as send:
        assert run_async(push.notify_user(uid, {"title": "t"})) == 0
    send.assert_not_called()


def test_a_push_not_sent_in_time_is_dropped_with_a_warning(fresh_db, monkeypatch, caplog):
    uid = quick_user()
    row = subscribe(uid, "phone")
    release = threading.Event()
    monkeypatch.setattr(push, "SEND_WAIT_S", 0.05)
    with patch.object(push, "ready", return_value=True), \
            patch.object(push, "_send_one", side_effect=lambda row, payload: release.wait(5)), \
            caplog.at_level(logging.WARNING, logger="app.push"):
        assert run_async(push.notify_user(uid, {"title": "t"})) == 0
    release.set()
    assert f"Web push dropped for subscription {row['id']}" in caplog.text and FCM not in caplog.text


def test_no_push_goes_out_while_a_page_is_in_front_of_the_user(fresh_db, monkeypatch):
    uid = quick_user()
    thread = chats.create_thread(uid, model="offline", title="t")
    pk = chats.resolve_thread_pk(uid, thread["id"])
    subscribe(uid, "phone")
    view = {"thread_id": "another", "active": True, "seen": chat_events.time.monotonic()}
    monkeypatch.setitem(chat_events._views, uid, {object(): view})
    with patch.object(push, "ready", return_value=True), patch.object(push, "_send_one", return_value=True) as send:
        assert run_async(push.notify_run_done(uid, pk, "completed", content="done")) == 0
        # An ask is drawn only in its own chat: a page on another one still needs the push.
        assert run_async(push.notify_permission(uid, pk, {"command": "ls"})) == 1
        view["thread_id"] = thread["id"]
        assert run_async(push.notify_permission(uid, pk, {"command": "ls"})) == 0
        view["active"] = False
        assert run_async(push.notify_run_done(uid, pk, "completed", content="done")) == 1
        view["active"], view["seen"] = True, chat_events.time.monotonic() - chat_events.PRESENT_STALE_S - 1
        assert run_async(push.notify_run_done(uid, pk, "completed", content="done")) == 1, "a silent socket is no one looking"
    assert send.call_count == 3


def test_a_finished_turn_previews_its_final_text_block(fresh_db):
    uid = quick_user()
    call = {"index": 0, "id": "c1", "type": "function", "function": {"name": "no_such_tool", "arguments": "{}"}}
    remark_then_call = [
        frame({"choices": [{"index": 0, "delta": {"content": "Let me look first."}}]}),
        frame({"choices": [{"index": 0, "delta": {"tool_calls": [call]}}]}),
        frame({"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]}),
        b"data: [DONE]\n\n",
    ]
    notify = AsyncMock(return_value=1)
    with patch("app.push.notify_run_done", new=notify), \
            fake_provider(remark_then_call, text_frames("Final answer here.")):
        thread_id, run = run_async(run_turn(uid, "go"))
    assert run["status"] == "completed"
    notify.assert_awaited_once()
    assert notify.await_args.args[2] == "completed"
    content = notify.await_args.kwargs["content"]
    assert "Final answer here." in content and "Let me look first." not in content


def test_push_rejection_logs_status_without_device_details(fresh_db, caplog):
    row = subscribe(quick_user(), "test-device-id")
    error = push.WebPushException("example response detail", response=_Response(503))
    with patch.object(push, "webpush", side_effect=error):
        assert not push._send_one(row, "{}")
    assert f"subscription {row['id']} (status 503)" in caplog.text
    assert "test-device-id" not in caplog.text
    assert "example response detail" not in caplog.text
