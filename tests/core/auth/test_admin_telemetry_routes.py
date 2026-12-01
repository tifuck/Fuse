"""Admin telemetry dashboard: who may open /admin/telemetry and its JSON, what
the JSON route forwards to tool_stats, and the switch that hides both."""
import pytest

from app import tool_stats
from app.config import settings
from tests.core.auth._support import sign_in
from tests.core.helpers import make_user

PAGES = ("/admin/telemetry", "/admin/telemetry.json")


@pytest.fixture
def analytics(monkeypatch):
    calls = []

    def fake(**kwargs):
        calls.append(kwargs)
        return {"kpis": {"calls": 0}, "series": []}

    monkeypatch.setattr(tool_stats, "telemetry_analytics", fake, raising=False)
    return calls


def test_anonymous_and_members_are_turned_away(web, analytics):
    res = web.get("/admin/telemetry", follow_redirects=False)
    assert res.status_code == 303 and res.headers["location"].startswith("/login")
    assert web.get("/admin/telemetry.json", follow_redirects=False).status_code == 401

    sign_in(web, make_user("member@core.test"))
    assert web.get("/admin/telemetry", follow_redirects=False).status_code == 303
    assert web.get("/admin/telemetry.json", follow_redirects=False).status_code == 401
    assert analytics == []


def test_an_admin_gets_the_page_and_the_json_with_clean_filters(web, analytics):
    sign_in(web, make_user("root@core.test", admin=True))
    page = web.get("/admin/telemetry")
    assert page.status_code == 200 and "data-telemetry-dashboard" in page.text

    res = web.get("/admin/telemetry.json", params={
        "range": "30d", "tool": " bash ", "phase": "code", "mode": "chat", "agent": "main", "os": "linux",
        "model": "glm-5", "cause": "bad_args",
    })
    assert res.status_code == 200 and res.json()["kpis"] == {"calls": 0}
    assert res.headers["cache-control"] == "no-store"
    assert analytics[-1] == {"range_id": "30d", "tool": "bash", "phase": "code", "mode": "chat", "agent": "main",
                             "os": "linux", "model": "glm-5", "cause": "bad_args"}

    web.get("/admin/telemetry.json", params={"range": "forever", "tool": "x" * 500})
    assert analytics[-1]["range_id"] == "7d" and len(analytics[-1]["tool"]) == 64


def test_the_switch_hides_the_pages_and_the_nav_link(web, analytics, monkeypatch):
    sign_in(web, make_user("root@core.test", admin=True))
    assert 'href="/admin/telemetry"' in web.get("/admin/users").text

    monkeypatch.setattr(settings, "tool_telemetry_enabled", False)
    for path in PAGES:
        assert web.get(path, follow_redirects=False).status_code == 404, path
    assert 'href="/admin/telemetry"' not in web.get("/admin/users").text
    assert analytics == []
