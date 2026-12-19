"""Parser tests against real committed fixtures (downloaded from the PDMO
site on 2026-08-31). Every expected value below was cross-checked by hand
against the file's own contents during sample inspection."""

from datetime import date
from pathlib import Path

import pytest

from pipeline import parse_daily, parse_trade_summary, scrape_index

FIXTURES = Path(__file__).parent / "fixtures"


# ---------------------------------------------------------------------------
# Daily summary (.xls)
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def daily():
    return parse_daily.parse_daily_summary(FIXTURES / "daily_summary_2026-08-31.xls")


def test_daily_dates(daily):
    # Published Monday 31.08 with quotes FOR 31.08; the transaction data
    # covers Friday 28.08.
    assert daily.reporting_date == date(2026, 8, 31)
    assert daily.trading_date == date(2026, 8, 28)


def test_daily_quote_count(daily):
    # 92 live quote rows; the matured 22.50%2025A and 8.00%2025A linger in
    # the sheet with all-zero prices and must be skipped, not stored.
    assert len(daily.quotes) == 92
    assert daily.skipped_rows == 2


def test_daily_one_ordinary_bond(daily):
    # 11.70%2034A: maturity 15.10.2034 — the bond behind LKB00934J156.
    quote = next(q for q in daily.quotes
                 if q["maturity_date"] == date(2034, 10, 15))
    assert quote["coupon_pct"] == 11.70
    # Canonical label; ordinary bonds have no separate printed form to keep.
    assert quote["series_label"] == "11.70%2034A"
    assert quote["printed_label"] is None
    assert quote["bid_yield"] == pytest.approx(11.60, abs=0.001)
    assert quote["offer_yield"] == pytest.approx(11.43125, abs=0.001)
    assert quote["bid_price"] == pytest.approx(100.486, abs=0.001)


def test_daily_step_coupon_bond(daily):
    # A 2023-restructuring bond: several coupon steps chained in the label.
    # Every step is kept in the canonical form so two bonds differing only
    # in a later step stay distinct; the printed label is preserved too.
    quote = next(q for q in daily.quotes
                 if q["series_label"] == "12.40%7.50%5.00%2029A")
    assert quote["printed_label"] == "12.4%7.5%5%2029A"
    assert quote["coupon_pct"] == 12.4  # first step stands in as the coupon
    assert quote["maturity_date"] == date(2029, 3, 15)


def test_daily_yields_are_percent(daily):
    for quote in daily.quotes:
        for key in ("bid_yield", "offer_yield"):
            if quote[key] is not None:
                assert 1 < quote[key] < 30  # fractions would be < 1


# ---------------------------------------------------------------------------
# Volumes (.xls) — fixture chosen for its broken title
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def volumes():
    return parse_daily.parse_volumes(FIXTURES / "volumes_2025-12-19_typo_title.xls")


def test_volumes_derived_date_beats_typo_title(volumes):
    # The title inside this file says "12.18.2025" but the data is for
    # 19.12.2025 (the previous day's file also says 12.18 — one is a typo).
    # maturity - remaining_years*365 recovers the true date from the data.
    assert "12.18.2025" in volumes.title
    assert volumes.derived_date == date(2025, 12, 19)


def test_volumes_rows(volumes):
    assert len(volumes.rows) == 16
    first = volumes.rows[0]
    assert first["isin"] == "LKB00426E154"
    assert first["maturity_date"] == date(2026, 5, 15)
    assert first["volume_lkr"] == 495_000_000
    # File's own Total row says 10,390 mn.
    assert sum(r["volume_lkr"] for r in volumes.rows) == 10_390_000_000


# ---------------------------------------------------------------------------
# The same two workbooks as .xlsx (the PDMO's format from 2026-11-13)
# ---------------------------------------------------------------------------

def test_an_xlsx_daily_summary_parses_like_the_xls_ones():
    # 13.11.2026, the first .xlsx. Its dates are real date cells, which
    # openpyxl returns as datetimes; xlrd returned numbers, and the date
    # lookup only reads numbers, so this is the conversion under test.
    daily = parse_daily.parse_daily_summary(FIXTURES / "daily_summary_2026-11-13.xlsx")
    assert daily.reporting_date == date(2026, 11, 13)
    assert daily.trading_date == date(2026, 11, 12)
    assert len(daily.quotes) == 92
    assert daily.skipped_rows == 2
    # 11.70%2034A as printed in the sheet: 0.120333 / 0.119056 as fractions.
    quote = next(q for q in daily.quotes if q["series_label"] == "11.70%2034A")
    assert quote["maturity_date"] == date(2034, 10, 15)
    assert quote["bid_yield"] == pytest.approx(12.0333, abs=1e-3)
    assert quote["offer_yield"] == pytest.approx(11.9056, abs=1e-3)


def test_an_xlsx_volumes_file_parses_like_the_xls_ones():
    volumes = parse_daily.parse_volumes(FIXTURES / "volumes_2026-11-12.xlsx")
    assert volumes.derived_date == date(2026, 11, 12)
    assert len(volumes.rows) == 20
    # The sheet's own Total row: 11,272.41 Rs mn.
    assert sum(r["volume_lkr"] for r in volumes.rows) == pytest.approx(
        11_272_410_000, abs=10_000)


def test_an_xlsx_file_still_parses_when_cached_under_a_xls_name(tmp_path):
    """The download cache names every daily workbook .xls, and openpyxl
    refuses a file by its extension. The content decides, not the name."""
    cached = tmp_path / "f9ac0499.xls"
    cached.write_bytes((FIXTURES / "daily_summary_2026-11-13.xlsx").read_bytes())
    assert parse_daily.parse_daily_summary(cached).reporting_date == date(2026, 11, 13)


def test_a_volumes_link_with_a_stray_space_is_still_recognised():
    """12.11.2026's volumes were labelled "O utright ...", which a strict
    match skipped with only a warning."""
    html = ("<div><p>&gt; 13.11.2026 <a href='/api/file/abc'>O utright Treasury "
            "Bond Transactions Volumes as at 12.11.2026</a> <a href='/api/file/def'>"
            "Daily Summary Report</a></p></div>")
    kinds = {entry.kind: entry for entry in scrape_index.parse_daily_index(html)}
    assert kinds["volumes"].label_date == date(2026, 11, 12)
    assert "daily_summary" in kinds


# ---------------------------------------------------------------------------
# Trade summary (PDF)
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def trades():
    return parse_trade_summary.parse(FIXTURES / "trade_summary_2026-08-28.pdf",
                                     label_date=date(2026, 8, 28))


def test_trades_date_and_count(trades):
    assert trades.obs_date == date(2026, 8, 28)
    # The PDF's own indicator block says 26 securities traded.
    assert len(trades.rows) == 26


def test_trades_total_volume_matches_pdf(trades):
    # Indicator block: Total Turnover 24,055 Rs.Mn.
    assert sum(r["volume_lkr"] for r in trades.rows) == 24_055_000_000


def test_trades_digit_grouping_repaired(trades):
    # This row prints as "2 ,800" in the PDF text layer.
    row = next(r for r in trades.rows if r["isin"] == "LKA09126K274")
    assert row["volume_lkr"] == 2_800_000_000
    assert row["n_trades"] == 5
    assert row["wavg_yield"] == 8.97


def test_trades_types(trades):
    kinds = {r["security_type"] for r in trades.rows}
    assert kinds == {"Tbill", "TBond"}


def test_a_title_a_month_from_its_label_is_the_typo():
    # 2026-10-15's file, as printed: last month's template, month unchanged.
    # Taking the title filed it on 2026-09-15, over that day's real trades.
    text = ("Government Securities Secondary Market Trade Summary*15.09.2026\n"
            "Indicators 15.09.2026 14.09.2026")
    resolved = parse_trade_summary._resolve_title_date(text, date(2026, 10, 15))
    assert resolved == date(2026, 10, 15)


def test_a_title_a_few_days_from_its_label_still_wins():
    # 2026-01-29's file was also uploaded under the label 2026-01-26 (same
    # bytes). There the label was the slip and the title was right.
    text = "Government Securities Secondary Market Trade Summary*29.01.2026"
    resolved = parse_trade_summary._resolve_title_date(text, date(2026, 1, 26))
    assert resolved == date(2026, 1, 29)


# ---------------------------------------------------------------------------
# Auction press releases (PDF) — two published shapes, one parser
# ---------------------------------------------------------------------------

def test_auction_table_wrapped_layout():
    """The January 2026 release is the awkward one: field names span three
    table rows and the column grid drifts between rows."""
    from pipeline import parse_auction
    auction = parse_auction.parse(FIXTURES / "auction_2026-01-12_wrapped.pdf")
    assert auction.kind == "auction"
    assert auction.auction_date == date(2026, 1, 12)
    assert auction.settlement_date == date(2026, 1, 16)
    assert len(auction.bonds) == 4

    first = auction.bonds[0]
    assert first["isin"] == "LKB00530C017"
    assert first["series_label"] == "9.50%2030A"   # printed "09.50%2030 'A'"
    assert first["coupon_pct"] == 9.50
    assert first["way_pct"] == 9.74
    assert first["offered_lkr"] == 50_000_000_000
    assert first["bids_lkr"] == 123_051_000_000

    # This auction was only partly filled — offered 75,000mn, accepted 54,791mn.
    partial = auction.bonds[2]
    assert partial["offered_lkr"] == 75_000_000_000
    assert partial["accepted_lkr"] == 54_791_000_000


# The 29 January 2026 release's results table as pdfplumber reads it: the
# yield label wraps onto a row of its own with no values, directly under the
# accepted amounts, and the yields sit on the unlabelled row below it.
JAN29_TABLE = [
    ["", "Series", "", "", "09.50%2030 \u2018A\u2019", "", "", "10.75%2034 \u2018A\u2019", "", "", "10.75%2037 \u2018A\u2019", ""],
    ["", "", "", "", "", "", "", "", "", "", "", ""],
    ["", "Date of Maturity", "", "", "01 March 2030", "", "", "15 June 2034", "", "", "01 July 2037", ""],
    ["", "International Securities", "", "", "", "", "", "", "", "", "", ""],
    ["", "Identification Numbers", "", "", "LKB00530C017", "", "", "LKB00934F154", "", "", "LKB01237G019", ""],
    ["", "(ISINs)", "", "", "", "", "", "", "", "", "", ""],
    ["", "Coupon Rate (p.a.) (%)", "", "", "09.50", "", "", "10.75", "", "", "10.75", ""],
    ["", "Amount Offered (Rs.Mn)", "", "", "60,000", "", "", "80,000", "", "", "65,000", ""],
    ["", "Bids Received (Rs.Mn)", "", "", "121,715", "", "", "246,462", "", "", "120,012", ""],
    ["", "Amount Accepted (Rs. Mn)", "", "", "60,000", "", "", "80,000", "", "", "39,062", ""],
    ["", "Weighted Average Yield", "", "", "", "", "", "", "", "", "", ""],
    ["", "", "", "", "9.72", "", "", "10.92", "", "", "11.08", ""],
    ["", "Rate (%)", "", "", "", "", "", "", "", "", "", ""],
]


def _jan29(table=JAN29_TABLE):
    from pipeline import parse_auction
    result = parse_auction.Auction(auction_date=date(2026, 1, 29), kind="auction")
    parse_auction._parse_table(table, result, "jan29.pdf")
    return result.bonds


def test_a_wrapped_yield_label_does_not_claim_the_amounts_row():
    """The accepted amounts' row has "Weighted Average" as a neighbour, and
    used to be taken for the yields: 60,000%, 80,000% and 39,062% were
    stored for this auction."""
    bonds = _jan29()
    assert [b["way_pct"] for b in bonds] == [9.72, 10.92, 11.08]
    assert [b["accepted_lkr"] for b in bonds] == [60_000_000_000, 80_000_000_000,
                                                 39_062_000_000]
    assert [b["coupon_pct"] for b in bonds] == [9.50, 10.75, 10.75]


def test_an_implausible_yield_is_dropped_rather_than_stored(caplog):
    """Whatever the layout, a "yield" of 60,000% is a misread column."""
    broken = [row[:] for row in JAN29_TABLE]
    broken[11] = ["", "", "", "", "60,000", "", "", "10.92", "", "", "11.08", ""]
    bonds = _jan29(broken)
    assert [b["way_pct"] for b in bonds] == [None, 10.92, 11.08]
    assert "not a plausible weighted average yield" in caplog.text


def test_auction_issuance_prose_layout():
    """Issuance-window releases state ISINs and yields in sentences, with a
    line break falling inside the phrase the parser searches for."""
    from pipeline import parse_auction
    auction = parse_auction.parse(FIXTURES / "auction_2026-07-30_issuance.pdf")
    assert auction.kind == "issuance"
    assert auction.auction_date == date(2026, 7, 30)
    assert [b["isin"] for b in auction.bonds] == [
        "LKB00531B017", "LKB00934J156", "LKB01136H151", "LKB01237G019"]
    assert [b["way_pct"] for b in auction.bonds] == [11.90, 12.42, 12.91, 13.01]
    # Prose releases never print the series label.
    assert all(b["series_label"] is None for b in auction.bonds)
    # One total for the window, all four bonds together, and the demand.
    assert auction.raised_lkr == 25_000_000_000
    assert auction.subscribed_lkr == 148_100_000_000


@pytest.mark.parametrize("sentence, raised, subscribed", [
    # 11 December 2026
    ("Further to the Treasury bond auction held on 11 December 2026, Rs. 8,000 million was "
     "raised being the maximum amount offered, was raised out of the total market "
     "subscription of Rs. 51,500 million via the Direct Issuance Window",
     8_000_000_000, 51_500_000_000),
    # 11 December 2025: the amount, then a clause, then "was raised"
    ("Further to the Treasury bond auction held on 11 December 2025, Rs. 10,000 million, "
     "being the maximum amount offered, was raised out of the total market subscription "
     "of Rs. 20,350 million via the Direct Issuance Window",
     10_000_000_000, 20_350_000_000),
    # 12 January 2026: no subscription figure printed
    ("Further to the Treasury bond auction held on 12 January 2026, Rs. 9,000 million was "
     "raised via the Direct Issuance Window", 9_000_000_000, None),
    # 9 April 2026: nobody took it up
    ("Further to the Treasury bond auction held on 09 April 2026, no further subscription "
     "was made under Direct Issuance Window", 0, None),
])
def test_an_issuance_window_states_one_total(sentence, raised, subscribed):
    from pipeline import parse_auction
    assert parse_auction.window_amounts(sentence) == (raised, subscribed)


def test_auction_rejects_unrelated_pdf():
    from pipeline import parse_auction
    from pipeline.parse_daily import ParseError
    with pytest.raises(ParseError):
        parse_auction.parse(FIXTURES / "trade_summary_2026-08-28.pdf")


def test_auction_announcement():
    """Announcements are the richest reference source: series label beside
    ISIN, plus issue date, coupon dates and accrued interest, which exist
    nowhere else in the published data."""
    from pipeline import parse_auction
    announcement = parse_auction.parse_announcement(
        FIXTURES / "announcement_2026-08-25.pdf")
    assert announcement.auction_date == date(2026, 8, 25)
    assert announcement.settlement_date == date(2026, 9, 1)
    assert len(announcement.bonds) == 2

    first = announcement.bonds[0]
    assert first["isin"] == "LKB00530H016"
    assert first["series_label"] == "10.00%2030A"
    assert first["coupon_pct"] == 10.0
    assert first["issue_date"] == date(2025, 8, 1)
    assert first["coupon_dates"] == "02-01,08-01"   # printed "01 February & 01 August"
    assert first["offered_lkr"] == 30_000_000_000
    # Accrued 0.8424 per 100 == 5.00 * 31/184: actual/actual, semi-annual,
    # 31 days from the 01 August coupon to the 01 September settlement.
    assert first["accrued_per_100"] == pytest.approx(5.0 * 31 / 184, abs=1e-4)


def test_announcement_rejects_a_result_release():
    from pipeline import parse_auction
    from pipeline.parse_daily import ParseError
    with pytest.raises(ParseError):
        parse_auction.parse_announcement(FIXTURES / "auction_2026-01-12_wrapped.pdf")


# ---------------------------------------------------------------------------
# Quotes with no ISIN: the long end of the curve was being thrown away
# ---------------------------------------------------------------------------

def _quote(label, coupon, maturity, bid, offer):
    return {"series_label": label, "coupon_pct": coupon,
            "maturity_date": date.fromisoformat(maturity),
            "bid_yield": bid, "offer_yield": offer}


def test_a_genuine_two_way_quote_without_an_isin_is_admitted():
    """The daily sheet prices about 8 single-coupon bonds no auction release
    in the archive names, five of them past 14 years. Dropping them cost the
    curve its whole long end — it ended at 12.9y with quotes out to 18.5y
    sitting unused."""
    from pipeline import ingest
    assert ingest._admissible_without_isin(
        _quote("12.50%2045A", 12.5, "2045-03-01", 12.366667, 12.183333))
    assert ingest._admissible_without_isin(
        _quote("7.80%2027A", 7.8, "2027-08-15", 9.914, 9.626))


def test_the_administered_restructuring_block_stays_out():
    """Those bonds are posted at a flat 13.00/12.00 every day. A 100bp quote
    nobody deals on is not a curve point."""
    from pipeline import ingest
    assert not ingest._admissible_without_isin(
        _quote("1.00%2033A", 1.0, "2033-07-15", 13.0, 12.0))      # 100bp wide
    assert not ingest._admissible_without_isin(
        _quote("12.40%7.50%5.00%2033A", 12.4, "2033-01-15", 13.0, 12.0))  # stepped
    assert not ingest._admissible_without_isin(
        _quote("12.00%9.00%2033A", 12.0, "2033-03-15", 10.835, 14.0))     # inverted
    assert not ingest._admissible_without_isin(
        _quote("9.00%2043A", 9.0, "2043-06-01", 12.3, None))              # one-way


def test_a_synthetic_key_identifies_the_cash_flows_and_cannot_look_like_an_isin():
    """A wrong key here can only split one bond into two, never merge two into
    one — so it keys on coupon and maturity, and says so in the prefix."""
    from pipeline import isin
    key = isin.synthetic_key(12.5, date(2045, 3, 1))
    assert isin.is_synthetic(key)
    assert not key.startswith("LK")
    # Same cash flows, same key, on every day it is quoted.
    assert key == isin.synthetic_key(12.50, date(2045, 3, 1))
    # Different bond, different key.
    assert key != isin.synthetic_key(13.5, date(2045, 3, 1))
    assert not isin.is_synthetic("LKB00934F154")


def test_a_real_isin_always_wins_over_a_synthetic_key():
    """Once an auction release names a bond, the label match resolves first,
    so a bond never keeps collecting quotes under a synthetic key."""
    from pipeline import ingest
    ordinary = {"isin": "LKB01533A154", "series_label": "13.25%2033A",
                "maturity_date": "2033-07-01", "coupon_pct": 13.25}
    lookup = ({"13.25%2033A": "LKB01533A154"}, {}, {"2033-07-01": [ordinary]})
    quote = _quote("13.25%2033A", 13.25, "2033-07-01", 11.73, 11.512)
    assert ingest._resolve_isin(lookup, quote) == ("LKB01533A154", "label")


def test_the_per_bond_chart_uses_the_trade_dated_volume():
    """Two published sources report traded volume two business days apart: the
    volumes file dates from a remaining-years column quoted to T+2 settlement,
    the trade summary dates to the trade. The chart must plot the latter, or
    every bar sits two days late in the one view someone opens to ask whether
    a bond traded."""
    from pathlib import Path
    source = Path("pipeline/report.py").read_text()
    bar = next(line for line in source.splitlines() if "volume_ax.bar(" in line)
    assert "traded_lkr" in bar and "volume_lkr" not in bar
    # The settlement-dated figure is still shown, under a name that says so.
    assert '"volume_lkr": "settled_mn"' in source
