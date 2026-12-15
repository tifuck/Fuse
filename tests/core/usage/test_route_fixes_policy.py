"""Pool contributions and OpenAI key rotation with a session id."""
import pytest

from app import db
from app.sources import pool_policy, pool_session, zai

from ._support import grok_extra, pool_account, pool_rows, user
from .test_rotation import _chat, _ids, keys


@pytest.mark.parametrize("share", ["private", "picked"])
def test_contribution_requires_the_same_account_to_be_live_and_lent(fresh_db, share):
    alice, bob = user(), user("bob@core.test")
    live = pool_account("grok", alice, grok_extra(10))
    pool_account("grok", alice, grok_extra(10, tier="free"))
    theirs = pool_account("grok", bob, grok_extra(10))
    pool_policy.set_user_pref(bob, "grok", share="contributors")
    pool_policy.set_lending(alice, "grok", {}, {live: {"share": share, "picked": [bob]}})

    assert not pool_policy.contributes(alice, "grok")
    assert theirs not in {r["id"] for r in pool_policy.filter_credentials(pool_rows("grok"), "grok", alice)}
    assert not zai.user_has_zai(alice)


def test_an_account_override_can_contribute_despite_a_private_default(fresh_db):
    uid = user()
    cid = pool_account("grok", uid, grok_extra(10))
    pool_policy.set_user_pref(uid, "grok", share="private")
    pool_policy.set_lending(uid, "grok", {}, {cid: {"share": "contributors"}})
    assert zai.user_has_zai(uid)
    db.execute("UPDATE credentials SET pool_held_until='2999-01-01T00:00:00Z' WHERE id=?", (cid,))
    assert not zai.user_has_zai(uid)


def test_refuseless_credit_on_a_private_key_cannot_qualify_an_empty_shared_key(fresh_db):
    uid = user()
    private = pool_account("refuseless", uid, {"billing": {"available": 10}})
    pool_account("refuseless", uid, {"billing": {"available": 0}})
    pool_policy.set_user_pref(uid, "refuseless", share="everyone")
    pool_policy.set_lending(uid, "refuseless", {}, {private: {"share": "private"}})
    assert not pool_policy.contributes(uid, "refuseless")
    pool_policy.set_lending(uid, "refuseless", {}, {})
    assert pool_policy.contributes(uid, "refuseless")


@pytest.mark.parametrize("rotation", ["none", "round_robin", "every_request"])
def test_nonsticky_rotation_neither_uses_nor_replaces_an_old_pin(keys, rotation):
    sid, rows, upstream = keys
    a, b, c = _ids(rows)
    pool_session.bind(f"openai:{sid}", "fx:old", c)
    used = [_chat(sid, rows, rotation, session_id="fx:old").credential_id for _ in range(2)]
    assert used == ([a, a] if rotation == "none" else [a, b])
    assert pool_session.lookup(f"openai:{sid}", "fx:old") == c
    assert all(call.args[3]["prompt_cache_key"] == "fx:old" for call in upstream.await_args_list)
