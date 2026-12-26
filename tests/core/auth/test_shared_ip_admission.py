"""Shared proxies: successful checks do not count as guesses."""
import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor

from app import accounts, api
from app.config import settings
from app.web import deps
from tests.core.auth._support import PASSWORD, login, sign_in
from tests.core.auth.test_api_keys import _call, served
from tests.core.helpers import make_user, quick_user


def test_shared_address_preserves_per_user_api_limits(web, served, monkeypatch):
    monkeypatch.setattr(settings, "api_rate_per_minute", 1)
    for n in range(6):
        key = accounts.create_api_key(quick_user(f"u{n}@core.test"), "ci")
        assert _call(web, key).status_code == 200
        assert _call(web, key).status_code == 429


def test_api_failures_reserve_the_last_guess_before_key_lookup(web, served, monkeypatch):
    monkeypatch.setattr(settings, "api_rate_per_minute", 1)
    for n, key in enumerate((None, "invalid", "unknown")):
        web.headers["x-forwarded-for"] = f"203.0.113.{n + 1}"
        assert _call(web, key).status_code == 401
    checking, release = threading.Event(), threading.Event()

    def lookup(token):
        assert token == "last"
        checking.set()
        assert release.wait(5)

    monkeypatch.setattr(accounts, "user_by_api_key", lookup)
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(_call, web, "last")
        try:
            assert checking.wait(5)
            assert _call(web, "concurrent").status_code == 429
        finally:
            release.set()
        assert pending.result().status_code == 401
    assert _call(web, "late").status_code == 429


def test_shared_address_counts_failed_sign_ins_not_successes(web, monkeypatch):
    monkeypatch.setattr(settings, "auth_rate_per_minute", 2)
    for n in range(4):
        email = f"u{n}@core.test"
        make_user(email)
        assert login(web, email).status_code == 303
    for n in range(2):
        web.headers["x-forwarded-for"] = f"203.0.113.{n + 1}"
        assert login(web, f"u{n}@core.test", "incorrect").status_code == 401
    assert login(web, email).status_code == 429


def test_dashboard_validates_large_json_off_loop_with_the_same_strict_rules(web, monkeypatch):
    sign_in(web, make_user())
    validate = deps._validate_json_unicode
    on_loop = []

    def observe(value, depth=0):
        if not depth:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                on_loop.append(False)
            else:
                on_loop.append(True)
        return validate(value, depth)

    monkeypatch.setattr(deps, "_validate_json_unicode", observe)
    path = "/account/vault/unlock"
    assert web.post(path, json={"password": PASSWORD}).status_code == 200
    big = "x" * (api._LARGE_BODY + 1)
    assert web.post(path, json={"password": PASSWORD, "padding": big}).status_code == 200
    bad = web.post(path, content=b'{"padding":"' + big.encode() + b'\\ud800"}')
    assert bad.status_code == 400 and bad.json()["detail"] == "Invalid JSON"
    assert on_loop == [True, False, False]
