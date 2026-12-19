"""Treasury bill auctions: the index pages, the releases, and how they are stored.

Two real PDFs are committed (tests/fixtures/bill_*). The other shapes are
tested from their text, copied verbatim from the releases named beside
each, since pdfplumber's text is what the parser reads.
"""

import datetime as dt
from pathlib import Path

import pytest

from pipeline import db, ingest, parse_bill_auction, scrape_index
from pipeline.parse_daily import ParseError

FIXTURES = Path(__file__).parent / "fixtures"

# 18 November 2026's phase II note (posted the 19th).
PHASE2_TWO_BILLS = """Issued By Public Debt Management Office
Date 19 November 2026
PRESS RELEASE
TREASURY BILL AUCTION HELD ON 18 NOVEMBER 2026
Further to the T-bill auction held on 18 November 2026, Rs. 1,732 million was raised at phase II, from
the Treasury bills bearing the International Securities Identification Numbers LKA18227E215 and
LKA36427K190 at the Weighted Average Yield Rates of 9.43% and 9.95% respectively, determined at
the auction, out of the total market subscription of Rs. 1,732 million.
Accordingly, the aggregate accepted amount of the issuance was Rs. 81,928 million.
The date of settlement is 20 November 2026.
"""

# 25 March 2026: nobody took up phase II.
PHASE2_NOTHING = """TREASURY BILL AUCTION HELD ON 25 MARCH 2026
Further to the T-bill auction held on 25 March 2026, no further subscription was made under phase II,
opened for the Treasury bills bearing the International Securities Identification Numbers
LKA09126F266, LKA18226I259 and LKA36427C262 at the Weighted Average Yield Rates of 7.64%,
7.95% and 8.32%, respectively, determined at the auction.
Accordingly, the aggregate accepted amount of the issuance was Rs. 34,941 million.
The date of settlement is 27 March 2026.
"""

# 9 September 2026: one bill, and "Yield Rate 9.24%" with no "of".
PHASE2_ONE_BILL = """TREASURY BILL AUCTION HELD ON 09 SEPTEMBER 2026
Further to the T-bill auction held on 09 September 2026, Rs. 8,000 million was raised at phase II, from
the Treasury bills bearing the International Securities Identification Number LKA18227C128 at the
Weighted Average Yield Rate 9.24% determined at the auction, out of the total market subscription of
Rs. 8,000 million.
Accordingly, the aggregate accepted amount of the issuance was Rs. 88,000 million.
The date of settlement is 11 September 2026.
"""

# 25 November 2026: every bid turned down.
REJECTED = """Issued By Public Debt Management Office
Date 25 November 2026
TREASURY BILL AUCTION HELD ON 25 NOVEMBER 2026
Pursuant to Gazette Notification No.2459/52 dated 24.10.2025 and section 8.2 of the Direction on
Primary Issuance of Treasury Bills Ref: 08/21/005/097/001 issued by the Central Bank of Sri Lanka, the
Issuer has decided not to accept any bids received under this auction.
"""

# 18 November 2026's auction table, as text (the fixture PDF reads to this).
TABLE = """Date 18 November 2026
June 2026
TREASURY BILL AUCTION HELD ON 18 NOVEMBER 2026
Weighted Average Yield Rate
Maturity Amount Bids Amount (WAYR) (%)
(Days) Offered Received Accepted (a) Current Last
Auction Auction
91
45,000 107,683 63,563 9.35 9.35
LKA09127B198
182
25,000 30,543 4,636 9.43 9.43
LKA18227E215
364
20,000 34,851 11,997 9.95 9.95
LKA36427K190
Total 90,000 173,077 80,196
All amounts are in Rs. Millions.
(a) The date of settlement is 20 November 2026.
"""


# ---------------------------------------------------------------------------
# The releases
# ---------------------------------------------------------------------------

def test_the_auction_table_is_read_bill_by_bill():
    auction = parse_bill_auction.parse(FIXTURES / "bill_auction_2026-11-18.pdf")
    assert auction.kind == "auction"
    assert auction.auction_date == dt.date(2026, 11, 18)
    assert auction.settlement_date == dt.date(2026, 11, 20)
    assert [bill["tenor_days"] for bill in auction.bills] == [91, 182, 364]
    six_month = auction.bills[1]
    assert six_month["isin"] == "LKA18227E215"
    assert six_month["maturity_date"] == dt.date(2027, 5, 21)   # from the ISIN
    assert six_month["offered_lkr"] == 25_000_000_000
    assert six_month["bids_lkr"] == 30_543_000_000
    assert six_month["accepted_lkr"] == 4_636_000_000
    assert six_month["way_pct"] == 9.43
    assert six_month["previous_way_pct"] == 9.43


def test_the_pdf_and_its_text_read_the_same():
    from_pdf = parse_bill_auction.parse(FIXTURES / "bill_auction_2026-11-18.pdf")
    assert parse_bill_auction.parse_text(TABLE).bills == from_pdf.bills


def test_a_table_that_does_not_add_up_to_its_total_row_fails():
    misread = TABLE.replace("63,563", "63,536")
    with pytest.raises(ParseError, match="Total row"):
        parse_bill_auction.parse_text(misread)


def test_a_row_read_out_of_line_fails_on_its_tenor():
    # The ISIN says 182 days; a row that says otherwise was misread.
    with pytest.raises(ParseError, match="LKA18227E215"):
        parse_bill_auction.parse_text(TABLE.replace("182\n", "128\n"))


def test_a_bill_with_nothing_accepted_is_zero_not_unknown():
    # Constructed: no release in the archive has had a bill with nothing
    # accepted, so this pins the "-" reading rather than a real file.
    text = (TABLE.replace("20,000 34,851 11,997 9.95 9.95", "20,000 34,851 - - 9.95")
                 .replace("Total 90,000 173,077 80,196", "Total 90,000 173,077 68,199"))
    twelve_month = parse_bill_auction.parse_text(text).bills[2]
    assert twelve_month["accepted_lkr"] == 0
    assert twelve_month["way_pct"] is None
    assert twelve_month["previous_way_pct"] == 9.95


def test_a_phase_two_note_gives_yields_but_only_a_total():
    note = parse_bill_auction.parse_text(PHASE2_TWO_BILLS)
    assert note.kind == "phase2"
    # Dated by its headline, not by the day it was posted.
    assert note.auction_date == dt.date(2026, 11, 18)
    assert note.raised_lkr == 1_732_000_000
    assert [(bill["isin"], bill["way_pct"]) for bill in note.bills] == [
        ("LKA18227E215", 9.43), ("LKA36427K190", 9.95)]
    # Rs 1,732mn across two bills cannot be split between them.
    assert all(bill["accepted_lkr"] is None for bill in note.bills)


def test_a_phase_two_with_one_bill_puts_the_amount_on_it():
    note = parse_bill_auction.parse_text(PHASE2_ONE_BILL)
    assert [(bill["tenor_days"], bill["way_pct"], bill["accepted_lkr"])
            for bill in note.bills] == [(182, 9.24, 8_000_000_000)]


def test_a_phase_two_that_raised_nothing_is_zero_for_every_bill():
    note = parse_bill_auction.parse_text(PHASE2_NOTHING)
    assert note.raised_lkr == 0
    assert [bill["way_pct"] for bill in note.bills] == [7.64, 7.95, 8.32]
    assert all(bill["accepted_lkr"] == 0 for bill in note.bills)


def test_a_rejected_auction_is_a_result_not_a_failure():
    auction = parse_bill_auction.parse_text(REJECTED)
    assert auction.kind == "rejected"
    assert auction.auction_date == dt.date(2026, 11, 25)
    assert auction.bills == []


def test_a_bond_release_is_not_mistaken_for_a_bill_release():
    with pytest.raises(ParseError):
        parse_bill_auction.parse(FIXTURES / "auction_2026-07-30_issuance.pdf")


def test_the_announcement_row_with_a_displaced_digit_reads_correctly():
    # One "0" of the 91-day "10,000" sits 5 points below its row; at
    # pdfplumber's default line tolerance the row read "1 ,000".
    announcement = parse_bill_auction.parse_announcement(
        FIXTURES / "bill_announcement_2026-04-08.pdf")
    assert announcement.auction_date == dt.date(2026, 4, 8)
    assert announcement.settlement_date == dt.date(2026, 4, 10)
    assert [(bill["isin"], bill["offered_lkr"]) for bill in announcement.bills] == [
        ("LKA09126G108", 10_000_000_000), ("LKA18226J091", 10_000_000_000),
        ("LKA36427D096", 10_000_000_000)]


def test_announced_amounts_that_miss_their_total_fail():
    text = """ISSUE OF TREASURY BILLS
Maturity Period 91 Days 182 Days 364 Days Total
ISIN* LKA09126G108 LKA18226J091 LKA36427D096
Amount Offered (Rs. Mn.) 1 ,000 10,000 10,000 30,000
Date of Auction : 08th April 2026
"""
    with pytest.raises(ParseError, match="do not add up"):
        parse_bill_auction.parse_announcement_text(text)


# ---------------------------------------------------------------------------
# The index pages
# ---------------------------------------------------------------------------

INDEX_PAGE = """<div class="page-template--body__content">
<span><span>&gt; 19.11.2026 </span><a href="http://www.treasury.gov.lk/api/file/18d5e49e-8cfd-484a-bf2a-197e9fa627a9">Press Release-TREASURY BILL AUCTION HELD ON  19 November 2026 | English</a></span>
<span><a href="http://www.treasury.gov.lk/api/file/ec8fb0c9-3bb8-44dc-ab49-001bbe6dcc08">Press Release-TREASURY BILL AUCTION HELD ON  19 November 2026 | Sinhala</a></span>
<div><a href="/api/file/2da6bdc3-0c6d-4653-b7eb-86fae9edb977"><div>Download</div></a></div>
</div>"""


def test_the_bill_index_keeps_the_english_releases_only():
    entries = scrape_index.parse_bill_auction_index(INDEX_PAGE)
    assert [entry.url[-36:] for entry in entries] == ["18d5e49e-8cfd-484a-bf2a-197e9fa627a9"]
    assert entries[0].kind == "bill_auction"
    assert entries[0].posted_date == dt.date(2026, 11, 19)
    # The bond reader on the same markup still says bond.
    assert scrape_index.parse_auction_index(INDEX_PAGE)[0].kind == "bond_auction"


# ---------------------------------------------------------------------------
# Storing them
# ---------------------------------------------------------------------------

def _item(kind, uuid):
    entry = scrape_index.IndexEntry(f"https://www.treasury.gov.lk/api/file/{uuid}", kind,
                                    None, None)
    return ingest.WorkItem(entry, 2026)


def _announce(conn):
    ingest._ingest_bill_announcement(
        conn, _item("bill_issuance", "ann"), FIXTURES / "bill_announcement_2026-04-08.pdf",
        "ann")


def test_a_rejection_is_stored_against_the_bills_announced(tmp_path, monkeypatch):
    conn = db.connect(tmp_path / "bills.sqlite")
    _announce(conn)
    monkeypatch.setattr(parse_bill_auction, "parse", lambda path: parse_bill_auction.parse_text(
        REJECTED.replace("25 NOVEMBER 2026", "08 APRIL 2026")))
    date, note = ingest._ingest_bill_auction(conn, _item("bill_auction", "rej"), None, "rej")
    assert date == "2026-04-08"
    assert "every bid rejected" in note
    rows = conn.execute("""SELECT tenor_days, offered_lkr, accepted_lkr, way_pct, settlement_date
                             FROM bill_auctions WHERE kind = 'auction'
                            ORDER BY tenor_days""").fetchall()
    assert [tuple(row) for row in rows] == [
        (91, 10_000_000_000, 0, None, "2026-04-10"),
        (182, 10_000_000_000, 0, None, "2026-04-10"),
        (364, 10_000_000_000, 0, None, "2026-04-10")]


def test_a_rejection_with_no_announcement_on_file_waits_for_one(tmp_path, monkeypatch):
    conn = db.connect(tmp_path / "bills.sqlite")
    monkeypatch.setattr(parse_bill_auction, "parse",
                        lambda path: parse_bill_auction.parse_text(REJECTED))
    with pytest.raises(ParseError, match="no announcement"):
        ingest._ingest_bill_auction(conn, _item("bill_auction", "rej"), None, "rej")


def test_reading_a_release_again_replaces_its_rows(tmp_path):
    conn = db.connect(tmp_path / "bills.sqlite")
    path = FIXTURES / "bill_auction_2026-11-18.pdf"
    for _ in range(2):
        date, note = ingest._ingest_bill_auction(conn, _item("bill_auction", "res"), path, "res")
    assert date == "2026-11-18"
    assert note == "bill auction: Rs 80.2bn accepted of Rs 90bn offered, 3 bills"
    assert conn.execute("SELECT COUNT(*) FROM bill_auctions").fetchone()[0] == 3


def test_a_phase_two_note_gives_what_dealers_asked_for_too():
    assert parse_bill_auction.parse_text(PHASE2_TWO_BILLS).subscribed_lkr == 1_732_000_000
    # The "nobody took it up" note states no subscription at all.
    assert parse_bill_auction.parse_text(PHASE2_NOTHING).subscribed_lkr is None


def test_a_stray_space_inside_the_amount_still_reads():
    # 2 December 2025, verbatim: "Rs.30, 000 million was raised at phase II".
    note = parse_bill_auction.parse_text(PHASE2_ONE_BILL.replace(
        "Rs. 8,000 million was raised", "Rs.30, 000 million was raised"))
    assert note.raised_lkr == 30_000_000_000


def test_a_phase_two_total_is_stored_once_per_note(tmp_path, monkeypatch):
    conn = db.connect(tmp_path / "bills.sqlite")
    monkeypatch.setattr(parse_bill_auction, "parse",
                        lambda path: parse_bill_auction.parse_text(PHASE2_TWO_BILLS))
    for _ in range(2):                    # read twice: still one total
        ingest._ingest_bill_auction(conn, _item("bill_auction", "p2"), None, "p2")
    rows = conn.execute("SELECT * FROM phase2_totals").fetchall()
    assert [tuple(row) for row in rows] == [
        ("p2", "bill", "2026-11-18", 1_732_000_000, 1_732_000_000)]


def test_old_phase_two_notes_are_read_again_once_to_store_their_totals(tmp_path):
    path = tmp_path / "bills.sqlite"
    conn = db.connect(path)
    uuid = "18d5e49e-8cfd-484a-bf2a-197e9fa627a9"
    db.record_file(conn, f"https://www.treasury.gov.lk/api/file/{uuid}",
                   file_type="bill_auction", parse_status="ok",
                   parse_note="bill phase II: Rs 1.7bn raised across 2 bills")
    db.record_file(conn, "https://www.treasury.gov.lk/api/file/other", file_type="bill_auction",
                   parse_status="ok", parse_note="bill auction: Rs 80.2bn accepted of Rs 90bn")
    conn.commit()
    status = "SELECT parse_status FROM files WHERE url LIKE ?"
    conn = db.connect(path)              # the repair runs on every connect
    assert conn.execute(status, (f"%{uuid}",)).fetchone()[0] == "failed"
    assert conn.execute(status, ("%other",)).fetchone()[0] == "ok"
    # Once its total is stored, the note is left alone.
    db.upsert_phase2_total(conn, uuid, "bill", "2026-11-18", 1_732_000_000, None)
    db.record_file(conn, f"https://www.treasury.gov.lk/api/file/{uuid}", parse_status="ok")
    conn.commit()
    conn = db.connect(path)
    assert conn.execute(status, (f"%{uuid}",)).fetchone()[0] == "ok"
