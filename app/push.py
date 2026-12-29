"""Web Push (VAPID) for dashboard chat completions.

Each signed-in device subscribes once; a terminal root run fans a notification
out to every subscription the user owns, so a turn started on the desktop can
surface on a phone. None goes out while one of the user's pages is in front of
them (app/chat_events.py present): that page shows it in the app instead.
VAPID keys persist in data/vapid.json — regenerating them silently breaks
every existing subscription.

Payload bodies are visible on lock screens, so secret-looking material is
redacted before it leaves the server.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit, urlunsplit

from . import cron, db
from .config import ROOT, settings

logger = logging.getLogger(__name__)

_KEY_PATH = ROOT / "data" / "vapid.json"

try:
    import requests
    from pywebpush import WebPushException, webpush

    HAVE_PYWEBPUSH = True
    _session = requests.Session()
    # A push service answers; it never redirects. Following one would POST
    # to a host the allowlist never saw.
    _session.max_redirects = 0
except Exception:  # pragma: no cover - dependency missing
    webpush = None
    WebPushException = Exception
    HAVE_PYWEBPUSH = False
    _session = None

# Sends block up to their 5 s socket timeout: a pool of their own keeps
# them from taking default-executor threads the database calls need.
_send_pool = ThreadPoolExecutor(max_workers=16, thread_name_prefix="fuse-push")
# What one send may take, waiting for a free thread included.
SEND_WAIT_S = 20

_keys: dict | None = None
MAX_SUBSCRIPTIONS = 20

# Subscribing stores an endpoint this server later POSTs to. Web Push
# endpoints always come from the browser's configured push service, so a
# closed allowlist is exact: anything else is SSRF bait.
_PUSH_HOSTS = frozenset({
    "fcm.googleapis.com",
    "android.googleapis.com",
    "updates.push.services.mozilla.com",
    "push.apple.com",
})
_PUSH_HOST_SUFFIXES = (
    ".push.apple.com",
    ".notify.windows.com",
    ".push.windows.net",
)

_SECRET_RES = (
    re.compile(r"-----BEGIN[ A-Z]*PRIVATE KEY-----[\s\S]*?(?:-----END[ A-Z]*PRIVATE KEY-----|$)"),
    re.compile(r"(?i)\b(authorization|api[-_ ]?key|secret|token|password|passwd|private[-_ ]?key)\b\s*[:=]\s*\S+"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{16,}"),
    re.compile(r"\b(?:sk|rk|pk)-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\b"),
    re.compile(r"\b[0-9a-fA-F]{32,}\b"),
    re.compile(r"(?<![A-Za-z0-9+/=_-])[A-Za-z0-9+/=_-]{40,}={0,2}(?![A-Za-z0-9+/=_-])"),
)


def push_endpoint(endpoint) -> str:
    """The endpoint rebuilt from its parsed parts when it is a browser push
    service, else ''. Only the rebuilt form is stored and POSTed to."""
    if not isinstance(endpoint, str) or not endpoint.startswith("https://") or len(endpoint) > 2048:
        return ""
    # urlsplit and requests disagree on backslashes and userinfo:
    # 'https://10.0.0.1\\@fcm.googleapis.com/' is fcm to one and 10.0.0.1 to
    # the other. Real endpoints are plain ASCII with neither.
    if not endpoint.isascii() or any(c in "\\@" or c.isspace() or not c.isprintable() for c in endpoint):
        return ""
    try:
        parts = urlsplit(endpoint)
        host = (parts.hostname or "").lower().rstrip(".")
        port = parts.port
    except ValueError:
        return ""
    if port not in (None, 443):
        return ""
    if not (host in _PUSH_HOSTS or any(host.endswith(suffix) for suffix in _PUSH_HOST_SUFFIXES)):
        return ""
    return urlunsplit(("https", host, parts.path or "/", parts.query, ""))


def valid_endpoint(endpoint) -> bool:
    """Only browser push services may be stored and POSTed to."""
    return bool(push_endpoint(endpoint))


def _redact_secrets(text: str) -> str:
    out = text or ""
    for pattern in _SECRET_RES:
        out = pattern.sub("[redacted]", out)
    return out


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _load_keys() -> dict | None:
    """None = no file yet (safe to generate). {} = file exists but is corrupt."""
    if settings.vapid_private_key and settings.vapid_public_key:
        return {"private_key": settings.vapid_private_key, "public_key": settings.vapid_public_key}
    if not _KEY_PATH.exists():
        return None
    try:
        raw = json.loads(_KEY_PATH.read_text())
    except Exception:
        raw = None
    if isinstance(raw, dict) and isinstance(raw.get("private_key"), str) and isinstance(raw.get("public_key"), str):
        return raw
    # Corrupt/torn file: never mint replacements — regenerating silently
    # breaks every existing subscription. Keep the file for repair from
    # backup and disable push until an operator intervenes.
    logger.critical(
        "VAPID key file %s is unreadable; push notifications are DISABLED. "
        "Restore this file from backup (do not delete it) to recover subscriptions.",
        _KEY_PATH,
    )
    return {}


def _atomic_write_keys(keys: dict) -> None:
    _KEY_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = _KEY_PATH.with_name(_KEY_PATH.name + ".tmp")
    data = json.dumps(keys).encode()
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, _KEY_PATH)
    dir_fd = os.open(_KEY_PATH.parent, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)
    os.chmod(_KEY_PATH, 0o600)


def _generate_keys() -> dict | None:
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec

        priv = ec.generate_private_key(ec.SECP256R1())
        raw = priv.private_numbers().private_value.to_bytes(32, "big")
        pub = priv.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
        )
        keys = {"private_key": _b64url(raw), "public_key": _b64url(pub)}
        _atomic_write_keys(keys)
        return keys
    except Exception:
        logger.exception("VAPID key generation failed")
        return None


def vapid_public_key() -> str:
    global _keys
    if _keys is None:
        loaded = _load_keys()
        if loaded == {}:
            # Corrupt file: cache the sentinel so we do not spam the log, and
            # never fall through to generation.
            _keys = {}
            return ""
        _keys = loaded or (_generate_keys() or {})
    return _keys.get("public_key") or "" if isinstance(_keys, dict) else ""


def ready() -> bool:
    if not HAVE_PYWEBPUSH or not vapid_public_key():
        return False
    if not _subject():
        # Push services reject or drop VAPID claims without a reachable
        # contact; sending anyway only accumulates dead subscriptions.
        return False
    return True


def _subject() -> str:
    try:
        host = urlsplit(settings.public_base_url or "").hostname
        if host:
            return f"mailto:alerts@{host}"
    except Exception:
        pass
    return ""


def count_for(user_id: int) -> int:
    row = db.fetchone("SELECT COUNT(*) AS n FROM push_subscriptions WHERE user_id=?", (user_id,))
    return int(row["n"]) if row else 0


def owns(user_id: int, endpoint: str) -> bool:
    """Asked by every page load of a subscribed browser, so a yes also marks
    the subscription seen: the cap evicts the devices longest unused."""
    endpoint = push_endpoint(endpoint)
    with db.tx() as conn:
        if conn.execute(
            "SELECT 1 FROM push_subscriptions WHERE user_id=? AND endpoint=?", (user_id, endpoint)
        ).fetchone() is None:
            return False
        conn.execute("UPDATE push_subscriptions SET seen_at=? WHERE user_id=? AND endpoint=?",
                     (db.now(), user_id, endpoint))
    return True


def subscriptions_for(user_id: int) -> list:
    return db.fetchall(
        "SELECT id, endpoint, p256dh, auth FROM push_subscriptions WHERE user_id=?",
        (user_id,),
    )


def save_subscription(user_id: int, endpoint: str, p256dh: str, auth: str, user_agent: str = "") -> None:
    """Store a device subscription. Raises ValueError when the endpoint is not
    a push service. An endpoint registered to another account moves to this
    one: only the browser holding the subscription knows it, and that browser
    is now signed in here."""
    endpoint = push_endpoint(endpoint)
    if not endpoint:
        raise ValueError("endpoint is not a supported push service")
    now = db.now()
    with db.tx() as conn:
        conn.execute(
            """INSERT INTO push_subscriptions (user_id, endpoint, p256dh, auth, user_agent, created_at, seen_at)
               VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(endpoint) DO UPDATE SET
                 user_id=excluded.user_id, p256dh=excluded.p256dh, auth=excluded.auth,
                 user_agent=excluded.user_agent, seen_at=excluded.seen_at""",
            (user_id, endpoint, p256dh, auth, user_agent, now, now),
        )
        rows = conn.execute(
            "SELECT id FROM push_subscriptions WHERE user_id=? ORDER BY COALESCE(seen_at, created_at) DESC, id DESC",
            (user_id,),
        ).fetchall()
        drop = [int(r["id"]) for r in rows[MAX_SUBSCRIPTIONS:]]
        if drop:
            conn.execute(
                f"DELETE FROM push_subscriptions WHERE id IN ({','.join('?' * len(drop))})",
                tuple(drop),
            )


def remove_subscription(user_id: int, endpoint: str) -> None:
    # Rows hold the rebuilt form; the raw one catches rows from before it.
    db.execute(
        "DELETE FROM push_subscriptions WHERE user_id=? AND endpoint IN (?,?)",
        (user_id, endpoint, push_endpoint(endpoint)),
    )


def remove_others(user_id: int, keep: str = "") -> None:
    """A password change signs every other session out; their devices must
    stop receiving chat titles and reply previews too."""
    db.execute("DELETE FROM push_subscriptions WHERE user_id=? AND endpoint NOT IN (?,?)",
               (user_id, keep or "", push_endpoint(keep)))


def _send_one(row, payload: str) -> bool:
    # Rows stored before the endpoint check tightened are never POSTed to.
    if push_endpoint(row["endpoint"]) != row["endpoint"]:
        return False
    try:
        webpush(
            subscription_info={
                "endpoint": row["endpoint"],
                "keys": {"p256dh": row["p256dh"], "auth": row["auth"]},
            },
            data=payload,
            vapid_private_key=(_keys or {}).get("private_key") or "",
            vapid_claims={"sub": _subject()},
            # The caller's wait_for cannot stop this worker thread: without a
            # socket timeout a stalled endpoint pins a shared executor slot.
            timeout=5,
            requests_session=_session,
        )
        db.execute(
            "UPDATE push_subscriptions SET last_push_at=? WHERE id=?",
            (db.now(), row["id"]),
        )
        return True
    except WebPushException as exc:
        response = getattr(exc, "response", None)
        status = getattr(response, "status_code", None)
        if status in (404, 410):
            db.execute("DELETE FROM push_subscriptions WHERE endpoint=?", (row["endpoint"],))
        else:
            logger.warning("Web push rejected for subscription %s (status %s)", row["id"], status)
        return False
    except Exception as exc:
        logger.warning("Web push failed for subscription %s: %s", row["id"], type(exc).__name__)
        return False


async def _send_bounded(row: dict, payload: str) -> bool:
    try:
        loop = asyncio.get_running_loop()
        return bool(await asyncio.wait_for(loop.run_in_executor(_send_pool, _send_one, row, payload), SEND_WAIT_S))
    except TimeoutError:
        logger.warning("Web push dropped for subscription %s: not sent within %s s", row["id"], SEND_WAIT_S)
        return False
    except Exception:
        return False


def _push_allowed(user_id: int) -> bool:
    """Honor saved push opt-outs and quiet hours without creating a profile."""
    row = db.fetchone("SELECT settings FROM assistant_profiles WHERE user_id=?", (user_id,))
    if row is None:
        return True
    try:
        prefs = json.loads(row["settings"] or "{}")
    except (TypeError, ValueError):
        return True
    if not isinstance(prefs, dict):
        return True
    features = prefs.get("features")
    if isinstance(features, dict) and not features.get("push", True):
        return False
    quiet = prefs.get("quiet")
    if not quiet or quiet["from"] == quiet["to"]:
        return True
    start, end = quiet["from"], quiet["to"]
    now = cron.utcnow().astimezone(cron.parse_tz(quiet.get("timezone", "UTC"))).strftime("%H:%M")
    return not (start <= now < end) if start < end else end <= now < start


async def notify_user(user_id: int, payload: dict) -> int:
    """Fan one payload to every device concurrently; never raises."""
    if not ready():
        return 0
    body = json.dumps(payload)
    try:
        if not await asyncio.to_thread(_push_allowed, user_id):
            return 0
        rows = [dict(row) for row in await asyncio.to_thread(subscriptions_for, user_id)]
    except Exception:
        # Fired from a bare task: an escaping error would only be an
        # unretrieved-exception warning, and the docstring promises none.
        logger.exception("Push subscriptions lookup failed for user %s", user_id)
        return 0
    results = await asyncio.gather(*(_send_bounded(row, body) for row in rows))
    return sum(1 for ok in results if ok)


async def _thread_ref(thread_id) -> tuple[str, str] | None:
    """(redacted title, public id) of a thread, or None when it is gone."""
    try:
        thread = await asyncio.to_thread(db.fetchone, "SELECT title, public_id FROM chat_threads WHERE id=?", (thread_id,))
    except Exception:
        thread = None
    if thread is None:
        return None
    public = thread["public_id"] or ""
    if not public:
        try:
            from . import chats

            public = await asyncio.to_thread(chats.public_id_for, thread_id) or ""
        except Exception:
            public = ""
    return _redact_secrets((thread["title"] or "").strip()), public


async def notify_run_done(user_id: int, thread_id, status: str, content: str = "", error: str = "") -> int:
    ref = await _thread_ref(thread_id)
    if ref is None:
        return 0
    title, public = ref
    from . import chat_events

    # Someone at a Fuse window has it there: the chat itself, or its card.
    if chat_events.present(user_id):
        return 0
    if status == "failed":
        body = _redact_secrets(error or "Generation failed.")
    else:
        body = " ".join(_redact_secrets(str(content or "")).split())
    return await notify_user(
        user_id,
        {
            "title": (f"Fuse: {title}" if title else "Fuse")[:140],
            "body": (body or "Reply finished.")[:220],
            "url": "/chat" + (f"?t={public}" if public else ""),
            "threadId": public,
            "status": status,
        },
    )


async def notify_permission(user_id: int, thread_id, ask: dict) -> int:
    """A permission card waits for an answer it gets only while someone is
    looking: tell every device, or the ask times out unseen."""
    ref = await _thread_ref(thread_id)
    if ref is None:
        return 0
    title, public = ref
    from . import chat_events

    # Asks are drawn only in their own chat: any other window still needs telling.
    if chat_events.present(user_id, public):
        return 0
    if ask.get("perm_kind") == "history":
        what = "search and read chat history for this turn"
    elif ask.get("perm_kind") == "memory":
        what = "confirm a memory change"
    elif ask.get("perm_kind") == "skill":
        what = f"load skill {ask.get('command') or ''}"
    elif ask.get("perm_kind") == "env":
        what = f"use secret {ask.get('path') or ''}"
    else:
        what = " ".join(str(ask.get("description") or ask.get("command") or ask.get("path") or ask.get("tool") or "").split())
    host = str(ask.get("host") or "").strip()
    body = _redact_secrets(f"Needs approval: {what}" + (f" on {host}" if host else ""))
    return await notify_user(
        user_id,
        {
            "title": (f"Fuse: {title}" if title else "Fuse")[:140],
            "body": body[:220],
            "url": "/chat" + (f"?t={public}" if public else ""),
            "threadId": public,
            "status": "permission",
        },
    )
