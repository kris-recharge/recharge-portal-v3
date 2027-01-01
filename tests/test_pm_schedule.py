"""PM due dates: the alerts must say the same date as the Maintenance tab."""

from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from app import alerts
from app.pm_schedule import next_due

AK = ZoneInfo("America/Anchorage")


@pytest.mark.parametrize("last, months, due", [
    (datetime(2026, 6, 27, 20, 0, tzinfo=timezone.utc), 12, date(2027, 6, 27)),  # not Jun 22
    (datetime(2026, 6, 27, 18, 0, tzinfo=AK), 12, date(2027, 6, 27)),            # 6pm AK = Jun 28 UTC
    (datetime(2026, 11, 30, 12, 0, tzinfo=AK), 3, date(2027, 2, 28)),            # clamps
    (None, 12, None),
    (datetime(2026, 6, 27, tzinfo=AK), None, None),
])
def test_next_due(last, months, due):
    assert next_due(last, months) == due
    if last:  # the sync driver may hand back either zone
        assert next_due(last.astimezone(timezone.utc), months) == due


class _Conn:
    """Just enough of a psycopg connection: the fleet rows, then 'not yet fired'."""
    def __init__(self, rows): self.rows = rows
    def cursor(self): return self
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def execute(self, *a): pass
    def fetchall(self): return self.rows
    def fetchone(self): return None


def _fired(monkeypatch, today, last_annual, last_q=None, q_months=None):
    sent = []
    monkeypatch.setattr(alerts, "ak_today", lambda: today)
    monkeypatch.setattr(alerts, "_fire_pm_alert", lambda conn, **kw: sent.append((kw["alert_type"], kw["message"])))
    alerts._check_pm_due(_Conn([("id", "as_x", "MP-A", "1", q_months, None, 12, last_q, None, last_annual)]))
    return sent


LAST = datetime(2026, 6, 27, 12, 0, tzinfo=AK)


def test_alerts_use_the_calendar_due_date(monkeypatch):
    assert _fired(monkeypatch, date(2027, 6, 13), LAST) == [
        ("pm_due_14d", "Annual PM due in 14 days (2027-06-27)")]
    assert _fired(monkeypatch, date(2027, 6, 22), LAST) == []   # the old, early date
    assert _fired(monkeypatch, date(2027, 6, 27), LAST) == [
        ("pm_overdue", "Annual PM due today (2027-06-27)")]


def test_soonest_tier_is_reported(monkeypatch):
    assert _fired(monkeypatch, date(2026, 12, 28), LAST, datetime(2026, 9, 27, 12, tzinfo=AK), 3) == [
        ("pm_overdue", "Quarterly PM overdue by 1 day (was due 2026-12-27)")]
