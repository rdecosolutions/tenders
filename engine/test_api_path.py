"""
Regression tests for the JSON-API collector.

test_no_phantoms.py only ever exercised the retired HTML scraper's path, so
every defect below shipped green: portal_id was silently dropped on update,
a degraded reply wiped a tender's value and dates, "NA" reached the page as
"₹NA", and a numeric value aborted the whole poll.

Offline. No network, no Playwright.

    python3 engine/test_api_path.py
"""

from __future__ import annotations

import pathlib
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import store                                            # noqa: E402
from portal_api import PortalError, _cash, to_row       # noqa: E402


def _detail(**over):
    d = {
        "tenderDetails": {
            "tenderId": "2026_MAWS_1_1", "tenderRefNo": "REF/1",
            "tenderTitle": "Construction of drain", "orgChain": "MAWS||Erode Corporation",
        },
        "tenderOtherInfo": {
            "tenderBasicDetails": {"tenderType": "Open Tender", "tenderCategory": "Works"},
            "tenderWorkItemDetails": {
                "workDescription": "Construction of drain", "tenderValue": "9,41,500",
                "location": "Erode", "pincode": 638001, "bidValidity": 90,
                "periodOfWork": "90", "tenderClass": "I", "preQualDetails": "See docs",
            },
            "tenderCriticalDates": {
                "publishDate": "01-Dec-2026 10:00 AM",
                "bidSubStartDate": "02-Dec-2026 10:00 AM",
                "bidSubEndDate": "07-Jan-2027 03:00 PM",
                "bidOpeningDate": "08-Jan-2027 11:00 AM",
            },
            "tenderFeeDetails": {"totalTenderFee": "0.00"},
            "emdfeeDetails": {"emdAmount": "9,415"},
            "nitDocuments": [{"documentName": "Tendernotice_1.pdf", "docSize": 122.4}],
            "workItemDocuments": [], "tenderCorrigendums": [],
        },
    }
    for k, v in over.items():
        if k == "value":
            d["tenderOtherInfo"]["tenderWorkItemDetails"]["tenderValue"] = v
        elif k == "drop_other":
            d.pop("tenderOtherInfo")
    return d


def check(label, cond):
    print(f"  {'ok  ' if cond else 'FAIL'} {label}")
    return cond


def main() -> int:
    ok = True
    db = pathlib.Path(tempfile.mkdtemp()) / "t.db"
    conn = store.connect(db)

    # 1. portal_id must survive an UPDATE, not only the INSERT. Without this
    #    the refresh query matched 2 rows out of 19,692 and every feed tender
    #    we already held was re-downloaded on every poll, forever.
    row = to_row(_detail(), "PID-AAA")
    row["department"], row["work_categories"] = "MAWS", "Drainage"
    store.upsert(conn, row)
    stored = conn.execute("SELECT portal_id FROM tenders").fetchone()[0]
    ok &= check("portal_id stored on insert", stored == "PID-AAA")
    row2 = dict(row, portal_id="PID-BBB")
    store.upsert(conn, row2)
    stored = conn.execute("SELECT portal_id FROM tenders").fetchone()[0]
    ok &= check("portal_id persisted on update", stored == "PID-BBB")

    # 2. An unchanged tender re-read through the API must raise nothing.
    events = store.upsert(conn, to_row(_detail(), "PID-BBB") | {
        "department": "MAWS", "work_categories": "Drainage"})
    ok &= check("unchanged tender raises no event", events == [])

    # 3. "NA" is the portal's way of saying "not published". It must not reach
    #    the page, where it renders as "₹NA" and suppresses the
    #    EMD-derived estimate that exists to cover exactly those tenders.
    ok &= check('"NA" normalises to blank', _cash("NA") == "")
    ok &= check('"N/A" normalises to blank', _cash("N/A") == "")
    ok &= check("a real figure is kept", _cash("9,41,500") == "9,41,500")

    # 4. These fields are not reliably typed. A numeric one used to raise
    #    TypeError inside store._parse_amount and abort the whole poll.
    numeric = to_row(_detail(value=3177000), "PID-NUM")
    numeric["department"], numeric["work_categories"] = "MAWS", "Drainage"
    try:
        store.upsert(conn, numeric)
        ok &= check("a numeric value does not crash upsert", True)
    except TypeError as exc:
        ok &= check(f"a numeric value does not crash upsert ({exc})", False)

    # 5. A reply missing tenderOtherInfo must be refused, not turned into a
    #    plausible row of blanks that overwrites good stored data and fires a
    #    corrigendum saying the value and deadline were withdrawn.
    try:
        to_row(_detail(drop_other=True), "PID-BAD")
        ok &= check("degraded reply refused", False)
    except PortalError:
        ok &= check("degraded reply refused", True)

    conn.close()
    print("PASS" if ok else "FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
