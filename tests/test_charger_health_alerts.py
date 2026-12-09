"""_check_charger_health end to end, minute by minute, with the database faked.

The loaders and the alert_state claims are replaced by an in-memory world, so
these tests drive the real orchestration in app/alerts.py: what opens, what is
held back, what is reminded, what recovers, and that nothing is sent twice.
"""

from datetime import datetime, timedelta, timezone

import pytest

from app import alerts
from app.alerts import _Charger, _OpenAlert

T0 = datetime(2026, 12, 9, 20, 0, tzinfo=timezone.utc)


class World:
    def __init__(self):
        self.now = T0
        self.chargers: dict[str, _Charger] = {}
        self.webhook_at = T0
        self.refreshed_at = T0
        self.active_tx: dict[str, int] = {}
        self.faults: dict[str, list[dict]] = {}
        self.rows: dict[int, dict] = {}     # alert_state
        self.sent: list[dict] = []
        self._next = 1

    # ── setup helpers ─────────────────────────────────────────────────────────
    def add(self, cid, site, seen_min_ago=1.0):
        self.chargers[cid] = _Charger(cid, f"as_{cid}", cid, site,
                                      self.now - timedelta(minutes=seen_min_ago))

    def seen(self, cid):
        c = self.chargers[cid]
        self.chargers[cid] = _Charger(c.charger_id, c.asset_id, c.name, c.site_id, self.now)

    def advance(self, minutes, *, feed_ok=True):
        self.now += timedelta(minutes=minutes)
        self.refreshed_at = self.now
        if feed_ok:
            self.webhook_at = self.now

    def tick(self):
        before = len(self.sent)
        alerts._check_charger_health(None, now=self.now)
        return self.sent[before:]

    # ── fakes ─────────────────────────────────────────────────────────────────
    def install(self, mp):
        mp.setattr(alerts, "_load_chargers",
                   lambda conn: (list(self.chargers.values()), self.refreshed_at))
        mp.setattr(alerts, "_newest_webhook_at", lambda conn: self.webhook_at)
        mp.setattr(alerts, "_active_transactions", lambda conn, ids: dict(self.active_tx))
        mp.setattr(alerts, "_load_faulted_connectors", lambda conn, ids: dict(self.faults))
        mp.setattr(alerts, "_load_open_alerts", self._open)
        mp.setattr(alerts, "_claim_open", self._claim_open)
        mp.setattr(alerts, "_claim_resolve", self._claim_resolve)
        mp.setattr(alerts, "_claim_reminder", self._claim_reminder)
        mp.setattr(alerts, "_send", lambda conn, **kw: self.sent.append(kw))

    def _open(self, conn):
        return {(r["charger_id"], r["type"]): _OpenAlert(i, r["opened_at"], r["reminder"], r["detail"])
                for i, r in self.rows.items() if r["resolved_at"] is None}

    def _claim_open(self, conn, charger_id, state_type, detail):
        if any(r["charger_id"] == charger_id and r["type"] == state_type and r["resolved_at"] is None
               for r in self.rows.values()):
            return False
        self.rows[self._next] = {"charger_id": charger_id, "type": state_type, "detail": detail,
                                 "opened_at": self.now, "reminder": False, "resolved_at": None}
        self._next += 1
        return True

    def _claim_resolve(self, conn, row_id):
        if self.rows[row_id]["resolved_at"] is not None:
            return False
        self.rows[row_id]["resolved_at"] = self.now
        return True

    def _claim_reminder(self, conn, row_id):
        r = self.rows[row_id]
        if r["reminder"] or r["resolved_at"] is not None:
            return False
        r["reminder"] = True
        return True


@pytest.fixture
def world(monkeypatch):
    w = World()
    w.install(monkeypatch)
    return w


def subjects(sent):
    return [s["subject"] for s in sent]


# ── Offline, idle ─────────────────────────────────────────────────────────────

def test_idle_outage_alerts_once_reminds_once_and_recovers(world):
    world.add("CL-A", "cooper", seen_min_ago=30)
    assert world.tick() == []                      # 30 min: one late check-in, fine

    world.advance(6)                               # 36 min silent
    sent = world.tick()
    assert subjects(sent) == ["⚠ Charger Offline: CL-A"]
    assert sent[0]["alert_type"] == "offline_idle"
    assert sent[0]["message"].startswith("No messages for 36 min (last seen ")

    for _ in range(10):                            # every minute after: silence
        world.advance(1)
        assert world.tick() == []

    world.advance(4 * 60)                          # still out 4 h later
    assert subjects(world.tick()) == ["⚠ Still Offline: CL-A"]
    world.advance(60)
    assert world.tick() == []                      # only one reminder

    world.advance(1)
    world.seen("CL-A")
    sent = world.tick()
    assert subjects(sent) == ["✅ Charger Back Online: CL-A"]
    assert sent[0]["recovered"] is True
    # Silent from 30 min before T0 until now: 30 + 6 + 10 + 240 + 60 + 1 = 347 min.
    assert sent[0]["message"] == "Back online — no messages for 5 h 47 min"

    world.advance(1)
    assert world.tick() == []


def test_charger_never_heard_from_is_not_alerted(world):
    world.chargers["new"] = _Charger("new", "as_new", "new", "moose", None)
    world.advance(600)
    assert world.tick() == []


def test_outage_of_a_charger_that_left_charger_health_closes_silently(world):
    world.add("CL-A", "cooper", seen_min_ago=40)
    assert len(world.tick()) == 1
    del world.chargers["CL-A"]                     # retired / deactivated
    world.advance(1)
    assert world.tick() == []
    assert all(r["resolved_at"] is not None for r in world.rows.values())


# ── Offline, mid-session ──────────────────────────────────────────────────────

def test_mid_session_silence_alerts_and_suppresses_idle(world):
    world.add("ARG-L", "arg", seen_min_ago=0)
    world.active_tx = {"as_ARG-L": 110830}

    world.advance(8, feed_ok=True)
    assert world.tick() == []                      # 8 min: within the 342 s-max margin

    world.advance(1)
    sent = world.tick()
    assert subjects(sent) == ["⚠ Charger Offline Mid-Session: ARG-L"]
    assert "during an active session" in sent[0]["message"]

    world.active_tx = {}                           # session drops out of the 12 h window
    world.advance(40)                              # 49 min silent: idle would fire…
    assert world.tick() == []                      # …but it is the same outage

    world.seen("ARG-L")
    sent = world.tick()
    assert subjects(sent) == ["✅ Charger Back Online: ARG-L"]
    assert sent[0]["alert_type"] == "offline_mid_session"


def test_quiet_charger_without_a_session_is_not_mid_session(world):
    # The old bug: the last session ever looked open, so every 15-min heartbeat
    # gap after it fired "offline mid-session".
    world.add("CL-B", "cooper", seen_min_ago=0)
    world.advance(14)
    assert world.tick() == []


# ── Data feed down ────────────────────────────────────────────────────────────

def test_webhook_gap_raises_one_feed_alert_and_holds_back_chargers(world):
    for cid, site in [("CL-A", "cooper"), ("Delta-L", "delta"), ("Glennallen", "glenn")]:
        world.add(cid, site, seen_min_ago=1)
    world.advance(11, feed_ok=False)
    sent = world.tick()
    assert subjects(sent) == ["⚠ Data Feed Down"]
    assert sent[0]["alert_type"] == "feed_down"
    assert sent[0]["asset_id"] == alerts.NETWORK_ASSET
    assert sent[0]["message"] == ("Data feed down: no LynkWell webhook traffic for 11 min. "
                                  "Check the app before acting.")

    world.advance(30, feed_ok=False)               # chargers now 42 min silent
    assert world.tick() == []                      # no per-charger pages

    world.advance(1, feed_ok=True)                 # traffic back, chargers too
    for cid in list(world.chargers):
        world.seen(cid)
    sent = world.tick()
    assert subjects(sent) == ["✅ Data Feed Restored"]
    assert sent[0]["message"] == "Data feed restored after 42 min. Charger offline alerts resumed."


def test_chargers_still_silent_after_feed_returns_alert_individually(world):
    world.add("CL-A", "cooper", seen_min_ago=1)
    world.add("Delta-L", "delta", seen_min_ago=1)
    world.advance(40, feed_ok=False)
    assert subjects(world.tick()) == ["⚠ Data Feed Down"]

    world.advance(1, feed_ok=True)                 # feed back; CL-A talks, Delta-L does not
    world.seen("CL-A")
    assert subjects(world.tick()) == ["✅ Data Feed Restored", "⚠ Charger Offline: Delta-L"]


def test_three_chargers_at_two_sites_going_silent_together_is_feed_down(world):
    world.add("CL-A", "cooper", seen_min_ago=0)
    world.add("CL-B", "cooper", seen_min_ago=0)
    world.add("Delta-L", "delta", seen_min_ago=0)
    world.add("Glennallen", "glenn", seen_min_ago=0)
    world.advance(36)                              # webhooks still flowing (Glennallen talks)
    world.seen("Glennallen")
    sent = world.tick()
    assert subjects(sent) == ["⚠ Data Feed Down"]
    assert "3 chargers at 2 sites went silent together" in sent[0]["message"]


def test_one_site_losing_power_is_three_charger_alerts(world):
    for cid in ("CL-A", "CL-B", "CL-C"):
        world.add(cid, "cooper", seen_min_ago=0)
    world.advance(36)
    assert subjects(world.tick()) == [
        "⚠ Charger Offline: CL-A", "⚠ Charger Offline: CL-B", "⚠ Charger Offline: CL-C"]


# ── Refresh job stalled ───────────────────────────────────────────────────────

def test_stalled_refresh_pauses_offline_alerts(world):
    world.add("CL-A", "cooper", seen_min_ago=40)
    assert subjects(world.tick()) == ["⚠ Charger Offline: CL-A"]

    # charger_health stops refreshing; its last_seen_at freezes.
    world.now += timedelta(minutes=6)
    world.webhook_at = world.now
    sent = world.tick()
    assert subjects(sent) == ["⚠ Charger Status Refresh Stalled"]
    assert sent[0]["alert_type"] == "feed_down"
    assert all(r["resolved_at"] is None for r in world.rows.values())   # CL-A not "recovered"

    world.add("Delta-L", "delta", seen_min_ago=50)                       # would be a new outage
    world.now += timedelta(minutes=1)
    world.webhook_at = world.now
    assert world.tick() == []

    world.refreshed_at = world.now                                       # cron runs again
    assert subjects(world.tick()) == ["✅ Charger Status Refresh Running Again",
                                      "⚠ Charger Offline: Delta-L"]


# ── Faults ────────────────────────────────────────────────────────────────────

def _fault(world, cid, minutes_ago, status="Faulted"):
    world.faults = {f"as_{cid}": [{
        "connector": 1, "status": status, "error_code": "GroundFailure", "vendor_code": "3001",
        "vendor_desc": "Isolation fault", "at": world.now - timedelta(minutes=minutes_ago)}]}


def test_self_clearing_fault_is_not_alerted(world):
    world.add("Delta-L", "delta")
    _fault(world, "Delta-L", minutes_ago=5)
    assert world.tick() == []
    world.faults = {}
    world.advance(1)
    assert world.tick() == []


def test_persistent_fault_alerts_once_and_clears(world):
    world.add("Delta-L", "delta")
    _fault(world, "Delta-L", minutes_ago=11)
    sent = world.tick()
    assert subjects(sent) == ["⚠ Charger Fault: Delta-L"]
    assert sent[0]["message"] == ("Connector 1: Faulted — GroundFailure / 3001 — Isolation fault "
                                  "(for 11 min)")
    world.advance(1)
    world.seen("Delta-L")
    assert world.tick() == []

    world.faults = {}
    world.advance(1)
    sent = world.tick()
    assert subjects(sent) == ["✅ Charger Fault Cleared: Delta-L"]
    assert sent[0]["message"] == "Fault cleared after 13 min"
