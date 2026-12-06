"""GET /api/export — XLSX download of charging sessions + vendor faults.

v3.2: Timestamps are now written as native Excel datetime cells (not strings) so
Excel recognises them without manual reformatting; Vendor Error Code is written as
a real number (no "Number stored as Text" warning); rows are ordered by session
START time, newest on top; and the CSV format option has been removed (xlsx only).
"""

from __future__ import annotations

import math
import io
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Query
from fastapi.responses import StreamingResponse

from ..auth import CurrentUser, PortalUser, filter_evse_ids
from ..config import DEV_BYPASS_AUTH
from ..constants import connector_type_for, display_name, get_all_station_ids, location_label
from ..db import acquire
from .sessions import (  # shared SoC + auth/VID classification, shared SQL fragments
    _auth_method,
    _expand,
    _resolve_soc,
    _vid_tag,
)
from .utility import ADMIN_EMAIL, UTILITY_EFFICIENCY_SQL  # v3.2: shared metered-vs-dispensed query

router = APIRouter(prefix="/api/export", tags=["export"])

_AK = ZoneInfo("America/Anchorage")

# v3.2: Excel display format for the datetime columns — "m/dd/yy h:mm:ss".
_XLSX_DT_FORMAT = "m/dd/yy h:mm:ss"


def _ak_dt(dt: datetime | None) -> datetime | None:
    """Convert a UTC datetime to a naive Alaska-local datetime for Excel.

    v3.2: returns a real datetime (Excel stores it as a date serial) instead of a
    preformatted string, so Excel recognises the cell as a date/time natively.
    """
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    # Drop tzinfo — Excel has no concept of timezone; values are AK-local wall time.
    return dt.astimezone(_AK).replace(tzinfo=None)


def _pct(val) -> str:
    """Format SoC value (0–100) as '45%' string; blank if absent."""
    if val is None or val == "":
        return ""
    return f"{float(val):.0f}%"


@dataclass
class SessionExport:
    """The rows of the sessions export, before they are written to a workbook.
    Shared with the Alyeska Tire passthrough report (app/passthrough.py), so the
    report's Sessions sheet is exactly what the Export tab produces."""
    session_columns: list[str]
    session_rows: list[list]
    fault_columns: list[str]
    fault_rows: list[list]
    utility_columns: list[str]
    utility_rows: list[list]


@router.get("")
async def export_sessions(
    user: CurrentUser,
    start_date: str = Query(..., description="YYYY-MM-DD Alaska local"),
    end_date: str = Query(..., description="YYYY-MM-DD Alaska local"),
    station_id: list[str] | None = Query(None),
    format: str = Query("xlsx", pattern="^(xlsx)$"),  # v3.2: CSV removed, xlsx only
):
    data = await collect_session_export(user, start_date, end_date, station_id)
    return xlsx_response(session_export_workbook(data), f"sessions_{start_date}_to_{end_date}")


def xlsx_response(wb, filename: str) -> StreamingResponse:
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}.xlsx"'},
    )


async def collect_session_export(
    user: PortalUser, start_date: str, end_date: str, station_id: list[str] | None,
) -> SessionExport:
    """Sessions, vendor faults and utility reads for a date range (Alaska dates,
    both inclusive), limited to the EVSEs this user may see."""
    all_ids = get_all_station_ids()
    allowed = filter_evse_ids(all_ids, user.allowed_evse_ids)
    if station_id:
        allowed = [s for s in station_id if s in allowed]

    start_utc = (
        datetime.fromisoformat(f"{start_date}T00:00:00")
        .replace(tzinfo=_AK)
        .astimezone(timezone.utc)
    )
    end_utc = (
        datetime.fromisoformat(f"{end_date}T23:59:59")
        .replace(tzinfo=_AK)
        .astimezone(timezone.utc)
    )

    async with acquire() as conn:
        # ── Sessions ──────────────────────────────────────────────────────────
        rows = await conn.fetch(
            _expand("""
            WITH sessions AS (
                SELECT
                    m.station_id,
                    m.connector_id,
                    m.transaction_id,
                    MIN(m.ts)                             AS start_utc,
                    MAX(m.ts)                             AS end_utc,
                    MAX(m.power_w)                        AS max_power_w,
                    MAX(m.energy_wh) - MIN(m.energy_wh)  AS energy_wh_delta,
                    -- first SoC reading
                    (SELECT mv2.soc FROM meter_values_parsed mv2
                     WHERE mv2.station_id    = m.station_id
                       AND mv2.connector_id  = m.connector_id
                       AND mv2.transaction_id = m.transaction_id
                       AND mv2.soc IS NOT NULL
                     ORDER BY mv2.ts ASC LIMIT 1)           AS soc_start,
                    -- first non-zero SoC reading (used to skip bogus leading 0%)
                    (SELECT mv2.soc FROM meter_values_parsed mv2
                     WHERE mv2.station_id    = m.station_id
                       AND mv2.connector_id  = m.connector_id
                       AND mv2.transaction_id = m.transaction_id
                       AND mv2.soc IS NOT NULL
                       AND mv2.soc > 0
                     ORDER BY mv2.ts ASC LIMIT 1)           AS soc_first_nonzero,
                    -- last SoC reading
                    (SELECT mv2.soc FROM meter_values_parsed mv2
                     WHERE mv2.station_id    = m.station_id
                       AND mv2.connector_id  = m.connector_id
                       AND mv2.transaction_id = m.transaction_id
                       AND mv2.soc IS NOT NULL
                     ORDER BY mv2.ts DESC LIMIT 1)          AS soc_end,
                    -- last non-zero SoC reading (used to skip bogus trailing 0%)
                    (SELECT mv2.soc FROM meter_values_parsed mv2
                     WHERE mv2.station_id    = m.station_id
                       AND mv2.connector_id  = m.connector_id
                       AND mv2.transaction_id = m.transaction_id
                       AND mv2.soc IS NOT NULL
                       AND mv2.soc > 0
                     ORDER BY mv2.ts DESC LIMIT 1)          AS soc_last_nonzero
                FROM meter_values_parsed m
                WHERE m.station_id     = ANY($1::text[])
                  AND m.transaction_id IS NOT NULL
                  AND m.ts >= $2
                  -- v3.2: filter by session START time. Widen the reading window
                  -- 1 day past end so sessions that START in range are aggregated
                  -- in full (not truncated); the outer WHERE drops later starts.
                  AND m.ts <= $3::timestamptz + INTERVAL '1 day'
                GROUP BY m.station_id, m.connector_id, m.transaction_id
            ),
            with_auth AS (
                SELECT
                    s.*,
                    -- v3.5: true meter registers where the charger sends them —
                    -- see SESSION_ENERGY_SOURCES_SQL in sessions.py.
                    /*ENERGY_SOURCES*/,
                    -- Authentication: the idTag that actually STARTED the session,
                    -- from the StartTransaction CALL on the same connector. (v3.2:
                    -- was the nearest Authorize via authorize_methods, which
                    -- mislabeled Autel CC sessions — Autel probes AutoCharge with a
                    -- VID: Authorize on EVERY plug-in, gets rejected unless the
                    -- vehicle is enrolled, then starts the transaction with its
                    -- payment terminal's fixed tag after the card tap.)
                    -- Matched on the charger-stamped payload timestamp (an offline
                    -- charger replays StartTransaction late — 12 min on
                    -- Delta-Right 2026-06-12). Shared with sessions.py via
                    -- START_TX_JOIN_SQL (joined below as `st`).
                    st.id_tag                           AS auth_tag,
                    st.received_at                      AS start_received_at,
                    -- VID: only VID:-prefixed tags from ocpp_events Authorize
                    (SELECT oe.action_payload->>'idTag'
                     FROM ocpp_events oe
                     WHERE oe.asset_id = s.station_id
                       AND oe.action   = 'Authorize'
                       AND oe.action_payload->>'idTag' LIKE 'VID:%'
                       -- v3.7: server clock vs server clock — anchored on the
                       -- StartTransaction's receive time, plus the "not already
                       -- followed by an earlier StartTransaction on this
                       -- connector" guard. Mirrors sessions.py; see the comments
                       -- there and on START_TX_JOIN_SQL.
                       AND oe.received_at BETWEEN COALESCE(st.received_at, s.start_utc) - INTERVAL '60 minutes'
                                              AND COALESCE(st.received_at, s.start_utc) + INTERVAL '5 minutes'
                       AND NOT EXISTS (
                           SELECT 1 FROM ocpp_events px
                            WHERE px.asset_id = s.station_id
                              AND px.action   = 'StartTransaction'
                              AND (px.action_payload->>'connectorId')::int = s.connector_id
                              AND px.received_at >  oe.received_at
                              AND px.received_at <  st.received_at)
                       -- An Authorize carries no connectorId (OCPP 1.6 has no such
                       -- field — 0 of 4087 stored Authorizes have one), so on a
                       -- dual-connector unit the nearest probe in time can belong to
                       -- the other side. Attribute it by charger state instead: a
                       -- probe fires while its connector sits in Preparing, so
                       -- require THIS connector's last status at that instant to be
                       -- Preparing. Removed 22 borrowed VIDs across all history —
                       -- every one fired while this connector was Unavailable,
                       -- Available or Charging — and cost no correct ones.
                       AND (EXISTS (
                           SELECT 1 FROM ocpp_events p
                            WHERE p.asset_id = s.station_id
                              AND p.action = 'StatusNotification'
                              AND p.connector_id = s.connector_id
                              AND p.action_payload->>'status' = 'Preparing'
                              AND p.received_at <= oe.received_at
                              AND NOT EXISTS (
                                  SELECT 1 FROM ocpp_events p2
                                   WHERE p2.asset_id = s.station_id
                                     AND p2.action = 'StatusNotification'
                                     AND p2.connector_id = s.connector_id
                                     AND p2.received_at > p.received_at
                                     AND p2.received_at <= oe.received_at
                                     AND p2.action_payload->>'status' <> 'Preparing'))
                       -- ABB late-Preparing grace — mirrors sessions.py exactly;
                       -- see the comment there.
                         OR (EXISTS (
                               SELECT 1 FROM ocpp_events p
                                WHERE p.asset_id = s.station_id
                                  AND p.action = 'StatusNotification'
                                  AND p.connector_id = s.connector_id
                                  AND p.action_payload->>'status' = 'Preparing'
                                  AND p.received_at >  oe.received_at
                                  AND p.received_at <= oe.received_at + INTERVAL '5 seconds')
                             AND NOT EXISTS (
                               SELECT 1 FROM ocpp_events p
                                WHERE p.asset_id = s.station_id
                                  AND p.action = 'StatusNotification'
                                  AND p.connector_id <> s.connector_id
                                  AND p.connector_id > 0
                                  AND p.action_payload->>'status' = 'Preparing'
                                  AND p.received_at <= oe.received_at
                                  AND NOT EXISTS (
                                      SELECT 1 FROM ocpp_events p2
                                       WHERE p2.asset_id = s.station_id
                                         AND p2.action = 'StatusNotification'
                                         AND p2.connector_id = p.connector_id
                                         AND p2.received_at > p.received_at
                                         AND p2.received_at <= oe.received_at
                                         AND p2.action_payload->>'status' <> 'Preparing'))))
                     ORDER BY ABS(EXTRACT(EPOCH FROM (
                         oe.received_at - COALESCE(st.received_at, s.start_utc)))) ASC
                     LIMIT 1) AS vid_tag,
                    ep.price_per_kwh,
                    ep.connection_fee,
                    -- v3.3: committed CCR amount + normalised card entry mode for
                    -- card-initiated sessions, from the cross-vendor
                    -- card_transactions view (Payter and Nayax in one shape).
                    card.committed_cents                AS card_amount_cents,
                    card.entry_mode                     AS card_entry_mode,
                    -- A matched tap is proof the session was card-started,
                    -- independent of what the idTag looks like. Kept separate from
                    -- the amount: a committed tap can settle at NULL/0 (a session
                    -- that drew no energy), and that must still classify as CC.
                    (card.vendor IS NOT NULL)           AS card_matched
                FROM sessions s
                /*START_TX_JOIN*/
                LEFT JOIN LATERAL (
                    SELECT price_per_kwh, connection_fee
                    FROM evse_pricing
                    WHERE station_id = s.station_id
                      AND effective_start <= s.start_utc
                      AND (effective_end IS NULL OR effective_end > s.start_utc)
                    ORDER BY effective_start DESC LIMIT 1
                ) ep ON true
                LEFT JOIN LATERAL (
                    SELECT ct.vendor, ct.committed_cents, ct.entry_mode
                    FROM card_transactions ct
                    WHERE ct.station_id = s.station_id
                      AND ct.connector_id IS NOT DISTINCT FROM s.connector_id
                      AND ct.transaction_id = s.transaction_id::text
                    LIMIT 1
                ) card ON true
            ),
            real_rows AS (
                SELECT
                    'session'::text                     AS kind,
                    station_id,
                    connector_id,
                    transaction_id::text                AS transaction_id,
                    start_utc,
                    end_utc,
                    max_power_w::numeric                AS max_power_w,
                    /*ENERGY_COALESCE*/,
                    soc_start::numeric                  AS soc_start,
                    soc_first_nonzero::numeric          AS soc_first_nonzero,
                    soc_end::numeric                    AS soc_end,
                    soc_last_nonzero::numeric           AS soc_last_nonzero,
                    auth_tag,
                    vid_tag,
                    price_per_kwh::numeric              AS price_per_kwh,
                    connection_fee::numeric            AS connection_fee,
                    card_amount_cents::numeric          AS card_amount_cents,
                    card_entry_mode,
                    card_matched,
                    -- v3.5: see DOUBLE_CHARGE_SQL in sessions.py
                    /*DOUBLE_CHARGE*/                   AS double_charge_suspect
                FROM with_auth
                WHERE start_utc <= $3   -- v3.2: keep only sessions that START in range
            ),
            -- ── Failed start attempts (mirrors /api/sessions) ───────────────────
            -- A plug-in (StatusNotification "Preparing") where the driver presented
            -- a real credential (non-VID token Authorize via CC reader or app) but
            -- the session never reached "Charging" before the connector cleared
            -- (capped at 2 h). These never mint a transaction_id, so they never land
            -- in meter_values_parsed and are otherwise invisible in the export.
            -- Excluded by design: AutoCharge VID:* probes and plug-and-unplug blips
            -- with no Authorize at all.
            -- EXCEPTION: an episode that ends in the charger's own auth-timeout
            -- fault (Tritium vendor code 824, Alpitronic 23) counts even when the
            -- only Authorize was a rejected AutoCharge VID — a real driver plugged
            -- in and never got authorized.
            -- EXCEPTION 2 (v3.6): an episode where the charger opened a transaction
            -- that then metered nothing. See ZERO_ENERGY_TX_SQL in sessions.py.
            -- The in-range Preparings, each with the status it followed — see
            -- the same CTE in sessions.py for why this isn't a LAG() over all
            -- history.
            sn AS (
                SELECT
                    e.asset_id,
                    e.connector_id,
                    e.received_at,
                    e.action_payload->>'status'                      AS status,
                    (SELECT p.action_payload->>'status' FROM ocpp_events p
                      WHERE p.asset_id = e.asset_id
                        AND p.action = 'StatusNotification'
                        AND p.connector_id IS NOT DISTINCT FROM e.connector_id
                        AND p.action_payload->>'status' IS NOT NULL
                        AND p.received_at < e.received_at
                      ORDER BY p.received_at DESC LIMIT 1)          AS prev_status
                FROM ocpp_events e
                WHERE e.asset_id = ANY($1::text[])
                  AND e.action = 'StatusNotification'
                  AND e.action_payload->>'status' = 'Preparing'
                  AND e.received_at >= $2
                  AND e.received_at <= $3
            ),
            charge_sig AS (   -- any signal that a transaction actually began
                                -- AND delivered something (see ZERO_ENERGY_TX_SQL)
                SELECT e.asset_id, e.connector_id, e.received_at
                FROM ocpp_events e
                WHERE e.asset_id = ANY($1::text[])
                  AND ( (e.action = 'StatusNotification'
                         AND e.action_payload->>'status' = 'Charging')
                        OR ( e.action = 'StartTransaction'
                             AND NOT EXISTS (/*ZERO_ENERGY_TX*/) ) )
            ),
            avail AS (        -- connector cleared / unplugged
                SELECT asset_id, connector_id, received_at
                FROM ocpp_events
                WHERE asset_id = ANY($1::text[])
                  AND action = 'StatusNotification'
                  AND action_payload->>'status' = 'Available'
            ),
            attempts AS (
                SELECT
                    s.asset_id    AS station_id,
                    s.connector_id,
                    s.received_at AS attempt_at,
                    LEAST(
                        s.received_at + INTERVAL '2 hours',
                        COALESCE((SELECT MIN(a.received_at) FROM avail a
                                  WHERE a.asset_id = s.asset_id
                                    AND a.connector_id IS NOT DISTINCT FROM s.connector_id
                                    AND a.received_at > s.received_at
                                    -- Past the cap LEAST() ignores it anyway.
                                    AND a.received_at <= s.received_at + INTERVAL '2 hours'),
                                 'infinity'::timestamptz)
                    )                                            AS episode_end
                FROM sn s
                WHERE s.status = 'Preparing'
                  -- First Preparing of an episode.  A Preparing directly after
                  -- Faulted (no Available/Finishing between) is the same plug-in
                  -- continuing — Tritium flaps Preparing↔Faulted during a fault —
                  -- so it must not start a new attempt row.
                  AND s.prev_status IS DISTINCT FROM 'Preparing'
                  AND s.prev_status IS DISTINCT FROM 'Faulted'
                  AND s.received_at >= $2
                  AND s.received_at <= $3
            ),
            attempts_filtered AS (
                SELECT a.station_id, a.connector_id, a.attempt_at, a.episode_end
                FROM attempts a
                WHERE
                    NOT EXISTS (   -- (1) never reached Charging within the episode
                        SELECT 1 FROM charge_sig c
                        WHERE c.asset_id = a.station_id
                          AND c.connector_id IS NOT DISTINCT FROM a.connector_id
                          AND c.received_at > a.attempt_at
                          AND c.received_at < a.episode_end
                    )
                    -- (2) and a real user attempt is evidenced by either:
                    AND (
                        EXISTS (   -- (2a) a real, non-AutoCharge credential was
                                   -- presented. VID:* Authorizes are (2e).
                            SELECT 1 FROM ocpp_events az
                            WHERE az.asset_id = a.station_id
                              AND az.action = 'Authorize'
                              AND az.action_payload->>'idTag' NOT LIKE 'VID:%'
                              AND az.received_at BETWEEN a.attempt_at - INTERVAL '30 seconds'
                                                     AND a.episode_end
                        )
                        OR EXISTS (   -- (2b) the charger raised an auth-timeout fault
                                      -- (Tritium 824, Alpitronic 23) — stands alone
                            SELECT 1 FROM ocpp_events ft
                            WHERE ft.asset_id = a.station_id
                              AND ft.action = 'StatusNotification'
                              AND ft.action_payload->>'vendorErrorCode' IN ('824', '23')
                              AND ft.connector_id IS NOT DISTINCT FROM a.connector_id
                              AND ft.received_at BETWEEN a.attempt_at AND a.episode_end
                        )
                        OR (          -- (2c) an authorization exchange began (ANY
                                      -- Authorize, VID probes included) and the
                                      -- connector Faulted before charging — covers
                                      -- Tritium's pre-charge failure family
                                      -- (62/63/74/823/869/873/875...) w/o a code list
                            EXISTS (
                                SELECT 1 FROM ocpp_events ft
                                WHERE ft.asset_id = a.station_id
                                  AND ft.action = 'StatusNotification'
                                  AND ft.action_payload->>'status' = 'Faulted'
                                  AND ft.connector_id IS NOT DISTINCT FROM a.connector_id
                                  AND ft.received_at BETWEEN a.attempt_at AND a.episode_end
                            )
                            AND EXISTS (
                                SELECT 1 FROM ocpp_events az2
                                WHERE az2.asset_id = a.station_id
                                  AND az2.action = 'Authorize'
                                  AND az2.received_at BETWEEN a.attempt_at - INTERVAL '30 seconds'
                                                          AND a.episode_end
                            )
                        )
                        OR EXISTS (   -- (2d) v3.6: the charger opened a transaction
                                      -- during this episode and (per condition 1,
                                      -- with charge_sig's zero-energy guard) it
                                      -- metered nothing — stands alone. Covers the
                                      -- Alpitronic V2G/EVCommunicationError family,
                                      -- which never raises status 'Faulted'.
                            SELECT 1 FROM ocpp_events sx
                            WHERE sx.asset_id = a.station_id
                              AND sx.action = 'StartTransaction'
                              AND sx.connector_id IS NOT DISTINCT FROM a.connector_id
                              AND sx.received_at BETWEEN a.attempt_at AND a.episode_end
                        )
                        OR EXISTS (   -- (2e) an AutoCharge VID was presented and no
                                      -- transaction was ever opened — an unenrolled
                                      -- car. Autel clears Preparing -> Available with
                                      -- no fault and no vendor code, so this cannot
                                      -- lean on a fault the way (2b)/(2c) do. See the
                                      -- long note in sessions.py, including why a
                                      -- refusal and an abandoned plug-in cannot be
                                      -- told apart (CALLRESULTs are not stored).
                            SELECT 1 FROM ocpp_events az
                            WHERE az.asset_id = a.station_id
                              AND az.action = 'Authorize'
                              AND az.action_payload->>'idTag' LIKE 'VID:%'
                              AND az.received_at BETWEEN a.attempt_at - INTERVAL '30 seconds'
                                                     AND a.episode_end
                        )
                    )
            ),
            failed_rows AS (
                SELECT
                    'failed'::text                      AS kind,
                    f.station_id,
                    f.connector_id,
                    'attempt:' || f.station_id || ':' || COALESCE(f.connector_id, 0)
                               || ':' || EXTRACT(EPOCH FROM f.attempt_at)::bigint::text AS transaction_id,
                    f.attempt_at                        AS start_utc,
                    NULL::timestamptz                   AS end_utc,
                    NULL::numeric                       AS max_power_w,
                    NULL::numeric                       AS energy_wh_delta,
                    NULL::numeric                       AS soc_start,
                    NULL::numeric                       AS soc_first_nonzero,
                    NULL::numeric                       AS soc_end,
                    NULL::numeric                       AS soc_last_nonzero,
                    -- Surface the credential that failed (e.g. the rejected
                    -- AutoCharge VID) so repeat offenders are visible in the export.
                    -- v3.6: fall back to the StartTransaction idTag. An Alpitronic
                    -- with AutoCharge enrolled sends no Authorize at all and stamps
                    -- the VID straight onto StartTransaction (see _vid_tag in
                    -- sessions.py), so a (2d) zero-energy attempt would otherwise
                    -- name no credential.
                    COALESCE(
                        (SELECT az.action_payload->>'idTag' FROM ocpp_events az
                          WHERE az.asset_id = f.station_id
                            AND az.action = 'Authorize'
                            AND az.received_at BETWEEN f.attempt_at - INTERVAL '30 seconds'
                                                   AND f.episode_end
                          ORDER BY az.received_at ASC LIMIT 1),
                        (SELECT sx.action_payload->>'idTag' FROM ocpp_events sx
                          WHERE sx.asset_id = f.station_id
                            AND sx.action = 'StartTransaction'
                            AND sx.connector_id IS NOT DISTINCT FROM f.connector_id
                            AND sx.received_at BETWEEN f.attempt_at AND f.episode_end
                          ORDER BY sx.received_at ASC LIMIT 1)
                    )                                     AS auth_tag,
                    COALESCE(
                        (SELECT az.action_payload->>'idTag' FROM ocpp_events az
                          WHERE az.asset_id = f.station_id
                            AND az.action = 'Authorize'
                            AND az.action_payload->>'idTag' LIKE 'VID:%'
                            AND az.received_at BETWEEN f.attempt_at - INTERVAL '30 seconds'
                                                   AND f.episode_end
                          ORDER BY az.received_at ASC LIMIT 1),
                        (SELECT sx.action_payload->>'idTag' FROM ocpp_events sx
                          WHERE sx.asset_id = f.station_id
                            AND sx.action = 'StartTransaction'
                            AND sx.action_payload->>'idTag' LIKE 'VID:%'
                            AND sx.connector_id IS NOT DISTINCT FROM f.connector_id
                            AND sx.received_at BETWEEN f.attempt_at AND f.episode_end
                          ORDER BY sx.received_at ASC LIMIT 1)
                    )                                     AS vid_tag,
                    NULL::numeric                       AS price_per_kwh,
                    NULL::numeric                       AS connection_fee,
                    NULL::numeric                       AS card_amount_cents,
                    NULL::text                          AS card_entry_mode,
                    FALSE                               AS card_matched,
                    FALSE                               AS double_charge_suspect
                FROM attempts_filtered f
            ),
            unioned AS (
                SELECT * FROM real_rows
                UNION ALL
                SELECT * FROM failed_rows
            )
            SELECT * FROM unioned
            ORDER BY start_utc DESC NULLS LAST  -- v3.2: newest start on top
            """),
            allowed, start_utc, end_utc,
        )

        # ── Vendor Faults ─────────────────────────────────────────────────────
        fault_rows = await conn.fetch(
            """
            SELECT
                oe.received_at,
                oe.asset_id,
                oe.connector_id,
                oe.action_payload->>'errorCode'       AS error_code,
                oe.action_payload->>'vendorErrorCode' AS vendor_error_code,
                oe.action_payload->>'status'          AS status,
                -- Vendor description scoped to manufacturer: Tritium units use
                -- tritium_error_codes, Alpitronic (HYC400) use alpitronic_error_codes.
                CASE
                    WHEN ut.manufacturer = 'Tritium'    THEN tec.description
                    WHEN ut.manufacturer = 'Alpitronic' THEN aec.description
                    ELSE NULL
                END                                   AS vendor_description
            FROM ocpp_events oe
            LEFT JOIN chargers c    ON c.external_id = oe.asset_id
            LEFT JOIN unit_types ut ON ut.id = c.unit_type_id
            LEFT JOIN tritium_error_codes tec
                ON ut.manufacturer = 'Tritium'
               AND tec.code = (
                    CASE WHEN oe.action_payload->>'vendorErrorCode' ~ '^[0-9]+$'
                         THEN (oe.action_payload->>'vendorErrorCode')::integer
                    END
                )
            LEFT JOIN alpitronic_error_codes aec
                ON ut.manufacturer = 'Alpitronic'
               AND aec.error_code = (
                    CASE WHEN oe.action_payload->>'vendorErrorCode' ~ '^[0-9]+$'
                         THEN (oe.action_payload->>'vendorErrorCode')::integer
                    END
                )
            WHERE oe.asset_id = ANY($1::text[])
              AND oe.action   = 'StatusNotification'
              AND oe.action_payload->>'errorCode' != 'NoError'
              AND oe.received_at >= $2
              AND oe.received_at <= $3
            ORDER BY oe.received_at DESC
            """,
            allowed, start_utc, end_utc,
        )

        # ── Utility Reads (v3.2) — daily metered vs dispensed per meter ────────
        # Charger-aware: a meter narrows to one unit (charger_id) or covers a
        # whole site. Newest day on top, scoped to the user's allowed EVSEs.
        # Unrestricted users exporting without an EVSE filter also get
        # metered-only meters (no site mapping, e.g. CEA 2630156). Mirror the
        # /efficiency endpoint: admin email and DEV_BYPASS count as unrestricted
        # even when the user has an explicit allowed_evse_ids list.
        is_admin = user.email == ADMIN_EMAIL or DEV_BYPASS_AUTH
        unrestricted_export = (
            (is_admin
             or user.allowed_evse_ids is None
             or "__ALL__" in (user.allowed_evse_ids or []))
            and not station_id
        )
        utility_rows = await conn.fetch(
            UTILITY_EFFICIENCY_SQL.replace(
                "ORDER BY m.site_name, m.account_number, u.day",
                "ORDER BY m.site_name, m.account_number, u.day DESC",
            ),
            unrestricted_export,  # $1
            allowed,              # $2 allowed station ids
            start_utc,            # $3 (timestamptz cast to ::date)
            end_utc,              # $4
        )

    # ── Build sessions rows ───────────────────────────────────────────────────
    session_columns = [
        "Status",                 # A — Completed | Failed Start (v3.6; was
                                  #     "Auth Timed Out" in v3.2-v3.5)
        "Start Date/Time (AK)",   # B
        "End Date/Time (AK)",     # C
        "EVSE",                   # D
        "Location",               # E
        "Connector #",            # F
        "Connector Type",         # G
        "Max Power (kW)",         # H
        "Energy Delivered (kWh)", # I
        "Duration (min)",         # J
        "SoC Start (%)",          # K
        "SoC End (%)",            # L
        "Authentication",         # M
        # N — v3.3: card entry mode for terminal-matched sessions, otherwise the
        # idTag-derived method. No longer "Method" alone, hence the rename.
        "Authentication Method",  # N
        # O — v3.3: actual committed amount where a card terminal recorded one,
        # price-sheet estimate everywhere else. Was "Est. Revenue (USD)"; the
        # old name is wrong now that real money lands in the same column.
        "Revenue (USD)",          # O
        "VID",                    # P
        # Q — v3.5: "Review" for a session where a card settled AND an app
        # credential was stranded moments before it started, blank otherwise.
        # These are the rows to check against LynkWell's invoices: twice in
        # August 2026 the driver was billed on both. See DOUBLE_CHARGE_SQL.
        "Double Charge?",         # Q
        # "Actual Revenue (USD)" and "Card Entry" were dropped in v3.3 once N and
        # O started carrying the terminal's own values — they were exact
        # duplicates on every matched row. Sheet is 17 columns, A–Q.
    ]

    data_rows: list[list] = []
    for r in rows:
        sid        = r["station_id"]
        conn_id    = r["connector_id"]
        start_dt   = r["start_utc"]
        end_dt     = r["end_utc"]
        is_failed  = r["kind"] == "failed"
        # Failed-start attempts deliver no energy → no energy/SoC/revenue.
        # Match the on-screen badge so export counts reconcile with the table.
        # v3.6: was "Auth Timed Out", which only ever described branch (2b).
        # Branch (2d) admits transactions that authorised fine and then failed
        # the V2G handshake, so the label has to cover the whole family.
        status     = "Failed Start" if is_failed else "Completed"
        dur_min    = (
            round((end_dt - start_dt).total_seconds() / 60.0, 2)
            if start_dt and end_dt else ""
        )
        energy_wh  = r["energy_wh_delta"]
        energy_kwh = round(float(energy_wh) / 1000.0, 3) if energy_wh else ""
        max_kw     = round(float(r["max_power_w"]) / 1000.0, 2) if r["max_power_w"] else ""
        p_kwh      = float(r["price_per_kwh"] or 0)
        c_fee      = float(r["connection_fee"] or 0)
        est_rev    = (
            math.floor((c_fee + (float(energy_wh or 0) / 1000.0) * p_kwh) * 100) / 100
            if (p_kwh or c_fee) else ""
        )

        # SoC — shared correction (scale normalisation + leading/trailing
        # bogus-zero filter). See _resolve_soc() in sessions.py.
        soc_start_val, soc_end_val = _resolve_soc(
            r["soc_start"], r["soc_first_nonzero"], r["soc_end"], r["soc_last_nonzero"]
        )

        # ── v3.3: card-terminal record supersedes our derived values ──────────
        # Where a session is matched to a committed terminal transaction, the
        # terminal knows better than we do on both counts, so it wins columns N
        # and O: the entry mode is what the driver actually presented, and the
        # committed amount is what was actually charged. Unmatched sessions keep
        # the OCPP-derived classification and the price-sheet estimate.
        #
        # Side effect worth knowing when reading the sheet: column N doubles as
        # the marker for which rows carry real money. An entry-mode value there
        # (Contactless / Contact / Magstripe) means column O is actual;
        # CC / App / AutoCharge means column O is an estimate.
        #
        # Both terminal feeds are wired up: Payter (ARG, Cooper Landing) and
        # Nayax (the Autel readers at Delta and Glennallen). They arrive already
        # merged and label-normalised by the card_transactions view, so nothing
        # here is vendor-specific — the ABB readers at Alyeska Tire will need no
        # change to this code, only a third branch inside the view.
        matched     = bool(r["card_matched"])
        card_entry  = r["card_entry_mode"] or ""
        card_cents  = r["card_amount_cents"]
        actual_rev  = (
            round(float(card_cents) / 100.0, 2) if card_cents is not None else ""
        )

        auth_method = (
            "" if is_failed
            else _auth_method(r["auth_tag"] or "", matched)
        )
        # Fall back to the plain "CC" when a match exists but carries no ifd —
        # better a coarse label than a blank cell.
        if matched and card_entry:
            auth_method = card_entry

        revenue = actual_rev if (matched and actual_rev != "") else est_rev

        data_rows.append([
            status,             # A — Status (v3.2)
            _ak_dt(start_dt),   # B — native datetime cell (v3.2)
            _ak_dt(end_dt),     # C — native datetime cell (v3.2)
            display_name(sid),
            location_label(sid),
            conn_id,
            connector_type_for(sid, conn_id or 0, start_dt),
            max_kw,
            energy_kwh,
            dur_min,
            _pct(soc_start_val),
            _pct(soc_end_val),
            r["auth_tag"] or "",    # M — Authentication (raw tag)
            auth_method,            # N — entry mode when card-matched, else derived
            revenue,                # O — committed amount when card-matched, else est.
            # P — VID: the StartTransaction idTag when the charger stamped one
            # (Alpitronic skips Authorize for enrolled AutoCharge vehicles),
            # else the nearest VID:* Authorize probe. See _vid_tag.
            _vid_tag(r["auth_tag"] or "", r["vid_tag"]) or "",
            "Review" if r["double_charge_suspect"] else "",   # Q
        ])

    # ── Build faults rows ─────────────────────────────────────────────────────
    fault_columns = [
        "Timestamp (AK)",
        "EVSE",
        "Location",
        "Connector #",
        "Error Code",
        "Vendor Error Code",
        "Description",
        "Status",
    ]
    fault_data: list[list] = []
    for fr in fault_rows:
        # v3.2: Vendor Error Code (col F) written as a real number when numeric,
        # so Excel stops flagging "Number stored as Text".
        vec_raw = fr["vendor_error_code"]
        vec: int | str = int(vec_raw) if (vec_raw and str(vec_raw).isdigit()) else (vec_raw or "")
        fault_data.append([
            _ak_dt(fr["received_at"]),   # A — native datetime cell (v3.2)
            display_name(fr["asset_id"]),
            location_label(fr["asset_id"]),
            fr["connector_id"] or "",
            fr["error_code"] or "",
            vec,                          # F — numeric Vendor Error Code (v3.2)
            fr["vendor_description"] or "",
            fr["status"] or "",
        ])

    # ── Build Utility Reads rows (v3.2) ───────────────────────────────────────
    utility_columns = [
        "Date",                 # A
        "Site",                 # B
        "Unit",                 # C (blank = whole-site meter)
        "Utility",              # D
        "Account #",            # E
        "Metered kWh",          # F
        "Dispensed kWh",        # G
        "Efficiency (%)",       # H
    ]
    utility_data: list[list] = []
    for ur in utility_rows:
        metered   = float(ur["metered_kwh"]) if ur["metered_kwh"] is not None else 0.0
        # Metered-only meters (no site mapping) have no dispensed side: blank cells
        dispensed = float(ur["dispensed_kwh"]) if ur["dispensed_kwh"] is not None else None
        eff = (
            round(dispensed / metered * 100.0, 1)
            if dispensed is not None and metered > 0 else ""
        )
        utility_data.append([
            ur["day"],                                     # A — native date cell
            ur["site_name"] or ur["display_name"] or "",   # site-less: display name
            ur["unit_name"] or "",
            ur["utility"],
            ur["account_number"],
            round(metered, 3),
            round(dispensed, 3) if dispensed is not None else "",
            eff,
        ])

    return SessionExport(
        session_columns, data_rows, fault_columns, fault_data, utility_columns, utility_data,
    )


def session_export_workbook(data: SessionExport):
    """The Export tab's workbook: Sessions, Vendor Faults, Utility Reads."""
    session_columns, data_rows = data.session_columns, data.session_rows
    fault_columns, fault_data = data.fault_columns, data.fault_rows
    utility_columns, utility_data = data.utility_columns, data.utility_rows

    # ── XLSX: three sheets (v3.2: CSV option removed) ─────────────────────────
    import openpyxl

    wb = openpyxl.Workbook()

    # Sheet 1 — Sessions
    ws1 = wb.active
    ws1.title = "Sessions"
    ws1.append(session_columns)
    for row in data_rows:
        ws1.append(row)
    # v3.2: format the two datetime columns (B=Start, C=End) as real dates.
    for col in ("B", "C"):
        for cell in ws1[col][1:]:   # skip header row
            cell.number_format = _XLSX_DT_FORMAT

    # Sheet 2 — Vendor Faults
    ws2 = wb.create_sheet(title="Vendor Faults")
    ws2.append(fault_columns)
    for row in fault_data:
        ws2.append(row)
    # v3.2: format the timestamp column (A) as a real date.
    for cell in ws2["A"][1:]:
        cell.number_format = _XLSX_DT_FORMAT

    # Sheet 3 — Utility Reads (v3.2)
    ws3 = wb.create_sheet(title="Utility Reads")
    ws3.append(utility_columns)
    for row in utility_data:
        ws3.append(row)
    # Date column (A) as a real date.
    for cell in ws3["A"][1:]:
        cell.number_format = "m/dd/yy"

    return wb


# ── Maintenance Activities export (v3.2) ──────────────────────────────────────


def _task_response(r) -> str:
    """Render a single PM task answer into one human-readable cell.

    Tasks vary by input_type: pass/fail, checkbox (completed), measurement, or
    free text. Pick whichever field the tech actually filled in.
    """
    if r["result_pass_fail"]:
        return str(r["result_pass_fail"])          # pass | fail | na
    if r["result_completed"] is not None:
        return "Completed" if r["result_completed"] else "Not completed"
    mv = r["result_measured_value"]
    if mv not in (None, ""):
        return str(mv)
    if r["result_text"]:
        return str(r["result_text"])
    return ""


@router.get("/maintenance")
async def export_maintenance(
    user: CurrentUser,
    start_date: str = Query(..., description="YYYY-MM-DD Alaska local"),
    end_date: str = Query(..., description="YYYY-MM-DD Alaska local"),
    station_id: list[str] | None = Query(None),
    format: str = Query("xlsx", pattern="^(xlsx)$"),  # xlsx only, mirrors sessions export
):
    """XLSX dump of PM/maintenance logs (header, every Q&A, parts) for warranty proof.

    EVSE scoping mirrors the sessions export exactly so a user can never reach PM
    logs for a unit they are not approved for in portal_users.allowed_evse_ids:

      • Non-admin → records are scoped to the intersection of their approved EVSEs
        and any chip selection (WHERE c.external_id = ANY(allowed)). Units with a
        NULL external_id (non-LynkWell, e.g. Terra184) can never match.
      • Admin (ADMIN_EMAIL / DEV_BYPASS) with no chip filter → no external_id
        restriction, so NULL-external_id units are included. When an admin DOES
        select chips, the same allowed-list filter applies.
    """
    is_admin = user.email == ADMIN_EMAIL or DEV_BYPASS_AUTH

    all_ids = get_all_station_ids()
    allowed = filter_evse_ids(all_ids, user.allowed_evse_ids)
    if station_id:
        allowed = [s for s in station_id if s in allowed]

    start_utc = (
        datetime.fromisoformat(f"{start_date}T00:00:00")
        .replace(tzinfo=_AK)
        .astimezone(timezone.utc)
    )
    end_utc = (
        datetime.fromisoformat(f"{end_date}T23:59:59")
        .replace(tzinfo=_AK)
        .astimezone(timezone.utc)
    )

    # Admins dumping everything (no chip filter) skip the external_id allowlist so
    # NULL-external_id units appear; everyone else is restricted to `allowed`.
    unrestricted = is_admin and not station_id

    async with acquire() as conn:
        if unrestricted:
            record_rows = await conn.fetch(
                """
                SELECT
                    mr.id::text AS id,
                    mr.record_timestamp,
                    mr.record_type,
                    mr.technician_name,
                    mr.onsite_hours,
                    mr.mobilized_hours,
                    mr.labor_rate,
                    mr.overall_result,
                    mr.firmware_version,
                    mr.work_description,
                    mr.additional_work_needed,
                    mr.planned_future_work,
                    c.external_id,
                    c.name AS charger_name,
                    s.name AS site_name
                FROM maintenance_records mr
                JOIN chargers c ON c.id = mr.charger_id
                LEFT JOIN sites s ON s.id = mr.site_id
                WHERE mr.record_timestamp >= $1
                  AND mr.record_timestamp <= $2
                ORDER BY mr.record_timestamp DESC
                """,
                start_utc, end_utc,
            )
        else:
            record_rows = await conn.fetch(
                """
                SELECT
                    mr.id::text AS id,
                    mr.record_timestamp,
                    mr.record_type,
                    mr.technician_name,
                    mr.onsite_hours,
                    mr.mobilized_hours,
                    mr.labor_rate,
                    mr.overall_result,
                    mr.firmware_version,
                    mr.work_description,
                    mr.additional_work_needed,
                    mr.planned_future_work,
                    c.external_id,
                    c.name AS charger_name,
                    s.name AS site_name
                FROM maintenance_records mr
                JOIN chargers c ON c.id = mr.charger_id
                LEFT JOIN sites s ON s.id = mr.site_id
                WHERE mr.record_timestamp >= $1
                  AND mr.record_timestamp <= $2
                  AND c.external_id = ANY($3::text[])
                ORDER BY mr.record_timestamp DESC
                """,
                start_utc, end_utc, allowed,
            )

        record_ids = [r["id"] for r in record_rows]

        # Task results + the question text they answer. Scoped to the records we
        # already authorised above, so there's no back-door to other units' Q&A.
        task_rows = []
        part_rows = []
        if record_ids:
            task_rows = await conn.fetch(
                """
                SELECT
                    tr.record_id::text AS record_id,
                    t.task_category,
                    t.task_order,
                    t.task_name,
                    t.unit_of_measure,
                    t.critical_fail,
                    tr.result_pass_fail,
                    tr.result_completed,
                    tr.result_measured_value,
                    tr.result_text,
                    tr.task_notes
                FROM pm_task_results tr
                LEFT JOIN pm_template_tasks t ON t.id = tr.task_id
                WHERE tr.record_id = ANY($1::uuid[])
                ORDER BY tr.record_id, t.task_order
                """,
                record_ids,
            )
            part_rows = await conn.fetch(
                """
                SELECT
                    record_id::text AS record_id,
                    part_name,
                    part_number,
                    action_taken,
                    notes,
                    quantity,
                    unit_cost,
                    warranty,
                    vendor,
                    invoice_number
                FROM maintenance_parts_replaced
                WHERE record_id = ANY($1::uuid[])
                ORDER BY record_id, part_name
                """,
                record_ids,
            )

    def _evse_label(external_id, charger_name) -> str:
        return display_name(external_id) if external_id else (charger_name or "")

    def _loc_label(external_id, site_name) -> str:
        return location_label(external_id) if external_id else (site_name or "")

    # When-the-work-was-done lookup per record, reused on the detail sheets.
    performed_at_by_id = {r["id"]: _ak_dt(r["record_timestamp"]) for r in record_rows}
    evse_by_id = {r["id"]: _evse_label(r["external_id"], r["charger_name"]) for r in record_rows}

    # ── Sheet 1: PM Logs (one row per log) ────────────────────────────────────
    log_columns = [
        "Log ID", "EVSE", "Location", "Record Type", "Technician",
        "Performed (AK)", "Onsite Hrs", "Mobilized Hrs", "Labor Rate ($/hr)", "Overall Result",
        "Firmware", "Work Description", "Additional Work Needed",
        "Planned Future Work",
    ]
    log_data: list[list] = []
    for r in record_rows:
        log_data.append([
            r["id"],
            _evse_label(r["external_id"], r["charger_name"]),
            _loc_label(r["external_id"], r["site_name"]),
            r["record_type"] or "",
            r["technician_name"] or "",
            _ak_dt(r["record_timestamp"]),
            float(r["onsite_hours"]) if r["onsite_hours"] is not None else "",
            float(r["mobilized_hours"]) if r["mobilized_hours"] is not None else "",
            float(r["labor_rate"] or 0),
            r["overall_result"] or "",
            r["firmware_version"] or "",
            r["work_description"] or "",
            "Yes" if r["additional_work_needed"] else "No",
            r["planned_future_work"] or "",
        ])

    # ── Sheet 2: Task Results (one row per question) ──────────────────────────
    task_columns = [
        "Log ID", "EVSE", "Performed (AK)", "Category", "Question",
        "Response", "Measured Value", "Unit", "Critical", "Notes",
    ]
    task_data: list[list] = []
    for tr in task_rows:
        rid = tr["record_id"]
        mv = tr["result_measured_value"]
        task_data.append([
            rid,
            evse_by_id.get(rid, ""),
            performed_at_by_id.get(rid),
            tr["task_category"] or "",
            tr["task_name"] or "",
            _task_response(tr),
            str(mv) if mv not in (None, "") else "",
            tr["unit_of_measure"] or "",
            "Yes" if tr["critical_fail"] else "",
            tr["task_notes"] or "",
        ])

    # ── Sheet 3: Parts Replaced (one row per part / material / service) ───────
    # Line Total is what the Year-End P&L counts: quantity × unit cost, zero
    # when the line is warranty-covered.
    part_columns = [
        "Log ID", "EVSE", "Performed (AK)", "Part Name", "Part Number",
        "Action Taken", "Notes", "Qty", "Unit Cost", "Warranty", "Line Total",
        "Vendor", "Invoice #",
    ]
    part_data: list[list] = []
    for p in part_rows:
        rid = p["record_id"]
        part_data.append([
            rid,
            evse_by_id.get(rid, ""),
            performed_at_by_id.get(rid),
            p["part_name"] or "",
            p["part_number"] or "",
            p["action_taken"] or "",
            p["notes"] or "",
            float(p["quantity"]) if p["quantity"] is not None else "",
            float(p["unit_cost"]) if p["unit_cost"] is not None else "",
            "Yes" if p["warranty"] else "No",
            (0.0 if p["warranty"] else round(float(p["quantity"]) * float(p["unit_cost"]), 2))
            if p["unit_cost"] is not None else "",
            p["vendor"] or "",
            p["invoice_number"] or "",
        ])

    import openpyxl

    wb = openpyxl.Workbook()

    ws1 = wb.active
    ws1.title = "PM Logs"
    ws1.append(log_columns)
    for row in log_data:
        ws1.append(row)
    for cell in ws1["F"][1:]:   # Performed (AK)
        cell.number_format = _XLSX_DT_FORMAT

    ws2 = wb.create_sheet(title="Task Results")
    ws2.append(task_columns)
    for row in task_data:
        ws2.append(row)
    for cell in ws2["C"][1:]:   # Performed (AK)
        cell.number_format = _XLSX_DT_FORMAT

    ws3 = wb.create_sheet(title="Parts Replaced")
    ws3.append(part_columns)
    for row in part_data:
        ws3.append(row)
    for cell in ws3["C"][1:]:   # Performed (AK)
        cell.number_format = _XLSX_DT_FORMAT

    filename = f"maintenance_{start_date}_to_{end_date}"
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}.xlsx"'},
    )
