"""Ordinary task confirmations retain the approved watch parameters."""
import pytest

from app import chat_output, chats, schedules, task_watches


@pytest.mark.parametrize("coding", [True, False])
def test_task_confirmation_survives_stream_and_durable_transcript(coding):
    fields = {"prompt": "p" * schedules.PROMPT_MAX, "watch_command": "c" * task_watches.COMMAND_MAX,
              "watch_cwd": "/" + "x" * (task_watches.CWD_MAX - 1), "watch_cooldown": 900,
              "allow_coding": coding, "watch_rule": "changed", "watch_host": "box"}
    output = chat_output.Output({})
    output.apply({"fuse": {"event": "permission", "kind": "task_save", "id": "task", **fields}})
    message = {"role": "assistant", "content": "", "permissions": output.message["permissions"]}
    saved = chats.parse_messages([message], strict=True)
    [card] = chats.parse_messages(saved)[0]["permissions"]
    assert {key: card[key] for key in fields} == fields
