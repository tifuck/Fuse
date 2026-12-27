import asyncio
import json
import logging
import math
import re
from collections.abc import AsyncIterator
from decimal import ROUND_HALF_UP, Decimal

import httpx


_MAX_USAGE_VALUE = 9_000_000_000_000_000

# Cancel message for a stream read abandoned because the upstream went silent:
# the request failed, it was not cancelled by the client.
STREAM_STALLED = "fuse: upstream stream stalled"


class UpstreamProtocolError(ValueError):
    """An upstream stream broke its protocol: a malformed, invalid or oversized frame."""


# What a provider stream raises for a fault of the upstream or the network:
# transport and socket errors, timeouts, a cut stream, a broken frame. Anything
# else raised while streaming is Fuse's own bug, never a resumable upstream fault.
UPSTREAM_STREAM_ERRORS = (httpx.HTTPError, OSError, EOFError, UpstreamProtocolError)

_SECRET_PATTERNS = (
    (re.compile(r"sk-[A-Za-z0-9_-]{8,}"), "sk-***"),
    (re.compile(r"tm_vk_[0-9a-fA-F]{48}"), "tm_vk_***"),
    (re.compile(r"(?i:bearer)\s+[A-Za-z0-9._~+/=-]{8,}"), "Bearer ***"),
)
_URL_CREDENTIALS = re.compile(r"://[^/\s:@]{1,128}:[^@\s]{1,256}@")


def scrub_secrets(text: str) -> str:
    """Strip anything token-shaped from upstream text before it reaches a client."""
    out = text
    for pattern, repl in _SECRET_PATTERNS:
        out = pattern.sub(repl, out)
    # A bounded URL match can still backtrack 256 characters per scheme.
    return _URL_CREDENTIALS.sub("://***@", out) if "@" in out else out


def _int(v, default: int = 0) -> int:
    if v is None or isinstance(v, bool):
        return default
    try:
        value = int(v)
    except (TypeError, ValueError, OverflowError):
        return default
    return value if abs(value) <= _MAX_USAGE_VALUE else default


def _half_up(value: Decimal) -> int:
    # Money rounds half up: round() on floats goes to the even neighbour and
    # misses halves that binary floats cannot hold (2.5e-06 USD is 2 micros).
    return int(value.to_integral_value(rounding=ROUND_HALF_UP))


def _cost_micros(u: dict) -> int | None:
    # xAI public responses use either nanodollars or 10 billion ticks/USD.
    for key, scale in (("cost_in_nano_usd", 1_000), ("cost_in_usd_ticks", 10_000), ("cost_micros", 1)):
        raw = u.get(key)
        if isinstance(raw, float) and not raw.is_integer():
            continue
        units = _int(raw, default=-1)
        if units >= 0:
            return _half_up(Decimal(units) / scale)
    # estimated_cost: DeepInfra's charge in USD.
    for key in ("cost", "total_cost", "cost_usd", "estimated_cost"):
        if key not in u:
            continue
        v = u.get(key)
        if isinstance(v, bool):
            continue
        if isinstance(v, (int, float)):
            # Compared before float(): an integer past its range raises there.
            if 0 <= v <= _MAX_USAGE_VALUE / 1_000_000:
                return _half_up(Decimal(str(float(v))) * 1_000_000)
            continue
        if isinstance(v, str):
            try:
                amount = float(v)
                if math.isfinite(amount) and 0 <= amount <= _MAX_USAGE_VALUE / 1_000_000:
                    return _half_up(Decimal(str(amount)) * 1_000_000)
            except (ValueError, OverflowError):
                continue
        if not isinstance(v, dict):
            continue
        unit = str(v.get("currency") or v.get("unit") or "").lower()
        if unit not in ("", "usd", "cent", "cents"):
            # Another currency is not dollars: leave the cost unknown.
            continue
        # Venice: a call paid in DIEM (each worth $1 of usage) reports usd 0
        # beside the DIEM it spent.
        paid = [v.get("usd"), v.get("diem")]
        if v.get("diem") is not None and all(
            isinstance(x, (int, float)) and not isinstance(x, bool) and 0 <= x <= _MAX_USAGE_VALUE / 1_000_000
            for x in paid
        ):
            return _half_up((Decimal(str(paid[0])) + Decimal(str(paid[1]))) * 1_000_000)
        for k2 in ("total", "amount", "usd", "total_cost", "value", "val"):
            v2 = v.get(k2)
            if isinstance(v2, bool) or not isinstance(v2, (int, float)):
                continue
            if not 0 <= v2 <= _MAX_USAGE_VALUE / 10_000:
                continue
            if unit in ("cent", "cents"):
                return _half_up(Decimal(str(float(v2))) * 10_000)
            return _half_up(Decimal(str(float(v2))) * 1_000_000)
    return None


def usage_from_obj(obj: dict, *, reasoning_separate: bool = False) -> dict:
    """Normalize Chat Completions or Responses usage.

    prompt/input tokens include cache reads and writes. output_tokens is Fuse's
    canonical generated-token count and always includes reasoning_tokens.
    cache_usage_status records whether the upstream reported the cached /
    cache-write split at all: "known" (a reported zero is a real zero) versus
    "unknown" (no cache fields, so the zeros are placeholders). usage_status
    stays a total-token completeness signal.
    """
    if not isinstance(obj, dict) or not isinstance(obj.get("usage"), dict):
        return {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "output_tokens": 0,
            "visible_tokens": 0,
            "reasoning_tokens": 0,
            "cached_tokens": 0,
            "cache_write_tokens": 0,
            "audio_tokens": 0,
            "image_tokens": 0,
            "total_tokens": 0,
            "cost_micros": None,
            "usage_status": "unknown",
            "cache_usage_status": "unknown",
        }
    u = obj["usage"]
    details_c = u.get("completion_tokens_details") if isinstance(u.get("completion_tokens_details"), dict) else {}
    details_p = u.get("prompt_tokens_details") if isinstance(u.get("prompt_tokens_details"), dict) else {}
    if not details_c and isinstance(u.get("output_tokens_details"), dict):
        details_c = u["output_tokens_details"]
    if not details_p and isinstance(u.get("input_tokens_details"), dict):
        details_p = u["input_tokens_details"]
    prompt = max(0, _int(u.get("prompt_tokens") if u.get("prompt_tokens") is not None else u.get("input_tokens")))
    completion = max(0, _int(u.get("completion_tokens") if u.get("completion_tokens") is not None else u.get("output_tokens")))
    reasoning = max(0, _int(details_c.get("reasoning_tokens") or u.get("reasoning_tokens")))
    # Presence, not truthiness: a reported 0 is a known zero, a missing field
    # is an absent metric that must not be read as "no cache used".
    cache_status = u.get("cache_usage_status")
    if cache_status not in ("known", "unknown", "partial"):
        cache_status = "known" if any(
            details_p.get(key) is not None or u.get(key) is not None
            for key in ("cached_tokens", "cache_write_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
        ) else "unknown"
    nanogpt = obj.get("x_nanogpt_pricing")

    def cache_count(key: str, anthropic: str) -> int:
        # Anthropic-style counts are authoritative for NanoGPT, otherwise a fallback.
        if isinstance(nanogpt, dict) and u.get(anthropic) is not None:
            raw = u[anthropic]
        elif details_p.get(key) is not None:
            raw = details_p[key]
        else:
            raw = u[key] if u.get(key) is not None else u.get(anthropic)
        return max(0, _int(raw))

    cached = cache_count("cached_tokens", "cache_read_input_tokens")
    cache_write = cache_count("cache_write_tokens", "cache_creation_input_tokens")
    cached = min(cached, prompt)
    cache_write = min(cache_write, max(prompt - cached, 0))
    audio = min(
        max(0, _int(details_p.get("audio_tokens")))
        + max(0, _int(details_c.get("audio_tokens"))),
        _MAX_USAGE_VALUE,
    )
    image = max(0, _int(details_p.get("image_tokens") or u.get("image_tokens")))
    total = max(0, _int(u.get("total_tokens")))
    # OpenAI folds reasoning into completion_tokens. xAI reports them as
    # disjoint (visible completion + reasoning). Detect that even when the
    # caller did not pass reasoning_separate, so stream taps stay correct.
    # A reported total is the provider's own statement of which it is, so it
    # outranks both the caller's hint and the reasoning > completion guess
    # (Kimi, OpenRouter and MiMo report total = prompt + completion with
    # reasoning inside completion; adding it again double-counts output).
    disjoint = reasoning_separate
    if reasoning:
        if total and total == prompt + completion + reasoning:
            disjoint = True
        elif total and total == prompt + completion:
            disjoint = False
        elif not disjoint and reasoning > completion:
            disjoint = True
    output = min(completion + reasoning, _MAX_USAGE_VALUE) if disjoint else max(completion, reasoning)
    visible = completion if disjoint else max(completion - reasoning, 0)
    if not total:
        total = min(prompt + output, _MAX_USAGE_VALUE)
    # Some xAI schemas expose visible completion + separate reasoning while
    # documenting total_tokens as authoritative. Preserve any extra generated
    # tokens represented by that total.
    if total > prompt + output:
        output = total - prompt
    total = max(total, min(prompt + output, _MAX_USAGE_VALUE))
    reported_cost = _cost_micros(u)
    if reported_cost is None:
        reported_cost = _cost_micros(obj)
    if isinstance(nanogpt, dict):
        if reported_cost is None:
            reported_cost = _cost_micros(nanogpt)
        # NanoGPT reports 0 for subscription-covered calls: leave those to the
        # price estimate (API equivalent), as for every other pool.
        if reported_cost == 0:
            reported_cost = None
    # OpenCode reports cost 0 for Go usage within its limits (billing_source
    # go, go-plus): the same subscription case. Its list_cost is that usage
    # at the model's price (peak hours and long context included).
    opencode = u.get("opencode")
    source = str(opencode.get("billing_source") or "") if isinstance(opencode, dict) else ""
    if source.startswith("go"):
        reported_cost = _cost_micros({"cost": opencode.get("list_cost")})
    usage = {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "output_tokens": output,
        "visible_tokens": visible,
        "reasoning_tokens": reasoning,
        "cached_tokens": cached,
        "cache_write_tokens": cache_write,
        "audio_tokens": audio,
        "image_tokens": image,
        "total_tokens": total,
        "cost_micros": reported_cost,
        "usage_status": "complete" if u else "unknown",
        "cache_usage_status": cache_status,
    }
    if source == "balance" or source.startswith("go"):
        usage["billing_lane"] = "paid" if source == "balance" else "subscription"
    # A rounded-down debit or a BYOK call is not evidence of an included request.
    if reported_cost == 0:
        if u.get("billing_source") == "byok":
            usage["byok"] = True
        if isinstance(u.get("cost"), (int, float, str)):
            try:
                if float(u["cost"]) > 0:
                    usage["submicro_charge"] = True
            except (ValueError, OverflowError):
                pass
    return usage


def transport_phase(exc: httpx.HTTPError) -> str:
    """Only failure to acquire or open a connection proves no request went out."""
    if isinstance(exc, (httpx.PoolTimeout, httpx.ConnectTimeout, httpx.ConnectError)):
        return "pre_generation"
    return "request_sent"


def interrupted_usage(usage: dict) -> dict:
    """A generation accepted upstream but cut off before its final accounting."""
    if usage:
        return {**usage, "usage_status": "partial", "failure_phase": "response_received"}
    return {"failure_phase": "response_received"}


def failed_finish(reason) -> bool:
    return str(reason or "").strip().lower() in ("error", "network_error")


def completion_error(obj: dict) -> dict | None:
    """An explicit failure inside an HTTP 200 completion or SSE frame."""
    if obj.get("error"):
        return obj
    choices = obj.get("choices")
    if isinstance(choices, list):
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            if choice.get("error"):
                return {"error": choice["error"]}
            if failed_finish(choice.get("finish_reason")):
                return {"error": {"message": "upstream error", "code": 502}}
    return None


class UsageStream:
    """Async iterator that carries a mutable usage dict. CPython async generators
    reject arbitrary attributes, so ChatResult.stream cannot hang usage on gen itself.
    """

    def __init__(self, agen, usage: dict, on_close=None, hints: dict | None = None, cleanup=()):
        self._agen = agen
        self.usage = usage
        # Live non-usage signals from a translating source, e.g. the name of a
        # tool call it is still assembling ("tool_call"). Never billed.
        self.hints = hints if hints is not None else {}
        self._on_close = on_close
        # Async closers for what agen's finally releases (the upstream
        # response, an inner stream). A generator closed before its first
        # chunk never runs its finally, so aclose() runs these instead.
        self._cleanup = cleanup
        self._closed = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        # From the first read on, the generator's finally owns cleanup.
        self._cleanup = ()
        try:
            return await self._agen.__anext__()
        except BaseException:
            await self._finish()
            raise

    async def _finish(self):
        if self._closed:
            return
        self._closed = True
        if self._on_close is not None:
            result = self._on_close()
            if hasattr(result, "__await__"):
                await result

    async def aclose(self):
        try:
            cleanup, self._cleanup = self._cleanup, ()
            close = getattr(self._agen, "aclose", None)
            if close is not None:
                await close()
            for close in cleanup:
                if close is not None:
                    await close()
        finally:
            await self._finish()


def merge_usage(parsed: dict, extra: dict | None) -> dict:
    """Merge one request's cumulative stream usage without freezing early counts."""
    if not extra:
        return parsed or {}
    if not parsed or not any(v for v in parsed.values() if v):
        return dict(extra)
    merged = dict(parsed)
    for key, value in extra.items():
        if key.endswith("_tokens"):
            # Some compatible providers emit usage before the final frame.
            # These are cumulative snapshots, not additive billing deltas.
            merged[key] = max(0, _int(merged.get(key)), _int(value))
            continue
        if key in ("cost_micros", "billing_lane"):
            # Charges are cumulative snapshots too. A later explicit zero
            # can correct a preliminary charge; an absent cost cannot.
            if value is not None:
                merged[key] = value
            continue
        if key == "usage_status":
            if value == "complete" or not merged.get(key):
                merged[key] = value
            continue
        if key == "cache_usage_status":
            # Once one frame reported the cache split, later frames without
            # it must not downgrade the request back to unknown.
            if value == "known" or not merged.get(key):
                merged[key] = value
            continue
        if value and not merged.get(key):
            merged[key] = value
    prompt = _int(merged.get("prompt_tokens"))
    if prompt and "total_tokens" in merged:
        # A frame without a prompt can mistake the entire cumulative total
        # for output. Infer the remainder only against the combined prompt.
        total = _int(merged["total_tokens"])
        output = max(0, total - prompt)
        for row in (parsed, extra):
            generated = _int(row.get("output_tokens"))
            completion, reasoning = _int(row.get("completion_tokens")), _int(row.get("reasoning_tokens"))
            if (not row.get("prompt_tokens") and row.get("completion_tokens") is not None
                    and generated == row.get("total_tokens") and generated > completion + reasoning):
                generated = max(completion, reasoning)
            output = max(output, generated, completion, reasoning)
        merged["output_tokens"] = output
        merged["total_tokens"] = max(total, min(_MAX_USAGE_VALUE, prompt + output))
    # Until the reasoning split arrives, all completion tokens look visible.
    if "visible_tokens" in merged and "output_tokens" in merged:
        remaining = max(0, _int(merged["output_tokens"]) - _int(merged.get("reasoning_tokens")))
        merged["visible_tokens"] = min(_int(merged["visible_tokens"]), remaining)
    return merged


def trailing_usage(lines, usage: dict, *, reasoning_separate: bool) -> dict:
    """Keep usage already buffered after [DONE], without another upstream read."""
    for line in lines:
        if not line.strip().startswith(b"data:"):
            continue
        try:
            obj = json.loads(line.strip()[5:])
        except (ValueError, RecursionError):
            continue
        if isinstance(obj, dict) and isinstance(obj.get("usage"), dict) and obj["usage"]:
            usage = merge_usage(usage, usage_from_obj(obj, reasoning_separate=reasoning_separate))
    return usage


async def read_rejection(resp: httpx.Response) -> bytes:
    """A lost error body must not turn a known rejection into a retryable 502."""
    from .sources.http_pool import read_error_body

    try:
        async with asyncio.timeout(10):
            return await read_error_body(resp)
    except (httpx.HTTPError, OSError, EOFError) as exc:
        logging.getLogger(__name__).warning("Could not read upstream HTTP %s rejection body (%s)",
                                            resp.status_code, type(exc).__name__)
        return b""


def _error_object(status: int, raw: bytes, headers=None) -> dict:
    """Upstream error body as an error object. Keeps the upstream status: an
    HTML 413/400 page is still the request's fault, not a retryable 502.
    Rate-limit/reset headers ride along under `_fuse_headers` for
    provider_errors; api.invoke_chat strips them before anything is relayed."""
    try:
        obj = json.loads(raw)
    except (ValueError, RecursionError):
        obj = None
    if not isinstance(obj, dict):
        text = raw.decode("utf-8", errors="replace").strip() if isinstance(raw, (bytes, bytearray)) else ""
        if text.lstrip().startswith("<"):
            text = ""
        obj = {"error": {"message": scrub_secrets(text)[:500] or f"upstream returned HTTP {status}"}}
    kept = _rate_headers(headers)
    if kept:
        obj["_fuse_headers"] = kept
    return obj


def _rate_headers(headers) -> dict:
    from .provider_errors import keep_headers

    # Retry-After already travels in the returned response headers.
    kept = keep_headers(headers) if headers is not None else {}
    kept.pop("retry-after", None)
    return kept


def _json_body(payload: dict) -> bytes:
    """The bytes httpx sends for json=payload (httpx 0.28's encoding)."""
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _json_request(client: httpx.AsyncClient, url: str, content: bytes, headers: dict) -> httpx.Request:
    """A POST carrying _json_body bytes, with the headers json= would set."""
    req = client.build_request("POST", url, content=content, headers=headers)
    req.headers.setdefault("Content-Type", "application/json")
    return req


# A whole (non-streamed) completion; a streamed one is read frame by frame.
RESPONSE_BODY_MAX = 32 * 1024 * 1024


def _chat_failure(status: int, message: str, phase: str, usage: dict | None = None) -> tuple:
    return status, {"error": {
        "message": message, "failure_phase": phase, "retryable": phase == "pre_generation",
    }}, None, {**(usage or {}), "failure_phase": phase}, {}


async def openai_chat(
    client: httpx.AsyncClient,
    url: str,
    headers: dict,
    body: dict,
    *,
    close_client: bool = False,
    reasoning_separate: bool = False,
    on_response=None,
) -> tuple[int, dict | None, AsyncIterator[bytes] | None, dict, dict[str, str]]:
    """POST chat/completions with normalized transport/protocol failures.

    on_response(resp) sees the upstream response as soon as its headers
    arrive, for per-request capture on a shared client."""
    payload = dict(body)
    stream = bool(payload.get("stream"))
    if stream:
        opts = payload.get("stream_options")
        if not isinstance(opts, dict):
            opts = {}
        opts["include_usage"] = True
        payload["stream_options"] = opts

    if stream:
        # A long transcript takes a while to encode: off the event loop.
        req = _json_request(client, url, await asyncio.to_thread(_json_body, payload), headers)
        try:
            resp = await client.send(req, stream=True)
        except httpx.TimeoutException as exc:
            if close_client:
                await client.aclose()
            return _chat_failure(504, f"upstream timeout ({type(exc).__name__})",
                                 transport_phase(exc))
        except httpx.HTTPError as exc:
            if close_client:
                await client.aclose()
            return _chat_failure(502, f"upstream transport failure ({type(exc).__name__})",
                                 transport_phase(exc))
        if on_response is not None:
            on_response(resp)
        if resp.status_code != 200:
            safe_headers = {}
            if resp.headers.get("retry-after"):
                safe_headers["Retry-After"] = resp.headers["retry-after"][:128]
            try:
                err = await read_rejection(resp)
            finally:
                await resp.aclose()
                if close_client:
                    await client.aclose()
            return resp.status_code, _error_object(resp.status_code, err, resp.headers), None, {}, safe_headers

        collected: dict = {}

        async def close_upstream() -> None:
            await resp.aclose()
            if close_client:
                await client.aclose()

        async def gen() -> AsyncIterator[bytes]:
            buf = b""

            done = False

            def inspect(line: bytes) -> None:
                nonlocal done
                text = line.decode(errors="replace").strip()
                if not text.startswith("data:"):
                    return
                data = text[5:].strip()
                if not data:
                    return
                if data == "[DONE]":
                    done = True
                    if collected.get("stream_status") != "failed":
                        collected["stream_status"] = "complete"
                    return
                try:
                    obj = json.loads(data)
                except (ValueError, RecursionError) as exc:
                    collected["stream_status"] = "failed"
                    raise UpstreamProtocolError("upstream sent malformed SSE JSON") from exc
                if not isinstance(obj, dict):
                    collected["stream_status"] = "failed"
                    raise UpstreamProtocolError("upstream sent an invalid SSE object")
                if completion_error(obj):
                    collected["stream_status"] = "failed"
                elif isinstance(obj.get("provider"), str):
                    # Who served it (OpenRouter): its sticky-provider pin.
                    collected["provider_name"] = obj["provider"][:64]
                # Only frames that carry a usage dict update the counts; a
                # later delta frame must not zero what an earlier usage frame
                # reported.
                if isinstance(obj.get("usage"), dict) and obj["usage"]:
                    collected.update(merge_usage(collected, usage_from_obj(obj, reasoning_separate=reasoning_separate)))

            try:
                async for chunk in resp.aiter_bytes():
                    buf += chunk
                    # Inspect complete lines first: a capped chunk may still
                    # carry the usage and [DONE] frames after a huge one. The
                    # remainder holds no newline, so only this chunk can end one.
                    if b"\n" in chunk:
                        end = len(chunk) - len(buf)
                        *lines, buf = buf.split(b"\n")
                        for i, line in enumerate(lines):
                            end += len(line) + 1
                            inspect(line)
                            if done:
                                collected.update(trailing_usage(lines[i + 1:], collected,
                                                                reasoning_separate=reasoning_separate))
                                yield chunk[:end] + b"\n"
                                return
                    if len(buf) > 1_048_576:
                        buf = b""
                    yield chunk
                if buf.strip():
                    inspect(buf)
                if collected.get("stream_status") != "complete":
                    collected["stream_status"] = "failed"
            finally:
                await close_upstream()

        # Same dict the generator mutates. Pool sources wrap this for sticky
        # cache routing; returning {} here dropped stream usage and skipped bind.
        return 200, None, UsageStream(gen(), collected, cleanup=(close_upstream,)), collected, {}

    try:
        content = await asyncio.to_thread(_json_body, payload)
        try:
            resp = await client.send(_json_request(client, url, content, headers), stream=True)
        except httpx.TimeoutException as exc:
            return _chat_failure(504, f"upstream timeout ({type(exc).__name__})",
                                 transport_phase(exc))
        except httpx.HTTPError as exc:
            return _chat_failure(502, f"upstream transport failure ({type(exc).__name__})",
                                 transport_phase(exc))
        try:
            if on_response is not None:
                on_response(resp)
            if resp.status_code != 200:
                safe_headers = {}
                if resp.headers.get("retry-after"):
                    safe_headers["Retry-After"] = resp.headers["retry-after"][:128]
                err = await read_rejection(resp)
                return resp.status_code, _error_object(resp.status_code, err, resp.headers), None, {}, safe_headers
            raw = bytearray()
            async for chunk in resp.aiter_bytes():
                raw += chunk
                if len(raw) > RESPONSE_BODY_MAX:
                    return _chat_failure(502, "upstream response is too large", "response_received")
        except httpx.TimeoutException as exc:
            return _chat_failure(504, f"upstream timeout ({type(exc).__name__})", "request_sent")
        except httpx.HTTPError as exc:
            return _chat_failure(502, f"upstream transport failure ({type(exc).__name__})", "request_sent")
        finally:
            await resp.aclose()
        try:
            obj = json.loads(raw)
        except (ValueError, RecursionError):
            return _chat_failure(502, "upstream returned non-JSON data", "response_received")
        if not isinstance(obj, dict):
            return _chat_failure(502, "upstream returned an invalid JSON schema", "response_received")
        # Before the shape checks: a malformed body can still report tokens
        # and cost the upstream billed, and those must be recorded.
        usage = usage_from_obj(obj, reasoning_separate=reasoning_separate)
        try:
            # json.loads accepts nonfinite floats and lone surrogates; the
            # public JSON response cannot encode either.
            _json_body(obj)
        except (ValueError, RecursionError):
            return _chat_failure(502, "upstream returned invalid JSON values", "response_received", usage)
        if resp.status_code == 200:
            error = completion_error(obj)
            if error:
                return 502, error, None, {**usage, "failure_phase": "response_received"}, {}
            choices = obj.get("choices")
            if not isinstance(choices, list) or not choices or not all(isinstance(choice, dict) for choice in choices):
                return _chat_failure(502, "upstream response has invalid choices", "response_received", usage)
            if any(
                not isinstance(choice.get("message"), dict)
                for choice in choices
            ):
                return _chat_failure(502, "upstream response has an invalid message", "response_received", usage)
        safe_headers = {}
        if resp.headers.get("retry-after"):
            safe_headers["Retry-After"] = resp.headers["retry-after"][:128]
        return resp.status_code, obj, None, usage, safe_headers
    finally:
        if close_client:
            await client.aclose()
