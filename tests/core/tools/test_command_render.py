"""How a command job reads to the model and the UI (app/command_render.py).

Pure functions over a job record: no host, no database, no clock (the one
clock read is replaced). Records are built the way command_jobs builds them:
output goes through command_jobs._append_out, which keeps the first
OUT_HEAD_CHARS, a rolling tail of OUT_TAIL_CHARS and the count of every
character received.

The contract: a finished job's body is the whole output when head and tail
cover it, else head + a gap marker + tail whose count, with the shown text,
accounts for every character; a count that is not exact is labelled, never
passed off as complete; the envelope names only what the model can act on;
and the result always fits the runtime's per-result clip.
"""
import copy
import re
from types import SimpleNamespace

import pytest

from app import command_jobs, command_render
from app.chat_generation.tool_jobs import TOOL_RESULT_CHARS

HEAD, KEPT, SHOWN = command_jobs.OUT_HEAD_CHARS, command_jobs.OUT_TAIL_CHARS, command_render.MODEL_TAIL_CHARS
BACKGROUND = command_jobs.BACKGROUND_DEFAULT_MS
GAP = re.compile(r"\n\[\.\.\. (\d+) characters of output omitted \.\.\.\]\n")
LINES = "".join(f"line {i}\n" for i in range(5000))


def finished(output="", *, chunk=None, **fields):
    """A completed foreground job that received `output` (in `chunk`-sized pieces)."""
    rec = {"id": "job_1", "status": "completed", "exit_code": 0, "out": "", "out_chars": 0}
    step = chunk or max(1, len(output))
    for start in range(0, len(output), step):
        command_jobs._append_out(rec, output[start:start + step])
    rec.update(fields)
    return rec


def stored(output, **fields):
    """The same job read back from the database: the retained tail and the count, no head."""
    return {"id": "job_1", "status": "completed", "exit_code": 0, "out": output[-KEPT:], "out_chars": len(output), **fields}


def meta_and_body(rec, **options):
    text, _ = command_jobs.render(rec, **options)
    meta, body = text.split("\n\n", 1)
    return meta.split("\n"), body


def body_of(rec):
    return meta_and_body(rec)[1]


def trace_of(rec, **options):
    return command_jobs.render(rec, **options)[1]


@pytest.fixture
def clock(monkeypatch):
    """The renderer's monotonic clock, stopped at 100 s."""
    monkeypatch.setattr(command_render, "time", SimpleNamespace(monotonic=lambda: 100.0))


# --- output_fields: what is retained, and how sure the count is ---------------

@pytest.mark.parametrize("rec, mode, chars, exact, truncated, start", [
    pytest.param({}, "partial", 0, False, False, None, id="nothing_recorded"),
    pytest.param({"out": None, "out_chars": None}, "partial", 0, False, False, None, id="nulls"),
    pytest.param({"out": "", "out_chars": 0}, "full", 0, True, False, 0, id="empty_and_counted"),
    pytest.param({"out": "abc", "out_chars": 3}, "full", 3, True, False, 0, id="all_retained"),
    pytest.param({"out": "abc", "out_chars": 10}, "tail", 10, True, True, 7, id="tail_retained"),
    pytest.param({"out": "abc"}, "partial", 3, False, False, None, id="count_missing"),
    pytest.param({"out": "abc", "out_chars": 10, "output_incomplete": True}, "partial", 10, False, True, None,
                 id="count_is_a_lower_bound"),
    pytest.param({"out": "abc", "out_chars": 1}, "full", 3, True, False, 0, id="count_below_retained"),
    pytest.param({"out": "abc", "out_chars": -4}, "full", 3, True, False, 0, id="negative_count"),
    pytest.param({"out": "日本😀", "out_chars": 3}, "full", 3, True, False, 0, id="characters_not_bytes"),
])
def test_output_fields(rec, mode, chars, exact, truncated, start):
    fields = command_jobs.output_fields(rec)

    assert fields == {
        "output": rec.get("out") or "", "output_chars": chars, "output_chars_exact": exact,
        "output_retained_chars": len(rec.get("out") or ""), "truncated": truncated,
        "output_mode": mode, "output_start": start,
    }


# --- call_timeout_ms: the deadline a running row names -------------------------

@pytest.mark.parametrize("rec, shown", [
    pytest.param({}, None, id="missing"),
    pytest.param({"timeout_ms": None}, None, id="null"),
    pytest.param({"timeout_ms": 0}, None, id="zero"),
    pytest.param({"timeout_ms": BACKGROUND + 120_000}, 120_000, id="foreground_shows_its_wait"),
    pytest.param({"timeout_ms": BACKGROUND + 1_001}, 1_001, id="foreground_just_over_the_floor"),
    pytest.param({"timeout_ms": BACKGROUND + 1_000}, 1_000, id="foreground_at_the_floor"),
    pytest.param({"timeout_ms": BACKGROUND}, 1_000, id="foreground_with_no_wait_left"),
    pytest.param({"timeout_ms": 5_000}, 1_000, id="foreground_below_the_background_budget"),
    pytest.param({"timeout_ms": 5_000, "background": True}, 5_000, id="background_is_the_deadline"),
    pytest.param({"timeout_ms": BACKGROUND + 120_000, "background": 1}, BACKGROUND + 120_000, id="moved_to_background"),
    pytest.param({"timeout_ms": 300_000, "kind": "monitor"}, 300_000, id="monitor_is_its_watch"),
])
def test_call_timeout_ms(rec, shown):
    assert command_jobs.call_timeout_ms(rec) == shown


# --- the body of a finished job ----------------------------------------------

@pytest.mark.parametrize("output", ["", None])
def test_body_says_no_output_when_output_is_empty(output):
    assert body_of({"id": "job_1", "status": "completed", "exit_code": 0, "out": output, "out_chars": 0}) == "(no output)"


@pytest.mark.parametrize("size", [1, HEAD - 1, HEAD, HEAD + 1, SHOWN - 1, SHOWN, SHOWN + 1, HEAD + SHOWN - 1, HEAD + SHOWN])
def test_body_is_the_whole_output_when_head_and_tail_cover_it(size):
    output = LINES[:size]

    assert body_of(finished(output)) == output


def test_one_character_past_head_plus_tail_opens_a_gap_of_one():
    output = ("0123456789" * 1601)[:HEAD + SHOWN + 1]

    assert body_of(finished(output)) == output[:HEAD] + "\n[... 1 characters of output omitted ...]\n" + output[-SHOWN:]


def test_gap_in_line_output_cuts_on_line_boundaries_and_counts_every_hidden_character():
    body = body_of(finished(LINES))

    head, omitted, tail = GAP.split(body)
    assert LINES.startswith(head + "\n") and LINES.endswith("\n" + tail)
    # The newline on each side of the gap became the marker's own line break.
    assert len(head) + 1 + int(omitted) + 1 + len(tail) == len(LINES)


@pytest.mark.parametrize("output, head, omitted, tail", [
    pytest.param("a" * 3990 + "\n" + "b" * 20_000, "a" * 3990, 8_000, "b" * SHOWN, id="newline_only_near_the_head_cut"),
    pytest.param("a" * 100 + "\n" + "b" * 30_000, "a" * 100 + "\n" + "b" * 3899, 14_101, "b" * SHOWN,
                 id="newline_far_from_the_head_cut"),
    pytest.param("a" * 20_000 + "\n" + "b" * 11_990, "a" * HEAD, 16_000, "b" * 11_990, id="newline_only_near_the_tail_cut"),
    pytest.param("a" * 20_000 + "\n" + "b" * 11_999, "a" * HEAD, 16_000, "b" * 11_999, id="tail_starts_with_the_newline"),
    pytest.param("😀" * 20_000, "😀" * HEAD, 4_000, "😀" * SHOWN, id="counts_characters_not_bytes"),
])
def test_gap_count_for_output_with_few_line_breaks(output, head, omitted, tail):
    assert body_of(finished(output)) == f"{head}\n[... {omitted} characters of output omitted ...]\n{tail}"


def test_body_does_not_depend_on_how_the_output_arrived():
    assert body_of(finished(LINES, chunk=7)) == body_of(finished(LINES))


def test_inexact_total_labels_the_gap_and_changes_nothing_else():
    assert body_of(finished(LINES, output_incomplete=True)) == "[Output truncated; total unknown]\n" + body_of(finished(LINES))


def test_short_output_flagged_incomplete_is_shown_as_is():
    assert body_of(finished("partial\n", output_incomplete=True)) == "partial\n"


@pytest.mark.parametrize("size, labelled", [(SHOWN, False), (SHOWN + 1, True), (KEPT, True), (KEPT + 1, True)])
def test_stored_job_shows_its_last_part_and_says_so_only_when_text_is_missing(size, labelled):
    output = LINES[:size]

    label = "[Output truncated; showing the last part]\n" if labelled else ""
    assert body_of(stored(output)) == label + output[-SHOWN:]


def test_stored_job_without_a_count_says_the_total_is_unknown():
    output = LINES[:SHOWN + 1]

    assert body_of(stored(output, out_chars=None)) == "[Output truncated; total unknown]\n" + output[-SHOWN:]


def test_largest_result_fits_the_per_result_clip():
    rec = finished(
        "x" * 200_000, kind="monitor", background=True, status="timed_out", output_incomplete=True, host="h" * 64,
        timeout_ms=command_jobs.BACKGROUND_MAX_MS, duration_ms=command_jobs.BACKGROUND_MAX_MS, event_count=10 ** 9,
        error="e" * 5000, url="u" * 5000, err="s" * 5000, source="command",
    )

    text, _ = command_jobs.render(rec)

    assert len(text) <= TOOL_RESULT_CHARS


# --- the envelope of a finished job -------------------------------------------

def test_foreground_result_is_status_exit_code_and_output_only():
    assert command_jobs.render(finished("hi\n"))[0] == "status: completed\nexit_code: 0\n\nhi\n"


def test_exit_code_zero_is_reported_as_zero():
    rec = finished("ok\n", exit_code=0)

    assert "exit_code: 0" in meta_and_body(rec)[0] and trace_of(rec)["exit_code"] == 0


def test_missing_exit_code_reads_unknown():
    rec = finished("ok\n", exit_code=None)

    assert "exit_code: unknown" in meta_and_body(rec)[0] and trace_of(rec)["exit_code"] is None


@pytest.mark.parametrize("status, shown", [
    ("completed", "done"), ("timed_out", "error"), ("cancelled", "interrupted"),
    ("interrupted", "interrupted"), ("lost", "interrupted"),
])
def test_terminal_status_maps_to_the_row_status(status, shown):
    trace = trace_of(finished("out\n", status=status))

    assert (trace["status"], trace["state"]) == (shown, status)


@pytest.mark.parametrize("status", ["timed_out", "cancelled", "interrupted", "lost"])
def test_exit_code_is_named_only_for_a_completed_job(status):
    meta, _ = meta_and_body(finished("out\n", status=status, exit_code=None))

    assert meta == [f"status: {status}"]


def test_duration_zero_is_reported():
    rec = finished(duration_ms=0)

    assert "duration_ms: 0" in meta_and_body(rec)[0] and trace_of(rec)["duration_ms"] == 0


def test_duration_is_left_out_when_unknown():
    assert not any(line.startswith("duration_ms") for line in meta_and_body(finished())[0])


@pytest.mark.parametrize("fields, named", [({}, False), ({"background": True}, True), ({"kind": "monitor"}, True)])
def test_id_is_named_only_when_the_model_was_handed_one(fields, named):
    assert ("id: job_1" in meta_and_body(finished(**fields))[0]) is named


def test_timeout_is_named_when_it_ended_the_job():
    rec = finished(status="timed_out", timeout_ms=5000)

    assert "timeout_ms: 5000" in meta_and_body(rec)[0] and trace_of(rec)["error"] == "timed out after 5000ms"


def test_timeout_is_not_named_when_the_job_completed():
    assert not any(line.startswith("timeout_ms") for line in meta_and_body(finished(timeout_ms=5000))[0])


def test_timed_out_job_keeps_its_own_error():
    assert trace_of(finished(status="timed_out", timeout_ms=5000, error="execution deadline"))["error"] == "execution deadline"


def test_long_error_is_cut_for_the_model_and_the_row():
    rec = finished(status="interrupted", error="e" * 1000)

    assert "error: " + "e" * 300 in meta_and_body(rec)[0] and trace_of(rec)["error"] == "e" * 400


def test_completed_row_carries_no_error():
    assert trace_of(finished(error="leftover"))["error"] == ""


@pytest.mark.parametrize("host, options, prefix", [
    ("box", {}, "From host box:\nstatus: completed"),
    ("box", {"host_label": False}, "status: completed"),
    ("", {}, "status: completed"),
])
def test_host_label_opens_the_result_only_for_a_named_host(host, options, prefix):
    text, trace = command_jobs.render(finished(host=host), **options)

    assert text.startswith(prefix) and trace["host"] == host


@pytest.mark.parametrize("kind, tool, name", [
    ("", "run_terminal_command", "run_terminal_command"), ("", "kill_command", "kill_command"),
    ("monitor", "run_terminal_command", "monitor"), ("monitor", "monitor", "monitor"),
    ("monitor", "get_command_output", "get_command_output"), ("monitor", "kill_command", "kill_command"),
])
def test_row_is_named_for_the_tool_that_asked(kind, tool, name):
    assert trace_of(finished(kind=kind), tool=tool)["name"] == name


def test_row_cuts_an_oversized_command_and_cwd():
    trace = trace_of(finished(command="c" * 8001, cwd="/" + "d" * 400))

    assert (trace["command"], trace["cwd"]) == ("c" * 8000, "/" + "d" * 399)


def test_row_preview_is_the_start_of_the_output():
    assert trace_of(finished("\n  " + "p" * 900 + "\n"))["preview"] == "p" * 800


def test_row_preview_of_blank_output_is_the_status():
    assert trace_of(finished(" \n\t\n", status="cancelled"))["preview"] == "cancelled"


def test_row_ids_are_one_string():
    trace = trace_of(finished(id=7))

    assert (trace["id"], trace["command_id"], trace["child_id"]) == ("7", "7", "7")


@pytest.mark.parametrize("stored_value, shown", [(None, None), (0, False), (1, True)])
def test_unconfirmed_termination_is_not_reported_as_unknown(stored_value, shown):
    assert trace_of(finished(termination_confirmed=stored_value))["termination_confirmed"] is shown


@pytest.mark.parametrize("description, shown", [("  Run\n the\ttests ", "Run the tests"), ("   ", None), (None, None)])
def test_row_description_is_one_clean_line_or_absent(description, shown):
    assert trace_of(finished(description=description)).get("description") == shown


def test_row_reports_the_retained_output_whole_with_its_counts():
    trace = trace_of(finished(LINES))

    assert trace["output"] == LINES[-KEPT:] and trace["output_chars"] == len(LINES)
    assert (trace["output_mode"], trace["truncated"], trace["output_start"]) == ("tail", True, len(LINES) - KEPT)


def test_rendering_twice_gives_the_same_result_and_leaves_the_record_alone():
    rec = finished(LINES, kind="monitor", err="warn\n", description="Watch the log", duration_ms=12)
    before = copy.deepcopy(rec)

    assert command_jobs.render(rec) == command_jobs.render(rec) and rec == before


# --- monitors -------------------------------------------------------------------

def test_finished_monitor_names_its_events_source_and_stderr():
    rec = finished(kind="monitor", event_count=3, source="ws", url="wss://feed.invalid/x", err="  refused\n")

    text, trace = command_jobs.render(rec)

    assert text == ("status: completed\nid: job_1\nexit_code: 0\nevents: 3\nsource: ws\nurl: wss://feed.invalid/x"
                    "\n\n(no output)\n\n[stderr]\nrefused")
    assert (trace["preview"], trace["event_count"], trace["summary"]) == ("3 events", 3, "3 events · stderr retained")


def test_monitor_without_counts_reads_zero_events_from_a_command():
    rec = finished(kind="monitor", status="cancelled")

    meta, _ = meta_and_body(rec)
    trace = trace_of(rec)

    assert meta[-2:] == ["events: 0", "source: command"]
    assert (trace["preview"], trace["source"], trace["max_events"]) == ("0 events · cancelled", "command", 1)
    assert "summary" not in trace


def test_monitor_stderr_is_cut_to_its_end():
    text, _ = command_jobs.render(finished(kind="monitor", err="a" * 100 + "b" * 800))

    assert text.endswith("[stderr]\n" + "b" * 800)


def test_stderr_of_a_plain_command_is_not_appended():
    assert "[stderr]" not in command_jobs.render(finished("out\n", err="boom"))[0]


def test_monitor_row_cuts_its_url_and_pattern():
    trace = trace_of(finished(kind="monitor", url="u" * 3000, pattern="p" * 300))

    assert (trace["url"], trace["pattern"], trace["source"]) == ("u" * 2000, "p" * 200, "ws")


# --- a job that is still running ---------------------------------------------

def running(**fields):
    return {"id": "job_1", "status": "running", "started": 95.0, "timeout_ms": 600_000, "background": True, **fields}


def test_running_background_job_reads_status_id_elapsed_and_recent_output(clock):
    text, trace = command_jobs.render(running(out="  building\n"))

    assert text.startswith(
        "status: running\nbackground: true\nid: job_1\nelapsed_ms: 5000\ntimeout_ms: 600000\n\nrecent output:\nbuilding\n")
    assert "Do not re-run this command." in text
    assert (trace["status"], trace["state"], trace["elapsed_ms"], trace["preview"]) == ("running", "running", 5000, "building")


@pytest.mark.parametrize("status", [None, "", "running"])
def test_job_without_a_status_is_running(status, clock):
    text, trace = command_jobs.render(running(status=status))

    assert text.startswith("status: running\n") and (trace["status"], trace["state"]) == ("running", "running")


def test_running_job_that_never_started_has_zero_elapsed(clock):
    text, trace = command_jobs.render(running(started=None))

    assert "elapsed_ms: 0\n" in text and trace["elapsed_ms"] == 0


@pytest.mark.parametrize("output", ["", None, " \n\n"])
def test_running_job_with_no_output_yet_shows_no_recent_output(output, clock):
    text, trace = command_jobs.render(running(out=output))

    assert "recent output" not in text and trace["preview"] == ""


def test_running_job_shows_only_the_end_of_its_output(clock):
    text, trace = command_jobs.render(running(out="a" * 100 + "b" * command_render.RUNNING_TAIL_CHARS + "\n"))

    assert "recent output:\n" + "b" * command_render.RUNNING_TAIL_CHARS + "\n" in text and "a" * 100 not in text
    assert trace["preview"] == "b" * 800


def test_running_foreground_row_names_its_wait_not_the_kill_budget(clock):
    trace = trace_of(running(background=False, timeout_ms=BACKGROUND + 120_000))

    assert trace["timeout_ms"] == 120_000 and trace["background"] is False


def test_cancelling_job_says_termination_is_unconfirmed_and_nothing_about_completion(clock):
    text, trace = command_jobs.render(running(status="cancelling"))

    assert text.endswith("Cancellation requested; remote termination is not yet confirmed.")
    assert "reported automatically" not in text and (trace["status"], trace["state"]) == ("running", "cancelling")


def test_running_monitor_names_its_watch_and_tells_the_model_not_to_poll(clock):
    rec = running(kind="monitor", event_count=2, source="command", pattern="E" * 300, out="ERROR one\n", err="warn\n")

    text, trace = command_jobs.render(rec, tool="monitor")

    assert "\nevents: 2\nsource: command\npattern: " + "E" * 120 + "\n" in text
    assert "recent output:\nERROR one\n\n[stderr]\nwarn\n" in text and "Do not sleep, poll, or re-run this monitor." in text
    assert "Do not re-run this command." not in text
    assert (trace["name"], trace["preview"], trace["pattern"]) == ("monitor", "2 events · ERROR one", "E" * 200)
