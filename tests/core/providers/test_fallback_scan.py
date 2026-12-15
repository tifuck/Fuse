"""Fallback routing scans catalogs in source order, not the user's picker list."""
import asyncio
from unittest.mock import Mock

from app import sources
from app.providers import model_prefs
from tests.core.helpers import quick_user, wait_until_async

from ._support import key, source


def test_earlier_cold_sources_still_compete_in_parallel_before_a_warm_match(fresh_db, monkeypatch):
    first, second, warm = [source("openai") for _ in range(3)]
    key(warm, "test-key")  # only this source qualifies for background refresh
    calls = []

    async def models(self, *, user_id=None):
        calls.append(self.source_id)
        if self.source_id == first:
            await wait_until_async(lambda: second in calls)
        return ["shared"]

    monkeypatch.setattr(sources.OpenAICompatSource, "models", models)
    asyncio.run(sources.refresh_due_catalogs())
    assert calls == [warm]
    later = source("openai")
    assert asyncio.run(sources.pick("shared"))[0].source_id == first
    assert second in calls and later not in calls


def test_fallback_skips_unrelated_catalogs_and_checks_only_the_routed_preference(fresh_db, upstream, monkeypatch):
    uid = quick_user()
    source("openrouter")  # no slug to resolve; never fetch its catalog
    sid = source("openai")
    visible = Mock(side_effect=AssertionError("routing built the picker list"))
    monkeypatch.setattr(model_prefs, "visible", visible)
    model_prefs.set_model(uid, "openai", "plain", False)

    async def models(self, *, user_id=None):
        return ["plain"]

    monkeypatch.setattr(sources.OpenAICompatSource, "models", models)
    assert asyncio.run(sources.pick("plain", user_id=uid)) is None
    picked = asyncio.run(sources.pick("plain", user_id=uid, ignore_prefs=True))
    assert picked[0].source_id == sid and not upstream.requests


def test_a_personal_catalog_is_read_once_and_never_replaced_by_the_warm_site_list(fresh_db, monkeypatch):
    sid, uid = source("ollama"), quick_user()
    key(sid, "personal-key", owner=uid)
    calls = []

    async def models(self, *, user_id=None):
        calls.append(user_id)
        return ["personal"] if user_id == uid else ["site"]

    monkeypatch.setattr(sources.OllamaSource, "models", models)
    assert asyncio.run(sources.pick("site"))[0].source_id == sid
    assert asyncio.run(sources.pick("site", user_id=uid)) is None
    assert asyncio.run(sources.pick("personal", user_id=uid))[0].source_id == sid
    assert calls == [None, uid, uid]
