import hashlib
import hmac
import json
import logging
import os
import secrets
import shutil
import time
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from .database_errors import IntegrityError

from . import db
from .config import ROOT, settings
from .plan_usage.capture import capture as capture_quota
from .crypto import DecryptionError, decrypt, encrypt, hash_password, password_needs_rehash, verify_password
from .vault import VaultError, create_wrapped_dek, rewrap as vault_rewrap, unlock as vault_unlock

logger = logging.getLogger(__name__)

_DUMMY_HASH: str | None = None
# While no account exists, /register needs this one-time token (written at
# boot, removed by the first registration): a fresh public install is
# reachable before its operator signs up, and the first account is admin.
SETUP_TOKEN_FILE = ROOT / "data" / "setup-token"
_CRYPTO_SENTINEL_KEY = "credential_crypto_sentinel_v1"
_CRYPTO_SENTINEL_VALUE = "fuse-credential-crypto-v1"


class CredentialDataError(RuntimeError):
    """Stored credential data is malformed rather than merely absent."""


def key_hash(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def mint_api_key() -> str:
    return "sk-" + secrets.token_urlsafe(24)


def _dummy_hash() -> str:
    global _DUMMY_HASH
    if _DUMMY_HASH is None:
        _DUMMY_HASH = hash_password(secrets.token_urlsafe(16))
    return _DUMMY_HASH


def normalize_email(email: str) -> str:
    email = (email or "").strip().lower()
    if not email or len(email) > 254 or " " in email or email.count("@") != 1:
        raise ValueError("email")
    local, domain = email.split("@", 1)
    if not local or not domain or "." not in domain:
        raise ValueError("email")
    if domain.startswith(".") or domain.endswith(".") or ".." in domain:
        raise ValueError("email")
    return email


def password_fingerprint(user: dict) -> str:
    """Bound into the session cookie: the account's security stamp, or (unset)
    a hash of the stored password hash. A password change or reset sets a new
    stamp, which invalidates every session minted before it; a transparent
    rehash keeps the old value as the stamp, so sessions survive it."""
    return user.get("session_stamp") or hashlib.sha256(str(user["password_hash"]).encode()).hexdigest()[:32]


def _invite_hash(token: str) -> str:
    return hashlib.sha256(str(token or "").encode()).hexdigest()


def needs_setup() -> bool:
    return db.fetchone("SELECT 1 AS one FROM users LIMIT 1") is None


def ensure_setup_token() -> str | None:
    """The setup token while no account exists (made on first call, 0600);
    None, and the file removed, once one does."""
    if not needs_setup():
        SETUP_TOKEN_FILE.unlink(missing_ok=True)
        return None
    try:
        token = SETUP_TOKEN_FILE.read_text().strip()
    except FileNotFoundError:
        token = ""
    if not token:
        token = secrets.token_urlsafe(24)
        SETUP_TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = SETUP_TOKEN_FILE.with_name(SETUP_TOKEN_FILE.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as handle:
            handle.write(token + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, SETUP_TOKEN_FILE)
        dir_fd = os.open(SETUP_TOKEN_FILE.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    os.chmod(SETUP_TOKEN_FILE, 0o600)
    return token


def _setup_matches(given: str) -> bool:
    try:
        expected = SETUP_TOKEN_FILE.read_text().strip()
    except OSError:
        return False
    return bool(expected) and hmac.compare_digest(expected.encode(), str(given or "").strip().encode())


def create_user(email: str, password: str, *, admin: bool | None = None, require_invite: bool = False,
                invite: str = "", setup: str | None = None) -> dict:
    email = normalize_email(email)
    if len(password) < 8 or len(password) > 256:
        raise ValueError("password")
    raw = mint_api_key()
    with db.tx() as conn:
        n = conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"]
        if n == 0 and conn.execute("SELECT 1 AS one FROM schema_meta WHERE key='first_user_claimed'").fetchone():
            # The claim outlived its account (users emptied by hand, a partial
            # restore). Only a setup-token registration may claim it again: the
            # row lock serializes those, and the locking count reads past this
            # transaction's snapshot.
            if setup is None:
                n = 1
            else:
                conn.execute("SELECT value FROM schema_meta WHERE key='first_user_claimed' FOR UPDATE")
                n = conn.execute("SELECT COUNT(*) AS n FROM users FOR UPDATE").fetchone()["n"]
        elif n == 0:
            # Snapshot reads let two concurrent first registrations both see an
            # empty users table; the sentinel insert serializes the claim so
            # only one wins first-admin/open-registration.
            try:
                conn.execute("INSERT INTO schema_meta(key, value) VALUES('first_user_claimed', ?)", (db.now(),))
            except IntegrityError:
                n = 1
        if setup is not None and n == 0 and not _setup_matches(setup):
            raise ValueError("setup")
        if require_invite:
            open_reg = settings.allow_register or n == 0
            # Knowing an invited address is not an invitation: the single-use
            # token from the admin's invite link must match too.
            expired = (datetime.now(timezone.utc) - timedelta(days=settings.invite_ttl_days)).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
            consumed = conn.execute(
                "DELETE FROM registration_whitelist WHERE email=? AND token_hash<>'' AND token_hash=? AND created_at>=?",
                (email, _invite_hash(invite), expired),
            )
            if not open_reg and consumed.rowcount == 0:
                raise ValueError("closed")
        if admin is True:
            is_admin = 1
        elif admin is False:
            is_admin = 0
        else:
            is_admin = 1 if n == 0 else 0
        salt, wrapped, params = create_wrapped_dek(password)
        try:
            conn.execute(
                """INSERT INTO users (email, password_hash, is_admin, created_at, vault_salt, wrapped_dek, vault_kdf)
                   VALUES (?,?,?,?,?,?,?)""",
                (email, hash_password(password), is_admin, db.now(), salt, wrapped, params),
            )
        except IntegrityError:
            raise ValueError("exists") from None
        uid = db.last_id(conn)
        conn.execute(
            "INSERT INTO api_keys (user_id, name, prefix, key_hash, created_at) VALUES (?,?,?,?,?)",
            (uid, "default", raw[:9], key_hash(raw), db.now()),
        )
    user = dict(get_user(uid))
    user["new_key"] = raw
    return user


def register(email: str, password: str, invite: str = "", setup: str = "") -> dict:
    try:
        user = create_user(email, password, require_invite=True, invite=invite, setup=setup)
    except ValueError:
        verify_password((password or "x")[:256], _dummy_hash())
        raise
    if user["is_admin"]:
        SETUP_TOKEN_FILE.unlink(missing_ok=True)
    return user


def list_whitelist():
    return db.fetchall("SELECT id, email, created_at FROM registration_whitelist ORDER BY id")


def add_whitelist(email: str) -> tuple[str, str]:
    """List an email and return (email, invite token). Only the token's hash
    is stored; the admin hands the invite link to that person."""
    email = normalize_email(email)
    if user_by_email(email):
        raise ValueError("exists")
    token = secrets.token_urlsafe(24)
    try:
        db.execute(
            "INSERT INTO registration_whitelist (email, created_at, token_hash) VALUES (?,?,?)",
            (email, db.now(), _invite_hash(token)),
        )
    except IntegrityError:
        raise ValueError("listed") from None
    return email, token


def remove_whitelist(invite_id: int) -> bool:
    result = db.execute("DELETE FROM registration_whitelist WHERE id=?", (invite_id,))
    return result.rowcount > 0


def get_user(uid: int):
    return db.fetchone("SELECT * FROM users WHERE id=?", (uid,))


def start_session(session, user) -> None:
    """Stamp a fresh sign-in: a random id logout can revoke server-side (the
    cookie itself is client-side, so a copy outlives clearing it) and the
    sign-in time the absolute lifetime runs from."""
    session["uid"] = user["id"]
    session["ph"] = password_fingerprint(user)
    session["sid"] = secrets.token_urlsafe(18)
    session["iat"] = int(time.time())


def _session_max_age() -> int:
    return settings.session_max_age_days * 86400


def session_user(session):
    """The user a session cookie still authenticates, or None. Sessions are
    bound to the password hash, so a password change logs out every cookie
    issued before it (HTTP and WebSocket alike); logout revokes the session's
    id, and none outlives session_max_age_days from sign-in. A session without
    a stamp or id (minted before they existed) must sign in again."""
    uid, stamp, sid = session.get("uid"), session.get("ph"), session.get("sid")
    if not uid or not stamp or not isinstance(sid, str) or not sid:
        return None
    try:
        issued = int(session.get("iat"))
    except (TypeError, ValueError):
        return None
    now = time.time()
    if issued > now + 60 or now - issued > _session_max_age():
        return None
    user = db.fetchone(
        "SELECT u.*, EXISTS(SELECT 1 FROM session_revocations WHERE sid=?) AS session_revoked"
        " FROM users u WHERE u.id=?",
        (sid, uid),
    )
    if not user:
        return None
    revoked = user.pop("session_revoked")
    if stamp != password_fingerprint(user):
        return None
    if revoked:
        return None
    return user


def revoke_session(session) -> None:
    """Logout: the session id stops authenticating everywhere, including
    copies of the cookie. The row is kept only until the session would have
    expired anyway."""
    sid = session.get("sid")
    if not isinstance(sid, str) or not sid:
        return
    try:
        issued = int(session.get("iat"))
    except (TypeError, ValueError):
        issued = int(time.time())
    now = int(time.time())
    with db.tx() as conn:
        conn.execute("DELETE FROM session_revocations WHERE expires_at<?", (now,))
        conn.execute(
            "INSERT OR IGNORE INTO session_revocations(sid, expires_at) VALUES (?, ?)",
            (sid, max(issued, now) + _session_max_age()),
        )


def user_by_email(email: str):
    return db.fetchone("SELECT * FROM users WHERE email=?", (email.strip().lower(),))


def login(email: str, password: str):
    if len(password) > 256:
        return None
    row = user_by_email(email)
    stored = row["password_hash"] if row else _dummy_hash()
    if not verify_password(password, stored) or not row:
        if row and password_needs_rehash(stored):
            # An old, cheaper hash must not time apart from an unknown email.
            verify_password(password, _dummy_hash())
        return None
    if password_needs_rehash(stored):
        # Pin the current fingerprint as the stamp: other devices stay signed in.
        db.execute("UPDATE users SET password_hash=?, session_stamp=? WHERE id=? AND password_hash=?",
                   (hash_password(password), password_fingerprint(row), row["id"], stored))
        row = get_user(row["id"])
    return row


def change_password(user_id: int, old_password: str, new_password: str) -> None:
    try:
        vault_rewrap(user_id, old_password, new_password)
    except DecryptionError as exc:
        raise ValueError("vault") from exc
    except VaultError as exc:
        raise ValueError(str(exc) or "password") from exc


def reset_password(email: str, new_password: str) -> list[str]:
    """Operator recovery for a forgotten password (scripts/reset_password.py).
    The vault was wrapped with the lost password, so it is dropped and the
    next sign-in makes a new one: SSH machine secrets must be entered again.
    Every session ends (a new security stamp) and every
    device's alerts stop. Returns the SSH machines that need their secret."""
    if len(new_password) < 8 or len(new_password) > 256:
        raise ValueError("password")
    with db.tx() as conn:
        row = conn.execute("SELECT id FROM users WHERE email=?", (normalize_email(email),)).fetchone()
        if row is None:
            raise ValueError("missing")
        conn.execute(
            "UPDATE users SET password_hash=?, session_stamp=?, vault_salt=NULL, wrapped_dek=NULL, vault_kdf=NULL"
            " WHERE id=?",
            (hash_password(new_password), secrets.token_hex(16), row["id"]),
        )
        conn.execute("DELETE FROM push_subscriptions WHERE user_id=?", (row["id"],))
        # Their DEK is gone with the vault, so this ciphertext can never be
        # decrypted again; an old passphrase left behind would otherwise ride
        # along with the secret entered next.
        conn.execute(
            "UPDATE user_hosts SET secret='', passphrase='' WHERE user_id=? AND auth_type<>'agent'", (row["id"],)
        )
        hosts = conn.execute(
            "SELECT alias FROM user_hosts WHERE user_id=? AND auth_type<>'agent' ORDER BY alias", (row["id"],)
        ).fetchall()
    return [host["alias"] for host in hosts]


def unlock_vault(user_id: int, password: str) -> None:
    row = get_user(user_id)
    if row is None or not verify_password(password, row["password_hash"]):
        raise ValueError("auth")
    try:
        vault_unlock(user_id, password)
    except DecryptionError as exc:
        raise ValueError("vault") from exc


# last_used_at is a coarse "recently used" marker: every /v1 request writing
# it was a commit and fsync per call.
_KEY_TOUCH_S = 60


def user_by_api_key(raw: str):
    row = db.fetchone(
        "SELECT u.*, k.id AS key_id, k.last_used_at AS key_last_used_at"
        " FROM api_keys k JOIN users u ON u.id=k.user_id WHERE k.key_hash=?",
        (key_hash(raw),),
    )
    if row:
        used = row.pop("key_last_used_at")
        recent = (datetime.now(timezone.utc) - timedelta(seconds=_KEY_TOUCH_S)).strftime("%Y-%m-%dT%H:%M:%SZ")
        if not used or used < recent:
            db.execute("UPDATE api_keys SET last_used_at=? WHERE id=?", (db.now(), row["key_id"]))
    return row


def keys_for(uid: int):
    return db.fetchall(
        """SELECT id, name, prefix, created_at, last_used_at, prompt_tokens, completion_tokens,
                  output_tokens, visible_tokens, reasoning_tokens, cached_tokens, cache_write_tokens,
                  audio_tokens, image_tokens, total_tokens,
                  requests, cost_micros, last_model, usage_updated_at
           FROM api_keys WHERE user_id=? ORDER BY id""",
        (uid,),
    )


def create_api_key(uid: int, name: str) -> str:
    name = name.strip()
    if not name or len(name) > 80 or any(ord(char) < 32 or ord(char) == 127 for char in name):
        raise ValueError("name")
    with db.tx() as conn:
        conn.execute("SELECT id FROM users WHERE id=?" + db.for_update(conn), (uid,)).fetchone()
        count = conn.execute("SELECT COUNT(*) AS n FROM api_keys WHERE user_id=?", (uid,)).fetchone()
        if int(count["n"]) >= 50:
            raise ValueError("You can have at most 50 API keys. Delete a key before creating another.")
        raw = mint_api_key()
        conn.execute(
            "INSERT INTO api_keys (user_id, name, prefix, key_hash, created_at) VALUES (?,?,?,?,?)",
            (uid, name, raw[:9], key_hash(raw), db.now()),
        )
    return raw


def delete_api_key(uid: int, key_id: int) -> bool:
    result = db.execute("DELETE FROM api_keys WHERE id=? AND user_id=?", (key_id, uid))
    return result.rowcount > 0


def list_users():
    return db.fetchall(
        """SELECT u.id, u.email, u.is_admin, u.created_at,
                  COALESCE(SUM(p.total_tokens), 0) AS total_tokens,
                  COALESCE(SUM(p.requests), 0) AS requests,
                  COALESCE(SUM(p.cost_micros), 0) AS cost_micros
           FROM users u
           LEFT JOIN provider_usage p ON p.user_id=u.id
           GROUP BY u.id
           ORDER BY u.id"""
    )


def admin_count() -> int:
    row = db.fetchone("SELECT COUNT(*) AS n FROM users WHERE is_admin=1")
    return int(row["n"] if row else 0)


def _admins_locked(conn):
    """Lock current admin rows so the last-admin check serializes against a
    concurrent demote/delete. FOR UPDATE reads the latest committed rows."""
    return conn.execute("SELECT id FROM users WHERE is_admin=1 FOR UPDATE").fetchall()


def set_admin(user_id: int, admin: bool, *, actor_id: int) -> None:
    with db.tx() as conn:
        target = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        if not target:
            raise ValueError("missing")
        if user_id == actor_id:
            raise ValueError("self")
        admins = _admins_locked(conn)
        if target["is_admin"] and not admin and len(admins) <= 1:
            raise ValueError("last_admin")
        conn.execute("UPDATE users SET is_admin=? WHERE id=?", (1 if admin else 0, user_id))


_CRED_ROLLUP_EVENT_COLS = (
    "prompt_tokens", "completion_tokens", "output_tokens", "visible_tokens", "reasoning_tokens",
    "cached_tokens", "cache_write_tokens", "total_tokens",
)


def delete_user(user_id: int, *, actor_id: int) -> str:
    with db.tx() as conn:
        target = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        if not target:
            raise ValueError("missing")
        if user_id == actor_id:
            raise ValueError("self")
        admins = _admins_locked(conn)
        if target["is_admin"] and len(admins) <= 1:
            raise ValueError("last_admin")
        email = target["email"]
        from . import endpoints

        endpoints.forget_owner(conn, user_id)
        conn.execute(
            "UPDATE credentials SET donated_by=NULL, disabled=1 WHERE donated_by=?",
            (user_id,),
        )
        # Credential rollups are SUM(usage_events); the user's events go below.
        # A locking read: the snapshot predates this point, so a plain SUM
        # would miss an event recorded since, which the DELETE then removes
        # without its rollup share. The lock also holds new ones off. The
        # forced index locks this user's events only: the planner preferred
        # usage_events_credential, which spans every user's pooled events.
        spent = conn.native(
            f"""SELECT credential_id, {", ".join(f"COALESCE(SUM({col}), 0) AS {col}" for col in _CRED_ROLLUP_EVENT_COLS)},
                       COALESCE(SUM(count_request), 0) AS requests,
                       COALESCE(SUM(COALESCE(reported_cost_micros, estimated_cost_micros)), 0) AS cost_micros,
                       COALESCE(SUM(estimated_cost_micros), 0) AS fuse_api_equiv_micros,
                       COALESCE(SUM(CASE WHEN total_tokens > 0 AND pricing_known=1 THEN 1 ELSE 0 END), 0)
                         AS fuse_priced_events,
                       COALESCE(SUM(CASE WHEN total_tokens > 0 AND pricing_known=0 THEN 1 ELSE 0 END), 0)
                         AS fuse_unpriced_events
                FROM usage_events FORCE INDEX (usage_events_user_created)
                WHERE user_id=%s AND credential_id IS NOT NULL GROUP BY credential_id FOR UPDATE""",
            (user_id,),
        ).fetchall()
        rollup_cols = (*_CRED_ROLLUP_EVENT_COLS, "requests", "cost_micros", "fuse_api_equiv_micros",
                       "fuse_priced_events", "fuse_unpriced_events")
        conn.executemany(
            f"UPDATE credentials SET {', '.join(f'{col}={col}-?' for col in rollup_cols)} WHERE id=?",
            [(*(int(row[col]) for col in rollup_cols), row["credential_id"]) for row in spent],
        )
        # Week counters hold what record_usage added since week_start. They
        # only steer routing, so a counter that drifted low stops at 0.
        week = conn.native(
            """SELECT e.credential_id, COALESCE(SUM(e.total_tokens), 0) AS week_tokens,
                      COALESCE(SUM(e.count_request), 0) AS week_requests
               FROM usage_events e FORCE INDEX (usage_events_user_created)
               JOIN credentials c ON c.id=e.credential_id
               WHERE e.user_id=%s AND e.created_at >= c.week_start GROUP BY e.credential_id FOR UPDATE""",
            (user_id,),
        ).fetchall()
        conn.executemany(
            "UPDATE credentials SET week_tokens=MAX(week_tokens-?, 0), week_requests=MAX(week_requests-?, 0) WHERE id=?",
            [(int(row["week_tokens"]), int(row["week_requests"]), row["credential_id"]) for row in week],
        )
        conn.execute("DELETE FROM registration_whitelist WHERE email=?", (email,))
        # No foreign key on command_jobs (adding one copies the large table).
        conn.execute("DELETE FROM command_jobs WHERE user_id=?", (user_id,))
        conn.execute("DELETE FROM tool_failures WHERE user_id=?", (user_id,))
        conn.execute("DELETE FROM api_keys WHERE user_id=?", (user_id,))
        conn.execute("DELETE FROM provider_usage WHERE user_id=?", (user_id,))
        conn.execute("DELETE FROM usage_events WHERE user_id=?", (user_id,))
        conn.execute("DELETE FROM usage_rollup_hourly WHERE user_id=?", (user_id,))
        if spent:
            db.invalidate_plan_estimates(conn)
        conn.execute("DELETE FROM users WHERE id=?", (user_id,))
    try:
        from . import vault

        vault.lock(user_id)
    except Exception:
        pass
    from . import command_jobs, skill_install

    try:
        command_jobs.cancel_user(user_id)
    except Exception:
        logger.exception("Could not cancel command jobs of deleted account %s", user_id)
    try:
        shutil.rmtree(skill_install.data_dir() / str(int(user_id)), ignore_errors=True)
    except Exception:
        logger.exception("Could not remove the skill files of deleted account %s", user_id)
    return email


def add_credential(source_id: int, label: str, secret: str, extra: dict | None = None, donated_by: int | None = None,
                   *, disabled: bool = False) -> int:
    with db.tx() as conn:
        conn.execute(
            """INSERT INTO credentials (source_id, label, secret, extra, week_start, donated_by, created_at, disabled)
               VALUES (?,?,?,?,?,?,?,?)""",
            (source_id, label, encrypt(secret), encrypt(json.dumps(extra or {})), db.iso_week_start(), donated_by, db.now(),
             int(disabled)),
        )
        return db.last_id(conn)


@lru_cache(maxsize=4096)
def _decrypted(token: str, _app_secret: str) -> str:
    """decrypt(token), kept per ciphertext and key: a pool pick reads every
    account of the pool on each request (~25 µs of Fernet each). A write
    stores a new ciphertext, so nothing goes stale; a failure raises and is
    not kept."""
    return decrypt(token)


def cred_secret(row) -> str:
    return _decrypted(row["secret"], settings.app_secret)


def _decode_extra(raw: str) -> tuple[dict, bool]:
    raw = str(raw or "")
    stripped = raw.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        try:
            data = json.loads(stripped)
        except json.JSONDecodeError:
            data = None
        if isinstance(data, dict):
            return data, True
    plain = _decrypted(raw, settings.app_secret)
    try:
        data = json.loads(plain)
    except json.JSONDecodeError as exc:
        raise CredentialDataError("decrypted credential extra is not valid JSON") from exc
    if not isinstance(data, dict):
        raise CredentialDataError("decrypted credential extra is not an object")
    return data, False


def cred_extra(row) -> dict:
    data, _legacy = _decode_extra(row["extra"])
    return data


def validate_credential_encryption() -> None:
    """Fail startup on a wrong key or corrupt row, then migrate legacy JSON extras."""
    with db.tx() as conn:
        sentinel = conn.execute(
            "SELECT value FROM schema_meta WHERE key=?", (_CRYPTO_SENTINEL_KEY,)
        ).fetchone()
        if sentinel and decrypt(sentinel["value"]) != _CRYPTO_SENTINEL_VALUE:
            raise DecryptionError("credential encryption sentinel is invalid")

        legacy_extras: list[tuple[str, int]] = []
        for row in conn.execute("SELECT id, secret, extra FROM credentials").fetchall():
            decrypt(row["secret"])
            extra, legacy = _decode_extra(row["extra"])
            if legacy:
                legacy_extras.append((encrypt(json.dumps(extra)), row["id"]))

        if legacy_extras:
            conn.executemany("UPDATE credentials SET extra=? WHERE id=?", legacy_extras)
        if not sentinel:
            conn.execute(
                "INSERT INTO schema_meta(key, value) VALUES (?, ?)",
                (_CRYPTO_SENTINEL_KEY, encrypt(_CRYPTO_SENTINEL_VALUE)),
            )


# Written only by the token writers (store_tokens re-links and
# token_store.persist_rotated, both compare-and-swap on `extra`). Metadata
# writers hand in a copy read earlier; the row's own values win under its row
# lock, so a stale copy can never roll a rotated refresh token back.
_TOKEN_KEYS = ("access_token", "refresh_token", "expires_at", "id_token")


def update_extra(cred_id: int, extra: dict, **columns) -> None:
    """Write metadata into a credential's `extra` (plus optional plain columns)."""
    with db.tx() as conn:
        row = conn.execute(
            "SELECT id, source_id, pool_invokes, extra FROM credentials WHERE id=?" + db.for_update(conn), (cred_id,)
        ).fetchone()
        if row is None:
            return
        current, _legacy = _decode_extra(row["extra"])
        merged = dict(extra)
        for key in _TOKEN_KEYS:
            if key in current:
                merged[key] = current[key]
            else:
                merged.pop(key, None)
        sets = "".join(f", {name}=?" for name in columns)
        conn.execute(
            f"UPDATE credentials SET extra=?{sets} WHERE id=?",
            (encrypt(json.dumps(merged)), *columns.values(), cred_id),
        )
        # A new usage read also goes to the quota history (app/plan_usage).
        capture_quota(conn, row, current, merged)


def disable_credential(cred_id: int, *, extra: str | None = None) -> None:
    """extra: the stored value the failing call read. A credential re-linked or
    refreshed since keeps the row id but not that value, and must not be
    disabled for its predecessor's rejection.

    Only a provider rejecting the account (revoked grant, repeated 401,
    refused key) passes extra; a user's Remove does not. That disable is
    marked `disabled_reason: rejected` so the model gate can tell the owner
    their sign-in stopped working instead of "connect an account". A re-link
    writes a fresh `extra`, which clears it."""
    if extra is None:
        cursor = db.execute("UPDATE credentials SET disabled=1 WHERE id=?", (cred_id,))
    else:
        cursor = db.execute("UPDATE credentials SET disabled=1 WHERE id=? AND extra=?", (cred_id, extra))
    if not cursor.rowcount:
        return
    row = db.fetchone(
        "SELECT c.*, s.type AS kind FROM credentials c JOIN sources s ON s.id=c.source_id WHERE c.id=?",
        (cred_id,),
    )
    # Every pool's revoked-grant and repeated-401 paths land here; without this
    # line a credential can vanish from the pool with nothing in the journal.
    logger.warning(
        "Disabled %s credential %s (%s)%s",
        (row and row["kind"]) or "pool",
        cred_id,
        (row and row["label"]) or "no label",
        ": the provider rejected it" if extra is not None else "",
    )
    if extra is not None and row is not None:
        try:
            current = cred_extra(row)
        except (DecryptionError, CredentialDataError):
            return
        update_extra(cred_id, {**current, "disabled_reason": "rejected"})


def delete_credential(cred_id: int) -> None:
    db.execute("DELETE FROM credentials WHERE id=?", (cred_id,))


def replace_source_secret(source_id: int, label: str, secret: str) -> None:
    with db.tx() as conn:
        conn.execute("DELETE FROM credentials WHERE source_id=?", (source_id,))
        if secret:
            conn.execute(
                """INSERT INTO credentials (source_id, label, secret, extra, week_start, donated_by, created_at)
                   VALUES (?,?,?,?,?,?,?)""",
                (
                    source_id,
                    label,
                    encrypt(secret),
                    encrypt("{}"),
                    db.iso_week_start(),
                    None,
                    db.now(),
                ),
            )
