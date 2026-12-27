"""Keyed providers: one declarative preset per API-key provider.

Adding a typical API-key provider is one KeyedPreset below. Each becomes a
ProviderSpec (builtin.py) served by app.sources.keyed.KeyedSource: users add
their own key on Sources (personal, used only by them), an admin may add site
keys (used by nobody until the admin sets who may use them). Model ids are
"<prefix><upstream id>" and the prefix is a soft claim: an id the user has no
key for falls through to the rest of routing (an OpenRouter "openai/gpt-x").
"""
from __future__ import annotations

import importlib
import re
from dataclasses import dataclass, field
from typing import Callable

# Sent to no keyed provider: Fuse-internal or provider-specific fields that a
# strict OpenAI-compatible API rejects.
STRIP = ("reasoning", "thinking", "include_reasoning", "reasoning_effort", "prompt_cache_key",
         "service_tier", "provider", "transforms", "usage", "chat_template_kwargs")


@dataclass(frozen=True)
class Region:
    id: str
    label: str
    base_url: str


@dataclass(frozen=True)
class KeyMethod:
    id: str
    label: str
    help: str = ""


API_KEY = KeyMethod("api_key", "API key")


@dataclass(frozen=True)
class KeyedPreset:
    id: str  # sources.type and usage provider id
    label: str
    base_url: str = ""  # used when the preset has no regions
    regions: tuple[Region, ...] = ()  # the first is the default
    prefix: str = ""  # public model id prefix; default the id with hyphens, "opencode-zen/"
    protocol: str = "openai_chat"  # or "anthropic_messages"
    auth: str = "bearer"  # "bearer" or "x-api-key"
    headers: tuple[tuple[str, str], ...] = ()
    # Model catalog: a path under the base URL or an absolute URL. It also
    # validates a pasted key.
    catalog: str = "/models"
    id_strip: str = ""  # drop this prefix from catalog ids (Gemini "models/")
    hide: str = ""  # regex of catalog ids that are not chat models
    types: tuple[str, ...] = ()  # catalog "type" values that are chat models; empty: any
    # (model id regex, levels) pairs, first match wins. No match: Fuse sends
    # no reasoning_effort and the picker offers none.
    efforts: tuple[tuple[str, tuple[str, ...]], ...] = ()
    methods: tuple[KeyMethod, ...] = (API_KEY,)
    group: str = "api_key"  # Sources group: api_key, subscription or aggregator
    vendor: str = ""  # shown on this provider's pane: xAI API on x.ai (grok)
    key_url: str = ""  # where a user creates a key
    cache_key: bool = False  # forwards prompt_cache_key (session-scoped)
    max_tokens: int = 8192  # anthropic_messages: default when the client sets none
    strip: tuple[str, ...] = field(default=STRIP)
    validate: Callable | None = None  # async (key) -> error; default: GET the catalog with the key
    # Each key lists models of its own account (fine-tunes, deployments):
    # the catalog is read per user, never shared.
    per_key: bool = False
    # The account balance route (a path under the base URL), read with the
    # key for the chat's usage badge; keyed.parse_balance reads its reply.
    balance: str = ""
    # The plan usage route (an absolute URL), read with the key for the chat's
    # usage badge, the usage walk and the Plans page; keyed.parse_usage reads
    # its reply. Or an async (key) -> (reading or None, error) that reads it.
    usage: str | Callable = ""
    # A header that carries the chat's session id: OpenCode Go rejects a
    # request without one (it routes and caches by it).
    session_header: str = ""
    # Provider orders a user may pick (model_prefs.set_sort), as (sort, model
    # id suffix): a router that picks the upstream host by a suffix.
    sorts: tuple[tuple[str, str], ...] = ()
    # Optional metadata endpoint. Only the main catalog grants access to a model.
    windows: str = ""
    windows_key: str = "Authorization"  # header name, empty for a public list
    documented_windows: dict[str, int] = field(default_factory=dict, hash=False)

    @property
    def public_prefix(self) -> str:
        return self.prefix or self.id.replace("_", "-") + "/"

    def upstream(self, model: str) -> str:
        mid = (model or "").strip()
        return mid[len(self.public_prefix):] if mid.startswith(self.public_prefix) else mid

    def documented_window(self, model: str) -> int | None:
        mid = self.upstream(model).lower()
        if self.id == "openai_api":
            mid = re.sub(r"-\d{4}-\d{2}-\d{2}$", "", mid)
        return self.documented_windows.get(mid)

    def base(self, region: str = "") -> str:
        for r in self.regions:
            if r.id == region:
                return r.base_url
        return self.regions[0].base_url if self.regions else self.base_url

    def efforts_for(self, model: str | None) -> tuple[str, ...]:
        mid = self.upstream(model or "")
        for pattern, levels in self.efforts:
            if re.search(pattern, mid):
                return levels
        return ()


# Neither /models response includes token limits. These are provider-specific:
# OpenAI's API, for example, need not match the Codex or Devin catalog.
# https://developers.openai.com/api/docs/models/<model-id>
_OPENAI_WINDOWS = {
    "gpt-6.3-astra": 1_050_000, "gpt-6.2-astra": 1_050_000, "gpt-6.2-sol": 1_050_000,
    "gpt-6.1-sol": 1_050_000, "gpt-6.1-terra": 1_050_000, "gpt-6-astra": 1_050_000,
    "gpt-6-sol": 1_050_000, "gpt-6-luna": 1_050_000, "gpt-6-cyber": 1_050_000,
    "gpt-5.6-sol": 1_050_000, "gpt-5.6-terra": 1_050_000, "gpt-5.6-luna": 1_050_000,
    "gpt-5.6-cyber": 400_000, "gpt-5.5": 1_050_000, "gpt-5.5-pro": 1_050_000,
    "gpt-5.4": 1_050_000, "gpt-5.4-pro": 1_050_000, "gpt-5.4-mini": 400_000, "gpt-5.4-nano": 400_000,
    "gpt-5.3-codex": 400_000, "gpt-5.2": 400_000, "gpt-5.2-pro": 400_000, "gpt-5.1": 400_000,
    "chat-latest": 400_000, "gpt-4.1": 1_047_576, "gpt-4.1-mini": 1_047_576,
    "gpt-4o": 128_000, "gpt-4o-mini": 128_000, "gpt-oss-120b": 131_072, "gpt-oss-20b": 131_072,
}
# https://platform.minimax.io/docs/api-reference/text-openai-api
_MINIMAX_WINDOWS = {mid: 1_000_000 for mid in (
    "minimax-m4", "minimax-m4-highspeed", "minimax-m3.1-flash", "minimax-m3", "deepseek-flash",
)}

_LOW_HIGH = ("low", "medium", "high")

PRESETS: tuple[KeyedPreset, ...] = (
    KeyedPreset("routerplus", "RouterPlus", base_url="https://api.routerplus.com/v1", group="aggregator",
                catalog="/models?output_modalities=text", per_key=True, session_header="x-session-id",
                windows="https://app.routerplus.com/api/models.json", windows_key="", balance="/usage",
                efforts=((r"^(o\d|gpt-[56]|claude-\w+-5)", _LOW_HIGH),), key_url="https://app.routerplus.com/console/keys"),
    KeyedPreset("opencode_zen", "OpenCode Zen", base_url="https://opencode.ai/inference/openai/v1", group="aggregator",
                types=("chat",), key_url="https://opencode.ai/auth"),
    KeyedPreset("opencode_go", "OpenCode Go", base_url="https://opencode.ai/inference/go/openai/v1",
                catalog="https://opencode.ai/inference/go/v1/models", group="subscription", types=("chat",),
                headers=(("User-Agent", "fuse/1.0"),), session_header="x-opencode-session",
                usage="https://opencode.ai/inference/go/v1/usage", key_url="https://opencode.ai/auth"),
    KeyedPreset("openai_api", "OpenAI API", base_url="https://api.openai.com/v1", prefix="openai/", vendor="chatgpt",
                hide=r"embedding|whisper|tts|dall-e|image|moderation|transcribe|realtime|audio|search|davinci|babbage|sora",
                efforts=((r"^(o\d|gpt-5)", _LOW_HIGH),), cache_key=True, per_key=True,
                documented_windows=_OPENAI_WINDOWS, key_url="https://platform.openai.com/api-keys"),
    KeyedPreset("anthropic", "Anthropic API", base_url="https://api.anthropic.com/v1", vendor="claude",
                protocol="anthropic_messages", auth="x-api-key", headers=(("anthropic-version", "2023-06-01"),),
                key_url="https://console.anthropic.com/settings/keys"),
    KeyedPreset("xai", "xAI API", base_url="https://api.x.ai/v1", hide=r"image|video|embed", vendor="grok",
                key_url="https://console.x.ai"),
    KeyedPreset("gemini", "Gemini API", base_url="https://generativelanguage.googleapis.com/v1beta/openai",
                id_strip="models/", windows="https://generativelanguage.googleapis.com/v1beta/models?pageSize=1000",
                windows_key="x-goog-api-key",
                hide=r"embedding|imagen|veo|aqa|tts|image|nano-banana|genie|gemini-omni|-live|transcribe|native-audio|lyria|decision",
                efforts=((r"^gemini-(2\.5|[3-9])", _LOW_HIGH),), key_url="https://aistudio.google.com/apikey"),
    KeyedPreset("deepseek", "DeepSeek", base_url="https://api.deepseek.com", balance="/user/balance",
                key_url="https://platform.deepseek.com/api_keys"),
    KeyedPreset("minimax", "MiniMax", regions=(
                Region("global", "Global (minimax.io)", "https://api.minimax.io/v1"),
                Region("cn", "Mainland China (minimaxi.com)", "https://api.minimaxi.com/v1"),
                ),
                methods=(KeyMethod("api_key", "Pay-as-you-go API key", "billed per token from your MiniMax balance"),
                         KeyMethod("m_plan", "M Plan key", "the subscription key under Plan Details")),
                documented_windows=_MINIMAX_WINDOWS, key_url="https://platform.minimax.io"),
    KeyedPreset("mistral", "Mistral", base_url="https://api.mistral.ai/v1", hide=r"embed|moderation|ocr|voxtral-mini|transcribe|tts|shieldstral",
                key_url="https://console.mistral.ai/api-keys"),
    KeyedPreset("groq", "Groq", base_url="https://api.groq.com/openai/v1", hide=r"whisper|tts|prompt-guard|llama-guard|playai|orpheus",
                efforts=((r"gpt-oss", _LOW_HIGH),), key_url="https://console.groq.com/keys"),
    KeyedPreset("cerebras", "Cerebras", base_url="https://api.cerebras.ai/v1",
                windows="https://api.cerebras.ai/public/v1/models", windows_key="",
                efforts=((r"gpt-oss", _LOW_HIGH),), key_url="https://cloud.cerebras.ai"),
    KeyedPreset("together", "Together AI", base_url="https://api.together.xyz/v1",
                hide=r"embed|rerank|flux|stable-diffusion|whisper|sonic|guard", per_key=True, key_url="https://api.together.ai/settings/api-keys"),
    KeyedPreset("fireworks", "Fireworks AI", base_url="https://api.fireworks.ai/inference/v1",
                hide=r"embed|flux|whisper|stable-diffusion", per_key=True, key_url="https://fireworks.ai/account/api-keys",
                windows="https://api.fireworks.ai/v1/accounts/fireworks/models?pageSize=200"),
    KeyedPreset("deepinfra", "DeepInfra", base_url="https://api.deepinfra.com/v1/openai",
                hide=r"embed|whisper|flux|stable-diffusion|sdxl|rerank", per_key=True, key_url="https://deepinfra.com/dash/api_keys"),
    KeyedPreset("moonshot", "Moonshot AI", base_url="https://api.moonshot.ai/v1", vendor="kimi", balance="/users/me/balance",
                key_url="https://platform.moonshot.ai/console/api-keys"),
    KeyedPreset("huggingface", "Hugging Face", base_url="https://router.huggingface.co/v1", group="aggregator",
                sorts=(("price", ":cheapest"), ("throughput", ":fastest")),
                key_url="https://huggingface.co/settings/tokens"),
    KeyedPreset("venice", "Venice AI", base_url="https://api.venice.ai/api/v1", hide=r"embed|tts|image|upscale",
                key_url="https://venice.ai/settings/api"),
    KeyedPreset("featherless", "Featherless", base_url="https://api.featherless.ai/v1",
                hide=r"embed|rerank|tts|whisper|guard|classif", per_key=True,
                key_url="https://featherless.ai/account/api-keys"),
    KeyedPreset("abliteration", "Abliteration", base_url="https://api.abliteration.ai/v1",
                key_url="https://abliteration.ai/console"),
    # Monthly plans of usage credit (app/sources/lyber.py). Lyber rejects
    # fields a route does not advertise; none advertises parallel_tool_calls.
    KeyedPreset("lyber", "Lyber", base_url="https://api.lyber.ai/v1", group="subscription",
                strip=(*STRIP, "parallel_tool_calls"), balance="/credits",
                usage=lambda key: importlib.import_module("app.sources.lyber").read_usage(key),
                efforts=((r"^deepseek-", ("none", "low", "high", "xhigh", "max")), (r"^kimi-", ("none", "low", "high", "max")),
                         (r"^qwen", ("none", "low", "high", "xhigh")), (r"^ling-", ("none", "high"))),
                key_url="https://www.lyber.ai/dashboard/keys/"),
)
