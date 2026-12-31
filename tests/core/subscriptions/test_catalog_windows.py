"""Subscription windows from the last successful catalog, before any boot fetch."""
from app import context_meter
from app.sources import antigravity_catalog, chatgpt_catalog, cursor, kimi, pool_policy


def test_pool_windows_outlive_a_restart_with_their_routed_ids(fresh_db, monkeypatch):
    for kind in ("antigravity", "chatgpt", "cursor", "kimi"):
        pool_policy.source_id(kind)
    antigravity_catalog._remember_models([{"id": "gemini-4-neon", "window": 700_000}])
    chatgpt_catalog._remember_models(chatgpt_catalog.parse_catalog_payload({"models": [
        {"slug": "gpt-6-astra", "max_context_window": 750_000, "service_tiers": ["priority"]},
    ]}))
    cursor._remember_catalog([{"id": "cursor/new:max", "name": "New Max", "window": 900_000}])
    kimi._remember_catalog(kimi.parse_catalog_payload({"data": [{"id": "k4", "context_length": 512_000}]}))

    def check():
        for kind, model, upstream, window in (
            ("antigravity", "antigravity/gemini-4-neon", "gemini-4-neon", 700_000),
            ("chatgpt", "gpt-6-astra-fast", "gpt-6-astra", 750_000),
            ("cursor", "cursor/new:max", "new:max", 900_000),
            ("kimi", "k4", "k4", 512_000),
        ):
            prior = {"model": model, "source_type": kind, "limit": 128_000}
            assert context_meter.window_for(model) == context_meter.window_for(upstream, kind) == window
            assert context_meter.standing_meter([], model=model, prior=prior)["limit"] == window

    check()
    monkeypatch.setattr(antigravity_catalog, "_catalog_meta", {})
    monkeypatch.setattr(chatgpt_catalog, "_windows", {})
    monkeypatch.setattr(cursor, "_catalog", {})
    monkeypatch.setattr(kimi, "_catalog_meta", {})
    monkeypatch.setattr(context_meter, "_WINDOW_CACHE", {})
    context_meter.forget_stored()
    check()
