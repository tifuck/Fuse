"""Antigravity request shaping: OpenAI chat bodies -> Cloud Code Assist payloads.

Translates OpenAI chat-completions requests into `v1internal:streamGenerateContent`
JSON envelopes wrapping a Vertex `GenerateContentRequest`. Signed thinking
parts and `thoughtSignature` values on tool calls replay verbatim from
`claude_thinking`. Fuse identifies honestly via User-Agent and the envelope's
`userAgent` field.
"""
from __future__ import annotations

import json
import uuid

from ..config import settings
from .antigravity_catalog import _meta_for, default_effort, efforts_for, resolve_wire_model
from .base import map_effort

# Consumer Antigravity accounts all serve from this one project: loadCodeAssist
# returns it as cloudaicompanionProject and every v1internal call carries it.
CONSUMER_PROJECT = "aicode-consumers"
_THINKING_OFF = frozenset({"none", "off", "disabled"})
_LEVEL_MAP = {
    "low": "LOW",
    "medium": "MEDIUM",
    "high": "HIGH",
    "xhigh": "XHIGH",
    "max": "MAX",
}


def _chat_headers(access_token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "User-Agent": settings.antigravity_user_agent,
    }


def _api_headers(access_token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "User-Agent": settings.antigravity_user_agent,
    }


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
        if isinstance(params, dict):
            decl["parametersJsonSchema"] = params
        else:
            decl["parametersJsonSchema"] = {"type": "object", "properties": {}}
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


def build_generate_payload(
    body: dict,
    model: str,
    *,
    project_id: str = "",
    request_id: str = "",
) -> dict:
    """Build a `v1internal:streamGenerateContent` JSON body."""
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

    system_instruction, contents = convert_messages(body)
    inner: dict = {"contents": contents}
    if system_instruction:
        inner["systemInstruction"] = system_instruction

    tools = convert_tools(body)
    if tools:
        inner["tools"] = tools
        tc = _tool_choice(body.get("tool_choice"))
        if tc:
            inner["toolConfig"] = tc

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

    envelope: dict = {
        "requestId": request_id or f"fuse/{uuid.uuid4().hex}/{uuid.uuid4().hex[:8]}/1",
        "project": project_id or CONSUMER_PROJECT,
        "model": wire_model,
        "userAgent": settings.antigravity_user_agent,
        "requestType": "agent",
        "request": inner,
    }
    return envelope
