"""Auctions: what is announced but not yet held, and how auctions priced
against the bond's own executed trades around them."""

import pandas as pd
import pytest

from pipeline import db
from signals import auctions

DAYS = [d.date().isoformat() for d in pd.bdate_range("2026-10-01", periods=12)]


def _market(conn, traded):
    """Six bonds quoted and traded at 12.00% every day; `traded` overrides
    one bond's executed yield on given days."""
    for day in DAYS:
        conn.execute("""INSERT INTO curve_fits (obs_date, beta0, beta1, beta2, lambda_years,
                            n_quotes, rmse_bp, n_trades, fitted_at)
                        VALUES (?, 12, 0, 0, 2.82, 6, 5, 6, 'x')""", (day,))
        for bond in ("LKB01136H151", "B", "C", "D", "E", "F"):
            level = traded.get((bond, day), 12.0)
            for source, value in (("quote", 12.0), ("trade", level)):
                conn.execute("""INSERT INTO curve_residuals (obs_date, isin, source, tau_years,
                                    observed_yield, fitted_yield, residual_bp, weight)
                                VALUES (?, ?, ?, 9.7, ?, 12, 0, 1)""", (day, bond, source, value))
    conn.commit()


def test_an_announced_auction_shows_until_its_results_arrive(tmp_path):
    conn = db.connect(tmp_path / "coming.sqlite")
    db.upsert_bond(conn, "LKB01136H151", 10.85, "2036-08-15", 11, "2026-01-01",
                   series_label="10.85%2036A")
    db.upsert_auction(conn, "2026-12-03", "LKB01136H151", "announced", None,
                      None, 20_000_000_000, None, None, "ann")
    db.upsert_auction(conn, "2026-10-29", "LKB01136H151", "announced", None,
                      None, 20_000_000_000, None, None, "old")
    db.upsert_auction(conn, "2026-10-29", "LKB01136H151", "auction", None,
                      12.85, 20_000_000_000, 36_435_000_000, 20_000_000_000, "old")
    coming = auctions.upcoming(conn, "2026-11-27")
    assert [(row["auction_date"], row["series_label"]) for row in coming] == [
        ("2026-12-03", "10.85%2036A")]
    # Once the result is in, it is history, not upcoming.
    db.upsert_auction(conn, "2026-12-03", "LKB01136H151", "auction", None,
                      12.40, 20_000_000_000, 40_000_000_000, 20_000_000_000, "res")
    assert auctions.upcoming(conn, "2026-11-27") == []


def test_auction_pricing_is_measured_against_the_bonds_own_next_trade(tmp_path):
    """Auction on day 5 clears at 12.05; the bond next trades at 12.03 two
    days later. The day in between has no trade and is skipped."""
    conn = db.connect(tmp_path / "price.sqlite")
    _market(conn, {("LKB01136H151", DAYS[6]): None, ("LKB01136H151", DAYS[7]): 12.03})
    conn.execute("DELETE FROM curve_residuals WHERE observed_yield IS NULL")
    db.upsert_auction(conn, DAYS[5], "LKB01136H151", "auction", None,
                      12.05, 20_000_000_000, 40_000_000_000, 20_000_000_000, "r")
    conn.commit()
    row = auctions.pricing(conn).iloc[0]
    assert row.vs_next_trade_bp == pytest.approx(2.0)
    assert row.vs_same_day_bp == pytest.approx(5.0)


def test_a_misread_auction_yield_never_reaches_the_figures(tmp_path):
    conn = db.connect(tmp_path / "bad.sqlite")
    _market(conn, {})
    db.upsert_auction(conn, DAYS[5], "LKB01136H151", "auction", None,
                      60_000.0, 20_000_000_000, 40_000_000_000, 20_000_000_000, "r")
    conn.commit()
    assert auctions.pricing(conn).empty
