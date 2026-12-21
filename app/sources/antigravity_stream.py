"""Antigravity stream protocol and translation: Cloud Code Assist SSE -> OpenAI chunks.

Parses `v1internal:streamGenerateContent?alt=sse` frames into OpenAI
`chat.completion.chunk` SSE events (or aggregates them for `stream=false`).
Captures `thoughtSignature` on thinking and function-call parts so subsequent
turns can replay them verbatim.
"""
from __future__ import annotations

import asyncio
import json
import time

import httpx

from ..proxy import STREAM_STALLED, UpstreamProtocolError, _int
from .antigravity_catalog import _meta_for, fuse_id, upstream_id
from .base import ALIVE_MARK, THINKING_MARK

SSE_EVENT_MAX = 32 * 1024 * 1024

_FINISH_MAP = {
    "STOP": "stop",
    "MAX_TOKENS": "length",
    "SAFETY": "content_filter",
    "RECITATION": "content_filter",
    "BLOCKLIST": "content_filter",
    "PROHIBITED_CONTENT": "content_filter",
    "SPII": "content_filter",
    "MALFORMED_FUNCTION_CALL": "stop",
}


def _sse(obj: dict) -> bytes:
    return f"data: {json.dumps(obj, separators=(',', ':'))}\n\n".encode()


async def _upstream_events(resp: httpx.Response):
    buf = ""

    def parse(block: str):
        data_lines = []
        for line in block.split("\n"):
            if line.startswith("data:"):
                data_lines.append(line[5:].strip())
        if not data_lines:
            return None
        raw = "\n".join(data_lines)
        if not raw or raw == "[DONE]":
            return None
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise UpstreamProtocolError("upstream sent malformed JSON") from exc
        if not isinstance(obj, dict):
            raise UpstreamProtocolError("upstream sent an invalid event")
        return obj

    async for chunk in resp.aiter_text():
        buf += chunk
        carry = "\r" if buf.endswith("\r") else ""
        buf = buf[: len(buf) - len(carry)].replace("\r\n", "\n").replace("\r", "\n")
        # Cloud Code Assist frames one JSON object per `data:` line; events may be
        # separated by a single newline as well as a blank line.
        while "\n" in buf:
            line, buf = buf.split("\n", 1)
            obj = parse(line)
            if obj is not None:
                yield obj
        buf += carry
        if len(buf) > SSE_EVENT_MAX:
            raise UpstreamProtocolError("upstream sent an oversized event")
    if buf.strip():
        obj = parse(buf)
        if obj is not None:
            yield obj


def _error_fields(body) -> tuple[str, str]:
    if not isinstance(body, dict):
        return "", ""
    err = body.get("error")
    if isinstance(err, dict):
        status = str(err.get("status") or err.get("type") or err.get("code") or "").strip()
        msg = str(err.get("message") or "").strip()
        return status, msg
    if isinstance(err, str):
        return "", err.strip()
    return "", str(body.get("message") or "").strip()


def _error_message(body) -> str:
    _, msg = _error_fields(body)
    return msg


class _Translator:
    def __init__(self, model: str):
        self.model = model
        self.created = int(time.time())
        self.completion_id = "chatcmpl-antigravity"
        self.text: list[str] = []
        self.reasoning: list[str] = []
        self.thinking: list[dict] = []
        self.tool_calls: list[dict] = []
        self.usage: dict = {}
        self.usage_complete = False
        self.served_model = ""
        self.error = ""
        self.error_type = ""
        self.finish_reason = ""
        self.text_seen = False
        self._tool_idx = 0
        # Claude streams its thinking as unsigned thought parts closed by an
        # empty signed one; agy replays that text as one unsigned thought part
        # and puts the signature on the part after it (captured from agy 1.5.21).
        self._thought: list[str] = []
        self._carry: dict | None = None

    def _chunk(self, delta: dict | None = None, finish: str | None = None, *, usage: dict | None = None) -> bytes:
        obj: dict = {
            "id": self.completion_id,
            "object": "chat.completion.chunk",
            "created": self.created,
            "model": self.model,
            "choices": [{"index": 0, "delta": delta or {}, "finish_reason": finish}],
        }
        if usage:
            obj["usage"] = usage
        return _sse(obj)

    def _error_chunk(self, message: str, etype: str = "upstream_error") -> bytes:
        return _sse({"error": {"message": message, "type": etype}})

    def _note_usage(self, meta: dict, terminal: bool) -> None:
        prompt = _int(meta.get("promptTokenCount"))
        cand = _int(meta.get("candidatesTokenCount"))
        thoughts = _int(meta.get("thoughtsTokenCount"))
        cached = _int(meta.get("cachedContentTokenCount"))
        completion = cand + thoughts
        total = _int(meta.get("totalTokenCount")) or (prompt + completion)
        usage: dict = {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "total_tokens": total,
        }
        if cached > 0:
            usage["prompt_tokens_details"] = {"cached_tokens": cached}
        if thoughts > 0:
            usage["completion_tokens_details"] = {"reasoning_tokens": thoughts}
        self.usage = usage
        # Intermediate snapshots are cumulative, not necessarily final.
        counts = (meta.get("promptTokenCount"), meta.get("candidatesTokenCount"), meta.get("thoughtsTokenCount", 0),
                  meta.get("cachedContentTokenCount", 0), meta.get("totalTokenCount", total))
        self.usage_complete = (terminal and cached <= prompt and meta.get("totalTokenCount", total) == prompt + completion
                               and all(type(n) is int and n >= 0 and _int(n) == n for n in counts))

    def settlement(self, success: bool) -> dict:
        status = "complete" if success and self.usage_complete else "partial"
        usage = {**self.usage, "usage_status": status if self.usage.get("total_tokens") else "unknown"}
        if self.served_model:
            usage["served_model"] = self.served_model
        return usage

    def handle(self, event: dict) -> list[bytes]:
        if isinstance(event.get("error"), dict):
            etype, msg = _error_fields(event)
            self.error = msg or "Antigravity stream error"
            self.error_type = etype or "upstream_error"
            return [b"__ERROR__"]

        resp = event.get("response") if isinstance(event.get("response"), dict) else event
        if isinstance(resp.get("responseId"), str) and resp["responseId"]:
            self.completion_id = f"chatcmpl-{resp['responseId']}"
        elif isinstance(event.get("traceId"), str) and event["traceId"]:
            self.completion_id = f"chatcmpl-{event['traceId']}"

        version = resp.get("modelVersion")
        if isinstance(version, str) and _meta_for(version):
            self.served_model = upstream_id(version) if version != upstream_id(self.model) else ""
        chunks: list[bytes] = []
        candidates = resp.get("candidates")
        cand = candidates[0] if isinstance(candidates, list) and candidates and isinstance(candidates[0], dict) else {}
        raw_finish = str(cand.get("finishReason") or cand.get("finish_reason") or "").strip().upper()
        if raw_finish:
            self.finish_reason = raw_finish
        if isinstance(resp.get("usageMetadata"), dict):
            self._note_usage(resp["usageMetadata"], bool(self.finish_reason))
        content = cand.get("content") if isinstance(cand.get("content"), dict) else {}
        for part in content.get("parts") or []:
            if not isinstance(part, dict):
                continue
            sig = str(part.get("thoughtSignature") or part.get("thought_signature") or "")
            is_thought = bool(part.get("thought"))
            fc = part.get("functionCall") or part.get("function_call")
            txt = part.get("text")

            if is_thought:
                t = str(txt or "")
                if t:
                    self.reasoning.append(t)
                    chunks.append(self._chunk({"reasoning_content": t}))
                if sig and not t:
                    self._carry = {"thinking": "".join(self._thought), "signature": sig}
                    self._thought = []
                elif sig:
                    self.thinking.append({"thinking": t, "signature": sig, "after_text": self.text_seen})
                elif t:
                    self._thought.append(t)
                    chunks.append(THINKING_MARK + b"\n\n")
                continue

            if isinstance(fc, dict):
                name = str(fc.get("name") or "").strip()
                if not name:
                    continue
                idx = self._tool_idx
                self._tool_idx += 1
                cid = str(fc.get("id") or f"call_{idx}")
                args = fc.get("args")
                args_str = json.dumps(args if isinstance(args, dict) else {}, separators=(",", ":"))
                tc_item = {
                    "id": cid,
                    "type": "function",
                    "function": {"name": name, "arguments": args_str},
                }
                self.tool_calls.append(tc_item)
                carry, self._carry = self._carry, None
                if sig:
                    self.thinking.append({"thinking": "", "signature": sig, "tool_call_id": cid, "tool_index": idx})
                elif carry:
                    self.thinking.append({**carry, "tool_call_id": cid, "tool_index": idx})
                chunks.append(
                    self._chunk(
                        {
                            "tool_calls": [
                                {
                                    "index": idx,
                                    "id": cid,
                                    "type": "function",
                                    "function": {"name": name, "arguments": args_str},
                                }
                            ]
                        }
                    )
                )
                continue

            if isinstance(txt, str) and txt:
                self.text_seen = True
                self.text.append(txt)
                chunks.append(self._chunk({"content": txt}))
                carry, self._carry = self._carry, None
                if sig:
                    self.thinking.append({"thinking": "", "signature": sig, "after_text": True})
                elif carry:
                    self.thinking.append({**carry, "after_text": True})
            elif sig:
                # The last frame of a text answer carries the turn's signature on an
                # empty-text part; replay it on the final text part next turn.
                self.thinking.append({"thinking": "", "signature": sig, "after_text": True})

        return chunks

    def _finish_reason(self) -> str:
        if self.tool_calls:
            return "tool_calls"
        return _FINISH_MAP.get(self.finish_reason, "stop")

    def final_chunks(self) -> list[bytes]:
        out: list[bytes] = []
        delta = {"claude_thinking": self.thinking} if self.thinking else {}
        out.append(self._chunk(delta, self._finish_reason(), usage=self.usage or None))
        out.append(b"data: [DONE]\n\n")
        return out


async def _translated_stream(
    resp: httpx.Response,
    model: str,
    collected: dict,
    reply: dict,
    public_id: str | None = None,
):
    translator = _Translator(public_id or fuse_id(model))
    try:
        async for event in _upstream_events(resp):
            chunks = translator.handle(event)
            for item in chunks:
                if item == b"__ERROR__":
                    collected["stream_status"] = "failed"
                    collected["stream_error"] = translator.error
                    collected["stream_error_type"] = translator.error_type
                    yield translator._error_chunk(translator.error, translator.error_type)
                    return
                yield item
        if not translator.finish_reason:
            raise UpstreamProtocolError("upstream stream ended before a terminal response")
        collected["stream_status"] = "complete"
        for item in translator.final_chunks():
            yield item
    except UpstreamProtocolError as exc:
        collected["stream_status"] = "failed"
        collected["stream_error"] = str(exc)
        collected["stream_error_type"] = "upstream_protocol_error"
        yield translator._error_chunk(str(exc), "upstream_protocol_error")
    except httpx.HTTPError as exc:
        message = f"upstream stream failed ({type(exc).__name__})"
        collected.update(stream_status="failed", stream_error=message, stream_error_type="upstream_error")
        yield translator._error_chunk(message)
    except (GeneratorExit, asyncio.CancelledError) as exc:
        if collected.get("stream_status") is None:
            collected["stream_status"] = "failed" if exc.args == (STREAM_STALLED,) else "cancelled"
        raise
    finally:
        if translator.usage:
            collected.update(translator.settlement(collected.get("stream_status") == "complete"))
        reply["text"] = "".join(translator.text)
        reply["tool_calls"] = translator.tool_calls
        reply["thinking"] = translator.thinking
        await resp.aclose()


async def _aggregate(resp: httpx.Response, model: str, reply: dict, public_id: str | None = None) -> tuple[int, dict, dict]:
    translator = _Translator(public_id or fuse_id(model))
    try:
        async for event in _upstream_events(resp):
            chunks = translator.handle(event)
            if b"__ERROR__" in chunks:
                return 502, {"error": {"message": translator.error, "type": translator.error_type}}, translator.usage
        if not translator.finish_reason:
            raise UpstreamProtocolError("upstream stream ended before a terminal response")
    except UpstreamProtocolError as exc:
        return 502, {"error": {"message": str(exc), "type": "upstream_protocol_error"}}, translator.usage
    message: dict = {"role": "assistant", "content": "".join(translator.text)}
    if translator.reasoning:
        message["reasoning_content"] = "".join(translator.reasoning)
    if translator.tool_calls:
        message["tool_calls"] = translator.tool_calls
    if translator.thinking:
        message["claude_thinking"] = translator.thinking
    body = {
        "id": translator.completion_id,
        "object": "chat.completion",
        "created": translator.created,
        "model": translator.model,
        "choices": [{"index": 0, "message": message, "finish_reason": translator._finish_reason()}],
        "usage": translator.usage or {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }
    reply["text"] = message["content"]
    reply["tool_calls"] = translator.tool_calls
    reply["thinking"] = translator.thinking
    return 200, body, translator.settlement(True)
