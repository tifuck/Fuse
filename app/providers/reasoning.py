"""Plain-text thinking replay for Chat Completions models."""


# Only routes that accept assistant reasoning_content. A model name alone
# must not opt a strict API or a signed-thinking adapter into text replay.
_TEXT_ROUTES = frozenset({
    "deepseek", "moonshot", "minimax", "kimi", "mimo", "zai", "refuseless", "nanogpt", "openrouter",
    "opencode_go", "opencode_zen", "lyber", "fireworks", "together", "deepinfra", "huggingface",
    "explabs", "routerplus", "openai", "endpoint", "llama",
})


def replay_family(model: str, source_type: str | None = None) -> str:
    """Public and upstream ids use different routes but the same model slug."""
    if source_type and source_type not in _TEXT_ROUTES:
        return ""
    slug = model.rsplit("/", 1)[-1].lower()
    if slug == "k3" or slug.startswith(("k3-", "k3.")):
        return "kimi"
    if slug.startswith("zai-glm-"):
        return "glm"
    family, sep, _ = slug.partition("-")
    return family if sep and family in ("deepseek", "kimi", "mimo", "glm", "minimax") else ""


def thinking_off(body: dict) -> bool:
    thinking = body.get("thinking")
    if isinstance(thinking, dict) and thinking.get("type"):
        return thinking["type"] == "disabled"
    reasoning = body.get("reasoning")
    if not isinstance(reasoning, dict):
        reasoning = {}
    effort = body.get("reasoning_effort", reasoning.get("effort"))
    return reasoning.get("enabled") is False or effort in ("none", "off", "disabled")


def replay_mode(payload: dict, source_type: str | None = None) -> str:
    family = replay_family(payload.get("model") or "", source_type)
    if thinking_off(payload) or (family == "deepseek" and not payload.get("tools")):
        return ""
    return family


def replay_text(message: dict, family: str) -> str | None:
    """Return real text first. Empty means the field is required but no text
    survived a model switch, an old checkpoint or a round without a delta."""
    if not family or message.get("role") != "assistant":
        return None
    text = message.get("reasoning_content")
    if text is None:
        text = message.get("reasoning")
    if isinstance(text, str):
        return text
    # DeepSeek with tools checks every assistant turn, even a text-only answer.
    if family == "deepseek" or (family in ("kimi", "mimo") and message.get("tool_calls")):
        return ""
    return None


def fill_reasoning(payload: dict) -> None:
    """Repair only the outgoing copy, after model projection and effort mapping."""
    family = replay_mode(payload)
    messages = payload.get("messages")
    if not family or not isinstance(messages, list):
        return
    rows = []
    for m in messages:
        if (not isinstance(m, dict) or m.get("reasoning_content") is not None or m.get("reasoning_details")
                or (m.get("reasoning") is not None and not isinstance(m["reasoning"], str))):
            rows.append(m)
            continue
        text = replay_text(m, family)
        if text is not None:
            m = {**m, "reasoning_content": text}
            m.pop("reasoning", None)
        rows.append(m)
    payload["messages"] = rows
