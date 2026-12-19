"""The /assistant routes: signed-in only, CSRF on writes, and the JSON
contract the page and the brain build on."""
from app import chat_store, chats
from tests.core.auth._support import anonymous, sign_in
from tests.core.helpers import quick_user


def test_routes_refuse_an_anonymous_caller(web):
    anonymous(web)
    page = web.get("/assistant", follow_redirects=False)
    assert page.status_code == 303 and page.headers["location"].startswith("/login")
    assert web.get("/assistant/state").status_code == 401
    assert web.get("/assistant/entry").status_code == 401
    assert web.get("/assistant/receipts").status_code == 401
    assert web.get("/assistant/history").status_code == 401
    assert web.delete("/assistant/history").status_code == 401
    assert web.patch("/assistant/profile", json={"name": "x"}).status_code == 401
    assert web.put("/assistant/avatar", json={}).status_code == 401
    start = web.get("/start", follow_redirects=False)
    assert start.status_code == 303 and start.headers["location"] == "/login?next=%2Fstart"


def test_writes_need_the_csrf_token(web):
    sign_in(web, quick_user())
    web.headers["x-csrf-token"] = "wrong"
    assert web.patch("/assistant/profile", json={"name": "Pip"}).status_code == 403
    assert web.put("/assistant/avatar", json={"style": "bit"}).status_code == 403
    assert web.delete("/assistant/history").status_code == 403
    assert web.post("/assistant/receipts", json={}).status_code == 403


def test_passive_entry_and_explicit_conversation_lifecycle(web):
    from app import db

    uid = quick_user()
    sign_in(web, uid)
    assert web.get("/assistant/entry").json()["board"] == {"needs": [], "moving": []}
    assert web.get("/assistant/receipts").json() == {"receipts": {}}
    assert not db.fetchone("SELECT 1 FROM assistant_profiles WHERE user_id=?", (uid,))
    first = web.get("/assistant/state").json()["thread"]
    assert web.get("/assistant/history").json() == {"messages": [], "more": False}
    assert web.delete("/assistant/history").json() == {"ok": True}
    assert web.get("/assistant/state").json()["thread"] != first


def test_state_profile_and_avatar_contract(web):
    uid = quick_user()
    sign_in(web, uid)
    state = web.get("/assistant/state").json()
    assert set(state) == {"profile", "board", "thread", "model"}
    assert set(state["profile"]) == {"name", "avatar", "settings", "setup_done", "created_at", "updated_at"}
    assert state["board"] == {"needs": [], "moving": []}
    assert chats.resolve_thread_pk(uid, state["thread"]["id"]) is not None

    patched = web.patch("/assistant/profile", json={"name": "Juniper", "settings": {"involvement": "urgent"}})
    assert patched.status_code == 200
    assert patched.json()["profile"]["name"] == "Juniper"
    assert patched.json()["profile"]["settings"]["involvement"] == "urgent"
    bad = web.patch("/assistant/profile", json={"settings": {"level": "root"}})
    assert bad.status_code == 422
    chosen = web.patch("/assistant/profile", json={"model": "qa/model-b"})
    assert chosen.status_code == 200 and chosen.json()["model"] == "qa/model-b"
    assert web.get("/assistant/state").json()["model"] == "qa/model-b"
    assert web.patch("/assistant/profile", json={"model": ""}).status_code == 422

    cursor = chat_store.cursor(uid)
    put = web.put("/assistant/avatar", json={"style": "cube", "animal": "ghost", "palette": "sunset"})
    assert put.status_code == 200
    assert put.json()["profile"]["avatar"]["style"] == "cube"
    assert web.put("/assistant/avatar", json=["cube"]).status_code == 400
    assert [e["type"] for e in chat_store.events_after(uid, cursor)] == ["assistant.updated"]


def test_start_opens_where_the_user_chose(web):
    sign_in(web, quick_user())
    first = web.get("/start", follow_redirects=False)
    assert first.status_code == 303 and first.headers["location"] == "/assistant"
    assert web.patch("/assistant/profile", json={"settings": {"open_on": "chat"}}).status_code == 200
    assert web.get("/start", follow_redirects=False).headers["location"] == "/chat"


def test_page_renders_with_its_config(web):
    sign_in(web, quick_user())
    page = web.get("/assistant")
    assert page.status_code == 200
    assert 'id="assistant-config"' in page.text
    assert '"models":' in page.text
