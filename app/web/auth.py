from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.background import BackgroundTask

from .. import accounts, chat_events, vault
from ..crypto import run_password_work
from ..security import ensure_csrf
from .deps import (
    DEVICE_COOKIE,
    _auth_failed,
    _auth_limited,
    _chat_auth,
    _clear_vault_cookie,
    _json_object,
    _set_vault_cookie,
    _stash_key_reveal,
    current_user,
    logger,
    render,
    require_user,
    safe_next,
    set_device_cookie,
)

router = APIRouter()

@router.get("/login", response_class=HTMLResponse)
def login_get(request: Request):
    target = safe_next(request.query_params.get("next"))
    if current_user(request):
        return RedirectResponse(target, status_code=303)
    return render(request, "login.html", error=None, next=target)


@router.post("/login")
async def login_post(request: Request, email: str = Form(), password: str = Form(), next: str = Form("")):
    target = safe_next(next)
    # No account has a longer address (normalize_email), and none reaches the limiter.
    if len(email.strip()) > 254:
        return render(request, "login.html", error="Email or password is wrong.", next=target, status_code=401)
    # A device cookie counts only for the account it was issued to.
    device_uid = None
    if request.cookies.get(DEVICE_COOKIE):
        known = await asyncio.to_thread(accounts.user_by_email, email)
        device_uid = known["id"] if known else None
    if _auth_limited(request, email, device_uid):
        return render(request, "login.html", error="Too many attempts. Try again in a minute.", next=target, status_code=429)
    # scrypt is ~300 ms of CPU: off the event loop, or every guess stalls the site.
    user = await run_password_work(accounts.login, email, password)
    if not user:
        _auth_failed(request, email, device_uid)
        return render(request, "login.html", error="Email or password is wrong.", next=target, status_code=401)
    accounts.start_session(request.session, user)
    request.session.pop("csrf", None)
    ensure_csrf(request)
    resp = set_device_cookie(RedirectResponse(target, status_code=303), user["id"])
    try:
        await run_password_work(vault.unlock, user["id"], password)
        await asyncio.to_thread(_set_vault_cookie, resp, request, user["id"])
    except Exception:
        logger.exception("vault unlock after login failed")
    return resp


_REGISTER_CLOSED = "User registration is disabled."


def _register_page(request: Request, *, invite: str, setup: str, error=None, status_code: int = 200):
    return render(request, "register.html", error=error, status_code=status_code, invite=invite[:128],
                  setup=setup[:128], setup_needed=accounts.needs_setup())


@router.get("/register", response_class=HTMLResponse)
def register_get(request: Request):
    if current_user(request):
        return RedirectResponse("/chat", status_code=303)
    return _register_page(request, invite=request.query_params.get("invite", ""),
                          setup=request.query_params.get("setup", ""))


@router.post("/register")
async def register_post(request: Request, email: str = Form(), password: str = Form(), invite: str = Form(""),
                        setup: str = Form("")):
    if len(email.strip()) > 254:
        return _register_page(request, invite=invite, setup=setup, error="Enter a valid email address.",
                              status_code=400)
    if _auth_limited(request):
        return _register_page(request, invite=invite, setup=setup,
                              error="Too many attempts. Try again in a minute.", status_code=429)
    try:
        user = await run_password_work(accounts.register, email, password, invite[:128], setup[:128])
    except ValueError as exc:
        mapped = {
            "email": ("Enter a valid email address.", 400),
            "password": ("Password must be between 8 and 256 characters.", 400),
            "exists": ("An account with that email already exists.", 409),
            "closed": (_REGISTER_CLOSED, 403),
            "setup": ("The setup token is wrong. It is in data/setup-token on the server.", 403),
        }.get(str(exc))
        if mapped is None:
            raise
        error, status = mapped
        return _register_page(request, invite=invite, setup=setup, error=error, status_code=status)
    accounts.start_session(request.session, user)
    request.session.pop("csrf", None)
    ensure_csrf(request)
    resp = RedirectResponse("/chat", status_code=303)
    try:
        await run_password_work(vault.unlock, user["id"], password)
        await asyncio.to_thread(_set_vault_cookie, resp, request, user["id"])
    except Exception:
        logger.exception("vault unlock after register failed")
    _stash_key_reveal(request, user["id"], user["new_key"])
    return resp


@router.post("/logout")
async def logout(request: Request):
    # A cookie that no longer signs in (revoked, a changed password) must not
    # close the account's live sessions; it is only cleared.
    user = await asyncio.to_thread(accounts.session_user, request.session)
    if user:
        uid = user["id"]
        await asyncio.to_thread(accounts.revoke_session, request.session)
        await chat_events.close_session(uid, request.session.get("csrf"))
        try:
            from .. import host_events
            await host_events.close_session(uid, request.session.get("sid"))
        except Exception:
            logger.exception("host events close on logout failed")
        try:
            from .. import terminal

            # This sign-in's terminals, and every SSH one: the vault locks
            # and the pooled connections close below.
            await terminal.close_where(uid, "logout", login=request.session.get("sid") or "")
            await terminal.close_where(uid, "vault_locked", transport="ssh")
        except Exception:
            logger.exception("terminal close on logout failed")
        try:
            from .. import push

            # The signing-out device's push subscription (static/notifications.js
            # adds it to the form): its alerts stop even if the browser never
            # unsubscribes.
            endpoint = (await request.form()).get("push_endpoint")
            if isinstance(endpoint, str) and 0 < len(endpoint) <= 2048:
                await asyncio.to_thread(push.remove_subscription, uid, endpoint)
        except Exception:
            logger.exception("push unsubscribe on logout failed")
        vault.lock(uid)
        # Connector sockets stay up: device tokens are not session credentials
        # (they reconnect at once), and dropping them cancelled jobs other
        # sessions' runs had in flight.
        try:
            from .. import ssh_pool
            await ssh_pool.close_user(uid)
        except Exception:
            logger.exception("ssh pool drain on logout failed")
    request.session.clear()
    resp = RedirectResponse("/login", status_code=303)
    _clear_vault_cookie(resp)
    return resp


@router.post("/account/password")
async def account_password(request: Request):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    if _auth_limited(request, user["id"], user["id"]):
        raise HTTPException(429, "Too many attempts. Try again in a minute.")
    raw = await _json_object(request)
    old = raw.get("old_password")
    new = raw.get("new_password")
    if not isinstance(old, str) or not isinstance(new, str):
        raise HTTPException(400, "invalid password")
    try:
        await run_password_work(accounts.change_password, user["id"], old, new)
    except ValueError as exc:
        code = str(exc)
        if code == "auth":
            _auth_failed(request, user["id"], user["id"])
            raise HTTPException(401, "Current password is wrong.") from None
        if code == "password":
            raise HTTPException(400, "Password must be between 8 and 256 characters.") from None
        if code == "vault":
            raise HTTPException(500, "Password was not changed: your account vault could not be decrypted.") from None
        raise HTTPException(400, "Password could not be changed.") from None
    from .. import host_events, push

    keep = raw.get("keep_endpoint")
    await asyncio.to_thread(push.remove_others, user["id"], keep if isinstance(keep, str) and len(keep) <= 2048 else "")

    async def _reauth_sockets():
        # After the response, so this browser already holds its re-stamped
        # cookie when its sockets reconnect; revoked cookies then get 4401.
        await chat_events.reauth_user(user["id"])
        await host_events.close_user(user["id"], code=1012)
        from .. import terminal

        await terminal.close_where(user["id"], "password")

    resp = JSONResponse({"ok": True}, background=BackgroundTask(_reauth_sockets))
    request.session["ph"] = accounts.password_fingerprint(await asyncio.to_thread(accounts.get_user, user["id"]))
    await asyncio.to_thread(_set_vault_cookie, resp, request, user["id"])
    return resp


@router.post("/account/vault/unlock")
async def account_vault_unlock(request: Request):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    if _auth_limited(request, user["id"], user["id"]):
        raise HTTPException(429, "Too many attempts. Try again in a minute.")
    raw = await _json_object(request)
    password = raw.get("password")
    if not isinstance(password, str) or not password:
        raise HTTPException(400, "password required")
    try:
        await run_password_work(accounts.unlock_vault, user["id"], password)
    except ValueError as exc:
        if str(exc) == "vault":
            raise HTTPException(500, "Your account vault could not be decrypted.") from None
        _auth_failed(request, user["id"], user["id"])
        raise HTTPException(401, "Password is wrong.") from None
    resp = JSONResponse({"ok": True, "vault": "unlocked"})
    await asyncio.to_thread(_set_vault_cookie, resp, request, user["id"])
    return resp

