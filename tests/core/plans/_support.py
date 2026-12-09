"""Plan usage fixtures: a pool account, quota reads through the real
update_extra hook, and usage events with a known API-equivalent cost."""

from datetime import datetime, timedelta, timezone
from itertools import count

from app import accounts, db
from tests.core.usage._support import source, user

_reads = count()
T0 = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(days=3)


def at(minutes: float) -> str:
    return (T0 + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")


def epoch(minutes: float) -> int:
    return int((T0 + timedelta(minutes=minutes)).timestamp())


def account(kind="claude", uid=None):
    uid = uid or user(f"{kind}-{next(_reads)}@core.test")
    return uid, accounts.add_credential(source(kind), "pool", "secret", donated_by=uid)


def read(cred, billing: dict) -> None:
    """One successful usage read, stored the way providers store it."""
    extra = accounts.cred_extra(db.fetchone("SELECT * FROM credentials WHERE id=?", (cred,)))
    extra["billing"] = {**billing, "fetched_at": f"{db.now()}#{next(_reads)}", "last_error": ""}
    accounts.update_extra(cred, extra)


def reading(cred, minutes: float, windows: list, plan="pro", invokes=0) -> None:
    """A quota_readings row at T0+minutes (backdated, so cycles can be built)."""
    import json

    row = db.fetchone("SELECT s.type FROM credentials c JOIN sources s ON s.id=c.source_id WHERE c.id=?", (cred,))
    db.execute("INSERT INTO quota_readings (credential_id, provider, taken_at, plan, invokes, busy, windows) VALUES (?,?,?,?,?,?,?)",
               (cred, row["type"], at(minutes), plan, invokes, 0, json.dumps(windows)))


def event(uid, cred, minutes: float, cost_micros: int, *, model="m", prompt=1000, cached=0, output=100, priced=1,
          metered=True) -> None:
    db.execute(
        """INSERT INTO usage_events (user_id, credential_id, model, prompt_tokens, cached_tokens, output_tokens,
             total_tokens, estimated_cost_micros, pricing_known, usage_status, created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (uid, cred, model, prompt, cached, output, prompt + output if metered else 0, cost_micros, priced,
         "complete", at(minutes)),
    )
