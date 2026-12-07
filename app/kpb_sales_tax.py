"""KPB sales tax: the quarter's charging sessions at Kenai Peninsula Borough sites.

A data dump for filing the quarterly return, attached to the "KPB sales tax
return (quarterly)" deadline (report_kind 'kpb_sales_tax'): the Export tab's
Sessions sheet for every charger at a KPB site, with the revenue collected per
session. No vendor faults, no utility reads, and no tax math yet: the rate goes
from 3.0% to 3.5% on 2027-01-01, and the return itself is still filled in by hand.

KPB sites are found by name, since sites carry no borough: Three Bears Cooper
Landing now, and Moose Pass once it's registered under a name containing
"Moose Pass".
"""

from __future__ import annotations

from datetime import date, timedelta

from .constants import get_all_station_ids, location_label

KIND = "kpb_sales_tax"

# Where the return is filed and paid (KPB's online sales tax portal).
FILING_URL = "https://salestax.kpb.us/"

# Case-insensitive pieces of a sites.name that put the site in the borough.
KPB_SITE_NAMES = ("Cooper Landing", "Moose Pass")

COL_STATUS = 1    # A
COL_LOCATION = 5  # E
COL_REVENUE = 15  # O


def quarter_for(due: date) -> tuple[date, date]:
    """The calendar quarter a return due on `due` covers.

    KPB's return is due the 1st of the second month after the quarter (Q4 →
    Feb 1, Q1 → May 1), moved to the next business day on a weekend or holiday
    (May 3 2027). So: the last quarter that ended before the month before the
    due month. Feb 1 2027 → Oct 1–Dec 31 2026; May 3 2027 → Jan 1–Mar 31 2027.
    """
    prev_month = date(due.year, due.month, 1) - timedelta(days=1)  # in the month before
    q_start_month = (prev_month.month - 1) // 3 * 3 + 1
    this_q = date(prev_month.year, q_start_month, 1)
    end = this_q - timedelta(days=1)
    start = date(end.year, end.month - 2, 1)
    return start, end


def quarter_label(start: date) -> str:
    return f"Q{(start.month - 1) // 3 + 1} {start.year}"


def file_stem(start: date) -> str:
    """'KPB Sales Tax 2026 Q4'."""
    return f"KPB Sales Tax {start.year} Q{(start.month - 1) // 3 + 1}"


def is_kpb_site(site: str) -> bool:
    s = site.lower()
    return any(name.lower() in s for name in KPB_SITE_NAMES)


def station_ids() -> list[str]:
    return [sid for sid in get_all_station_ids() if is_kpb_site(location_label(sid))]


def sites(stations: list[str]) -> list[str]:
    return sorted({location_label(s) for s in stations})


def totals(session_rows: list[list]) -> dict:
    """Completed sessions and the revenue column (O) summed, overall and per site."""
    by_site: dict[str, dict] = {}
    total = 0.0
    count = 0
    for r in session_rows:
        if r[COL_STATUS - 1] != "Completed":
            continue
        rev = float(r[COL_REVENUE - 1] or 0)
        site = by_site.setdefault(r[COL_LOCATION - 1], {"completed_sessions": 0, "revenue": 0.0})
        site["completed_sessions"] += 1
        site["revenue"] += rev
        count += 1
        total += rev
    return {
        "completed_sessions": count,
        "revenue": round(total, 2),
        "by_site": [
            {"site": name, "completed_sessions": v["completed_sessions"], "revenue": round(v["revenue"], 2)}
            for name, v in sorted(by_site.items())
        ],
    }


def build_workbook(data):
    """The Export tab's Sessions sheet alone, with a filter row and frozen header."""
    from .routers.export import session_export_workbook

    wb = session_export_workbook(data)
    for name in ("Vendor Faults", "Utility Reads"):
        del wb[name]
    ws = wb["Sessions"]
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
    return wb
