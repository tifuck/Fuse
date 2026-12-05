"""Engine health per exit, the engines a query asks, their telemetry, and the
database search cache."""
import asyncio

import pytest

from app import db
from app.search import egress, engine, health
from app.search.engine import search_bulk
from app.search.providers.base import ProviderResponse

from ..helpers import quick_user
from ._support import Engines, hit, run

BLOCKED = ProviderResponse(hits=[], status=202, error="blocked")


def test_outcomes_name_what_the_engine_did():
    assert health.outcome(200, None, True) == "ok"
    assert health.outcome(200, "empty", False) == "empty"
    assert health.outcome(202, "blocked", False) == "blocked"
    assert health.outcome(403, "http", False) == "blocked"
    assert health.outcome(429, "http", False) == "rate"
    assert health.outcome(0, "timeout", False) == "timeout"
    assert health.outcome(200, "parse", False) == "failed"


def test_a_blocked_engine_rests_with_backoff_until_it_answers_again():
    engines = ["ddg", "bing", "yahoo", "google"]
    with egress.through(1):
        assert health.choose(engines, 3) == ["ddg", "bing", "yahoo"]
        health.record("ddg", "blocked", 100)
        first = health._state("ddg").until
        assert health.choose(engines, 3) == ["bing", "yahoo", "google"]
        health.record("ddg", "blocked", 100)
        assert health._state("ddg").until - first > 0.9 * health.BLOCK_REST, "the second rest is twice the first"
        health.record("ddg", "ok", 80)
        assert not health.resting("ddg")


def test_engines_that_answer_rank_above_ones_that_fail():
    with egress.through(1):
        for _ in range(3):
            health.record("google", "ok", 300)
            health.record("bing", "failed", 300)
        assert health.choose(["ddg", "bing", "yahoo", "google"], 3) == ["google", "ddg", "yahoo"]


def test_a_paced_engine_waits_its_gap_and_all_resting_still_searches(monkeypatch):
    with egress.through(1):
        health.started(["google"])
        assert health.resting("google")
        assert not health.resting("bing")
        for name in ("ddg", "bing"):
            health.record(name, "rate", 50)
        assert health.choose(["ddg", "bing"], 1) == ["ddg"], "every engine resting: the earliest rest ends first"


def test_a_query_skips_a_blocked_engine_on_its_exit(monkeypatch):
    engines = Engines(monkeypatch, ddg=BLOCKED, bing=[hit("https://example.com/a", provider="bing")])

    [first] = run(search_bulk(["first query words"], user_id=1))
    [second] = run(search_bulk(["second query words"], user_id=1))

    assert first.kind == second.kind == "ok"
    assert engines.calls["ddg"] == ["first query words"]
    assert engines.calls["google"] == ["second query words"], "the next engine takes the resting one's place"


@pytest.mark.usefixtures("fresh_db")
def test_counts_reach_settings_per_machine(monkeypatch):
    user = quick_user("health@core.test")
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO user_hosts (user_id, alias, hostname, username, auth_type, secret, web_egress, created_at,"
            " updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (user, "pc", "pc.invalid", "dev", "agent", "", 1, db.now(), db.now()))
        host = int(db.last_id(conn))
    monkeypatch.setattr(egress, "_selected", lambda uid: [(host, "203.0.113.9")])

    async def body():
        with egress.through(user):
            for result, ms in (("ok", 200), ("ok", 400), ("late", 0), ("blocked", 100)):
                health.record("bing", result, ms)
            health.record("ddg", "ok", 50)

    run(body())
    health.flush()
    health.flush()  # nothing pending: a no-op

    [machine] = [m for group in egress.overview(user)["groups"] for m in group["machines"]]
    by_engine = {e["engine"]: e for e in machine["engines"]}
    bing = by_engine["bing"]
    assert (bing["ok"], bing["late"], bing["blocked"], bing["requests"]) == (2, 1, 1, 4)
    assert bing["success"] == 67 and bing["avg_ms"] == 233
    assert bing["last"] == "blocked" and bing["resting_until"] > db.now()
    assert by_engine["ddg"]["success"] == 100 and machine["engines"][0]["engine"] == "ddg"


@pytest.mark.usefixtures("fresh_db")
def test_searches_outlive_the_memory_cache_in_the_database(monkeypatch):
    user = quick_user("cache@core.test")
    monkeypatch.setattr(engine, "_db_cache", True)
    engines = Engines(monkeypatch, bing=[hit("https://example.com/kept", provider="bing")])

    async def search(query, **kw):
        [result] = await search_bulk([query], user_id=user, **kw)
        await asyncio.gather(*engine._db_writes)
        return result

    first = run(search("python packaging guide"))
    engine._cache.clear()  # a restart
    again = run(search("python packaging guide"))
    run(search("python news today", recency_days=1))

    assert not first.cached and again.cached
    assert [h.url for h in again.hits] == ["https://example.com/kept"]
    assert engines.calls["bing"] == ["python packaging guide", "python news today"]
    assert db.fetchone("SELECT COUNT(*) AS n FROM search_cache")["n"] == 1, "a day's recency is not kept"
