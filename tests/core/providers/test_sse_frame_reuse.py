"""The dashboard shares the tap's decoded frames without changing the stream."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import patch

from app import api, secret_guard
from app.chat_generation.consume import consume_round
from app.sources.base import ALIVE_MARK, THINKING_MARK, ChatResult

from ._support import delta, sse


def _consume(*chunks):
    async def stream():
        for chunk in chunks:
            yield chunk

    async def go():
        src = SimpleNamespace(source_id=1, type_id="openai")
        result = ChatResult(status=200, stream=stream())
        return [item async for item in consume_round(result, {"id": 1}, src, "m", "m")]

    with patch.object(secret_guard, "map_for", return_value=secret_guard.SecretMap([])), \
            patch.object(api, "_safe_record_usage") as record:
        events = asyncio.run(go())
    record.assert_called_once()
    return events, record.call_args.kwargs["request_status"]


def test_split_and_batched_frames_are_decoded_once_for_billing_progress_and_output():
    thought = {"choices": [{"delta": {"reasoning_content": "plan"}}]}
    usage = {"choices": [], "usage": {"completion_tokens": 3}}
    body = THINKING_MARK + b"\r\n" + sse(thought, delta("hello"), usage, done=False).replace(b"\n", b"\r\n")
    cut = body.index(b"choices") + 3
    with patch.object(json, "loads", wraps=json.loads) as loads:
        events, status = _consume(body[:cut], body[cut:], ALIVE_MARK + b"\n", b"data: [DONE]")

    decoded = [call.args[0] for call in loads.call_args_list if "choices" in str(call.args[0])]
    assert [json.loads(raw) for raw in decoded] == [thought, delta("hello"), usage]
    assert events[0] == ("out", {"fuse": {"event": "activity", "phase": "model", "thinking": True}})
    assert [frame for kind, frame in events if kind == "out"][1:] == [thought, delta("hello"), usage]
    kind, summary = events[-1]
    assert (kind, summary["content"], summary["reasoning"], status) == ("done", "hello", "plan", "success")
    assert summary["usage"]["completion_tokens"] == 3


def test_scrubbed_error_wins_over_original_and_tail_still_counts():
    error = {"error": {"message": "bad Bearer abcdefghijklmn"}}
    events, status = _consume(sse(delta("partial"), error, done=False), sse({"usage": {"prompt_tokens": 9}}))
    summary = events[-1][1]
    assert summary["error"] == {"error": {"message": "bad Bearer ***"}}
    assert (summary["content"], summary["usage"]["prompt_tokens"], status) == ("partial", 9, "failed")


def test_malformed_and_non_object_lines_do_not_displace_valid_deltas():
    events, status = _consume(b"data: {broken\ndata: []\n" + sse(delta("ok")))
    assert events[0] == ("out", delta("ok"))
    assert events[-1][1]["error"] is None and status == "failed"


def test_a_line_forwarded_in_pieces_at_the_tap_cap_still_arrives_whole():
    first = delta("x" * 120)
    body = sse(first, delta("end"))
    with patch.object(api, "_LINE_CAP", 128):
        events, status = _consume(body[:150], body[150:])
    assert [frame for kind, frame in events if kind == "out"] == [first, delta("end")]
    assert status == "success"
