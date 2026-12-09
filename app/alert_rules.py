"""Decision rules for the charger-health alerts, kept free of database access.

app/alerts.py gathers the facts (charger_health, active transactions, webhook
traffic, connector statuses) and asks these functions what they mean. Keeping
the rules here lets tests/test_alert_rules.py pin every threshold without a
database.

Thresholds come from 16 days of history (2026-11-23 → 2026-12-09):
  * Chargers check in every 900 s. The ARG Tritiums do it with clock-aligned
    connector-0 MeterValues rather than Heartbeat, which is why "last seen" must
    include meter_values_parsed (charger_health.last_seen_at does).
  * Longest silence per charger was ≤ 33 min, except one real outage (199 min).
    35 min = two missed check-ins + 5 min grace. 20 min fired on a single late
    heartbeat, 21–81 times per charger.
  * MeterValues during a session: median 10 s, max 342 s. 8 min clears that.
  * LynkWell webhook traffic normally arrives every 1–2 min network-wide.
  * 147 fault alerts in 16 days, mostly self-clearing within minutes.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

IDLE_OFFLINE_MIN        = 35   # no message at all
MID_SESSION_OFFLINE_MIN = 8    # no message while a transaction is open
ACTIVE_TX_LOOKBACK_H    = 12   # a transaction with no MeterValues for 12 h is not "active"
FEED_DOWN_MIN           = 10   # newest LynkWell webhook older than this → feed down
BURST_WINDOW_MIN        = 5    # chargers going silent together …
BURST_MIN_CHARGERS      = 3    # … at least this many …
BURST_MIN_SITES         = 2    # … across at least this many sites → feed down, not chargers
FAULT_PERSIST_MIN       = 10   # Faulted/Unavailable must last this long to alert
REMINDER_AFTER_H        = 4    # one reminder while an outage stays open
REFRESH_STALL_MIN       = 5    # charger_health not refreshed (pg_cron job stuck)

FAULT_STATUSES = frozenset({"Faulted", "Unavailable"})


def minutes_between(earlier: datetime, later: datetime) -> float:
    return (later - earlier).total_seconds() / 60.0


def is_offline_idle(silence_min: float) -> bool:
    return silence_min > IDLE_OFFLINE_MIN


def is_offline_mid_session(silence_min: float, has_active_tx: bool) -> bool:
    return has_active_tx and silence_min > MID_SESSION_OFFLINE_MIN


def reminder_due(opened_at: datetime, reminder_sent: bool, now: datetime) -> bool:
    return not reminder_sent and now - opened_at >= timedelta(hours=REMINDER_AFTER_H)


def is_refresh_stalled(refreshed_at: datetime | None, now: datetime) -> bool:
    return refreshed_at is None or minutes_between(refreshed_at, now) > REFRESH_STALL_MIN


def is_persistent_fault(status: str | None, status_at: datetime, now: datetime) -> bool:
    return status in FAULT_STATUSES and minutes_between(status_at, now) > FAULT_PERSIST_MIN


@dataclass(frozen=True)
class SilentCharger:
    name: str
    site_id: str | None
    last_seen_at: datetime


def find_burst(silent: list[SilentCharger]) -> list[SilentCharger]:
    """The largest group of idle-offline chargers that went quiet together.

    Every charger here has crossed the idle threshold, and the threshold is the
    same for all of them, so "crossed it within the same 5 minutes" is the same
    as "last seen within 5 minutes of each other". Returns [] unless the group
    has at least BURST_MIN_CHARGERS chargers at BURST_MIN_SITES distinct sites.
    A charger with no site counts as its own site.
    """
    ordered = sorted(silent, key=lambda c: c.last_seen_at)
    best: list[SilentCharger] = []
    window = timedelta(minutes=BURST_WINDOW_MIN)
    for i, first in enumerate(ordered):
        group = [c for c in ordered[i:] if c.last_seen_at - first.last_seen_at <= window]
        sites = {c.site_id or f"none:{c.name}" for c in group}
        if (len(group) >= BURST_MIN_CHARGERS and len(sites) >= BURST_MIN_SITES
                and len(group) > len(best)):
            best = group
    return best


def feed_down_reason(
    newest_webhook_at: datetime | None,
    silent: list[SilentCharger],
    now: datetime,
) -> str | None:
    """Why the data feed looks down, or None if it looks fine."""
    if newest_webhook_at is None:
        return "no LynkWell webhook traffic on record"
    quiet = minutes_between(newest_webhook_at, now)
    if quiet > FEED_DOWN_MIN:
        return f"no LynkWell webhook traffic for {quiet:.0f} min"
    burst = find_burst(silent)
    if burst:
        sites = {c.site_id or f"none:{c.name}" for c in burst}
        names = ", ".join(c.name for c in burst)
        return f"{len(burst)} chargers at {len(sites)} sites went silent together ({names})"
    return None


def fmt_duration(minutes: float) -> str:
    """'45 min', '2 h 5 min', '3 d 4 h'."""
    m = max(0, int(round(minutes)))
    if m < 60:
        return f"{m} min"
    h, m = divmod(m, 60)
    if h < 48:
        return f"{h} h {m} min" if m else f"{h} h"
    d, h = divmod(h, 24)
    return f"{d} d {h} h" if h else f"{d} d"
