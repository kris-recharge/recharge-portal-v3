"""Alyeska Tire passthrough: its due date, totals, workbook and deadline routes.

The workbook is checked against the one built by hand for November 2026
("Alyeska Tire 202611.xlsx"): same sheets, same summary cells, same fee columns.
"""

from datetime import date, datetime, timedelta

import psycopg
import pytest

from app import passthrough
from app.deadline_logic import next_due_date
from tests.conftest import TEST_DATABASE_URL, make_client

ALYESKA = passthrough.REPORTS["alyeska_passthrough"]


# ── Due date: end of month + 7 calendar days ──────────────────────────────────

def _eom_plus_7(year: int, month: int) -> date:
    nxt = date(year + month // 12, month % 12 + 1, 1)
    return nxt - timedelta(days=1) + timedelta(days=7)


def test_monthly_on_the_7th_is_end_of_month_plus_7_days():
    due = date(2026, 12, 7)
    for _ in range(26):  # through two Februaries, one a leap year (2028)
        start, end = passthrough.usage_month(due)
        assert due == end + timedelta(days=7) == _eom_plus_7(start.year, start.month)
        nxt = next_due_date(due, "monthly", 7, roll=False)
        assert nxt.day == 7
        due = nxt


@pytest.mark.parametrize("due, start, end", [
    (date(2026, 12, 7), date(2026, 11, 1), date(2026, 11, 30)),
    (date(2027, 1, 7), date(2026, 12, 1), date(2026, 12, 31)),
    (date(2028, 3, 7), date(2028, 2, 1), date(2028, 2, 29)),
])
def test_usage_month_is_the_month_before(due, start, end):
    assert passthrough.usage_month(due) == (start, end)


def test_file_name_matches_hand_built_files():
    assert passthrough.file_stem(ALYESKA, date(2026, 11, 1)) == "Alyeska Tire 202611"


# ── November 2026, as exported and as built by hand ───────────────────────────

def _row(status, start, revenue, auth="App"):
    """An export Sessions row, A–Q (Q is the export's "Double Charge?")."""
    done = status == "Completed"
    return [
        status, start, start + timedelta(minutes=30) if done else "", "AT Charger #1",
        "Alyeska Tire Palmer", 2, "CCS", 40.0 if done else "", 20.0 if done else "",
        30.0 if done else "", "10%" if done else "", "40%" if done else "", "TAG",
        auth if done else "", revenue if done else "", "VID:280FEBC1C23B", "",
    ]


NOV = [
    _row("Completed", datetime(2026, 11, 30, 15, 51), 14.2),
    _row("Failed Start", datetime(2026, 11, 30, 15, 45), None),
    _row("Failed Start", datetime(2026, 11, 27, 11, 16), None),
    _row("Completed", datetime(2026, 11, 27, 10, 18), 5.88),
    _row("Completed", datetime(2026, 11, 24, 18, 38), 16.76),
    _row("Failed Start", datetime(2026, 11, 13, 6, 18), None),
    _row("Completed", datetime(2026, 11, 1, 10, 5), 41.55),
    _row("Failed Start", datetime(2026, 11, 1, 9, 59), None),
]


def _export(rows=NOV):
    from app.routers.export import SessionExport
    cols = [f"col{i}" for i in range(1, 18)]
    cols[0], cols[14], cols[16] = "Status", "Revenue (USD)", "Double Charge?"
    return SessionExport(cols, [list(r) for r in rows], ["Timestamp (AK)"], [], ["Date"], [])


def test_totals_match_the_hand_built_november_report():
    assert passthrough.totals(ALYESKA, NOV) == {
        "completed_sessions": 4,
        "gross": 78.39,
        "returned": 0.0,
        "ocpp_fees": 3.92,    # 78.39 × 5%   = 3.9195
        "stripe_fees": 2.74,  # 78.39 × 3.5% = 2.74365
        "net": 71.73,         # 78.39 × 91.5% = 71.72685
    }


def test_no_sessions_is_zero_not_an_error():
    assert passthrough.totals(ALYESKA, [])["net"] == 0.0


def test_workbook_matches_the_hand_built_layout():
    wb = passthrough.build_workbook(ALYESKA, _export(), date(2026, 11, 1), date(2026, 11, 30))
    assert wb.sheetnames == ["2026-Nov Summary", "Sessions", "Vendor Faults", "Utility Reads"]
    assert wb.active.title == "2026-Nov Summary"

    s = wb["2026-Nov Summary"]
    assert [(s[f"B{r}"].value, s[f"C{r}"].value) for r in range(15, 24)] == [
        ("Client", "Alyeska Tire"),
        ("Start Date", datetime(2026, 11, 1)),
        ("End Date", datetime(2026, 11, 30)),
        ("Count", '=COUNTIF(Sessions!A:A,"Completed")'),
        ("Gross Revenue", '=SUMIFS(Sessions!O:O,Sessions!A:A,"Completed")'),
        ("Total Returned", 0),
        ("OCPP Processing Fees", '=SUMIFS(Sessions!Q:Q,Sessions!A:A,"Completed")'),
        ("Stripe Fees", '=SUMIFS(Sessions!R:R,Sessions!A:A,"Completed")'),
        ("Net Revenue", '=SUMIFS(Sessions!S:S,Sessions!A:A,"Completed")-C20'),
    ]
    assert s["C16"].number_format == "dd/mmm/yyyy"
    assert s["C23"].number_format == '"$"#,##0.00'
    assert s["B15"].fill.fgColor.rgb.endswith("002060") and s["C15"].font.b
    assert s["B19"].fill.fgColor.rgb.endswith("FFFFFF")
    assert s["B20"].fill.fgColor.rgb.endswith("DDD9C3")
    assert len(s._images) == 1
    logo = s._images[0]
    assert logo.anchor == "B3"
    assert (logo.width, logo.height) == (208, 199)

    ws = wb["Sessions"]
    assert [ws.cell(1, c).value for c in range(15, 20)] == [
        "Revenue (USD)", "col16", "OCPP Processing Fee", "Stripe Fee", "Payout Revenue",
    ]
    assert ws.max_column == 19  # "Double Charge?" is gone
    assert (ws["Q2"].value, ws["R2"].value, ws["S2"].value) == ("=O2*0.05", "=O2*0.035", "=O2-SUM(Q2:R2)")
    assert ws["S9"].value == "=O9-SUM(Q9:R9)"
    # Blank cells are empty, not "", so a failed start's fee is 0, not #VALUE!.
    assert ws["O3"].value is None and ws["C3"].value is None
    assert ws["B2"].number_format == "m/dd/yy h:mm:ss"
    assert ws["Q1"].comment.text == "OCPP Processing fee = 5%"
    assert ws["R1"].comment.text == "Stripe distribution service fee = 3.5%"


def test_logo_survives_a_save_and_reload(tmp_path):
    import openpyxl
    wb = passthrough.build_workbook(ALYESKA, _export(), date(2026, 11, 1), date(2026, 11, 30))
    wb.save(tmp_path / "r.xlsx")
    again = openpyxl.load_workbook(tmp_path / "r.xlsx")
    (logo,) = again["2026-Nov Summary"]._images
    assert (logo.anchor._from.col, logo.anchor._from.row) == (1, 2)  # B3, zero-based


# ── Deadline routes (throwaway Postgres) ──────────────────────────────────────

db_only = pytest.mark.skipif(not TEST_DATABASE_URL, reason="TEST_DATABASE_URL not set")


@pytest.fixture
def staff(db, monkeypatch):
    from app.routers import deadlines, export

    async def fake_collect(user, start_date, end_date, station_id):
        assert (start_date, end_date) == ("2026-11-01", "2026-11-30")
        assert station_id == ["as_alyeska"]
        return _export()

    monkeypatch.setattr(export, "collect_session_export", fake_collect)
    monkeypatch.setattr(passthrough, "site_station_ids", lambda report: ["as_alyeska"])
    monkeypatch.setattr(deadlines, "display_name", lambda sid: "AT Charger #1")
    db.execute("DELETE FROM admin_deadlines")
    with make_client("kris.hall@rechargealaska.net") as c:
        yield c


def _seed(db):
    from pathlib import Path
    seed = (Path(__file__).resolve().parents[1] / "app/seeds/20261206_alyeska_passthrough.sql").read_text()
    db.execute(seed)
    db.execute(seed)  # re-running adds nothing


@db_only
def test_seed_makes_one_monthly_item_due_the_7th(staff, db):
    _seed(db)
    items = staff.get("/api/admin/deadlines").json()["items"]
    assert len(items) == 1
    it = items[0]
    assert (it["title"], it["due_date"], it["action_date"]) == (
        "Alyeska Tire passthrough", "2026-12-07", "2026-12-07")
    assert (it["recurrence"], it["anchor_day"], it["roll_to_business_day"], it["lead_business_days"]) == (
        "monthly", 7, False, 0)
    assert it["report_kind"] == "alyeska_passthrough" and it["amount"] is None
    assert "accounting@alyeskatire.com" in it["notes"] and "bethany@alyeskatire.com" in it["notes"]


@db_only
def test_report_summary_and_workbook(staff, db):
    _seed(db)
    it = staff.get("/api/admin/deadlines").json()["items"][0]
    r = staff.get(f"/api/admin/deadlines/{it['id']}/report/summary")
    assert r.status_code == 200, r.text
    s = r.json()
    assert (s["month_label"], s["filename"], s["net"], s["completed_sessions"]) == (
        "November 2026", "Alyeska Tire 202611.xlsx", 71.73, 4)
    assert s["evses"] == ["AT Charger #1"]
    assert [x["email"] for x in s["recipients"]] == ["accounting@alyeskatire.com", "bethany@alyeskatire.com"]

    x = staff.get(f"/api/admin/deadlines/{it['id']}/report")
    assert x.status_code == 200
    assert 'filename="Alyeska Tire 202611.xlsx"' in x.headers["content-disposition"]
    import io, openpyxl
    assert openpyxl.load_workbook(io.BytesIO(x.content)).sheetnames[0] == "2026-Nov Summary"


@db_only
def test_next_month_keeps_the_report_but_not_the_amount(staff, db):
    _seed(db)
    it = staff.get("/api/admin/deadlines").json()["items"][0]
    assert staff.patch(f"/api/admin/deadlines/{it['id']}", json={"amount": 71.73}).json()["amount"] == 71.73
    nxt = staff.post(f"/api/admin/deadlines/{it['id']}/complete").json()["next"]
    assert nxt["due_date"] == "2027-01-07"
    assert nxt["report_kind"] == "alyeska_passthrough" and nxt["amount"] is None
    nxt2 = staff.post(f"/api/admin/deadlines/{nxt['id']}/complete").json()["next"]
    assert nxt2["due_date"] == "2027-02-07"


@db_only
def test_other_recurring_amounts_still_carry_forward(staff):
    r = staff.post("/api/admin/deadlines", json={
        "title": "Lease", "category": "payable", "due_date": "2027-01-01",
        "recurrence": "yearly", "amount": 1200,
    }).json()
    assert staff.post(f"/api/admin/deadlines/{r['id']}/complete").json()["next"]["amount"] == 1200


@db_only
def test_deadline_without_a_report_is_404(staff):
    r = staff.post("/api/admin/deadlines", json={
        "title": "x", "category": "payable", "due_date": "2027-01-01"}).json()
    assert staff.get(f"/api/admin/deadlines/{r['id']}/report/summary").status_code == 404
    assert staff.get(f"/api/admin/deadlines/{r['id']}/report").status_code == 404


@db_only
def test_report_routes_are_staff_only(db):
    some_id = "00000000-0000-0000-0000-000000000000"
    with make_client("someone@aidea.org") as c:
        assert c.get(f"/api/admin/deadlines/{some_id}/report").status_code == 403
        assert c.get(f"/api/admin/deadlines/{some_id}/report/summary").status_code == 403


@db_only
def test_report_kind_is_checked(db):
    with pytest.raises(psycopg.errors.CheckViolation):
        db.execute("INSERT INTO admin_deadlines (title, category, due_date, report_kind) "
                   "VALUES ('x', 'payable', '2027-01-01', 'nope')")
