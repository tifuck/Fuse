"""Plans: what each subscription account is worth in API-equivalent usage
(app/plan_usage), its owner's plan settings, provider reports, and the
admin's plan catalog (on /admin/pricing)."""

from __future__ import annotations

import asyncio
import math
import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from .. import db
from ..database_errors import IntegrityError
from ..plan_usage import catalog, fetch, reports, rules, views
from ..sources import TYPES
from .deps import _json_object, render, require_admin, require_user

router = APIRouter()

_DAYS = (7, 30, 90, 180)
_MAX_RANGE_DAYS = 400


@router.get("/plans", response_class=HTMLResponse)
def plans_page(request: Request):
    user, redir = require_user(request)
    if redir:
        return redir
    return render(request, "plans.html", user)


@router.get("/plans.json")
async def plans_json(request: Request):
    user, redir = await asyncio.to_thread(require_user, request)
    if redir:
        return JSONResponse({"error": "auth"}, status_code=401)
    try:
        days = int(request.query_params.get("days") or 30)
    except ValueError:
        days = 30
    days = days if days in _DAYS else 30
    compare_only = request.query_params.get("view") == "compare"
    return JSONResponse(await asyncio.to_thread(views.page, user["id"], bool(user["is_admin"]), days,
                                                compare_only=compare_only))


@router.get("/plans/history.json")
def plans_history(request: Request, days: int = 0):
    user, redir = require_user(request)
    if redir:
        return JSONResponse({"error": "auth"}, status_code=401)
    if days not in (0, *_DAYS):
        raise HTTPException(400, "Invalid history range")
    return JSONResponse(views.history(user["id"], bool(user["is_admin"]), days))


def _day(raw: str | None, default: date) -> date:
    if not raw:
        return default
    try:
        if not isinstance(raw, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", raw):
            raise ValueError
        return date.fromisoformat(raw)
    except ValueError:
        raise HTTPException(400, "Dates are YYYY-MM-DD") from None


def _period(start_raw, end_raw) -> tuple[str, str]:
    """[start, end) as stored timestamps from inclusive YYYY-MM-DD days."""
    today = datetime.now(timezone.utc).date()
    end = _day(end_raw, today)
    if not date(1000, 1, 1) <= end < date.max:
        raise HTTPException(400, "Invalid date range")
    start = _day(start_raw, max(date(1000, 1, 1), end - timedelta(days=13)))
    if start < date(1000, 1, 1) or start > end or (end - start).days > _MAX_RANGE_DAYS:
        raise HTTPException(400, "Invalid date range")
    return f"{start.isoformat()}T00:00:00Z", f"{(end + timedelta(days=1)).isoformat()}T00:00:00Z"


def _editable(user, cred_id: int) -> bool:
    row = db.fetchone("SELECT donated_by FROM credentials WHERE id=?", (cred_id,))
    return row is not None and (bool(user["is_admin"]) or int(row["donated_by"] or 0) == int(user["id"]))


@router.get("/plans/account/{cred_id}")
async def plans_account(request: Request, cred_id: int):
    user, redir = await asyncio.to_thread(require_user, request)
    if redir:
        return JSONResponse({"error": "auth"}, status_code=401)
    start, end = _period(request.query_params.get("start"), request.query_params.get("end"))
    view = await asyncio.to_thread(views.account, user["id"], bool(user["is_admin"]), cred_id, start, end)
    if view is None:
        raise HTTPException(404, "No such account")
    return JSONResponse(view)


def _micros(raw, *, limit: int = 100_000) -> int | None:
    if raw in (None, ""):
        return None
    try:
        value = Decimal(str(raw))
    except InvalidOperation:
        raise HTTPException(400, "Prices are USD amounts") from None
    if not value.is_finite() or value < 0 or value > limit:
        raise HTTPException(400, "Prices are USD amounts")
    return int((value * 1_000_000).quantize(Decimal("1")))


@router.post("/plans/account/{cred_id}")
async def plans_account_save(request: Request, cred_id: int):
    user, redir = await asyncio.to_thread(require_user, request)
    if redir:
        return JSONResponse({"error": "auth"}, status_code=401)
    if not await asyncio.to_thread(_editable, user, cred_id):
        raise HTTPException(404, "No such account")
    body = await _json_object(request)
    plan_id = body.get("plan_id")
    if plan_id not in (None, ""):
        try:
            plan_id = int(plan_id)
        except (TypeError, ValueError):
            raise HTTPException(400, "Unknown plan") from None
        if not await asyncio.to_thread(db.fetchone,
                """SELECT p.id FROM sub_plans p JOIN sources s ON s.type=p.provider
                   JOIN credentials c ON c.source_id=s.id WHERE c.id=? AND p.id=?""", (cred_id, plan_id)):
            raise HTTPException(400, "Unknown plan")
    else:
        plan_id = None
    period = body.get("period_months") or 1
    if period not in (1, 3, 6, 12):
        raise HTTPException(400, "Billing period is 1, 3, 6 or 12 months")
    if "period_id" in body:
        pid = body["period_id"]
        if type(pid) is not int or not 0 < pid <= db.SQLITE_INT_MAX or "price_usd" not in body:
            raise HTTPException(400, "Invalid price correction")
        if not await asyncio.to_thread(catalog.set_period_price, cred_id, pid, _micros(body["price_usd"]), period):
            raise HTTPException(404, "No such plan period")
        return JSONResponse({"ok": True})
    changed_at = None
    if body.get("changed_on"):
        day = _day(body.get("changed_on"), date.today())
        if day > datetime.now(timezone.utc).date():
            raise HTTPException(400, "The plan change cannot be in the future")
        if plan_id is None:
            raise HTTPException(400, "Pick the plan it changed to")
        changed_at = f"{day.isoformat()}T00:00:00Z"
    try:
        await asyncio.to_thread(catalog.set_account, cred_id, plan_id=plan_id, price_micros=_micros(body.get("price_usd")),
                                period_months=period, fuse_only=bool(body.get("fuse_only")), changed_at=changed_at)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return JSONResponse({"ok": True})


@router.post("/plans/account/{cred_id}/reports")
async def plans_report_save(request: Request, cred_id: int):
    user, redir = await asyncio.to_thread(require_user, request)
    if redir:
        return JSONResponse({"error": "auth"}, status_code=401)
    if not await asyncio.to_thread(_editable, user, cred_id):
        raise HTTPException(404, "No such account")
    body = await _json_object(request)
    start, end = _period(body.get("start"), body.get("end"))
    models = body.get("models") if isinstance(body.get("models"), list) else []
    totals = body.get("totals") if isinstance(body.get("totals"), dict) else {}
    report_id = await asyncio.to_thread(reports.save, cred_id, user["id"], start, end, totals, models)
    return JSONResponse({"ok": True, "id": report_id})


@router.post("/plans/account/{cred_id}/reports/fetch")
async def plans_report_fetch(request: Request, cred_id: int):
    user, redir = await asyncio.to_thread(require_user, request)
    if redir:
        return JSONResponse({"error": "auth"}, status_code=401)
    if not await asyncio.to_thread(_editable, user, cred_id):
        raise HTTPException(404, "No such account")
    body = await _json_object(request)
    start, end = _period(body.get("start"), body.get("end"))
    report_id, error = await fetch.fetch(cred_id, start, end, user_id=user["id"])
    if report_id is None:
        return JSONResponse({"ok": False, "error": error}, status_code=502)
    return JSONResponse({"ok": True, "id": report_id})


@router.post("/plans/account/{cred_id}/reports/{report_id}/delete")
async def plans_report_delete(request: Request, cred_id: int, report_id: int):
    user, redir = await asyncio.to_thread(require_user, request)
    if redir:
        return JSONResponse({"error": "auth"}, status_code=401)
    if not await asyncio.to_thread(_editable, user, cred_id):
        raise HTTPException(404, "No such account")
    await asyncio.to_thread(reports.delete, cred_id, report_id)
    return JSONResponse({"ok": True})


def _published(raw: str) -> dict:
    """"5h=12000, 7d=60000" -> {"5h": 12000, "7d": 60000}."""
    out = {}
    for part in re.split(r"[,\s]+", raw.strip()):
        if not part:
            continue
        key, _, value = part.partition("=")
        try:
            number = float(value)
        except ValueError:
            raise HTTPException(400, "Published limits are window=number pairs") from None
        if not key or not math.isfinite(number) or number <= 0:
            raise HTTPException(400, "Published limits are window=number pairs")
        out[key.strip()[:64]] = number
    return out


@router.post("/admin/plans")
async def admin_plans_save(
    request: Request,
    plan_id: str = Form(""),
    provider: str = Form(),
    tier: str = Form(),
    label: str = Form(""),
    aliases: str = Form(""),
    price: str = Form("0"),
    currency: str = Form("USD"),
    usd_rate: str = Form("1"),
    published: str = Form(""),
    confirmed: str = Form(""),
):
    user, redir = await asyncio.to_thread(require_admin, request)
    if redir:
        return redir
    tier = tier.strip().lower()
    if provider not in TYPES or not re.fullmatch(r"[a-z0-9_+.\- ]{1,64}", tier):
        raise HTTPException(400, "Invalid provider or tier")
    try:
        rate = float(usd_rate or 1)
    except ValueError:
        rate = -1
    if not 0 < rate < 1000:
        raise HTTPException(400, "USD rate must be positive")
    try:
        await asyncio.to_thread(
            catalog.save_plan, plan_id=_optional_id(plan_id), provider=provider, tier=tier,
            label=(label.strip() or tier)[:80], alias_list=[a.strip().lower()[:64] for a in aliases.split(",") if a.strip()],
            price_micros=_micros(price, limit=1_000_000) or 0, currency=(currency.strip().upper() or "USD")[:8],
            usd_rate=rate, published_json=_published(published), confirmed=bool(confirmed),
        )
    except IntegrityError:
        raise HTTPException(400, "That provider already has this tier") from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return RedirectResponse("/admin/pricing#plans", status_code=303)


@router.post("/admin/plans/delete")
async def admin_plans_delete(request: Request, plan_id: int = Form(gt=0, le=db.SQLITE_INT_MAX)):
    user, redir = await asyncio.to_thread(require_admin, request)
    if redir:
        return redir
    try:
        await asyncio.to_thread(catalog.delete_plan, plan_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return RedirectResponse("/admin/pricing#plans", status_code=303)


def _hour(raw: str) -> str:
    try:
        return datetime.strptime(raw, "%Y-%m-%dT%H:%M").isoformat() + "Z"
    except ValueError:
        raise HTTPException(400, "Start and end are UTC times") from None


def _optional_id(raw: str) -> int | None:
    if not raw:
        return None
    if not re.fullmatch(r"[1-9][0-9]{0,18}", raw) or int(raw) > db.SQLITE_INT_MAX:
        raise HTTPException(400, "Invalid identifier")
    return int(raw)


@router.post("/admin/plans/offers")
async def admin_plan_offer_add(
    request: Request,
    provider: str = Form(),
    label: str = Form(),
    models: str = Form(""),
    starts_at: str = Form(),
    ends_at: str = Form(),
    factor: float = Form(),
    offer_id: str = Form(""),
    credential_id: str = Form(""),
    tier: str = Form(""),
    window: str = Form(""),
    weekdays: str = Form("1234567"),
    start_hour: int = Form(0),
    end_hour: int = Form(24),
    offpeak: bool = Form(False),
    stack: bool = Form(False),
):
    user, redir = await asyncio.to_thread(require_admin, request)
    if redir:
        return redir
    start, end = _hour(starts_at), _hour(ends_at)
    if provider not in TYPES:
        raise HTTPException(400, "Unknown provider")
    try:
        await asyncio.to_thread(
            rules.add, provider, label, models, start, end, factor, offer_id=_optional_id(offer_id),
            credential_id=_optional_id(credential_id), tier=tier, window=window, weekdays=weekdays,
            start_hour=start_hour, end_hour=end_hour, offpeak=offpeak, stack=stack,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return RedirectResponse("/admin/pricing#offers", status_code=303)


@router.post("/admin/plans/offers/builtin")
async def admin_plan_offer_builtin(request: Request, builtin: str = Form(), state: str = Form(),
                                   credential_id: str = Form("")):
    user, redir = await asyncio.to_thread(require_admin, request)
    if redir:
        return redir
    try:
        await asyncio.to_thread(rules.set_builtin, builtin, state, _optional_id(credential_id))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return RedirectResponse("/admin/pricing#offers", status_code=303)


@router.post("/admin/plans/offers/delete")
async def admin_plan_offer_delete(request: Request, offer_id: int = Form(gt=0, le=db.SQLITE_INT_MAX)):
    user, redir = await asyncio.to_thread(require_admin, request)
    if redir:
        return redir
    await asyncio.to_thread(rules.remove, offer_id)
    return RedirectResponse("/admin/pricing#offers", status_code=303)
