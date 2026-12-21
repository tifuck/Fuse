"""Claude stream protocol and translation: Anthropic SSE → OpenAI chunks.

Parses the `event:`/`data:` frames of the Messages stream and translates
content blocks (text, thinking, signed thinking, tool_use) into OpenAI-style
`chat.completion.chunk` SSE. Malformed frames surface as protocol errors
instead of silent truncation.
"""
from __future__ import annotations

import asyncio
import json
import time

import httpx

from ..proxy import UPSTREAM_STREAM_ERRORS, UpstreamProtocolError, _int, interrupted_usage
from .base import ALIVE_MARK, THINKING_MARK
from .claude_catalog import _meta_for, fuse_id, upstream_id


def _sse(obj: dict) -> bytes:
    return f"data: {json.dumps(obj, separators=(',', ':'))}\n\n".encode()


SSE_EVENT_MAX = 32 * 1024 * 1024


async def _upstream_events(resp: httpx.Response):
    buf = ""

    def parse(block: str):
        event_name = ""
        data_lines = []
        for line in block.split("\n"):
            if line.startswith("event:"):
                event_name = line[6:].strip()
            elif line.startswith("data:"):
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
        if event_name and "type" not in obj:
            obj["type"] = event_name
        return obj

    async for chunk in resp.aiter_text():
        # SSE allows CRLF and CR line endings. Normalize to LF, holding back a
        # trailing CR whose LF may arrive with the next chunk.
        buf += chunk
        carry = "\r" if buf.endswith("\r") else ""
        buf = buf[: len(buf) - len(carry)].replace("\r\n", "\n").replace("\r", "\n")
        while "\n\n" in buf:
            block, buf = buf.split("\n\n", 1)
            obj = parse(block)
            if obj is not None:
                yield obj
        buf += carry
        # A peer that never ends an event would otherwise grow buf forever.
        if len(buf) > SSE_EVENT_MAX:
            raise UpstreamProtocolError("upstream sent an oversized event")
    if buf.strip():
        obj = parse(buf)
        if obj is not None:
            yield obj


class _Translator:
    def __init__(self, model: str):
        self.model = model
        self.created = int(time.time())
        self.completion_id = "chatcmpl-claude"
        self.message_id = ""
        self.text: list[str] = []
        self.usage: dict = {}
        self.error = ""
        self.error_type = ""
        self.blocks: dict[int, dict] = {}
        self.tool_order: list[int] = []
        self.thinking: list[dict] = []
        self.text_seen = False
        self.stop_reason = ""
        self.input_tokens = 0
        self.output_tokens = 0
        self.cache_read = 0
        self.cache_write = 0
        self.cache_short = 0
        self.seen_counts: set[str] = set()
        self.invalid_usage = False
        self.final_output = False
        self.served_model = ""

    def _chunk(self, delta: dict | None = None, finish: str | None = None, *, usage: dict | None = None) -> bytes:
        obj = {
            "id": self.completion_id,
            "object": "chat.completion.chunk",
            "created": self.created,
            "model": self.model,
            "choices": [{"index": 0, "delta": delta or {}, "finish_reason": finish}],
        }
        if usage:
            obj["usage"] = usage
        return _sse(obj)

    def _error_chunk(self, message: str) -> bytes:
        return _sse(
            {
                "id": self.completion_id,
                "object": "chat.completion.chunk",
                "created": self.created,
                "model": self.model,
                "choices": [],
                "error": {"message": message, "type": self.error_type or "api_error"},
            }
        )

    def _note_usage(self, raw, *, delta=False) -> None:
        if not isinstance(raw, dict):
            return

        def count(data, key):
            value = data.get(key)
            if value is None:
                return None
            if isinstance(value, str) and len(value) <= 16 and value.isdecimal():
                value = int(value)
            if type(value) is not int or value < 0 or _int(value) != value:
                self.invalid_usage = True
                return None
            self.seen_counts.add(key)
            return value

        # A running-total message_delta may report input as 0; like the cache
        # fields, keep the count message_start gave.
        self.input_tokens = count(raw, "input_tokens") or self.input_tokens
        output = count(raw, "output_tokens")
        if output is not None:
            self.output_tokens = output
            self.final_output = delta
        self.cache_read = count(raw, "cache_read_input_tokens") or self.cache_read
        writes = count(raw, "cache_creation_input_tokens")
        creation = raw.get("cache_creation")
        if isinstance(creation, dict):
            short = count(creation, "ephemeral_5m_input_tokens")
            hour = count(creation, "ephemeral_1h_input_tokens")
            if short is not None or hour is not None:
                split = (short or 0) + (hour or 0)
                if writes is not None and split != writes:
                    self.invalid_usage = True
                elif split or not self.cache_write:
                    writes = split
                    self.cache_short = short or 0
                    self.seen_counts.add("cache_creation_input_tokens")
        self.cache_write = writes or self.cache_write
        prompt = self.input_tokens + self.cache_read + self.cache_write
        cache_fields = self.seen_counts.intersection(("cache_read_input_tokens", "cache_creation_input_tokens"))
        self.usage = {
            "cache_usage_status": ("unknown", "partial", "known")[len(cache_fields)],
            "prompt_tokens": prompt,
            "completion_tokens": self.output_tokens,
            "total_tokens": prompt + self.output_tokens,
            "cached_tokens": self.cache_read,
            "cache_write_tokens": self.cache_write,
            "reasoning_tokens": 0,
        }

    def settlement(self, success: bool) -> dict:
        complete = (success and self.final_output and "input_tokens" in self.seen_counts and not self.invalid_usage
                    and self.usage["cache_usage_status"] != "partial")
        status = "complete" if complete else "partial"
        usage = {**self.usage, "usage_status": status if self.usage.get("total_tokens") else "unknown"}
        if self.cache_short:
            usage["cache_write_5m_tokens"] = self.cache_short
        if self.served_model:
            usage["served_model"] = self.served_model
        return usage

    def _openai_usage(self) -> dict:
        u = self.usage or {}
        details = {}
        if "cache_read_input_tokens" in self.seen_counts:
            details["cached_tokens"] = self.cache_read
        if "cache_creation_input_tokens" in self.seen_counts:
            details["cache_write_tokens"] = self.cache_write
        return {
            "prompt_tokens": u.get("prompt_tokens") or 0,
            "completion_tokens": u.get("completion_tokens") or 0,
            "total_tokens": u.get("total_tokens") or 0,
            "prompt_tokens_details": details,
            **({"cache_usage_status": "partial"} if len(details) == 1 else {}),
            "completion_tokens_details": {"reasoning_tokens": 0},
        }

    def _handle(self, event: dict) -> bytes | None:
        etype = str(event.get("type") or "")
        if etype == "message_start":
            message = event.get("message") if isinstance(event.get("message"), dict) else {}
            if message.get("id"):
                self.message_id = str(message["id"])
                self.completion_id = "chatcmpl-" + self.message_id
            served = message.get("model")
            if isinstance(served, str) and served != upstream_id(self.model) and _meta_for(served):
                self.served_model = upstream_id(served)
            self._note_usage(message.get("usage"))
            return self._chunk({"role": "assistant", "content": ""})
        if etype == "content_block_start":
            try:
                index = int(event.get("index") or 0)
            except (TypeError, ValueError):
                index = 0
            block = event.get("content_block") if isinstance(event.get("content_block"), dict) else {}
            kind = str(block.get("type") or "")
            self.blocks[index] = {"type": kind, "id": str(block.get("id") or ""), "name": str(block.get("name") or ""), "arguments": "", "thinking": "", "signature": "", "data": str(block.get("data") or "")}
            if kind in ("thinking", "redacted_thinking"):
                # Thinking may run for minutes with no delta; tell the pacer
                # the silence is expected.
                return THINKING_MARK + b"\n\n"
            if kind == "tool_use":
                self.tool_order.append(index)
                return self._chunk(
                    {
                        "tool_calls": [
                            {
                                "index": len(self.tool_order) - 1,
                                "id": self.blocks[index]["id"] or f"toolu_{index}",
                                "type": "function",
                                "function": {"name": self.blocks[index]["name"], "arguments": ""},
                            }
                        ]
                    }
                )
            return None
        if etype == "content_block_delta":
            try:
                index = int(event.get("index") or 0)
            except (TypeError, ValueError):
                index = 0
            delta = event.get("delta") if isinstance(event.get("delta"), dict) else {}
            kind = str(delta.get("type") or "")
            rec = self.blocks.get(index)
            if kind == "text_delta" and delta.get("text"):
                self.text_seen = True
                self.text.append(str(delta["text"]))
                return self._chunk({"content": str(delta["text"])})
            if kind == "thinking_delta" and delta.get("thinking"):
                if rec is not None:
                    rec["thinking"] += str(delta["thinking"])
                return self._chunk({"reasoning_content": str(delta["thinking"])})
            if kind == "signature_delta" and delta.get("signature"):
                if rec is not None:
                    rec["signature"] += str(delta["signature"])
                return None
            if kind == "input_json_delta" and delta.get("partial_json") is not None:
                if rec is None:
                    # A delta for a block that never started has no call to
                    # belong to; attributing it to tool 0 corrupts that call.
                    return None
                piece = str(delta.get("partial_json") or "")
                rec["arguments"] += piece
                tool_index = self.tool_order.index(index) if index in self.tool_order else 0
                if not piece:
                    return None
                return self._chunk({"tool_calls": [{"index": tool_index, "function": {"arguments": piece}}]})
            return None
        if etype == "content_block_stop":
            try:
                index = int(event.get("index") or 0)
            except (TypeError, ValueError):
                index = 0
            rec = self.blocks.get(index)
            # Where the block sat among the text and tool calls: preserved
            # thinking must go back in received order, and 5.x models put a
            # signed block right before each tool_use.
            position = {"tool_index": len(self.tool_order), **({"after_text": True} if self.text_seen else {})}
            if rec and rec.get("type") == "redacted_thinking" and rec.get("data"):
                self.thinking.append({"redacted_thinking": rec["data"], **position})
            if rec and rec.get("type") == "thinking" and rec.get("signature"):
                # Empty thinking text with a signature is a valid
                # omitted-display block and must replay like any other.
                self.thinking.append({"thinking": rec.get("thinking") or "", "signature": rec["signature"], **position})
            if rec and rec.get("type") == "tool_use" and not rec.get("arguments"):
                rec["arguments"] = "{}"
                tool_index = self.tool_order.index(index) if index in self.tool_order else 0
                return self._chunk({"tool_calls": [{"index": tool_index, "function": {"arguments": "{}"}}]})
            return None
        if etype == "message_delta":
            delta = event.get("delta") if isinstance(event.get("delta"), dict) else {}
            if delta.get("stop_reason"):
                self.stop_reason = str(delta["stop_reason"])
            self._note_usage(event.get("usage"), delta=True)
            return None
        if etype == "message_stop":
            return b"__FINAL__"
        if etype == "error":
            self._note_usage(event.get("usage"))
            err = event.get("error") if isinstance(event.get("error"), dict) else event
            self.error = str((err or {}).get("message") or event.get("message") or "upstream error")
            # overloaded_error vs rate_limit_error vs invalid_request_error:
            # provider_errors classifies on it.
            if (err or {}).get("type") not in (None, "error"):
                self.error_type = str(err["type"])
            return b"__ERROR__"
        if etype == "ping":
            # Anthropic pings only while it is still producing this message
            # (a 568s silent think stayed under the 300s read timeout).
            return ALIVE_MARK + b"\n\n"
        return None

    def finish_reason(self) -> str:
        # A call cut off by max_tokens (or by the context window) has
        # incomplete arguments: never runnable.
        if self.stop_reason in ("max_tokens", "model_context_window_exceeded"):
            return "length"
        if self.stop_reason == "refusal":
            return "content_filter"
        if self.tool_calls():
            return "tool_calls"
        return "stop"

    def tool_calls(self) -> list[dict]:
        calls = []
        for index in self.tool_order:
            rec = self.blocks.get(index) or {}
            if not rec.get("name"):
                continue
            calls.append(
                {
                    "id": rec.get("id") or f"toolu_{index}",
                    "type": "function",
                    "function": {"name": rec["name"], "arguments": rec.get("arguments") or "{}"},
                }
            )
        return calls

    def reply(self) -> dict:
        """What a message thread needs to recognise this reply next turn."""
        return {
            "id": self.message_id,
            "text": "".join(self.text),
            "tool_ids": [call["id"] for call in self.tool_calls()],
            "stop_reason": self.stop_reason,
        }

    def _final_chunks(self) -> list[bytes]:
        delta: dict = {}
        if self.thinking:
            delta["claude_thinking"] = self.thinking
        out = [self._chunk(delta, self.finish_reason(), usage=self._openai_usage() if self.usage else None)]
        out.append(b"data: [DONE]\n\n")
        return out


def _signature_retryable(message: str) -> bool:
    text = (message or "").lower()
    return "signature" in text and "thinking" in text


async def _translated_stream(resp: httpx.Response, model: str, collected: dict | None = None,
                             reply: dict | None = None, public_id: str | None = None):
    translator = _Translator(public_id or fuse_id(model))
    stream_status = "failed"
    try:
        try:
            async for event in _upstream_events(resp):
                out = translator._handle(event)
                if out is None:
                    continue
                if out == b"__FINAL__":
                    stream_status = "complete"
                    break
                if out == b"__ERROR__":
                    # Yielded below, outside the cancel handler: a consumer that
                    # stops at the error frame leaves this stream failed.
                    break
                yield out
        except (UpstreamProtocolError, httpx.HTTPError) as exc:
            translator.error = f"upstream stream failed ({type(exc).__name__})"
        except (GeneratorExit, asyncio.CancelledError):
            stream_status = "cancelled"
            raise
        if stream_status != "complete":
            yield translator._error_chunk(translator.error or "upstream stream ended before a terminal response")
            yield b"data: [DONE]\n\n"
            return
        for piece in translator._final_chunks():
            yield piece
    finally:
        if collected is not None:
            collected.clear()
            collected["stream_status"] = stream_status
            if translator.usage:
                collected.update(translator.settlement(stream_status == "complete"))
        if reply is not None and stream_status == "complete":
            reply.update(translator.reply())
            # Thinking reaches replay through the final chunk's delta. It is
            # not usage: signatures grow with the thought, and once merged into
            # the run's usage frame a long think overflowed USAGE_MAX and
            # failed the turn ("Generation usage limit reached.").
        await resp.aclose()


async def _aggregate(resp: httpx.Response, model: str, reply: dict | None = None,
                     public_id: str | None = None) -> dict:
    translator = _Translator(public_id or fuse_id(model))
    text_parts: list[str] = []
    reasoning_parts: list[str] = []
    terminal = False
    started = False
    status = 502
    try:
        async for event in _upstream_events(resp):
            etype = str(event.get("type") or "")
            if etype not in ("ping", "error"):
                started = True
            if etype == "content_block_delta":
                delta = event.get("delta") if isinstance(event.get("delta"), dict) else {}
                if delta.get("type") == "text_delta" and delta.get("text"):
                    text_parts.append(str(delta["text"]))
                elif delta.get("type") == "thinking_delta" and delta.get("thinking"):
                    reasoning_parts.append(str(delta["thinking"]))
            out = translator._handle(event)
            if out == b"__FINAL__":
                terminal = True
                break
            if out == b"__ERROR__":
                break
    except UPSTREAM_STREAM_ERRORS as exc:
        if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
            status = 504
        translator.error = f"upstream stream failed ({type(exc).__name__})"
    finally:
        await resp.aclose()
    if not terminal and not translator.error:
        translator.error = "upstream stream ended before a terminal response"
    if translator.error:
        # A Messages endpoint can send an explicit refusal as its very
        # first event. After any generation event it is no longer safe to retry.
        usage = interrupted_usage(translator.settlement(False) if translator.usage else {})
        if not started and not translator.usage and translator.error_type in (
            "authentication_error", "permission_error", "rate_limit_error", "overloaded_error",
        ):
            usage = {"failure_phase": "pre_generation"}
        return {"error": {"message": translator.error, "type": translator.error_type or "api_error", "code": status},
                "_fuse_usage": usage}
    if reply is not None:
        reply.update(translator.reply())
    message: dict = {"role": "assistant", "content": "".join(text_parts)}
    if reasoning_parts:
        message["reasoning_content"] = "".join(reasoning_parts)
    if translator.thinking:
        message["claude_thinking"] = translator.thinking
    calls = translator.tool_calls()
    if calls:
        message["tool_calls"] = calls
    body = {
        "id": translator.completion_id,
        "object": "chat.completion",
        "created": translator.created,
        "model": translator.model,
        "choices": [{"index": 0, "message": message, "finish_reason": translator.finish_reason()}],
    }
    if translator.usage:
        usage = translator.settlement(True)
        if reply is not None:
            reply["usage"] = usage
        body["usage"] = {**translator.usage, "usage_status": usage["usage_status"]}
    return body


def _error_fields(raw: str) -> dict:
    """Anthropic's error.type and error.details, for classification."""
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    err = data.get("error") if isinstance(data, dict) else None
    if not isinstance(err, dict):
        return {}
    return {k: err[k] for k in ("type", "details") if err.get(k)}


def _error_message(raw: str) -> str:
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return ""
    if not isinstance(data, dict):
        return ""
    err = data.get("error")
    if isinstance(err, dict):
        return str(err.get("message") or "")[:400]
    return str(data.get("message") or "")[:400]
