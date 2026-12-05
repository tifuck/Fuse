"""Every tool Fuse can run keeps its trace in a saved transcript."""
from app import agent_catalog, chat_tools, chats


def test_every_tool_keeps_its_trace_in_a_saved_transcript():
    names = sorted({*agent_catalog.SCHEMAS, agent_catalog.READ_TRANSCRIPT_SCHEMA["function"]["name"], *chat_tools.SCHEMAS,
                    *chat_tools.MEMORY_TOOL_IDS, *chat_tools.ASSISTANT_TOOL_IDS, "read_result"})
    traces = [{"name": name, "status": "done"} for name in names]

    for strict in (True, False):
        assert [t["name"] for t in chats._parse_tool_traces(traces, strict=strict)] == names


def test_a_copy_keeps_where_it_went_in_a_saved_transcript():
    trace = {"name": "copy_file", "status": "error", "path": "/srv/app/site.tgz", "to_host": ["web1", "web2"],
             "to_path": "/srv/www/", "sha256": "ab" * 32, "bytes": 1234,
             "dests": [{"host": "web1", "path": "/srv/www/site.tgz", "status": "done", "existed": True, "old_size": 99},
                       {"host": "web2", "path": "/srv/www/site.tgz", "status": "error", "error": "No space left on device"}]}

    for strict in (True, False):
        (kept,) = chats._parse_tool_traces([trace], strict=strict)
        assert {k: kept[k] for k in ("to_host", "to_path", "sha256", "dests", "bytes")} == {
            k: trace[k] for k in ("to_host", "to_path", "sha256", "dests", "bytes")}
