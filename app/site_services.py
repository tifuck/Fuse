"""Site-wide helper servers: speech to text (app/speech.py), text to speech
(app/tts.py) and the permission judge (app/jev.py). Each is one `sources` row of
its own type, which the model router ignores, with its key in an encrypted
`credentials` row like llama's. The admin sets them up on /admin/sources.

Text to speech and the judge count as working only once the admin's Test
passed with the saved settings: a save clears "tested", a passing Test sets
it, a failing one clears it."""

from __future__ import annotations

import json

from . import accounts, db
from .crypto import encrypt


def row(type_: str):
    return db.fetchone("SELECT * FROM sources WHERE type=?", (type_,))


def cfg(source_row) -> dict:
    try:
        out = json.loads((source_row or {}).get("config") or "{}")
    except (TypeError, ValueError):
        return {}
    return out if isinstance(out, dict) else {}


def key(source_id: int) -> str:
    cred = db.fetchone("SELECT secret FROM credentials WHERE source_id=? AND disabled=0", (source_id,))
    return accounts.cred_secret(cred) if cred else ""


def ensure(type_: str, name: str) -> int:
    found = row(type_)
    if found:
        return found["id"]
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO sources (type, name, enabled, config, created_at) VALUES (?,?,?,?,?)",
            (type_, name, 0, "{}", db.now()),
        )
        return db.last_id(conn)


def live(type_: str, *, tested: bool) -> dict | None:
    """The enabled, complete config with its key, or None. tested: also
    require the last Test to have passed."""
    found = row(type_)
    out = cfg(found)
    if not found or not found["enabled"] or not out.get("base_url") or not out.get("model"):
        return None
    if tested and not out.get("tested"):
        return None
    return {**out, "key": key(found["id"])}


def admin_view(type_: str, name: str) -> dict:
    sid = ensure(type_, name)
    found = db.fetchone("SELECT * FROM sources WHERE id=?", (sid,))
    return {
        "id": sid,
        "enabled": bool(found["enabled"]),
        "cfg": cfg(found),
        "key_set": bool(db.fetchone("SELECT id FROM credentials WHERE source_id=?", (sid,))),
    }


def save(type_: str, name: str, *, base_url: str, model: str, api_key: str, verify: bool, enabled: bool,
         extra: dict | None = None) -> None:
    """Store the settings. Clears "tested": the next Test vouches for them."""
    sid = ensure(type_, name)
    config = {**(extra or {}), "base_url": base_url, "model": model, "verify": 1 if verify else 0}
    with db.tx() as conn:
        conn.execute("UPDATE sources SET config=?, enabled=? WHERE id=?", (json.dumps(config), 1 if enabled else 0, sid))
        if api_key:
            kept = conn.execute("SELECT id FROM credentials WHERE source_id=? ORDER BY id LIMIT 1", (sid,)).fetchone()
            if kept:
                conn.execute("DELETE FROM credentials WHERE source_id=? AND id<>?", (sid, kept["id"]))
                conn.execute(
                    "UPDATE credentials SET label=?, secret=?, extra=?, disabled=0 WHERE id=?",
                    (type_, encrypt(api_key), encrypt("{}"), kept["id"]),
                )
            else:
                conn.execute(
                    """INSERT INTO credentials (source_id, label, secret, extra, week_start, donated_by, created_at)
                       VALUES (?,?,?,?,?,?,?)""",
                    (sid, type_, encrypt(api_key), encrypt("{}"), db.iso_week_start(), None, db.now()),
                )


def mark_tested(type_: str, ok: bool) -> None:
    found = row(type_)
    if not found:
        return
    config = cfg(found)
    config["tested"] = 1 if ok else 0
    db.execute("UPDATE sources SET config=? WHERE id=?", (json.dumps(config), found["id"]))


def check(name: str, ok: bool, detail: str) -> dict:
    return {"name": name, "ok": ok, "detail": detail[:240], "skip": False}
