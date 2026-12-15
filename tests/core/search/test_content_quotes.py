"""Quote routing, freshness and both caches use the same live detector."""
import pytest

from app.search import engine, search_bulk

from ._support import Engines, hit, run


@pytest.mark.parametrize("query, days", [("SOL EUR", None), ("how much is doge", None), ("XRP USD", 7)])
def test_live_quotes_skip_both_caches_even_with_explicit_recency(monkeypatch, query, days):
    calls = []
    monkeypatch.setattr(engine, "_db_cache", True)
    monkeypatch.setattr(engine, "_db_get", lambda *args: calls.append("read"))
    monkeypatch.setattr(engine, "_db_put", lambda *args: calls.append("write"))
    engines = Engines(monkeypatch, quotes=[hit("https://quotes.test/coin", provider="quotes")])
    for _ in range(2):
        [result] = run(search_bulk([query], user_id=1, recency_days=days))
        assert result.kind == "ok" and not result.cached
    assert engines.recency["quotes"] == [days or 1] * 2
    assert not calls


def test_price_history_stays_cacheable_and_is_not_filtered_to_today(monkeypatch):
    engines = Engines(monkeypatch, ddg=[hit("https://history.test/coin")])
    query = "bitcoin price history"
    run(search_bulk([query], user_id=1))
    [again] = run(search_bulk([query], user_id=1))
    assert again.cached and engines.recency["ddg"] == [None]
    assert not engines.calls["quotes"]
