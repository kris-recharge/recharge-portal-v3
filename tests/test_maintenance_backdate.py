"""Backdated maintenance records: POST /api/maintenance/records with performed_at."""

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from fastapi import HTTPException

from app.routers.maintenance import _parse_performed_at
from tests.conftest import TEST_DATABASE_URL

AK = ZoneInfo("America/Anchorage")


# ── Parsing (no DB) ───────────────────────────────────────────────────────────

def test_missing_means_server_now():
    assert _parse_performed_at(None) is None
    assert _parse_performed_at("") is None


def test_naive_value_is_alaska_time():
    dt = _parse_performed_at("2026-11-20T14:30")
    assert dt == datetime(2026, 11, 20, 14, 30, tzinfo=AK)
    assert dt.astimezone(timezone.utc) == datetime(2026, 11, 20, 23, 30, tzinfo=timezone.utc)


def test_explicit_offset_is_kept():
    dt = _parse_performed_at("2026-11-20T14:30:00+00:00")
    assert dt == datetime(2026, 11, 20, 14, 30, tzinfo=timezone.utc)


def test_future_is_rejected_but_small_skew_allowed():
    soon = (datetime.now(AK) + timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M")
    assert _parse_performed_at(soon) is not None
    later = (datetime.now(AK) + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M")
    with pytest.raises(HTTPException) as e:
        _parse_performed_at(later)
    assert e.value.status_code == 400


def test_garbage_is_rejected():
    with pytest.raises(HTTPException) as e:
        _parse_performed_at("last tuesday")
    assert e.value.status_code == 400


# ── Insert (throwaway Postgres) ───────────────────────────────────────────────

_SCHEMA = """
DROP TABLE IF EXISTS maintenance_parts_replaced, pm_task_results, maintenance_records,
                     chargers, unit_types CASCADE;
CREATE TABLE unit_types (id uuid PRIMARY KEY, hyperdoc_required boolean NOT NULL DEFAULT false);
CREATE TABLE chargers (id uuid PRIMARY KEY, external_id text, site_id uuid, unit_type_id uuid);
CREATE TABLE maintenance_records (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    charger_id uuid NOT NULL REFERENCES chargers(id), site_id uuid,
    record_timestamp timestamptz NOT NULL DEFAULT NOW(),
    record_type text NOT NULL, pm_template_id uuid, pm_template_version text,
    overall_result text, firmware_version text, technician_name text NOT NULL,
    technician_user_id uuid, work_description text, onsite_hours numeric, mobilized_hours numeric,
    additional_work_needed boolean NOT NULL DEFAULT false, planned_future_work text,
    hyperdoc_required boolean NOT NULL DEFAULT false, created_by uuid,
    labor_rate numeric(10,2) NOT NULL DEFAULT 0,
    created_at timestamptz NOT NULL DEFAULT NOW());
CREATE TABLE pm_task_results (id uuid PRIMARY KEY DEFAULT gen_random_uuid(), record_id uuid,
    task_id uuid, result_pass_fail text, result_completed boolean, result_measured_value text,
    result_text text, task_notes text);
CREATE TABLE maintenance_parts_replaced (id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    record_id uuid, part_name text, part_number text, action_taken text, notes text,
    quantity numeric, unit_cost numeric, warranty boolean, vendor text, invoice_number text);
INSERT INTO chargers (id, external_id) VALUES ('11111111-1111-1111-1111-111111111111', 'veefil-1');
"""

CHARGER = "11111111-1111-1111-1111-111111111111"


@pytest.fixture(scope="module")
def client():
    if not TEST_DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL not set")
    import psycopg
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app import db as app_db
    from app.auth import PortalUser, get_current_user
    from app.routers import maintenance

    with psycopg.connect(TEST_DATABASE_URL, autocommit=True) as conn:
        conn.execute(_SCHEMA)
    app_db._pool = None
    app = FastAPI()
    app.include_router(maintenance.router)
    app.dependency_overrides[get_current_user] = lambda: PortalUser(
        email="kris.hall@rechargealaska.net",
        user_id="00000000-0000-0000-0000-0000000000aa", allowed_evse_ids=None,
    )
    with TestClient(app) as c:
        yield c


def _submit(client, **kw):
    body = {"charger_id": CHARGER, "record_type": "repair", "technician_name": "Kris Hall",
            "work_description": "CCR repair", "additional_work_needed": False,
            "task_results": [], "parts": [], **kw}
    return client.post("/api/maintenance/records", json=body)


def test_backdated_record_keeps_entry_time_for_audit(client):
    r = _submit(client, performed_at="2026-11-14T09:15")
    assert r.status_code == 201, r.text
    assert datetime.fromisoformat(r.json()["record_timestamp"]) == datetime(2026, 11, 14, 9, 15, tzinfo=AK)

    # created_at is the real entry time; the history shows "Logged later" from it.
    import psycopg
    with psycopg.connect(TEST_DATABASE_URL) as conn:
        created_at, = conn.execute(
            "SELECT created_at FROM maintenance_records WHERE id = %s", (r.json()["id"],)).fetchone()
    assert datetime.now(timezone.utc) - created_at < timedelta(minutes=1)


def test_omitted_uses_now(client):
    r = _submit(client)
    assert r.status_code == 201, r.text
    ts = datetime.fromisoformat(r.json()["record_timestamp"])
    assert abs(datetime.now(timezone.utc) - ts) < timedelta(minutes=1)


def test_future_rejected_by_api(client):
    later = (datetime.now(AK) + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M")
    r = _submit(client, performed_at=later)
    assert r.status_code == 400
