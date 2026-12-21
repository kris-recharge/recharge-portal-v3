"""Alert background service.

Runs in a daemon thread started by the FastAPI lifespan.
Polls Supabase every 60 seconds and checks these alert conditions:

  1. Charger Offline – Idle:        no message (OCPP or MeterValues) for > 35 min
  2. Charger Offline – Mid-Session: no message for > 8 min during an active transaction
  3. Fault:                         a connector Faulted/Unavailable for > 10 min
  4. Data Feed Down (feed_down):    no LynkWell webhook for > 10 min, or 3+ chargers at
                                    2+ sites went silent together. Holds back 1 and 2.
  5. Suspicious VID:                same ID tag, energy < 1 kWh, new session within 5 min
  6. Double charge:                 card settled for a session an app credential tried
  7. PM Due in 14 Days (pm_due_14d): next PM due date is 13–15 days out (fires once)
  8. PM Overdue (pm_overdue):        PM is due today or overdue; fires on due date then
                                     weekly until a new PM record is logged.
  9. Watched VID (watched_vid):      a VID on public.watched_vids sent Authorize; a
                                     second alert summarizes the session. Staff only.
                                     Logic and dedupe live in app/watched_vids.py.

1–4 read public.charger_health (refreshed every minute by the pg_cron job
refresh_website_status), the same source as the website status, and their
thresholds live in app/alert_rules.py. They alert once per outage: the outage is
a row in public.alert_state, opened with one alert, reminded once after 4 h, and
resolved with a "recovered" notice. If charger_health itself stops refreshing,
1 and 2 are paused and a single feed_down notice says so.

Deduplication for the rest:
  - Suspicious VID: fires once per (id_tag, transaction_id) pair.
  - PM due / overdue: deduplicates via fired_alerts table (20-day window for 14d notice;
    7-day window for overdue weekly reminders).

Email is sent over SMTP (production: Gmail, smtp.gmail.com:587, from rechargealaska@gmail.com).
Browser banner is pushed via SSE (broadcast_alert → /api/alerts/stream).
"""

from __future__ import annotations

import logging
import smtplib
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from zoneinfo import ZoneInfo

from psycopg.types.json import Jsonb

from . import alert_rules as rules
from .alert_rules import SilentCharger, fmt_duration, minutes_between
from .config import (
    ALERT_EMAIL_FROM,
    ALERT_EMAIL_TO,
    SMTP_HOST,
    SMTP_PASSWORD,
    SMTP_PORT,
    SMTP_USER,
)
from .connector_counts import accumulate as accumulate_connector_counts
from .connector_counts import ensure_tables as ensure_connector_count_tables
from .constants import display_name
from .db import get_conn_sync
from .deadline_alerts import check_deadline_alerts
from .push import build_payload, push_available, send_to_subscriptions
from .watched_vids import ALERT_TYPE as WATCHED_VID, check_watched_vids

# How many poll cycles between fired_alerts cleanup runs (60s × 240 = ~4 hours)
_CLEANUP_EVERY_N = 240
_cleanup_counter = 0

# How many poll cycles between PM due-date checks (60s × 60 = ~1 hour)
# Initialized to _PM_CHECK_EVERY_N so the first check runs immediately on startup.
_PM_CHECK_EVERY_N = 60
_pm_check_counter = _PM_CHECK_EVERY_N

# Admin Deadlines check cadence (in poll ticks); first check runs on startup.
_DEADLINE_CHECK_EVERY_N = 15
_deadline_check_counter = _DEADLINE_CHECK_EVERY_N

logger = logging.getLogger("rca.alerts")

_AK = ZoneInfo("America/Anchorage")

# ── Thresholds ────────────────────────────────────────────────────────────────
# Charger-health thresholds (offline, fault, feed down) are in app/alert_rules.py.
SUSPICIOUS_VID_MIN      = 5
SUSPICIOUS_VID_KWH      = 1.0
POLL_INTERVAL_SEC       = 60

# fired_alerts.asset_id / SSE scope for network-wide alerts (feed down). It is
# not a station id, so only users with unrestricted EVSE access ever match it.
NETWORK_ASSET = "network"

# ── In-memory dedup state ─────────────────────────────────────────────────────
# vid_seen[(id_tag, transaction_id)] — suspicious VID dedup
_vid_seen: set[tuple[str, str]] = set()


# ── SSE broadcast (lazy import to avoid circular import at module load) ────────

def _broadcast(
    alert_type: str,
    asset_id: str,
    evse_name: str,
    message: str,
    timestamp_ak: str,
    subscriber_ids: set[str],
    recovered: bool = False,
) -> None:
    """Push alert to the SSE clients entitled to see it (browser banner).

    asset_id and subscriber_ids are what let the SSE router apply EVSE and
    alert-type scope. Before v3.4 this fanned out to every connected client
    regardless of tenant, which put other sites' charger names in front of
    users scoped to a single unit.
    """
    try:
        from .routers.alerts_sse import broadcast_alert  # noqa: PLC0415
        broadcast_alert(
            {
                "alert_type":   alert_type,
                "asset_id":     asset_id,
                "evse_name":    evse_name,
                "message":      message,
                "timestamp_ak": timestamp_ak,
                "recovered":    recovered,
            },
            subscriber_ids=subscriber_ids,
        )
    except Exception as exc:
        logger.warning("SSE broadcast failed: %s", exc)


# ── Email ─────────────────────────────────────────────────────────────────────

def _send_email_to(to_addr: str, subject: str, body_html: str) -> None:
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"]    = ALERT_EMAIL_FROM
    msg["To"]      = to_addr
    msg.attach(MIMEText(body_html, "html"))

    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=15) as s:
            s.ehlo()
            s.starttls()
            s.ehlo()
            s.login(SMTP_USER, SMTP_PASSWORD)
            s.send_message(msg)
        logger.info("Alert email sent to %s: %s", to_addr, subject)
    except Exception as exc:
        logger.error("Failed to send alert email to %s: %s", to_addr, exc)


# ── Web Push ──────────────────────────────────────────────────────────────────

def _send_push(
    conn,
    user_ids: list[str],
    alert_type: str,
    subject: str,
    evse_name: str,
    message: str,
    timestamp_ak: str,
) -> None:
    """Deliver one alert to every registered device of the given users.

    A user may have several rows here (phone + iPad + laptop); each is its own
    push subscription and gets its own notification. Dead endpoints are pruned
    inside send_to_subscriptions.
    """
    if not push_available():
        logger.debug("Push subscribers exist but push is not configured — skipping.")
        return

    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT user_id::text, endpoint, p256dh, auth
                FROM push_subscriptions
                WHERE user_id = ANY(%s::uuid[])
                """,
                (user_ids,),
            )
            subs = [
                {"user_id": r[0], "endpoint": r[1], "p256dh": r[2], "auth": r[3]}
                for r in cur.fetchall()
            ]
    except Exception as exc:
        logger.error("Failed to load push subscriptions: %s", exc)
        return

    if not subs:
        return

    # The email subject already reads as a headline ("⚠ Charger Offline — ARG - Left"),
    # so it doubles as the notification title.
    payload = build_payload(alert_type, subject, evse_name, message, timestamp_ak)
    delivered = send_to_subscriptions(conn, subs, payload)
    logger.info("Push: %d/%d device(s) notified for %s on %s",
                delivered, len(subs), alert_type, evse_name)


# ── Unified fire-alert helper ─────────────────────────────────────────────────

def _fire_alert(
    conn,
    alert_type: str,
    asset_id: str,
    evse_name: str,
    message: str,
    subject: str,
    body_html: str,
    timestamp_ak: str,
    *,
    scope_asset_id: str | None = "",
    recovered: bool = False,
) -> None:
    """
    1. Find all users subscribed to alert_type who have the scope asset in their
       allowed EVSEs.
    2. Deliver on each channel that user enabled: email, Web Push, or both.
    3. Insert one row into fired_alerts (logged once per firing).
    4. Push an SSE broadcast, scoped to the entitled subscribers only.

    `enabled` is the master subscription switch — it decides who is in scope at
    all, and therefore who sees the alert in History and in the banner.
    email_enabled / push_enabled then choose the delivery channels, so a user
    can move to push-only without losing the alert from the rest of the UI.

    scope_asset_id is the station id checked against allowed_evse_ids. It
    defaults to asset_id. PM alerts log the charger's uuid as asset_id (their
    dedupe keys on it) but scope by its station id; None (a unit with no
    station id, or a network-wide alert) reaches only unrestricted users.
    """
    if scope_asset_id == "":
        scope_asset_id = asset_id
    # ── Find subscribed recipients ────────────────────────────────────────────
    email_targets:  list[str] = []
    push_user_ids:  list[str] = []
    subscriber_ids: set[str]  = set()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT asub.user_id::text, pu.email,
                       asub.email_enabled, asub.push_enabled
                FROM alert_subscriptions asub
                -- alert_subscriptions.user_id is the SUPABASE AUTH UID, which is
                -- NOT portal_users.id. This join used to be
                -- `portal_users pu ON pu.id = asub.user_id`, comparing the two
                -- unrelated keys — so every subscription saved through the UI
                -- matched nothing and delivered nothing (pm_due_14d/pm_overdue
                -- never fired at all). Resolve auth uid → email → portal_users,
                -- case-insensitively, the same way auth.py does its lookup.
                JOIN auth.users  au ON au.id = asub.user_id
                JOIN portal_users pu ON lower(pu.email) = lower(au.email)
                WHERE asub.alert_type = %s
                  AND asub.enabled    = true
                  AND pu.active       = true
                  AND (
                      pu.allowed_evse_ids IS NULL
                      OR %s = ANY(pu.allowed_evse_ids)
                  )
                """,
                (alert_type, scope_asset_id),
            )
            for user_id, email, email_on, push_on in cur.fetchall():
                subscriber_ids.add(user_id)
                if email_on:
                    email_targets.append(email)
                if push_on:
                    push_user_ids.append(user_id)
    except Exception as exc:
        logger.error("Failed to query alert subscriptions: %s", exc)

    # ── Send per-user emails ──────────────────────────────────────────────────
    for email in email_targets:
        _send_email_to(email, subject, body_html)

    # ── Send Web Push to every registered device of the push subscribers ──────
    if push_user_ids:
        _send_push(conn, push_user_ids, alert_type, subject, evse_name, message, timestamp_ak)

    # ── Log to fired_alerts (once per firing, regardless of recipient count) ──
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO fired_alerts (alert_type, asset_id, evse_name, message)
                VALUES (%s, %s, %s, %s)
                """,
                (alert_type, asset_id, evse_name, message),
            )
        conn.commit()
    except Exception as exc:
        logger.error("Failed to log fired_alert: %s", exc)

    # ── SSE browser banner (scoped to entitled subscribers) ───────────────────
    _broadcast(alert_type, scope_asset_id, evse_name, message, timestamp_ak,
               subscriber_ids, recovered=recovered)


# ── Cleanup old fired_alerts ──────────────────────────────────────────────────

def _cleanup_fired_alerts(conn) -> None:
    """Delete fired_alerts rows older than 15 days."""
    try:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM fired_alerts WHERE fired_at < NOW() - INTERVAL '15 days'"
            )
        conn.commit()
        logger.debug("fired_alerts cleanup complete")
    except Exception as exc:
        logger.error("fired_alerts cleanup failed: %s", exc)


def _fmt_ak(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(_AK).strftime("%Y-%m-%d %H:%M:%S AKST")


def _alert_body(title: str, rows: list[tuple[str, str]], recovered: bool = False) -> str:
    """Minimal HTML email body."""
    table_rows = "".join(f"<tr><td><b>{k}</b></td><td>{v}</td></tr>" for k, v in rows)
    heading = ('<h2 style="color:#1e8449;">✅ ReCharge Alaska — Recovered</h2>' if recovered
               else '<h2 style="color:#c0392b;">⚠ ReCharge Alaska Alert</h2>')
    return f"""
    <html><body>
    {heading}
    <h3>{title}</h3>
    <table border="1" cellpadding="6" cellspacing="0" style="border-collapse:collapse;font-family:sans-serif;">
      {table_rows}
    </table>
    <p style="color:#888;font-size:12px;">
      Sent by ReCharge Alaska Portal v3 — <a href="https://www.rechargealaska.net/dashboard">Dashboard</a>
    </p>
    </body></html>
    """


# ── Charger health: offline, feed down, faults (one alert per outage) ─────────

@dataclass
class _OpenAlert:
    id: int
    opened_at: datetime
    reminder_sent: bool
    detail: dict


@dataclass
class _Charger:
    charger_id: str
    asset_id: str
    name: str
    site_id: str | None
    last_seen_at: datetime | None


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


def _from_iso(value) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None
    except (TypeError, ValueError):
        return None


def _load_open_alerts(conn) -> dict[tuple[str | None, str], _OpenAlert]:
    """Open outages, keyed by (charger_id or None for network-wide, alert_type)."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT id, charger_id::text, alert_type, opened_at, reminder_sent, detail
            FROM alert_state
            WHERE resolved_at IS NULL
            """
        )
        return {
            (r[1], r[2]): _OpenAlert(r[0], r[3], r[4], r[5] or {})
            for r in cur.fetchall()
        }


def _step(
    conn,
    open_row: _OpenAlert | None,
    *,
    charger_id: str | None,
    state_type: str,
    condition: bool,
    may_open: bool,
    detail: dict,
    now: datetime,
) -> str | None:
    """Move one outage forward and claim the step in alert_state.

    Returns "opened", "reminder" or "resolved" when that notification should go
    out, or None when nothing changes. Every step is a conditional write with
    RETURNING, so a step that was already taken (an earlier tick, or before a
    restart) returns None and is never notified twice. The claim is written
    before sending: a failed email is logged, never repeated every minute.
    """
    if open_row is None:
        if condition and may_open and _claim_open(conn, charger_id, state_type, detail):
            return "opened"
        return None
    if not condition:
        return "resolved" if _claim_resolve(conn, open_row.id) else None
    if (rules.reminder_due(open_row.opened_at, open_row.reminder_sent, now)
            and _claim_reminder(conn, open_row.id)):
        return "reminder"
    return None


def _claim_open(conn, charger_id: str | None, state_type: str, detail: dict) -> bool:
    """False if this outage is already open (the partial unique index)."""
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO alert_state (charger_id, alert_type, detail)
            VALUES (%s::uuid, %s, %s)
            ON CONFLICT DO NOTHING
            RETURNING id
            """,
            (charger_id, state_type, Jsonb(detail)),
        )
        return cur.fetchone() is not None


def _claim_resolve(conn, row_id: int) -> bool:
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE alert_state SET resolved_at = now() "
            "WHERE id = %s AND resolved_at IS NULL RETURNING id",
            (row_id,),
        )
        return cur.fetchone() is not None


def _claim_reminder(conn, row_id: int) -> bool:
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE alert_state SET reminder_sent = true, last_notified_at = now() "
            "WHERE id = %s AND resolved_at IS NULL AND NOT reminder_sent RETURNING id",
            (row_id,),
        )
        return cur.fetchone() is not None


def _load_chargers(conn) -> tuple[list[_Charger], datetime | None]:
    """Active chargers from charger_health, and when it was last refreshed.

    charger_health only holds active, non-retired chargers with a station id,
    so assets missing from `chargers` (the two phantom LynkWell assets) are
    never evaluated.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT h.charger_id::text, h.asset_id, c.site_id::text,
                   h.last_seen_at, h.refreshed_at
            FROM charger_health h
            JOIN chargers c ON c.id = h.charger_id
            WHERE h.asset_id IS NOT NULL
            """
        )
        rows = cur.fetchall()
    chargers = [_Charger(r[0], r[1], display_name(r[1]), r[2], r[3]) for r in rows]
    refreshed_at = max((r[4] for r in rows if r[4] is not None), default=None)
    return chargers, refreshed_at


def _newest_webhook_at(conn) -> datetime | None:
    with conn.cursor() as cur:
        cur.execute("SELECT MAX(received_at) FROM lynkwell_webhook_raw")
        return (cur.fetchone() or [None])[0]


def _active_transactions(conn, asset_ids: list[str]) -> dict[str, int]:
    """asset_id → transaction_id for transactions still in progress.

    StartTransaction cannot be used for this: LynkWell forwards the CALL, and the
    transactionId only comes back in the CALL_RESULT, which it does not forward
    (0 of 361 StartTransaction rows, Nov 23 – Dec 9, carry one). The old check
    matched Start to Stop on that missing id, so every charger's latest session
    looked open forever and any 5-minute quiet spell after it alerted.

    MeterValues and StopTransaction both carry the id. A transaction is active
    when it sent MeterValues in the last 12 h, has no StopTransaction, and its
    connector has not reported Available/Finishing since its last MeterValues
    (which covers a StopTransaction that never arrived).
    """
    if not asset_ids:
        return {}
    with conn.cursor() as cur:
        cur.execute(
            """
            WITH tx AS MATERIALIZED (
                SELECT mv.station_id, mv.connector_id, mv.transaction_id,
                       MAX(mv.received_at) AS last_mv
                FROM meter_values_parsed mv
                WHERE mv.received_at > NOW() - make_interval(hours => %s)
                  AND mv.transaction_id IS NOT NULL
                  AND mv.station_id = ANY(%s)
                GROUP BY 1, 2, 3
            )
            SELECT tx.station_id, tx.transaction_id
            FROM tx
            WHERE NOT EXISTS (
                SELECT 1 FROM ocpp_events sp
                WHERE sp.action         = 'StopTransaction'
                  AND sp.asset_id       = tx.station_id
                  AND sp.transaction_id = tx.transaction_id
            )
              AND NOT EXISTS (
                SELECT 1 FROM (
                    SELECT sn.action_payload->>'status' AS status
                    FROM ocpp_events sn
                    WHERE sn.action      = 'StatusNotification'
                      AND sn.asset_id    = tx.station_id
                      AND sn.received_at > tx.last_mv
                      AND COALESCE(sn.connector_id,
                                   (sn.action_payload->>'connectorId')::int) = tx.connector_id
                    ORDER BY sn.received_at DESC
                    LIMIT 1
                ) latest
                WHERE latest.status IN ('Available', 'Finishing')
            )
            ORDER BY tx.last_mv
            """,
            (rules.ACTIVE_TX_LOOKBACK_H, asset_ids),
        )
        return {sid: tx_id for sid, tx_id in cur.fetchall()}


def _load_faulted_connectors(conn, asset_ids: list[str]) -> dict[str, list[dict]]:
    """asset_id → connectors whose latest StatusNotification is Faulted/Unavailable."""
    if not asset_ids:
        return {}
    with conn.cursor() as cur:
        cur.execute(
            r"""
            WITH latest AS (
                SELECT DISTINCT ON (e.asset_id,
                                    COALESCE(e.connector_id, (e.action_payload->>'connectorId')::int))
                    e.asset_id,
                    COALESCE(e.connector_id, (e.action_payload->>'connectorId')::int) AS connector,
                    e.action_payload->>'status'          AS status,
                    e.action_payload->>'errorCode'       AS error_code,
                    e.action_payload->>'vendorErrorCode' AS vendor_code,
                    e.received_at
                FROM ocpp_events e
                WHERE e.action = 'StatusNotification'
                  AND e.received_at > NOW() - INTERVAL '90 days'
                  AND e.asset_id = ANY(%s)
                ORDER BY e.asset_id,
                         COALESCE(e.connector_id, (e.action_payload->>'connectorId')::int),
                         e.received_at DESC
            )
            SELECT l.asset_id, l.connector, l.status, l.error_code, l.vendor_code, l.received_at,
                   -- Vendor error description, scoped to the station's manufacturer
                   -- (same lookup the Status History tab uses in routers/status.py).
                   CASE
                       WHEN l.vendor_code !~ '^\d+$' THEN NULL
                       WHEN ut.manufacturer = 'Tritium'
                           THEN (SELECT t.description FROM tritium_error_codes t
                                 WHERE t.code = l.vendor_code::integer LIMIT 1)
                       WHEN ut.manufacturer = 'Alpitronic'
                           THEN (SELECT a.description FROM alpitronic_error_codes a
                                 WHERE a.error_code = l.vendor_code::integer LIMIT 1)
                       ELSE NULL
                   END AS vendor_desc
            FROM latest l
            LEFT JOIN chargers c    ON c.external_id = l.asset_id
            LEFT JOIN unit_types ut ON ut.id = c.unit_type_id
            WHERE l.status IN ('Faulted', 'Unavailable')
            ORDER BY l.asset_id, l.connector
            """,
            (asset_ids,),
        )
        out: dict[str, list[dict]] = {}
        for sid, connector, status, error_code, vendor_code, at, vendor_desc in cur.fetchall():
            out.setdefault(sid, []).append({
                "connector": connector, "status": status, "error_code": error_code,
                "vendor_code": vendor_code, "vendor_desc": vendor_desc, "at": at,
            })
        return out


def _fault_line(f: dict) -> str:
    parts = [f"Connector {f['connector']}: {f['status']}"]
    code = f["error_code"] if f["error_code"] and f["error_code"] != "NoError" else ""
    if f["vendor_code"]:
        code = f"{code} / {f['vendor_code']}" if code else f["vendor_code"]
    if code:
        parts.append(code)
    if f["vendor_desc"]:
        parts.append(f["vendor_desc"][:200])
    return " — ".join(parts)


def _send(
    conn, *, alert_type: str, asset_id: str, name: str, subject: str, message: str,
    title: str, rows: list[tuple[str, str]], ts: str, recovered: bool = False,
) -> None:
    _fire_alert(
        conn,
        alert_type   = alert_type,
        asset_id     = asset_id,
        evse_name    = name,
        message      = message,
        subject      = subject,
        body_html    = _alert_body(title, rows, recovered=recovered),
        timestamp_ak = ts,
        recovered    = recovered,
    )


def _notify_offline(
    conn, alert_type: str, step: str, c: _Charger, row: _OpenAlert | None,
    silent_min: float, tx_id: int | None,
) -> None:
    mid  = alert_type == "offline_mid_session"
    kind = "Offline Mid-Session" if mid else "Offline"
    ts   = _fmt_ak(c.last_seen_at)
    rows = [("Charger", c.name), ("Asset ID", c.asset_id), ("Last Seen", ts)]
    if mid and step == "opened":
        rows.append(("Transaction ID", str(tx_id)))

    if step == "opened":
        during  = " during an active session" if mid else ""
        message = f"No messages for {fmt_duration(silent_min)}{during} (last seen {ts})"
        subject = f"⚠ Charger {kind}: {c.name}"
        title   = f"Charger {kind} – no messages for {fmt_duration(silent_min)}"
        rows.append(("Silent for", fmt_duration(silent_min)))
        recovered = False
    elif step == "reminder":
        message = f"Still no messages after {fmt_duration(silent_min)} (last seen {ts})"
        subject = f"⚠ Still {kind}: {c.name}"
        title   = f"Charger still {kind.lower()} after {fmt_duration(silent_min)}"
        rows.append(("Silent for", fmt_duration(silent_min)))
        recovered = False
    else:
        since   = _from_iso(row.detail.get("last_seen_at")) if row else None
        outage  = minutes_between(since, c.last_seen_at) if since else (
            minutes_between(row.opened_at, datetime.now(tz=timezone.utc)) if row else 0)
        message = f"Back online — no messages for {fmt_duration(outage)}"
        subject = f"✅ Charger Back Online: {c.name}"
        title   = f"Charger back online after {fmt_duration(outage)}"
        rows.append(("Outage", fmt_duration(outage)))
        recovered = True

    _send(conn, alert_type=alert_type, asset_id=c.asset_id, name=c.name, subject=subject,
          message=message, title=title, rows=rows, ts=ts, recovered=recovered)


def _notify_fault(
    conn, step: str, c: _Charger, row: _OpenAlert | None, faults: list[dict], now: datetime,
) -> None:
    ts = _fmt_ak(now)
    if step in ("opened", "reminder"):
        since = min(f["at"] for f in faults)
        lines = [_fault_line(f) for f in faults]
        dur   = fmt_duration(minutes_between(since, now))
        message = ("; ".join(lines) + f" (for {dur})") if step == "opened" else (
            "Still faulted after " + dur + ": " + "; ".join(lines))
        subject = (f"⚠ Charger Fault: {c.name}" if step == "opened"
                   else f"⚠ Still Faulted: {c.name}")
        title   = (f"Charger fault for {dur}" if step == "opened"
                   else f"Charger still faulted after {dur}")
        rows = [("Charger", c.name), ("Asset ID", c.asset_id),
                ("Since", _fmt_ak(since))] + [("Fault", line) for line in lines]
        recovered = False
    else:
        since   = _from_iso(row.detail.get("since")) if row else None
        dur     = fmt_duration(minutes_between(since or (row.opened_at if row else now), now))
        message = f"Fault cleared after {dur}"
        subject = f"✅ Charger Fault Cleared: {c.name}"
        title   = f"Charger fault cleared after {dur}"
        rows    = [("Charger", c.name), ("Asset ID", c.asset_id), ("Fault lasted", dur)]
        recovered = True

    _send(conn, alert_type="fault", asset_id=c.asset_id, name=c.name, subject=subject,
          message=message, title=title, rows=rows, ts=ts, recovered=recovered)


def _notify_network(
    conn, state_type: str, step: str, row: _OpenAlert | None, problem: str | None,
    since: datetime | None, now: datetime,
) -> None:
    """feed_down and refresh_stalled. Both are delivered as the feed_down type."""
    ts  = _fmt_ak(now)
    dur = fmt_duration(minutes_between(since, now)) if since else None
    if state_type == "feed_down":
        name = "LynkWell data feed"
        if step == "opened":
            subject = "⚠ Data Feed Down"
            message = f"Data feed down: {problem}. Check the app before acting."
        elif step == "reminder":
            subject = "⚠ Data Feed Still Down"
            message = f"Data feed still down: {problem}. Check the app before acting."
        else:
            began   = _from_iso(row.detail.get("since")) if row else None
            lasted  = fmt_duration(minutes_between(began or row.opened_at, now)) if row else "?"
            subject = "✅ Data Feed Restored"
            message = f"Data feed restored after {lasted}. Charger offline alerts resumed."
        note = ("Per-charger offline alerts are held back while the feed is down, "
                "so one feed problem does not page every charger.")
    else:
        name = "Charger status refresh"
        if step in ("opened", "reminder"):
            subject = ("⚠ Charger Status Refresh Stalled" if step == "opened"
                       else "⚠ Charger Status Refresh Still Stalled")
            message = (f"charger_health has not refreshed for {dur or 'an unknown time'} "
                       "(pg_cron job refresh_website_status). Offline alerts are paused "
                       "and the website status is frozen until it runs again.")
        else:
            subject = "✅ Charger Status Refresh Running Again"
            message = "charger_health is refreshing again. Offline alerts resumed."
        note = "Check Supabase → Cron → refresh_website_status for failed runs."

    recovered = step == "resolved"
    _send(conn, alert_type="feed_down", asset_id=NETWORK_ASSET, name=name, subject=subject,
          message=message, title=subject.lstrip("⚠✅ "), rows=[("Status", message), ("Note", note)],
          ts=ts, recovered=recovered)


def _check_charger_health(conn, now: datetime | None = None) -> None:
    """Offline (idle and mid-session), data feed down, faults.

    Order matters: the refresh check decides whether charger_health can be
    trusted, and the feed check decides whether new per-charger offline alerts
    may open. `now` is for tests.
    """
    now = now or datetime.now(tz=timezone.utc)
    chargers, refreshed_at = _load_chargers(conn)
    newest_webhook = _newest_webhook_at(conn)
    open_alerts = _load_open_alerts(conn)

    # ── 1. Is charger_health itself current? ──────────────────────────────────
    stalled = rules.is_refresh_stalled(refreshed_at, now)
    row = open_alerts.get((None, "refresh_stalled"))
    step = _step(conn, row, charger_id=None, state_type="refresh_stalled",
                 condition=stalled, may_open=True,
                 detail={"since": _iso(refreshed_at)}, now=now)
    if step:
        _notify_network(conn, "refresh_stalled", step, row, None, refreshed_at, now)

    # ── 2. Data feed ──────────────────────────────────────────────────────────
    silence = {
        c.charger_id: minutes_between(c.last_seen_at, now)
        for c in chargers if c.last_seen_at is not None
    }
    silent = [] if stalled else [
        SilentCharger(c.name, c.site_id, c.last_seen_at)
        for c in chargers
        if c.charger_id in silence and rules.is_offline_idle(silence[c.charger_id])
    ]
    problem = rules.feed_down_reason(newest_webhook, silent, now)
    feed_down = problem is not None
    since = None
    if feed_down:
        webhook_gap = (newest_webhook is None
                       or minutes_between(newest_webhook, now) > rules.FEED_DOWN_MIN)
        since = newest_webhook if webhook_gap else min(
            c.last_seen_at for c in rules.find_burst(silent))
    row = open_alerts.get((None, "feed_down"))
    step = _step(conn, row, charger_id=None, state_type="feed_down",
                 condition=feed_down, may_open=True,
                 detail={"reason": problem, "since": _iso(since)}, now=now)
    if step:
        _notify_network(conn, "feed_down", step, row, problem, since, now)

    # ── 3. Faults (StatusNotification, independent of charger_health age) ────
    faulted = _load_faulted_connectors(conn, [c.asset_id for c in chargers])
    for c in chargers:
        faults = faulted.get(c.asset_id, [])
        row = open_alerts.get((c.charger_id, "fault"))
        if row is None:
            persistent = [f for f in faults if rules.is_persistent_fault(f["status"], f["at"], now)]
            condition, shown = bool(persistent), persistent
        else:
            condition, shown = bool(faults), faults
        step = _step(conn, row, charger_id=c.charger_id, state_type="fault",
                     condition=condition, may_open=True,
                     detail={"since": _iso(min((f["at"] for f in shown), default=None)),
                             "connectors": [_fault_line(f) for f in shown]},
                     now=now)
        if step:
            _notify_fault(conn, step, c, row, shown, now)

    if stalled:
        return   # last_seen_at is frozen: neither open nor resolve offline alerts on it

    # ── 4. Offline, per charger ───────────────────────────────────────────────
    active_tx = _active_transactions(conn, [c.asset_id for c in chargers])
    for c in chargers:
        if c.charger_id not in silence:
            continue   # never heard from (new install) — nothing to compare against
        silent_min = silence[c.charger_id]
        tx_id = active_tx.get(c.asset_id)
        idle_key = (c.charger_id, "offline_idle")
        mid_key  = (c.charger_id, "offline_mid_session")

        # Mid-session opens only during an active transaction, but once open it
        # stays open until the charger is heard from again, whatever the session.
        mid_row = open_alerts.get(mid_key)
        step = _step(
            conn, mid_row, charger_id=c.charger_id, state_type="offline_mid_session",
            condition=rules.is_offline_mid_session(silent_min, mid_row is not None or tx_id is not None),
            may_open=not feed_down and idle_key not in open_alerts,
            detail={"last_seen_at": _iso(c.last_seen_at), "transaction_id": tx_id},
            now=now,
        )
        if step:
            _notify_offline(conn, "offline_mid_session", step, c, mid_row, silent_min, tx_id)
        mid_open = step == "opened" or (mid_row is not None and step != "resolved")

        # One outage, one alert: no idle alert on top of an open mid-session one.
        idle_row = open_alerts.get(idle_key)
        step = _step(
            conn, idle_row, charger_id=c.charger_id, state_type="offline_idle",
            condition=rules.is_offline_idle(silent_min),
            may_open=not feed_down and not mid_open,
            detail={"last_seen_at": _iso(c.last_seen_at)},
            now=now,
        )
        if step:
            _notify_offline(conn, "offline_idle", step, c, idle_row, silent_min, None)

    # ── 5. Outages of chargers no longer active: close without notifying ─────
    current = {c.charger_id for c in chargers}
    for (charger_id, state_type), row in open_alerts.items():
        if charger_id is not None and charger_id not in current:
            _step(conn, row, charger_id=charger_id, state_type=state_type,
                  condition=False, may_open=False, detail={}, now=now)


# ── Other alert checks ───────────────────────────────────────────────────────

def _check_suspicious_vid(conn) -> None:
    """Alert on same VID: energy < 1 kWh + new session within 5 min of end."""
    with conn.cursor() as cur:
        cur.execute(
            """
            WITH recent_stops AS (
                SELECT
                    e.asset_id,
                    e.received_at                                      AS stop_time,
                    (e.action_payload->>'idTag')                       AS id_tag,
                    (e.action_payload->>'transactionId')::text         AS transaction_id,
                    -- v3.5 BUGFIX: this read meterStart off the StopTransaction
                    -- payload, which OCPP 1.6 does not put there — 300 of 300
                    -- sampled stops carry meterStop and transactionId only. The
                    -- subtraction was therefore NULL on every row, the
                    -- `energy_kwh IS NOT NULL` filter below dropped all of them,
                    -- and this alert had never fired once since it was written.
                    -- meterStart lives on the StartTransaction CALL, which
                    -- carries no transactionId (that comes back in the
                    -- CALL_RESULT, which the webhook does not forward), so it is
                    -- matched on connector + charger-stamped timestamp the same
                    -- way sessions.py does. The sampled window is the fallback:
                    -- slightly short, but this is a "< 1 kWh" threshold test, so
                    -- a few watt-hours cannot change the answer.
                    COALESCE(
                        ((e.action_payload->>'meterStop')::numeric - (
                            SELECT (o.action_payload->>'meterStart')::numeric
                            FROM ocpp_events o
                            WHERE o.asset_id = e.asset_id
                              AND o.action   = 'StartTransaction'
                              AND o.received_at BETWEEN e.received_at - INTERVAL '24 hours'
                                                    AND e.received_at
                            ORDER BY o.received_at DESC
                            LIMIT 1)) / 1000.0,
                        (SELECT (MAX(mv.energy_wh) - MIN(mv.energy_wh)) / 1000.0
                         FROM meter_values_parsed mv
                         WHERE mv.station_id     = e.asset_id
                           AND mv.transaction_id = (e.action_payload->>'transactionId')::bigint)
                    )                                                  AS energy_kwh
                FROM ocpp_events e
                WHERE e.action = 'StopTransaction'
                  AND e.received_at >= NOW() - INTERVAL '30 minutes'
            ),
            next_starts AS (
                SELECT
                    s.id_tag,
                    s.transaction_id   AS stop_tx,
                    s.energy_kwh,
                    s.stop_time,
                    (SELECT e2.received_at FROM ocpp_events e2
                     WHERE e2.action = 'StartTransaction'
                       AND (e2.action_payload->>'idTag') = s.id_tag
                       AND e2.received_at > s.stop_time
                       AND e2.received_at < s.stop_time + INTERVAL '5 minutes'
                     ORDER BY e2.received_at ASC LIMIT 1) AS next_start_time
                FROM recent_stops s
                WHERE s.energy_kwh IS NOT NULL
                  AND s.energy_kwh < %s
            )
            SELECT *
            FROM next_starts
            WHERE next_start_time IS NOT NULL
            """,
            (SUSPICIOUS_VID_KWH,),
        )
        rows = cur.fetchall()

    for row in rows:
        id_tag, stop_tx, energy_kwh, stop_time, next_start_time = row
        key = (id_tag or "", str(stop_tx or ""))
        if key in _vid_seen:
            continue
        _vid_seen.add(key)

        if stop_time and stop_time.tzinfo is None:
            stop_time = stop_time.replace(tzinfo=timezone.utc)

        ts  = _fmt_ak(stop_time) if stop_time else "—"
        msg = f"{energy_kwh:.3f} kWh session — new attempt within {SUSPICIOUS_VID_MIN} min"
        # Suspicious VID isn't tied to one specific asset_id — use the stop asset
        # We query all allowed assets; use a dummy that matches all (logged per VID)
        with conn.cursor() as cur:
            cur.execute(
                "SELECT asset_id FROM ocpp_events WHERE action='StopTransaction' "
                "AND action_payload->>'idTag' = %s ORDER BY received_at DESC LIMIT 1",
                (id_tag,),
            )
            row = cur.fetchone()
        asset = row[0] if row else "unknown"
        _fire_alert(
            conn,
            alert_type = "suspicious_vid",
            asset_id   = asset,
            evse_name  = id_tag or "Unknown VID",
            message    = msg,
            subject    = f"⚠ Suspicious VID Activity: {id_tag}",
            body_html  = _alert_body(
                "Suspicious ID Tag (VID) Session Pattern",
                [
                    ("ID Tag",                   id_tag or "—"),
                    ("Completed Session Energy", f"{energy_kwh:.3f} kWh"),
                    ("Session End",              ts),
                    ("New Session Started",      _fmt_ak(next_start_time) if next_start_time else "—"),
                    ("Pattern",                  f"< {SUSPICIOUS_VID_KWH} kWh followed by new session within {SUSPICIOUS_VID_MIN} min"),
                ],
            ),
            timestamp_ak = ts,
        )


# ── Watched VIDs ──────────────────────────────────────────────────────────────

def _fire_watched_vid(conn, *, asset_id: str, evse_name: str, subject: str, message: str,
                      title: str, rows: list[tuple[str, str]], timestamp_ak: str) -> None:
    """Deliver a watched-VID alert through the normal path, staff only.

    scope_asset_id=None is what keeps it staff only, the same way feed_down
    is: only users with no EVSE restriction (the rechargealaska.net accounts)
    match the subscription query, and the SSE banner skips every restricted
    client. History hides the type from non-staff in alerts_config.py, since
    fired_alerts.asset_id is the real charger here.
    """
    _fire_alert(
        conn,
        alert_type     = WATCHED_VID,
        asset_id       = asset_id,
        evse_name      = evse_name,
        message        = message,
        subject        = subject,
        body_html      = _alert_body(title, rows),
        timestamp_ak   = timestamp_ak,
        scope_asset_id = None,
    )


# ── PM due-date alerts ────────────────────────────────────────────────────────

def _check_double_charge(conn) -> None:
    """Alert when a card settled for a session an app credential tried to start.

    The fingerprint, confirmed twice at Glennallen in August 2026: a driver's app
    start does not take, they tap a card, the charger opens the transaction on
    the reader's tag — and LynkWell invoices the app account anyway, on top of
    the $33.26 / $28.49 the card already paid. Neither driver told us; both were
    found by hand at month-end, four weeks late.

    Same three conditions as DOUBLE_CHARGE_SQL in routers/sessions.py, which is
    what paints the badge in the Sessions tab; this is the push/email half so it
    does not wait for someone to open the tab. Measured against the full history
    (557 card-matched sessions, Jan-Sep 2026) it fires 7 times — under one a
    month, and both real cases are in it.

    Dedupe is on fired_alerts rather than an in-memory set: this alert is about
    money and must survive a restart. fired_alerts is pruned at 15 days and the
    scan window is 72 h, so the row is always still there when it matters.

    The 72 h window is deliberately much wider than the poll interval. The flag
    only becomes true once the Payter/Nayax collector has fetched the settlement
    and matched it, which can be hours after the session ended.
    """
    with conn.cursor() as cur:
        cur.execute(
            r"""
            WITH recent AS (
                SELECT mv.station_id, mv.connector_id, mv.transaction_id,
                       MIN(mv.ts) AS start_utc
                FROM meter_values_parsed mv
                WHERE mv.transaction_id IS NOT NULL
                  AND mv.ts >= NOW() - INTERVAL '72 hours'
                GROUP BY 1, 2, 3
            ),
            carded AS (
                SELECT r.station_id, r.connector_id, r.transaction_id, r.start_utc,
                       ct.committed_cents, ct.entry_mode, ct.masked_pan, ct.vendor,
                       st.id_tag AS auth_tag,
                       -- v3.7: Authorize windows below are anchored on this, the
                       -- StartTransaction's server receive time — never on
                       -- start_utc, which is charger clock. Same fix as
                       -- START_TX_JOIN_SQL in routers/sessions.py.
                       COALESCE(st.received_at, r.start_utc) AS anchor_at
                FROM recent r
                JOIN card_transactions ct
                  ON ct.station_id     = r.station_id
                 AND ct.connector_id  IS NOT DISTINCT FROM r.connector_id
                 AND ct.transaction_id = r.transaction_id::text
                LEFT JOIN LATERAL (
                    SELECT o.action_payload->>'idTag' AS id_tag, o.received_at
                      FROM ocpp_events o
                     WHERE o.asset_id = r.station_id
                       AND o.action   = 'StartTransaction'
                       AND (o.action_payload->>'connectorId')::int = r.connector_id
                       AND o.received_at BETWEEN r.start_utc - INTERVAL '6 hours'
                                             AND r.start_utc + INTERVAL '24 hours'
                       AND (o.action_payload->>'timestamp')::timestamptz
                             BETWEEN r.start_utc - INTERVAL '6 hours'
                                 AND r.start_utc + INTERVAL '5 minutes'
                     ORDER BY ABS(EXTRACT(EPOCH FROM (
                         (o.action_payload->>'timestamp')::timestamptz - r.start_utc))) ASC
                     LIMIT 1
                ) st ON true
            )
            SELECT c.station_id, c.connector_id, c.transaction_id, c.start_utc,
                   c.committed_cents, c.entry_mode, c.masked_pan, c.vendor,
                   (SELECT az.action_payload->>'idTag'
                      FROM ocpp_events az
                     WHERE az.asset_id = c.station_id
                       AND az.action   = 'Authorize'
                       AND az.received_at BETWEEN c.anchor_at - INTERVAL '10 minutes'
                                              AND c.anchor_at
                       AND az.action_payload->>'idTag' ~ '^[0-9A-Z]{20}$'
                       AND az.action_payload->>'idTag' IS DISTINCT FROM c.auth_tag
                       AND NOT EXISTS (
                           SELECT 1 FROM ocpp_events sx
                            WHERE sx.asset_id = c.station_id
                              AND sx.action   = 'StartTransaction'
                              AND sx.action_payload->>'idTag' = az.action_payload->>'idTag'
                              AND sx.received_at BETWEEN c.anchor_at - INTERVAL '30 minutes'
                                                     AND c.anchor_at + INTERVAL '30 minutes')
                     ORDER BY az.received_at DESC
                     LIMIT 1) AS stranded_tag
            FROM carded c
            -- strpos, not LIKE: this statement takes no parameters, so psycopg
            -- does no %-interpolation and a '%%' would survive into the SQL
            -- literally. Substring search sidesteps the escaping question
            -- entirely. The trailing space keeps tx 110830 from matching
            -- tx 1108305.
            WHERE NOT EXISTS (
                SELECT 1 FROM fired_alerts fa
                 WHERE fa.alert_type = 'double_charge'
                   AND strpos(fa.message, 'tx ' || c.transaction_id || ' ') > 0)
            ORDER BY c.start_utc ASC
            """
        )
        rows = cur.fetchall()

    for (sid, conn_id, tx_id, start_utc, cents, entry_mode, pan, vendor, stranded) in rows:
        if not stranded:
            continue                      # no stranded app credential — ordinary card session
        if start_utc.tzinfo is None:
            start_utc = start_utc.replace(tzinfo=timezone.utc)

        name    = display_name(sid)
        ts      = _fmt_ak(start_utc)
        amount  = f"${(cents or 0) / 100:.2f}"
        msg     = (f"Card charged {amount} on tx {tx_id} — app credential "
                   f"{stranded} was presented first and never started a session. "
                   f"Check LynkWell for a second charge.")
        _fire_alert(
            conn,
            alert_type = "double_charge",
            asset_id   = sid,
            evse_name  = name,
            message    = msg,
            subject    = f"💳 Possible double charge: {name} — {amount}",
            body_html  = _alert_body(
                "Possible Double Charge — Review Against LynkWell",
                [
                    ("Charger",           name),
                    ("Connector",         str(conn_id) if conn_id else "—"),
                    ("Session started",   ts),
                    ("Transaction ID",    str(tx_id)),
                    ("Card charged",      f"{amount} ({entry_mode or '—'}, {vendor or '—'})"),
                    ("Card",              pan or "—"),
                    ("Stranded app tag",  stranded),
                    ("What to check",     "Open this session in LynkWell. If the app "
                                          "account was also invoiced, the driver paid "
                                          "twice and the app charge needs refunding."),
                ],
            ),
            timestamp_ak = ts,
        )


def _fire_pm_alert(
    conn,
    alert_type: str,
    charger_id: str,
    external_id: str | None,
    evse_name: str,
    message: str,
    subject: str,
    body_html: str,
    timestamp_ak: str,
) -> None:
    """PM variant of _fire_alert: logs the charger's uuid, scopes by its station id.

    fired_alerts.asset_id stays the charger uuid because the PM dedupe in
    _check_pm_due keys on it. Who receives it is decided by the station id,
    like every other alert; a unit with no station id (e.g. the Terra184 fleet
    unit) reaches only users with unrestricted EVSE access.

    v3.8 BUGFIX: this used to join portal_users on pu.id = asub.user_id — the
    auth-uid mix-up already fixed in _fire_alert — so no PM email ever reached
    anyone, and it called _broadcast with 4 of its 6 arguments, so the first
    PM alert of each hourly check raised before the banner and skipped the rest.
    Delegating to _fire_alert fixes both and adds Web Push.
    """
    _fire_alert(
        conn,
        alert_type     = alert_type,
        asset_id       = charger_id,
        evse_name      = evse_name,
        message        = message,
        subject        = subject,
        body_html      = body_html,
        timestamp_ak   = timestamp_ak,
        scope_asset_id = external_id,
    )


def _check_pm_due(conn) -> None:
    """Check all active fleet units for upcoming or overdue PMs.

    Cadence:
      - pm_due_14d  : fires once when next_pm_due_date is 13–15 days out.
                      Deduplicated via fired_alerts (20-day window per unit).
      - pm_overdue  : fires when due today (days_until == 0) or overdue
                      (days_until < 0).  Fires again weekly while still overdue.
                      Deduplicated via fired_alerts (7-day window per unit).
    """
    today = date.today()
    now_ak = _fmt_ak(datetime.now(tz=timezone.utc))

    # Fetch all active chargers with unit_type PM intervals and last PM timestamps
    with conn.cursor() as cur:
        cur.execute(
            """
            -- A higher-tier PM includes every lower-tier inspection, so it
            -- also restarts the lower-tier clocks (Annual → Semi-Annual →
            -- Quarterly). Must match the cascade in routers/maintenance.py.
            WITH by_tier AS (
                SELECT
                    charger_id,
                    MAX(CASE WHEN record_type = 'pm_quarterly'
                             THEN record_timestamp END)                    AS q,
                    MAX(CASE WHEN record_type = 'pm_semi_annual'
                             THEN record_timestamp END)                    AS sa,
                    MAX(CASE WHEN record_type IN ('pm_annual', 'pm_general')
                             THEN record_timestamp END)                    AS a
                FROM maintenance_records
                WHERE record_type IN
                      ('pm_quarterly','pm_semi_annual','pm_annual','pm_general')
                GROUP BY charger_id
            ),
            last_pm AS (
                -- GREATEST ignores NULLs in Postgres
                SELECT
                    charger_id,
                    GREATEST(q, sa, a) AS last_q,
                    GREATEST(sa, a)    AS last_sa,
                    a                  AS last_a
                FROM by_tier
            )
            SELECT
                c.id::text                        AS charger_id,
                c.external_id,
                c.name,
                c.serial_number,
                ut.interval_quarterly_months,
                ut.interval_semiannual_months,
                ut.interval_annual_months,
                lp.last_q,
                lp.last_sa,
                lp.last_a
            FROM chargers c
            LEFT JOIN unit_types ut ON ut.id = c.unit_type_id
            LEFT JOIN last_pm lp    ON lp.charger_id = c.id
            WHERE c.status = 'active'
              AND c.unit_type_id IS NOT NULL
            """
        )
        rows = cur.fetchall()

    def _next_due_date(last_ts, months) -> date | None:
        if not months or not last_ts:
            return None
        last_d = last_ts.date() if hasattr(last_ts, "date") else last_ts
        return date.fromordinal(last_d.toordinal() + months * 30)

    for row in rows:
        (charger_id, external_id, name, serial,
         q_months, sa_months, a_months,
         last_q, last_sa, last_a) = row
        a_months = a_months or 12

        candidates = [
            (d, label)
            for d, label in [
                (_next_due_date(last_q,  q_months),  "Quarterly"),
                (_next_due_date(last_sa, sa_months), "Semi-Annual"),
                (_next_due_date(last_a,  a_months),  "Annual"),
            ]
            if d is not None
        ]
        if not candidates:
            continue  # no PM history yet — no calculated due date

        candidates.sort(key=lambda x: x[0])
        next_due, pm_label = candidates[0]
        days_until = (next_due - today).days
        unit_label = f"{name}{f' ({serial})' if serial else ''}"

        if 13 <= days_until <= 15:
            # ── 14-day advance notice ─────────────────────────────────────
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM fired_alerts "
                    "WHERE alert_type = 'pm_due_14d' AND asset_id = %s "
                    "  AND fired_at >= NOW() - INTERVAL '20 days'",
                    (charger_id,),
                )
                already = cur.fetchone()
            if already:
                continue

            logger.info("Firing pm_due_14d for %s (due %s)", unit_label, next_due)
            _fire_pm_alert(
                conn,
                alert_type   = "pm_due_14d",
                charger_id   = charger_id,
                external_id  = external_id,
                evse_name    = unit_label,
                message      = (f"{pm_label} PM due in {days_until} days "
                                f"({next_due.isoformat()})"),
                subject      = f"🔔 PM Due in 14 Days: {unit_label}",
                body_html    = _alert_body(
                    f"Preventive Maintenance Due in {days_until} Days",
                    [
                        ("Charger",       unit_label),
                        ("PM Type",       pm_label),
                        ("Due Date",      next_due.isoformat()),
                        ("Days Until Due", str(days_until)),
                        ("Serial Number", serial or "—"),
                        ("Action",        "Schedule PM visit before due date"),
                    ],
                ),
                timestamp_ak = now_ak,
            )

        elif days_until <= 0:
            # ── Due today or overdue — weekly reminder ────────────────────
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM fired_alerts "
                    "WHERE alert_type = 'pm_overdue' AND asset_id = %s "
                    "  AND fired_at >= NOW() - INTERVAL '7 days'",
                    (charger_id,),
                )
                already = cur.fetchone()
            if already:
                continue

            days_overdue = abs(days_until)
            if days_overdue == 0:
                msg     = (f"{pm_label} PM due today ({next_due.isoformat()})")
                subject = f"🔔 PM Due Today: {unit_label}"
                title   = "Preventive Maintenance Due Today"
                detail  = "Due today"
            else:
                msg     = (f"{pm_label} PM overdue by {days_overdue} day"
                           f"{'s' if days_overdue != 1 else ''} "
                           f"(was due {next_due.isoformat()})")
                subject = f"⚠ PM Overdue ({days_overdue}d): {unit_label}"
                title   = (f"Preventive Maintenance Overdue by {days_overdue} "
                           f"Day{'s' if days_overdue != 1 else ''}")
                detail  = f"{days_overdue} day{'s' if days_overdue != 1 else ''} overdue"

            logger.info("Firing pm_overdue for %s (%s)", unit_label, detail)
            _fire_pm_alert(
                conn,
                alert_type   = "pm_overdue",
                charger_id   = charger_id,
                external_id  = external_id,
                evse_name    = unit_label,
                message      = msg,
                subject      = subject,
                body_html    = _alert_body(
                    title,
                    [
                        ("Charger",       unit_label),
                        ("PM Type",       pm_label),
                        ("Due Date",      next_due.isoformat()),
                        ("Status",        detail),
                        ("Serial Number", serial or "—"),
                        ("Action",        "Complete PM and log record in the Maintenance Tracker"),
                    ],
                ),
                timestamp_ak = now_ak,
            )


# ── Main poll loop ────────────────────────────────────────────────────────────

def _run_poll_loop() -> None:
    global _cleanup_counter, _pm_check_counter, _deadline_check_counter
    logger.info("Alert poll loop started (interval=%ds)", POLL_INTERVAL_SEC)

    # Ensure the connector-count odometer tables exist before the first tick.
    try:
        conn = get_conn_sync()
        try:
            ensure_connector_count_tables(conn)
        finally:
            conn.close()
    except Exception as exc:
        logger.error("connector_counts table init failed: %s", exc, exc_info=True)

    while True:
        try:
            conn = get_conn_sync()
            try:
                # Own try: a failure here (e.g. alert_state missing because the
                # migration was not applied) must not stop the checks below.
                try:
                    _check_charger_health(conn)
                except Exception as exc:
                    logger.error("Charger health alerts failed: %s", exc, exc_info=True)
                _check_suspicious_vid(conn)
                _check_double_charge(conn)
                # Own try: a missing watched_vids table (migration not yet
                # applied) must not stop the checks below.
                try:
                    check_watched_vids(conn, fire=_fire_watched_vid, name_of=display_name)
                except Exception as exc:
                    logger.error("Watched VID alerts failed: %s", exc, exc_info=True)

                # Roll the connector-count odometer forward (plug-in counter).
                accumulate_connector_counts(conn)

                # Admin Deadlines — every ~15 min; sends nothing before 08:00
                # AK and never repeats an alert (claimed per key in the DB).
                _deadline_check_counter += 1
                if _deadline_check_counter >= _DEADLINE_CHECK_EVERY_N:
                    _deadline_check_counter = 0
                    try:
                        check_deadline_alerts(conn)
                    except Exception as exc:
                        logger.error("Deadline alerts failed: %s", exc, exc_info=True)

                # PM due-date check — runs every ~1 hour
                _pm_check_counter += 1
                if _pm_check_counter >= _PM_CHECK_EVERY_N:
                    _check_pm_due(conn)
                    _pm_check_counter = 0

                _cleanup_counter += 1
                if _cleanup_counter >= _CLEANUP_EVERY_N:
                    _cleanup_fired_alerts(conn)
                    _cleanup_counter = 0
            finally:
                conn.close()
        except Exception as exc:
            logger.error("Alert poll error: %s", exc, exc_info=True)
        time.sleep(POLL_INTERVAL_SEC)


def start_alert_thread() -> threading.Thread:
    t = threading.Thread(target=_run_poll_loop, daemon=True, name="alert-poller")
    t.start()
    logger.info("Alert thread started")
    return t
