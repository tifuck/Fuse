"""EndpointSource: one inference server a user added on Sources
(app/endpoints.py keeps their lifecycle and decides who may use them).

Model ids are ep/<slug>/<model>. The owner is served by the newest version of
the endpoint's settings ("latest"); everyone else only by the version an admin
approved ("approved"). Each version's secret headers are one credential row,
labelled with the version. Every request goes through endpoint_net (public
https only, checked where it connects).

A request from anyone but the owner is "borrowed": it carries only the fields
pool_policy lets out on another user's account and nothing that names its
sender, and on a chat-only endpoint no tools and none of the caller's system
prompt either. The owner's terms (config caps and models, like a pool
account's) bound what borrowers run: daily tokens per person and in all, and
which models they list and may call.
"""
from __future__ import annotations

import asyncio
import json
import re
import time

import httpx

from ..providers.spec import CATALOG_TTL
from .. import accounts, usage_recovery
from ..providers.reasoning import fill_reasoning
from ..proxy import UsageStream, openai_chat
from ..security import limiter
from . import endpoint_net
from .base import ChatResult
from .llama import _public_model_id
from . import pool_policy
from .pool_policy import strip_borrowed

TYPE = "endpoint"
PREFIX = "ep/"
MODELS_TTL = CATALOG_TTL
FAILED_TTL = 60.0
MAX_MODELS = 200
CONCURRENCY = 8  # requests in flight per endpoint
QUEUE_WAIT_S = 30.0
STREAM_MAX_S = 1800.0
BORROWED_PER_MINUTE = 120
CHAT_ONLY_PROMPT = "You are a helpful assistant."
_MODEL_ID = re.compile(r"^[A-Za-z0-9._:@+/-]{1,128}$")
_MESSAGE_KEYS = frozenset({"role", "content", "name", "tool_calls", "tool_call_id", "reasoning_content"})
_IDENTIFYING = ("user", "prompt_cache_key", "safety_identifier", "metadata")
CATALOG_TIMEOUT = httpx.Timeout(15.0, connect=10.0)
CHAT_TIMEOUT = httpx.Timeout(300.0, connect=15.0)

# Facts and aliases belong to the same revision, even when both versions
# list an identical public id. Slugs are unique across endpoints.
_Facts = tuple[bool | None, int | None]
_slugs: dict[str, tuple[int, int]] = {}  # slug -> (source id, owner)
_catalogs: dict[tuple[int, str], tuple[float, list[str], dict[str, str], dict[str, _Facts]]] = {}
_catalog_tasks: dict[tuple[int, str], asyncio.Task] = {}
_gates: dict[tuple[int, int], asyncio.Semaphore] = {}


def split(model: str) -> tuple[str, str]:
    """(slug, model) of an ep/<slug>/<model> id, ("", "") otherwise."""
    if not isinstance(model, str) or not model.startswith(PREFIX):
        return "", ""
    slug, _, rest = model[len(PREFIX):].partition("/")
    return (slug, rest) if slug and rest else ("", "")


def cached_facts(model: str, user_id: int | None) -> _Facts:
    slug, _ = split(model)
    source = _slugs.get(slug)
    if source:
        sid, owner = source
        hit = _catalogs.get((sid, "latest" if user_id == owner else "approved"))
        if hit:
            return hit[3].get(model, (None, None))
    return None, None


def forget(source_id: int | None = None) -> None:
    for slug, (sid, _) in list(_slugs.items()):
        if source_id is None or sid == source_id:
            _slugs.pop(slug, None)
    for key in [k for k in _catalogs if source_id is None or k[0] == source_id]:
        _catalogs.pop(key, None)
    for key in [k for k in _catalog_tasks if source_id is None or k[0] == source_id]:
        _catalog_tasks.pop(key)


def catalog_facts(row: dict) -> _Facts:
    """(vision, context window) a /models row states, where it states them:
    llama.cpp's architecture and n_ctx, vLLM's max_model_len, others'
    context_length."""
    arch = row.get("architecture") if isinstance(row.get("architecture"), dict) else {}
    modalities = arch.get("input_modalities")
    vision = "image" in modalities if isinstance(modalities, list) else None
    memory = row.get("memory") if isinstance(row.get("memory"), dict) else {}
    meta = row.get("meta") if isinstance(row.get("meta"), dict) else {}
    found = [m.get("n_ctx") for m in (memory.get("effective"), memory.get("max")) if isinstance(m, dict)]
    found += [row.get("max_model_len"), row.get("context_length"), row.get("context_window"), meta.get("n_ctx_train")]
    window = next((n for n in found if isinstance(n, int) and not isinstance(n, bool) and n > 0), None)
    return vision, window


def chat_only(payload: dict) -> dict:
    """The request without tools, tool traffic or the caller's system prompt."""
    out = {k: v for k, v in payload.items() if k not in ("tools", "tool_choice", "parallel_tool_calls")}
    kept: list[dict] = [{"role": "system", "content": CHAT_ONLY_PROMPT}]
    for msg in payload.get("messages") or []:
        if not isinstance(msg, dict) or msg.get("role") not in ("user", "assistant"):
            continue
        if msg["role"] == "assistant":
            msg = {k: v for k, v in msg.items() if k != "tool_calls"}
            if not msg.get("content"):
                continue
        kept.append(msg)
    out["messages"] = kept
    return out


def caps(cfg: dict) -> dict:
    """Daily tokens borrowers may run: per person and in all; 0 is no limit."""
    raw = cfg.get("caps") if isinstance(cfg.get("caps"), dict) else {}
    out = {}
    for key in ("person", "total"):
        try:
            out[key] = max(0, int(raw.get(key) or 0))
        except (TypeError, ValueError):
            out[key] = 0
    return out


def lent_models(cfg: dict) -> list[str]:
    """The models borrowers may use; [] for every one."""
    models = cfg.get("models")
    return [m for m in models if isinstance(m, str)] if isinstance(models, list) else []


def _gate(source_id: int) -> asyncio.Semaphore:
    key = (id(asyncio.get_running_loop()), source_id)
    gate = _gates.get(key)
    if gate is None:
        if len(_gates) > 4096:
            _gates.clear()
        gate = _gates[key] = asyncio.Semaphore(CONCURRENCY)
    return gate


class EndpointSource:
    type_id = TYPE

    def __init__(self, row, cfg: dict, creds):
        self.source_id = row["id"]
        self.name = row["name"]
        self.cfg = cfg
        self.creds = list(creds)
        self.owner = int(cfg.get("owner") or 0)
        self.slug = str(cfg.get("slug") or "")

    def version(self, user_id: int | None) -> str | None:
        """Which settings serve this user: the owner's newest, else the approved ones."""
        if user_id is not None and int(user_id) == self.owner:
            return "latest"
        return "approved" if isinstance(self.cfg.get("approved"), dict) else None

    def borrowed(self, user_id: int | None) -> bool:
        return user_id is None or int(user_id) != self.owner

    def settings(self, which: str) -> dict:
        found = self.cfg.get(which)
        return found if isinstance(found, dict) else {}

    def base(self, which: str) -> str:
        return str(self.settings(which).get("url") or "").rstrip("/")

    def headers(self, which: str) -> dict:
        out = {"Content-Type": "application/json", "User-Agent": "Fuse"}
        for item in self.settings(which).get("headers") or []:
            out[item["name"]] = item["value"]
        cred = next((c for c in self.creds if c["label"] == which), None)
        if cred is not None:
            secrets = json.loads(accounts.cred_secret(cred) or "{}")
            out.update({k: v for k, v in secrets.items() if isinstance(k, str) and isinstance(v, str)})
        return out

    def listing(self, user_id: int | None) -> dict:
        """The picker family of this endpoint for one user: its name, and its
        owner's email when someone else runs it."""
        which = self.version(user_id) or "approved"
        title = str(self.settings(which).get("name") or self.name)
        shared_by = str(self.cfg.get("owner_email") or "") if self.borrowed(user_id) else ""
        return {"title": f"{title}, shared by {shared_by}" if shared_by else title, "shared_by": shared_by}

    async def fetch_catalog(self, which: str, *, facts: dict[str, _Facts] | None = None) -> tuple[list[str] | None, dict[str, str]]:
        """(public ids, public id -> upstream id) from GET /models, (None, {}) on failure."""
        try:
            r = await endpoint_net.client(CATALOG_TIMEOUT, max_bytes=endpoint_net.CATALOG_BYTES).get(
                self.base(which) + "/models", headers=self.headers(which))
            if r.status_code != 200:
                return None, {}
            data = r.json()
        except (httpx.HTTPError, ValueError):
            return None, {}
        rows = data.get("data") if isinstance(data, dict) else None
        names: list[str] = []
        aliases: dict[str, str] = {}
        for row in rows if isinstance(rows, list) else []:
            raw = row.get("id") if isinstance(row, dict) else None
            if not isinstance(raw, str) or not raw.strip() or len(raw) > 512:
                continue
            raw = raw.strip()
            public = _public_model_id(raw) if raw.lower().endswith(".gguf") or raw.startswith("/") else raw
            if not _MODEL_ID.match(public):
                continue
            pid = f"{PREFIX}{self.slug}/{public}"
            if pid in aliases:
                continue
            aliases[pid] = raw
            names.append(pid)
            if facts is not None:
                facts[pid] = catalog_facts(row)
            if len(names) >= MAX_MODELS:
                break
        return names, aliases

    async def models(self, *, user_id: int | None = None) -> list[str]:
        which = self.version(user_id)
        if not which:
            return []
        key = (self.source_id, which)
        hit = _catalogs.get(key)
        if hit and time.time() < hit[0]:
            return self._lent(list(hit[1]), user_id)
        task = _catalog_tasks.get(key)
        if task is None:
            task = _catalog_tasks[key] = asyncio.create_task(self._refresh_catalog(key, hit))
        names = await asyncio.shield(task)
        return self._lent(list(names), user_id)

    async def _refresh_catalog(self, key, hit) -> list[str]:
        try:
            facts: dict[str, _Facts] = {}
            try:
                names, aliases = await asyncio.wait_for(self.fetch_catalog(key[1], facts=facts), 20)
            except asyncio.TimeoutError:
                names, aliases = None, {}
            if names is None:
                names = hit[1] if hit else []
                catalog = hit[1:] if hit else (names, {}, {})
                ttl = FAILED_TTL
            else:
                catalog = (names, aliases, facts)
                ttl = MODELS_TTL
            if _catalog_tasks.get(key) is asyncio.current_task():
                _slugs[self.slug] = (self.source_id, self.owner)
                _catalogs[key] = (time.time() + ttl, *catalog)
            return names
        finally:
            if _catalog_tasks.get(key) is asyncio.current_task():
                _catalog_tasks.pop(key, None)

    def _lent(self, names: list[str], user_id: int | None) -> list[str]:
        only = lent_models(self.cfg) if self.borrowed(user_id) else []
        return [name for name in names if name in only] if only else names

    def cached_models(self, user_id: int | None, *, fresh: bool = False) -> list[str] | None:
        which = self.version(user_id)
        if not which:
            return []
        hit = _catalogs.get((self.source_id, which))
        if fresh and (not hit or time.time() >= hit[0]):
            return None
        return self._lent(list(hit[1]), user_id) if hit else []

    def _refuse(self, public: str, user_id: int | None) -> ChatResult | None:
        """A borrower's request the owner's terms do not allow, else None."""
        only = lent_models(self.cfg)
        if only and public not in only:
            return ChatResult(status=403, model=public, body={"error": {
                "message": f"{self.name} is not shared for {public}.", "code": "model_not_shared"}})
        limits = caps(self.cfg)
        if usage_recovery.uncertain(self.source_id, None, self.owner, user_id, limits):
            return ChatResult(status=503, model=public, body={"error": {
                "message": "Shared endpoint usage is being reconciled. Try again shortly."}})
        if user_id is not None and pool_policy.over_cap(limits, pool_policy.used_today(self.source_id), None, self.owner, int(user_id)):
            midnight = (int(time.time()) // 86400 + 1) * 86400
            return ChatResult(status=429, model=public, body={"error": {
                "message": f"You reached the daily limit the owner of {self.name} set for others.",
                "code": "usage_limit_reached", "resets_at": midnight}})
        return None

    def prepare(self, body: dict, user_id: int | None) -> dict:
        payload = {k: v for k, v in body.items() if k not in _IDENTIFYING}
        if self.borrowed(user_id):
            payload = {k: v for k, v in strip_borrowed(payload).items() if k not in _IDENTIFYING}
        if self.borrowed(user_id) and self.cfg.get("mode") == "chat_only":
            payload = chat_only(payload)
        fill_reasoning(payload)
        messages = payload.get("messages")
        if isinstance(messages, list):
            payload["messages"] = [
                {k: v for k, v in m.items() if k in _MESSAGE_KEYS} if isinstance(m, dict) else m for m in messages
            ]
        return payload

    async def chat(self, body: dict, *, session_id: str | None = None, user_id: int | None = None,
                   affinity_id: str | None = None) -> ChatResult:
        which = self.version(user_id)
        if not which:
            return ChatResult(status=403, body={"error": {"message": f"{self.name} is not available to you."}})
        model = str(body.get("model") or "")
        public = model if model.startswith(PREFIX) else f"{PREFIX}{self.slug}/{model}"
        upstream = (_catalogs.get((self.source_id, which)) or (0, [], {}))[2].get(public)
        if upstream is None:
            await self.models(user_id=user_id)
            upstream = (_catalogs.get((self.source_id, which)) or (0, [], {}))[2].get(public)
        if upstream is None:
            return ChatResult(status=404, body={"error": {"message": f"{self.name} does not list {public}."}}, model=public)
        refused = await asyncio.to_thread(self._refuse, public, user_id) if self.borrowed(user_id) else None
        if refused is not None:
            return refused
        if self.borrowed(user_id) and not limiter.allow(f"endpoint:{self.source_id}:{user_id}", BORROWED_PER_MINUTE, 60):
            return ChatResult(status=429, body={"error": {"message": f"Too many requests to {self.name}. Wait a minute."}},
                              model=public, response_headers={"Retry-After": "60"})
        payload = self.prepare({**body, "model": upstream}, user_id)
        gate = _gate(self.source_id)
        try:
            await asyncio.wait_for(gate.acquire(), QUEUE_WAIT_S)
        except asyncio.TimeoutError:
            return ChatResult(status=429, body={"error": {"message": f"{self.name} is busy. Try again shortly."}}, model=public)
        released = False

        def release() -> None:
            nonlocal released
            if not released:
                released = True
                gate.release()

        try:
            status, obj, stream, usage, response_headers = await openai_chat(
                endpoint_net.client(CHAT_TIMEOUT, max_bytes=endpoint_net.CHAT_BYTES),
                self.base(which) + "/chat/completions", self.headers(which), payload)
        except BaseException:
            release()
            raise
        if stream is None:
            release()
            return ChatResult(status=status, body=obj, usage=usage, model=public, response_headers=response_headers)
        deadline = time.monotonic() + STREAM_MAX_S

        async def bounded():
            try:
                async for chunk in stream:
                    yield chunk
                    if time.monotonic() > deadline:
                        break
            finally:
                release()
                await stream.aclose()

        return ChatResult(status=200, stream=UsageStream(bounded(), usage, on_close=release, cleanup=(stream.aclose,)), model=public)
