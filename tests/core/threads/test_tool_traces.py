"""Every tool Fuse can run keeps its trace in a saved transcript."""
from app import agent_catalog, chat_tools, chats


def test_every_tool_keeps_its_trace_in_a_saved_transcript():
    names = sorted({*agent_catalog.SCHEMAS, agent_catalog.READ_TRANSCRIPT_SCHEMA["function"]["name"], *chat_tools.SCHEMAS,
                    *chat_tools.MEMORY_TOOL_IDS, *chat_tools.ASSISTANT_TOOL_IDS, "read_result"})
    traces = [{"name": name, "status": "done"} for name in names]

    for strict in (True, False):
        assert [t["name"] for t in chats._parse_tool_traces(traces, strict=strict)] == names
