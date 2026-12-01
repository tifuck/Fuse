"""Antigravity request shaping: OpenAI chat bodies -> Cloud Code Assist payloads.

Mirrors the Antigravity CLI's `v1internal:streamGenerateContent` request
byte for byte (captured from agy 1.5.20): the same envelope fields in the
same order (`project`, `requestId`, `request`, `model`, `userAgent`,
`requestType`), a `request` whose keys follow the CLI's order
(`contents`, `systemInstruction`, `tools`, `labels`, `generationConfig`,
`sessionId`), Vertex `Schema` tool declarations with uppercase primitive
types, and `thoughtSignature` values replayed on the exact parts they came on.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import time
import uuid

from ..config import settings
from .antigravity_catalog import _meta_for, default_effort, efforts_for, resolve_wire_model
from .antigravity_version import user_agent
from .base import map_effort

# Consumer Antigravity accounts all serve from this one project: loadCodeAssist
# returns it as cloudaicompanionProject and every v1internal call carries it.
CONSUMER_PROJECT = "aicode-consumers"
# The CLI's envelope userAgent and requestType (fixed strings in the binary).
ENVELOPE_USER_AGENT = "antigravity"
REQUEST_TYPE = "agent"
TRAJECTORY_SOURCE = "CORTEX_TRAJECTORY_SOURCE_CLI"
_THINKING_OFF = frozenset({"none", "off", "disabled"})
_LEVEL_MAP = {
    "low": "LOW",
    "medium": "MEDIUM",
    "high": "HIGH",
    "xhigh": "XHIGH",
    "max": "MAX",
}
# JSON Schema primitive -> Vertex Schema type (uppercase), as the CLI sends them.
_VERTEX_TYPES = {
    "string": "STRING", "integer": "INTEGER", "number": "NUMBER", "boolean": "BOOLEAN",
    "array": "ARRAY", "object": "OBJECT", "null": "NULL",
}


def _headers(access_token: str, *, accept: str | None = None) -> dict[str, str]:
    """The CLI's header set, in its order: Go's net/http writes Host and
    Content-Length itself, then these four."""
    headers = {"User-Agent": user_agent()}
    if accept:
        headers["Accept"] = accept
    headers["Authorization"] = f"Bearer {access_token}"
    headers["Content-Type"] = "application/json"
    headers["Accept-Encoding"] = "gzip"
    return headers


def _chat_headers(access_token: str) -> dict[str, str]:
    return _headers(access_token)


def _api_headers(access_token: str) -> dict[str, str]:
    return _headers(access_token)


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict) and part.get("type") in ("text", "input_text", "output_text"):
                parts.append(str(part.get("text") or ""))
            elif isinstance(part, str):
                parts.append(part)
        return "\n".join(p for p in parts if p)
    return ""


def _inline_image_part(part: dict) -> dict | None:
    url_obj = part.get("image_url")
    url = url_obj.get("url") if isinstance(url_obj, dict) else url_obj
    if not isinstance(url, str) or not url.startswith("data:"):
        return None
    header, _, data = url.partition(",")
    if not header.endswith(";base64") or not data:
        return None
    media = header[5:].split(";", 1)[0] or "image/png"
    if not media.startswith("image/"):
        return None
    return {"inlineData": {"mimeType": media, "data": data}}


def _user_parts(content) -> list[dict]:
    if isinstance(content, str):
        return [{"text": content}] if content else []
    parts: list[dict] = []
    if isinstance(content, list):
        for item in content:
            if isinstance(item, str):
                if item:
                    parts.append({"text": item})
                continue
            if not isinstance(item, dict):
                continue
            kind = item.get("type")
            if kind in ("text", "input_text", "output_text"):
                txt = str(item.get("text") or "")
                if txt:
                    parts.append({"text": txt})
            elif kind == "image_url":
                img = _inline_image_part(item)
                if img:
                    parts.append(img)
    return parts


def _parse_args(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
            return {"value": parsed}
        except json.JSONDecodeError:
            return {"raw": raw}
    return {}


def _tool_response_object(content) -> dict:
    if isinstance(content, dict):
        return content
    text = _text_of(content)
    if text:
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                return parsed
            return {"result": parsed}
        except json.JSONDecodeError:
            return {"output": text}
    return {"output": ""}


def _append_turn(contents: list[dict], role: str, parts: list[dict], *, merge: bool = True) -> None:
    if not parts:
        return
    if merge and contents and contents[-1]["role"] == role:
        contents[-1]["parts"].extend(parts)
    else:
        contents.append({"role": role, "parts": list(parts)})


def convert_messages(body: dict) -> tuple[dict | None, list[dict]]:
    """Convert OpenAI `messages` -> (`systemInstruction`, `contents`)."""
    system_parts: list[dict] = []
    contents: list[dict] = []
    # Map tool_call_id -> function name so tool responses always carry a name.
    tool_names: dict[str, str] = {}

    for msg in body.get("messages") or []:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "").strip().lower()
        if role in ("system", "developer"):
            txt = _text_of(msg.get("content"))
            if txt:
                system_parts.append({"text": txt})
            continue
        if role == "user":
            parts = _user_parts(msg.get("content"))
            _append_turn(contents, "user", parts or [{"text": ""}])
            continue
        if role == "assistant":
            parts: list[dict] = []
            stored = msg.get("claude_thinking") if isinstance(msg.get("claude_thinking"), list) else []
            call_sigs: dict[str, str] = {}
            for block in stored:
                if not isinstance(block, dict):
                    continue
                sig = str(block.get("signature") or "")
                cid = str(block.get("tool_call_id") or "")
                if cid and sig:
                    call_sigs[cid] = sig
                    continue
                txt = str(block.get("thinking") or block.get("text") or "")
                if sig:
                    parts.append({"text": txt, "thought": True, "thoughtSignature": sig})
            text = _text_of(msg.get("content"))
            if text:
                parts.append({"text": text})
            for idx, tc in enumerate(msg.get("tool_calls") or []):
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                name = str(fn.get("name") or "").strip()
                if not name:
                    continue
                cid = str(tc.get("id") or f"call_{idx}")
                tool_names[cid] = name
                fc_part: dict = {"functionCall": {"id": cid, "name": name, "args": _parse_args(fn.get("arguments"))}}
                if cid in call_sigs:
                    # The signature rides on the functionCall part itself (agy's replay shape).
                    fc_part["thoughtSignature"] = call_sigs[cid]
                parts.append(fc_part)
            _append_turn(contents, "model", parts)
            continue
        if role == "tool":
            # Tool results go back as a model-role turn holding functionResponse parts.
            cid = str(msg.get("tool_call_id") or "").strip()
            name = str(msg.get("name") or tool_names.get(cid) or "tool").strip()
            fr: dict = {"name": name, "response": _tool_response_object(msg.get("content"))}
            if cid:
                fr["id"] = cid
            # agy keeps the function call and its response as separate model turns.
            _append_turn(contents, "model", [{"functionResponse": fr}], merge=False)

    system_instruction = {"parts": system_parts} if system_parts else None
    return system_instruction, contents


def _vertex_schema(schema: dict) -> dict:
    """JSON Schema -> Vertex `Schema`: uppercase `type`, properties and items
    converted recursively. Unknown keywords are dropped (the server rejects
    some of them)."""
    if not isinstance(schema, dict):
        return {"type": "OBJECT"}
    out: dict = {}
    kind = schema.get("type")
    if isinstance(kind, str) and kind.lower() in _VERTEX_TYPES:
        out["type"] = _VERTEX_TYPES[kind.lower()]
    else:
        out["type"] = "OBJECT"
    if isinstance(schema.get("description"), str) and schema["description"]:
        out["description"] = schema["description"]
    if isinstance(schema.get("enum"), list) and schema["enum"]:
        out["enum"] = schema["enum"]
    if isinstance(schema.get("nullable"), bool) and schema["nullable"]:
        out["nullable"] = True
    if out["type"] == "ARRAY" and isinstance(schema.get("items"), dict):
        out["items"] = _vertex_schema(schema["items"])
    if out["type"] == "OBJECT":
        props = schema.get("properties")
        if isinstance(props, dict) and props:
            out["properties"] = {k: _vertex_schema(v) for k, v in props.items()}
        req = schema.get("required")
        if isinstance(req, list) and req:
            out["required"] = [str(r) for r in req if isinstance(r, str)]
    return out


def convert_tools(body: dict) -> list[dict]:
    decls = []
    for tool in body.get("tools") or []:
        if not isinstance(tool, dict) or tool.get("type") != "function":
            continue
        fn = tool.get("function") if isinstance(tool.get("function"), dict) else {}
        name = str(fn.get("name") or "").strip()
        if not name:
            continue
        decl: dict = {"name": name}
        desc = str(fn.get("description") or "").strip()
        if desc:
            decl["description"] = desc
        params = fn.get("parameters")
        decl["parameters"] = _vertex_schema(params if isinstance(params, dict) else {"type": "object", "properties": {}})
        decls.append(decl)
    return [{"functionDeclarations": decls}] if decls else []


def _tool_choice(choice) -> dict | None:
    if choice is None:
        return None
    if isinstance(choice, str):
        val = choice.strip().lower()
        if val == "none":
            return {"functionCallingConfig": {"mode": "NONE"}}
        if val == "required":
            return {"functionCallingConfig": {"mode": "ANY"}}
        if val == "auto":
            return {"functionCallingConfig": {"mode": "AUTO"}}
        return None
    if isinstance(choice, dict):
        kind = str(choice.get("type") or "").strip().lower()
        if kind == "function":
            fn = choice.get("function") if isinstance(choice.get("function"), dict) else {}
            name = str(fn.get("name") or "").strip()
            if name:
                return {"functionCallingConfig": {"mode": "ANY", "allowedFunctionNames": [name]}}
        elif kind == "none":
            return {"functionCallingConfig": {"mode": "NONE"}}
        elif kind in ("required", "any"):
            return {"functionCallingConfig": {"mode": "ANY"}}
        elif kind == "auto":
            return {"functionCallingConfig": {"mode": "AUTO"}}
    return None


def _requested_effort(body: dict) -> str:
    raw = body.get("reasoning_effort")
    if not raw and isinstance(body.get("reasoning"), dict):
        raw = body["reasoning"].get("effort")
    return str(raw or "").strip().lower()


def new_conversation(seed: str | None = None) -> dict:
    """The per-conversation identifiers the CLI derives once and reuses:
    `cascade_id`/`root_cascade_id` (the conversation), `trajectory_id`
    (its first step) and `sessionId` (a stable int64).

    With a seed (Fuse's chat session id) they are derived from it with HMAC,
    so every turn of one chat carries the same ids without storing them, and
    a request without a session gets fresh random ones like a new CLI run."""
    def _uuid(label: str) -> str:
        if not seed:
            return str(uuid.uuid4())
        digest = hmac.new(settings.app_secret.encode(), f"antigravity:{seed}:{label}".encode(), hashlib.sha256).digest()
        return str(uuid.UUID(bytes=digest[:16], version=4))

    def _int64(label: str) -> str:
        if not seed:
            return str(uuid.uuid4().int >> 1)
        digest = hmac.new(settings.app_secret.encode(), f"antigravity:{seed}:{label}".encode(), hashlib.sha256).digest()
        return str(int.from_bytes(digest[:8], "big", signed=True))
    return {"cascade_id": _uuid("cascade"), "trajectory_id": _uuid("trajectory"), "session_id": _int64("session"), "step": 0}


def build_generate_payload(
    body: dict,
    model: str,
    *,
    project_id: str = "",
    request_id: str = "",
    conversation: dict | None = None,
    step_index: int | None = None,
) -> dict:
    """Build a `v1internal:streamGenerateContent` JSON body in the CLI's shape.

    conversation: new_conversation() state for this chat (created when absent,
    so a stateless request still looks like a first turn). step_index: the
    model turn this request continues (0 for a fresh conversation); the CLI
    counts model steps as 0, 2, 3, ... in `labels.last_step_index`."""
    meta = _meta_for(model)
    allowed_efforts = efforts_for(model)
    raw_effort = _requested_effort(body)
    thinking_off = raw_effort in _THINKING_OFF
    mapped_effort = ""
    if not thinking_off:
        want = raw_effort or default_effort(model)
        if want and allowed_efforts:
            mapped_effort = map_effort(want, allowed_efforts) or ""
    wire_model, wire_effort = resolve_wire_model(model, mapped_effort)
    conv = dict(conversation) if isinstance(conversation, dict) else new_conversation()
    conv.setdefault("cascade_id", str(uuid.uuid4()))
    conv.setdefault("trajectory_id", str(uuid.uuid4()))
    conv.setdefault("session_id", str(uuid.uuid4().int >> 1))
    conv.setdefault("step", 0)
    step = int(step_index if step_index is not None else conv.get("step") or 0)

    system_instruction, contents = convert_messages(body)
    inner: dict = {"contents": contents}
    if system_instruction:
        inner["systemInstruction"] = system_instruction

    choice = body.get("tool_choice")
    mode = None
    if isinstance(choice, str):
        mode = choice.strip().lower()
    elif isinstance(choice, dict):
        mode = str(choice.get("type") or "").strip().lower()
    # The server ignores toolConfig NONE (checked): tool_choice none drops the tools.
    tools = [] if mode == "none" else convert_tools(body)
    if tools:
        inner["tools"] = tools
    # The CLI leaves toolConfig out (proto3 omits it); with one it follows tools.
    tc = _tool_choice(choice) if tools else None
    if tc and tc["functionCallingConfig"]["mode"] != "NONE" and mode != "auto":
        inner["toolConfig"] = tc

    provider = str(meta.get("model_provider") or "")
    used_claude = provider == "MODEL_PROVIDER_ANTHROPIC"
    inner["labels"] = {
        "cascade_id": conv["cascade_id"],
        "last_step_index": str(step),
        "model_enum": str(meta.get("model_enum") or ""),
        "request_id": f"{conv['trajectory_id']}-{step}",
        "root_cascade_id": conv["cascade_id"],
        "trajectory_id": conv["trajectory_id"],
        "trajectory_source": TRAJECTORY_SOURCE,
        "used_claude": "true" if used_claude else "false",
        "used_claude_conservative": "true" if used_claude else "false",
        "used_non_gemini_model": "true" if used_claude else "false",
    }

    gen_cfg: dict = {}
    if isinstance(body.get("temperature"), (int, float)) and not isinstance(body["temperature"], bool):
        gen_cfg["temperature"] = float(body["temperature"])
    if isinstance(body.get("top_p"), (int, float)) and not isinstance(body["top_p"], bool):
        gen_cfg["topP"] = float(body["top_p"])
    if isinstance(body.get("seed"), int) and not isinstance(body["seed"], bool):
        gen_cfg["seed"] = int(body["seed"])
    stop = body.get("stop")
    if isinstance(stop, str) and stop:
        gen_cfg["stopSequences"] = [stop]
    elif isinstance(stop, list):
        stops = [str(s) for s in stop if isinstance(s, str) and s]
        if stops:
            gen_cfg["stopSequences"] = stops

    max_out = body.get("max_completion_tokens") or body.get("max_tokens")
    cap = int(meta.get("max_output") or 0)
    if isinstance(max_out, int) and not isinstance(max_out, bool) and max_out > 0:
        gen_cfg["maxOutputTokens"] = min(max_out, cap) if cap > 0 else max_out
    elif cap > 0:
        gen_cfg["maxOutputTokens"] = cap

    supports_thinking = bool(meta.get("supports_thinking", True))
    if supports_thinking and wire_effort in _LEVEL_MAP:
        # agy sends thinkingLevel on every request, alongside the suffixed wire id.
        gen_cfg["thinkingConfig"] = {"includeThoughts": True, "thinkingLevel": _LEVEL_MAP[wire_effort]}
    if gen_cfg:
        inner["generationConfig"] = gen_cfg
    inner["sessionId"] = str(conv["session_id"])

    envelope: dict = {
        "project": project_id or CONSUMER_PROJECT,
        "requestId": request_id or f"agent/{conv['cascade_id']}/{int(time.time() * 1000)}/{conv['trajectory_id']}/{step + 1}",
        "request": inner,
        "model": wire_model,
        "userAgent": ENVELOPE_USER_AGENT,
        "requestType": REQUEST_TYPE,
    }
    return envelope
