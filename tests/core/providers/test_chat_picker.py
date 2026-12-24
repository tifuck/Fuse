"""Chat's initial catalog is local; its follow-up reads only the caller's sources."""
import asyncio

import httpx

from app import db
from app.providers import catalogs, model_prefs
from app.sources import explabs, keyed
from app.web.models import chat_picker
from tests.core.auth._support import sign_in, web_client
from tests.core.helpers import quick_user

from ._support import key, source


def _picker(uid, *, refresh=False):
    return asyncio.run(chat_picker({"id": uid}, refresh=refresh))


def _ids(data):
    return [m["id"] for group in data["families"] for m in group["models"]]


def test_chat_uses_saved_names_before_live_metadata_and_refreshes_only_once(fresh_db, upstream):
    uid = quick_user()
    sid = source("llama", {"base_url": "https://llama.test"})
    catalogs.saved(sid, "llama", ["old-model"], 300)
    upstream.on("GET", "/v1/models", httpx.Response(200, json={"data": [
        {"id": "new-model", "max_model_len": 262144, "input_modalities": ["text"]}]}))
    upstream.on("GET", "/props", httpx.Response(404))

    initial = _picker(uid)
    assert initial["models_refreshing"] and _ids(initial) == ["old-model"]
    assert not upstream.requests
    with web_client() as client:
        assert client.get("/chat/models").status_code == 401
        assert not upstream.requests
        sign_in(client, uid)
        response = client.get("/chat/models")
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    live = response.json()
    assert not live["models_refreshing"] and _ids(live) == ["new-model"]
    assert live["families"][0]["models"][0]["context_window"] == 262144
    assert _picker(uid) == live and len(upstream.calls("/v1/models")) == 1


def test_private_misses_never_borrow_cached_site_or_other_users_models(fresh_db, upstream):
    alice, bob, carol = (quick_user(f"{name}@core.test") for name in ("alice", "bob", "carol"))
    sid = keyed.ensure_source("deepseek")
    key(sid, "alice-key", owner=alice)
    key(sid, "bob-key", owner=bob)
    catalogs.saved(sid, "deepseek", ["deepseek/site"], 300)
    model_prefs.set_model(alice, "deepseek", "deepseek/deepseek-reasoner", False)
    upstream.on("GET", "api.deepseek.com/models", httpx.Response(200, json={"data": [
        {"id": "deepseek-chat"}, {"id": "deepseek-reasoner"}]}))

    cold = _picker(alice)
    assert cold["models_refreshing"] and not _ids(cold) and not upstream.requests
    live = _picker(alice, refresh=True)
    assert _ids(live) == ["deepseek/deepseek-chat"] and _picker(alice) == live
    assert not _ids(_picker(bob))
    denied = _picker(carol)
    assert not denied["models_refreshing"] and not _ids(denied)
    assert len(upstream.requests) == 1


def test_chat_checks_the_current_explabs_key_revision(fresh_db, upstream):
    uid = quick_user()
    sid = explabs.ensure_explabs_source()
    cid = key(sid, "old-key", owner=uid)
    upstream.on("GET", "/v1/models", httpx.Response(200, json={"data": [{"id": "old"}]}))
    upstream.on("GET", "/api/models", httpx.Response(404))
    assert _ids(_picker(uid, refresh=True)) == ["explabs/old"]
    assert not _picker(uid)["models_refreshing"]
    db.execute("UPDATE credentials SET disabled=1 WHERE id=?", (cid,))
    assert not _ids(_picker(uid))
    key(sid, "new-key", owner=uid)
    cold = _picker(uid)
    assert not _ids(cold) and cold["models_refreshing"]
    assert len(upstream.calls("/v1/models")) == 1
