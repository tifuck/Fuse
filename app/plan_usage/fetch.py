"""Provider-reported usage, read from the providers that publish it to the
credential Fuse holds, and saved as provider reports (source "api") beside
Fuse's own count (reports.compare).

- Z.AI: GET /api/monitor/usage/model-usage (undocumented; the quota read's
  key and headers). Ranges up to 7 days come back in hourly buckets labelled
  in UTC+8, as are startTime and endTime; a range that ends today runs on to
  now, so buckets are kept by time. Per model it gives total tokens (cache
  reads included); calls only for all models together.
- NanoGPT: GET /api/v1/usage (documented), whole UTC days: per model,
  requests, input (cache included), output, total tokens (input plus output,
  reasoning apart) and cost.
Claude, ChatGPT, Kimi, Cursor, Grok, Antigravity and OpenCode Go publish no
token figures to these credentials.

fetch_due() (refresh loop) reads each of the last BACKFILL_DAYS closed UTC
days once per enabled account; fetch() reads any range on request.
"""

from __future__ import annotations

import logging
import time
from datetime import date, datetime, timedelta, timezone

import httpx

from .. import accounts, db
from . import reports

logger = logging.getLogger(__name__)

CST = timezone(timedelta(hours=8))
CHUNK = timedelta(days=7)
BACKFILL_DAYS = 7
KEEP_DAYS = 90
RETRY_AFTER = 3600.0
_FMT = "%Y-%m-%dT%H:%M:%SZ"
_failed: dict[int, float] = {}


def _cst_hour(label) -> datetime | None:
    try:
        return datetime.strptime(str(label), "%Y-%m-%d %H:%M").replace(tzinfo=CST)
    except ValueError:
        return None


def _count(value) -> int | None:
    if isinstance(value, str) and value.isdecimal() and len(value) <= 20:
        value = int(value)
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return value if type(value) is int and 0 <= value <= 2**63 - 1 else None


def parse_zai(chunks: list[tuple[datetime, datetime, dict]]) -> dict | None:
    """Sum hourly buckets in [start, end). A broken series is not zero usage."""
    if not chunks:
        return None
    calls, models = 0, {}
    for start, end, data in chunks:
        if not isinstance(data, dict):
            return None
        labels, buckets = data.get("x_time"), data.get("modelDataList")
        if not isinstance(labels, list) or not isinstance(buckets, list):
            return None
        hours = [_cst_hour(label) for label in labels]
        if any(h is None or h.minute for h in hours) or len(set(hours)) != len(hours):
            return None
        keep = [i for i, h in enumerate(hours) if start <= h < end]
        if not keep:
            return None

        def subtotal(series):
            if not isinstance(series, list) or len(series) != len(hours):
                return None
            counts = [_count(series[i]) for i in keep]
            return None if None in counts else sum(counts)

        count = subtotal(data.get("modelCallCount"))
        if count is None or (count and not buckets):
            return None
        calls += count
        for model in buckets:
            if not isinstance(model, dict):
                return None
            name, tokens = model.get("modelName"), subtotal(model.get("tokensUsage"))
            if not isinstance(name, str) or not name.strip() or tokens is None:
                return None
            models[name] = models.get(name, 0) + tokens
    return {"totals": {"requests": calls, "tokens": sum(models.values())},
            "models": [{"model": name, "tokens": tokens} for name, tokens in models.items() if tokens]}


async def _zai(row, extra: dict, start: datetime, end: datetime) -> tuple[dict | None, str]:
    from ..sources import zai

    _, quota_url = zai._endpoints(extra.get("region") or "global")
    url = quota_url.replace("/quota/limit", "/model-usage")
    headers = zai._quota_headers(accounts.cred_secret(row), bearer=extra.get("quota_auth") == "bearer")
    chunks = []
    async with httpx.AsyncClient(timeout=20.0, follow_redirects=False) as client:
        cursor = start
        while cursor < end:
            stop = min(end, cursor + CHUNK)
            params = {"startTime": cursor.astimezone(CST).strftime("%Y-%m-%d %H:%M:%S"),
                      "endTime": (stop - timedelta(seconds=1)).astimezone(CST).strftime("%Y-%m-%d %H:%M:%S")}
            r = await client.get(url, params=params, headers=headers)
            if r.status_code != 200:
                return None, f"Z.AI answered HTTP {r.status_code}"
            body = r.json()
            data = body.get("data") if isinstance(body, dict) else None
            if not isinstance(data, dict) or not zai._envelope_ok(body) or body.get("error"):
                return None, "Z.AI sent no usage data"
            # Missing hours in a closed range would make a partial report permanent.
            if stop <= datetime.now(timezone.utc):
                labels = data.get("x_time")
                if not isinstance(labels, list):
                    return None, "Z.AI sent no hourly usage"
                hours = {_cst_hour(label) for label in labels}
                if any(cursor + timedelta(hours=i) not in hours for i in range((stop - cursor) // timedelta(hours=1))):
                    return None, "Z.AI sent incomplete hourly usage"
            chunks.append((cursor, stop, data))
            cursor = stop
    parsed = parse_zai(chunks)
    return (parsed, "") if parsed is not None else (None, "Z.AI sent usage in an unexpected shape")


def parse_nanogpt(data: dict) -> dict | None:
    if not isinstance(data, dict) or data.get("error") or data.get("success") is False:
        return None

    def figures(bucket):
        if not isinstance(bucket, dict):
            return None
        values = {"requests": bucket.get("requests"), "prompt": bucket.get("inputTokens"), "output": bucket.get("outputTokens"),
                  "tokens": bucket.get("totalTokens"), "cost_usd": bucket.get("costUsd")}
        for key, value in values.items():
            if key != "cost_usd" and value is not None:
                values[key] = _count(value)
                if values[key] is None:
                    return None
        return values if values["tokens"] is not None else None

    totals, buckets = figures(data.get("totals")), data.get("byModel")
    if totals is None or not isinstance(buckets, list):
        return None
    models = []
    for bucket in buckets:
        row = figures(bucket)
        if row is None or not isinstance(bucket.get("model"), str) or not bucket["model"].strip():
            return None
        models.append({"model": bucket["model"], **row})
    if sum(m["tokens"] for m in models) != totals["tokens"]:
        return None
    return {"totals": totals, "models": models}


async def _nanogpt(row, extra: dict, start: datetime, end: datetime) -> tuple[dict | None, str]:
    from ..sources import nanogpt

    last = min((end - timedelta(seconds=1)).date(), datetime.now(timezone.utc).date())
    params = {"from": start.date().isoformat(), "to": last.isoformat(), "group_by": "model"}
    async with httpx.AsyncClient(timeout=20.0, follow_redirects=False) as client:
        r = await client.get(nanogpt._api() + "/v1/usage", params=params, headers=nanogpt._headers(accounts.cred_secret(row)))
    try:
        body = r.json()
    except ValueError:
        body = None
    if r.status_code != 200 or not isinstance(body, dict):
        error = body.get("error") if isinstance(body, dict) and isinstance(body.get("error"), dict) else {}
        detail = str(error.get("message") or "")[:160]
        return None, f"NanoGPT answered HTTP {r.status_code}" + (f": {detail}" if detail else "")
    parsed = parse_nanogpt(body)
    return (parsed, "") if parsed is not None else (None, "NanoGPT sent usage in an unexpected shape")


ADAPTERS = {"zai": _zai, "nanogpt": _nanogpt}


def _at(value: str) -> datetime:
    return datetime.strptime(value, _FMT).replace(tzinfo=timezone.utc)


async def fetch(cred_id: int, start: str, end: str, *, user_id: int | None = None) -> tuple[int | None, str]:
    """Read what the provider counted for [start, end) and save it as a
    report. Returns (report id, "") or (None, why not)."""
    row = db.fetchone("SELECT c.*, s.type AS kind FROM credentials c JOIN sources s ON s.id=c.source_id WHERE c.id=?",
                      (cred_id,))
    adapter = ADAPTERS.get(row["kind"]) if row else None
    if adapter is None:
        return None, "This provider publishes no usage figures Fuse can read."
    try:
        figures, error = await adapter(row, accounts.cred_extra(row), _at(start), _at(end))
    except (httpx.HTTPError, ValueError, TypeError, AttributeError):
        logger.warning("Usage figures for credential %s not read", cred_id, exc_info=True)
        figures, error = None, "The provider could not be reached."
    if figures is None:
        return None, error
    if len(figures["models"]) > 1000 or any(len(m["model"]) > 512 for m in figures["models"]):
        return None, "The provider sent too many models or an oversized model name."
    return reports.save(cred_id, user_id, start, end, figures["totals"], figures["models"], source="api"), ""


async def fetch_due() -> None:
    """Each enabled account of a provider with usage figures gets one report
    per closed UTC day, the last BACKFILL_DAYS of them; a failing account is
    left alone for RETRY_AFTER."""
    marks = ",".join("?" * len(ADAPTERS))
    rows = db.fetchall(f"SELECT c.id FROM credentials c JOIN sources s ON s.id=c.source_id WHERE c.disabled=0 AND s.type IN ({marks})",
                       tuple(ADAPTERS))
    today = datetime.now(timezone.utc).date()
    db.execute("DELETE FROM provider_reports WHERE source='api' AND period_end<?",
               ((today - timedelta(days=KEEP_DAYS)).isoformat() + "T00:00:00Z",))
    for row in rows:
        cred_id = int(row["id"])
        if time.monotonic() < _failed.get(cred_id, 0.0):
            continue
        first = today - timedelta(days=BACKFILL_DAYS)
        # An on-demand read of today is provisional until the UTC day closes.
        have = {(r["period_start"], r["period_end"]) for r in db.fetchall(
            "SELECT period_start, period_end FROM provider_reports WHERE credential_id=? AND source='api' AND period_start>=? "
            "AND created_at>=period_end",
            (cred_id, _day(first)))}
        for back in range(BACKFILL_DAYS, 0, -1):
            day = today - timedelta(days=back)
            period = (_day(day), _day(day + timedelta(days=1)))
            if period in have:
                continue
            _, error = await fetch(cred_id, *period)
            if error:
                logger.info("Usage figures for credential %s: %s", cred_id, error)
                _failed[cred_id] = time.monotonic() + RETRY_AFTER
                break


def _day(day: date) -> str:
    return day.isoformat() + "T00:00:00Z"
