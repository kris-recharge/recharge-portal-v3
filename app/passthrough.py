"""Site-host passthrough reports: what ReCharge owes a host for a month of charging.

The first (and so far only) one is Alyeska Tire. Drivers pay ReCharge for
sessions on AT Charger #1 at Alyeska Tire Palmer; at the end of each month
ReCharge passes the revenue through to Alyeska Tire, less the OCPP platform's
processing fee and Stripe's card fee, by Wells Fargo check. Its Admin →
Deadlines item (report_kind 'alyeska_passthrough') is due the 7th: the end of
the month plus 7 calendar days.

The workbook copies the one Kris built by hand each month ("Alyeska Tire
202611.xlsx"): a summary sheet first, then the Export tab's Sessions, Vendor
Faults and Utility Reads sheets for the site, with three fee columns in Q–S of
Sessions in place of the export's internal "Double Charge?" column. Totals are
Excel formulas over the Sessions sheet, so a row edited by hand (a refund, a
corrected amount) flows into the summary; the JSON summary computes the same
numbers in Python for the deadline card.
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from openpyxl.comments import Comment
from openpyxl.drawing.image import Image
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

from .constants import get_all_station_ids, location_label


@dataclass(frozen=True)
class PassthroughReport:
    kind: str
    client: str             # as written on the summary sheet and in the file name
    site: str               # every charger at this site (sites.name) is included
    ocpp_fee_rate: Decimal  # OCPP platform processing fee, share of revenue
    stripe_fee_rate: Decimal
    recipients: tuple[tuple[str, str], ...]  # (name, email)
    payment: str


REPORTS: dict[str, PassthroughReport] = {
    "alyeska_passthrough": PassthroughReport(
        kind="alyeska_passthrough",
        client="Alyeska Tire",
        site="Alyeska Tire Palmer",
        ocpp_fee_rate=Decimal("0.05"),
        stripe_fee_rate=Decimal("0.035"),
        recipients=(
            ("Accounting", "accounting@alyeskatire.com"),
            ("Bethany Wortham", "bethany@alyeskatire.com"),
        ),
        payment="Wells Fargo bank check",
    ),
}


# ── Period ────────────────────────────────────────────────────────────────────

def usage_month(due: date) -> tuple[date, date]:
    """The month a passthrough payment covers: the calendar month before the
    month it is due in (due Dec 7 2026 → Nov 1–30 2026)."""
    y, m = (due.year, due.month - 1) if due.month > 1 else (due.year - 1, 12)
    return date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])


def file_stem(report: PassthroughReport, start: date) -> str:
    """'Alyeska Tire 202611', the name of the hand-built files."""
    return f"{report.client} {start:%Y%m}"


def site_station_ids(report: PassthroughReport) -> list[str]:
    return [sid for sid in get_all_station_ids() if location_label(sid) == report.site]


# ── Totals (mirrors the summary sheet's formulas) ─────────────────────────────

# Sessions sheet columns, 1-based, as the export writes them.
COL_STATUS = 1    # A
COL_REVENUE = 15  # O
COL_DOUBLE = 17   # Q in the export: "Double Charge?", replaced in the report


def _money(v: Decimal) -> float:
    return float(v.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def totals(report: PassthroughReport, session_rows: list[list]) -> dict:
    """Completed sessions only, like the sheet's SUMIFS. Fees are taken per
    session and summed unrounded, as Excel does, then rounded once."""
    completed = [r for r in session_rows if r[COL_STATUS - 1] == "Completed"]
    gross = sum((Decimal(str(r[COL_REVENUE - 1] or 0)) for r in completed), Decimal(0))
    ocpp = gross * report.ocpp_fee_rate
    stripe = gross * report.stripe_fee_rate
    return {
        "completed_sessions": len(completed),
        "gross": _money(gross),
        "returned": 0.0,
        "ocpp_fees": _money(ocpp),
        "stripe_fees": _money(stripe),
        "net": _money(gross - ocpp - stripe),
    }


# ── Workbook ──────────────────────────────────────────────────────────────────

_NAVY = PatternFill("solid", fgColor="002060")
_WHITE = PatternFill("solid", fgColor="FFFFFF")
# The hand-built file's "Background 2, darker 10%": its theme's EEECE1 at -10%.
_GREY = PatternFill("solid", fgColor="DDD9C3")
_THIN = Side(style="thin")
_BOX = Border(left=_THIN, right=_THIN, top=_THIN, bottom=_THIN)
_MONEY = '"$"#,##0.00'


# ReChargeLogo_REVA.png, scaled to 600 px wide (the original is 2399 px and
# would add half a megabyte to every report). Placed at B3, the size it is in
# the hand-built file (2.06" × 1.97").
LOGO = Path(__file__).resolve().parent / "assets" / "recharge_logo.png"
_LOGO_PX = (208, 199)


def _rate_text(rate: Decimal) -> str:
    return format(rate.normalize(), "f")  # Decimal("0.050") → "0.05"


def _pct_text(rate: Decimal) -> str:
    return format((rate * 100).normalize(), "f") + "%"  # Decimal("0.035") → "3.5%"


def add_fee_columns(report: PassthroughReport, ws) -> None:
    """Sessions sheet: Q–S become OCPP fee, Stripe fee and payout per row."""
    ocpp, stripe = _rate_text(report.ocpp_fee_rate), _rate_text(report.stripe_fee_rate)
    ws.delete_cols(COL_DOUBLE)
    for col, title in ((17, "OCPP Processing Fee"), (18, "Stripe Fee"), (19, "Payout Revenue")):
        ws.cell(row=1, column=col, value=title)
    ws["Q1"].comment = Comment(f"OCPP Processing fee = {_pct_text(report.ocpp_fee_rate)}", "ReCharge Alaska")
    ws["R1"].comment = Comment(
        f"Stripe distribution service fee = {_pct_text(report.stripe_fee_rate)}", "ReCharge Alaska")
    for r in range(2, ws.max_row + 1):
        # The export writes "" for an empty cell, and ""*0.05 is #VALUE! in Excel.
        for cell in ws[r]:
            if cell.value == "":
                cell.value = None
        ws.cell(row=r, column=17, value=f"=O{r}*{ocpp}").number_format = _MONEY
        ws.cell(row=r, column=18, value=f"=O{r}*{stripe}").number_format = _MONEY
        ws.cell(row=r, column=19, value=f"=O{r}-SUM(Q{r}:R{r})").number_format = _MONEY
    ws.column_dimensions["A"].width = 16.66
    for col in ("Q", "R", "S"):
        ws.column_dimensions[col].width = 14


def add_summary_sheet(report: PassthroughReport, wb, start: date, end: date) -> None:
    """First sheet, laid out like the hand-built one: B15:C23."""
    ws = wb.create_sheet(title=f"{start:%Y-%b} Summary", index=0)
    wb.active = 0
    ws.column_dimensions["B"].width = 20.83
    ws.column_dimensions["C"].width = 14.16
    logo = Image(str(LOGO))
    logo.width, logo.height = _LOGO_PX
    ws.add_image(logo, "B3")

    completed = 'Sessions!A:A,"Completed"'
    rows = [
        ("Client", report.client, None),
        ("Start Date", datetime(start.year, start.month, start.day), "dd/mmm/yyyy"),
        ("End Date", datetime(end.year, end.month, end.day), "dd/mmm/yyyy"),
        ("Count", f"=COUNTIF({completed})", None),
        ("Gross Revenue", f"=SUMIFS(Sessions!O:O,{completed})", _MONEY),
        # Refunds aren't in the dashboard's data: type one in and Net follows.
        ("Total Returned", 0, _MONEY),
        ("OCPP Processing Fees", f"=SUMIFS(Sessions!Q:Q,{completed})", _MONEY),
        ("Stripe Fees", f"=SUMIFS(Sessions!R:R,{completed})", _MONEY),
        ("Net Revenue", f"=SUMIFS(Sessions!S:S,{completed})-C20", _MONEY),
    ]
    for i, (label, value, fmt) in enumerate(rows):
        r = 15 + i
        header = r <= 18
        fill = _NAVY if header else (_GREY if r % 2 == 0 else _WHITE)
        font = Font(name="Aptos", size=12, color="FFFFFF" if header else "000000")
        b, c = ws.cell(row=r, column=2, value=label), ws.cell(row=r, column=3, value=value)
        for cell in (b, c):
            cell.fill, cell.font, cell.border = fill, font, _BOX
        if fmt:
            c.number_format = fmt
        if r == 15:
            c.font = Font(name="Aptos", size=12, color="FFFFFF", bold=True)
            c.alignment = Alignment(horizontal="center")


def build_workbook(report: PassthroughReport, data, start: date, end: date):
    """`data` is the SessionExport for the site and month."""
    from .routers.export import session_export_workbook

    wb = session_export_workbook(data)
    add_fee_columns(report, wb["Sessions"])
    add_summary_sheet(report, wb, start, end)
    return wb
