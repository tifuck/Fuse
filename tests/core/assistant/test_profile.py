"""The assistant profile is made on first access, and PATCH /assistant/profile
and PUT /assistant/avatar validate what they store and announce it."""
import json

import pytest

from app import assistant, assistant_avatar, assistant_brain, chat_store, db
from tests.core.features._support import make_host, make_project
from tests.core.helpers import quick_user


def test_first_access_makes_the_profile_with_defaults(adb):
    uid = quick_user()
    assert db.fetchone("SELECT 1 FROM assistant_profiles WHERE user_id=?", (uid,)) is None
    profile = assistant.profile(uid)
    assert profile["name"] == assistant_avatar.random_name(uid)
    assert profile["avatar"] == assistant_avatar.default_for(uid)
    assert profile["settings"] == {
        "level": "read", "involvement": "important",
        "features": {"brief": True, "push": True, "answer_asks": False, "memory": True},
        "quiet": None, "projects": {}, "open_on": "assistant", "last_seen": None,
    }
    assert profile["setup_done"] is False
    assert assistant.profile(uid) == profile


def test_patch_stores_name_settings_and_setup(adb):
    uid = quick_user()
    project = make_project(uid, make_host(uid))
    cursor = chat_store.cursor(uid)
    profile = assistant.update_profile(uid, {
        "name": "  Mochi  ", "setup_done": True,
        "settings": {"level": "act", "features": {"answer_asks": True}, "quiet": {"from": "22:30", "to": "06:00"},
                     "projects": {str(project): "see"}},
    })
    assert profile["name"] == "Mochi" and profile["setup_done"] is True
    assert profile["settings"]["level"] == "act" and profile["settings"]["involvement"] == "important"
    assert profile["settings"]["features"] == {"brief": True, "push": True, "answer_asks": True, "memory": True}
    assert profile["settings"]["quiet"] == {"from": "22:30", "to": "06:00"}
    assert profile["settings"]["projects"] == {str(project): "see"}
    assert assistant.profile(uid) == profile
    [event] = [e for e in chat_store.events_after(uid, cursor) if e["type"] == "assistant.updated"]
    assert event["payload"]["profile"] == profile


def test_renaming_the_assistant_renames_its_thread(adb):
    uid = quick_user()
    tid = assistant.ensure_thread(uid)
    assistant.update_profile(uid, {"name": "Nova"})
    assert db.fetchone("SELECT title FROM chat_threads WHERE id=?", (tid,))["title"] == "Nova"


def test_open_on_defaults_to_the_assistant_and_takes_chat(adb):
    uid = quick_user()
    assert assistant.profile(uid)["settings"]["open_on"] == "assistant"
    assert assistant.update_profile(uid, {"settings": {"open_on": "chat"}})["settings"]["open_on"] == "chat"
    assert assistant.profile(uid)["settings"]["level"] == "read"


def test_patch_model_sets_the_assistant_threads_model(adb):
    uid = quick_user()
    assert assistant.state(uid)["model"] == ""
    profile = assistant.update_profile(uid, {"model": "  qa/model-a  "})
    assert profile == assistant.profile(uid)
    tid = assistant.ensure_thread(uid)
    assert db.fetchone("SELECT model FROM chat_threads WHERE id=?", (tid,))["model"] == "qa/model-a"
    assert assistant_brain.default_model(uid) == "qa/model-a"
    assert assistant.state(uid)["model"] == "qa/model-a"


@pytest.mark.parametrize("raw", [
    {"model": ""}, {"model": "   "}, {"model": "m" * 201}, {"model": 7}, {"model": None}, {"model": "a\nb"},
    {"name": ""}, {"name": "x" * 41}, {"name": "a\nb"}, {"name": 5},
    {"setup_done": "yes"}, {"colour": "red"},
    {"settings": {"level": "admin"}}, {"settings": {"involvement": "some"}},
    {"settings": {"features": {"brief": 1}}}, {"settings": {"features": {"spy": True}}},
    {"settings": {"quiet": {"from": "24:00", "to": "07:00"}}}, {"settings": {"quiet": {"from": "23:00"}}},
    {"settings": {"projects": {"abc": "act"}}}, {"settings": {"projects": {"1": "boss"}}},
    {"settings": {"theme": "dark"}}, {"settings": []}, {"settings": {"open_on": "tasks"}}, {"settings": {"open_on": None}},
])
def test_patch_refuses_invalid_fields(adb, raw):
    uid = quick_user()
    before = assistant.profile(uid)
    with pytest.raises(assistant.AssistantError) as err:
        assistant.update_profile(uid, raw)
    assert err.value.status_code == 422
    assert assistant.profile(uid) == before


def test_patch_refuses_another_users_project(adb):
    uid, other = quick_user("a@core.test"), quick_user("b@core.test")
    theirs = make_project(other, make_host(other))
    with pytest.raises(assistant.AssistantError) as err:
        assistant.update_profile(uid, {"settings": {"projects": {str(theirs): "act"}}})
    assert err.value.status_code == 404


def test_avatar_is_normalized_stored_compact_and_announced(adb):
    uid = quick_user()
    cursor = chat_store.cursor(uid)
    profile = assistant.set_avatar(uid, {"style": "bit", "animal": "frog", "palette": "custom", "body": "#AABBCC",
                                         "accent": "nope", "extra": 1})
    assert profile["avatar"] == {"v": 1, "style": "bit", "animal": "frog", "palette": "custom", "body": "#aabbcc",
                                 "accessory": "none", "motion": "lively"}
    stored = db.fetchone("SELECT avatar FROM assistant_profiles WHERE user_id=?", (uid,))["avatar"]
    assert json.loads(stored) == profile["avatar"] and " " not in stored
    assert [e["type"] for e in chat_store.events_after(uid, cursor)] == ["assistant.updated"]
