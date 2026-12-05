"""run_code: a result names the top-level names its run left in the chat's REPL."""
from tests.core.tools.test_code_mode import Runner, run_code
from tests.core.tools.test_code_mode_repl import runs

import asyncio
import json

from app import code_mode


def test_a_result_lists_the_names_the_run_left_only_where_they_last():
    async def go(kernel):
        text, _ = await code_mode.run(json.dumps({"code": "const APP = 'svc';\nfunction hits() {}\nlet n = 1;\n{ const inner = 2; }\nAPP",
                                                  "description": "Name"}), call=Runner(), kernel=kernel)
        return text

    assert "[Fuse: kept for later snippets: APP, hits, n]\n[Fuse: no tool calls]" in asyncio.run(go(("u", 1, "")))
    # A run without a chat has a REPL of its own: nothing is kept.
    assert "kept for later" not in asyncio.run(go(None))
    text, _ = run_code("return 1;", Runner())
    assert "kept for later" not in text


def test_the_kept_note_shows_the_newest_names_and_counts_the_rest():
    code = "\n".join(f"const name{i} = {i};" for i in range(8)) + "\n1"
    async def go():
        text, _ = await code_mode.run(json.dumps({"code": code, "description": "Many"}), call=Runner(), kernel=("u", 2, ""))
        return text

    assert "kept for later snippets: name2, name3, name4, name5, name6, name7 and 2 more]" in asyncio.run(go())
