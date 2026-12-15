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
