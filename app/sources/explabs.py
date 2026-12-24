from __future__ import annotations

import asyncio
import json
import time
import weakref
from urllib.parse import quote

import httpx

from ..providers.spec import CATALOG_TTL
from .. import accounts, db
from ..crypto import encrypt
from ..providers.reasoning import fill_reasoning
from ..proxy import openai_chat
from . import http_pool
from .base import ChatResult
from .pool_pick import auth_failure_confirmed, forget_error

BASE_URL = "https://api.experientiallabs.ai/v1"
CATALOG_URL = "https://api.experientiallabs.ai/api/models"
PUBLIC_PREFIX = "explabs/"
PROVIDERS_TTL = 600.0
MAX_PINNED_MODELS = 200
MAX_PINS = 50

_catalogs: dict[int, tuple[tuple, float, dict]] = {}
# Weak, like workspace._mutation_locks: pruning unlocked entries dropped a
# lock between its release and the woken waiter taking it.
_locks: weakref.WeakValueDictionary = weakref.WeakValueDictionary()
_errors: dict[int, str] = {}
_refreshing: dict[int, asyncio.Task] = {}
# (key revision, upstream slug) -> (fetched at, rows): BYOK lanes differ per key.
_providers: dict[tuple, tuple[float, list[dict]]] = {}


class CatalogError(RuntimeError):
    def __init__(self, message: str, *, invalid_key: bool = False):
        super().__init__(message)
        self.invalid_key = invalid_key


def ensure_explabs_source() -> int:
    from . import _ensure_typed_source

    return _ensure_typed_source("explabs", "Experiential Labs", {"base_url": BASE_URL})


def public_id(model: str) -> str:
    return PUBLIC_PREFIX + model


def _remember_windows(catalog: dict) -> None:
    """Keep each model's real window so window_for() without a live catalog
    (cold process, meter recompute) does not fall back to the type default."""
    from .. import context_meter as ctxmod

    windows: dict[str, int] = {}
    for mid, rec in (catalog.get("by_id") or {}).items():
        window = rec.get("context_length")
        if isinstance(window, int) and not isinstance(window, bool) and window > 0:
            # Both the Fuse id and the bare upstream id: chat meters resolve
            # either form depending on where the recompute happens.
            ctxmod.remember_window("explabs", public_id(mid), window)
            ctxmod.remember_window("explabs", mid, window)
            windows.update({public_id(mid): window, mid: window})
    ctxmod.store_windows("explabs", windows)


def upstream_id(model: str) -> str:
    return model[len(PUBLIC_PREFIX):] if model.startswith(PUBLIC_PREFIX) else model


def user_credential(user_id: int | None, source_id: int | None = None):
    if not user_id:
        return None
    if source_id is None:
        source = db.fetchone_memo("SELECT id FROM sources WHERE type='explabs' AND enabled=1")
        if not source:
            return None
        source_id = source["id"]
    return db.fetchone_memo(
        "SELECT * FROM credentials WHERE source_id=? AND donated_by=? AND disabled=0 ORDER BY id LIMIT 1",
        (source_id, user_id),
    )


def user_has_explabs(user_id: int | None) -> bool:
    return user_credential(user_id) is not None


def _revision(cred) -> tuple:
    return cred["id"], cred["secret"]


def cached_catalog(user_id: int | None) -> dict | None:
    cred = user_credential(user_id)
    hit = _catalogs.get(user_id)
    if cred and hit and hit[0] == _revision(cred):
        return hit[2]
    return None


def cached_models(user_id: int | None, *, fresh: bool = False) -> list[str] | None:
    """The current key's model ids without waiting on the network, or None
    before the first fetch. A stale catalog refreshes in the background:
    every page that lists models used to wait on two upstream round trips."""
    catalog = cached_catalog(user_id)
    if catalog is None:
        return None
    hit = _catalogs.get(user_id)
    stale = hit and time.monotonic() - hit[1] >= CATALOG_TTL
    if stale and fresh:
        return None
    if stale and user_id not in _refreshing:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None  # a sync route (the Sources page): the next async listing refreshes it
        if loop is not None:
            task = loop.create_task(fetch_catalog(user_id))
            _refreshing[user_id] = task
            task.add_done_callback(lambda done: (_refreshing.pop(user_id, None), done.cancelled() or done.exception()))
    return [public_id(mid) for mid in catalog["by_id"]]


def clear_catalog(user_id: int) -> None:
    _catalogs.pop(user_id, None)
    _errors.pop(user_id, None)


def access_state(user_id: int) -> dict:
    owned = user_has_explabs(user_id)
    catalog = cached_catalog(user_id) or {}
    return {
        "ok": owned, "user_key": owned, "reason": "user" if owned else "none",
        "model_count": len(catalog.get("by_id", {})),
        "last_error": _errors.get(user_id, ""),
    }


def _catalog(payload) -> dict:
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise CatalogError("Experiential Labs returned an invalid model catalog.")
    records = {}
    for item in payload["data"]:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"].strip():
            raise CatalogError("Experiential Labs returned an invalid model catalog.")
        records[item["id"]] = dict(item)
    return {"by_id": records}


async def _fetch(key: str) -> dict:
    headers = {"Authorization": f"Bearer {key}"}
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            response = await client.get(BASE_URL + "/models", headers=headers)
            if response.status_code == 401:
                raise CatalogError("Experiential Labs rejected the API key.", invalid_key=True)
            if response.status_code != 200:
                raise CatalogError(f"Could not load Experiential Labs models (HTTP {response.status_code}).")
            catalog = _catalog(response.json())
            # Metadata is optional; the authenticated callable list is authoritative.
            try:
                metadata = await client.get(CATALOG_URL, headers=headers)
                if metadata.status_code == 200:
                    payload = metadata.json()
                    rows = payload.get("models", payload.get("data", [])) if isinstance(payload, dict) else payload
                    if isinstance(rows, list):
                        for row in rows:
                            if not isinstance(row, dict):
                                continue
                            entry = row.get("model", row)
                            if not isinstance(entry, dict):
                                continue
                            mid = entry.get("slug")
                            rec = catalog["by_id"].get(mid)
                            if rec is None:
                                continue
                            rec["name"] = entry.get("display_name") or mid
                            rec["context_length"] = entry.get("context_window") or rec.get("context_length")
                            rec["supported_parameters"] = entry.get("supported_params") or {}
                            inputs = entry.get("input_modalities")
                            if isinstance(inputs, list):
                                rec["image"] = "image" in inputs
                            efforts = []
                            for provider in row.get("providers", []):
                                if not isinstance(provider, dict) or provider.get("available_to_org") is False or provider.get("routable") is False:
                                    continue
                                caps = provider.get("capabilities") or {}
                                if isinstance(caps, dict):
                                    for effort in caps.get("supported_reasoning_efforts") or []:
                                        if isinstance(effort, str) and effort not in efforts:
                                            efforts.append(effort)
                            rec["reasoning_efforts"] = efforts
                            outputs = entry.get("output_modalities")
                            if isinstance(outputs, list) and "text" not in outputs:
                                catalog["by_id"].pop(mid, None)
            except (httpx.HTTPError, ValueError, TypeError):
                pass
            return catalog
    except CatalogError:
        raise
    except (httpx.HTTPError, ValueError):
        raise CatalogError("Could not reach Experiential Labs or read its model catalog.") from None


async def fetch_catalog(user_id: int | None, *, force: bool = False) -> dict:
    if not user_id:
        return {"by_id": {}}
    if len(_catalogs) > 512:
        now = time.monotonic()
        for k in [k for k, v in _catalogs.items() if now - v[1] > CATALOG_TTL]:
            _catalogs.pop(k, None)
            _errors.pop(k, None)
    async with _locks.setdefault(user_id, asyncio.Lock()):
        cred = user_credential(user_id)
        if not cred:
            clear_catalog(user_id)
            return {"by_id": {}}
        revision = _revision(cred)
        hit = _catalogs.get(user_id)
        if not force and hit and hit[0] == revision and time.monotonic() - hit[1] < CATALOG_TTL:
            return hit[2]
        try:
            catalog = await _fetch(accounts.cred_secret(cred))
        except CatalogError as exc:
            current = user_credential(user_id)
            if not current or _revision(current) != revision:
                return {"by_id": {}}
            _errors[user_id] = str(exc)
            if exc.invalid_key:
                # One 401 can be transient: disable on the second strike.
                if auth_failure_confirmed(cred["id"]):
                    disable_credential(cred["id"])
                _errors[user_id] = str(exc)
                return {"by_id": {}}
            if hit and hit[0] == revision:
                return hit[2]
            raise
        current = user_credential(user_id)
        if not current or _revision(current) != revision:
            return {"by_id": {}}
        _catalogs[user_id] = (revision, time.monotonic(), catalog)
        _remember_windows(catalog)
        _errors.pop(user_id, None)
        forget_error(cred["id"])
        return catalog


async def add_user_key(source_id: int, raw: str, user_id: int, *, label: str = "") -> tuple[int | None, str]:
    async with _locks.setdefault(user_id, asyncio.Lock()):
        return await _add_user_key(source_id, raw, user_id, label=label)


async def _add_user_key(source_id: int, raw: str, user_id: int, *, label: str = "") -> tuple[int | None, str]:
    key = (raw or "").strip()
    if not key or len(key) > 4096 or any(ord(ch) < 32 for ch in key):
        return None, "Enter an Experiential Labs API key."
    try:
        catalog = await _fetch(key)
    except CatalogError as exc:
        return None, str(exc)
    for row in db.fetchall("SELECT * FROM credentials WHERE source_id=? AND disabled=0", (source_id,)):
        if row["donated_by"] != user_id and accounts.cred_secret(row) == key:
            return None, "That key is already linked to another account."
    name = (label or "").strip()[:80] or "Experiential Labs key"
    existing = user_credential(user_id, source_id)
    if existing:
        cred_id = existing["id"]
        pins = _pins(existing)  # a replaced key keeps the user's provider pins
        extra = {"role": "user", **({"provider_pins": pins} if pins else {})}
        db.execute(
            "UPDATE credentials SET label=?, secret=?, extra=? WHERE id=? AND donated_by=? AND disabled=0",
            (name, encrypt(key), encrypt(json.dumps(extra)), cred_id, user_id),
        )
    else:
        pins = _removed_pins(source_id, user_id)  # linking a key again keeps the user's pins
        cred_id = accounts.add_credential(source_id, name, key, extra={"role": "user", **({"provider_pins": pins} if pins else {})},
                                          donated_by=user_id)
    clear_catalog(user_id)
    current = user_credential(user_id, source_id)
    if current and current["id"] == cred_id:
        _catalogs[user_id] = (_revision(current), time.monotonic(), catalog)
        _remember_windows(catalog)
    return int(cred_id), ""


def disable_credential(cred_id: int) -> None:
    row = db.fetchone("SELECT donated_by FROM credentials WHERE id=?", (cred_id,))
    db.execute("UPDATE credentials SET disabled=1 WHERE id=?", (cred_id,))
    if row and row["donated_by"]:
        clear_catalog(row["donated_by"])


async def resolve(model: str, user_id: int | None) -> str | None:
    if not model.startswith(PUBLIC_PREFIX) or not user_has_explabs(user_id):
        return None
    try:
        catalog = await fetch_catalog(user_id)
    except CatalogError:
        # First-ever fetch failing must degrade to "not routable now", not
        # raise out of pick() and turn the chat request into a 500.
        return None
    upstream = upstream_id(model)
    return upstream if upstream in catalog["by_id"] else None


# --- Provider pins ----------------------------------------------------------------
#
# A user's pins live in their key's credential extra as
# "provider_pins": {upstream slug: [provider names]}; chat sends them as
# provider.only, which the gateway matches against provider names.

def _price(nano_per_million) -> float | None:
    rate = _number(nano_per_million)
    return round(rate / 1e9, 6) if rate is not None else None


def _number(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return None
    return float(value)


def _cost(row: dict) -> tuple:
    if row["input"] is None or row["output"] is None:
        return (1, 0.0)
    return (0, row["input"] + row["output"])


def _provider_rows(payload) -> list[dict]:
    """One row per provider name, cheapest first. A name with several lanes
    (a public lane and the user's BYOK lane) shows its cheapest lane and is
    up when any of its lanes is."""
    rows: dict[str, dict] = {}
    lanes = payload.get("providers") if isinstance(payload, dict) else None
    for lane in lanes if isinstance(lanes, list) else []:
        if not isinstance(lane, dict) or not isinstance(lane.get("provider"), str) or not lane["provider"].strip():
            continue
        name = lane["provider"].strip()[:64]
        uptime = _number(lane.get("uptime_30d"))
        if uptime is None:
            uptime = _number(lane.get("uptime_recent"))
        throughput = _number(lane.get("throughput_tps"))
        latency = _number(lane.get("latency_p50_ms"))
        row = {
            "slug": name,
            "name": name,
            "input": _price(lane.get("input_nano_usd_per_million")),
            "output": _price(lane.get("output_nano_usd_per_million")),
            "cache_read": _price(lane.get("cached_input_nano_usd_per_million")),
            "context": None,
            "uptime": round(uptime, 1) if uptime is not None else None,
            "up": lane.get("status", "active") == "active" and lane.get("routable") is not False
            and lane.get("available_to_org") is not False,
            "quantization": "",
            "throughput": round(throughput, 1) if throughput is not None else None,
            "latency": round(latency / 1000, 3) if latency is not None else None,
            "privacy_url": "",
            "variants": [],
        }
        seen = rows.get(name)
        if seen is None or _cost(row) < _cost(seen):
            rows[name] = {**row, "up": row["up"] or bool(seen and seen["up"])}
        else:
            seen["up"] = seen["up"] or row["up"]
    return sorted(rows.values(), key=_cost)


async def fetch_model_providers(user_id: int | None, upstream: str) -> list[dict] | None:
    """Providers the user's key can pin for one model. None when there is no
    key, or Experiential Labs could not be reached and nothing is cached."""
    cred = user_credential(user_id)
    if not cred:
        return None
    key = (_revision(cred), upstream)
    now = time.monotonic()
    hit = _providers.get(key)
    if hit and now - hit[0] < PROVIDERS_TTL:
        return hit[1]
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            r = await client.get(
                f"{CATALOG_URL}/{quote(upstream, safe='')}/providers",
                headers={"Authorization": f"Bearer {accounts.cred_secret(cred)}"},
            )
            r.raise_for_status()
            rows = _provider_rows(r.json())
    except (httpx.HTTPError, ValueError):
        return hit[1] if hit else None
    if len(_providers) >= 512 and key not in _providers:
        _providers.pop(min(_providers, key=lambda k: _providers[k][0]), None)
    _providers[key] = (now, rows)
    return rows


def _pins(cred) -> dict[str, list[str]]:
    raw = accounts.cred_extra(cred).get("provider_pins")
    raw = raw if isinstance(raw, dict) else {}
    return {
        str(mid): [s for s in names if isinstance(s, str) and s][:MAX_PINS]
        for mid, names in raw.items()
        if isinstance(names, list) and names
    }


def _removed_pins(source_id: int, user_id: int) -> dict[str, list[str]]:
    """The pins of this user's latest removed key that had any."""
    for row in db.fetchall("SELECT * FROM credentials WHERE source_id=? AND donated_by=? AND disabled=1 ORDER BY id DESC",
                           (source_id, user_id)):
        try:
            pins = _pins(row)
        except Exception:
            continue
        if pins:
            return pins
    return {}


def provider_pins(user_id: int | None) -> dict[str, list[str]]:
    cred = user_credential(user_id)
    return _pins(cred) if cred else {}


def pinned_counts(user_id: int | None) -> dict[str, int]:
    return {mid: len(names) for mid, names in provider_pins(user_id).items()}


def set_model_providers(user_id: int, upstream: str, names: list[str]) -> bool:
    """Empty names restores the gateway's own routing for that model. False
    without a key or past MAX_PINNED_MODELS."""
    cred = user_credential(user_id)
    if not cred:
        return False
    extra = accounts.cred_extra(cred)
    pins = _pins(cred)
    clean = list(dict.fromkeys(n.strip()[:64] for n in names if isinstance(n, str) and n.strip()))[:MAX_PINS]
    if clean:
        if upstream not in pins and len(pins) >= MAX_PINNED_MODELS:
            return False
        pins[upstream] = clean
    else:
        pins.pop(upstream, None)
    extra["provider_pins"] = pins
    accounts.update_extra(cred["id"], extra)
    return True


class ExperientialLabsSource:
    type_id = "explabs"

    def __init__(self, row, cfg: dict, creds):
        self.source_id = row["id"]
        self.name = row["name"]
        self.cfg = cfg

    async def models(self, *, user_id: int | None = None) -> list[str]:
        catalog = await fetch_catalog(user_id)
        return [public_id(mid) for mid in catalog["by_id"]]

    async def chat(self, body: dict, *, session_id: str | None = None, user_id: int | None = None, affinity_id: str | None = None) -> ChatResult:
        cred = user_credential(user_id, self.source_id)
        model = upstream_id(str(body.get("model") or ""))
        if not cred:
            return ChatResult(status=403, body={"error": {"message": "Connect an Experiential Labs API key."}}, model=model)
        revision = _revision(cred)
        try:
            catalog = await fetch_catalog(user_id)
        except CatalogError as exc:
            # Transient catalog outage: fail this request cleanly instead of
            # an unhandled exception. The chat itself never needed the catalog.
            return ChatResult(
                status=502,
                body={"error": {"message": str(exc)}},
                credential_id=cred["id"],
                model=model,
            )
        current = user_credential(user_id, self.source_id)
        if not current or _revision(current) != revision:
            return ChatResult(status=403, body={"error": {"message": "Experiential Labs key changed. Retry the request."}}, model=model)
        if model not in catalog["by_id"]:
            return ChatResult(status=404, body={"error": {"message": "Model is not available to your Experiential Labs key."}}, model=model)
        payload = {k: v for k, v in body.items() if not k.startswith("_fuse") and k not in ("session_id", "models")}
        payload["model"] = model
        if session_id:
            # Cache-aware routing hint: the tenant-scoped id, never the raw client key.
            payload["prompt_cache_key"] = session_id[:256]
        pins = _pins(cred).get(model)
        if pins and "provider" not in payload:
            payload["provider"] = {"only": list(pins), "allow_fallbacks": True}
        if isinstance(payload.get("messages"), list):
            payload["messages"] = [
                {k: v for k, v in message.items() if not k.startswith("_fuse")}
                if isinstance(message, dict) else message
                for message in payload["messages"]
            ]
        fill_reasoning(payload)
        gateway_headers = {}
        responses = []

        def capture_headers(response):
            responses.append(response)
            for name in ("x-request-id", "x-gateway-provider", "x-gateway-replay-repair"):
                value = response.headers.get(name)
                if value and not any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
                    gateway_headers[name] = value[:256]

        status, obj, stream, usage, headers = await openai_chat(
            http_pool.client(httpx.Timeout(300.0, connect=15.0)), BASE_URL + "/chat/completions",
            {"Authorization": f"Bearer {accounts.cred_secret(cred)}"}, payload, on_response=capture_headers,
        )
        if stream is not None:
            async def close_stream():
                for response in responses:
                    await response.aclose()

            stream._on_close = close_stream
        if status == 200:
            forget_error(cred["id"])
        if status == 401:
            current = user_credential(user_id, self.source_id)
            if current and _revision(current) == revision and auth_failure_confirmed(cred["id"]):
                disable_credential(cred["id"])
            obj = {"error": {"message": "Experiential Labs rejected the configured API key.", "code": "invalid_key"}}
            status = 502
        return ChatResult(status=status, body=obj, stream=stream, usage=usage, credential_id=cred["id"], model=model, response_headers={**headers, **gateway_headers})
