"""Watched VID alerts: capture, link, the two alerts, never twice, staff only.

The DB tests replay the R2's first visit to Glennallen on 2026-12-19: VID
Authorize, then five minutes later an app start under a different token.
"""

from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg
import pytest

from app import watched_vids as wv
from tests.conftest import TEST_DATABASE_URL, make_client

GLN = "as_LYHe6mZTRKiFfziSNJFvJ"     # Glennallen (Autel)
ARG_L = "as_cnIGqQ0DoWdFCo7zSrN01"   # ARG - Left (Tritium, no real voltage)
R2 = "70697ee23d04"
LUCID = "ac965b5be769"
KRIS_TOKEN = "34GHJNQENSNK7767T65P"
R2_TOKEN = "E0PWNIDGJ5731IEJ33L2"
UTC = timezone.utc


# ── Pure logic ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("tag,expected", [
    ("VID:AC965B5BE769", LUCID),          # ABB / Alpitronic
    ("VID:ac965b5be769", LUCID),          # Autel / Tritium
    ("vid:ac:96:5b:5b:e7:69", LUCID),
    (" VID:70697EE23D04 ", R2),
    ("34GHJNQENSNK7767T65P", "34ghjnqensnk7767t65p"),
    (None, ""),
])
def test_normalize_vid(tag, expected):
    assert wv.normalize_vid(tag) == expected


def test_fingerprint_gravity_session():
    t = datetime(2026, 11, 9, 23, 0, tzinfo=UTC)
    samples = [(t, 0, 1_000_000, 0),            # SoC 0 before the car reports it
               (t + timedelta(minutes=1), 22, 1_000_500, 880),
               (t + timedelta(minutes=30), 73, 1_067_600, 905.6)]
    fp = wv.fingerprint(samples, GLN)
    assert (fp.soc_start, fp.soc_end, fp.kwh, fp.vmax) == (22, 73, 67.6, 906)
    assert fp.kwh_per_100pct == pytest.approx(132.5, abs=0.1)
    assert wv.summary_line(fp) == "22→73% · 67.6 kWh · ~133 kWh per 100% · 906 V max"


def test_fingerprint_skips_tritium_voltage_and_small_gains():
    t = datetime(2026, 11, 14, 23, 0, tzinfo=UTC)
    fp = wv.fingerprint([(t, 40, 0, 280), (t + timedelta(minutes=5), 42, 3000, 281)], ARG_L)
    assert fp.vmax is None
    assert fp.kwh_per_100pct is None          # 2 % gain is noise
    assert "no fingerprint" in wv.summary_line(fp)


def test_fmt_ak_and_tokens():
    assert wv.fmt_ak(datetime(2026, 12, 20, 0, 52, 58, tzinfo=UTC)) == "3:52 PM AKST, Sat Dec 19"
    assert wv.fmt_ak(datetime(2026, 7, 1, 20, 5, tzinfo=UTC)) == "12:05 PM AKDT, Wed Jul 1"
    labels = {KRIS_TOKEN: "Kris"}
    assert wv.token_text(KRIS_TOKEN, labels) == "34GHJNQENSNK… (Kris)"
    assert wv.started_by("App", R2_TOKEN, labels) == "App · E0PWNIDGJ573…"
    assert wv.started_by(None, None, labels) == "No session started yet"


# ── Against a database ────────────────────────────────────────────────────────

db_only = pytest.mark.skipif(not TEST_DATABASE_URL, reason="TEST_DATABASE_URL not set")


@pytest.fixture
def clean(db):
    db.execute("DELETE FROM watched_vid_hits; DELETE FROM ocpp_events; "
               "DELETE FROM authorize_methods; DELETE FROM meter_values_parsed; "
               "DELETE FROM fired_alerts; UPDATE watched_vids SET enabled = true")
    return db


_n = 0


def _event(db, at, action, payload, asset=GLN, connector=None):
    global _n
    _n += 1
    return db.execute(
        "INSERT INTO ocpp_events (whevt_id, received_at, action, message_type, asset_id, "
        "action_payload, connector_id) VALUES (%s, %s, %s, 'CALL', %s, %s, %s) RETURNING whevt_id",
        (f"whevt_{_n}", at, action, asset, psycopg.types.json.Jsonb(payload), connector),
    ).fetchone()[0]


def _r2_start(db, t0):
    """After the VID Authorize at t0: app start 5 min later, then 40 min of charging."""
    start = t0 + timedelta(minutes=5, seconds=9)
    _event(db, start - timedelta(seconds=9), "Authorize", {"idTag": R2_TOKEN})
    wid = _event(db, start, "StartTransaction",
                 {"idTag": R2_TOKEN, "connectorId": 1, "meterStart": 9655606,
                  "timestamp": start.isoformat()}, connector=1)
    db.execute(
        "INSERT INTO authorize_methods (start_whevt_id, asset_id, connector_id, start_received_at, "
        "id_tags, id_tag_effective, authorization_method) VALUES (%s, %s, 1, %s, %s, %s, 'App')",
        (wid, GLN, start, [R2_TOKEN], R2_TOKEN))
    for i, (soc, wh, v) in enumerate([(20, 9655606, 360), (45, 9677000, 385), (67, 9699215, 390)]):
        db.execute(
            "INSERT INTO meter_values_parsed (station_id, connector_id, transaction_id, ts, soc, "
            "energy_wh, voltage_v) VALUES (%s, 1, 1331075, %s, %s, %s, %s)",
            (GLN, start + timedelta(minutes=1 + 20 * i), soc, wh, v))
    return start


def _stop(db, at):
    _event(db, at, "StopTransaction",
            {"idTag": R2_TOKEN, "transactionId": 1331075, "timestamp": at.isoformat()})


def _run(at):
    fired = []
    with psycopg.connect(TEST_DATABASE_URL, autocommit=True) as conn:
        counts = wv.check_watched_vids(conn, fire=lambda _c, **kw: fired.append(kw),
                                       name_of=lambda a: {GLN: "Glennallen"}.get(a, a), now=at)
    return counts, fired


def _hit(db):
    return db.execute(
        "SELECT connector_id, id_tag_effective, auth_method, link_confidence, transaction_id, "
        "soc_start, soc_end, kwh, kwh_per_100pct, vmax FROM watched_vid_hits").fetchone()


@db_only
def test_r2_visit_alerts_once_then_summarizes(clean):
    t0 = datetime.now(UTC) - timedelta(hours=1)
    _event(clean, t0, "Authorize", {"idTag": "VID:70697EE23D04"})

    # A minute in: captured, but waiting for the session to start.
    assert _run(t0 + timedelta(minutes=1)) == ((0, 0), [])
    assert clean.execute("SELECT count(*) FROM watched_vid_hits").fetchone()[0] == 1
    start = _r2_start(clean, t0)

    # The start arrived: first alert, with connector and account.
    (first, summaries), fired = _run(start + timedelta(seconds=30))
    assert (first, summaries) == (1, 0)
    a = fired[0]
    assert a["asset_id"] == GLN and a["evse_name"] == "Glennallen"
    assert a["subject"] == "👁 Watched VID: Rivian R2 (Glennallen 2026-12-19) — Glennallen"
    assert "Connector 1" in a["message"] and "App · E0PWNIDGJ573…" in a["message"]
    assert _hit(clean)[:4] == (1, R2_TOKEN, "App", "next_start")

    # Still charging: nothing more.
    assert _run(start + timedelta(minutes=20)) == ((0, 0), [])

    # Stopped: one summary with the fingerprint, then silence.
    _stop(clean, start + timedelta(minutes=44))
    (first, summaries), fired = _run(start + timedelta(minutes=45))
    assert (first, summaries) == (0, 1)
    assert "20→67% · 43.6 kWh · ~93 kWh per 100% · 390 V max" in fired[0]["message"]
    tx, s0, s1, kwh, per100, vmax = _hit(clean)[4:]
    assert (tx, s0, s1, vmax) == (1331075, 20, 67, 390)
    assert (float(kwh), float(per100)) == (43.61, 92.8)
    assert _run(start + timedelta(minutes=50)) == ((0, 0), [])


@db_only
def test_authorize_with_no_session(clean):
    t0 = datetime.now(UTC) - timedelta(hours=1)
    _event(clean, t0, "Authorize", {"idTag": "VID:ac965b5be769"}, asset=ARG_L)

    assert _run(t0 + timedelta(minutes=5)) == ((0, 0), [])          # still waiting
    (first, _), fired = _run(t0 + timedelta(minutes=6))
    assert first == 1
    assert "Started by: No session started yet" in fired[0]["message"]
    assert _run(t0 + timedelta(minutes=11)) == ((0, 0), [])         # no summary, ever
    assert clean.execute("SELECT enriched_at IS NOT NULL FROM watched_vid_hits").fetchone()[0]


@db_only
def test_account_token_is_named(clean):
    t0 = datetime.now(UTC) - timedelta(hours=1)
    _event(clean, t0, "Authorize", {"idTag": "VID:AC965B5BE769"})
    wid = _event(clean, t0 + timedelta(seconds=20), "StartTransaction",
                 {"idTag": KRIS_TOKEN, "connectorId": 2,
                  "timestamp": (t0 + timedelta(seconds=20)).isoformat()}, connector=2)
    clean.execute(
        "INSERT INTO authorize_methods (start_whevt_id, asset_id, connector_id, start_received_at, "
        "id_tags, id_tag_vid, id_tag_effective, authorization_method) "
        "VALUES (%s, %s, 2, %s, %s, 'VID:AC965B5BE769', %s, 'App')",
        (wid, GLN, t0, ["VID:AC965B5BE769", KRIS_TOKEN], KRIS_TOKEN))
    _, fired = _run(t0 + timedelta(minutes=1))
    assert "App · 34GHJNQENSNK… (Kris)" in fired[0]["message"]
    assert "may be another car" not in fired[0]["message"]
    assert _hit(clean)[3] == "vid"


@db_only
def test_stale_and_disabled_send_nothing(clean):
    now = datetime.now(UTC)
    _event(clean, now - timedelta(hours=3), "Authorize", {"idTag": "VID:70697ee23d04"})
    assert _run(now) == ((0, 0), [])
    assert clean.execute("SELECT count(*) FROM watched_vid_hits WHERE notified_at IS NOT NULL "
                         "AND summary_notified_at IS NOT NULL").fetchone()[0] == 1

    clean.execute("UPDATE watched_vids SET enabled = false WHERE vid = %s", (LUCID,))
    _event(clean, now - timedelta(minutes=10), "Authorize", {"idTag": "VID:ac965b5be769"})
    assert _run(now) == ((0, 0), [])
    assert clean.execute("SELECT count(*) FROM watched_vid_hits WHERE vid = %s",
                         (LUCID,)).fetchone()[0] == 0


@db_only
def test_migration_backfill_sends_nothing(clean):
    t0 = datetime.now(UTC) - timedelta(minutes=30)
    _event(clean, t0, "Authorize", {"idTag": "VID:AC965B5BE769"})
    clean.execute((Path(__file__).resolve().parents[1]
                   / "app/migrations/20261220_watched_vids.sql").read_text())
    assert _run(t0 + timedelta(minutes=10)) == ((0, 0), [])
    assert clean.execute("SELECT count(*) FROM watched_vid_hits").fetchone()[0] == 1


# ── Staff only ────────────────────────────────────────────────────────────────

STAFF = "00000000-0000-0000-0000-000000000011"
HOST = "00000000-0000-0000-0000-000000000012"   # site host restricted to EVSE "X"


@pytest.fixture
def people(clean):
    clean.execute("DELETE FROM alert_subscriptions; DELETE FROM portal_users; DELETE FROM auth.users")
    for uid, email, evse in [(STAFF, "kris.hall@rechargealaska.net", None),
                             (HOST, "host@chugachelectric.com", ["X"])]:
        clean.execute("INSERT INTO auth.users (id, email) VALUES (%s, %s)", (uid, email))
        clean.execute("INSERT INTO portal_users (email, allowed_evse_ids) VALUES (%s, %s)",
                      (email, evse))
        # Even a subscription row for the host must not deliver.
        clean.execute("INSERT INTO alert_subscriptions (user_id, alert_type, enabled, "
                      "email_enabled, push_enabled) VALUES (%s, 'watched_vid', true, true, true)",
                      (uid,))
    return clean


@db_only
def test_delivery_reaches_staff_only(people, monkeypatch):
    from app import alerts
    emails, pushes, banners = [], [], []
    monkeypatch.setattr(alerts, "_send_email_to", lambda to, s, b: emails.append(to))
    monkeypatch.setattr(alerts, "_send_push", lambda _c, ids, *a: pushes.append(sorted(ids)))
    monkeypatch.setattr(alerts, "_broadcast", lambda *a, **k: banners.append((a, k)))
    with psycopg.connect(TEST_DATABASE_URL, autocommit=True) as conn:
        alerts._fire_watched_vid(conn, asset_id="X", evse_name="CEA HQ", subject="s",
                                 message="m", title="t", rows=[("a", "b")], timestamp_ak="now")
    assert emails == ["kris.hall@rechargealaska.net"]
    assert pushes == [[STAFF]]
    (args, _), = banners
    assert args[1] is None                       # banner scope: unrestricted clients only
    assert people.execute("SELECT alert_type, asset_id FROM fired_alerts").fetchall() == [
        ("watched_vid", "X")]


@db_only
def test_history_hides_watched_vid_from_non_staff(people):
    people.execute("INSERT INTO fired_alerts (alert_type, asset_id, evse_name, message) VALUES "
                   "('watched_vid', 'X', 'CEA HQ', 'VID ac965b5be769'), "
                   "('fault', 'X', 'CEA HQ', 'Faulted')")
    with make_client("host@chugachelectric.com", HOST) as c:
        types = [a["alert_type"] for a in c.get("/api/alerts/history").json()["alerts"]]
    assert types == ["fault"]
    with make_client("kris.hall@rechargealaska.net", STAFF) as c:
        types = {a["alert_type"] for a in c.get("/api/alerts/history").json()["alerts"]}
        subs = {s["alert_type"] for s in c.get("/api/alerts/subscriptions").json()["subscriptions"]}
    assert types == {"watched_vid", "fault"}
    assert "watched_vid" in subs
    with make_client("host@chugachelectric.com", HOST) as c:
        subs = {s["alert_type"] for s in c.get("/api/alerts/subscriptions").json()["subscriptions"]}
    assert "watched_vid" not in subs


@db_only
def test_retrying_car_is_one_visit(clean):
    """CEA HQ, 2026-10-14: seven Authorizes in 50 minutes, one session."""
    t0 = datetime.now(UTC) - timedelta(hours=1, minutes=30)
    tries = (0, 6, 13, 33, 44, 47, 56)
    sent = []
    for minute in range(0, 70):                      # the alert thread, once a minute
        if minute in tries:                          # events arrive as they happen
            t = t0 + timedelta(minutes=minute)
            _event(clean, t, "Authorize", {"idTag": "VID:AC965B5BE769"})
            if minute == 47:                         # the 6th try took
                _event(clean, t + timedelta(seconds=30), "StartTransaction",
                       {"idTag": "VID:AC965B5BE769", "connectorId": 1,
                        "timestamp": (t + timedelta(seconds=30)).isoformat()}, connector=1)
        _, fired = _run(t0 + timedelta(minutes=minute, seconds=45))
        sent += [f["message"] for f in fired if "Watched VID:" in f["subject"]]
    assert len(sent) == 2, sent
    assert "No session started yet" in sent[0]       # the try at +13 (+0 and +6 retried)
    assert "AutoCharge" not in sent[0] and "VID:AC965B5B" in sent[1]


@db_only
def test_back_to_back_sessions_get_their_own_transaction(clean):
    t0 = datetime.now(UTC) - timedelta(hours=1)
    _event(clean, t0, "Authorize", {"idTag": "VID:ac965b5be769"})
    start = t0 + timedelta(seconds=20)
    _event(clean, start, "StartTransaction",
           {"idTag": "VID:ac965b5be769", "connectorId": 1, "timestamp": start.isoformat()},
           connector=1)
    # The previous session's last samples, a minute before this one started.
    for tx, ts, soc in [(111, start - timedelta(minutes=1), 60), (222, start + timedelta(seconds=5), 61),
                        (222, start + timedelta(minutes=10), 70)]:
        clean.execute("INSERT INTO meter_values_parsed (station_id, connector_id, transaction_id, ts, "
                      "soc, energy_wh, voltage_v) VALUES (%s, 1, %s, %s, %s, %s, 700)",
                      (GLN, tx, ts, soc, soc * 1000))
    _run(start + timedelta(minutes=1))
    _run(start + timedelta(hours=3, minutes=1))       # no stop: closes at SESSION_MAX
    assert _hit(clean)[4:7] == (222, 61, 70)
