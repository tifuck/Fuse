#!/usr/bin/env python3
"""Made-up subscription accounts for checking the Plans page on dev.

    ./venv/bin/python -m scripts.qa.plans_seed [--reset]

Run from the dev tree after scripts.qa.dev_qa_account. Gives the QA login
six disabled pool accounts ("QA plans · …", emails on .invalid) with three
weeks of quota readings, the Fuse usage behind them (recorded through
db.record_usage, so every rollup stays consistent), their plan periods and
one provider report, then builds their cycles. History should recover the
synthetic rates below, not mistake a promotion, peak hours or ChatGPT Plus's
granted reset for a change in the plan. Claude Max also runs Fable at twice
the quota per dollar and has one rise without Fuse traffic (used elsewhere).
Existing accounts keep their readings unless reset; their cycles are rebuilt.
Disabled credentials never route and hold no real secret.

Refuses any database but fuse_dev. Tracked on dev, never released; nothing in
it is real.
"""
from __future__ import annotations

import json
import os
import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
os.environ.setdefault("DATABASE_POOL_SIZE", "2")

EMAIL = "qa@dev.fuse.invalid"
DAYS = 21
# label, provider, plan name, model, {window: (span s, USD per 100%)}, tokens per request
ACCOUNTS = (
    ("QA plans · Claude Max", "claude", "max", "claude-opus-5",
     {"5h": (5 * 3600, 31.0), "7d": (7 * 86400, 124.0)}, (240_000, 208_000, 9_600)),
    ("QA plans · Claude Pro", "claude", "pro", "claude-opus-5",
     {"5h": (5 * 3600, 6.0), "7d": (7 * 86400, 24.0)}, (40_000, 34_000, 1_500)),
    ("QA plans · Z.AI Pro", "zai", "pro", "glm-5.3",
     {"5h": (5 * 3600, 2.5), "7d": (7 * 86400, 12.0)}, (50_000, 44_000, 2_000)),
    # History › Weekly › By account, 30 days, default prices and no custom offers:
    # 30 identical requests/day at $0.03 (Plus) or $0.22 (Pro). Plus stays $9
    # per week (0%); Pro goes from $66 to $82.50 (+25% in both USD and tokens).
    ("QA plans · ChatGPT Plus", "chatgpt", "plus", "gpt-6-sol",
     {"5h": (5 * 3600, 3.0), "7d": (7 * 86400, 9.0)}, (30_000, 25_000, 1_500)),
    ("QA plans · ChatGPT Pro 100", "chatgpt", "prolite", "gpt-6-sol",
     {"7d": (7 * 86400, 66.0)}, (200_000, 160_000, 10_800)),
    ("QA plans · Claude Ultra", "claude", "max_20x", "claude-opus-5",
     {"5h": (5 * 3600, 64.0), "7d": (7 * 86400, 255.0)}, (480_000, 416_000, 19_200)),
)
FABLE = "claude-fable-5"  # on Claude Max, every third session
_FMT = "%Y-%m-%dT%H:%M:%SZ"


def _iso(when: datetime) -> str:
    return when.strftime(_FMT)


def _seed_account(uid: int, label: str, provider: str, plan: str, model: str, windows: dict, tokens: tuple) -> int:
    from app import accounts, db
    from app.plan_usage import catalog, rules

    source = db.fetchone("SELECT id FROM sources WHERE type=? ORDER BY id LIMIT 1", (provider,))
    if source is None:
        raise SystemExit(f"no {provider} source on this instance")
    email = label.lower().replace("qa plans · ", "qa-plans-").replace(" ", "-").replace(".", "") + "@dev.fuse.invalid"
    cred = accounts.add_credential(source["id"], label, "qa-invalid", extra={"email": email}, donated_by=uid, disabled=True)
    rng = random.Random(label)
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    start = now.replace(hour=0, minute=0) - timedelta(days=DAYS)
    # ChatGPT's second reset coincides with the start of History's recent half.
    fixed_workload = provider == "chatgpt"
    week_reset = start + (timedelta(days=3) if fixed_workload else timedelta(days=2, hours=rng.randint(0, 23)))
    history = {k: [] for k in windows}  # (when, quota charged in USD), offers can differ by meter
    granted = start + timedelta(days=DAYS - 6, hours=13) if plan == "plus" else None
    five_start: datetime | None = None
    invokes = 0
    with db.tx() as conn:
        catalog.note_plan(conn, cred, provider, plan, _iso(start))
        tier = conn.execute("""SELECT p.tier FROM credential_plans cp LEFT JOIN sub_plans p ON p.id=cp.plan_id
                               WHERE cp.credential_id=? AND cp.ended_at IS NULL""", (cred,)).fetchone()["tier"]

    def windows_at(when: datetime) -> list[dict]:
        nonlocal week_reset, five_start, granted
        if granted and when >= granted:
            week_reset, granted = granted + timedelta(days=7), None
        while week_reset <= when:
            week_reset += timedelta(days=7)
        out = []
        for k, (span, cap) in windows.items():
            if k == "7d":
                begin, reset = week_reset - timedelta(days=7), week_reset
            else:
                if five_start is None or when >= five_start + timedelta(seconds=span):
                    five_start = None
                if five_start is None:
                    # No window open: 0%, with no reset time (Claude) or one that moves with the clock (ChatGPT).
                    out.append({"k": k, "span": span, "pct": 0.0,
                                "reset": None if provider == "claude" else int(when.timestamp()) + span})
                    continue
                begin, reset = five_start, five_start + timedelta(seconds=span)
            used = sum(usd for t, usd in history[k] if begin <= t <= when)
            pct = min(100.0, used * 100 / cap)
            pct = round(pct) if provider in ("zai", "chatgpt") else round(pct, 1)
            out.append({"k": k, "span": span, "pct": float(pct), "reset": int(reset.timestamp())})
        return out

    def reading(when: datetime) -> None:
        db.execute("INSERT INTO quota_readings (credential_id, provider, taken_at, plan, invokes, busy, windows) VALUES (?,?,?,?,?,?,?)",
                   (cred, provider, _iso(when), plan, invokes, 0, json.dumps(windows_at(when), separators=(",", ":"))))

    # Compile eligibility after the first read: a credential's creation date
    # alone isn't evidence that it qualified for Claude's holiday offer.
    reading(start)
    gain = rules.gain(rules.offers(), provider, credential_id=cred)
    unknown_gain = getattr(gain, "uncertain", None)
    offsite_day = DAYS - 9 if provider == "claude" and plan == "max" else None
    for day in range(DAYS):
        for session_hour in (9, 15):
            at = start + timedelta(days=day, hours=session_hour, minutes=rng.randint(0, 50))
            if at > now:
                break
            if day == offsite_day and session_hour == 15:
                # Someone used the account outside Fuse: quota moves, no Fuse request.
                for charges in history.values():
                    charges.append((at, 30.0))
                reading(at + timedelta(minutes=30))
                continue
            reading(at - timedelta(minutes=3))
            used = FABLE if plan == "max" and (2 * day + (session_hour == 15)) % 3 == 0 else model
            for _ in range(15 if fixed_workload else rng.randint(10, 22)):
                at += timedelta(minutes=rng.randint(4, 9))
                if at > now:
                    break
                # Don't invent a charge or open a window if any meter's rate is unknown.
                if unknown_gain and any(unknown_gain(used, _iso(at), tier=tier, window=k) for k in windows):
                    continue
                if "5h" in windows and five_start is None:
                    five_start = at.replace(minute=0)
                prompt, cached, output = tokens if fixed_workload else (int(n * rng.uniform(0.6, 1.4)) for n in tokens)
                db.record_usage(uid, source["id"], cred, used,
                                {"prompt_tokens": prompt, "cached_tokens": min(cached, prompt), "completion_tokens": output,
                                 "output_tokens": output, "total_tokens": prompt + output, "usage_status": "complete"},
                                at=_iso(at), provider=provider, source_name=provider)
                cost = db.fetchone("SELECT estimated_cost_micros FROM usage_events WHERE credential_id=? ORDER BY id DESC LIMIT 1",
                                   (cred,))["estimated_cost_micros"]
                rate = 2 if used == FABLE else 1
                if plan == "prolite" and day >= DAYS // 2:
                    rate /= 1.25  # same tier and workload, 10 points/day become 8
                if rules.is_peak(provider, at.timestamp()):
                    rate *= rules.PEAK[provider][1]
                for k, charges in history.items():
                    factor = gain(used, _iso(at), tier=tier, window=k)
                    charges.append((at, int(cost) / 1e6 * rate / factor))
                invokes += 1
                reading(at + timedelta(minutes=1))
    reading(now)
    return cred


def _report(cred: int, uid: int) -> None:
    """What the provider's own usage page might show for the last week:
    close to Fuse's count, not equal."""
    from app.plan_usage import reports

    end = datetime.now(timezone.utc).date()
    start = end - timedelta(days=6)
    s, e = f"{start.isoformat()}T00:00:00Z", f"{(end + timedelta(days=1)).isoformat()}T00:00:00Z"
    ours = reports.breakdown(cred, s, e)
    if not ours["models"]:
        return
    m = ours["models"][0]
    row = {"model": m["model"], "requests": m["requests"] - 2, "input": int(m["input"] * 1.03),
           "cache_read": int(m["cache_read"] * 0.99), "cache_write": None, "output": int(m["output"] * 1.01),
           "cost_usd": round(m["cost_usd"] * 0.96, 2)}
    reports.save(cred, uid, s, e, {k: v for k, v in row.items() if k != "model"}, [row])


def main() -> None:
    from app import accounts, db
    from app.config import settings
    from app.plan_usage import catalog, cycles

    if urlsplit(settings.database_url.strip()).path != "/fuse_dev":
        raise SystemExit("refusing: plans_seed runs only against fuse_dev")
    user = db.fetchone("SELECT id FROM users WHERE email=?", (EMAIL,))
    if user is None:
        raise SystemExit("run scripts.qa.dev_qa_account first")
    catalog.ensure_seed()
    for label, provider, plan, model, windows, tokens in ACCOUNTS:
        row = db.fetchone("SELECT id FROM credentials WHERE donated_by=? AND label=?", (user["id"], label))
        cred = int(row["id"]) if row else _seed_account(user["id"], label, provider, plan, model, windows, tokens)
        if row is None and provider == "zai":
            _report(cred, user["id"])
        if "--reset" in sys.argv and row is not None:
            # Only these made-up accounts: their cycles, then the credential
            # (readings, plan periods and reports go with it). Their usage
            # events stay, so every usage rollup still matches its events.
            db.execute("DELETE FROM quota_cycles WHERE credential_id=?", (row["id"],))
            accounts.delete_credential(int(row["id"]))
            cred = _seed_account(user["id"], label, provider, plan, model, windows, tokens)
            if provider == "zai":
                _report(cred, user["id"])
        built = cycles.build(cred, full=True)
        print(f"{label}: credential {cred}, {built} cycles")


if __name__ == "__main__":
    main()
