"""When a PM is due. Shared by the Maintenance tab and the PM alerts so the
date in an alert is always the date on the tab."""

from __future__ import annotations

import calendar
from datetime import date, datetime
from zoneinfo import ZoneInfo

AK_TZ = ZoneInfo("America/Anchorage")


def ak_date(ts) -> date | None:
    """The Alaska-local calendar date of a timestamptz.

    The DB drivers hand back tz-aware datetimes, so a bare ``.date()`` can be the
    UTC day: a PM logged at 6pm Alaska lands on the *next* UTC date and would read
    a day late everywhere. Naive datetimes are assumed to already be Alaska local.
    """
    if ts is None:
        return None
    if not isinstance(ts, datetime):
        return ts  # already a date
    if ts.tzinfo is None:
        return ts.date()
    return ts.astimezone(AK_TZ).date()


def ak_today() -> date:
    """Today in Alaska — the VPS runs UTC, which rolls over mid-afternoon here."""
    return datetime.now(AK_TZ).date()


def add_months(d: date, months: int) -> date:
    """Add whole calendar months, clamping to the last valid day of the target month.

    A PM done on 27-Jun is due again on 27-Jun, not 22-Jun: approximating a month
    as 30 days drops ~5 days a year and the error compounds every cycle. Jan 31 +
    1 month clamps to Feb 28/29.
    """
    total = (d.year * 12 + (d.month - 1)) + months
    year, month = divmod(total, 12)
    month += 1
    return d.replace(year=year, month=month,
                     day=min(d.day, calendar.monthrange(year, month)[1]))


def next_due(last_ts, months: int | None) -> date | None:
    """Next due date, or None if the tier has no interval or was never done."""
    if not months or not last_ts:
        return None
    return add_months(ak_date(last_ts), months)
