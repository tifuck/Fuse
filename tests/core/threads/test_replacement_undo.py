"""A lost ACK for a replacement must leave the original undo point usable."""
from app import chat_store, chats
from tests.core.helpers import quick_user


def test_a_replayed_replacement_returns_the_whole_branch_and_can_be_undone(fresh_db):
    uid = quick_user()
    before = chats.create_thread(uid, model="offline", messages=[
        {"role": "user", "content": "first"}, {"role": "assistant", "content": "kept"},
        {"role": "user", "content": "second"}, {"role": "assistant", "content": "original"},
    ])
    request = dict(text="second", expected_revision=before["revision"], command_id="retry-second", replace_from=2, reply="tail")
    sent = chat_store.start_turn(uid, before["id"], **request)
    tail = sent["thread"]
    assert (tail["messages_from"], tail["after_id"]) == (2, before["messages"][1]["id"])
    chat_store.finish_run(sent["run"]["id"], {"content": "replacement"}, "completed")

    replay = chat_store.start_turn(uid, before["id"], **request)
    assert replay["idempotent"] and replay["run"]["id"] == sent["run"]["id"]
    current = replay["thread"]
    assert [m["content"] for m in current["messages"]] == ["first", "kept", "second", "replacement"]
    restored = chats.update_thread(uid, before["id"], messages=before["messages"], expected_revision=current["revision"])
    assert restored["messages"] == before["messages"]


def test_undoing_an_edit_brings_back_the_automatic_turns_it_dropped(fresh_db):
    uid = quick_user()
    made = chats.create_thread(uid, model="offline", messages=[
        {"role": "user", "content": "first"}, {"role": "assistant", "content": "answer"}])
    # Longer than a message the user may send: only a known automatic row may be saved.
    wake = chat_store.start_turn(uid, made["id"], "x" * (chats.CONTENT_MAX + 1), made["revision"], None, auto=True)["run"]
    chat_store.finish_run(wake["id"], {"content": "noted"}, "completed")
    before = chats.get_thread(uid, made["id"])

    edited = chat_store.start_turn(uid, made["id"], "first, edited", before["revision"], None, replace_from=0)["run"]
    chat_store.finish_run(edited["id"], {"content": "new answer"}, "completed")
    current = chats.get_thread(uid, made["id"])
    restored = chats.update_thread(uid, made["id"], messages=before["messages"], expected_revision=current["revision"])

    assert [m["id"] for m in restored["messages"]] == [m["id"] for m in before["messages"]]
    assert restored["messages"][2]["auto"] is True
