from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Protocol


# SSE comment a source writes when the model starts thinking and may stay
# silent for minutes (Claude's omitted-display thinking sends no text until
# the block ends). OpenAI-style clients ignore comments; the dashboard's
# provider pacer and status line read it.
THINKING_MARK = b": fuse-thinking"
# SSE comment a source writes for a keep-alive the provider sends only while
# it is still working on this request (Anthropic's `ping`). Generic proxy
# keep-alives must not use it: they can outlive a hung upstream. The pacer
# reads it as "silent, not dead".
ALIVE_MARK = b": fuse-alive"

# Reasoning levels, lowest first.
EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")


def map_effort(effort, efforts) -> str | None:
    """The model's own level nearest the requested one (higher on a tie).
    A level other than none never maps onto none: that would turn thinking off."""
    if not efforts or effort not in EFFORTS:
        return None
    if effort in efforts:
        return effort
    choices = [e for e in efforts if e != "none"]
    if effort == "none" or not choices:
        return None
    want = EFFORTS.index(effort)
    return min(choices, key=lambda e: (abs(EFFORTS.index(e) - want), -EFFORTS.index(e)))


@dataclass
class ChatResult:
    status: int
    body: dict | None = None
    stream: AsyncIterator[bytes] | None = None
    usage: dict = field(default_factory=dict)
    credential_id: int | None = None
    model: str = ""
    # One entry per failed/retried upstream attempt: {credential_id, status,
    # usage}. Populated by pool sources so api.py can account quota that was
    # possibly consumed before the failure.
    attempts: list[dict] = field(default_factory=list)
    # Response headers that are safe to expose to the caller. Sources must not
    # place upstream authentication or identifying headers here.
    response_headers: dict[str, str] = field(default_factory=dict)
    # Live stream hints the source fills while streaming (see UsageStream.hints).
    hints: dict = field(default_factory=dict)


class UnsupportedInput(ValueError):
    def result(self, model: str) -> ChatResult:
        return ChatResult(status=400, body={"error": {"message": str(self)}}, model=model)


def check_attachments(messages, *, image_roles: tuple[str, ...], inline_only: bool = False) -> None:
    """Reject attachments a text/image adapter would otherwise silently drop."""
    for msg in messages or []:
        content = msg.get("content") if isinstance(msg, dict) else None
        for part in content if isinstance(content, list) else ():
            if not isinstance(part, dict):
                continue
            if part.get("type") in ("file", "input_file"):
                raise UnsupportedInput("This provider does not support file attachments")
            if part.get("type") not in ("image_url", "input_image"):
                continue
            if msg.get("role") not in image_roles:
                raise UnsupportedInput("This provider does not support images in this message role")
            if inline_only:
                image = part.get("image_url")
                url = image.get("url") if isinstance(image, dict) else image
                if not isinstance(url, str) or not url.startswith("data:image/") or ";base64," not in url:
                    raise UnsupportedInput("This provider accepts only base64 data-URI images, not image URLs")


class Source(Protocol):
    """What app.sources builds from a sources row: Class(row, cfg, creds).

    Every source takes the same keywords (api._run_chat passes them all; a
    source ignores what it has no use for):
      chat(body, *, session_id=None, user_id=None, affinity_id=None)
      models(*, user_id=None)  # user_id: a per-user catalog (spec.user_catalog)"""

    type_id: str
    source_id: int
    name: str

    async def models(self, *, user_id: int | None = None) -> list[str]: ...
    async def chat(self, body: dict, *, session_id: str | None = None, user_id: int | None = None,
                   affinity_id: str | None = None) -> ChatResult: ...
