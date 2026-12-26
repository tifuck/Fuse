"""The account avatar works independently of the retired assistant."""
import json

from app import chat_store, db
from tests.core.auth._support import anonymous, sign_in
from tests.core.helpers import quick_user


def test_routes_refuse_an_anonymous_caller(web):
    anonymous(web)
    page = web.get("/assistant", follow_redirects=False)
    assert page.status_code == 303 and page.headers["location"].startswith("/login")
    assert web.get("/assistant/entry").status_code == 401
    assert web.put("/assistant/avatar", json={}).status_code == 401
    start = web.get("/start", follow_redirects=False)
    assert start.status_code == 303 and start.headers["location"] == "/login?next=%2Fstart"


def test_writes_need_the_csrf_token(web):
    sign_in(web, quick_user())
    web.headers["x-csrf-token"] = "wrong"
    assert web.put("/assistant/avatar", json={"style": "bit"}).status_code == 403


def test_old_links_open_chat_without_creating_a_profile_or_conversation(web):
    uid = quick_user()
    sign_in(web, uid)
    for path in ("/start", "/assistant"):
        response = web.get(path, follow_redirects=False)
        assert response.status_code == 303 and response.headers["location"] == "/chat"
    assert set(web.get("/assistant/entry").json()["profile"]) == {"name", "avatar"}
    for path in ("state", "history", "receipts", "brief"):
        assert web.get(f"/assistant/{path}").status_code == 404
    for path in ("actions", "seen", "acks", "search", "receipts"):
        assert web.post(f"/assistant/{path}", json={}).status_code == 404
    assert web.patch("/assistant/profile", json={}).status_code == 404
    assert web.delete("/assistant/history").status_code == 404
    assert not db.fetchone("SELECT 1 FROM assistant_profiles WHERE user_id=?", (uid,))
    assert not db.fetchone("SELECT 1 FROM chat_threads WHERE user_id=?", (uid,))


def test_avatar_is_normalized_stored_compact_and_announced(web):
    uid = quick_user()
    sign_in(web, uid)
    cursor = chat_store.cursor(uid)
    put = web.put("/assistant/avatar", json={"style": "bit", "animal": "frog", "palette": "custom", "body": "#AABBCC",
                                            "accent": "nope", "extra": 1})
    assert put.status_code == 200
    profile = put.json()["profile"]
    assert profile["avatar"] == {"v": 1, "style": "bit", "animal": "frog", "palette": "custom", "body": "#aabbcc",
                                 "accessory": "none", "motion": "lively"}
    stored = db.fetchone("SELECT avatar FROM assistant_profiles WHERE user_id=?", (uid,))["avatar"]
    assert json.loads(stored) == profile["avatar"] and " " not in stored
    assert web.get("/assistant/entry").json()["profile"] == profile
    assert web.put("/assistant/avatar", json=["cube"]).status_code == 400
    assert [e["type"] for e in chat_store.events_after(uid, cursor)] == ["assistant.updated"]
    assert web.put("/assistant/avatar", json={"style": "cube"}).json()["profile"]["avatar"]["style"] == "cube"
    assert not db.fetchone("SELECT 1 FROM chat_threads WHERE user_id=?", (uid,))
