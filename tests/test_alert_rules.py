"""Charger-health alert rules: thresholds, feed-down detection, reminders."""

from datetime import datetime, timedelta, timezone

from app.alert_rules import (
    SilentCharger,
    feed_down_reason,
    find_burst,
    fmt_duration,
    is_offline_idle,
    is_offline_mid_session,
    is_persistent_fault,
    is_refresh_stalled,
    reminder_due,
)

NOW = datetime(2026, 12, 9, 20, 0, tzinfo=timezone.utc)


def ago(minutes: float) -> datetime:
    return NOW - timedelta(minutes=minutes)


# ── Offline thresholds ────────────────────────────────────────────────────────

def test_one_late_heartbeat_is_not_offline():
    # 900 s check-ins: gaps of 20–33 min happened routinely and are not outages.
    assert not is_offline_idle(20)
    assert not is_offline_idle(33)
    assert not is_offline_idle(35)


def test_two_missed_checkins_plus_grace_is_offline():
    assert is_offline_idle(35.5)
    assert is_offline_idle(199)


def test_mid_session_needs_an_active_transaction():
    assert not is_offline_mid_session(60, has_active_tx=False)


def test_mid_session_tolerates_the_longest_metervalues_gap():
    # Longest in-session MeterValues gap seen: 342 s (ARG-Left).
    assert not is_offline_mid_session(342 / 60, has_active_tx=True)
    assert not is_offline_mid_session(8, has_active_tx=True)
    assert is_offline_mid_session(8.5, has_active_tx=True)


# ── Faults ────────────────────────────────────────────────────────────────────

def test_fault_must_persist_ten_minutes():
    assert not is_persistent_fault("Faulted", ago(9), NOW)
    assert is_persistent_fault("Faulted", ago(11), NOW)
    assert is_persistent_fault("Unavailable", ago(30), NOW)


def test_other_statuses_are_not_faults():
    for status in ("Available", "Charging", "Preparing", "SuspendedEV", "Finishing", None):
        assert not is_persistent_fault(status, ago(120), NOW)


# ── Reminders and refresh-job health ──────────────────────────────────────────

def test_one_reminder_after_four_hours():
    assert not reminder_due(ago(3 * 60 + 59), reminder_sent=False, now=NOW)
    assert reminder_due(ago(4 * 60), reminder_sent=False, now=NOW)
    assert not reminder_due(ago(10 * 60), reminder_sent=True, now=NOW)


def test_refresh_stall():
    assert not is_refresh_stalled(ago(1), NOW)
    assert not is_refresh_stalled(ago(5), NOW)
    assert is_refresh_stalled(ago(6), NOW)
    assert is_refresh_stalled(None, NOW)


# ── Data feed down ────────────────────────────────────────────────────────────

def test_webhook_traffic_gap_is_feed_down():
    reason = feed_down_reason(ago(11), [], NOW)
    assert reason == "no LynkWell webhook traffic for 11 min"


def test_normal_traffic_and_no_silent_chargers_is_fine():
    assert feed_down_reason(ago(1.5), [], NOW) is None


def test_no_webhook_rows_at_all_is_feed_down():
    assert feed_down_reason(None, [], NOW) is not None


def test_three_chargers_at_two_sites_going_quiet_together_is_feed_down():
    silent = [
        SilentCharger("CL-A", "cooper", ago(50)),
        SilentCharger("CL-B", "cooper", ago(48)),
        SilentCharger("Delta - Left", "delta", ago(46)),
    ]
    reason = feed_down_reason(ago(1), silent, NOW)
    assert reason is not None
    assert "3 chargers at 2 sites" in reason


def test_three_chargers_at_one_site_is_a_site_outage_not_feed_down():
    silent = [
        SilentCharger("CL-A", "cooper", ago(50)),
        SilentCharger("CL-B", "cooper", ago(49)),
        SilentCharger("CL-C", "cooper", ago(48)),
    ]
    assert find_burst(silent) == []
    assert feed_down_reason(ago(1), silent, NOW) is None


def test_two_chargers_is_not_a_burst():
    silent = [
        SilentCharger("CL-A", "cooper", ago(50)),
        SilentCharger("Delta - Left", "delta", ago(49)),
    ]
    assert find_burst(silent) == []


def test_unrelated_outages_hours_apart_are_not_a_burst():
    # A long real outage (AT Charger #1) plus two later, independent ones.
    silent = [
        SilentCharger("AT Charger #1", "alyeska", ago(199)),
        SilentCharger("CL-A", "cooper", ago(60)),
        SilentCharger("Delta - Left", "delta", ago(40)),
    ]
    assert find_burst(silent) == []


def test_burst_window_is_five_minutes():
    inside = [
        SilentCharger("CL-A", "cooper", ago(45)),
        SilentCharger("CL-B", "cooper", ago(42)),
        SilentCharger("Glennallen", "glennallen", ago(40)),
    ]
    assert len(find_burst(inside)) == 3
    outside = [
        SilentCharger("CL-A", "cooper", ago(46)),
        SilentCharger("CL-B", "cooper", ago(42)),
        SilentCharger("Glennallen", "glennallen", ago(40.5)),
    ]
    assert find_burst(outside) == []


def test_burst_picks_the_largest_group():
    silent = [
        SilentCharger("AT Charger #1", "alyeska", ago(300)),
        SilentCharger("CL-A", "cooper", ago(44)),
        SilentCharger("CL-B", "cooper", ago(43)),
        SilentCharger("Delta - Left", "delta", ago(42)),
        SilentCharger("Delta - Right", "delta", ago(41)),
    ]
    names = [c.name for c in find_burst(silent)]
    assert names == ["CL-A", "CL-B", "Delta - Left", "Delta - Right"]


# ── Formatting ────────────────────────────────────────────────────────────────

def test_fmt_duration():
    assert fmt_duration(0.4) == "0 min"
    assert fmt_duration(45) == "45 min"
    assert fmt_duration(60) == "1 h"
    assert fmt_duration(125) == "2 h 5 min"
    assert fmt_duration(3 * 24 * 60 + 4 * 60) == "3 d 4 h"
