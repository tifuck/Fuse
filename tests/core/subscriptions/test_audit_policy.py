"""Delayed provider replies must not supersede a user's new sign-in."""
from unittest.mock import AsyncMock, Mock

import pytest

from app.providers import auth_flows, logins
from app.sources import antigravity, claude
from tests.core.auth._support import sign_in, web_client

from ._support import user


@pytest.mark.parametrize("kind,provider", [("claude", claude), ("antigravity", antigravity)])
@pytest.mark.parametrize("restart", [False, True])
def test_paste_completion_cannot_link_after_cancel_or_restart(fresh_db, monkeypatch, kind, provider, restart):
    uid = user()
    logins.put(uid, kind, {"verifier": "first", "state": "one"})

    async def exchange(*args):
        logins.drop(uid, kind)
        if restart:
            logins.put(uid, kind, {"verifier": "next", "state": "two"})
        return {"access_token": "test-token"}

    monkeypatch.setattr(provider, "exchange_code", AsyncMock(side_effect=exchange))
    monkeypatch.setattr(claude, "fetch_profile", AsyncMock(return_value={}))
    monkeypatch.setattr(antigravity, "fetch_userinfo", AsyncMock(return_value={}))
    monkeypatch.setattr(antigravity, "load_code_assist", AsyncMock(return_value=(200, {})))
    monkeypatch.setattr(antigravity, "_session_start", AsyncMock())
    monkeypatch.setattr(provider, "store_tokens", Mock(return_value=1))
    with web_client() as web:
        sign_in(web, uid)
        result = web.post(f"/sources/{kind}/complete", data={"code": "test-code#one"}, follow_redirects=False)
    assert result.status_code == 303
    provider.exchange_code.assert_awaited_once()
    provider.store_tokens.assert_not_called()
    assert (logins.get(uid, kind) or {}).get("state") == ("two" if restart else None)


def test_terminal_poll_does_not_remove_a_new_device_attempt(fresh_db):
    uid = user()
    old = logins.put(uid, "kimi", {"device_code": "first"})
    new = logins.put(uid, "kimi", {"device_code": "second"})
    auth_flows.device_step(uid, "kimi", "Kimi", old, {"error": "expired_token"})
    assert logins.get(uid, "kimi") == new
