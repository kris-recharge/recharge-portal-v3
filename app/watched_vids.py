"""Watched VID alerts: tell staff each time a chosen vehicle ID sends Authorize.

The watch list is public.watched_vids (migration 20261220_watched_vids.sql).
Called once a minute from the alert thread, in four steps:

  1. Capture  Authorize CALLs from the last few hours whose idTag is a watched
              VID go into watched_vid_hits. The ocpp_event_id is unique, so
              rescanning the same hours is harmless and a restart catches up.
  2. Link     Authorize names no connector and no account. The StartTransaction
              on the same charger within LINK_WINDOW supplies both, with
              authorize_methods giving the method (App / AutoCharge / CC / RFID).
  3. Alert    The first alert waits until the session has started, or
              FIRST_ALERT_WAIT has passed, so it can name the account. The R2's
              first visit started 5 minutes after its Authorize. A car that
              keeps retrying is one visit, not one alert per Authorize: see
              _quiet_reason.
  4. Summary  Once the session has ended: SoC gained, kWh, kWh per 100 % SoC and
              peak voltage, the battery fingerprint that tells vehicles sharing
              one VID apart. Sent as a second alert.

Every send is claimed first with UPDATE ... WHERE notified_at IS NULL RETURNING,
so a restart or a second process never sends the same alert twice.

The alert is staff-only: account tokens and VIDs are not for site hosts.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable
from zoneinfo import ZoneInfo

logger = logging.getLogger("rca.alerts.watched_vid")

_AK = ZoneInfo("America/Anchorage")

ALERT_TYPE = "watched_vid"

CAPTURE_LOOKBACK  = timedelta(hours=6)     # rescanned every minute
LINK_WINDOW       = timedelta(minutes=10)  # Authorize → StartTransaction
FIRST_ALERT_WAIT  = timedelta(minutes=6)   # wait this long for the session to start
STALE_AFTER       = timedelta(hours=2)     # older than this: log it, send nothing
VISIT_GAP         = timedelta(minutes=30)  # retries closer than this are one visit
SESSION_MAX       = timedelta(hours=3)     # meter window cap when no stop arrives
MIN_SOC_GAIN      = 3                      # below this, kWh per 100 % is noise

# The ARG Tritiums report ~280 V whatever the battery is, since about Aug 2026.
NO_VOLTAGE_ASSETS = frozenset({
    "as_cnIGqQ0DoWdFCo7zSrN01",   # ARG - Left
    "as_c8rCuPHDd7sV1ynHBVBiq",   # ARG - Right
})

# Same normalization in SQL and Python: 'VID:AC965B5BE769' → 'ac965b5be769'.
_NORM_SQL = "replace(regexp_replace(lower({col}), '^vid:', ''), ':', '')"


def normalize_vid(id_tag: str | None) -> str:
    v = (id_tag or "").strip().lower()
    if v.startswith("vid:"):
        v = v[4:]
    return v.replace(":", "")


# Fire callback: (conn, *, asset_id, evse_name, subject, message, title, rows,
#                 timestamp_ak) -> None
FireFn = Callable[..., None]


# ── Fingerprint ───────────────────────────────────────────────────────────────

@dataclass
class Fingerprint:
    soc_start: float | None
    soc_end: float | None
    kwh: float | None
    kwh_per_100pct: float | None
    vmax: int | None


def fingerprint(samples: list[tuple], asset_id: str) -> Fingerprint:
    """samples: (ts, soc, energy_wh, voltage_v), in time order."""
    # numeric columns arrive as Decimal; float them before any arithmetic.
    socs = [float(s[1]) for s in samples if s[1] is not None and s[1] > 0]
    energy = [float(s[2]) for s in samples if s[2] is not None]
    volts = [float(s[3]) for s in samples if s[3] is not None]

    soc_start = float(socs[0]) if socs else None
    soc_end = float(max(socs)) if socs else None
    kwh = round((max(energy) - min(energy)) / 1000.0, 2) if len(energy) >= 2 else None
    per100 = None
    if kwh is not None and soc_start is not None and soc_end is not None \
            and soc_end - soc_start >= MIN_SOC_GAIN:
        per100 = round(kwh / ((soc_end - soc_start) / 100.0), 1)
    vmax = None
    if volts and asset_id not in NO_VOLTAGE_ASSETS:
        vmax = int(round(max(volts)))
    return Fingerprint(soc_start, soc_end, kwh, per100, vmax)


def summary_line(fp: Fingerprint) -> str:
    parts = []
    if fp.soc_start is not None and fp.soc_end is not None:
        parts.append(f"{fp.soc_start:g}→{fp.soc_end:g}%")
    if fp.kwh is not None:
        parts.append(f"{fp.kwh:.1f} kWh")
    if fp.kwh_per_100pct is not None:
        parts.append(f"~{int(fp.kwh_per_100pct + 0.5)} kWh per 100%")   # half up, not to even
    elif fp.soc_start is not None and fp.soc_end is not None:
        parts.append(f"SoC gain under {MIN_SOC_GAIN}%, no fingerprint")
    if fp.vmax is not None:
        parts.append(f"{fp.vmax} V max")
    return " · ".join(parts) or "No meter data for this session"


# ── Formatting ────────────────────────────────────────────────────────────────

def fmt_ak(dt: datetime) -> str:
    """'3:52 PM AKST, Sat Dec 19' (AKDT in summer)."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    a = dt.astimezone(_AK)
    return f"{a.strftime('%I:%M %p').lstrip('0')} {a.strftime('%Z')}, {a.strftime('%a %b')} {a.day}"


def token_text(token: str | None, labels: dict[str, str]) -> str:
    if not token:
        return "—"
    short = token if len(token) <= 14 else token[:12] + "…"
    name = labels.get(token)
    return f"{short} ({name})" if name else short


def started_by(method: str | None, token: str | None, labels: dict[str, str]) -> str:
    if not token and not method:
        return "No session started yet"
    return f"{method or 'Unknown'} · {token_text(token, labels)}"


# ── Steps ─────────────────────────────────────────────────────────────────────

def _capture(conn, now: datetime) -> int:
    with conn.cursor() as cur:
        cur.execute(
            f"""
            INSERT INTO watched_vid_hits (vid, ocpp_event_id, asset_id, authorize_at)
            SELECT w.vid, e.id, e.asset_id, e.received_at
            FROM ocpp_events e
            JOIN watched_vids w
              ON w.vid = {_NORM_SQL.format(col="e.action_payload->>'idTag'")}
             AND w.enabled
            WHERE e.action = 'Authorize'
              AND e.message_type = 'CALL'
              AND e.asset_id IS NOT NULL
              AND e.received_at >= %s
            ON CONFLICT (ocpp_event_id) DO NOTHING
            """,
            (now - CAPTURE_LOOKBACK,),
        )
        return cur.rowcount or 0


def _link(conn, now: datetime) -> None:
    """Find the session each new hit led to."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT id, vid, asset_id, authorize_at
            FROM watched_vid_hits
            WHERE link_checked_at IS NULL
            ORDER BY authorize_at
            """
        )
        hits = cur.fetchall()

    for hit_id, vid, asset_id, authorize_at in hits:
        with conn.cursor() as cur:
            # A start on this charger after the Authorize, before the window
            # closes and before the same VID authorizes again here (that later
            # hit owns whatever comes after it). Prefer the start that
            # authorize_methods ties to this VID; on a two-connector charger
            # another car may have started in between.
            cur.execute(
                f"""
                SELECT s.received_at,
                       (s.action_payload->>'timestamp')::timestamptz,
                       COALESCE(s.connector_id, (s.action_payload->>'connectorId')::int),
                       COALESCE(am.id_tag_effective, s.action_payload->>'idTag'),
                       am.authorization_method,
                       ({_NORM_SQL.format(col="am.id_tag_vid")} = %(vid)s
                        OR EXISTS (SELECT 1 FROM unnest(am.id_tags) t
                                   WHERE {_NORM_SQL.format(col="t")} = %(vid)s)
                        OR {_NORM_SQL.format(col="s.action_payload->>'idTag'")} = %(vid)s
                       ) AS by_vid
                FROM ocpp_events s
                LEFT JOIN authorize_methods am ON am.start_whevt_id = s.whevt_id
                WHERE s.asset_id = %(asset)s
                  AND s.action = 'StartTransaction'
                  AND s.message_type = 'CALL'
                  AND s.received_at >= %(at)s
                  AND s.received_at <  %(at)s + %(win)s
                  AND NOT EXISTS (
                      SELECT 1 FROM watched_vid_hits h2
                      WHERE h2.asset_id = %(asset)s AND h2.vid = %(vid)s
                        AND h2.authorize_at > %(at)s
                        AND h2.authorize_at < s.received_at)
                ORDER BY by_vid DESC NULLS LAST, s.received_at
                LIMIT 1
                """,
                {"vid": vid, "asset": asset_id, "at": authorize_at, "win": LINK_WINDOW},
            )
            row = cur.fetchone()

            if row:
                start_rx, start_ts, conn_id, token, method, by_vid = row
                cur.execute(
                    """
                    UPDATE watched_vid_hits
                       SET start_received_at = %s, start_ts = %s, connector_id = %s,
                           id_tag_effective = %s, auth_method = %s,
                           link_confidence = %s, link_checked_at = now()
                     WHERE id = %s
                    """,
                    (start_rx, start_ts or start_rx, conn_id, token, method,
                     "vid" if by_vid else "next_start", hit_id),
                )
            elif now - authorize_at >= LINK_WINDOW:
                # No session followed. Nothing to fingerprint either.
                cur.execute(
                    "UPDATE watched_vid_hits SET link_checked_at = now(), enriched_at = now() "
                    "WHERE id = %s",
                    (hit_id,),
                )


def _enrich(conn, now: datetime) -> None:
    """Fingerprint each linked session once it has ended."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT id, asset_id, connector_id, start_received_at, start_ts, transaction_id
            FROM watched_vid_hits
            WHERE enriched_at IS NULL AND start_received_at IS NOT NULL
            ORDER BY authorize_at
            """
        )
        hits = cur.fetchall()

    for hit_id, asset_id, conn_id, start_rx, start_ts, tx in hits:
        with conn.cursor() as cur:
            if tx is None:
                # The transaction whose first sample is nearest the start. Not
                # simply the first sample after it: a session started right
                # after the last one on this connector would pick up the old
                # transaction's final samples.
                cur.execute(
                    """
                    SELECT transaction_id FROM meter_values_parsed
                    WHERE station_id = %(asset)s
                      AND connector_id IS NOT DISTINCT FROM %(conn)s
                      AND transaction_id IS NOT NULL
                      AND ts BETWEEN %(t)s - interval '2 minutes' AND %(t)s + interval '10 minutes'
                    GROUP BY transaction_id
                    HAVING min(ts) >= %(t)s - interval '2 minutes'
                    ORDER BY abs(extract(epoch FROM min(ts) - %(t)s))
                    LIMIT 1
                    """,
                    {"asset": asset_id, "conn": conn_id, "t": start_ts},
                )
                r = cur.fetchone()
                tx = r[0] if r else None

            # Ended: its StopTransaction arrived, the next session on this
            # connector started, or SESSION_MAX passed.
            end_at = None
            if tx is not None:
                cur.execute(
                    """
                    SELECT COALESCE((action_payload->>'timestamp')::timestamptz, received_at)
                    FROM ocpp_events
                    WHERE asset_id = %s AND action = 'StopTransaction'
                      AND (action_payload->>'transactionId') = %s
                      AND received_at >= %s
                    ORDER BY received_at LIMIT 1
                    """,
                    (asset_id, str(tx), start_rx),
                )
                r = cur.fetchone()
                end_at = r[0] if r else None
            if end_at is None:
                cur.execute(
                    """
                    SELECT COALESCE((action_payload->>'timestamp')::timestamptz, received_at)
                    FROM ocpp_events
                    WHERE asset_id = %s AND action = 'StartTransaction'
                      AND message_type = 'CALL'
                      AND COALESCE(connector_id, (action_payload->>'connectorId')::int)
                          IS NOT DISTINCT FROM %s
                      AND received_at > %s
                      AND received_at < %s + %s
                    ORDER BY received_at LIMIT 1
                    """,
                    (asset_id, conn_id, start_rx, start_rx, SESSION_MAX),
                )
                r = cur.fetchone()
                end_at = r[0] if r else None
            if end_at is None and now - start_rx >= SESSION_MAX:
                end_at = start_ts + SESSION_MAX
            if end_at is None:
                if tx is not None:
                    cur.execute("UPDATE watched_vid_hits SET transaction_id = %s WHERE id = %s",
                                (tx, hit_id))
                continue

            cur.execute(
                """
                SELECT ts, soc, energy_wh, voltage_v
                FROM meter_values_parsed
                WHERE station_id = %(asset)s
                  AND ts BETWEEN %(t0)s - interval '2 minutes' AND %(t1)s + interval '1 minute'
                  AND (CASE WHEN %(tx)s::bigint IS NOT NULL
                            THEN transaction_id = %(tx)s::bigint
                            ELSE connector_id IS NOT DISTINCT FROM %(conn)s END)
                ORDER BY ts
                """,
                {"asset": asset_id, "t0": start_ts, "t1": end_at, "tx": tx, "conn": conn_id},
            )
            fp = fingerprint(cur.fetchall(), asset_id)
            cur.execute(
                """
                UPDATE watched_vid_hits
                   SET transaction_id = %s, session_end_at = %s,
                       soc_start = %s, soc_end = %s, kwh = %s, kwh_per_100pct = %s, vmax = %s,
                       enriched_at = now()
                 WHERE id = %s
                """,
                (tx, end_at, fp.soc_start, fp.soc_end, fp.kwh, fp.kwh_per_100pct, fp.vmax,
                 hit_id),
            )


def _labels(conn) -> dict[str, str]:
    with conn.cursor() as cur:
        cur.execute("SELECT id_tag, label FROM known_id_tags")
        return dict(cur.fetchall())


def _quiet_reason(conn, hit_id: int) -> str | None:
    """Why an Authorize that started no session should not alert on its own.

    A car whose start keeps failing sends Authorize again and again: CEA HQ
    took 7 in 50 minutes on 2026-10-14. That is one visit. Such a hit stays
    quiet when the same VID authorized again on the same charger within
    FIRST_ALERT_WAIT (that later try speaks for both), or when an alert for
    this visit already went out in the last VISIT_GAP. A hit that did start a
    session always alerts: who started it is new information.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT CASE
                WHEN EXISTS (SELECT 1 FROM watched_vid_hits o
                             WHERE o.vid = h.vid AND o.asset_id = h.asset_id AND o.id <> h.id
                               AND o.authorize_at >  h.authorize_at
                               AND o.authorize_at <= h.authorize_at + %(wait)s)
                    THEN 'retried'
                WHEN EXISTS (SELECT 1 FROM watched_vid_hits o
                             WHERE o.vid = h.vid AND o.asset_id = h.asset_id AND o.id <> h.id
                               AND o.alert_sent
                               AND o.authorize_at <  h.authorize_at
                               AND o.authorize_at >= h.authorize_at - %(gap)s)
                    THEN 'already alerted'
            END
            FROM watched_vid_hits h WHERE h.id = %(id)s
            """,
            {"id": hit_id, "wait": FIRST_ALERT_WAIT, "gap": VISIT_GAP},
        )
        row = cur.fetchone()
    return row[0] if row else None


def _send_first(conn, now: datetime, fire: FireFn, name_of: Callable[[str], str]) -> int:
    # Too old to be news (e.g. captured on the first run after a deploy):
    # mark it, send nothing, now and after the session.
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE watched_vid_hits
               SET notified_at = now(), summary_notified_at = now()
             WHERE notified_at IS NULL AND authorize_at < %s
            """,
            (now - STALE_AFTER,),
        )

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT h.id FROM watched_vid_hits h
            WHERE h.notified_at IS NULL
              AND (h.start_received_at IS NOT NULL OR h.authorize_at <= %s)
            ORDER BY h.authorize_at
            """,
            (now - FIRST_ALERT_WAIT,),
        )
        ids = [r[0] for r in cur.fetchall()]

    sent = 0
    labels = _labels(conn) if ids else {}
    for hit_id in ids:
        # In time order, so an earlier hit's alert_sent is settled before a
        # later hit of the same visit asks about it.
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE watched_vid_hits h SET notified_at = now()
                  FROM watched_vids w
                 WHERE h.id = %s AND h.notified_at IS NULL AND w.vid = h.vid
                RETURNING h.vid, w.label, h.asset_id, h.authorize_at, h.start_ts,
                          h.connector_id, h.id_tag_effective, h.auth_method, h.link_confidence
                """,
                (hit_id,),
            )
            row = cur.fetchone()
        if not row:
            continue                       # another process claimed it
        vid, label, asset_id, auth_at, start_ts, conn_id, token, method, conf = row
        if start_ts is None:
            reason = _quiet_reason(conn, hit_id)
            if reason:
                logger.info("Watched VID %s at %s: no alert (%s)", vid, asset_id, reason)
                continue
        with conn.cursor() as cur:
            cur.execute("UPDATE watched_vid_hits SET alert_sent = true WHERE id = %s", (hit_id,))
        charger = name_of(asset_id)
        when = fmt_ak(start_ts or auth_at)
        who = started_by(method, token, labels)
        if conf == "next_start":
            who += " (next session on this charger; may be another car)"
        msg = f"VID {vid} · Connector {conn_id or '—'} · {when} · Started by: {who}"
        fire(
            conn,
            asset_id=asset_id,
            evse_name=charger,
            subject=f"👁 Watched VID: {label} — {charger}",
            message=msg,
            title=f"Watched VID: {label}",
            rows=[
                ("Vehicle ID", vid),
                ("Watching", label),
                ("Charger", charger),
                ("Connector", str(conn_id) if conn_id else "—"),
                ("Time", when),
                ("Started by", who),
            ],
            timestamp_ak=when,
        )
        sent += 1
    return sent


def _send_summary(conn, fire: FireFn, name_of: Callable[[str], str]) -> int:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT id FROM watched_vid_hits
            WHERE summary_notified_at IS NULL AND notified_at IS NOT NULL
              AND enriched_at IS NOT NULL AND start_received_at IS NOT NULL
            ORDER BY authorize_at
            """
        )
        ids = [r[0] for r in cur.fetchall()]

    sent = 0
    labels = _labels(conn) if ids else {}
    for hit_id in ids:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE watched_vid_hits h SET summary_notified_at = now()
                  FROM watched_vids w
                 WHERE h.id = %s AND h.summary_notified_at IS NULL AND w.vid = h.vid
                RETURNING h.vid, w.label, h.asset_id, h.start_ts, h.connector_id,
                          h.id_tag_effective, h.auth_method, h.transaction_id,
                          h.soc_start, h.soc_end, h.kwh, h.kwh_per_100pct, h.vmax
                """,
                (hit_id,),
            )
            row = cur.fetchone()
        if not row:
            continue
        (vid, label, asset_id, start_ts, conn_id, token, method, tx,
         s0, s1, kwh, per100, vmax) = row
        fp = Fingerprint(
            float(s0) if s0 is not None else None, float(s1) if s1 is not None else None,
            float(kwh) if kwh is not None else None,
            float(per100) if per100 is not None else None, vmax)
        charger = name_of(asset_id)
        when = fmt_ak(start_ts)
        line = summary_line(fp)
        who = started_by(method, token, labels)
        fire(
            conn,
            asset_id=asset_id,
            evse_name=charger,
            subject=f"👁 Watched VID session: {label} — {charger}",
            message=f"VID {vid} · {when} · {who} · {line}",
            title=f"Watched VID session summary: {label}",
            rows=[
                ("Vehicle ID", vid),
                ("Watching", label),
                ("Charger", charger),
                ("Connector", str(conn_id) if conn_id else "—"),
                ("Started", when),
                ("Started by", who),
                ("Transaction", str(tx) if tx else "—"),
                ("Session", line),
            ],
            timestamp_ak=when,
        )
        sent += 1
    return sent


def check_watched_vids(
    conn,
    fire: FireFn,
    name_of: Callable[[str], str],
    now: datetime | None = None,
) -> tuple[int, int]:
    """Run all four steps. Returns (first alerts sent, summaries sent).

    conn must be autocommit (get_conn_sync is).
    """
    now = now or datetime.now(timezone.utc)
    captured = _capture(conn, now)
    if captured:
        logger.info("Watched VID: %d new hit(s)", captured)
    _link(conn, now)
    _enrich(conn, now)
    first = _send_first(conn, now, fire, name_of)
    summaries = _send_summary(conn, fire, name_of)
    return first, summaries
