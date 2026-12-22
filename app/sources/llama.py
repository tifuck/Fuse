from __future__ import annotations

import re
import time

import httpx

from ..providers.spec import CATALOG_TTL, catalog_forced
from .. import accounts
from ..proxy import openai_chat
from . import http_pool
from .base import ChatResult
from .openai_compat import OpenAICompatSource, _v1


_model_aliases: dict[int, dict[str, str]] = {}
_models_cache: dict[int, tuple[float, list[str]]] = {}
_MODELS_TTL = CATALOG_TTL

_VENDOR_PREFIX = re.compile(
    r"^(?:huihui|bartowski|mradermacher|lmstudio|thebloke|unsloth)[-_.]+", re.IGNORECASE
)
_QUANT_SUFFIX = re.compile(r"[-_.]+i?q\d[a-z0-9_]*$|[-_.]+gguf$", re.IGNORECASE)


def _public_model_id(model: str) -> str:
    """Hide local filesystem details from the public model catalog."""
    name = model.strip()
    if name.lower().endswith(".gguf"):
        name = name.replace("\\", "/").rsplit("/", 1)[-1][:-5]
    name = _VENDOR_PREFIX.sub("", name)
    while True:
        stripped = _QUANT_SUFFIX.sub("", name)
        if stripped == name:
            break
        name = stripped
    return name.lower()


def custom_headers(creds) -> dict[str, str]:
    """The headers an admin added to a server's requests, kept encrypted beside its key."""
    found = accounts.cred_extra(creds[0]).get("headers") if creds else None
    return found if isinstance(found, dict) else {}


class LlamaSource(OpenAICompatSource):
    type_id = "llama"

    def __init__(self, row, cfg: dict, creds):
        super().__init__(row, cfg, creds)
        self.rotation = "none"

    def _url(self) -> str:
        return _v1(self.cfg.get("base_url") or "http://127.0.0.1:8080")

    def _key(self) -> str:
        if not self.creds:
            return ""
        return accounts.cred_secret(self.creds[0])

    def _headers(self, key: str) -> dict:
        own = custom_headers(self.creds)
        # A custom Authorization replaces the key's, whatever its case.
        names = {name.lower() for name in own}
        return {**{k: v for k, v in super()._headers(key).items() if k.lower() not in names}, **own}

    def _verify(self) -> bool:
        if "verify" in self.cfg:
            return bool(self.cfg["verify"])
        # https endpoints validate the peer by default: the request carries
        # the configured API key, so an unvalidated TLS peer would capture it.
        return True

    async def models(self, *, user_id: int | None = None) -> list[str]:
        hit = _models_cache.get(self.source_id)
        if hit and not catalog_forced.get() and time.time() - hit[0] < _MODELS_TTL:
            return list(hit[1])
        default = str(self.cfg.get("model") or "").strip()
        client = http_pool.client(8, verify=self._verify())
        r = await client.get(self._url() + "/models", headers=self._headers(self._key()))
        rows: list[dict] = []
        if r.status_code == 200:
            data = r.json()
            rows = [m for m in data.get("data", []) if isinstance(m, dict) and m.get("id")]

        aliases: dict[str, str] = {}
        names: list[str] = []
        # Per model, from the router's /models rows (or a direct server's
        # one row); /props describes a single model, so it only fills gaps.
        vision: dict[str, bool] = {}
        windows: dict[str, int] = {}
        for row in rows:
            raw = row["id"]
            public = _public_model_id(raw)
            if public in aliases and aliases[public] != raw:
                public = raw
            aliases[public] = raw
            if public not in names:
                names.append(public)
            arch = row.get("architecture") if isinstance(row.get("architecture"), dict) else {}
            # llama.cpp nests these; vLLM-style servers (vLLM, seppia) state
            # input_modalities and max_model_len on the row and have no /props.
            modalities = arch.get("input_modalities", row.get("input_modalities"))
            if isinstance(modalities, list):
                vision[public] = "image" in modalities
            memory = row.get("memory") if isinstance(row.get("memory"), dict) else {}
            ctx = next((m.get("n_ctx") for m in (memory.get("effective"), memory.get("max")) if isinstance(m, dict) and m.get("n_ctx")), None) or row.get("max_model_len")
            if isinstance(ctx, int) and ctx > 0:
                windows[public] = ctx

        # A configured alias is useful only when the upstream has no catalog.
        # Never advertise the historical placeholder as if it were a model.
        if not names and default and default not in ("local", "llama"):
            aliases[default] = default
            names.append(default)
        _model_aliases[self.source_id] = aliases
        n_ctx = None
        cfg_ctx = self.cfg.get("n_ctx") or self.cfg.get("context_window")
        try:
            n_ctx = int(cfg_ctx) if cfg_ctx else None
        except (TypeError, ValueError):
            n_ctx = None
        props_ctx = None
        if any(name not in vision or (not n_ctx and name not in windows) for name in names):
            try:
                props_url = self._url()[:-3] + "/props" if self._url().endswith("/v1") else self._url().rstrip("/") + "/props"
                props = await client.get(props_url, headers=self._headers(self._key()))
                if props.status_code == 200:
                    payload = props.json()
                    gen = payload.get("default_generation_settings") if isinstance(payload, dict) else None
                    if isinstance(gen, dict):
                        props_ctx = int(gen.get("n_ctx") or 0) or None
                    modalities = payload.get("modalities") if isinstance(payload, dict) else None
                    if isinstance(modalities, dict) and isinstance(modalities.get("vision"), bool):
                        for name in names:
                            vision.setdefault(name, modalities["vision"])
            except Exception:
                pass
        from .. import context_meter as ctxmod, model_caps

        learned: dict[str, int] = {}
        for name in names:
            if name in vision:
                model_caps.remember(self.type_id, name, vision[name])
            window = n_ctx or windows.get(name) or props_ctx
            if window:
                ctxmod.remember_window(self.type_id, name, window, source_id=self.source_id)
                # The smallest any server of this type reports for the name.
                learned[name] = ctxmod.cached_window(self.type_id, name) or window
        ctxmod.store_windows(self.type_id, learned, self.source_id)
        if names:
            _models_cache[self.source_id] = (time.time(), list(names))
        return names

    async def chat(self, body: dict, *, session_id: str | None = None, user_id: int | None = None, affinity_id: str | None = None) -> ChatResult:
        cred_id = self.creds[0]["id"] if self.creds else None
        payload = dict(body)
        if not payload.get("model"):
            payload["model"] = self.cfg.get("model") or ""
        payload["model"] = _model_aliases.get(self.source_id, {}).get(
            payload["model"], payload["model"]
        )
        client = http_pool.client(httpx.Timeout(300.0, connect=15.0), verify=self._verify())
        status, obj, stream, usage, response_headers = await openai_chat(
            client,
            self._url() + "/chat/completions",
            self._headers(self._key()),
            payload,
        )
        if stream is not None:
            return ChatResult(
                status=200, stream=stream, credential_id=cred_id, model=payload.get("model", "")
            )
        return ChatResult(
            status=status,
            body=obj,
            usage=usage,
            credential_id=cred_id,
            model=payload.get("model", ""),
            response_headers=response_headers,
        )
