import pytest
from fastapi import HTTPException

from app.web.plans import _period


def test_report_range_parses_whole_calendar_dates():
    assert _period("2026-12-01", "2026-12-03") == ("2026-12-01T00:00:00Z", "2026-12-04T00:00:00Z")
    for end in ("2026-12-03T12:00:00Z", "2026-02-29", "9999-12-31"):
        with pytest.raises(HTTPException) as exc:
            _period(None, end)
        assert exc.value.status_code == 400
