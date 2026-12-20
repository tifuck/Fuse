from __future__ import annotations

import json
import logging
import math
import time
from datetime import datetime, timezone

import httpx

from ..providers.spec import CATALOG_TTL, catalog_forced
from .. import accounts, db
from ..config import settings
from ..crypto import encrypt
from ..providers.reasoning import fill_reasoning
from ..proxy import UsageStream, openai_chat
from . import http_pool
from ..providers import routing
from .base import ChatResult
from .pool_pick import auth_failure_confirmed, forget_error

logger = logging.getLogger(__name__)

BASE_URL = "https://openrouter.ai/api/v1"
KEY_TTL = 300
ROLE_GLOBAL = "global"
ROLE_USER = "user"
PUBLIC_PREFIX = "openrouter/"

_catalog: tuple[float, dict] | None = None
_catalog_available = False


def ensure_openrouter_source() -> int:
    row = db.fetchone_memo("SELECT id FROM sources WHERE type='openrouter'")
    if row:
        return row["id"]
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO sources (type, name, enabled, config, created_at) VALUES (?,?,?,?,?)",
            ("openrouter", "OpenRouter", 1, json.dumps({"base_url": BASE_URL}), db.now()),
        )
        return db.last_id(conn)


def _row_get(row, key, default=None):
    try:
        if isinstance(row, dict):
            return row.get(key, default)
        keys = row.keys()
        if key in keys:
            val = row[key]
            return default if val is None else val
    except Exception:
        return default
    return default


def _is_global(cred, extra: dict | None = None) -> bool:
    extra = extra if extra is not None else accounts.cred_extra(cred)
    if extra.get("role") == ROLE_USER:
        return False
    if extra.get("role") == ROLE_GLOBAL:
        return True
    return _row_get(cred, "donated_by") is None


def _headers(key: str) -> dict:
    h = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "X-OpenRouter-Title": "Fuse",
    }
    referer = (settings.public_base_url or "").rstrip("/")
    if referer:
        h["HTTP-Referer"] = referer
    return h


def _as_float(v) -> float | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        value = float(v)
        return value if math.isfinite(value) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _price_positive(pricing: dict, *keys: str) -> bool:
    for key in keys:
        val = _as_float(pricing.get(key))
        if val is not None and val > 0:
            return True
    return False


def _keep_model(item: dict) -> bool:
    mid = str(item.get("id") or "")
    if not mid or "/" not in mid or mid.startswith("~"):
        return False
    if mid in ("openrouter/free", "openrouter/auto"):
        return False
    slug = mid.split("/", 1)[1]
    if ":" in slug and not mid.endswith(":free"):
        return False
    arch = item.get("architecture") if isinstance(item.get("architecture"), dict) else {}
    outputs = arch.get("output_modalities") or ["text"]
    if isinstance(outputs, list) and outputs and "text" not in outputs:
        return False
    return True


def _is_free_item(item: dict) -> bool:
    """OpenRouter's free SKUs: `:free` id or `(free)` name, and $0 prompt/completion/cache."""
    mid = str(item.get("id") or "")
    name = str(item.get("name") or "")
    tagged = mid.endswith(":free") or "(free)" in name.lower()
    if not tagged:
        return False
    pricing = item.get("pricing") if isinstance(item.get("pricing"), dict) else None
    if pricing is None:
        return False
    for key in ("prompt", "completion"):
        value = _as_float(pricing.get(key))
        if value is None or value != 0:
            return False
    for key in ("request", "input_cache_read", "input_cache_write", "cache_read", "cache_write"):
        if key in pricing and _as_float(pricing.get(key)) != 0:
            return False
    if _price_positive(pricing, "prompt", "completion", "request", "input_cache_read"):
        return False
    return True


def _context_length(value) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 1024 else None


def public_id(upstream: str) -> str:
    """Fuse id: openrouter/{author}/{slug} so pool glm-5.2 is never confused with OpenRouter."""
    mid = (upstream or "").strip()
    if mid.startswith(PUBLIC_PREFIX) and mid.count("/") >= 2:
        return mid
    return PUBLIC_PREFIX + mid


def upstream_id(model: str) -> str:
    mid = (model or "").strip()
    if mid.startswith(PUBLIC_PREFIX) and mid.count("/") >= 2:
        return mid[len(PUBLIC_PREFIX) :]
    return mid


def _empty_catalog() -> dict:
    return {"by_id": {}, "free_ids": [], "paid_ids": [], "all_ids": []}


async def fetch_catalog(*, force: bool = False) -> dict:
    global _catalog, _catalog_available
    now = time.time()
    if not (force or catalog_forced.get()) and _catalog and now - _catalog[0] < CATALOG_TTL:
        return _catalog[1]
    catalog = _empty_catalog()
    try:
        async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
            r = await client.get(BASE_URL + "/models", params={"output_modalities": "text"})
            r.raise_for_status()
            payload = r.json()
    except Exception:
        _catalog_available = False
        if _catalog:
            return _catalog[1]
        return catalog
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        _catalog_available = False
        return _catalog[1] if _catalog else catalog
    by_id: dict[str, dict] = {}
    free_ids: list[str] = []
    paid_ids: list[str] = []
    for item in payload.get("data") or []:
        if not isinstance(item, dict) or not _keep_model(item):
            continue
        mid = str(item.get("id") or "")
        free = _is_free_item(item)
        arch = item.get("architecture") if isinstance(item.get("architecture"), dict) else {}
        inputs = arch.get("input_modalities")
        rec = {
            "image": "image" in inputs if isinstance(inputs, list) else None,
            "id": mid,
            "name": str(item.get("name") or mid),
            "free": free,
            "author": mid.split("/", 1)[0],
            "pricing": item.get("pricing") if isinstance(item.get("pricing"), dict) else {},
            "context_length": _context_length(item.get("context_length")),
            "reasoning": item.get("reasoning") if isinstance(item.get("reasoning"), dict) else None,
            "reasoning_param": "reasoning" in (item.get("supported_parameters") or []),
        }
        if mid in by_id:
            (free_ids if by_id[mid]["free"] else paid_ids).remove(mid)
        by_id[mid] = rec
        (free_ids if free else paid_ids).append(mid)
    catalog = {"by_id": by_id, "free_ids": free_ids, "paid_ids": paid_ids, "all_ids": free_ids + paid_ids}
    if by_id:
        _catalog = (now, catalog)
        _catalog_available = True
        _persist(catalog, now)
    else:
        _catalog_available = False
        if _catalog:
            return _catalog[1]
    return catalog


def catalog_available() -> bool:
    return _catalog_available


def _persist(catalog: dict, at: float) -> None:
    from ..providers import catalogs

    try:
        catalogs.save_detail(ensure_openrouter_source(), "openrouter", catalog, at)
    except Exception:
        logger.warning("Could not store the OpenRouter catalog", exc_info=True)


def load_saved() -> None:
    """At boot: the stored catalog, so the first pages need no fetch."""
    global _catalog, _catalog_available
    from ..providers import catalogs

    if _catalog is None:
        stored = catalogs.load_detail(ensure_openrouter_source())
        if stored and stored[1].get("by_id"):
            _catalog, _catalog_available = stored, True


def cached_catalog() -> dict | None:
    """In-memory OpenRouter catalog, or None if it has never been fetched."""
    return _catalog[1] if _catalog else None


def cached_at() -> float:
    """When the in-memory catalog was fetched (Unix seconds), 0 if never."""
    return _catalog[0] if _catalog else 0.0


CATALOG_REFRESH_MIN = 3600.0


async def refresh_due() -> None:
    """Background job: force a catalog fetch when the cached one ages past
    CATALOG_REFRESH_MIN, so newly added or delisted OpenRouter models show up
    within the hour without waiting for traffic. Runs from the app refresh
    loop; no-op while the cache is fresh. A failed fetch raises so the loop
    backs off instead of retrying every cycle."""
    if _catalog and time.time() - _catalog[0] < CATALOG_REFRESH_MIN:
        return
    await fetch_catalog(force=True)
    if not _catalog_available:
        raise RuntimeError("OpenRouter catalog fetch failed")


def model_is_free(model: str, catalog: dict | None = None) -> bool:
    upstream = upstream_id(model)
    if catalog:
        rec = catalog.get("by_id", {}).get(upstream)
        if rec:
            return bool(rec.get("free"))
    return upstream.endswith(":free")


_EFFORT_ORDER = ("none", "minimal", "low", "medium", "high", "xhigh", "max")


def efforts_for(model: str | None) -> tuple[str, ...] | None:
    """Picker efforts from the catalog's `reasoning` object; None when the
    model is unknown. Per OpenRouter: a missing `supported_efforts` key means
    no effort selection, null means every level, and a `mandatory` model
    rejects `none`."""
    rec = ((cached_catalog() or {}).get("by_id") or {}).get(upstream_id(model or ""))
    if not rec or "reasoning" not in rec:
        return None
    reasoning = rec["reasoning"]
    if reasoning is None:
        return None if rec.get("reasoning_param") else ()
    if "supported_efforts" not in reasoning:
        # On/off only; `enabled: true` runs at medium.
        levels = ("none", "medium")
    else:
        supported = reasoning["supported_efforts"]
        levels = tuple(e for e in _EFFORT_ORDER if supported is None or e in supported)
    if reasoning.get("mandatory"):
        levels = tuple(e for e in levels if e != "none")
    return levels


def looks_like_openrouter_id(model: str) -> bool:
    mid = (model or "").strip()
    if not mid or " " in mid:
        return False
    if mid.startswith(("explabs/", "nanogpt/", "refuseless/", "devin/", "devin-")):
        return False
    if mid.startswith(PUBLIC_PREFIX) and mid.count("/") >= 2:
        return True
    if "/" not in mid or mid.startswith("/"):
        return False
    author, slug = mid.split("/", 1)
    return bool(author) and bool(slug) and author != "openrouter"


def global_credential(source_id: int | None = None):
    sid = source_id or ensure_openrouter_source()
    for row in db.fetchall(
        "SELECT * FROM credentials WHERE source_id=? AND disabled=0 ORDER BY id", (sid,)
    ):
        extra = accounts.cred_extra(row)
        if _is_global(row, extra):
            return row, extra
    return None


def user_credential(user_id: int, source_id: int | None = None):
    if not user_id:
        return None
    sid = source_id or ensure_openrouter_source()
    rows = db.fetchall_memo(
        "SELECT * FROM credentials WHERE source_id=? AND donated_by=? AND disabled=0 ORDER BY id",
        (sid, user_id),
    )
    for row in rows:
        extra = accounts.cred_extra(row)
        if extra.get("role") == ROLE_GLOBAL:
            continue
        return row, extra
    return None


def has_global_key(source_id: int | None = None) -> bool:
    return global_credential(source_id) is not None


def user_has_openrouter(user_id: int) -> bool:
    return user_credential(user_id) is not None


# Model choices live in app/providers/model_prefs.py (groups "free" and
# "paid"); these keep the older per-switch API.

def free_models_enabled(user_id: int | None) -> bool:
    """The user has a key and the free group is on."""
    from ..providers import model_prefs

    if not user_id or not user_credential(user_id):
        return False
    return model_prefs.group_on("openrouter", "free", model_prefs.load(user_id, "openrouter"))


def set_free_models(user_id: int, enabled: bool) -> bool:
    from ..providers import model_prefs

    if not user_credential(user_id):
        return False
    model_prefs.set_group(user_id, "openrouter", "free", bool(enabled))
    return True


def paid_models_pref(user_id: int | None) -> dict:
    """{"all": paid group on, "enabled": paid upstream ids turned on one by one}."""
    from ..providers import model_prefs

    if not user_id or not user_credential(user_id):
        return {"all": False, "enabled": []}
    prefs = model_prefs.load(user_id, "openrouter")
    enabled = [upstream_id(m) for m, on in prefs["models"].items()
               if on and model_prefs.group_of("openrouter", m) == "paid"]
    return {"all": model_prefs.group_on("openrouter", "paid", prefs), "enabled": enabled}


def paid_model_allowed(user_id: int | None, upstream: str) -> bool:
    from ..providers import model_prefs

    return model_prefs.allowed("openrouter", user_id, public_id(upstream))


def set_paid_models_all(user_id: int, on: bool) -> bool:
    from ..providers import model_prefs

    if not user_credential(user_id):
        return False
    model_prefs.set_group(user_id, "openrouter", "paid", bool(on))
    return True


def set_paid_models_enabled(user_id: int, enabled: list) -> bool:
    """Paid models off, except these upstream ids."""
    from ..providers import model_prefs

    if not user_credential(user_id):
        return False
    prefs = model_prefs.load(user_id, "openrouter")
    keep = {m: v for m, v in prefs["models"].items() if model_prefs.group_of("openrouter", m) != "paid"}
    for mid in enabled or []:
        if isinstance(mid, str) and mid.strip():
            keep[public_id(mid.strip())] = True
    model_prefs.replace(user_id, "openrouter", groups_on={"paid": False}, models=dict(list(keep.items())[:model_prefs.MAX_OVERRIDES]))
    return True


def set_paid_model(user_id: int, upstream: str, on: bool) -> bool:
    """Turn one paid model on or off."""
    from ..providers import model_prefs

    if not user_credential(user_id):
        return False
    model_prefs.set_model(user_id, "openrouter", public_id(upstream), bool(on))
    return True


# --- Provider routing preferences ------------------------------------------
#
# OpenRouter account settings cannot be changed from here, so Fuse applies the
# user's choices per request through the documented `provider` object:
# `only` (per-model provider allowlist), `data_collection`, `zdr` and
# `quantizations` (the precision floor). Fallbacks stay on, so OpenRouter
# still moves between the allowed providers.

ENDPOINTS_TTL = 3600.0
# Output cap sent when the caller names none (see _chat_payload), halved
# down to MIN_MAX_TOKENS while OpenRouter refuses the hold (_credit_hold).
DEFAULT_MAX_TOKENS = 32768
MIN_MAX_TOKENS = 4096
PROVIDERS_TTL = 86400.0
_ENDPOINTS_MAX = 512
MAX_PREF_MODELS = 200
MAX_PREF_SLUGS = 50
_endpoints: dict[str, tuple[float, list[dict]]] = {}
_providers: tuple[float, dict[str, dict]] | None = None
# Precision floor -> the quantizations OpenRouter may route to ("fp8" covers
# mxfp8). Closed models and many hosts publish none ("unknown"), so those
# stay allowed unless the user also skips them.
PRECISIONS = routing.PRECISIONS


def provider_prefs(user_id: int | None) -> dict:
    """{"data_collection": "deny"|None, "zdr": bool, "min_precision": None|"fp8"|"fp16",
    "precision_unknown": bool, "sort": one of routing.SORTS, "models": {upstream: [slugs]}}"""
    owned = user_credential(user_id) if user_id else None
    raw = owned[1].get("provider_prefs") if owned else None
    raw = raw if isinstance(raw, dict) else {}
    models = raw.get("models") if isinstance(raw.get("models"), dict) else {}
    clean = {
        str(mid): [str(s) for s in slugs if isinstance(s, str) and s][:MAX_PREF_SLUGS]
        for mid, slugs in models.items()
        if isinstance(slugs, list) and slugs
    }
    return {
        "data_collection": "deny" if raw.get("data_collection") == "deny" else None,
        "zdr": raw.get("zdr") is True,
        "min_precision": raw.get("min_precision") if raw.get("min_precision") in PRECISIONS else None,
        "precision_unknown": raw.get("precision_unknown") is not False,
        "sort": routing.clean_sort(raw.get("sort")),
        "models": clean,
    }


def _save_provider_prefs(user_id: int, prefs: dict) -> bool:
    owned = user_credential(user_id)
    if not owned:
        return False
    cred, extra = owned
    extra["provider_prefs"] = prefs
    accounts.update_extra(cred["id"], extra)
    return True


def set_privacy(user_id: int, *, data_collection_deny: bool, zdr: bool) -> bool:
    prefs = provider_prefs(user_id)
    prefs["data_collection"] = "deny" if data_collection_deny else None
    prefs["zdr"] = bool(zdr)
    return _save_provider_prefs(user_id, prefs)


def set_precision(user_id: int, *, floor: str | None, allow_unknown: bool) -> bool:
    """floor: a PRECISIONS key, or None for any precision."""
    prefs = provider_prefs(user_id)
    prefs["min_precision"] = floor if floor in PRECISIONS else None
    prefs["precision_unknown"] = bool(allow_unknown)
    return _save_provider_prefs(user_id, prefs)


def set_sort(user_id: int, sort: str) -> bool:
    """The provider order: a routing.SORTS value ("" is OpenRouter's balanced default)."""
    prefs = provider_prefs(user_id)
    prefs["sort"] = routing.clean_sort(sort)
    return _save_provider_prefs(user_id, prefs)


def precision_ok(quantization: str, prefs: dict | None) -> bool:
    """Whether the floor lets a provider serving this quantization ("" when
    it publishes none) take requests."""
    prefs = prefs or {}
    return routing.precision_ok(quantization, prefs.get("min_precision"), prefs.get("precision_unknown", True))


def set_model_providers(user_id: int, upstream: str, slugs: list[str]) -> bool:
    """Empty slugs restores OpenRouter's default routing for that model."""
    prefs = provider_prefs(user_id)
    clean = list(dict.fromkeys(s.strip() for s in slugs if isinstance(s, str) and s.strip()))[:MAX_PREF_SLUGS]
    if clean:
        if upstream not in prefs["models"] and len(prefs["models"]) >= MAX_PREF_MODELS:
            return False
        prefs["models"][upstream] = clean
    else:
        prefs["models"].pop(upstream, None)
    return _save_provider_prefs(user_id, prefs)


def _provider_routing(prefs: dict | None, upstream: str, order: list[str] | None = None) -> dict:
    if not prefs:
        return {}
    out: dict = {}
    only = (prefs.get("models") or {}).get(upstream)
    if only:
        out["only"] = list(only)
    if prefs.get("data_collection") == "deny":
        out["data_collection"] = "deny"
    if prefs.get("zdr"):
        out["zdr"] = True
    allowed = routing.quantizations(prefs.get("min_precision"), prefs.get("precision_unknown", True))
    if allowed:
        out["quantizations"] = allowed
    sort = prefs.get("sort")
    if sort in ("price", "throughput", "latency"):
        out["sort"] = sort
    elif sort == "quality" and order:
        out["order"] = list(order)
    return out


def quality_order(rows: list[dict], prefs: dict, upstream: str) -> list[str]:
    """Endpoint tags, best first: the allowed endpoints of this model ranked
    by routing.ranked(..., "quality"). Pinned providers narrow the list."""
    pins = set((prefs.get("models") or {}).get(upstream) or [])
    endpoints = [
        {**v, "name": row["name"], "tag": v.get("tag") or row["slug"]}
        for row in rows
        if not pins or row["slug"] in pins
        for v in row["variants"]
        if precision_ok(v["quantization"], prefs)
    ]
    tags = [e["tag"] for e in routing.ranked(endpoints, "quality")]
    return list(dict.fromkeys(tags))[: routing.ORDER_MAX]


# Fuse's own provider pin per conversation. OpenRouter's sticky routing
# (session_id) is dropped whenever a request names an order (the "quality"
# sort) and after any error from the sticky provider, so a conversation hopped
# providers and lost its prompt cache. The provider that last served a session
# leads the next request's order; fallbacks stay on. Idle past the TTL its
# cache is cold anyway (OpenRouter's own sticky sessions also last 60 minutes).
# shortcut: in memory, fine for the single uvicorn worker; after a restart
# OpenRouter's session_id stickiness serves until the next reply pins again.
STICKY_TTL = 3600.0
_STICKY_MAX = 4096
_sticky: dict[str, tuple[str, float]] = {}


def sticky_provider(session_id: str | None) -> str | None:
    """The provider slug that last served this session, while its cache is warm."""
    hit = _sticky.get(session_id) if session_id else None
    return hit[0] if hit and time.time() - hit[1] < STICKY_TTL else None


async def _remember_provider(session_id: str | None, name) -> None:
    """Pin the session to the provider (OpenRouter's display name) that served it."""
    if not session_id or not isinstance(name, str) or not name:
        return
    slug = ((await fetch_providers()).get(name) or {}).get("slug")
    if not slug:
        return
    _sticky[session_id] = (slug, time.time())
    if len(_sticky) > _STICKY_MAX:
        _sticky.pop(min(_sticky, key=lambda k: _sticky[k][1]), None)


async def _order_for(upstream: str, prefs: dict) -> list[str] | None:
    """The explicit order "quality" sends; None when the endpoints are not
    at hand within a short wait (OpenRouter's default routing then serves)."""
    if prefs.get("sort") != "quality":
        return None
    rows = await routing.bounded(fetch_model_endpoints(upstream))
    return quality_order(rows, prefs, upstream) if rows else None


async def fetch_providers() -> dict[str, dict]:
    """Provider directory keyed by display name: slug, privacy policy, HQ."""
    global _providers
    now = time.time()
    if _providers and now - _providers[0] < PROVIDERS_TTL:
        return _providers[1]
    try:
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
            r = await client.get(BASE_URL + "/providers")
            r.raise_for_status()
            data = r.json().get("data")
    except Exception:
        return _providers[1] if _providers else {}
    out: dict[str, dict] = {}
    for item in data if isinstance(data, list) else []:
        if isinstance(item, dict) and item.get("slug") and item.get("name"):
            out[str(item["name"])] = {
                "slug": str(item["slug"]),
                "privacy_url": str(item.get("privacy_policy_url") or ""),
                "headquarters": str(item.get("headquarters") or ""),
            }
    if out:
        _providers = (now, out)
    return out


def _per_million(value) -> float | None:
    rate = _as_float(value)
    if rate is None or rate < 0:  # "-1" marks variable router pricing
        return None
    return round(rate * 1_000_000, 4)


def _p50(value) -> float | None:
    """A last-30-minutes stat: a number, or percentiles of which p50 is used."""
    if isinstance(value, dict):
        value = value.get("p50")
    stat = _as_float(value)
    return round(stat, 2) if stat is not None and stat >= 0 else None


def _parse_endpoints(items, directory: dict[str, dict]) -> list[dict]:
    """One row per routable provider slug; the cheapest endpoint leads."""
    by_slug: dict[str, dict] = {}
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("provider_name") or "")
        tag = str(item.get("tag") or "")
        known = directory.get(name) or {}
        slug = known.get("slug") or tag.split("/", 1)[0]
        if not slug:
            continue
        pricing = item.get("pricing") if isinstance(item.get("pricing"), dict) else {}
        variant = {
            "tag": tag,
            "quantization": str(item.get("quantization") or "") if item.get("quantization") not in (None, "unknown") else "",
            "context": _context_length(item.get("context_length")),
            "input": _per_million(pricing.get("prompt")),
            "output": _per_million(pricing.get("completion")),
            "cache_read": _per_million(pricing.get("input_cache_read")),
            "uptime": _as_float(item.get("uptime_last_30m")),
            "up": item.get("status") in (0, None),
            "throughput": _p50(item.get("throughput_last_30m")),
            "latency": _p50(item.get("latency_last_30m")),
        }
        row = by_slug.setdefault(
            slug,
            {
                "slug": slug,
                "name": name or slug,
                "privacy_url": known.get("privacy_url") or "",
                "headquarters": known.get("headquarters") or "",
                "variants": [],
            },
        )
        row["variants"].append(variant)
    rows = list(by_slug.values())
    for row in rows:
        row["variants"].sort(key=lambda v: (v["input"] is None, v["input"] or 0, v["output"] or 0))
        lead = row["variants"][0]
        row.update({k: lead[k] for k in ("input", "output", "cache_read", "context", "quantization")})
        row["quantizations"] = sorted({v["quantization"] for v in row["variants"]} - {""})
        row["up"] = any(v["up"] for v in row["variants"])
        uptimes = [v["uptime"] for v in row["variants"] if v["uptime"] is not None]
        row["uptime"] = round(max(uptimes), 1) if uptimes else None
        speeds = [v["throughput"] for v in row["variants"] if v["throughput"] is not None]
        waits = [v["latency"] for v in row["variants"] if v["latency"] is not None]
        row["throughput"] = max(speeds) if speeds else None
        row["latency"] = min(waits) if waits else None
    rows.sort(key=lambda r: (r["input"] is None, (r["input"] or 0) + (r["output"] or 0), r["name"].lower()))
    return rows


async def fetch_model_endpoints(upstream: str) -> list[dict] | None:
    """Providers serving one model with their own prices. Shared in-process
    cache, so a model is fetched at most once per ENDPOINTS_TTL for everyone.
    None means OpenRouter could not be reached and nothing is cached."""
    now = time.time()
    hit = _endpoints.get(upstream)
    if hit and now - hit[0] < ENDPOINTS_TTL:
        return hit[1]
    directory = await fetch_providers()
    try:
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
            r = await client.get(f"{BASE_URL}/models/{upstream}/endpoints")
            r.raise_for_status()
            data = r.json().get("data")
    except Exception:
        return hit[1] if hit else None
    rows = _parse_endpoints((data or {}).get("endpoints") if isinstance(data, dict) else None, directory)
    if len(_endpoints) >= _ENDPOINTS_MAX and upstream not in _endpoints:
        _endpoints.pop(min(_endpoints, key=lambda k: _endpoints[k][0]), None)
    _endpoints[upstream] = (now, rows)
    return rows


def openrouter_access_state(user_id: int) -> dict:
    if user_has_openrouter(user_id):
        pref = paid_models_pref(user_id)
        return {
            "ok": True,
            "reason": "user",
            "user_key": True,
            "global_key": False,
            "free_models": free_models_enabled(user_id),
            "paid_models_all": pref["all"],
            "paid_models_count": 0 if pref["all"] else len(pref["enabled"]),
        }
    return {
        "ok": False,
        "reason": "none",
        "user_key": False,
        "global_key": False,
        "free_models": False,
        "paid_models_all": False,
        "paid_models_count": 0,
    }


def _key_from(cred, extra: dict) -> str:
    return extra.get("api_key") or accounts.cred_secret(cred)


def pick_key_for(user_id: int | None, source_id: int | None = None):
    """Return (cred, extra, key, via) or None. via is 'user'."""
    if not user_id:
        return None
    owned = user_credential(user_id, source_id)
    if not owned:
        return None
    cred, extra = owned
    key = _key_from(cred, extra)
    if not key:
        return None
    return cred, extra, key, "user"


async def fetch_key_info(key: str) -> tuple[dict | None, str]:
    try:
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
            r = await client.get(BASE_URL + "/key", headers=_headers(key))
    except Exception:
        return None, "Could not reach OpenRouter."
    if r.status_code in (401, 403):
        return None, "Invalid API key."
    if r.status_code != 200:
        return None, f"http {r.status_code}"
    try:
        payload = r.json()
    except json.JSONDecodeError:
        return None, "invalid JSON"
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return None, "invalid JSON"
    budget = data.get("effective_budget") if isinstance(data.get("effective_budget"), dict) else None
    return {
        # The budget that blocks requests first (a guardrail, workspace or the key's own limit).
        "effective_budget": {
            "limit_usd": _as_float(budget.get("limit_usd")),
            "remaining_usd": _as_float(budget.get("remaining_usd")),
            "reset_interval": str(budget.get("reset_interval") or "")[:16],
            "resets_at": str(budget.get("resets_at") or "")[:40],
        } if budget else None,
        "credits_remaining": await _credits_remaining(key),
        "label": str(data.get("label") or "")[:80],
        "limit": _as_float(data.get("limit")),
        "limit_remaining": _as_float(data.get("limit_remaining")),
        "usage": _as_float(data.get("usage")) or 0,
        "usage_daily": _as_float(data.get("usage_daily")) or 0,
        "is_free_tier": bool(data.get("is_free_tier")),
        "fetched_at": db.now(),
        "last_error": "",
    }, ""


async def _credits_remaining(key: str) -> float | None:
    """The account's balance (GET /credits). OpenRouter answers it only for
    keys allowed to read credits; any other key gets None."""
    try:
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
            r = await client.get(BASE_URL + "/credits", headers=_headers(key))
        data = r.json().get("data") if r.status_code == 200 else None
    except (httpx.HTTPError, ValueError, AttributeError):
        return None
    if not isinstance(data, dict):
        return None
    total, used = _as_float(data.get("total_credits")), _as_float(data.get("total_usage"))
    return None if total is None or used is None else total - used


def _key_info_fresh(info: dict) -> bool:
    fetched = info.get("fetched_at")
    if not fetched:
        return False
    raw = str(fetched).replace("Z", "")
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f"):
        try:
            when = datetime.strptime(raw.split("+")[0], fmt).replace(tzinfo=timezone.utc)
            return (datetime.now(timezone.utc) - when).total_seconds() < KEY_TTL
        except ValueError:
            continue
    return False


def _store_key_info(cred_id: int, info: dict, *, error: str = "") -> dict:
    row = db.fetchone("SELECT * FROM credentials WHERE id=?", (cred_id,))
    extra = accounts.cred_extra(row) if row else {}
    stored = extra.get("key_info") if isinstance(extra.get("key_info"), dict) else {}
    stored["checked_at"] = db.now()
    if error:
        stored["last_error"] = error[:200]
        extra["key_info"] = stored
        if row:
            accounts.update_extra(cred_id, extra)
        return stored
    stored.update(info)
    stored["last_error"] = ""
    extra["key_info"] = stored
    if row:
        accounts.update_extra(cred_id, extra)
    return stored


async def refresh_key_info(cred, *, force: bool = False) -> dict | None:
    row = db.fetchone("SELECT * FROM credentials WHERE id=?", (cred["id"],))
    if not row or row["disabled"]:
        return None
    extra = accounts.cred_extra(row)
    info = extra.get("key_info") if isinstance(extra.get("key_info"), dict) else {}
    if not force and _key_info_fresh(info) and info.get("fetched_at"):
        return info
    key = _key_from(row, extra)
    if not key:
        return _store_key_info(row["id"], {}, error="missing key")
    parsed, err = await fetch_key_info(key)
    if parsed is None:
        return _store_key_info(row["id"], {}, error=err or "fetch failed")
    return _store_key_info(row["id"], parsed)


def _find_key(source_id: int, key: str):
    for row in db.fetchall("SELECT * FROM credentials WHERE source_id=?", (source_id,)):
        try:
            extra = accounts.cred_extra(row)
            if _key_from(row, extra) == key:
                return row, extra
        except Exception:
            continue
    return None


def clear_global_key(source_id: int | None = None, conn=None) -> None:
    """Disable leftover site-wide OpenRouter keys. OpenRouter is per-account only.
    With conn, inside the caller's transaction."""
    sid = source_id or ensure_openrouter_source()
    if conn is None:
        with db.tx() as conn:
            return clear_global_key(sid, conn)
    for row in conn.execute("SELECT * FROM credentials WHERE source_id=? AND disabled=0", (sid,)).fetchall():
        extra = accounts.cred_extra(row)
        if _is_global(row, extra):
            conn.execute("UPDATE credentials SET disabled=1 WHERE id=?", (row["id"],))


def _removed_prefs(source_id: int, user_id: int) -> dict:
    """Routing choices (privacy, precision, order, pins) of this user's latest
    removed key, so linking a key again does not silently reset them."""
    for row in db.fetchall("SELECT * FROM credentials WHERE source_id=? AND donated_by=? AND disabled=1 ORDER BY id DESC",
                           (source_id, user_id)):
        try:
            prefs = accounts.cred_extra(row).get("provider_prefs")
        except Exception:
            continue
        if isinstance(prefs, dict) and prefs:
            return prefs
    return {}


async def add_user_key(source_id: int, raw: str, donated_by: int, *, label: str = "") -> tuple[int | None, str]:
    key = (raw or "").strip()
    if not key or len(key) < 8 or len(key) > 4096:
        return None, "Enter an OpenRouter API key."
    if any(ord(ch) < 32 for ch in key):
        return None, "Enter an OpenRouter API key."
    info, err = await fetch_key_info(key)
    if err or info is None:
        return None, err or "Could not validate this key."
    found = _find_key(source_id, key)
    if found:
        row, extra = found
        if extra.get("role") == ROLE_GLOBAL or _is_global(row, extra):
            found = None
        else:
            owner = _row_get(row, "donated_by")
            if owner and int(owner) != int(donated_by) and not row["disabled"]:
                return None, "That key is already linked to another account."
    name = (label or "").strip()[:80] or info.get("label") or "OpenRouter key"
    extra = {
        "api_key": key,
        "role": ROLE_USER,
        "key_info": info,
    }
    existing = user_credential(donated_by, source_id)
    if existing:
        cred, prev = existing
        prev.update(extra)
        db.execute(
            """UPDATE credentials SET disabled=0, donated_by=?, label=?, secret=?, extra=? WHERE id=?""",
            (donated_by, name, encrypt(key), encrypt(json.dumps(prev)), cred["id"]),
        )
        if found and found[0]["id"] != cred["id"] and not found[0]["disabled"]:
            # The same key was already active on another row of this user;
            # keep a single credential or the pair confuses dedup and listing.
            db.execute("UPDATE credentials SET disabled=1 WHERE id=?", (found[0]["id"],))
        return int(cred["id"]), ""
    kept = _removed_prefs(source_id, donated_by)
    if kept:
        extra["provider_prefs"] = kept
    if found and found[0]["disabled"]:
        cred = found[0]
        db.execute(
            """UPDATE credentials SET disabled=0, donated_by=?, label=?, secret=?, extra=? WHERE id=?""",
            (donated_by, name, encrypt(key), encrypt(json.dumps(extra)), cred["id"]),
        )
        return int(cred["id"]), ""
    return accounts.add_credential(source_id, name, key, extra=extra, donated_by=donated_by), ""


def disable_credential(cred_id: int, *, secret: str | None = None) -> None:
    """secret: the stored (encrypted) value the failing request used. A key
    replaced since then keeps the row id but not that value, and must not be
    disabled for its predecessor's rejection."""
    if secret is None:
        db.execute("UPDATE credentials SET disabled=1 WHERE id=?", (cred_id,))
    else:
        db.execute("UPDATE credentials SET disabled=1 WHERE id=? AND secret=?", (cred_id, secret))


def _credit_hold(obj) -> bool:
    """A 402 for OpenRouter's up-front cost hold (in-flight budget full, or
    this one request's estimate too big for it), not an empty balance."""
    err = obj.get("error") if isinstance(obj, dict) else None
    meta = err.get("metadata") if isinstance(err, dict) and isinstance(err.get("metadata"), dict) else {}
    return (meta.get("reason") in ("in_flight_budget_exhausted", "weight_exceeds_budget")
            or meta.get("limit_source") == "openrouter_in_flight_budget")


def _is_auth_failure(status: int, obj) -> bool:
    if status == 401:
        return True
    if status != 403 or not isinstance(obj, dict):
        return False
    # Only the error's own code/message: metadata (e.g. a moderation 403's
    # flagged_input) carries the user's prompt text.
    err = obj.get("error")
    if isinstance(err, dict):
        text = f"{err.get('code') or ''} {err.get('message') or ''}"
    else:
        text = str(err or "")
    text = text.lower()[:1000]
    return any(marker in text for marker in ("invalid api key", "invalid_api_key", "authentication", "unauthorized"))


def listable_models(names: list[str], user_id: int | None) -> list[str]:
    """The shared catalog is listed only to users with their own key."""
    return names if user_id and user_has_openrouter(user_id) else []


def models_for_user(user_id: int | None, catalog: dict | None = None) -> list[str]:
    """The SKUs this account lists: its key's catalog minus what it turned off."""
    from ..providers import model_prefs

    catalog = catalog or (_catalog[1] if _catalog else _empty_catalog())
    if not user_id or not user_has_openrouter(user_id):
        return []
    names = [public_id(mid) for mid in (catalog.get("free_ids") or []) + (catalog.get("paid_ids") or [])]
    return model_prefs.visible("openrouter", user_id, names)


def denied_reason(model: str, user_id: int | None, catalog: dict | None = None) -> str | None:
    """If this is a known OpenRouter model the user cannot call, say why."""
    catalog = catalog or (_catalog[1] if _catalog else None)
    if not catalog:
        return None
    if not looks_like_openrouter_id(model):
        # Pool ids never run on a personal key; point at the explicit SKU.
        for author in ("z-ai", "x-ai", "openai"):
            if f"{author}/{model}" in (catalog.get("by_id") or {}):
                return (
                    f"{model} runs on its subscription pool, which is not connected for your account. "
                    f"With an OpenRouter key, pick openrouter/{author}/{model} instead."
                )
        return None
    rec = (catalog.get("by_id") or {}).get(upstream_id(model))
    if not rec:
        return None
    if not (user_id and user_has_openrouter(user_id)):
        return "Connect an OpenRouter API key to use OpenRouter models."
    from ..providers import model_prefs

    public = public_id(upstream_id(model))
    if model_prefs.allowed("openrouter", user_id, public):
        return None
    prefs = model_prefs.load(user_id, "openrouter")
    group = "free" if rec.get("free") else "paid"
    if public not in prefs["models"] and not model_prefs.group_on("openrouter", group, prefs):
        if group == "free":
            return "Free OpenRouter models are turned off for this account."
        return "That paid OpenRouter model is not enabled for your account. Manage the list on the Sources page."
    return "That OpenRouter model is turned off for your account. Turn it on under Sources."


def _chat_payload(
    body: dict, upstream: str, *, free: bool, session_id: str | None = None, prefs: dict | None = None,
    order: list[str] | None = None, sticky: str | None = None,
) -> dict:
    payload = dict(body)
    payload["model"] = upstream
    payload.pop("models", None)
    if any(isinstance(m, dict) and "claude_thinking" in m for m in payload.get("messages") or []):
        # Pool-native reasoning blocks (e.g. ChatGPT encrypted items kept for a
        # pool id that fell back here) are not OpenRouter message fields.
        payload["messages"] = [
            {k: v for k, v in m.items() if k != "claude_thinking"} if isinstance(m, dict) else m
            for m in payload["messages"]
        ]
    effort = payload.pop("reasoning_effort", None)
    if isinstance(effort, str):
        reasoning = dict(payload["reasoning"]) if isinstance(payload.get("reasoning"), dict) else {}
        reasoning["effort"] = effort
        payload["reasoning"] = reasoning
    # OpenRouter's own sticky-routing knob. The scoped Fuse id namespaces the
    # client's key per user+model so shared/global keys can't cross-group.
    payload.pop("session_id", None)
    if session_id:
        payload["session_id"] = session_id[:256]
        # Overwrite any raw client prompt_cache_key with the scoped id too:
        # OpenRouter falls back to it as the routing key and it must not leak
        # or collide on a raw thread identifier.
        payload["prompt_cache_key"] = session_id[:256]
    if upstream.startswith("anthropic/"):
        # Anthropic prompt caching is opt-in via cache_control; a sticky
        # session alone routes but never caches. The top-level directive lets
        # OpenRouter place and advance the breakpoint on the last cacheable
        # block. Other providers get no such global field.
        payload.setdefault("cache_control", {"type": "ephemeral", "ttl": "1h"})
    caller_provider = payload.get("provider")
    provider = dict(caller_provider) if isinstance(caller_provider, dict) else {}
    ours = _provider_routing(prefs, upstream, order)
    if "sort" in provider or "order" in provider:
        # The caller already chose how to rank providers; one ranking only.
        ours.pop("sort", None)
        ours.pop("order", None)
    for key, value in ours.items():
        provider.setdefault(key, value)
    if sticky and "order" not in (caller_provider or {}) and sticky in (provider.get("only") or [sticky]):
        rest = [t for t in provider.get("order") or [] if t.split("/", 1)[0] != sticky]
        provider["order"] = [sticky, *rest][: routing.ORDER_MAX]
    if not free and payload.get("max_tokens") is None and payload.get("max_completion_tokens") is None:
        # OpenRouter holds a paid request's worst-case cost (input plus
        # max_tokens, or a large fixed cap when unset) against a fraction of
        # the balance before it runs. Unset, Kimi K3.1 Pro's estimate passed
        # $5 and a $5 balance got 402 weight_exceeds_budget.
        payload["max_tokens"] = DEFAULT_MAX_TOKENS
    if free:
        max_price = dict(provider.get("max_price")) if isinstance(provider.get("max_price"), dict) else {}
        max_price["prompt"] = 0
        max_price["completion"] = 0
        provider["max_price"] = max_price
        provider["allow_fallbacks"] = True
    else:
        # session_id already gives OpenRouter sticky routing toward the
        # provider that holds this conversation's cache; disabling fallbacks
        # here would turn a provider outage into a hard failure.
        provider.setdefault("allow_fallbacks", True)
    payload["provider"] = provider
    return payload


class OpenRouterSource:
    type_id = "openrouter"

    def __init__(self, row, cfg: dict, creds):
        self.source_id = row["id"]
        self.name = row["name"]
        self.cfg = cfg
        self.creds = list(creds)

    async def models(self, *, user_id: int | None = None) -> list[str]:
        """The whole shared catalog; listable_models and the user's model
        choices narrow it per user."""
        catalog = await fetch_catalog()
        return [public_id(mid) for mid in (catalog.get("free_ids") or []) + (catalog.get("paid_ids") or [])]

    async def chat(self, body: dict, *, session_id: str | None = None, user_id: int | None = None, affinity_id: str | None = None) -> ChatResult:
        catalog = await fetch_catalog()
        requested = str(body.get("model") or "")
        upstream = upstream_id(requested)
        rec = catalog.get("by_id", {}).get(upstream)
        free = bool(rec and rec.get("free")) or model_is_free(upstream, catalog)
        picked = pick_key_for(user_id, source_id=self.source_id)
        if picked is None:
            return ChatResult(
                status=403,
                body={"error": "Connect an OpenRouter API key to use OpenRouter models."},
                model=upstream,
            )
        cred, extra, key, _via = picked
        prefs = provider_prefs(user_id)
        payload = _chat_payload(
            body, upstream, free=free, session_id=session_id, prefs=prefs, order=await _order_for(upstream, prefs),
            sticky=sticky_provider(session_id),
        )
        reasoning = payload.get("reasoning")
        if rec and (rec.get("reasoning") or {}).get("mandatory") and isinstance(reasoning, dict) and reasoning.get("effort") == "none":
            # A mandatory-reasoning model rejects "none" (e.g. an effort saved
            # before the catalog said so): leave the effort to its default.
            payload["reasoning"] = {k: v for k, v in reasoning.items() if k != "effort"}
        fill_reasoning(payload)
        client = http_pool.client(httpx.Timeout(300.0, connect=15.0))
        own_cap = payload.get("max_tokens") == DEFAULT_MAX_TOKENS and body.get("max_tokens") is None
        while True:
            status, obj, stream, usage, response_headers = await openai_chat(
                client,
                BASE_URL + "/chat/completions",
                _headers(key),
                payload,
            )
            if not (own_cap and status == 402 and payload["max_tokens"] > MIN_MAX_TOKENS and _credit_hold(obj)):
                break
            # Refused before any provider ran, so free to resend: a smaller
            # cap is a smaller hold, which may fit beside the requests still
            # held (a dropped stream's included).
            payload = {**payload, "max_tokens": payload["max_tokens"] // 2}
        if status == 200:
            forget_error(cred["id"])
        if stream is not None:
            inner = stream

            async def _pin_on_finish():
                try:
                    async for chunk in inner:
                        yield chunk
                finally:
                    await inner.aclose()
                    if inner.usage.get("stream_status") == "complete":
                        await _remember_provider(session_id, inner.usage.get("provider_name"))

            stream = UsageStream(_pin_on_finish(), inner.usage, cleanup=(inner.aclose,))
            return ChatResult(status=200, stream=stream, credential_id=cred["id"], model=upstream)
        if status == 200 and isinstance(obj, dict) and not obj.get("error"):
            await _remember_provider(session_id, obj.get("provider"))
        if _is_auth_failure(status, obj):
            # One rejection can be transient; disable only when it repeats.
            if auth_failure_confirmed(cred["id"]):
                disable_credential(cred["id"], secret=cred["secret"])
            status = 502
            obj = {"error": {"message": "OpenRouter rejected the configured API key"}}
        return ChatResult(
            status=status,
            body=obj,
            usage=usage,
            credential_id=cred["id"],
            model=upstream,
            response_headers=response_headers,
        )


async def resolve(model: str, user_id: int | None) -> tuple[str, bool] | None:
    """Return (upstream_id, free) for a directly callable OpenRouter slug.

    A SKU is callable while the user's model choices leave it on
    (app/providers/model_prefs.py); usage bills to that user's key."""
    if not looks_like_openrouter_id(model):
        return None
    catalog = await fetch_catalog()
    upstream = upstream_id(model)
    rec = (catalog.get("by_id") or {}).get(upstream)
    if rec is None:
        return None
    if not (user_id and user_has_openrouter(user_id)):
        return None
    from ..providers import model_prefs

    if not model_prefs.allowed("openrouter", user_id, public_id(upstream)):
        return None
    return upstream, bool(rec.get("free"))
