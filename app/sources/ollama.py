from __future__ import annotations

import asyncio
import json
import time
import uuid
import httpx

from ..providers.spec import CATALOG_TTL, catalog_forced
from .. import accounts, context_meter, db, model_caps
from ..config import ROOT
from ..proxy import UpstreamProtocolError, UsageStream, usage_from_obj
from .base import ChatResult
from .key_pool import KeyPool, NoAvailableKeyError
from . import http_pool, ollama_access
from .pool_session import bind, lookup

_pools: dict[int, KeyPool] = {}
# Ciphertext -> key for each source's current credentials. The plaintext keys
# already live in _pools for the process lifetime; this only spares a Fernet
# decrypt of every key on each build (every model listing and routed request).
_plain: dict[int, dict[str, str]] = {}


def _plain_keys(source_id: int, creds: list) -> list[str]:
    known = _plain.get(source_id, {})
    fresh = {}
    for c in creds:
        sealed = c["secret"]
        fresh[sealed] = known[sealed] if sealed in known else accounts.cred_secret(c)
    _plain[source_id] = fresh
    return [fresh[c["secret"]] for c in creds]
_tags_cache: dict[int, tuple[float, list[str]]] = {}
# (source id, credential id) -> (fetched at, names) for personal keys.
_own_tags: dict[tuple[int, int], tuple[float, list[str]]] = {}
_access_tasks: dict[int, asyncio.Task] = {}
# Model -> the `think` values /api/show advertises ([] when it cannot think).
# Absent: unknown, so every level is offered.
_think_values: dict[str, list] = {}
EFFORTS = ("none", "low", "medium", "high", "max")
_TAGS_TTL = CATALOG_TTL
DEFAULT_BASE = "https://ollama.com/api"


class UnsupportedAttachment(ValueError):
    pass


async def stop_pools() -> None:
    for pool in list(_pools.values()):
        await pool.stop_sweeper()
        await asyncio.to_thread(pool.save_state)


def _flatten(content, images_out: list) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return str(content)
    parts = []
    for part in content:
        if not isinstance(part, dict):
            parts.append(str(part))
            continue
        if part.get("type") == "text" and part.get("text"):
            parts.append(part["text"])
        elif part.get("type") == "image_url":
            iu = part.get("image_url")
            url = iu.get("url", "") if isinstance(iu, dict) else (iu or "")
            if url.startswith("data:") and ";base64," in url:
                images_out.append(url.split(",", 1)[1])
            else:
                raise UnsupportedAttachment("Ollama Cloud supports only base64 data-URI images")
        elif part.get("type") in ("file", "input_file"):
            raise UnsupportedAttachment("Ollama Cloud does not support file attachments")
    return "\n".join(parts)


def efforts_for(model: str | None) -> tuple[str, ...]:
    values = _think_values.get(model or "")
    if values is None:
        return EFFORTS
    levels = tuple(v for v in values if isinstance(v, str)) or (("high",) if True in values else ())
    if not levels:
        return ()
    return ("none", *levels) if False in values else levels


def _usage(frame: dict) -> dict:
    # prompt_eval_count already includes the cached prompt tokens. The cached
    # count is omitted when zero, so its absence stays an unknown split.
    usage = {"prompt_tokens": frame.get("prompt_eval_count", 0), "completion_tokens": frame.get("eval_count", 0)}
    cached = frame.get("prompt_eval_cached_count")
    if type(cached) is int:
        usage["prompt_tokens_details"] = {"cached_tokens": cached}
    return usage


def _tool_name(msg: dict, names: dict) -> str:
    own = msg.get("name")
    if isinstance(own, str) and own.strip():
        return own.strip()
    return names.get(str(msg.get("tool_call_id") or ""), "")


def to_ollama(messages: list) -> list:
    out = []
    names: dict[str, str] = {}
    for msg in messages:
        role = msg.get("role", "user")
        images: list[str] = []
        content = _flatten(msg.get("content"), images)
        item = {"role": role, "content": content}
        if role == "assistant" and isinstance(msg.get("reasoning_content"), str) and msg["reasoning_content"]:
            item["thinking"] = msg["reasoning_content"]
        if role == "assistant" and msg.get("tool_calls"):
            calls = []
            for tc in msg["tool_calls"]:
                fn = tc.get("function", {})
                args = fn.get("arguments")
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except json.JSONDecodeError:
                        args = {}
                call = {"function": {"name": fn.get("name", ""), "arguments": args or {}}}
                if tc.get("id"):
                    call["id"] = str(tc["id"])
                    if fn.get("name"):
                        names[str(tc["id"])] = str(fn["name"])
                calls.append(call)
            item["tool_calls"] = calls
        if role == "tool":
            item = {"role": "tool", "content": content}
            if msg.get("tool_call_id"):
                item["tool_call_id"] = str(msg["tool_call_id"])
            # Ollama pairs a result by tool_name, not the OpenAI call id.
            tool_name = _tool_name(msg, names)
            if tool_name:
                item["tool_name"] = tool_name
        images = [*(msg.get("images") or []), *images]
        if images:
            item["images"] = images
        out.append(item)
    return out


def to_openai_tools(calls: list, include_index=False, *, state: dict | None = None) -> list:
    out = []
    if state is None:
        state = {}
    for tc in calls:
        fn = tc.get("function", {})
        args = fn.get("arguments")
        args_str = args if isinstance(args, str) else json.dumps(args or {})
        raw_id = tc.get("id")
        native_index = fn.get("index", tc.get("index"))
        if isinstance(native_index, bool) or not isinstance(native_index, int) or native_index < 0:
            native_index = None
        # A native index continues one call across chunks, but Ollama restarts
        # index at 0 in each chunk: a named call is always a new call (the
        # index is rebound to it), only a nameless follow-up continues.
        name = fn.get("name") if isinstance(fn.get("name"), str) else ""
        if native_index is not None:
            identity = ("index", native_index)
        elif isinstance(raw_id, str) and raw_id.strip():
            identity = ("id", raw_id)
        else:
            identity = ("call", len(state))
        previous = None if native_index is not None and name else state.get(identity)
        if previous:
            index = previous[0]
        else:
            taken = {value[0] for value in state.values()}
            if native_index is not None and native_index not in taken:
                index = native_index
            else:
                index = max(taken, default=-1) + 1
        call_id = previous[1] if previous else (
            raw_id if isinstance(raw_id, str) and raw_id.strip() else f"ollama_{index}"
        )
        kept_name = name or (previous[2] if previous else "")
        if previous is None and identity in state:
            # Rebinding a native index: the earlier call keeps its index taken.
            state[("retired", len(state))] = state[identity]
        state[identity] = (index, call_id, kept_name)
        call = {
            "id": call_id,
            "type": "function",
            "function": {"name": fn.get("name", ""), "arguments": args_str},
        }
        if include_index:
            call["index"] = index
            if previous:
                call.pop("id")
                call.pop("type")
                call["function"].pop("name")
        out.append(call)
    return out


# key_pool's last error for a key -> (field, value, status, message) the
# classifier reads. The key back soonest decides how "every key is out" reads.
# No quota or rate-limit entry: a limited key is always asked again
# (KeyPool.send_request), so a limit never reads from memory.
_KEY_OUT = {
    "account_unavailable": ("type", "permission_error", 403, "Ollama has made every key's account unavailable."),
}


def _no_key_result(pool, model: str) -> ChatResult:
    """No key can be tried: each one is disabled, until a reset or for good."""
    now = time.time()
    back = [state for state in pool.states.values() if state.available_at > now]
    if not back:
        return ChatResult(status=401, model=model, body={"error": {
            "message": "Ollama rejected every configured API key.", "type": "authentication_error"}})
    soonest = min(back, key=lambda state: state.available_at)
    field, value, status, message = _KEY_OUT.get(
        soonest.last_error_type or "",
        ("code", "service_unavailable", 503, "Every Ollama key is cooling down after recent errors."),
    )
    return ChatResult(status=status, model=model, body={"error": {
        "message": message, field: value, "resets_at": int(soonest.available_at)}})


def _site_allowed(cfg: dict, user_id: int | None) -> bool:
    """Who the admin's keys serve: sources.config.site_access, "everyone" by
    default (every user could use them before personal keys existed). No
    user (an admin probe) always may."""
    from . import keyed

    return user_id is None or keyed.site_allowed(cfg, user_id, default="everyone")


def user_catalog(user_id: int | None) -> bool:
    """True when this user's Ollama list is not the shared one: they have a
    key of their own, or the admin's keys do not serve them."""
    if not user_id:
        return False
    if db.fetchone_memo(
        "SELECT c.id FROM credentials c JOIN sources s ON s.id=c.source_id"
        " WHERE s.type='ollama' AND c.donated_by=? AND c.disabled=0 LIMIT 1",
        (user_id,),
    ):
        return True
    row = db.fetchone_memo("SELECT config FROM sources WHERE type='ollama' ORDER BY id LIMIT 1")
    try:
        cfg = json.loads((row["config"] if row else None) or "{}")
    except (json.JSONDecodeError, TypeError):
        cfg = {}
    return not _site_allowed(cfg if isinstance(cfg, dict) else {}, user_id)


async def validate_key(key: str) -> str:
    """"" when Ollama accepts the key. Ollama documents no whoami call and
    /api/tags answers without a key, so this sends a one-token chat to a
    listed model; a plan refusal still proves the key. Never repeats the key
    or Ollama's response text."""
    headers = {"Authorization": f"Bearer {key}"}
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.get(DEFAULT_BASE + "/tags", headers=headers)
            names = [m.get("name") for m in (r.json().get("models") or []) if isinstance(m, dict)] if r.status_code == 200 else []
            names = [n for n in names if isinstance(n, str) and n]
            site = db.fetchone("SELECT id FROM sources WHERE type='ollama' ORDER BY id LIMIT 1")
            free = ollama_access.filter_free(site["id"], names) if site else []
            model = (free or names or [""])[0]
            if not model:
                return "Could not check the key: Ollama listed no models. Try again shortly."
            r = await client.post(DEFAULT_BASE + "/chat", headers=headers, json={
                "model": model, "messages": [{"role": "user", "content": "ping"}], "stream": False,
                "options": {"num_predict": 1}})
    except (httpx.HTTPError, ValueError):
        return "Could not reach Ollama to check the key. Try again shortly."
    if r.status_code == 200 or ollama_access.is_gated_error(r.status_code, r.text[:300]):
        return ""
    if r.status_code in (401, 403):
        return "Ollama rejected this key."
    if r.status_code == 429:
        return "Ollama rate limited the key check. Try again in a minute."
    return f"Ollama could not check the key (HTTP {r.status_code})."


class OllamaSource:
    type_id = "ollama"

    def __init__(self, row, cfg: dict, creds):
        self.source_id = row["id"]
        self.name = row["name"]
        # Pin kind is per source: two Ollama sources with the same scoped
        # session id must not share a pin and swap each other's sticky key.
        self.pin_kind = f"ollama:{self.source_id}"
        self.cfg = cfg
        creds = list(creds)
        # Personal keys serve only their owner: they never join the shared
        # KeyPool, its state file, the plain-key cache or the access map.
        self.personal = [c for c in creds if c["donated_by"] is not None]
        self.creds = [c for c in creds if c["donated_by"] is None]
        self.base = (cfg.get("base_url") or DEFAULT_BASE).rstrip("/")
        keys = _plain_keys(self.source_id, self.creds)
        if self.source_id not in _pools:
            pool = KeyPool(
                keys_file="",
                state_file=str(ROOT / "data" / f"ollama-{self.source_id}.json"),
            )
            pool.load_from_list(keys)
            _pools[self.source_id] = pool
        else:
            _pools[self.source_id].load_from_list(keys)
        self.pool = _pools[self.source_id]
        self._cred_by_key = dict(zip(keys, self.creds))
        self._maybe_start_sweeper()

    def _maybe_start_sweeper(self) -> None:
        try:
            import asyncio

            asyncio.get_running_loop()
        except RuntimeError:
            return
        self.pool.start_sweeper()

    def key_views(self, creds=None) -> list[dict]:
        """Admin-facing status for each stored key. Never includes the raw secret."""
        rows = list(creds) if creds is not None else self.creds
        out = []
        for c in rows:
            secret = accounts.cred_secret(c)
            st = self.pool.states.get(secret)
            if st:
                st.refresh_state()
                state = st.state
                reason = st.disabled_reason or ""
                available_in = st.available_in()
                last_error = st.last_error_type or ""
                last_status = st.last_status
                last_model = st.last_model or ""
                last_body = st.last_error_body or ""
            else:
                state = "disabled" if c["disabled"] else "active"
                reason = ""
                available_in = 0.0
                last_error = ""
                last_status = 0
                last_model = ""
                last_body = ""
            prefix = secret[:8] + "…" if secret else ""
            out.append(
                {
                    "id": c["id"],
                    "label": c["label"],
                    "prefix": prefix,
                    "state": state,
                    "disabled_reason": reason,
                    "available_in": available_in,
                    "last_error": last_error,
                    "last_status": last_status,
                    "last_model": last_model,
                    "last_error_body": last_body,
                    "last_error_label": ollama_access.label_for(last_error),
                }
            )
        return out

    def _own(self, user_id: int | None) -> list:
        return [c for c in self.personal if user_id and int(c["donated_by"]) == int(user_id)]

    def cached_models(self, user_id: int | None, *, fresh: bool = False) -> list[str] | None:
        own = self._own(user_id)
        if not own:
            return []
        hit = _own_tags.get((self.source_id, own[0]["id"]))
        if fresh and (not hit or time.time() - hit[0] >= _TAGS_TTL):
            return None
        return list(hit[1]) if hit else []

    async def _tags(self, cred=None) -> list[str]:
        cred = cred or (self.creds[0] if self.creds else None)
        if cred is None:
            return []
        cache, cache_key = (
            (_own_tags, (self.source_id, cred["id"])) if cred["donated_by"] is not None else (_tags_cache, self.source_id)
        )
        hit = cache.get(cache_key)
        if hit and not catalog_forced.get() and time.time() - hit[0] < _TAGS_TTL:
            return list(hit[1])
        async with httpx.AsyncClient(timeout=20) as client:
            key = accounts.cred_secret(cred)
            r = await client.get(self.base + "/tags", headers={"Authorization": f"Bearer {key}"})
            if r.status_code != 200:
                raise ValueError(f"ollama tags http {r.status_code}")
            rows = [m for m in r.json().get("models", []) if isinstance(m, dict) and m.get("name")]
            # Ollama Cloud shuffles /tags on every call. Ollama's own list is
            # newest first; sort the same way so the picker holds still.
            rows.sort(key=lambda m: m["name"])
            rows.sort(key=lambda m: str(m.get("modified_at") or ""), reverse=True)
            names = [m["name"] for m in rows]
            if not names:
                # Never cache an empty catalog: a blip would blank the model
                # list for a full TTL instead of falling back to cfg["model"].
                raise ValueError("ollama catalog returned no models")

            slots = asyncio.Semaphore(8)
            windows: dict[str, int] = {}

            async def capability(name):
                try:
                    async with slots:
                        response = await client.post(self.base + "/show", headers={"Authorization": f"Bearer {key}"}, json={"model": name})
                    if response.status_code == 200:
                        data = response.json()
                        caps = data.get("capabilities")
                        if isinstance(caps, list):
                            model_caps.remember(self.type_id, name, "vision" in caps)
                            thinking = data.get("thinking") if isinstance(data.get("thinking"), dict) else {}
                            if "thinking" not in caps:
                                _think_values[name] = []
                            elif isinstance(thinking.get("values"), list):
                                _think_values[name] = [v for v in thinking["values"] if isinstance(v, (bool, str))]
                            else:
                                _think_values.pop(name, None)
                        info = data.get("model_info") or {}
                        params = data.get("parameters") if isinstance(data.get("parameters"), dict) else {}
                        ctx = next((v for k, v in info.items() if k.endswith(".context_length")), 0) or params.get("num_ctx", 0)
                        if ctx:
                            context_meter.remember_window(self.type_id, name, ctx, source_id=self.source_id)
                            windows[name] = ctx
                except (httpx.HTTPError, ValueError):
                    pass

            await asyncio.gather(*(capability(name) for name in names))
            context_meter.store_windows(self.type_id, windows, self.source_id)
        cache[cache_key] = (time.time(), names)
        return names

    def _schedule_access_refresh(self, names: list[str]) -> None:
        pending = ollama_access.pending(self.source_id, names)
        if not pending:
            return
        try:
            import asyncio

            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        # Per source, not per instance: sources are rebuilt on every request.
        task = _access_tasks.get(self.source_id)
        if task is not None and not task.done():
            return
        _access_tasks[self.source_id] = loop.create_task(self._refresh_access(pending))

    async def _refresh_access(self, names: list[str]) -> None:
        keys: list[str] = []
        for c in self.creds:
            try:
                key = accounts.cred_secret(c)
            except Exception:
                continue
            if key and key not in keys:
                keys.append(key)
        if not keys:
            return
        # The access map gates the whole source, but keys can have different
        # plan tiers: probe each key and mark a model free when any of them
        # can call it. Probing only creds[0] hid models other keys serve and
        # listed models only a paid key could call.
        async with httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=10.0)) as client:
            for name in names:
                probe = {
                    "model": name,
                    "messages": [{"role": "user", "content": "ping"}],
                    "stream": False,
                    "options": {"num_predict": 1},
                }
                # Only where /api/show lists false: a think-only model may refuse it.
                if False in (_think_values.get(name) or []):
                    probe["think"] = False
                gated: tuple[int, str] | None = None
                other: tuple[int, str] | None = None
                try:
                    for key in keys:
                        r = await client.post(
                            self.base + "/chat",
                            headers={"Authorization": f"Bearer {key}"},
                            json=probe,
                        )
                        body = r.text[:300]
                        if r.status_code == 200:
                            ollama_access.note(self.source_id, name, ollama_access.FREE, status=200)
                            gated = None
                            break
                        if ollama_access.is_gated_error(r.status_code, body):
                            gated = gated or (r.status_code, body)
                        else:
                            other = other or (r.status_code, body)
                    else:
                        if gated is not None:
                            ollama_access.note(
                                self.source_id, name, ollama_access.GATED, status=gated[0], error=gated[1]
                            )
                        elif other is not None:
                            ollama_access.note(
                                self.source_id, name, ollama_access.UNKNOWN, status=other[0], error=other[1]
                            )
                except Exception as e:
                    ollama_access.note(
                        self.source_id, name, ollama_access.UNKNOWN, status=0, error=type(e).__name__
                    )

    async def models(self, *, user_id: int | None = None) -> list[str]:
        own = self._own(user_id)
        if own:
            # The owner's key decides what it may call: no shared verdicts.
            try:
                return await self._tags(own[0])
            except Exception:
                return []
        if not _site_allowed(self.cfg, user_id):
            return []
        try:
            names = await self._tags()
        except Exception:
            names = [self.cfg["model"]] if self.cfg.get("model") else []
        free = ollama_access.filter_free(self.source_id, names)
        self._schedule_access_refresh(names)
        return free

    def _payload(self, body: dict) -> dict:
        payload = {
            "model": body.get("model") or self.cfg.get("model") or "",
            "messages": to_ollama(body.get("messages") or []),
            "stream": bool(body.get("stream", False)),
        }
        options = {}
        max_tokens = body.get("max_completion_tokens") or body.get("max_tokens")
        if max_tokens is not None:
            options["num_predict"] = max_tokens
        if body.get("temperature") is not None:
            options["temperature"] = body["temperature"]
        if body.get("top_p") is not None:
            options["top_p"] = body["top_p"]
        if body.get("stop") is not None:
            options["stop"] = body["stop"] if isinstance(body["stop"], list) else [body["stop"]]
        if body.get("seed") is not None:
            options["seed"] = body["seed"]
        if options:
            payload["options"] = options
        if body.get("tools") is not None:
            payload["tools"] = body["tools"]
        fmt = body.get("response_format") if isinstance(body.get("response_format"), dict) else {}
        if fmt.get("type") == "json_object":
            payload["format"] = "json"
        elif fmt.get("type") == "json_schema":
            schema = fmt.get("json_schema")
            if isinstance(schema, dict) and isinstance(schema.get("schema"), dict):
                payload["format"] = schema["schema"]
        if "think" in body:
            payload["think"] = body["think"]
        else:
            effort = body.get("reasoning_effort")
            reasoning = body.get("reasoning")
            if effort is None and isinstance(reasoning, dict):
                effort = reasoning.get("effort")
            if isinstance(effort, str):
                payload["think"] = (
                    False
                    if effort == "none"
                    else "low"
                    if effort == "minimal"
                    else "max"
                    if effort == "xhigh"
                    else effort
                )
            elif isinstance(body.get("thinking"), dict):
                payload["think"] = body["thinking"].get("type") != "disabled"
        values = _think_values.get(payload["model"])
        if isinstance(payload.get("think"), str) and values and not any(isinstance(v, str) for v in values):
            # An on/off model takes no named level.
            payload["think"] = True
        return payload

    async def _send_own(self, client, payload: dict, own: list, attempts: list, *, last: bool):
        """Try the caller's own keys in order; a rejected key yields to the next.
        Returns (response, credential), or (None, None) when every key was
        rejected and the site keys come next (last=False)."""
        for i, cred in enumerate(own):
            req = client.build_request("POST", self.base + "/chat", json=payload,
                                       headers={"Authorization": f"Bearer {accounts.cred_secret(cred)}"})
            response = await client.send(req, stream=True)
            if response.status_code == 401 and (i + 1 < len(own) or not last):
                await response.aclose()
                attempts.append({"credential_id": cred["id"], "status": 401, "usage": {}})
                continue
            return response, cred
        return None, None

    async def chat(self, body: dict, *, session_id: str | None = None, user_id: int | None = None, affinity_id: str | None = None) -> ChatResult:
        own = self._own(user_id)
        site = _site_allowed(self.cfg, user_id)
        if not own and not site:
            return ChatResult(status=403, body={"error": {"message": "Add your Ollama Cloud API key on Sources to use its models."}})
        if not own and not self.creds:
            return ChatResult(status=503, body={"error": "No Ollama keys configured"})
        stream = bool(body.get("stream", False))
        try:
            payload = self._payload(body)
        except UnsupportedAttachment as exc:
            return ChatResult(status=400, body={"error": {"message": str(exc)}})
        payload["stream"] = stream
        client = http_pool.client(httpx.Timeout(300.0, connect=15.0))
        prefer_key = None
        pinned_cid = None
        if self.cfg.get("sticky_sessions", True) and session_id:
            pinned_cid = await asyncio.to_thread(lookup, self.pin_kind, session_id)
            if pinned_cid:
                for c in self.creds:
                    if c["id"] == pinned_cid:
                        prefer_key = accounts.cred_secret(c)
                        break
        own_attempts: list[dict] = []
        try:
            response, own_cred = await self._send_own(client, payload, own, own_attempts, last=not (site and self.creds))
            if response is None:
                response, key_state, _ = await self.pool.send_request(
                    client, endpoint=self.base + "/chat", payload=payload, prefer_key=prefer_key
                )
        except httpx.TimeoutException as exc:
            return ChatResult(
                status=504,
                body={"error": {"message": f"upstream timeout ({type(exc).__name__})"}},
                model=payload["model"],
                attempts=own_attempts + getattr(exc, "fuse_attempts", []),
            )
        except NoAvailableKeyError:
            result = _no_key_result(self.pool, payload["model"])
            result.attempts = own_attempts
            return result
        except (httpx.TransportError, ConnectionError) as exc:
            return ChatResult(
                status=502,
                body={"error": {"message": f"upstream transport failure ({type(exc).__name__})"}},
                model=payload["model"],
                attempts=own_attempts + getattr(exc, "fuse_attempts", []),
            )
        stream_returned = False
        try:
            cred = own_cred or self._cred_by_key.get(key_state.key)
            cid = cred["id"] if cred else None
            # Verdicts from one user's own key say nothing about the site keys.
            shared = own_cred is None
            model = payload["model"]
            if response.status_code != 200:
                safe_headers = {}
                if response.headers.get("retry-after"):
                    safe_headers["Retry-After"] = response.headers["retry-after"][:128]
                # An own key's error arrives unread (streamed); the pool's is already read.
                try:
                    raw = await http_pool.read_error_body(response)
                except httpx.HTTPError:
                    raw = b""
                finally:
                    await response.aclose()
                text = raw.decode(response.encoding or "utf-8", errors="replace")
                try:
                    err = json.loads(text)
                except ValueError:
                    err = {"error": {"message": "upstream returned a non-JSON error"}}
                if not isinstance(err, dict):
                    err = {"error": {"message": "upstream returned an invalid error schema"}}
                retry_attempts = own_attempts + (response.extensions.get("fuse_attempts") or [])
                if ollama_access.is_gated_error(response.status_code, text):
                    if shared:
                        ollama_access.note(
                            self.source_id, model, ollama_access.GATED, status=response.status_code, error=str(err)[:200]
                        )
                    result = ChatResult(
                        status=403,
                        body={"error": "This model requires a paid Ollama Cloud plan"},
                        credential_id=cid,
                        model=model,
                        response_headers=safe_headers,
                    )
                    result.attempts = retry_attempts
                    return result
                status = 502 if response.status_code == 401 else response.status_code
                if status == 502 and response.status_code == 401:
                    err = {"error": {"message": "Ollama rejected the configured API key"}}
                result = ChatResult(
                    status=status,
                    body=err,
                    credential_id=cid,
                    model=model,
                    response_headers=safe_headers,
                )
                result.attempts = retry_attempts
                return result
            if shared:
                ollama_access.note(self.source_id, model, ollama_access.FREE, status=200)
            attempts = own_attempts + (response.extensions.get("fuse_attempts") or [])
            sticky = bool(self.cfg.get("sticky_sessions", True) and session_id)
            if stream:
                stream_returned = True
                collected: dict = {}
                inner = _stream(response, model, collected=collected)

                async def _bind_on_finish():
                    try:
                        async for chunk in inner:
                            yield chunk
                    finally:
                        close = getattr(inner, "aclose", None)
                        if close is not None:
                            await close()
                        if sticky and collected.get("stream_status") == "complete":
                            await asyncio.to_thread(bind, self.pin_kind, session_id, cid)

                gen = UsageStream(_bind_on_finish(), collected, cleanup=(response.aclose,))
                return ChatResult(
                    status=200,
                    stream=gen,
                    credential_id=cid,
                    model=model,
                    attempts=attempts,
                )
            try:
                await response.aread()
                raw = response.json()
            finally:
                await response.aclose()
            if not isinstance(raw, dict) or not isinstance(raw.get("message"), dict):
                return ChatResult(
                    status=502,
                    body={"error": {"message": "upstream returned an invalid JSON schema"}},
                    credential_id=cid,
                    model=model,
                )
            msg = raw.get("message", {})
            choice = {
                "index": 0,
                "message": {"role": msg.get("role", "assistant"), "content": msg.get("content", "")},
                "finish_reason": "stop",
            }
            if isinstance(msg.get("thinking"), str) and msg["thinking"]:
                choice["message"]["reasoning_content"] = msg["thinking"]
            if msg.get("tool_calls"):
                if not isinstance(msg["tool_calls"], list) or not all(
                    isinstance(call, dict) for call in msg["tool_calls"]
                ):
                    return ChatResult(
                        status=502,
                        body={"error": {"message": "upstream returned invalid tool calls"}},
                        credential_id=cid,
                        model=model,
                    )
                choice["message"]["tool_calls"] = to_openai_tools(msg["tool_calls"])
                choice["finish_reason"] = "tool_calls"
            # num_predict reached: truncation wins, so clients neither take
            # a cut answer as complete nor run a half-written tool call.
            if raw.get("done_reason") == "length":
                choice["finish_reason"] = "length"
            obj = {
                "id": f"chatcmpl-{uuid.uuid4().hex[:12]}",
                "object": "chat.completion",
                "created": int(uuid.uuid4().int % 10**10),
                "model": model,
                "choices": [choice],
                "usage": _usage(raw),
            }
            usage = usage_from_obj(obj)
            if sticky:
                await asyncio.to_thread(bind, self.pin_kind, session_id, cid)
            return ChatResult(status=200, body=obj, usage=usage, credential_id=cid, model=model, attempts=attempts)
        finally:
            if not stream_returned:
                await response.aclose()


async def _stream(resp: httpx.Response, model: str, client: httpx.AsyncClient | None = None, collected: dict | None = None):
    request_id = f"chatcmpl-{uuid.uuid4().hex[:12]}"
    created = int(uuid.uuid4().int % 10**10)
    first = True
    saw_tools = False
    tool_state: dict = {}
    usage = {}
    completed = False
    try:
        async for line in resp.aiter_lines():
            line = line.strip()
            if not line:
                continue
            try:
                chunk = json.loads(line)
            except json.JSONDecodeError as exc:
                raise UpstreamProtocolError("upstream sent malformed stream JSON") from exc
            if not isinstance(chunk, dict):
                raise UpstreamProtocolError("upstream sent an invalid stream object")
            if chunk.get("error"):
                # Pass Ollama's own words on: a generic error reads as an
                # interruption and is retried even when it cannot succeed.
                err = chunk["error"]
                message = str((err.get("message") if isinstance(err, dict) else err) or "upstream reported a stream error")
                yield f"data: {json.dumps({'id': request_id, 'object': 'chat.completion.chunk', 'created': created, 'model': model, 'choices': [], 'error': {'message': message[:1000], 'type': 'upstream_error'}})}\n\n".encode()
                yield b"data: [DONE]\n\n"
                return
            message = chunk.get("message", {})
            delta = {"content": message.get("content", "")}
            if isinstance(message.get("thinking"), str) and message["thinking"]:
                delta["reasoning_content"] = message["thinking"]
            if message.get("tool_calls"):
                saw_tools = True
                delta["tool_calls"] = to_openai_tools(message["tool_calls"], include_index=True, state=tool_state)
            if first:
                first = False
                delta["role"] = "assistant"
            payload = {
                "id": request_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
            }
            if chunk.get("done"):
                if delta.get("content") or delta.get("reasoning_content") or delta.get("tool_calls"):
                    yield f"data: {json.dumps(payload)}\n\n".encode()
                usage = _usage(chunk)
                finish = "length" if chunk.get("done_reason") == "length" else "tool_calls" if saw_tools else "stop"
                final = {
                    "id": request_id,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": model,
                    "choices": [{"index": 0, "delta": {}, "finish_reason": finish}],
                }
                yield f"data: {json.dumps(final)}\n\n".encode()
                usage_chunk = {
                    "id": request_id,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": model,
                    "choices": [],
                    "usage": usage,
                }
                # Ollama measures decode time itself (ns); llama.cpp's shape.
                if type(chunk.get("eval_count")) is int and type(chunk.get("eval_duration")) is int and chunk["eval_duration"] > 0:
                    usage_chunk["timings"] = {"predicted_n": chunk["eval_count"], "predicted_ms": chunk["eval_duration"] / 1e6}
                yield f"data: {json.dumps(usage_chunk)}\n\n".encode()
                if collected is not None:
                    collected.clear()
                    collected.update(usage_from_obj({"usage": usage}))
                    collected["usage_status"] = "complete"
                    collected["stream_status"] = "complete"
                completed = True
                yield b"data: [DONE]\n\n"
                return
            yield f"data: {json.dumps(payload)}\n\n".encode()
    finally:
        if collected is not None and not completed:
            collected["stream_status"] = "failed"
        await resp.aclose()
        if client is not None:
            await client.aclose()
