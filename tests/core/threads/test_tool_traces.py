"""Every tool Fuse can run keeps its trace in a saved transcript."""
from app import agent_catalog, chat_tools, chats


def test_every_tool_keeps_its_trace_in_a_saved_transcript():
    names = sorted({*agent_catalog.SCHEMAS, agent_catalog.READ_TRANSCRIPT_SCHEMA["function"]["name"], *chat_tools.SCHEMAS,
                    *chat_tools.MEMORY_TOOL_IDS, *chat_tools.HISTORY_TOOL_IDS, "read_result"})
    traces = [{"name": name, "status": "done"} for name in names]

    for strict in (True, False):
        assert [t["name"] for t in chats._parse_tool_traces(traces, strict=strict)] == names


def test_a_copy_keeps_where_it_went_in_a_saved_transcript():
    trace = {"name": "copy_file", "status": "error", "path": "/srv/app/site.tgz", "to_host": ["web1", "web2", "pc"],
             "to_path": "/srv/www/", "sha256": "ab" * 32, "bytes": 1234,
             "dests": [{"host": "web1", "path": "/srv/www/site.tgz", "status": "done", "existed": True, "old_size": 99},
                       {"host": "pc", "path": "/tmp/site.tgz", "status": "done", "existed_at_open": True, "size_at_open": 9},
                       {"host": "web2", "path": "/srv/www/site.tgz", "status": "error", "error": "No space left on device"}]}

    for strict in (True, False):
        (kept,) = chats._parse_tool_traces([trace], strict=strict)
        assert {k: kept[k] for k in ("to_host", "to_path", "sha256", "dests", "bytes")} == {
            k: trace[k] for k in ("to_host", "to_path", "sha256", "dests", "bytes")}


def test_a_tool_saved_under_its_old_name_loads_under_the_new_one():
    for strict in (True, False):
        (kept,) = chats._parse_tool_traces([{"name": "read_url", "status": "done", "url": "https://a.test/"}], strict=strict)
        assert kept["name"] == "fetch_url" and kept["url"] == "https://a.test/"
    assert "fetch_url" in chat_tools.parse_tool_names(["web_search", "read_url"])
