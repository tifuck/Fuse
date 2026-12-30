"""Regression cases for task timing, watch inputs and skill drafts."""
from unittest.mock import patch

import pytest

from app import cron, db, schedules, skill_proposals, skills, task_proposals
from app.skill_parse import SkillError, normalize_slug, parse_skill_md
from tests.core.helpers import quick_user

from ._support import at, clock, make_host, make_schedule
from .test_task_proposals import thread
from .test_task_watches import make_watch


def test_numeric_watch_alias_wins_over_an_earlier_host_id():
    rows = [{"id": 12, "alias": "alpha"}, {"id": 34, "alias": "12"}]
    spec = {"trigger": {"kind": "watch", "timezone": "UTC"}, "watch": {"host": "12"}}
    with patch.object(db, "fetchall", return_value=rows), patch.object(db, "fetchone", return_value=None):
        assert task_proposals.to_schedule(1, spec, thread_id=2)["watch"]["host_id"] == 34


def test_switching_back_to_once_requires_a_future_instant(fresh_db):
    uid = quick_user()
    slot = "2030-03-01T09:00:00Z"
    with clock("2030-03-01T08:00:00Z"):
        sid = make_schedule(uid, recur_kind="once", once_at=slot)["id"]
        edited = schedules.patch_schedule(uid, sid, {"recur_kind": "every", "every_seconds": 3600})
        assert edited["once_at"] is None
    with clock("2030-03-01T10:00:00Z"):
        with pytest.raises(schedules.ScheduleError, match="once_at is required"):
            schedules.patch_schedule(uid, sid, {"recur_kind": "once"})
        # A legacy recurring row may still carry its previous one-shot instant.
        db.execute("UPDATE chat_schedules SET once_at=? WHERE id=?", (slot, sid))
        with pytest.raises(schedules.ScheduleError, match="future"):
            schedules.patch_schedule(uid, sid, {"recur_kind": "once", "once_at": slot})


def test_local_iso_rejects_gap_but_keeps_explicit_offsets_and_folds():
    zone = "America/New_York"
    assert cron.parse_iso_utc("2027-03-14T02:30", zone) is None
    assert cron.parse_iso_utc("2027-03-14T02:30-05:00", zone) == at("2027-03-14T07:30Z")
    assert cron.parse_iso_utc("2027-11-07T01:30", zone) == at("2027-11-07T05:30Z")


def test_iso_outside_utc_range_is_invalid():
    assert cron.parse_iso_utc("9999-12-31T23:59:59-01:00") is None


def test_cron_step_requires_a_base():
    with pytest.raises(cron.CronError, match="step"):
        cron.parse_cron("0 9 /2 * 1")


@pytest.mark.parametrize("fields", [{"every_seconds": 300.9}, {"max_fires": 2.9}, {"max_fires": True},
                                    {"every_seconds": "3_00"}])
def test_schedule_integer_fields_reject_lossy_inputs(fresh_db, fields):
    with pytest.raises(schedules.ScheduleError, match="integer"):
        make_schedule(quick_user(), **fields)


def test_watch_interval_is_not_truncated(fresh_db):
    uid = quick_user()
    with pytest.raises(schedules.ScheduleError, match="check interval must be an integer"):
        make_watch(uid, make_host(uid), every_seconds=300.9)


def test_bundled_skill_draft_requires_explicit_replacement(fresh_db, skills_dir):
    uid = quick_user()
    item = skill_proposals.create(uid, thread_id=thread(uid), name="debug", description="Debug", body="Custom.")
    assert item["overwrite"] and item["origin_existing"] == "bundled"
    with pytest.raises(SkillError, match="replace=true"):
        skill_proposals.confirm_proposal(uid, item["id"], {})
    assert skills.get_row(uid, "debug") is None
    saved = skill_proposals.confirm_proposal(uid, item["id"], {"replace": True})
    assert saved["origin"] == "chat"


def test_install_without_replace_respects_bundled_skills(fresh_db, skills_dir):
    files = {"SKILL.md": b"---\nname: debug\n---\nCustom."}
    with pytest.raises(SkillError, match="skill exists"):
        skills.install_files(quick_user(), files, slug="debug", origin="chat", replace=False)


@pytest.mark.parametrize("flag, disabled", [("disable-model-invocation:", True), ("disable_model_invocation:", True),
                                            ("disable-model-invocation: false", False), ("", False)])
def test_empty_disable_flag_fails_closed(flag, disabled):
    parsed = parse_skill_md(f"---\nname: demo\n{flag}\n---\nBody")
    assert parsed["disable_model_invocation"] is disabled


def test_draft_rejects_duplicate_canonical_paths():
    with pytest.raises(SkillError, match="duplicate skill path"):
        skill_proposals.validate_draft(slug="demo", description="Demo", body="Body",
                                       files={"refs/a.md": "one", "refs/./a.md": "two"})


def test_invalid_supporting_file_is_not_dropped_on_create_or_confirm(fresh_db, skills_dir):
    uid = quick_user()
    draft = dict(thread_id=thread(uid), name="demo", description="Demo", body="Body")
    files = {"ref.md": None}
    with pytest.raises(SkillError, match="invalid skill file"):
        skill_proposals.create(uid, files=files, **draft)
    item = skill_proposals.create(uid, **draft)
    with pytest.raises(SkillError, match="invalid skill file"):
        skill_proposals.confirm_proposal(uid, item["id"], {"files": files})
    assert skill_proposals.get_proposal(uid, item["id"])["status"] == "pending"


def test_slug_truncation_does_not_leave_a_trailing_hyphen():
    assert normalize_slug("a" * 63 + "-more") == "a" * 63
