import asyncio
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import httpx
import json

from . import db
from .providers import registry

logger = logging.getLogger(__name__)

OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"
ROUTERPLUS_MODELS_URL = "https://app.routerplus.com/api/models.json"
ROUTERPLUS_PRICE_CARDS = "routerplus_price_cards"

CHATGPT_PROVIDER = "chatgpt"
GROK_PROVIDER = "grok"
ZAI_PROVIDER = "zai"
DEVIN_PROVIDER = "devin"
KIMI_PROVIDER = "kimi"
MIMO_PROVIDER = "mimo"
ANTIGRAVITY_PROVIDER = "antigravity"
CLAUDE_PROVIDER = "claude"
CURSOR_PROVIDER = "cursor"
NANOGPT_PROVIDER = "nanogpt"
REFUSELESS_PROVIDER = "refuseless"
LYBER_PROVIDER = "lyber"
OPENROUTER_PROVIDER = "openrouter"
ROUTERPLUS_PROVIDER = "routerplus"
ANTHROPIC_PROVIDER = "anthropic"

# OpenAI list prices (USD per million tokens) for the ChatGPT pool models:
# model -> (input, cached_input, cache_write, output). GPT-5.6 and later
# charge 30-minute cache writes at 1.25x; earlier families have no separate
# write rate. Long-context tiers apply above 272K prompt tokens.
# gpt-5.3-codex-spark has no separate public listing; it uses gpt-5.3-codex
# rates.
DEFAULT_CHATGPT_PRICING: dict[str, tuple[tuple, tuple | None]] = {
    "gpt-6.2-astra": (("8", "0.40", "10", "40"), ("16", "0.80", "20", "60")),
    "gpt-6.2-sol": (("2", "0.10", "2.50", "10"), ("4", "0.20", "5", "15")),
    "gpt-6-astra": (("10", "1", "12.50", "50"), ("20", "2", "25", "75")),
    "gpt-6-sol": (("2", "0.20", "2.50", "10"), ("4", "0.40", "5", "15")),
    "gpt-6-luna": (("0.10", "0.01", "0.125", "0.50"), ("0.20", "0.02", "0.25", "0.75")),
    "gpt-6.1-sol": (("2", "0.10", "2.50", "10"), ("4", "0.20", "5", "15")),
    "gpt-6.1-terra": (("1", "0.05", "1.25", "5"), ("2", "0.10", "2.50", "7.50")),
    "gpt-5.5": (("5", "0.50", None, "30"), ("10", "1.00", None, "45")),
    "gpt-5.4": (("2.50", "0.25", None, "15"), ("5", "0.50", None, "22.50")),
    "gpt-5.4-mini": (("0.75", "0.075", None, "4.50"), None),
    "gpt-5.3-codex-spark": (("1.75", "0.175", None, "14"), None),
    "gpt-5.6-sol": (("5", "0.50", "6.25", "30"), ("10", "1", "12.50", "45")),
    "gpt-5.6-terra": (("2", "0.20", "2.50", "12"), ("4", "0.40", "5", "18")),
    "gpt-5.6-luna": (("0.20", "0.02", "0.25", "1.20"), ("0.40", "0.04", "0.50", "1.80")),
}

# xAI list prices (USD per million tokens) for the Grok pool models. The
# long-context tier doubles rates at >= 200K prompt tokens (inclusive).
DEFAULT_GROK_PRICING: dict[str, tuple[tuple, tuple | None]] = {
    "grok-4.7": (("2", "0.50", None, "6"), ("4", "1.00", None, "12")),
    "grok-4.6": (("2", "0.50", None, "6"), ("4", "1.00", None, "12")),
    "grok-4.5": (("2", "0.30", None, "6"), ("4", "0.60", None, "12")),
    "grok-build-0.1": (("1", "0.20", None, "2"), ("2", "0.40", None, "4")),
    # Grok 4.7 (Fast) on Grok Build (docs.grok.com/build/agents-window/models-and-pricing).
    "grok-4.7-build-fast": (("4", "1", None, "12"), None),
}

# Z.AI list prices (USD per million tokens) for Coding Plan models, used as
# API-equivalent cost on the pool. The plan itself is a subscription.
DEFAULT_ZAI_PRICING: dict[str, tuple[tuple, tuple | None]] = {
    "glm-5.3": (("1.40", "0.26", None, "4.40"), None),
    "glm-5.3-highspeed": (("1.40", "0.26", None, "4.40"), None),
    "glm-5.3-flash": (("0.15", "0.03", None, "0.50"), None),
    "glm-5.4": (("1.40", "0.26", None, "4.40"), None),
    "glm-5.2": (("1.40", "0.26", None, "4.40"), None),
    "glm-5.1": (("1.40", "0.26", None, "4.40"), None),
    "glm-5.2-highspeed": (("1.40", "0.26", None, "4.40"), None),
    "glm-5-turbo": (("1.40", "0.26", None, "4.40"), None),
    "glm-4.7": (("0.60", "0.11", None, "2.20"), None),
    "glm-4.6": (("0.60", "0.11", None, "2.20"), None),
}

# Devin token rates for extra usage (USD per million, docs.devin.ai/desktop/models),
# keyed by the id usage records (devin_catalog.canonical_upstream: dashes, no
# effort tails). Claude rows carry the 5-minute cache write. Seeded rows are
# API-equivalent estimates: Devin bills quota/credits, not these rates.
DEFAULT_DEVIN_PRICING: dict[str, tuple[tuple, tuple | None]] = {
    "swe-2": (("3", "0.30", None, "15"), None),
    "swe-2-1": (("2", "0.20", None, "10"), None),
    "swe-2-1-ultrafast": (("5", "0.50", None, "25"), None),
    "swe-2-flash": (("0.10", "0.01", "0.125", "0.50"), None),
    # No published rate: an estimate.
    "swe-1-6-fast": (("0.80", "0.08", None, "2.50"), None),
    "claude-fable-5-2": (("8", "0.20", "10", "40"), None),
    "claude-fable-5-1": (("10", "0.25", "12.50", "50"), None),
    "claude-opus-5-5": (("4", "0.20", "5", "20"), None),
    "claude-opus-5": (("5", "0.50", "6.25", "25"), None),
    "claude-sonnet-5": (("2", "0.20", "2.50", "10"), None),
    "gpt-6-astra": (("10", "1", "12.50", "50"), ("20", "2", "25", "75")),
    "gpt-5-6-sol": (("5", "0.50", "6.25", "30"), ("10", "1", "12.50", "45")),
    "gpt-5-6-terra": (("2", "0.20", "2.50", "12"), ("4", "0.40", "5", "18")),
    "gpt-5-6-luna": (("0.20", "0.02", "0.25", "1.20"), ("0.40", "0.04", "0.50", "1.80")),
    "gpt-5-5": (("5", "0.50", None, "30"), ("10", "1.00", None, "45")),
    "gpt-5-4": (("2.50", "0.25", None, "15"), ("5", "0.50", None, "22.50")),
    "gpt-5-4-mini": (("0.75", "0.075", None, "4.50"), None),
    "kimi-k3": (("3", "0.30", None, "15"), None),
    # GLM-5.2 with a 1M window; no separate long-context rate is published.
    "glm-5-2-1m": (("1.40", "0.26", None, "4.40"), None),
}

# Kimi Open Platform list prices (USD per million) used as API-equivalent
# cost on the membership pool. The plan itself is a subscription.
# Cache write uses the 5-minute TTL tier when Fuse reports cache writes.
DEFAULT_KIMI_PRICING: dict[str, tuple[tuple, tuple | None]] = {
    "k3.1-pro": (("2.00", "0.20", "2.00", "10.00"), None),
    "k3.1-pro-highspeed": (("4.00", "0.20", "4.00", "20.00"), None),
    "k3": (("3.00", "0.30", "3.00", "15.00"), None),
    "k3-256k": (("3.00", "0.30", "3.00", "15.00"), None),
    "kimi-for-coding": (("0.95", "0.19", None, "4.00"), None),
    "kimi-for-coding-highspeed": (("1.90", "0.38", None, "8.00"), None),
}

# Xiaomi pay-as-you-go list prices (USD per million), used as API-equivalent
# cost on the Token Plan pool. The plan itself bills credits. Cache reads are
# the published hit rate (~100x below a miss). No separate cache-write rate.
DEFAULT_MIMO_PRICING: dict[str, tuple[tuple, tuple | None]] = {
    "mimo-v2.6-pro": (("0.435", "0.0036", None, "0.87"), None),
    "mimo-v2.6-flash": (("0.14", "0.0028", None, "0.28"), None),
    "mimo-v2.6-pro-ultraspeed": (("4.35", "0.036", None, "8.70"), None),
}

# Anthropic list prices (USD per million) for the Claude subscription pool:
# input, cache read, cache write, output. Fuse marks every breakpoint with the
# 1h TTL, whose writes cost 2x input. Haiku 5.5 prompts over 100K tokens pay
# its long-context rates. The plan itself is a subscription.
_CLAUDE_LIST_PRICES: dict[str, tuple[tuple, tuple | None]] = {
    "claude-fable-5-2": (("8", "0.20", "16", "40"), None),
    "claude-mythos-5-2": (("8", "0.20", "16", "40"), None),
    "claude-fable-5-1": (("10", "0.25", "20", "50"), None),
    "claude-mythos-5-1": (("10", "0.25", "20", "50"), None),
    "claude-fable-5": (("10", "1", "20", "50"), None),
    "claude-mythos-5": (("10", "1", "20", "50"), None),
    "claude-opus-5-5": (("4", "0.20", "8", "20"), None),
    "claude-opus-5": (("5", "0.50", "10", "25"), None),
    "claude-opus-4-8": (("5", "0.50", "10", "25"), None),
    "claude-opus-4-7": (("5", "0.50", "10", "25"), None),
    "claude-opus-4-6": (("5", "0.50", "10", "25"), None),
    "claude-sonnet-5-5": (("2", "0.10", "4", "10"), None),
    "claude-sonnet-5": (("2", "0.20", "4", "10"), None),
    "claude-sonnet-4-6": (("3", "0.30", "6", "15"), None),
    "claude-haiku-5-5": (("0.10", "0.01", "0.20", "0.50"), ("0.50", "0.05", "1", "2.50")),
    "claude-haiku-4-5-20251001": (("1", "0.10", "2", "5"), None),
    "claude-haiku-4-5": (("1", "0.10", "2", "5"), None),
}
DEFAULT_CLAUDE_PRICING: dict[str, tuple[tuple, tuple | None]] = {
    **_CLAUDE_LIST_PRICES,
    **{"claude/" + model: rates for model, rates in _CLAUDE_LIST_PRICES.items()},
}


def _five_minute_writes(rates: tuple | None) -> tuple | None:
    """The same Anthropic rates with the 5-minute cache write (1.25x input)."""
    if rates is None:
        return None
    inp, cached, _write, out = rates
    return inp, cached, str(Decimal(inp) * Decimal("1.25")), out


# The Anthropic API (keyed): Fuse sends the default 5-minute TTL there
# (protocols/anthropic_messages.py), so writes cost 1.25x input, not the
# pool's 1-hour 2x.
DEFAULT_ANTHROPIC_PRICING: dict[str, tuple[tuple, tuple | None]] = {
    model: (_five_minute_writes(base), _five_minute_writes(long_rates))
    for model, (base, long_rates) in _CLAUDE_LIST_PRICES.items()
}

# API-key providers' own list prices (USD per million, as of 2026-12-10), so
# their usage is never priced at another host's rate. Keys are the providers'
# API ids; usage of a spelling not listed here is priced from the closest
# same-provider row (auto_price). Peak rates where a provider has off-peak ones.

# Gemini API (ai.google.dev/gemini-api/docs/pricing). Caching is implicit or
# billed as storage, never as writes. gemini-3.8-flash and gemini-3.6-flash
# rise to 1.50 / 0.15 / 7.50 on 2027-01-01.
DEFAULT_GEMINI_PRICING: dict[str, tuple] = {
    "gemini-4-carbon": (("4", "0.20", None, "20"), None),
    "gemini-4-neon": (("3", "0.15", None, "15"), None),
    "gemini-4-hydrogen": (("1.50", "0.075", None, "7.50"), None),
    "gemini-4-argon": (("4", "0.20", None, "20"), None),
    "gemini-3.8-flash": (("0.75", "0.075", None, "3.75"), None),
    "gemini-3.6-flash": (("0.75", "0.075", None, "3.75"), None),
    "gemini-3.5-flash-lite": (("0.30", "0.03", None, "2.50"), None),
    "gemini-3.1-flash-lite": (("0.25", "0.025", None, "1.50"), None),
    "gemini-3.1-pro-preview": (("2", "0.20", None, "12"), ("4", "0.40", None, "18")),
    "gemini-3.1-pro-preview-customtools": (("2", "0.20", None, "12"), ("4", "0.40", None, "18")),
    "gemini-3-flash-preview": (("0.50", "0.05", None, "3"), None),
    "gemini-2.5-flash-lite": (("0.10", "0.01", None, "0.40"), None),
}

# Kimi API (platform.kimi.ai): cache writes at the default 5-minute TTL.
DEFAULT_MOONSHOT_PRICING: dict[str, tuple] = {
    "kimi-k3.1-pro": (("2", "0.20", "2", "10"), None),
    "kimi-k3.1-pro-highspeed": (("4", "0.20", "4", "20"), None),
    "kimi-k3": (("3", "0.30", "3", "15"), None),
    "kimi-k2.6": (("0.95", "0.16", None, "4"), None),
    "kimi-k2.7-code": (("0.95", "0.19", None, "4"), None),
}

# DeepSeek (api-docs.deepseek.com/quick_start/pricing): peak rates; off-peak
# hours bill half. deepseek-v4-flash is a legacy alias served by deepseek-flash.
DEFAULT_DEEPSEEK_PRICING: dict[str, tuple] = {
    "deepseek-flash": (("0.30", "0.006", None, "1.20"), None),
    "deepseek-v4-flash": (("0.30", "0.006", None, "1.20"), None),
    "deepseek-v4-flash-vision-exp": (("0.30", "0.006", None, "1.20"), None),
    "deepseek-v4-pro": (("1.32", "0.044", None, "3.96"), None),
}

# Mistral (docs.mistral.ai/models); -latest ids are aliases of the row above them.
DEFAULT_MISTRAL_PRICING: dict[str, tuple] = {
    "mistral-large-4": (("0.70", "0.07", None, "2.10"), None),
    "mistral-large-latest": (("0.70", "0.07", None, "2.10"), None),
    "mistral-small-2603": (("0.15", None, None, "0.60"), None),
    "mistral-small-latest": (("0.15", None, None, "0.60"), None),
    "ministral-3b-2512": (("0.10", None, None, "0.10"), None),
    "ministral-3b-latest": (("0.10", None, None, "0.10"), None),
    "zai-glm-5-3": (("1.40", "0.14", None, "4.40"), None),
    "zai-glm-latest": (("1.40", "0.14", None, "4.40"), None),
    "zai-glm-5-3-flash": (("0.15", "0.03", None, "0.50"), None),
    "zai-glm-5-4": (("1.40", "0.14", None, "4.40"), None),
    "deepseek-v4-1-flash-1017": (("0.30", "0.007", None, "1.20"), None),
}

# MiniMax (platform.minimax.io/docs/pricing/overview): cache hits only, no
# write premium. MiniMax-M3 carries its permanent 50% discount.
DEFAULT_MINIMAX_PRICING: dict[str, tuple] = {
    "MiniMax-M4": (("0.80", "0.05", None, "3.10"), None),
    "MiniMax-M3.1-Flash": (("0.15", "0.015", None, "0.60"), None),
    "MiniMax-M3": (("0.30", "0.06", None, "1.20"), ("0.60", "0.12", None, "2.40"), 512_001),
}

# Groq (console.groq.com/docs/models).
DEFAULT_GROQ_PRICING: dict[str, tuple] = {
    "openai/gpt-oss-120b": (("0.33", "0.17", None, "0.71"), None),
    "openai/gpt-oss-20b": (("0.17", "0.09", None, "0.36"), None),
    "openai/gpt-oss-safeguard-20b": (("0.17", "0.09", None, "0.36"), None),
    "qwen/qwen3.8-27b": (("0.80", None, None, "4"), None),
}

# Cerebras (api.cerebras.ai/public/v1/models).
DEFAULT_CEREBRAS_PRICING: dict[str, tuple] = {
    "gpt-oss-120b": (("0.35", None, None, "0.75"), None),
    "qwen-3.8-27b": (("0.99", None, None, "1.49"), None),
}

# Together AI serverless (docs.together.ai/docs/serverless-models).
DEFAULT_TOGETHER_PRICING: dict[str, tuple] = {
    "deepseek-ai/DeepSeek-V4.1-Flash": (("0.30", "0.006", None, "1.20"), None),
    "deepseek-ai/DeepSeek-V4.1-Flash-1017": (("0.30", "0.006", None, "1.20"), None),
    "deepseek-ai/DeepSeek-V4.1-Flash-1017-fast": (("0.60", "0.012", None, "2.40"), None),
    "elorian-labs/glimpse-1.0": (("0.60", "0.06", None, "3"), None),
    "meta-models/Muse-Glimmer-30B": (("0.35", "0.04", None, "1.50"), None),
    "meta-models/Muse-Spark-Open-816B-A42B": (("1.25", "0.15", None, "4.25"), None),
    "MiniMaxAI/MiniMax-M3.1-Flash": (("0.15", "0.015", None, "0.60"), None),
    "moonshotai/Kimi-K3": (("3", "0.30", None, "15"), None),
    "moonshotai/Kimi-K3.1-Pro": (("2", "0.20", None, "10"), None),
    "nvidia/NVIDIA-Nemotron-3.5-Super-VL": (("0.15", "0.02", None, "0.50"), None),
    "Qwen/Qwen3.5-9B": (("0.17", None, None, "0.25"), None),
    "Qwen/Qwen3.6-Plus": (("0.50", None, None, "3"), None),
    "Qwen/Qwen3.7-Max": (("2.50", "0.50", None, "7.50"), None),
    "Qwen/Qwen3.7-Plus": (("0.32", None, None, "1.28"), None),
    "Qwen/Qwen3.8-Flash": (("0.15", None, None, "0.47"), None),
    "Qwen/Qwen4-Max": (("1.50", "0.075", None, "4.50"), None),
    "ricursive-ai/Ripple-65B-Preview": (("0.20", "0.02", None, "0.60"), None),
    "stepfun-ai/Step-5": (("1", "0.10", None, "2.70"), None),
    "tencent/Hy4": (("0.834", "0.042", None, "2.501"), None),
    "thinkingmachines/Inkling-2-Small": (("0.30", "0.03", None, "1"), None),
    "zai-org/GLM-5.2": (("1.40", "0.26", None, "4.40"), None),
    # The docs table; together.ai/pricing shows 1.26 / 0.234 / 3.96.
    "zai-org/GLM-5.3": (("1.40", "0.26", None, "4.40"), None),
    "zai-org/GLM-5.3-Flash": (("0.15", "0.03", None, "0.50"), None),
    "reflection/Beam-1.0-501B-A23B": (("0.40", "0.04", None, "1.20"), None),
}

# Fireworks serverless, standard tier (docs.fireworks.ai/serverless/pricing).
DEFAULT_FIREWORKS_PRICING: dict[str, tuple] = {
    "accounts/fireworks/models/ember-1": (("3", "0.30", None, "15"), None),
    "accounts/fireworks/models/muse-spark-open": (("1.25", "0.15", None, "4.25"), None),
    "accounts/fireworks/models/inkling-2-small": (("0.30", "0.03", None, "1"), None),
    "accounts/fireworks/models/inkling-2-mini": (("0.15", "0.015", None, "0.50"), None),
    "accounts/fireworks/models/kimi-k3p1-pro": (("2", "0.20", None, "10"), None),
    "accounts/fireworks/models/kimi-k3": (("3", "0.30", None, "15"), None),
    "accounts/fireworks/models/deepseek-v4p1-flash": (("0.30", "0.006", None, "1.20"), None),
    "accounts/fireworks/models/deepseek-v4p1-flash-1017": (("0.30", "0.006", None, "1.20"), None),
    "accounts/fireworks/models/glm-5p3-flash": (("0.15", "0.03", None, "0.50"), None),
    "accounts/fireworks/models/ultramarine-1-flash-us": (("0.15", "0.03", None, "0.50"), None),
    "accounts/fireworks/models/glm-5p3": (("1.40", "0.26", None, "4.40"), None),
    "accounts/fireworks/models/hy4-flash": (("0.07", "0.003", None, "0.281"), None),
    "accounts/fireworks/models/qwen4-max": (("1.50", "0.075", None, "4.50"), None),
    "accounts/fireworks/models/qwen3p8-max": (("2", "0.25", None, "6"), None),
    "accounts/fireworks/models/minimax-m3": (("0.30", "0.06", None, "1.20"), None),
    "accounts/fireworks/models/nemotron-lightning-3p5-30b-a3b": (("0.05", "0.01", None, "0.20"), None),
    "accounts/fireworks/models/nemotron-3-ultra-nvfp4": (("0.60", "0.12", None, "2.40"), None),
    "accounts/fireworks/models/muse-glimmer-30b": (("0.35", "0.04", None, "1.50"), None),
    "accounts/fireworks/routers/kimi-k3-fast": (("4.50", "0.45", None, "22.50"), None),
    "accounts/fireworks/routers/glm-5p3-fast": (("2.10", "0.39", None, "6.60"), None),
    "accounts/fireworks/routers/deepseek-v4p1-flash-1017-ultrafast": (("1.20", "0.024", None, "4.80"), None),
    "accounts/fireworks/routers/kimi-k3p1-pro-ultrafast": (("5", "0.50", None, "25"), None),
    "accounts/fireworks/routers/deepseek-v4p1-flash-1017-flex": (("0.15", "0.003", None, "0.60"), None),
    "accounts/fireworks/routers/glm-5p3-flex": (("0.70", "0.13", None, "2.20"), None),
    "accounts/fireworks/routers/glm-5p3-flash-flex": (("0.075", "0.015", None, "0.25"), None),
}

# Abliteration (docs.abliteration.ai/pricing): cache creation bills as input.
DEFAULT_ABLITERATION_PRICING: dict[str, tuple] = {
    "abliterated-model": (("1", "0.10", None, "3"), None),
    "abliterated-model-large-flash": (("1", "0.10", None, "2"), None),
    "abliterated-model-large-v2": (("3", "0.30", None, "5"), None),
    "abliterated-model-large": (("3", "0.30", None, "5"), None),
}

# Ollama Cloud (ollama.com/pricing), billed from plan or bought credits.
# Names as Ollama lists them; a tagged id (gemma4:31b) falls back to its name.
DEFAULT_OLLAMA_PRICING: dict[str, tuple] = {
    "beam": (("0.125", "0.015", None, "0.40"), None),
    "deepseek-v4.1-flash": (("0.30", "0.006", None, "1.20"), None),
    "deepseek-v4-pro": (("1.32", "0.044", None, "3.96"), None),
    "ergo": (("1.10", "0.033", None, "3.30"), None),
    "gemma4": (("0.14", "0.05", None, "0.40"), None),
    "glm-5.4": (("1.40", "0.26", None, "4.40"), None),
    "glm-5.3": (("1.40", "0.26", None, "4.40"), None),
    "glm-5.3-flash": (("0.15", "0.03", None, "0.50"), None),
    "glm-5.2": (("1.40", "0.26", None, "4.40"), None),
    "gpt-oss:120b": (("0.15", "0.014", None, "0.60"), None),
    "gpt-oss:20b": (("0.07", "0.035", None, "0.30"), None),
    "hy4": (("0.834", "0.042", None, "2.501"), None),
    "inkling-2-small": (("0.30", "0.03", None, "1"), None),
    "kimi-k3.1-pro": (("2", "0.20", None, "10"), None),
    "kimi-k3": (("3", "0.30", None, "15"), None),
    "kimi-k2.7-code": (("0.95", "0.19", None, "4"), None),
    "kimi-k2.6": (("0.95", "0.16", None, "4"), None),
    "mimo-v2.6-flash": (("0.14", "0.0028", None, "0.28"), None),
    "mimo-v2.6-pro": (("0.435", "0.0036", None, "0.87"), None),
    "minimax-m3.1-flash": (("0.15", "0.015", None, "0.60"), None),
    "minimax-m3": (("0.60", "0.12", None, "2.40"), None),
    "mistral-large-4": (("0.70", "0.07", None, "2.10"), None),
    "muse-spark-open": (("1.25", "0.15", None, "4.25"), None),
    "nemotron-3-super": (("0.015", "0.015", None, "0.60"), None),
    "nemotron-3-ultra": (("0.10", "0.10", None, "3"), None),
}

# Cursor's own model (Grok Build models and pricing page). Auto publishes no
# rate: it bills as whichever model serves it.
DEFAULT_CURSOR_PRICING: dict[str, tuple] = {
    "composer-2.5": (("0.50", "0.20", None, "2.50"), None),
}

# A tier's min_prompt_tokens is inclusive: "over 272K" (OpenAI) and "over
# 100,000 tokens" (Anthropic) start one token past the limit; xAI's tier
# applies from 200K itself.
_LONG_CONTEXT_THRESHOLD = 272_001
_LONG_THRESHOLDS = {GROK_PROVIDER: 200_000, CLAUDE_PROVIDER: 100_001, ANTHROPIC_PROVIDER: 100_001, "gemini": 200_001}


def _usd_per_million(value: str) -> int:
    return int((Decimal(value) * Decimal("1000000")).quantize(Decimal("1")))


def _tier(threshold: int, rates: tuple) -> dict:
    inp, cached, write, out = rates
    return {
        "min_prompt_tokens": threshold,
        "input_rate": _usd_per_million(inp),
        "cached_rate": _usd_per_million(cached) if cached else None,
        "cache_write_rate": _usd_per_million(write) if write else None,
        "output_rate": _usd_per_million(out),
    }


_DEFAULT_PRICING = (
    (CHATGPT_PROVIDER, DEFAULT_CHATGPT_PRICING),
    (GROK_PROVIDER, DEFAULT_GROK_PRICING),
    (ZAI_PROVIDER, DEFAULT_ZAI_PRICING),
    (DEVIN_PROVIDER, DEFAULT_DEVIN_PRICING),
    (KIMI_PROVIDER, DEFAULT_KIMI_PRICING),
    (MIMO_PROVIDER, DEFAULT_MIMO_PRICING),
    (CLAUDE_PROVIDER, DEFAULT_CLAUDE_PRICING),
    (ANTHROPIC_PROVIDER, DEFAULT_ANTHROPIC_PRICING),
    ("gemini", DEFAULT_GEMINI_PRICING),
    ("moonshot", DEFAULT_MOONSHOT_PRICING),
    ("deepseek", DEFAULT_DEEPSEEK_PRICING),
    ("mistral", DEFAULT_MISTRAL_PRICING),
    ("minimax", DEFAULT_MINIMAX_PRICING),
    ("groq", DEFAULT_GROQ_PRICING),
    ("cerebras", DEFAULT_CEREBRAS_PRICING),
    ("together", DEFAULT_TOGETHER_PRICING),
    ("fireworks", DEFAULT_FIREWORKS_PRICING),
    ("abliteration", DEFAULT_ABLITERATION_PRICING),
    ("ollama", DEFAULT_OLLAMA_PRICING),
    (CURSOR_PROVIDER, DEFAULT_CURSOR_PRICING),
)


def _default_entry(provider: str, entry: tuple) -> tuple[tuple, list[dict] | None]:
    """A built-in entry as (base rates, tiers). An entry is (base, long), or
    (base, long, threshold) for a model whose tier starts elsewhere than its
    provider's."""
    base, long_rates, *threshold = entry
    start = threshold[0] if threshold else _LONG_THRESHOLDS.get(provider, _LONG_CONTEXT_THRESHOLD)
    return base, [_tier(start, long_rates)] if long_rates else None


def default_tiers(provider: str, model: str) -> list[dict] | None:
    """The built-in long-context tiers for a model, None when it has none."""
    entry = dict(_DEFAULT_PRICING).get(provider, {}).get(model)
    return _default_entry(provider, entry)[1] if entry else None


def _default_row_matches(existing, *, inp: str, cached: str | None, write: str | None, out: str, tiers: list[dict] | None) -> bool:
    """Full-tuple comparison of a seeded row against the current defaults.

    Comparing only input+output let changes to cached, cache-write, or
    long-context tier rates persist stale values on origin='default' rows.
    """
    want = {
        "input_micros_per_million": _usd_per_million(inp),
        "cached_input_micros_per_million": _usd_per_million(cached) if cached else 0,
        "cache_write_micros_per_million": _usd_per_million(write) if write else 0,
        "output_micros_per_million": _usd_per_million(out),
        "cached_input_known": 1 if cached is not None else 0,
        "cache_write_known": 1 if write is not None else 0,
    }
    # Long-context rates are compared through tiers_json only: the seeding
    # call passes tiers alone, so the legacy long_* columns persist as NULL
    # and comparing them made every boot re-save (and reprice) these rows.
    try:
        want["tiers_json"] = db.price_tiers_json(tiers)
    except (TypeError, ValueError):
        want["tiers_json"] = "[]"
    for column, expected in want.items():
        try:
            have = existing[column]
        except (KeyError, IndexError):
            return False
        if have != expected:
            return False
    return True


def ensure_default_prices() -> list[str]:
    """Seed missing built-in prices and refresh stale seeded rows.

    Never touches manual rows: a manual edit must win over a changed built-in
    default. A row the OpenRouter sync wrote for a provider other than
    OpenRouter yields to a built-in default: it holds one OpenRouter
    endpoint's price, not the vendor's list price.
    """
    seeded = []
    for provider, defaults in _DEFAULT_PRICING:
        for model, entry in defaults.items():
            base, tiers = _default_entry(provider, entry)
            inp, cached, write, out = base
            existing = db.fetchone(
                "SELECT * FROM model_prices WHERE provider=? AND model=?",
                (provider, model),
            )
            # An auto-priced row was only a stand-in until a built-in default existed.
            if existing and existing["origin"] not in ("default", AUTO_ORIGIN, "openrouter"):
                continue
            # A matching auto row is still re-saved, so it becomes the default
            # and auto_price can no longer replace it.
            if existing and existing["origin"] == "default" and _default_row_matches(
                existing, inp=inp, cached=cached, write=write, out=out, tiers=tiers
            ):
                continue
            db.save_model_price(
                provider,
                model,
                _usd_per_million(inp),
                _usd_per_million(cached) if cached else None,
                _usd_per_million(out),
                None,
                cache_write_rate=_usd_per_million(write) if write else None,
                tiers=tiers,
                origin="default",
            )
            seeded.append(f"{provider}/{model}")
        # A model that left the defaults keeps pricing its history as an auto
        # row: it follows its reference from now on and is no longer one.
        stale = [row["model"] for row in db.fetchall(
            "SELECT model FROM model_prices WHERE provider=? AND origin='default'", (provider,)) if row["model"] not in defaults]
        for model in stale:
            db.execute("UPDATE model_prices SET origin=? WHERE provider=? AND model=? AND origin='default'",
                       (AUTO_ORIGIN, provider, model))
    # The OpenRouter sync once filed OpenAI's rates under the local
    # OpenAI-compatible type, which is free: they priced local servers.
    for row in db.fetchall("SELECT model FROM model_prices WHERE provider='openai' AND origin='openrouter'"):
        db.delete_model_price("openai", row["model"])
    return seeded


def _token_rate(value) -> int | None:
    if value is None:
        return None
    try:
        rate = Decimal(str(value))
        stored = int((rate * Decimal("1000000000000")).quantize(Decimal("1")))
    except (ArithmeticError, ValueError):
        return None
    if not rate.is_finite() or rate < 0 or stored > db.SQLITE_INT_MAX:
        return None
    # OpenRouter publishes USD per token. Fuse stores microdollars per million tokens.
    return stored


def _long_context_tiers(pricing: dict) -> list[dict]:
    """Every min_prompt_tokens override becomes an inclusive long-context tier."""
    tiers = []
    for override in pricing.get("overrides") or []:
        if not isinstance(override, dict) or not isinstance(override.get("min_prompt_tokens"), int):
            continue
        condition_keys = {key for key in override if key.endswith("_tokens")}
        if condition_keys != {"min_prompt_tokens"}:
            continue
        tiers.append(
            {
                "min_prompt_tokens": override["min_prompt_tokens"],
                "input_rate": _token_rate(override.get("prompt")),
                "cached_rate": _token_rate(override.get("input_cache_read")),
                "cache_write_rate": _token_rate(override.get("input_cache_write")),
                "output_rate": _token_rate(override.get("completion")),
            }
        )
    tiers.sort(key=lambda t: t["min_prompt_tokens"])
    return tiers


async def sync_openrouter_prices(catalog: dict | None = None) -> dict:
    """Import OpenRouter's rates. With catalog (openrouter.cached_catalog()),
    read them from it instead of fetching each author's list, and update only
    the rows that price OpenRouter's own usage."""
    from .sources import chatgpt, chatgpt_catalog, zai

    def listed(seeded, cache) -> set[str]:
        return set(seeded) | set(cache[1] if cache else [])

    author_providers = (
        ("x-ai", "grok", None),
        ("openai", CHATGPT_PROVIDER, listed(chatgpt.CHATGPT_MODELS, chatgpt_catalog._models_cache)),
        ("z-ai", "zai", listed(zai.ZAI_MODELS, zai._models_cache)),
    )
    catalogs = []
    if catalog is not None:
        records = list((catalog.get("by_id") or {}).values())
        for author, provider, allow in author_providers:
            catalogs.append((author, provider, allow, [r for r in records if str(r.get("id") or "").startswith(author + "/")]))
        author_providers = ()
    async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
        for author, provider, allow in author_providers:
            response = await client.get(OPENROUTER_MODELS_URL, params={"model_authors": author})
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
                raise ValueError(f"invalid OpenRouter catalog for {author}")
            catalogs.append((author, provider, allow, payload["data"]))

    builtin = dict(_DEFAULT_PRICING)
    staged: dict[tuple[str, str], dict] = {}
    for author, provider, allow, items in catalogs:
        for item in items:
            if not isinstance(item, dict):
                continue
            model_id = str(item.get("id") or "")
            if not model_id.startswith(author + "/"):
                continue
            pricing = item.get("pricing") if isinstance(item.get("pricing"), dict) else {}
            input_rate = _token_rate(pricing.get("prompt"))
            output_rate = _token_rate(pricing.get("completion"))
            if input_rate is None or output_rate is None:
                continue
            model = model_id.split("/", 1)[1]
            if ":" in model and not model.endswith(":free"):
                continue
            pool_model = model[: -len(":free")] if model.endswith(":free") else model
            values = {
                "input_rate": input_rate,
                "cached_rate": _token_rate(pricing.get("input_cache_read")),
                "output_rate": output_rate,
                "reasoning_rate": _token_rate(pricing.get("internal_reasoning")),
                "cache_write_rate": _token_rate(pricing.get("input_cache_write")),
                "tiers": _long_context_tiers(pricing),
                "openrouter_id": model_id,
            }
            # The scheduled import (catalog given) keeps OpenRouter's own rows
            # live only: OpenRouter's price for a model can sit far below the
            # vendor's list price a pool row stands for. For the same reason a
            # pool model with a built-in price keeps it, and a pool prices only
            # the models it lists.
            if (not model.endswith(":free") and catalog is None and (allow is None or pool_model in allow)
                    and pool_model not in builtin.get(provider, {})):
                staged[(provider, pool_model)] = values
            staged[(OPENROUTER_PROVIDER, model_id)] = values
    return await _sync_prices(OPENROUTER_PROVIDER, staged)


def _routerplus_rates(skus) -> dict | None:
    if not isinstance(skus, dict):
        return None
    rates = {}
    for sku, field in (("prompt", "input_rate"), ("completion", "output_rate"), ("cached_prompt", "cached_rate"),
                       ("cache_write", "cache_write_rate"), ("internal_reasoning", "reasoning_rate")):
        rates[field] = _nanogpt_rate(skus.get(sku), 1_000_000)
        if skus.get(sku) is not None and rates[field] is None:
            return None
    return rates


def _routerplus_card(lines) -> list[dict]:
    if not isinstance(lines, list) or len(lines) > 128:
        return []
    card = []
    for line in lines:
        if not isinstance(line, dict) or line.get("unit") not in ("image", "megapixel", "request", "second"):
            continue
        cost, billable, variant = line.get("cost_usd"), line.get("billable"), line.get("variant", "")
        if not (isinstance(cost, str) and re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,12})?", cost)
                and isinstance(billable, str) and len(billable) <= 64 and billable.strip() and billable.isprintable()
                and isinstance(variant, str) and len(variant) <= 256 and variant.isprintable()):
            continue
        card.append({key: line[key] for key in ("unit", "cost_usd", "billable", "variant") if key in line})
    return card


async def sync_routerplus_prices() -> dict:
    """Import live primary prices, independent of any key's available models."""
    from .sources.openai_compat import catalog_json

    async with asyncio.timeout(20), httpx.AsyncClient(timeout=20) as client, client.stream(
        "GET", ROUTERPLUS_MODELS_URL
    ) as response:
        response.raise_for_status()
        payload = await catalog_json(response)
    if not isinstance(payload, dict) or payload.get("error") or not isinstance(payload.get("models"), list):
        raise ValueError("invalid RouterPlus catalog")
    staged, cards = {}, {}
    for item in payload["models"]:
        if not isinstance(item, dict) or item.get("enabled") is False:
            continue
        model = item.get("id")
        if not isinstance(model, str) or not 0 < len(model) <= 512 or not model.strip() or not model.isprintable():
            continue
        # reported_cost listings quote ledger units ($0/$1), not token prices.
        if item.get("billing") == "reported_cost":
            if card := _routerplus_card(item.get("price_card")):
                cards[model] = card
            continue
        price = item.get("pricing_usd_per_million")
        values = _routerplus_rates(price)
        if not values or values["input_rate"] is None or values["output_rate"] is None:
            continue
        tiers = []
        overrides = price.get("tiers") or price.get("overrides") or []
        if not isinstance(overrides, list):
            continue
        for tier in overrides:
            threshold = tier.get("min_prompt_tokens") if isinstance(tier, dict) else None
            if type(threshold) is not int or not 0 < threshold <= db.SQLITE_INT_MAX:
                continue
            if any(k.endswith("_tokens") and k != "min_prompt_tokens" for k in tier):
                continue
            rates = _routerplus_rates(tier.get("pricing_usd_per_million", tier))
            if rates and any(rate is not None for rate in rates.values()):
                tiers.append({"min_prompt_tokens": threshold, **rates})
        values["tiers"] = sorted(tiers, key=lambda t: t["min_prompt_tokens"])
        staged[(ROUTERPLUS_PROVIDER, model)] = values
    if not staged and not cards:
        raise ValueError("RouterPlus catalog has no prices")
    result = await _sync_prices(ROUTERPLUS_PROVIDER, staged)
    if cards:
        await asyncio.to_thread(
            db.execute, "INSERT INTO schema_meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (ROUTERPLUS_PRICE_CARDS, json.dumps({"synced_at": db.now(), "models": cards})),
        )
    return result


async def _sync_prices(origin: str, staged: dict[tuple[str, str], dict]) -> dict:
    def store() -> set[str]:
        manual_ids: set[str] = set()
        existing = {
            (row["provider"], row["model"]): row
            for row in db.fetchall(
                f"SELECT * FROM model_prices WHERE provider IN ({','.join('?' * len({p for p, _ in staged}))})",
                tuple({p for p, _ in staged}),
            )
        } if staged else {}
        unchanged = []
        # One transaction per model: a save reprices the history its snapshot
        # sees, so the snapshot must start after its own price-row lock.
        for (provider, model), values in staged.items():
            row = existing.get((provider, model))
            if row is not None and row["origin"] == "manual":
                # The upsert's manual guard skips this row (and its history is
                # already priced at it); do not count it as synced.
                if provider == origin:
                    manual_ids.add(model)
                continue
            if (row is not None and row["origin"] == origin and row["openrouter_id"] == values.get("openrouter_id")
                    and _same_price(row, values)):
                # A resave would only move synced_at: no reprice needed.
                unchanged.append((provider, model))
                continue
            db.save_model_price(provider, model, origin=origin, **values)
        ts = db.now()
        for provider in {p for p, _ in unchanged}:
            models = [m for p, m in unchanged if p == provider]
            db.execute(
                f"""UPDATE model_prices SET synced_at=?
                    WHERE origin=? AND provider=? AND model IN ({','.join('?' * len(models))})""",
                (ts, origin, provider, *models),
            )
        return manual_ids

    # Every save reprices that model's history: run it off the event loop.
    manual_ids = await asyncio.to_thread(store)
    models = sorted(model for provider, model in staged if provider == origin and model not in manual_ids)
    return {"count": len(models), "models": models}


# --- Auto pricing -----------------------------------------------------------
#
# Usage is priced by an exact (provider, model) row. A new pool model
# (gpt-6.1-sol, claude-sonnet-5-5) or a Devin wire SKU (gpt-5-6-sol-low) has no
# row, so its usage records as unpriced. auto_price() writes an exact row for
# each such model, copied from the closest priced reference, and
# save_model_price then reprices that model's history. Manual, built-in and
# catalog-synced rows are never overwritten; auto rows follow their
# reference and yield to a built-in default or a sync.

AUTO_ORIGIN = "auto"
AUTO_PRICE_INTERVAL = 1800.0
ROUTERPLUS_PRICE_INTERVAL = 24 * 3600
# Every provider that bills (a pool, an API key, OpenRouter) prices its models
# automatically: pools their listed models, the others what they served.
_AUTO_PROVIDERS = tuple(s.id for s in registry.specs() if s.pool or s.group != "local" or s.billing)
# Effort, speed and region tails appended to one priced model id. They are a
# service tier on ChatGPT/Devin/Cursor ids only (gpt-5.6-sol-fast, gpt-5-6-sol-low,
# claude-opus-5-thinking-high);
# elsewhere such suffixes are distinct models (grok-4-fast) and must not be
# priced from the base id.
_SKU_TAILS = frozenset(
    {"none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra", "thinking", "priority", "fast", "usa"}
)
_TIER_TAIL_PROVIDERS = frozenset({CHATGPT_PROVIDER, DEVIN_PROVIDER, CURSOR_PROVIDER})
_PRICE_COLUMNS = (
    "input_micros_per_million", "cached_input_micros_per_million", "cache_write_micros_per_million",
    "output_micros_per_million", "reasoning_micros_per_million", "cached_input_known",
    "cache_write_known", "reasoning_known", "long_context_threshold", "long_input_micros_per_million",
    "long_cached_input_micros_per_million", "long_output_micros_per_million", "long_cached_input_known",
    "tiers_json",
)
_auto_last_run = 0.0
# When the OpenRouter catalog whose rates were last imported was fetched.
_synced_catalog_at = 0.0
_routerplus_synced_at = 0.0


def price_key(model: str) -> str:
    """One spelling per model: no provider/author prefix, no :free, dots as
    dashes (Devin's gpt-5-6-sol is ChatGPT's gpt-5.6-sol)."""
    raw = (model or "").strip().lower()
    mid = raw.rsplit("/", 1)[-1]
    if mid.endswith(":free"):
        mid = mid[: -len(":free")]
    if raw.startswith("accounts/"):
        # Fireworks writes a version's dot as "p" (kimi-k3p1-pro).
        mid = re.sub(r"(?<=\d)p(?=\d)", "-", mid)
    return mid.replace(".", "-")


def price_keys(model: str, *, tiered: bool = True) -> list[str]:
    """The model's key, then without a variant suffix (Cursor's :max, :fast,
    @1m; Ollama's :120b tag), then with SKU tails stripped one by one.

    `tiered=False` keeps the tails: on those providers they name distinct
    models."""
    key = price_key(model)
    keys = [key]
    base = re.split(r"[:@]", key, maxsplit=1)[0]
    if base and base != key:
        keys.append(base)
    if not tiered:
        return keys
    parts = base.split("-")
    while len(parts) > 1 and parts[-1] in _SKU_TAILS:
        parts.pop()
        keys.append("-".join(parts))
    return keys


def _row_values(row) -> dict:
    """save_model_price kwargs that reproduce a stored price row."""
    try:
        tiers = json.loads(row["tiers_json"] or "[]")
    except (TypeError, ValueError):
        tiers = []
    return {
        "input_rate": int(row["input_micros_per_million"] or 0),
        "cached_rate": int(row["cached_input_micros_per_million"] or 0) if row["cached_input_known"] else None,
        "output_rate": int(row["output_micros_per_million"] or 0),
        "reasoning_rate": int(row["reasoning_micros_per_million"] or 0) if row["reasoning_known"] else None,
        "cache_write_rate": int(row["cache_write_micros_per_million"] or 0) if row["cache_write_known"] else None,
        "tiers": tiers if isinstance(tiers, list) else [],
        "long_context_threshold": row["long_context_threshold"],
        "long_input_rate": row["long_input_micros_per_million"],
        "long_cached_rate": row["long_cached_input_micros_per_million"] if row["long_cached_input_known"] else None,
        "long_output_rate": row["long_output_micros_per_million"],
        "openrouter_id": row["openrouter_id"],
    }


def _catalog_values(rec: dict) -> dict | None:
    pricing = rec.get("pricing") if isinstance(rec.get("pricing"), dict) else {}
    input_rate = _token_rate(pricing.get("prompt"))
    output_rate = _token_rate(pricing.get("completion"))
    if input_rate is None or output_rate is None or (input_rate == 0 and output_rate == 0):
        return None
    mid = str(rec.get("id") or "")
    return {
        "input_rate": input_rate,
        "cached_rate": _token_rate(pricing.get("input_cache_read")),
        "output_rate": output_rate,
        "reasoning_rate": _token_rate(pricing.get("internal_reasoning")),
        # Gemini's input_cache_write is five minutes of cache storage, not a
        # write fee: its caching is implicit and bills no writes.
        "cache_write_rate": None if mid.startswith("google/") else _token_rate(pricing.get("input_cache_write")),
        "tiers": _long_context_tiers(pricing),
        "openrouter_id": mid,
    }


def _reference_index(rows, catalog: dict | None) -> dict[str, list[tuple[int, str, dict]]]:
    """price key -> [(rank, provider, values)]. Lower rank wins: a pool row
    (built-in or manual) beats an OpenRouter reference row, which beats a
    live OpenRouter catalog record. Auto rows are never a reference."""
    index: dict[str, list[tuple[int, str, dict]]] = {}
    for row in rows:
        if row["origin"] == AUTO_ORIGIN or row["provider"] == ROUTERPLUS_PROVIDER:
            continue
        values = _row_values(row)
        if values["input_rate"] == 0 and values["output_rate"] == 0:
            continue
        rank = 1 if row["provider"] == "openrouter" else 0
        index.setdefault(price_key(row["model"]), []).append((rank, row["provider"], values))
    for mid, rec in ((catalog or {}).get("by_id") or {}).items():
        if not isinstance(rec, dict) or rec.get("free") or ":" in mid.split("/", 1)[-1]:
            continue
        values = _catalog_values(rec)
        if values:
            index.setdefault(price_key(mid), []).append((2, "openrouter", values))
    for refs in index.values():
        refs.sort(key=lambda ref: ref[0])
    return index


def _nanogpt_rate(value, per_tokens: int) -> int | None:
    """USD per `per_tokens` tokens as microdollars per million."""
    if value is None or isinstance(value, bool):
        return None
    try:
        rate = Decimal(str(value)) * Decimal(1_000_000_000_000) / Decimal(per_tokens)
        stored = int(rate.quantize(Decimal("1")))
    except (ArithmeticError, ValueError):
        return None
    if rate < 0 or stored > db.SQLITE_INT_MAX:
        return None
    return stored


def _nanogpt_values(model: str) -> dict | None:
    """NanoGPT's own list price for one of its ids: prompt/completion per
    million tokens, cache read/write per thousand. A long-context tier bills
    the whole request once the prompt is above its threshold."""
    from .sources import nanogpt

    rec = nanogpt.catalog_record(model) or {}
    pricing = rec.get("pricing") or {}
    input_rate = _nanogpt_rate(pricing.get("prompt"), 1_000_000)
    output_rate = _nanogpt_rate(pricing.get("completion"), 1_000_000)
    if input_rate is None or output_rate is None or (input_rate == 0 and output_rate == 0):
        return None
    # Fuse's cache helper asks paid Claude for one-hour writes (2x input),
    # which the catalog lists beside its 5-minute rate.
    hour = "1h" if nanogpt.auto_caches(nanogpt.upstream_id(model), rec) else ""

    def write(suffix: str, inp: int | None) -> int | None:
        rate = _nanogpt_rate(pricing.get(f"cacheWriteInputPer1kTokens{hour}{suffix}"), 1000)
        return inp * 2 if rate is None and hour and inp is not None else rate

    tiers = []
    for threshold_key, suffix in (("highContextThresholdTokens", "Above200k"),
                                  ("firstContextThresholdTokens", "AboveFirstThreshold")):
        threshold = pricing.get(threshold_key)
        tier_input = _nanogpt_rate(pricing.get(f"inputPer1kTokens{suffix}"), 1000)
        if not isinstance(threshold, int) or isinstance(threshold, bool) or threshold < 0 or tier_input is None:
            continue
        tiers.append({
            "min_prompt_tokens": threshold + 1,
            "input_rate": tier_input,
            "cached_rate": _nanogpt_rate(pricing.get(f"cacheReadInputPer1kTokens{suffix}"), 1000),
            "cache_write_rate": write(suffix, tier_input),
            "output_rate": _nanogpt_rate(pricing.get(f"outputPer1kTokens{suffix}"), 1000),
        })
    tiers.sort(key=lambda t: t["min_prompt_tokens"])
    return {
        "input_rate": input_rate,
        "cached_rate": _nanogpt_rate(pricing.get("cacheReadInputPer1kTokens"), 1000),
        "output_rate": output_rate,
        "reasoning_rate": None,
        "cache_write_rate": write("", input_rate),
        "tiers": tiers,
        "openrouter_id": None,
    }


def _refuseless_values(model: str) -> dict | None:
    """Refuseless's own rate for one of its ids, in USD per million tokens.
    `long_context` applies to the whole request once the prompt is above its
    threshold, so it is a tier starting one token past it."""
    from .sources import refuseless

    pricing = (refuseless.catalog_record(model) or {}).get("pricing") or {}
    input_rate = _nanogpt_rate(pricing.get("input_per_m"), 1_000_000)
    output_rate = _nanogpt_rate(pricing.get("output_per_m"), 1_000_000)
    if input_rate is None or output_rate is None or (input_rate == 0 and output_rate == 0):
        return None
    tiers = []
    long = pricing.get("long_context") if isinstance(pricing.get("long_context"), dict) else {}
    threshold = long.get("threshold")
    if isinstance(threshold, int) and not isinstance(threshold, bool) and threshold >= 0:
        tiers.append({
            "min_prompt_tokens": threshold + 1,
            "input_rate": _nanogpt_rate(long.get("input_per_m"), 1_000_000),
            "cached_rate": _nanogpt_rate(long.get("cached_input_per_m"), 1_000_000),
            "cache_write_rate": None,
            "output_rate": _nanogpt_rate(long.get("output_per_m"), 1_000_000),
        })
    return {
        "input_rate": input_rate,
        "cached_rate": _nanogpt_rate(pricing.get("cached_input_per_m"), 1_000_000),
        "output_rate": output_rate,
        "reasoning_rate": None,
        "cache_write_rate": None,
        "tiers": tiers,
        "openrouter_id": None,
    }


def _lyber_values(model: str) -> dict | None:
    """Lyber's own rate for one of its ids, from its public catalog."""
    from .sources import lyber

    rates = lyber.price(model)
    if not rates or rates["input"] is None or rates["output"] is None:
        return None
    return {"input_rate": rates["input"], "cached_rate": rates["cached_input"], "output_rate": rates["output"],
            "reasoning_rate": None, "cache_write_rate": None, "tiers": [], "openrouter_id": None}


# opencode.ai/inference/go/v1/models: off-peak input, cache read and output
# in microdollars per million. Auto prices yield to the request's list_cost.
_GO_RATES = {
    "deepseek-v4.1-flash": (150_000, 3_000, 600_000),
    "deepseek-v4.1-flash-fast": (300_000, 6_000, 1_200_000),
    "deepseek-v4-pro": (660_000, 22_000, 1_980_000),
}


def go_multiplier(model: str, at: str) -> int:
    if model not in _GO_RATES or not at:
        return 1
    when = datetime.fromisoformat(at.replace("Z", "+00:00"))
    return 2 if when.weekday() < 5 and (1 <= when.hour < 4 or 6 <= when.hour < 10) else 1


def _openrouter_values(catalog: dict | None, model: str) -> dict | None:
    """OpenRouter's own rate for one of its ids; a free id costs $0."""
    rec = ((catalog or {}).get("by_id") or {}).get(model)
    if not isinstance(rec, dict):
        return None
    pricing = rec.get("pricing") if isinstance(rec.get("pricing"), dict) else {}
    input_rate, output_rate = _token_rate(pricing.get("prompt")), _token_rate(pricing.get("completion"))
    if input_rate is None or output_rate is None:
        return None
    return {
        "input_rate": input_rate,
        "cached_rate": _token_rate(pricing.get("input_cache_read")),
        "output_rate": output_rate,
        "reasoning_rate": _token_rate(pricing.get("internal_reasoning")),
        "cache_write_rate": _token_rate(pricing.get("input_cache_write")),
        "tiers": _long_context_tiers(pricing),
        "openrouter_id": model,
    }


_FAST_TAILS = frozenset({"fast", "priority"})
_RATE_KEYS = ("input_rate", "cached_rate", "output_rate", "reasoning_rate", "cache_write_rate",
              "long_input_rate", "long_cached_rate", "long_output_rate")


def _doubled(values: dict) -> dict:
    """Fast mode (OpenAI, Anthropic, Devin) bills twice the standard rate."""
    def twice(rate):
        return None if rate is None else rate * 2

    return {
        **values,
        **{key: twice(values[key]) for key in _RATE_KEYS if key in values},
        "tiers": [{**tier, **{key: twice(tier.get(key)) for key in _RATE_KEYS if key in tier}}
                  for tier in values.get("tiers") or []],
    }


def _with_hour_write(values: dict, catalog: dict | None) -> dict:
    """Claude requests 1h writes. Other providers' rows often quote 5m."""
    rec = ((catalog or {}).get("by_id") or {}).get(values.get("openrouter_id") or "") or {}
    pricing = rec.get("pricing") if isinstance(rec.get("pricing"), dict) else {}
    hour = _token_rate(pricing.get("input_cache_write_1h"))
    if hour is None:
        hour = 2 * values["input_rate"]
    tiers = [{**t, "cache_write_rate": 2 * t["input_rate"] if t.get("input_rate") is not None else hour}
             for t in values.get("tiers") or []]
    return {**values, "cache_write_rate": hour, "tiers": tiers}


def _pick_reference(index: dict, provider: str, model: str, catalog: dict | None = None) -> dict | None:
    if provider == ROUTERPLUS_PROVIDER:
        # Only exact rows from the daily sync or a manual price apply here.
        return None
    if provider == OPENROUTER_PROVIDER:
        # The exact id's catalog rate is a fallback when no charge arrived.
        # A retired free id has left the catalog but cost nothing.
        values = _openrouter_values(catalog, model)
        if values is None and model.endswith(":free"):
            values = {"input_rate": 0, "cached_rate": None, "output_rate": 0, "reasoning_rate": None,
                      "cache_write_rate": None, "tiers": [], "openrouter_id": model}
        return values
    if provider == NANOGPT_PROVIDER:
        # Its catalog prices every id it serves; a same-named pool price is
        # not NanoGPT's.
        return _nanogpt_values(model)
    if provider == REFUSELESS_PROVIDER:
        # Its own lineup and its own prices: never a same-named pool's.
        return _refuseless_values(model)
    if provider == LYBER_PROVIDER:
        return _lyber_values(model)
    if provider == "opencode_go" and model in _GO_RATES:
        inp, cached, out = _GO_RATES[model]
        return {"input_rate": inp, "cached_rate": cached, "output_rate": out,
                "reasoning_rate": None, "cache_write_rate": None, "tiers": [], "openrouter_id": None}
    full = price_key(model)
    for key in price_keys(model, tiered=provider in _TIER_TAIL_PROVIDERS):
        refs = index.get(key)
        if not refs:
            continue
        # Same provider first (Devin's own gpt-5.6-sol row over ChatGPT's).
        same = [ref for ref in refs if ref[1] == provider]
        _, _, values = (same or refs)[0]
        if provider == CLAUDE_PROVIDER and not same and key.startswith("claude-"):
            values = _with_hour_write(values, catalog)
        # A stripped fast or priority tail is Fast mode on the base model.
        if _FAST_TAILS & set(re.split(r"[-:@]", full[len(key):])):
            values = _doubled(values)
        return values
    return None


def _same_price(row, values: dict) -> bool:
    probe = {column: row[column] for column in _PRICE_COLUMNS}
    return all(probe[column] == expected for column, expected in _expected_columns(values).items())


def _expected_columns(values: dict) -> dict:
    return {
        "input_micros_per_million": values["input_rate"],
        "cached_input_micros_per_million": values["cached_rate"] or 0,
        "cache_write_micros_per_million": values["cache_write_rate"] or 0,
        "output_micros_per_million": values["output_rate"],
        "reasoning_micros_per_million": values["reasoning_rate"] or 0,
        "cached_input_known": 1 if values["cached_rate"] is not None else 0,
        "cache_write_known": 1 if values["cache_write_rate"] is not None else 0,
        "reasoning_known": 1 if values["reasoning_rate"] is not None else 0,
        "long_context_threshold": values.get("long_context_threshold"),
        "long_input_micros_per_million": values.get("long_input_rate"),
        "long_cached_input_micros_per_million": values.get("long_cached_rate"),
        "long_output_micros_per_million": values.get("long_output_rate"),
        "long_cached_input_known": 1 if values.get("long_cached_rate") is not None else 0,
        "tiers_json": db.price_tiers_json(values.get("tiers")),
    }


def _listed_pool_models() -> set[tuple[str, str]]:
    """(provider, recorded model) for every id the pool catalogs list now."""
    from .sources import antigravity, antigravity_catalog, chatgpt, chatgpt_catalog, claude, claude_catalog, cursor, grok, kimi, mimo, zai

    out: set[tuple[str, str]] = set()
    for provider, mod in (
        (CHATGPT_PROVIDER, chatgpt), (GROK_PROVIDER, grok), (ZAI_PROVIDER, zai),
        (KIMI_PROVIDER, kimi), (MIMO_PROVIDER, mimo),
    ):
        cache = chatgpt_catalog._models_cache if mod is chatgpt else mod._models_cache
        out.update((provider, mid) for mid in (cache[1] if cache else []))
    cache = antigravity_catalog._models_cache
    out.update((ANTIGRAVITY_PROVIDER, antigravity.upstream_id(mid)) for mid in (cache[1] if cache else []))
    cache = claude_catalog._models_cache
    # The Claude pool records the upstream slug, not the claude/ Fuse id.
    out.update((CLAUDE_PROVIDER, claude.upstream_id(mid)) for mid in (cache[1] if cache else []))
    from .sources import refuseless

    out.update((REFUSELESS_PROVIDER, mid) for mid in ((refuseless.cached_catalog() or {}).get("by_id") or {}))
    from .sources import lyber

    out.update((LYBER_PROVIDER, mid) for mid in lyber.listed())
    cache = cursor._models_cache
    # The Cursor pool records the routed upstream id (claude-opus-5-5:max).
    out.update((CURSOR_PROVIDER, cursor.upstream_id(mid)) for mid in (cache[1] if cache else []))
    return out


def auto_price(catalog: dict | None = None, *, since_days: int | None = 30) -> list[str]:
    """Price listed or recently used pool models that have no exact row.
    since_days None looks at the whole history."""
    since = "" if since_days is None else (
        datetime.now(timezone.utc) - timedelta(days=since_days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    providers = (*_AUTO_PROVIDERS, *db.USAGE_LANES)
    marks = ",".join("?" * len(providers))
    used = db.fetchall(
        f"""SELECT DISTINCT source_type, model FROM usage_events
            WHERE created_at >= ? AND source_type IN ({marks}) AND pricing_known=0
              AND (reported_cost_micros IS NULL OR credential_id IS NOT NULL) AND model != ''""",
        (since, *providers),
    )
    rows = db.fetchall("SELECT * FROM model_prices")
    existing = {(row["provider"], row["model"]): row for row in rows}
    # Existing auto rows too: a model that is neither listed nor unpriced
    # (a Devin wire SKU once priced) must still follow its reference.
    auto_rows = {key for key, row in existing.items() if row["origin"] == AUTO_ORIGIN}
    targets = {(db.usage_provider(row["source_type"]), row["model"]) for row in used} | _listed_pool_models() | auto_rows
    index = _reference_index(rows, catalog)
    priced = []
    for provider, model in sorted(targets):
        if len(model) > 512:  # model_prices stores exact ids only
            continue
        row = existing.get((provider, model))
        if row is not None and row["origin"] != AUTO_ORIGIN:
            continue
        values = _pick_reference(index, provider, model, catalog)
        if values is None or (row is not None and _same_price(row, values)):
            continue
        db.save_model_price(provider, model, origin=AUTO_ORIGIN, **values)
        priced.append(f"{provider}/{model}")
    if priced:
        logger.info("Auto-priced %d model(s): %s", len(priced), ", ".join(priced))
    return priced


async def auto_price_due() -> None:
    """Import RouterPlus daily and each new copy of the cached OpenRouter
    catalog once. A failed RouterPlus read retries on the next pricing pass."""
    global _auto_last_run, _synced_catalog_at, _routerplus_synced_at
    now = time.time()
    if now - _auto_last_run < AUTO_PRICE_INTERVAL:
        return
    if not _routerplus_synced_at or now - _routerplus_synced_at >= ROUTERPLUS_PRICE_INTERVAL:
        try:
            await sync_routerplus_prices()
        except Exception:
            logger.warning("Could not sync RouterPlus prices", exc_info=True)
        else:
            _routerplus_synced_at = now
    from .sources import openrouter as openrouter_mod

    catalog = openrouter_mod.cached_catalog()
    if catalog is None:
        catalog = await openrouter_mod.fetch_catalog()
    fetched_at = openrouter_mod.cached_at()
    if catalog and catalog.get("by_id") and fetched_at > _synced_catalog_at:
        await sync_openrouter_prices(catalog)
        _synced_catalog_at = fetched_at
    await asyncio.to_thread(_auto_price_pass, catalog)
    await asyncio.to_thread(drop_untrusted_costs)
    _auto_last_run = time.time()


_HISTORY_PRICED = "auto_price_history"


def _auto_price_pass(catalog: dict | None) -> list[str]:
    """auto_price over the recent window; the first pass reads the whole
    history once, so models last used before then are priced too."""
    if db.fetchone("SELECT 1 FROM schema_meta WHERE key=?", (_HISTORY_PRICED,)):
        return auto_price(catalog)
    priced = auto_price(catalog, since_days=None)
    db.execute("INSERT INTO schema_meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
               (_HISTORY_PRICED, db.now()))
    return priced


def drop_untrusted_costs() -> None:
    """Once per provider whose reported cost is not what its usage costs
    (spec.reported_cost False): cost its recorded history at the estimate.
    A model with no price keeps its reported cost."""
    for spec in registry.specs():
        done = f"estimate_costs:{spec.id}"
        if spec.reported_cost or db.fetchone("SELECT 1 FROM schema_meta WHERE key=? AND value LIKE 'v2:%'", (done,)):
            continue
        for row in db.fetchall("SELECT DISTINCT model FROM usage_events WHERE source_type=?", (spec.id,)):
            if db.fetchone("SELECT 1 FROM model_prices WHERE provider=? AND model=?", (spec.id, row["model"])):
                db.drop_reported_costs(spec.id, row["model"])
        db.execute("INSERT INTO schema_meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                   (done, "v2:" + db.now()))
