"""KPB sales tax report: its quarter, sites, totals, workbook and routes."""

from datetime import date, datetime, timedelta

import pytest

from app import kpb_sales_tax as kpb
from app.deadline_logic import next_due_date
from tests.conftest import TEST_DATABASE_URL, make_client


@pytest.mark.parametrize("due, start, end", [
    (date(2027, 2, 1), date(2026, 10, 1), date(2026, 12, 31)),
    (date(2027, 5, 3), date(2027, 1, 1), date(2027, 3, 31)),   # May 1 is a Saturday
    (date(2027, 8, 2), date(2027, 4, 1), date(2027, 6, 30)),   # Aug 1 is a Sunday
    (date(2027, 11, 1), date(2027, 7, 1), date(2027, 9, 30)),
])
def test_quarter_for_due_date(due, start, end):
    assert kpb.quarter_for(due) == (start, end)


def test_every_kpb_due_date_covers_the_next_quarter_with_no_gaps():
    due, prev_end = date(2027, 2, 1), None
    for _ in range(12):
        start, end = kpb.quarter_for(due)
        if prev_end:
            assert start == prev_end + timedelta(days=1)
        prev_end = end
        due = next_due_date(due, "quarterly", 1, roll=True)


def test_labels():
    assert kpb.quarter_label(date(2026, 10, 1)) == "Q4 2026"
    assert kpb.file_stem(date(2027, 1, 1)) == "KPB Sales Tax 2027 Q1"


@pytest.mark.parametrize("site, yes", [
    ("Three Bears Cooper Landing", True),
    ("Moose Pass", True),
    ("Moose Pass Community Hall", True),
    ("Alyeska Tire Palmer", False),
    ("Glennallen", False),
    ("", False),
])
def test_kpb_sites_by_name(site, yes):
    assert kpb.is_kpb_site(site) is yes


def _row(status, site, revenue, dc=""):
    done = status == "Completed"
    return [status, datetime(2026, 11, 1, 10), "", "CL-A", site, 1, "CCS", "", "", "", "", "",
            "TAG", "Contactless" if done else "", revenue if done else "", "", dc]


ROWS = [
    _row("Completed", "Three Bears Cooper Landing", 20.10),
    _row("Completed", "Three Bears Cooper Landing", 5.25, "Review"),
    _row("Failed Start", "Three Bears Cooper Landing", None),
    _row("Completed", "Moose Pass", 10.00),
    _row("Completed", "Moose Pass", ""),   # no price: counts, adds nothing
]


def test_totals_by_site():
    assert kpb.totals(ROWS) == {
        "completed_sessions": 4,
        "revenue": 35.35,
        "by_site": [
            {"site": "Moose Pass", "completed_sessions": 2, "revenue": 10.0},
            {"site": "Three Bears Cooper Landing", "completed_sessions": 2, "revenue": 25.35},
        ],
    }


def _export(rows=ROWS):
    from app.routers.export import SessionExport
    cols = [f"col{i}" for i in range(1, 18)]
    cols[0], cols[4], cols[14] = "Status", "Location", "Revenue (USD)"
    return SessionExport(cols, [list(r) for r in rows], ["Timestamp (AK)"], [["x"]], ["Date"], [["y"]])


def test_workbook_is_sessions_only():
    wb = kpb.build_workbook(_export())
    assert wb.sheetnames == ["Sessions"]
    ws = wb["Sessions"]
    assert ws.max_row == 6 and ws.max_column == 17
    assert ws["O2"].value == 20.10 and ws["E5"].value == "Moose Pass"
    assert ws.freeze_panes == "A2" and ws.auto_filter.ref == "A1:Q6"


# ── Routes (throwaway Postgres) ───────────────────────────────────────────────

db_only = pytest.mark.skipif(not TEST_DATABASE_URL, reason="TEST_DATABASE_URL not set")


@pytest.fixture
def staff(db, monkeypatch):
    from app.routers import export

    calls = []

    async def fake_collect(user, start_date, end_date, station_id):
        calls.append((start_date, end_date, station_id))
        return _export()

    monkeypatch.setattr(export, "collect_session_export", fake_collect)
    monkeypatch.setattr(kpb, "station_ids", lambda: ["as_cl_a", "as_mp"])
    monkeypatch.setattr(kpb, "sites", lambda stations: ["Moose Pass", "Three Bears Cooper Landing"])
    db.execute("DELETE FROM admin_deadlines")
    with make_client("kris.hall@rechargealaska.net") as c:
        c.calls = calls
        yield c


def _seed(db):
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    db.execute((root / "app/seeds/20261121_recurring_deadlines.sql").read_text())
    seed = (root / "app/seeds/20261206_kpb_sales_tax_report.sql").read_text()
    db.execute(seed)
    db.execute(seed)  # re-running changes nothing


def _kpb_item(staff):
    items = staff.get("/api/admin/deadlines").json()["items"]
    return next(i for i in items if i["title"] == "KPB sales tax return (quarterly)")


@db_only
def test_seed_attaches_the_report_to_kpb_only(staff, db):
    _seed(db)
    items = staff.get("/api/admin/deadlines").json()["items"]
    assert {i["title"]: i["report_kind"] for i in items if i["report_kind"]} == {
        "KPB sales tax return (quarterly)": "kpb_sales_tax"}


@db_only
def test_period_without_totals_skips_the_session_query(staff, db):
    _seed(db)
    it = _kpb_item(staff)
    s = staff.get(f"/api/admin/deadlines/{it['id']}/report/summary?totals=false").json()
    assert (s["quarter_label"], s["period_start"], s["period_end"], s["filename"], s["totals"]) == (
        "Q4 2026", "2026-10-01", "2026-12-31", "KPB Sales Tax 2026 Q4.xlsx", None)
    assert s["filing_url"] == "https://salestax.kpb.us/"  # the seeded deadline's link
    assert staff.calls == []


@db_only
def test_totals_and_workbook(staff, db):
    _seed(db)
    it = _kpb_item(staff)
    s = staff.get(f"/api/admin/deadlines/{it['id']}/report/summary").json()
    assert s["totals"]["revenue"] == 35.35 and s["totals"]["completed_sessions"] == 4
    assert staff.calls == [("2026-10-01", "2026-12-31", ["as_cl_a", "as_mp"])]
    x = staff.get(f"/api/admin/deadlines/{it['id']}/report")
    assert x.status_code == 200
    assert 'filename="KPB Sales Tax 2026 Q4.xlsx"' in x.headers["content-disposition"]
    import io, openpyxl
    assert openpyxl.load_workbook(io.BytesIO(x.content)).sheetnames == ["Sessions"]


@db_only
def test_next_quarter_keeps_the_report(staff, db):
    _seed(db)
    it = _kpb_item(staff)
    nxt = staff.post(f"/api/admin/deadlines/{it['id']}/complete").json()["next"]
    assert nxt["due_date"] == "2027-05-03" and nxt["report_kind"] == "kpb_sales_tax"
    s = staff.get(f"/api/admin/deadlines/{nxt['id']}/report/summary?totals=false").json()
    assert (s["period_start"], s["period_end"]) == ("2027-01-01", "2027-03-31")
