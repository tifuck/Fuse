import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException

from app.web.plans import _period


def test_report_range_parses_whole_calendar_dates():
    assert _period("2026-12-01", "2026-12-03") == ("2026-12-01T00:00:00Z", "2026-12-04T00:00:00Z")
    for end in ("2026-12-03T12:00:00Z", "2026-02-29", "9999-12-31"):
        with pytest.raises(HTTPException) as exc:
            _period(None, end)
        assert exc.value.status_code == 400


def test_the_default_range_ends_on_the_utc_day_whatever_the_server_zone(monkeypatch):
    monkeypatch.setenv("TZ", "Pacific/Kiritimati")
    time.tzset()
    try:
        _, end = _period(None, None)
    finally:
        monkeypatch.undo()
        time.tzset()
    assert end == (datetime.now(timezone.utc).date() + timedelta(days=1)).isoformat() + "T00:00:00Z"
