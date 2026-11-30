"""Inference servers a user endpoint can be (app/endpoints.py): what the
setup wizard offers. Every kind is reached through the OpenAI Chat
Completions API under its base URL (GET /models, POST /chat/completions);
the kind only shapes the wizard's example address and tip."""
from __future__ import annotations

from dataclasses import dataclass

_HTTPS = "Fuse reaches it only over https with a valid certificate: put it behind Caddy, nginx, a Cloudflare Tunnel or Tailscale Funnel."


@dataclass(frozen=True)
class Kind:
    id: str
    label: str
    example: str  # placeholder for the address field
    tip: str


KINDS: tuple[Kind, ...] = (
    Kind("llama_cpp", "llama.cpp", "https://gpu.example.com/v1",
         "llama-server listens on port 8080 and takes a key with --api-key. " + _HTTPS),
    Kind("ollama", "Ollama", "https://ollama.example.com/v1",
         "Ollama listens on port 11434 and has no key of its own: put a proxy that checks one in front of it. " + _HTTPS),
    Kind("vllm", "vLLM", "https://vllm.example.com/v1", "vLLM listens on port 8000 and takes a key with --api-key. " + _HTTPS),
    Kind("sglang", "SGLang", "https://sglang.example.com/v1", "SGLang listens on port 30000 and takes a key with --api-key. " + _HTTPS),
    Kind("lmstudio", "LM Studio", "https://lmstudio.example.com/v1", "Start LM Studio's server (port 1234). " + _HTTPS),
    Kind("localai", "LocalAI", "https://localai.example.com/v1", "LocalAI listens on port 8080. " + _HTTPS),
    Kind("koboldcpp", "KoboldCpp", "https://kobold.example.com/v1", "KoboldCpp listens on port 5001. " + _HTTPS),
    Kind("tabbyapi", "TabbyAPI", "https://tabby.example.com/v1", "TabbyAPI listens on port 5000 and checks its own API key. " + _HTTPS),
    Kind("tgi", "Text Generation Inference", "https://tgi.example.com/v1", "Use TGI's OpenAI-compatible /v1 path. " + _HTTPS),
    Kind("textgen", "text-generation-webui", "https://textgen.example.com/v1", "Start it with --api (port 5000). " + _HTTPS),
    Kind("litellm", "LiteLLM proxy", "https://litellm.example.com/v1", "LiteLLM listens on port 4000; use one of its virtual keys. " + _HTTPS),
    Kind("openai", "Other OpenAI-compatible", "https://inference.example.com/v1",
         "Any server with GET /models and POST /chat/completions under this address. " + _HTTPS),
)
BY_ID = {kind.id: kind for kind in KINDS}
