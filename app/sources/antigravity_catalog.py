"""Antigravity model identity and catalog state.

Fuse ids are `antigravity/{slug}`; rows come from Cloud Code Assist's
`v1internal:fetchAvailableModels` response. Models that expose effort-suffixed
variants (e.g. `gemini-3.1-pro-low`, `gemini-3.1-pro-high`) collapse into a
single Fuse model whose reasoning effort picks the wire model id.
"""
from __future__ import annotations

import re
import time

from .. import model_caps
from .base import map_effort

PREFIX = "antigravity/"

# The CLI's agent list (agentModelSorts), as last captured 2026-12-01.
ANTIGRAVITY_MODELS = [
    "antigravity/gemini-4-neon",
    "antigravity/gemini-4-carbon",
    "antigravity/gemini-4-hydrogen",
    "antigravity/gemini-4-argon",
    "antigravity/gemini-3.8-flash",
    "antigravity/claude-opus-5-5",
    "antigravity/claude-sonnet-5-5",
]

_EFFORT_ORDER = ("low", "medium", "high", "xhigh", "max")
_VARIANT_SUFFIX = re.compile(r"^(?P<base>.+)-(?P<effort>extra-low|low|medium|high|xhigh|max)$")
_NON_CHAT_RE = re.compile(r"(?:-image(?:-preview)?|-tts(?:-preview)?|-transcribe|^lyria-|^veo-|^imagen-)", re.I)

# Seed table, used until the live catalog (`fetchAvailableModels`) is read.
# Every Antigravity agent model is addressed by an effort-suffixed wire id
# (`gemini-4-neon-high`) from `groupedModels.supportedThinkingLevels`;
# `variant_map` maps a Fuse reasoning effort to that wire id.
_VARIANTS = {
    "low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh",
}


def _seed(name: str, base: str, levels: tuple[str, ...], default: str = "high", window: int = 1_048_576,
           model_enum: str = "", provider: str = "MODEL_PROVIDER_GOOGLE", max_output: int = 262_144,
           variant_enums: dict[str, str] | None = None) -> dict:
    return {
        "name": name, "window": window, "max_output": max_output,
        "efforts": levels, "default_effort": default,
        "supports_images": True, "supports_thinking": True,
        "variant_map": {lvl: f"{base}-{lvl}" for lvl in levels},
        # fetchAvailableModels names each variant with its own enum (the CLI's labels.model_enum).
        "variant_enum": dict(variant_enums or {}),
        # The base's enum: the variant the catalog row was read from.
        "model_enum": model_enum, "model_provider": provider,
    }


ANTIGRAVITY_MODEL_META: dict[str, dict] = {
    "gemini-4-neon": _seed("Gemini 4 Neon", "gemini-4-neon", ("low", "medium", "high", "xhigh"), model_enum="MODEL_PLACEHOLDER_M532",
                           variant_enums={"gemini-4-neon-low": "MODEL_PLACEHOLDER_M534", "gemini-4-neon-medium": "MODEL_PLACEHOLDER_M533",
                                          "gemini-4-neon-high": "MODEL_PLACEHOLDER_M532", "gemini-4-neon-xhigh": "MODEL_PLACEHOLDER_M535"}),
    "gemini-4-carbon": _seed("Gemini 4 Carbon", "gemini-4-carbon", ("low", "medium", "high"), model_enum="MODEL_PLACEHOLDER_M427",
                            variant_enums={"gemini-4-carbon-low": "MODEL_PLACEHOLDER_M438", "gemini-4-carbon-medium": "MODEL_PLACEHOLDER_M437",
                                           "gemini-4-carbon-high": "MODEL_PLACEHOLDER_M427"}),
    "gemini-4-hydrogen": _seed("Gemini 4 Hydrogen", "gemini-4-hydrogen", ("low", "medium", "high", "xhigh"), model_enum="MODEL_PLACEHOLDER_M525",
                              variant_enums={"gemini-4-hydrogen-low": "MODEL_PLACEHOLDER_M527", "gemini-4-hydrogen-medium": "MODEL_PLACEHOLDER_M526",
                                             "gemini-4-hydrogen-high": "MODEL_PLACEHOLDER_M525", "gemini-4-hydrogen-xhigh": "MODEL_PLACEHOLDER_M528"}),
    "gemini-4-argon": _seed("Gemini 4 Argon", "gemini-4-argon", ("low", "medium", "high"), model_enum="MODEL_PLACEHOLDER_M419", max_output=65_536),
    "gemini-3.8-flash": _seed("Gemini 3.8 Flash", "gemini-3.8-flash", ("low", "medium", "high"), model_enum="MODEL_PLACEHOLDER_M318", max_output=65_536),
    "claude-opus-5-5": _seed("Claude Opus 5.5", "claude-opus-5-5", ("low", "medium", "high"),
                           variant_enums={"claude-opus-5-5-low": "MODEL_PLACEHOLDER_M400", "claude-opus-5-5-medium": "MODEL_PLACEHOLDER_M401",
                                          "claude-opus-5-5-high": "MODEL_PLACEHOLDER_M402"},
                           model_enum="MODEL_PLACEHOLDER_M400", provider="MODEL_PROVIDER_ANTHROPIC", max_output=128_000, window=1_000_000),
    "claude-sonnet-5-5": _seed("Claude Sonnet 5.5", "claude-sonnet-5-5", ("low", "medium", "high"),
                             variant_enums={"claude-sonnet-5-5-low": "MODEL_PLACEHOLDER_M403", "claude-sonnet-5-5-medium": "MODEL_PLACEHOLDER_M404",
                                            "claude-sonnet-5-5-high": "MODEL_PLACEHOLDER_M405"},
                             model_enum="MODEL_PLACEHOLDER_M403", provider="MODEL_PROVIDER_ANTHROPIC", max_output=128_000, window=1_000_000),
}

_catalog_meta: dict[str, dict] = {}
_models_cache: tuple[float, list[str]] | None = None


def is_antigravity_model(model: str) -> bool:
    mid = (model or "").strip()
    if not mid.startswith(PREFIX):
        return False
    slug = mid[len(PREFIX):]
    return bool(slug) and not slug.startswith(PREFIX)


def upstream_id(model: str) -> str:
    mid = (model or "").strip()
    if mid.startswith(PREFIX):
        return mid[len(PREFIX):]
    return mid


def fuse_id(model: str) -> str:
    mid = (model or "").strip()
    if not mid:
        return ""
    if mid.startswith(PREFIX):
        return mid
    return PREFIX + mid


def _meta_for(model: str) -> dict:
    slug = upstream_id(model)
    return _catalog_meta.get(slug) or ANTIGRAVITY_MODEL_META.get(slug) or {}


def model_label(model: str) -> str:
    return str(_meta_for(model).get("name") or "")


def model_window(model: str) -> int | None:
    raw = _meta_for(model).get("window")
    try:
        value = int(raw or 0)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def efforts_for(model: str | None = None) -> tuple[str, ...]:
    if not model:
        return ("low", "medium", "high", "xhigh", "max")
    efforts = _meta_for(model).get("efforts")
    if efforts is None:
        return ("low", "medium", "high")
    return tuple(efforts)


def default_effort(model: str | None = None) -> str:
    return str(_meta_for(model or "").get("default_effort") or "")


def resolve_wire_model(model: str, effort: str = "") -> tuple[str, str]:
    """Return (wire_model_id, wire_effort).

    Every Antigravity agent model is addressed by its effort-suffixed wire id
    (`gemini-4-neon-high`); the same effort also goes into
    `generationConfig.thinkingConfig.thinkingLevel`. A request without a
    usable effort gets the model's default.
    """
    slug = upstream_id(model)
    meta = _meta_for(slug)
    variants = meta.get("variant_map")
    if isinstance(variants, dict) and variants:
        levels = tuple(e for e in _EFFORT_ORDER if e in variants)
        # A level the model lacks maps to its nearest one (higher on a tie); an
        # unknown effort to the model's default, else the catalog default (high).
        picked = map_effort((effort or "").strip().lower(), levels) or (
            str(meta.get("default_effort") or "").strip().lower() if str(meta.get("default_effort") or "").strip().lower() in variants else ""
        ) or ("high" if "high" in variants else (levels[0] if levels else next(iter(variants.keys()))))
        return str(variants[picked]), picked
    return slug, effort


def _norm_effort(raw: str) -> str:
    val = (raw or "").strip().lower().lstrip("-")
    if val in ("extra-low", "extra_low", "minimal"):
        return "low"
    if val in _EFFORT_ORDER:
        return val
    return ""


def _sort_efforts(levels) -> tuple[str, ...]:
    seen = []
    for lvl in _EFFORT_ORDER:
        if lvl in levels and lvl not in seen:
            seen.append(lvl)
    return tuple(seen)


def _strip_variant_label(name: str) -> str:
    return re.sub(r"s*((?:Extra Low|Low|Medium|High|XHigh|Max))s*$", "", name or "", flags=re.I).strip()


def _int_pos(raw) -> int:
    try:
        v = int(raw or 0)
    except (TypeError, ValueError):
        return 0
    return v if v > 0 else 0


def parse_available_models(data: dict) -> list[dict]:
    """Parse `v1internal:fetchAvailableModels` into normalized Fuse catalog rows."""
    if not isinstance(data, dict):
        return []
    raw_models = data.get("models")
    if not isinstance(raw_models, dict):
        return []
    skip_ids = set()
    for key in ("imageGenerationModelIds", "image_generation_model_ids",
                "audioTranscriptionModelIds", "audio_transcription_model_ids"):
        for item in data.get(key) or []:
            if isinstance(item, str):
                skip_ids.add(item.strip())
    deprecated = data.get("deprecatedModelIds") or data.get("deprecated_model_ids") or {}
    if isinstance(deprecated, dict):
        skip_ids.update(str(k).strip() for k in deprecated.keys())

    # The CLI offers exactly the ids agentModelSorts lists, in that order; the
    # rest of `models` (tab completion, image, worker and legacy entries) is
    # not addressable on the agent wire and is left out.
    ordered_ids: list[str] = []
    for sort_entry in data.get("agentModelSorts") or data.get("agent_model_sorts") or []:
        if not isinstance(sort_entry, dict):
            continue
        for grp in sort_entry.get("groups") or []:
            if not isinstance(grp, dict):
                continue
            for mid in grp.get("modelIds") or grp.get("model_ids") or []:
                if isinstance(mid, str) and mid in raw_models and mid not in ordered_ids:
                    ordered_ids.append(mid)

    eligible: dict[str, dict] = {}
    eligible_order: list[str] = []
    for mid in ordered_ids:
        slug = mid.strip()
        if not slug or slug in skip_ids or _NON_CHAT_RE.search(slug):
            continue
        details = raw_models.get(mid)
        if not isinstance(details, dict):
            continue
        if details.get("disabled") or details.get("isInternal") or details.get("is_internal"):
            continue
        eligible[slug] = details
        eligible_order.append(slug)

    # Fold effort-suffixed siblings into their base model when >=2 variants share a base
    # OR when groupedModels explicitly names the base.
    grouped_meta = data.get("groupedModels") or data.get("grouped_models") or {}
    grouped_bases = set(grouped_meta.keys()) if isinstance(grouped_meta, dict) else set()
    by_base: dict[str, list[tuple[str, str]]] = {}
    for slug in eligible_order:
        m = _VARIANT_SUFFIX.match(slug)
        if m:
            by_base.setdefault(m.group("base"), []).append((_norm_effort(m.group("effort")), slug))

    fold_bases = {
        base for base, pairs in by_base.items()
        if len(pairs) >= 2 or base in grouped_bases or base in eligible
    }

    rows_by_slug: dict[str, dict] = {}
    row_order: list[str] = []

    def _entry_for(base_slug: str, details: dict, variants: dict[str, str] | None = None) -> dict:
        supports_thinking = bool(details.get("supportsThinking") or details.get("supports_thinking"))
        supports_images = bool(details.get("supportsImages") or details.get("supports_images"))
        window = _int_pos(details.get("maxTokens") or details.get("max_tokens"))
        max_output = _int_pos(details.get("maxOutputTokens") or details.get("max_output_tokens"))
        thinking_budget = _int_pos(details.get("thinkingBudget") or details.get("thinking_budget"))
        grp = grouped_meta.get(base_slug) if isinstance(grouped_meta, dict) else None
        raw_name = ""
        if isinstance(grp, dict) and grp.get("displayName"):
            raw_name = str(grp["displayName"]).strip()
        elif isinstance(grp, dict) and grp.get("display_name"):
            raw_name = str(grp["display_name"]).strip()
        if not raw_name:
            raw_name = _strip_variant_label(str(details.get("displayName") or details.get("display_name") or ""))

        if isinstance(grp, dict):
            # groupedModels names the base and its thinking suffixes: that list is
            # authoritative (a level whose id is absent from `models` is still routable).
            levels = []
            for lvl in grp.get("supportedThinkingLevels") or grp.get("supported_thinking_levels") or []:
                eff = _norm_effort(str((lvl or {}).get("thinkingSuffix") or (lvl or {}).get("thinking_suffix") or ""))
                if eff and eff not in levels:
                    levels.append(eff)
            if levels:
                variants = {eff: f"{base_slug}-{eff}" for eff in levels}
        if variants:
            efforts = _sort_efforts(variants.keys())
            default_eff = ""
            if isinstance(grp, dict):
                default_eff = _norm_effort(str(grp.get("defaultThinkingSuffix") or grp.get("default_thinking_suffix") or ""))
            if not default_eff or default_eff not in efforts:
                # fetchAvailableModels.defaultAgentModelId is gemini-4-neon-high.
                default_eff = "high" if "high" in efforts else ("medium" if "medium" in efforts else efforts[0])
        elif supports_thinking:
            efforts = ("low", "medium", "high")
            default_eff = "medium"
        else:
            efforts = ()
            default_eff = ""
        return {
            "id": base_slug,
            "name": raw_name,
            "window": window or 1_000_000,
            "max_output": max_output or 65_536,
            "efforts": efforts,
            "default_effort": default_eff,
            "supports_images": supports_images,
            "supports_thinking": supports_thinking or bool(variants),
            "thinking_budget": thinking_budget,
            "variant_map": dict(variants or {}),
            # The CLI sends the effort variant's own enum as labels.model_enum.
            "variant_enum": {wire: str((eligible.get(wire) or {}).get("model") or "") for wire in (variants or {}).values()
                             if isinstance(eligible.get(wire), dict) and (eligible[wire].get("model") or eligible[wire].get("model_enum"))},
            "model_enum": str(details.get("model") or ""),
            # Only non-Google entries carry modelProvider (Anthropic for Claude).
            "model_provider": str(details.get("modelProvider") or details.get("model_provider") or "MODEL_PROVIDER_GOOGLE"),
        }

    for slug in eligible_order:
        m = _VARIANT_SUFFIX.match(slug)
        if m and m.group("base") in fold_bases:
            base = m.group("base")
            if base in rows_by_slug:
                continue
            variants = {eff: wire for eff, wire in by_base.get(base, []) if eff}
            rep_details = eligible.get(base) or eligible[slug]
            rows_by_slug[base] = _entry_for(base, rep_details, variants=variants)
            row_order.append(base)
        elif slug in fold_bases:
            if slug in rows_by_slug:
                continue
            variants = {eff: wire for eff, wire in by_base.get(slug, []) if eff}
            rows_by_slug[slug] = _entry_for(slug, eligible[slug], variants=variants)
            row_order.append(slug)
        else:
            if slug in rows_by_slug:
                continue
            rows_by_slug[slug] = _entry_for(slug, eligible[slug])
            row_order.append(slug)

    return [rows_by_slug[s] for s in row_order]


def extract_model_quotas(data: dict) -> list[dict]:
    """Fallback quota windows from `fetchAvailableModels` per-model `quotaInfo`."""
    if not isinstance(data, dict) or not isinstance(data.get("models"), dict):
        return []
    worst: dict[str, dict] = {}
    for mid, details in data["models"].items():
        if not isinstance(details, dict):
            continue
        q = details.get("quotaInfo") or details.get("quota_info")
        if not isinstance(q, dict):
            continue
        rem = q.get("remainingFraction")
        if rem is None:
            rem = q.get("remaining_fraction")
        if rem is None:
            continue
        try:
            frac = max(0.0, min(1.0, float(rem)))
        except (TypeError, ValueError):
            continue
        pct = round((1.0 - frac) * 100.0, 1)
        reset = str(q.get("resetTime") or q.get("reset_time") or "").strip()
        label = "Claude" if "claude" in str(mid).lower() else "Gemini"
        prev = worst.get(label)
        if prev is None or pct > prev["percent"]:
            worst[label] = {"label": label, "percent": pct, "resets_at": reset}
    return sorted(worst.values(), key=lambda w: w["percent"], reverse=True)


def _remember_models(rows: list[dict]) -> list[str]:
    global _models_cache
    names: list[str] = []
    for row in rows:
        slug = str(row.get("id") or "").strip()
        if not slug:
            continue
        _catalog_meta[slug] = dict(row)
        if isinstance(row.get("supports_images"), bool):
            model_caps.remember("antigravity", slug, row["supports_images"])
        fid = fuse_id(slug)
        if fid not in names:
            names.append(fid)
    if names:
        _models_cache = (time.time(), names)
    return names


def cached_models() -> list[str]:
    if _models_cache and _models_cache[1]:
        return list(_models_cache[1])
    return list(ANTIGRAVITY_MODELS)
