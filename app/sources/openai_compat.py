from __future__ import annotations

import asyncio
import json
import threading
import time

import httpx

from ..providers.spec import CATALOG_TTL, catalog_forced
from .. import accounts, context_meter as ctxmod, db
from ..providers.reasoning import fill_reasoning
from ..proxy import UsageStream, openai_chat
from . import http_pool
from .base import ChatResult
from .pool_pick import AUTH_RECHECK_SECONDS, Failover, cooling_down, note_failure
from .pool_session import bind, lookup

# Rotation cursors must survive source reconstruction: routing builds a fresh
# OpenAICompatSource per request, so an instance attribute resets to key #1
# every time and "rotation" silently degenerates to always-first-key.
_cursors: dict[int, int] = {}
_cursor_lock = threading.Lock()
_models_cache: dict[int, tuple[float, list[str]]] = {}
_MODELS_TTL = CATALOG_TTL
CATALOG_BYTES = 16 * 1024 * 1024

ROTATION_MODES = ("none", "every_request", "round_robin", "sticky")


def _advance(source_id: int, n: int) -> int:
    with _cursor_lock:
        start = _cursors.get(source_id, 0) % n
        _cursors[source_id] = start + 1
    return start


def reset_cursors() -> None:
    with _cursor_lock:
        _cursors.clear()


def _v1(url: str) -> str:
    u = url.rstrip("/")
    return u if u.endswith("/v1") else u + "/v1"


async def catalog_json(response: httpx.Response):
    """Bound decoded bytes even with compression or no Content-Length."""
    data = bytearray()
    async for chunk in response.aiter_bytes():
        if len(data) + len(chunk) > CATALOG_BYTES:
            raise ValueError("model catalog too large")
        data.extend(chunk)
    return json.loads(data)


def catalog_rows(data) -> list[dict]:
    items = data.get("data") if isinstance(data, dict) else data
    if not isinstance(items, list) or (isinstance(data, dict) and data.get("error")):
        raise ValueError("invalid model catalog")
    for row in items:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"].strip():
            raise ValueError("invalid model id")
        row["id"].encode("utf-8")
    return items


class OpenAICompatSource:
    type_id = "openai"
    send_cache_key = True  # session-scoped prompt_cache_key on every request

    def __init__(self, row, cfg: dict, creds):
        self.source_id = row["id"]
        self.name = row["name"]
        # Pin kind is per source: two OpenAI-compat sources with the same
        # scoped session id must not share a pin and swap each other's key.
        self.pin_kind = f"openai:{self.source_id}"
        self.cfg = cfg
        self.creds = list(creds)
        rotation = cfg.get("rotation")
        if rotation not in ROTATION_MODES:
            rotation = "none" if len(self.creds) <= 1 else "sticky"
        self.rotation = rotation

    def _url(self) -> str:
        return _v1(self.cfg.get("base_url") or "http://127.0.0.1:8080")

    def _headers(self, key: str) -> dict:
        h = {"Content-Type": "application/json"}
        if key:
            h["Authorization"] = f"Bearer {key}"
        h.update(self.cfg.get("extra_headers") or {})
        return h

    def _next_creds(self, exclude: set[int] | None = None, prefer_id: int | None = None):
        exclude = exclude or set()
        if not self.creds:
            return []
        # Keys cooling after a failed request go last (stable: rotation kept).
        ready, cooling = [], []
        for cred in self.creds:
            if cred["id"] not in exclude:
                (cooling if cooling_down(cred["id"]) else ready).append(cred)
        pool = ready + cooling
        if not pool:
            return []
        if prefer_id is not None:
            preferred = [c for c in pool if c["id"] == prefer_id]
            if preferred:
                return preferred + [c for c in pool if c["id"] != prefer_id]
        if self.rotation in ("every_request", "round_robin"):
            rotating = ready or cooling
            start = _advance(self.source_id, len(rotating))
            return rotating[start:] + rotating[:start] + (cooling if ready else [])
        return pool

    async def models(self, *, user_id: int | None = None) -> list[str]:
        if not self.creds:
            return []
        hit = _models_cache.get(self.source_id)
        if hit and not catalog_forced.get() and time.time() - hit[0] < _MODELS_TTL:
            return list(hit[1])
        from .custom_endpoint import catalog_facts

        for cred in self._next_creds():
            key = accounts.cred_secret(cred)
            try:
                async with asyncio.timeout(30), http_pool.client(30).stream(
                    "GET", self._url() + "/models", headers=self._headers(key)
                ) as r:
                    if r.status_code != 200:
                        continue
                    rows = catalog_rows(await catalog_json(r))
            except (httpx.HTTPError, OSError, ValueError, RecursionError):
                continue
            names = [m["id"] for m in rows]
            windows: dict[str, int] = {}
            for row in rows:
                window = catalog_facts(row)[1]
                if window:
                    ctxmod.remember_window(self.type_id, row["id"], window, source_id=self.source_id)
                    # The smallest any server of this type reports for the name.
                    windows[row["id"]] = ctxmod.cached_window(self.type_id, row["id"]) or window
            ctxmod.store_windows(self.type_id, windows, self.source_id)
            if names:
                _models_cache[self.source_id] = (time.time(), names)
            return names
        return []

    def _stream_result(self, stream, collected: dict, cred, session_id: str | None, model: str, attempts: list[dict]) -> ChatResult:
        if not session_id:
            result = ChatResult(status=200, stream=stream, credential_id=cred["id"], model=model)
            result.attempts = attempts
            return result
        cid = cred["id"]

        async def _bind_on_finish():
            try:
                async for chunk in stream:
                    yield chunk
            finally:
                close = getattr(stream, "aclose", None)
                if close is not None:
                    await close()
                if (collected or {}).get("stream_status") == "complete":
                    await asyncio.to_thread(bind, self.pin_kind, session_id, cid)

        wrapped = UsageStream(_bind_on_finish(), collected, cleanup=(stream.aclose,))
        result = ChatResult(status=200, stream=wrapped, credential_id=cid, model=model)
        result.attempts = attempts
        return result

    async def chat(self, body: dict, *, session_id: str | None = None, user_id: int | None = None, affinity_id: str | None = None) -> ChatResult:
        if not self.creds:
            return ChatResult(status=503, body={"error": "No keys configured for this source"})
        tried: set[int] = set()
        attempts: list[dict] = []
        last = ChatResult(status=503, body={"error": "All keys failed"})
        # One key has nothing to choose between: no pin to read or keep.
        pinned = self.rotation == "sticky" and bool(session_id) and len(self.creds) > 1
        prefer_id = await asyncio.to_thread(lookup, self.pin_kind, session_id) if pinned else None
        model = body.get("model", "")
        if self.type_id == "openai":
            body = dict(body)
            fill_reasoning(body)
        failover = Failover()
        cache_key = bool(session_id) and self.send_cache_key
        for cred in self._next_creds(tried, prefer_id=prefer_id):
            tried.add(cred["id"])
            key = accounts.cred_secret(cred)
            while True:
                client = http_pool.client(httpx.Timeout(300.0, connect=15.0))
                if cache_key:
                    # Always send the tenant-scoped id, never the raw client/thread
                    # key: two users picking the same string must not share an
                    # upstream cache-routing group on a shared credential.
                    body = {**body, "prompt_cache_key": str(session_id)[:256]}
                status, obj, stream, usage, response_headers = await openai_chat(
                    client,
                    self._url() + "/chat/completions",
                    self._headers(key),
                    body,
                )
                if not (status == 400 and cache_key and "prompt_cache_key" in str(obj)):
                    break
                # A strict server rejects the unknown field: retry once without it.
                # Nothing ran upstream, so the rejection is not a failed attempt.
                cache_key = False
                body = {k: v for k, v in body.items() if k != "prompt_cache_key"}
            if stream is not None:
                failover.served()
                return self._stream_result(stream, usage, cred, session_id if pinned else None, model, attempts)
            if status == 200:
                failover.served()
                if pinned:
                    await asyncio.to_thread(bind, self.pin_kind, session_id, cred["id"])
            last = ChatResult(
                status=status,
                body=obj,
                usage=usage,
                credential_id=cred["id"],
                model=model,
                response_headers=response_headers,
            )
            if usage.get("failure_phase") in ("request_sent", "response_received"):
                last.attempts = attempts
                return last
            # Rotate only what cannot have generated output upstream: an auth
            # rejection is credential-specific and a 5xx arrived before any
            # tokens. 429 stays terminal (callers must see the rate limit) and
            # 504 is a read timeout — upstream may still be running it. A 5xx
            # fails over to at most FAILOVER_SERVER_ERRORS keys, so one
            # poisonous request cannot walk (and bill) every key.
            if status == 401 or (status in (500, 502, 503) and failover.server_error(cred["id"], status, 30)):
                if status == 401:
                    # Cool the rejected key so later requests start on another.
                    note_failure(cred["id"], cooldown_seconds=AUTH_RECHECK_SECONDS)
                attempts.append({"credential_id": cred["id"], "status": status, "usage": usage or {}})
                continue
            failover.failed(10)
            last.attempts = attempts
            return last
        failover.failed(10)
        if attempts and last.credential_id == attempts[-1].get("credential_id"):
            attempts.pop()
        last.attempts = attempts
        return last
