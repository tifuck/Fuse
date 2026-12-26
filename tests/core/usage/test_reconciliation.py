"""A retry settles one provider attempt, including its rollups and loan limits."""
import pytest

from app import api, db, usage_recovery
from app.sources import custom_endpoint, pool_pick, pool_policy
from ._support import api_key, grok_extra, pool_account, pool_rows, rollup_drift, user


@pytest.mark.parametrize("committed", [False, True])
def test_replay_after_outage_or_lost_commit_ack_is_exactly_once(fresh_db, monkeypatch, committed):
    owner, borrower = user(), user("borrower@core.test")
    cred = pool_account("grok", owner, grok_extra(10))
    sid = pool_policy.source_id("grok")
    key = api_key(borrower)
    pool_policy.set_lending(owner, "grok", {"share": "platform", "caps": {"person": 100}}, {})
    original = db.record_usage

    def outage(**kwargs):
        if committed:
            original(**kwargs)
        raise ConnectionError("lost connection")

    pool_policy._use_cache.clear()
    assert not pool_policy.used_today(sid)
    with monkeypatch.context() as patch:
        patch.setattr(db, "record_usage", outage)
        assert not api._safe_record_usage(borrower, sid, cred, "grok-4", {"prompt_tokens": 101},
                                          key_id=key, provider="grok")
    usage_recovery._pending.clear()
    usage_recovery.recover()
    with pool_policy.request("grok-4"):
        assert not pool_policy.filter_credentials(pool_rows("grok"), "grok", borrower)
        assert pool_pick.explain_empty("grok", []).status == 503
        assert pool_policy.filter_credentials(pool_rows("grok"), "grok", owner)
    usage_recovery.drain()
    usage_recovery.drain()
    assert not list(usage_recovery._DIRECTORY.iterdir())
    assert not db.fetchall("SELECT key FROM schema_meta WHERE key LIKE 'usage-receipt:%'")
    assert [r[0] for r in db.fetchall("SELECT total_tokens FROM usage_events")] == [101]
    assert not rollup_drift()
    with pool_policy.request("grok-4"):
        assert not pool_policy.filter_credentials(pool_rows("grok"), "grok", borrower)
        assert pool_policy.skipped() == {"capped"}


def test_rollback_and_interrupted_replay_keep_the_original_period(fresh_db, monkeypatch):
    uid = user()
    cred = pool_account("grok", uid, grok_extra(10))
    sid = pool_policy.source_id("grok")
    key = api_key(uid)

    def fail(*args, **kwargs):
        raise OSError("interrupted")

    with monkeypatch.context() as patch:
        # After the event and receipt inserts, before the hourly rollup.
        patch.setattr(db, "_price_measures", fail)
        patch.setattr(db, "now", lambda: "2020-02-02T12:00:00Z")
        assert not api._safe_record_usage(uid, sid, cred, "old", {"total_tokens": 19}, key_id=key)
    assert not db.fetchall("SELECT id FROM usage_events")
    db.record_usage(uid, sid, cred, "latest", {"total_tokens": 5}, key_id=key)
    with monkeypatch.context() as patch:
        patch.setattr(usage_recovery, "_sync_dir", fail)
        with pytest.raises(RuntimeError, match="reconciliation pending"):
            usage_recovery.drain()
    usage_recovery.drain()
    assert db.fetchone("SELECT week_tokens FROM credentials WHERE id=?", (cred,))[0] == 5
    assert db.fetchone("SELECT last_model FROM api_keys WHERE id=?", (key,))[0] == "latest"
    assert db.fetchone("SELECT last_model FROM provider_usage WHERE user_id=?", (uid,))[0] == "latest"
    assert db.fetchone("SELECT SUM(total_tokens) FROM usage_events")[0] == 24
    assert not rollup_drift()


def test_capped_endpoint_pauses_only_affected_borrowers(fresh_db, monkeypatch):
    owner, borrower, other = user(), user("borrower@core.test"), user("other@core.test")
    cfg = {"owner": owner, "caps": {"person": 500}}
    src = custom_endpoint.EndpointSource({"id": 7, "name": "lab"}, cfg, [])

    def offline(**kwargs):
        raise ConnectionError()

    with monkeypatch.context() as patch:
        patch.setattr(db, "record_usage", offline)
        assert not api._safe_record_usage(borrower, 7, None, "m", {"total_tokens": 15})
    assert src._refuse("m", borrower).status == 503
    assert src._refuse("m", other) is None
    cfg["caps"] = {"total": 500}
    assert src._refuse("m", other).status == 503
    usage_recovery.drain()
    assert src._refuse("m", borrower) is None


def test_unreadable_journal_blocks_capped_lending_without_stopping_boot(fresh_db):
    usage_recovery._DIRECTORY.mkdir()
    (usage_recovery._DIRECTORY / "broken").write_text("damaged")
    usage_recovery.recover()
    assert usage_recovery.uncertain(7, None, 1, 2, {"total": 1, "person": 0})
    assert not usage_recovery.uncertain(7, None, 1, 2, {"total": 0, "person": 0})
    with pytest.raises(RuntimeError, match="reconciliation pending"):
        usage_recovery.drain()
