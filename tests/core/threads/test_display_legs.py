"""Frozen display legs lead a subagent's view, stay under their size cap and
follow the run ids of a fork."""
import json

from app import chat_store, chat_tx, chat_views, chats, db
from tests.core.agents._support import child, coding_user, parent_and_thread

RUN = {
    "id": "r1",
    "message_id": "m1",
    "status": "completed",
    "request": {"display_seed": [{"role": "user", "content": "task"}]},
    "message": {"content": "done", "tools": [{"id": "t1", "name": "read_file", "status": "done", "output": "x" * 5000}]},
    "provider_messages": None,
}


def test_frozen_legs_lead_the_child_view():
    legs = chat_views.freeze_child_display(RUN)
    assert [(row["role"], row["content"]) for row in legs] == [("user", "task"), ("assistant", "done")]
    assert all(row["id"].startswith("r1:leg-") and "current" not in row for row in legs)
    assert len(RUN["message"]["tools"][0]["output"]) == 5000

    view = chat_views.child_display_messages({**RUN, "display_legs": json.dumps(legs), "message": {},
                                              "request": {"display_seed": [{"role": "user", "content": "next"}]}})
    assert [row["content"] for row in view] == ["task", "done", "next"]


def test_frozen_legs_shed_tool_output_then_their_oldest_rows_past_the_cap(monkeypatch):
    legs = chat_views.freeze_child_display(RUN)
    nothing_new = {**RUN, "display_legs": legs, "request": {}, "message": {}}

    monkeypatch.setattr(chat_views, "DISPLAY_LEGS_MAX_BYTES", len(chat_tx.dumps(legs)) - 1000)
    clipped = chat_views.freeze_child_display(nothing_new)
    assert len(clipped) == 2 and len(clipped[1]["tools"][0]["output"]) == chat_views.FROZEN_OUTPUT_MAX

    monkeypatch.setattr(chat_views, "DISPLAY_LEGS_MAX_BYTES", len(chat_tx.dumps(clipped[1:])))
    assert [row["content"] for row in chat_views.freeze_child_display(nothing_new)] == ["done"]


def test_clipped_frozen_output_says_what_was_kept(monkeypatch):
    head = {"id": "t1", "name": "read_file", "status": "done", "output": "h" * 2000 + "x" * 3000, "output_chars": 9000, "truncated": True}
    tail = {"id": "t2", "name": "run_terminal_command", "status": "done", "output": "x" * 3000 + "t" * 2000,
            "output_mode": "tail", "output_chars": 8000, "output_start": 3000, "truncated": True}
    monkeypatch.setattr(chat_views, "DISPLAY_LEGS_MAX_BYTES", 6000)
    first, second = chat_views.freeze_child_display({**RUN, "message": {"content": "done", "tools": [head, tail]}})[1]["tools"]
    assert (first["output"], first["output_chars"], first["output_retained_chars"], first["truncated"]) == ("h" * 2000, 9000, 2000, True)
    assert (second["output"], second["output_chars"], second["output_start"]) == ("t" * 2000, 8000, 6000)


def test_a_leg_frozen_after_a_follow_up_holds_its_earlier_output_once():
    def message(text):
        return {"content": text, "segments": [{"type": "content", "text": text}]}

    envelope = "[Fuse] Follow-up from the parent:\n\n(followup:ab12) also Y"
    legs = chat_views.freeze_child_display({**RUN, "message": message("before after"), "request": {
        "display_seed": [{"role": "user", "content": "task"}],
        "agent": {"followup_marks": [{"ids": ["ab12"], "end": chat_views._display_mark(message("before "))}]},
    }, "provider_messages": json.dumps([{"role": "user", "content": "task"}, {"role": "user", "content": envelope}])})
    assert [row["content"] for row in legs] == ["task", "before ", "also Y", "after"]


def test_a_fork_rewrites_the_run_ids_inside_display_legs(fresh_db):
    uid = coding_user()
    thread, parent = parent_and_thread(uid)
    worker = child(uid, thread, parent)
    chat_store.finish_run(worker["id"], {"content": "done"}, "completed")
    chat_store.finish_run(parent["id"], {"content": "ok"}, "completed")
    legs = [{"id": f"{worker['id']}:leg-a-0", "role": "assistant", "content": "",
             "tools": [{"id": "t1", "image": {"preview_url": f"/chat/runs/{worker['id']}/images/e1"}}]}]
    db.execute("UPDATE chat_runs SET display_legs=? WHERE id=?", (json.dumps(legs), worker["id"]))

    fork = chats.fork_thread(uid, thread["id"])
    fork_pk = db.fetchone("SELECT id FROM chat_threads WHERE public_id=?", (fork["id"],))["id"]
    copy = db.fetchone("SELECT id,display_legs FROM chat_runs WHERE thread_id=? AND parent_run_id IS NOT NULL", (fork_pk,))
    assert worker["id"] not in copy["display_legs"]
    assert f'"{copy["id"]}:leg-a-0"' in copy["display_legs"] and f"/chat/runs/{copy['id']}/images/e1" in copy["display_legs"]
