"""Bill auctions as the report and page use them: the latest result, the
next auction, and the nightly test of whether bonds follow the bills."""

import datetime as dt

import pandas as pd
import pytest

from pipeline import db
from signals import bills


def _auction(conn, day, yields, previous, offered=(40, 20, 20), taken=(40, 20, 20),
             bids=(80, 40, 40), kind="auction"):
    """One auction of the three bills; amounts in Rs bn, yields in percent."""
    for index, tenor in enumerate((91, 182, 364)):
        db.upsert_bill_auction(conn, day, kind, None, {
            "isin": f"LKA{tenor:03d}{day[2:4]}{day[5:7]}{day[8:10]}"[:12].ljust(12, "0"),
            "tenor_days": tenor,
            "offered_lkr": offered[index] * 10**9 if offered else None,
            "bids_lkr": bids[index] * 10**9 if bids else None,
            "accepted_lkr": taken[index] * 10**9 if taken is not None else None,
            "way_pct": yields[index] if yields else None,
            "previous_way_pct": previous[index] if previous else None}, "t")


def test_the_latest_auction_carries_its_changes(tmp_path):
    conn = db.connect(tmp_path / "b.sqlite")
    _auction(conn, "2026-11-11", (9.35, 9.43, 9.95), (9.35, 9.44, 9.95))
    _auction(conn, "2026-11-18", (9.36, 9.43, 9.97), (9.35, 9.43, 9.95),
             taken=(45, 5, 12))
    result = bills.latest(conn, "2026-11-19")
    assert result["auction_date"] == "2026-11-18"
    assert not result["rejected"]
    assert [(bill["name"], round(bill["change_bp"])) for bill in result["bills"]] == [
        ("3m", 1), ("6m", 0), ("12m", 2)]
    assert result["accepted_lkr"] == 62 * 10**9
    line = bills.describe_latest(result)
    assert "3m 9.36% (+1)" in line and "Rs 62bn taken of 80bn offered" in line
    # Nothing after the day asked about is used.
    assert bills.latest(conn, "2026-11-17")["auction_date"] == "2026-11-11"


def test_phase_two_adds_to_what_the_auction_sold_once_its_note_is_in(tmp_path):
    conn = db.connect(tmp_path / "b.sqlite")
    _auction(conn, "2026-12-02", (9.35, 9.43, 9.95), (9.35, 9.43, 9.95),
             offered=(30, 15, 15), taken=(4, 1.5, 0.5))
    before = bills.latest(conn, "2026-12-02")
    assert before["phase2_lkr"] is None              # the note comes a day later
    assert "phase II" not in bills.describe_latest(before)
    db.upsert_phase2_total(conn, "p2", "bill", "2026-12-02", 38 * 10**9, 38 * 10**9)
    after = bills.latest(conn, "2026-12-03")
    assert after["phase2_lkr"] == 38 * 10**9
    assert bills.describe_latest(after).endswith(
        "Rs 6bn taken of 60bn offered, bids 2.7x; Rs 38bn more in phase II, Rs 44bn in all")
    db.upsert_phase2_total(conn, "p2", "bill", "2026-12-02", 0, None)
    assert bills.describe_latest(bills.latest(conn, "2026-12-03")).endswith(
        "; nothing more in phase II")


def test_a_rejected_auction_is_named_with_the_last_one_that_sold(tmp_path):
    conn = db.connect(tmp_path / "b.sqlite")
    _auction(conn, "2026-11-18", (9.35, 9.43, 9.95), (9.35, 9.43, 9.95))
    _auction(conn, "2026-11-25", None, None, bids=None, taken=(0, 0, 0))
    result = bills.latest(conn, "2026-11-27")
    assert result["rejected"]
    last_sold = bills.latest(conn, "2026-11-27", sold=True)
    assert last_sold["auction_date"] == "2026-11-18"
    line = bills.describe_latest(result, last_sold)
    assert line.startswith("2026-11-25: every bid rejected (Rs 80bn offered)")
    assert "last sold 2026-11-18: 3m 9.35%" in line


def test_the_next_auction_is_the_first_announced_without_results(tmp_path):
    conn = db.connect(tmp_path / "b.sqlite")
    _auction(conn, "2026-11-25", None, None, bids=None, taken=None, kind="announced")
    _auction(conn, "2026-12-02", None, None, offered=(30, 15, 15), bids=None,
             taken=None, kind="announced")
    # The 25th counts on the day itself, until its result is in.
    assert bills.upcoming(conn, "2026-11-25")["auction_date"] == "2026-11-25"
    _auction(conn, "2026-11-25", None, None, bids=None, taken=(0, 0, 0))
    coming = bills.upcoming(conn, "2026-11-25")
    assert coming["auction_date"] == "2026-12-02"
    assert coming["offered_lkr"] == 60 * 10**9
    assert [bill["name"] for bill in coming["bills"]] == ["3m", "6m", "12m"]
    assert bills.upcoming(conn, "2026-12-03") is None


def _market(conn, moves_after: float):
    """26 auctions. Bonds move the bills' way, by the bill move, in the week
    before each auction, and by `moves_after` times the sign of the bill
    move in the week after the result. The auctions are ten trading days
    apart, so one auction's week after is not the next one's week before."""
    days = [day.date().isoformat() for day in pd.bdate_range("2026-01-05", periods=280)]
    sizes = [3, -2, 5, -4, 1, -6, 2, 7, -3, 4, -1, 6, -5,
             2, -7, 3, -2, 8, -4, 1, -3, 5, -6, 2, -1, 4]
    level, path = 10.0, {}
    auction_at = {10 * (index + 1): size for index, size in enumerate(sizes)}
    for at, day in enumerate(days):
        conn.execute("""INSERT INTO curve_fits (obs_date, beta0, beta1, beta2,
                            lambda_years, n_quotes, rmse_bp, n_trades, fitted_at)
                        VALUES (?, 10, 0, 0, 2.8, 4, 5, 4, 'x')""", (day,))
        path[at] = level
        # The bond move that precedes the auction four days later...
        if at + 4 in auction_at:
            level += auction_at[at + 4] / 100.0
        # ...and whatever happens after the result, from the day after.
        if at - 2 in auction_at:
            level += moves_after * (1 if auction_at[at - 2] > 0 else -1) / 100.0
    for at, day in enumerate(days):
        for bond in ("LKB00527I150", "LKB00428B156", "LKB00934F154", "LKB01136H151"):
            db.upsert_trade_summary(conn, day, bond, "TBond", None, None, None, None,
                                    path[at], 10**9, 3, "t")
    for at, size in auction_at.items():
        _auction(conn, days[at], (9.0 + size / 100,) * 3, (9.0,) * 3)
    conn.commit()


def test_bonds_that_moved_before_the_auction_leave_nothing_to_trade(tmp_path):
    conn = db.connect(tmp_path / "b.sqlite")
    _market(conn, moves_after=0.0)
    summary = bills.summarise(bills.events(conn))
    assert summary["n"] == 26
    assert summary["before_corr"] == pytest.approx(1.0)
    assert summary["capture_bp"] == pytest.approx(0.0)


def test_bonds_that_keep_following_the_bills_show_as_capture(tmp_path):
    conn = db.connect(tmp_path / "b.sqlite")
    _market(conn, moves_after=2.0)
    summary = bills.summarise(bills.events(conn))
    assert summary["capture_bp"] == pytest.approx(2.0)
    assert summary["right_share"] == 1.0


def test_the_measured_test_reads_as_one_line(tmp_path):
    conn = db.connect(tmp_path / "b.sqlite")
    for key, value, n in (("bill_after_capture_bp", -2.9, 42),
                          ("bill_after_capture_t", -0.7, 42), ("bill_before_corr", 0.39, 42)):
        db.store_signal_stat(conn, key, value, n)
    line = bills.describe_test(bills.stored(conn))
    assert "week BEFORE each auction (rank correlation +0.39)" in line
    assert "-2.9bp (t -0.7, 42 auctions): not a signal" in line
    assert bills.describe_test({}) is None
