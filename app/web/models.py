from __future__ import annotations

import asyncio
import re

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse

from .. import code_mode, context_meter as ctxmod, db, model_caps
from ..sources import TYPES, grok as grok_mod, models_by_source, picker_models, reasoning_efforts
from ..sources import chatgpt_catalog as chatgpt_catalog_mod
from ..sources import devin as devin_mod
from ..sources import devin_catalog as devin_catalog_mod
from ..sources import openrouter as openrouter_mod
from ..sources import explabs as explabs_mod
from ..sources import kimi as kimi_mod
from ..sources import mimo as mimo_mod
from ..sources import antigravity as antigravity_mod
from ..sources import antigravity_catalog as antigravity_catalog_mod
from ..sources import claude as claude_mod
from ..sources import claude_catalog as claude_catalog_mod
from ..sources import cursor as cursor_mod
from ..sources import custom_endpoint as endpoint_mod
from ..sources import nanogpt as nanogpt_mod
from ..sources import refuseless as refuseless_mod
from ..sources import zai as zai_mod
from ..sources import pool_policy
from ..providers import registry
from ..providers.access import Access
from .deps import _chat_auth, provider_logo_url, render, require_user

router = APIRouter()

def _reasoning_efforts(type_id: str, model: str | None = None, user_id: int | None = None) -> tuple[str, ...]:
    return reasoning_efforts(type_id, model, user_id)


def _reasoning_default(type_id: str, model: str | None = None, user_id: int | None = None) -> str:
    if type_id == "kimi":
        return kimi_mod.default_effort(model)
    if type_id == "antigravity":
        return antigravity_mod.default_effort(model)
    if type_id == "claude":
        return claude_mod.default_effort(model)
    if type_id == "cursor":
        return cursor_mod.default_effort(model)
    if type_id == "refuseless" and refuseless_mod.default_effort(model):
        return refuseless_mod.default_effort(model)
    if type_id == "chatgpt" and chatgpt_catalog_mod.default_effort(model):
        return chatgpt_catalog_mod.default_effort(model)
    efforts = _reasoning_efforts(type_id, model, user_id)
    if not efforts:
        return ""
    if type_id == "zai" and "max" in efforts:
        # Z.AI's own default for GLM-5.3+; before levels existed every
        # request ran at it.
        return "max"
    for pref in ("medium", "high", "low"):
        if pref in efforts:
            return pref
    return efforts[0]


def _opencode_model_config(name: str, type_id: str, model: str | None = None, user_id: int | None = None) -> dict:
    efforts = _reasoning_efforts(type_id, model, user_id)
    return {
        "name": name,
        "reasoning": bool(efforts),
        "interleaved": {"field": "reasoning" if type_id in ("openrouter", "nanogpt") else "reasoning_content"},
        "variants": {effort: {"reasoningEffort": effort} for effort in efforts},
    }


_FAMILY_TITLES = {s.id: s.title for s in registry.specs() if s.title}
_LOCK_COPY = {s.id: s.lock_copy for s in registry.specs() if s.lock_copy}
_POOL_FALLBACKS = {s.id: s.seeds() for s in registry.specs() if s.seeds}

_MODEL_NAMES = {
    "grok-4.7": "Grok 4.7",
    "grok-4.6": "Grok 4.6",
    "grok-4.5": "Grok 4.5",
    "gpt-5.5": "GPT 5.5",
    "gpt-5.4": "GPT 5.4",
    "gpt-5.4-mini": "GPT 5.4 Mini",
    "gpt-5.3-codex-spark": "GPT 5.3 Codex Spark",
    "gpt-6-astra": "GPT 6 Astra",
    "gpt-6-sol": "GPT 6 Sol",
    "gpt-6-luna": "GPT 6 Luna",
    "gpt-5.6-sol": "GPT 5.6 Sol",
    "gpt-5.6-terra": "GPT 5.6 Terra",
    "gpt-5.6-luna": "GPT 5.6 Luna",
    "claude-opus-5": "Claude Opus 5",
    "claude-sonnet-5": "Claude Sonnet 5",
    "claude-fable-5-1": "Claude Fable 5.1",
    "swe-2": "SWE-2",
    "mimo-v2.6-pro": "MiMo V2.6 Pro",
    "mimo-v2.6-flash": "MiMo V2.6 Flash",
    "swe-1-6-fast": "SWE-1.6 Fast",
    "gpt-5-6-sol": "GPT 5.6 Sol",
    "gpt-5-6-terra": "GPT 5.6 Terra",
    "gpt-5-6-luna": "GPT 5.6 Luna",
    "gpt-5-5": "GPT 5.5",
    "gpt-5-4": "GPT 5.4",
    "gpt-5-4-mini": "GPT 5.4 Mini",
    "glm-5.3": "GLM 5.3",
    "glm-5.3-flash": "GLM 5.3 Flash",
    "glm-5.3-highspeed": "GLM 5.3 High-Speed",
    "glm-5.2": "GLM 5.2",
    "glm-5-2": "GLM 5.2",
    "glm-5-2-1m": "GLM 5.2 1M",
    "glm-5-3": "GLM 5.3",
    "glm-5-3-flash": "GLM 5.3 Flash",
    "glm-5.2-highspeed": "GLM 5.2 High-Speed",
    "glm-5-turbo": "GLM 5 Turbo",
    "glm-4.7": "GLM 4.7",
    "gpt-5-3-codex": "GPT 5.3 Codex",
    "gpt-4-1": "GPT 4.1",
    "gpt-5-1": "GPT 5.1",
    "gpt-5-2": "GPT 5.2",
    "kimi-k3": "Kimi K3",
    "kimi-k2-6": "Kimi K2.6",
    "kimi-k2-7": "Kimi K2.7",
    "k3": "Kimi K3",
    "k3-256k": "Kimi K3 256K",
    "kimi-for-coding": "K2.8 Preview",
    "kimi-for-coding-highspeed": "K2.7 Code HighSpeed",
    "claude/claude-opus-5-5": "Opus 5.5",
    "claude/claude-sonnet-5": "Sonnet 5",
    "claude/claude-fable-5-1": "Fable 5.1",
    "claude/claude-haiku-4-5-20251001": "Haiku 4.5",
    "qwen3.8-27b-abliterated": "Qwen 3.8 27B Obliterated",
}

_MODEL_WORDS = {
    "ai": "AI",
    "api": "API",
    "codex": "Codex",
    "coder": "Coder",
    "deepseek": "DeepSeek",
    "flash": "Flash",
    "gemini": "Gemini",
    "gemma": "Gemma",
    "glm": "GLM",
    "gpt": "GPT",
    "grok": "Grok",
    "highspeed": "High-Speed",
    "instruct": "Instruct",
    "kimi": "Kimi",
    "fable": "Fable",
    "swe": "SWE",
    "devin": "Devin",
    "claude": "Claude",
    "opus": "Opus",
    "sonnet": "Sonnet",
    "haiku": "Haiku",
    "llama": "Llama",
    "minimax": "MiniMax",
    "mistral": "Mistral",
    "mixtral": "Mixtral",
    "nano": "Nano",
    "nemotron": "Nemotron",
    "oss": "OSS",
    "qwen": "Qwen",
    "turbo": "Turbo",
}


def _humanize_model_id(model: str) -> str:
    raw = model[6:] if model.startswith("devin/") else model
    parts = [part for part in re.split(r"[-_/:]+", raw) if part]
    words = []
    for part in parts:
        lower = part.lower()
        if lower in _MODEL_WORDS:
            words.append(_MODEL_WORDS[lower])
        elif re.fullmatch(r"\d+(?:\.\d+)?[bk]", lower):
            words.append(lower[:-1] + lower[-1].upper())
        elif re.fullmatch(r"[a-z]\d+(?:\.\d+)?[a-z]?", lower):
            words.append(lower.upper())
        elif re.fullmatch(r"\d+(?:\.\d+)?", lower):
            words.append(lower)
        else:
            words.append(part if any(char.isupper() for char in part) else part.capitalize())
    merged: list[str] = []
    for word in words:
        prev = merged[-1] if merged else ""
        if prev and re.fullmatch(r"\d+(?:\.\d+)*", prev) and re.fullmatch(r"\d+", word):
            merged[-1] = f"{prev}.{word}"
        elif prev and re.fullmatch(r"[vV]\d+(?:\.\d+)*", prev) and re.fullmatch(r"\d+", word):
            merged[-1] = f"{prev}.{word}"
        else:
            merged.append(word)
    text = " ".join(merged) or model
    text = re.sub(r"\bSWE (\d)", r"SWE-\1", text)
    return _standardize_display_name(text)


def _standardize_display_name(name: str) -> str:
    """One display form for every provider.

    GPT-6 Astra, GPT-5.4, and Grok-4.7 all become GPT 6 Astra, GPT 5.4, and
    Grok 4.7. Vendor prefixes are dropped so ChatGPT, Devin, and OpenRouter
    show the same name for the same model.
    """
    text = (name or "").strip()
    if not text:
        return text
    text = re.sub(r"\s*\(free\)\s*$", " (Free)", text, flags=re.I)
    text = re.sub(
        r"^(?:OpenAI|Anthropic|xAI|SpaceXAI|Z\.?\s?AI|MoonshotAI|Xiaomi|Google|DeepSeek)\s*:\s*",
        "",
        text,
        flags=re.I,
    )
    text = re.sub(r"\bGpt\b", "GPT", text)
    text = re.sub(r"\bGlm\b", "GLM", text)
    text = re.sub(r"\bSwe\b", "SWE", text)
    text = re.sub(r"\bGPT-(\d)", r"GPT \1", text)
    text = re.sub(r"\bGLM-(\d)", r"GLM \1", text)
    text = re.sub(r"\bGrok-(\d)", r"Grok \1", text)
    text = re.sub(r"\bClaude-(\d)", r"Claude \1", text)
    text = re.sub(r"\bGPT (\d+(?:\.\d+)?)-Codex\b", r"GPT \1 Codex", text)
    text = re.sub(r"\b([vV]\d+)\s+(\d+)\b", r"\1.\2", text)
    text = re.sub(r"\b(\d+)\s+(\d+)\b", r"\1.\2", text)
    text = re.sub(r"\bSWE (\d)", r"SWE-\1", text)
    text = re.sub(r"\s*\((?:batch|extended)\)\s*$", "", text, flags=re.I)
    return text.strip()


def _named_model(model: str, *alts: str) -> str:
    for key in (model, *alts):
        if key and key in _MODEL_NAMES:
            return _MODEL_NAMES[key]
        if key and key.startswith("devin/"):
            uid = key[6:]
            if uid in _MODEL_NAMES:
                return _MODEL_NAMES[uid]
    return ""


def _model_display_name(model: str, type_id: str, openrouter_catalog: dict | None = None) -> str:
    if type_id == "nanogpt":
        upstream = nanogpt_mod.upstream_id(model)
        name = (nanogpt_mod.catalog_record(upstream) or {}).get("name")
        return _standardize_display_name(str(name)) if name else _humanize_model_id(upstream.split("/")[-1])
    if type_id == "refuseless":
        upstream = refuseless_mod.upstream_id(model)
        name = (refuseless_mod.catalog_record(upstream) or {}).get("name")
        return _standardize_display_name(str(name)) if name and name != upstream else _humanize_model_id(upstream)
    if type_id == "explabs":
        upstream = explabs_mod.upstream_id(model)
        record = (openrouter_catalog or {}).get("by_id", {}).get(upstream) or {}
        return _standardize_display_name(str(record.get("name") or _humanize_model_id(upstream)))
    if type_id == "openrouter":
        upstream = openrouter_mod.upstream_id(model)
        slug = upstream.split("/")[-1]
        named = _named_model(slug, slug.replace(".", "-"))
        if named:
            return named
        record = (openrouter_catalog or {}).get("by_id", {}).get(upstream)
        if record and record.get("name"):
            return _standardize_display_name(str(record["name"]))
        return _humanize_model_id(slug)
    if type_id == "devin":
        uid = devin_mod.listed_upstream(model) or devin_mod.upstream_id(model)
        canon = devin_mod.canonical_upstream(model) or uid
        dotted = canon.replace("-", ".", 1) if canon else ""
        named = _named_model(model, uid, canon, dotted)
        if named:
            return named
        # Devin's own label wins only when Fuse has no name for this SKU.
        # GPT and Grok then match ChatGPT and xAI instead of the catalog string.
        if not (canon.startswith("gpt-") or canon.startswith("grok")):
            label = devin_mod.model_label(model)
            if label:
                return _standardize_display_name(label)
        return _humanize_model_id(canon or uid)
    if type_id == "kimi":
        named = _named_model(model) or kimi_mod.model_label(model)
        if named:
            return _standardize_display_name(named)
    if type_id == "antigravity":
        named = _named_model(model) or antigravity_mod.model_label(model)
        if named:
            return _standardize_display_name(named)
    if type_id == "claude":
        named = _named_model(model) or claude_mod.model_label(model)
        if named:
            return _standardize_display_name(named)
    spec = registry.get(type_id)
    if spec and spec.keyed:
        # The group header names the provider: humanize the upstream id
        # without its "deepseek/" prefix (or an "org/" path), not twice.
        upstream = spec.keyed.upstream(model).split("/")[-1]
        return _named_model(upstream) or _humanize_model_id(upstream)
    if type_id == endpoint_mod.TYPE:
        upstream = endpoint_mod.split(model)[1].split("/")[-1] or model
        return _named_model(upstream) or _humanize_model_id(upstream)
    if type_id == "cursor":
        upstream = cursor_mod.upstream_id(model)
        label = cursor_mod.model_label(model) or ("Auto" if upstream == "auto" else "")
        return _standardize_display_name(label) if label else _humanize_model_id(upstream)
    return _MODEL_NAMES.get(model) or _humanize_model_id(model)


def _model_rows(type_id: str, names: list[str], catalog: dict | None = None, *, user_id: int | None = None) -> list[dict]:
    return [
        {
            "id": name,
            "display_id": (
                explabs_mod.upstream_id(name) if type_id == "explabs"
                else nanogpt_mod.upstream_id(name) if type_id == "nanogpt"
                else refuseless_mod.upstream_id(name) if type_id == "refuseless"
                else openrouter_mod.upstream_id(name) if type_id == "openrouter" else name
            ),
            "name": _model_display_name(name, type_id, catalog),
            "context_window": ctxmod.model_window(name, type_id, catalog=catalog, user_id=user_id),
        }
        for name in names
    ]


def _family_title(group: dict) -> str:
    return _FAMILY_TITLES.get(group["type"], group.get("name") or group["type"])


def _pool_catalog(type_id: str) -> list[str]:
    if type_id == "nanogpt":
        # Locked preview: a handful of subscription models.
        by_id = (nanogpt_mod.cached_catalog() or {}).get("by_id") or {}
        return [nanogpt_mod.public_id(mid) for mid, rec in by_id.items() if rec["subscription"]][:24]
    if type_id == "refuseless":
        by_id = (refuseless_mod.cached_catalog() or {}).get("by_id") or {}
        return [refuseless_mod.public_id(mid) for mid in by_id][:24]
    cache = {
        "grok": grok_mod._models_cache,
        "chatgpt": chatgpt_catalog_mod._models_cache,
        "zai": zai_mod._models_cache,
        "devin": devin_catalog_mod._models_cache,
        "kimi": kimi_mod._models_cache,
        "mimo": mimo_mod._models_cache,
        "antigravity": antigravity_catalog_mod._models_cache,
        "claude": claude_catalog_mod._models_cache,
        "cursor": cursor_mod._models_cache,
    }.get(type_id)
    if cache and cache[1]:
        return list(cache[1])
    return list(_POOL_FALLBACKS.get(type_id, []))


def _lock_copy(type_id: str, reason: str, user_id: int | None = None) -> str:
    if type_id == "zai" and reason == "none" and user_id is not None and not pool_policy.uses_shared_pool(user_id, "zai"):
        return "You need to link a Z.AI key."
    copy = _LOCK_COPY.get(type_id) or {}
    return copy.get(reason) or copy.get("none") or "You need to link an account."


def _family_catalog(type_id: str, openrouter_catalog: dict | None, explabs_catalog: dict | None) -> dict | None:
    """The catalog a family's names and windows come from."""
    if type_id == "explabs":
        return explabs_catalog
    if type_id == "nanogpt":
        return nanogpt_mod.cached_catalog()
    if type_id == "refuseless":
        return refuseless_mod.cached_catalog()
    return openrouter_catalog if type_id == "openrouter" else None


def _openrouter_locked_models(catalog: dict) -> list[str]:
    """Preview a handful of free SKUs on the locked OpenRouter panel."""
    ids = catalog.get("free_ids") or []
    return [openrouter_mod.public_id(mid) for mid in ids][:24]


def _access_states(user_id: int, gates: Access) -> tuple[dict, dict]:
    return (openrouter_mod.openrouter_access_state(user_id),
            {kind: gates.state(kind) for kind in pool_policy.POOL_KINDS})


async def _openrouter_catalog(or_state: dict) -> dict | None:
    catalog = openrouter_mod.cached_catalog()
    if catalog is None and or_state["ok"]:
        catalog = await openrouter_mod.fetch_catalog()
    return catalog


async def _explabs_catalog(user_id: int, groups: list[dict]) -> dict | None:
    catalog = await asyncio.to_thread(explabs_mod.cached_catalog, user_id)
    if catalog is None and any(g["type"] == "explabs" and g.get("models") for g in groups):
        catalog = await explabs_mod.fetch_catalog(user_id)
    return catalog


async def _models_page_families(user) -> tuple[list[dict], list[dict]]:
    gates = Access(user["id"])
    or_state, access = await asyncio.to_thread(_access_states, user["id"], gates)
    groups = await models_by_source(user_id=user["id"], access=gates)
    catalog, explabs_catalog = await asyncio.gather(_openrouter_catalog(or_state), _explabs_catalog(user["id"], groups))
    return await asyncio.to_thread(_families, user, groups, access, or_state, catalog, explabs_catalog)


def _families(user, groups: list[dict], access: dict, or_state: dict, catalog: dict | None,
              explabs_catalog: dict | None) -> tuple[list[dict], list[dict]]:
    available: list[dict] = []
    for group in groups:
        names = list(group.get("models") or [])
        if not names:
            continue
        available.append(
            {
                "type": group["type"],
                "title": group.get("title") or _family_title(group),
                "shared_by": group.get("shared_by", ""),
                "models": _model_rows(group["type"], names, _family_catalog(group["type"], catalog, explabs_catalog),
                                      user_id=user["id"]),
            }
        )
    have = {g["type"] for g in available}
    locked: list[dict] = []
    for type_id in ("grok", "chatgpt", "zai", "devin", "kimi", "mimo", "antigravity", "claude", "cursor", "nanogpt", "refuseless"):
        state = access[type_id]
        if state["ok"] or type_id in have:
            continue
        row = db.fetchone_memo("SELECT id, name FROM sources WHERE type=? AND enabled=1", (type_id,))
        if not row:
            continue
        names = _pool_catalog(type_id)
        if not names:
            continue
        locked.append(
            {
                "type": type_id,
                "title": _FAMILY_TITLES.get(type_id, row["name"]),
                "models": _model_rows(type_id, names, _family_catalog(type_id, catalog, None)),
                "why": _lock_copy(type_id, state["reason"], user["id"]),
                "href": "/sources",
                "link_label": "Open Sources",
            }
        )
    or_row = db.fetchone_memo("SELECT id, name FROM sources WHERE type='openrouter' AND enabled=1")
    if or_row and not or_state["user_key"]:
        catalog = catalog or {}
        names = _openrouter_locked_models(catalog)
        why = _lock_copy("openrouter", "none")
        if names:
            locked.append(
                {
                    "type": "openrouter",
                    "title": "OpenRouter",
                    "models": _model_rows("openrouter", names, catalog),
                    "why": why,
                    "href": "/sources",
                    "link_label": "Add your OpenRouter key",
                }
            )
    elif or_row and not or_state["free_models"]:
        catalog = catalog or {}
        names = _openrouter_locked_models(catalog)
        if names:
            locked.append(
                {
                    "type": "openrouter",
                    "title": "OpenRouter",
                    "models": _model_rows("openrouter", names, catalog),
                    "why": "Free OpenRouter models are turned off for your account.",
                    "href": "/sources",
                    "link_label": "Open Sources",
                }
            )
    return available, locked


async def chat_picker(user, *, refresh: bool = False) -> dict:
    from .chat import _pool_family

    uid = user["id"]
    gates = Access(uid)
    or_state, access = await asyncio.to_thread(_access_states, uid, gates)
    groups, pending = await picker_models(user_id=uid, access=gates, refresh=refresh)

    def build():
        available, locked = _families(user, groups, access, or_state, openrouter_mod.cached_catalog(),
                                      explabs_mod.cached_catalog(uid))
        families = [
            {
                "type": group["type"],
                "title": group["title"],
                "shared_by": group.get("shared_by", ""),
                "logo": provider_logo_url(group["type"]),
                "pool": _pool_family(group["type"]),
                "models": [
                    {
                        "id": m["id"],
                        "name": m.get("name") or m["id"],
                        "reasoning": list(_reasoning_efforts(group["type"], m["id"], user_id=uid)),
                        "reasoning_default": _reasoning_default(group["type"], m["id"], user_id=uid),
                        "context_window": m.get("context_window"),
                        "image": model_caps.image_input(group["type"], m["id"], user_id=uid),
                        # Whether "Code only" gives this model run_code alone (static/chat/panels.js says when not).
                        "code_only": code_mode.code_only(m["id"], "main"),
                    }
                    for m in group["models"]
                ],
            }
            for group in available
        ]
        return {"families": families, "locked": [group["title"] for group in locked], "models_refreshing": pending}

    return await asyncio.to_thread(build)


@router.get("/chat/models")
async def chat_models(request: Request):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    return JSONResponse(await chat_picker(user, refresh=True), headers={"Cache-Control": "no-store"})


@router.get("/models", response_class=HTMLResponse)
async def models_page(request: Request):
    user, redir = await asyncio.to_thread(require_user, request)
    if redir:
        return redir
    available, locked = await _models_page_families(user)
    return render(
        request,
        "models.html",
        user,
        available=available,
        locked=locked,
        available_count=sum(len(g["models"]) for g in available),
        locked_count=sum(len(g["models"]) for g in locked),
    )




