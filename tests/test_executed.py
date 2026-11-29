"""The on-trades check: a screen signal is scored only by what executed
trades did afterwards, net of the market, using nothing it could not know."""

import numpy as np
import pandas as pd
import pytest

from pipeline import db
from signals import executed

DAYS = [d.date().isoformat() for d in pd.bdate_range("2026-01-01", periods=40)]


def _seed(conn, path_of, z_of, bonds=("A", "B", "C", "D", "E", "F")):
    """Every bond trades every day at the curve plus `path_of(bond, day)`;
    `z_of(bond, day)` is its screen z-score that day."""
    for index, day in enumerate(DAYS):
        conn.execute("""INSERT INTO curve_fits (obs_date, beta0, beta1, beta2, lambda_years,
                            n_quotes, rmse_bp, n_trades, fitted_at)
                        VALUES (?, 12, -3, 1, 2.82, 6, 5, 6, 'x')""", (day,))
        for bond in bonds:
            residual = path_of(bond, index)
            for source, value in (("quote", 0.0), ("trade", residual)):
                conn.execute("""INSERT INTO curve_residuals (obs_date, isin, source, tau_years,
                                    observed_yield, fitted_yield, residual_bp, weight)
                                VALUES (?, ?, ?, 5, ?, 10, ?, 1)""",
                             (day, bond, source, 10 + value / 100, value))
            conn.execute("""INSERT INTO bond_signals (obs_date, isin, residual_bp, mean_bp,
                                sd_bp, dislocation_bp, zscore, n_window)
                            VALUES (?, ?, 0, 0, 1, 0, ?, 30)""", (day, bond, z_of(bond, index)))
    conn.commit()


def test_a_cheap_reading_that_then_trades_richer_is_worth_the_move(tmp_path):
    """A and B read cheap and then trade 6bp richer over the horizon; the
    rest read rich and drift 2bp cheaper. Net of the market, the signal
    captured the difference in both directions."""
    conn = db.connect(tmp_path / "pay.sqlite")
    cheap = {"A", "B"}
    _seed(conn, lambda b, i: (-0.6 * i) if b in cheap else (0.2 * i),
          lambda b, i: 2.0 if b in cheap else -2.0)
    frame = executed.backtest(conn)
    summary = executed.summarise(frame)
    # Over 10 trading days the two cheap bonds moved -6bp and the four rich
    # ones +2bp, so the market moved (2 x -6 + 4 x 2) / 6 = -2/3bp. Net of
    # that, a cheap bond richened 5 1/3bp, all of it in the signal's favour.
    assert summary["mean_bp"] > 0 and summary["right_share"] == pytest.approx(1.0)
    cheap_rows = frame[frame["isin"].isin(cheap)]
    assert cheap_rows.capture.mean() == pytest.approx(6.0 - 2.0 / 3, abs=1e-9)


def test_a_market_that_moves_together_pays_the_signal_nothing(tmp_path):
    """Everything cheapens by the same amount: that is the market, which a
    switch hedges away, not the signal being right."""
    conn = db.connect(tmp_path / "market.sqlite")
    _seed(conn, lambda b, i: 1.0 * i, lambda b, i: 2.0 if b in "AB" else -2.0)
    assert executed.summarise(executed.backtest(conn))["mean_bp"] == pytest.approx(0.0, abs=1e-9)


def test_the_entry_is_the_next_trade_never_the_signal_days_own(tmp_path):
    """The signal is read from day d's screen, so a trade printed on day d
    itself is not available to act on. Here every bond jumps 50bp on one
    day only; an entry taken on the signal day would book that jump."""
    conn = db.connect(tmp_path / "entry.sqlite")
    jump = 20
    _seed(conn, lambda b, i: (50.0 if (i == jump and b in "AB") else 0.0),
          lambda b, i: 2.0 if b in "AB" else -2.0)
    frame = executed.backtest(conn)
    signal_day = frame[frame.obs_date == DAYS[jump]]
    assert (signal_day.move == 0).all()


def test_the_screen_understating_risk_is_measured_on_the_same_days(tmp_path, monkeypatch):
    """Trades that move twice as far as the quotes, on the same bonds and
    the same days, read as a ratio of two."""
    monkeypatch.setattr(executed, "VOL_MIN_TRADE_DAYS", 30)
    conn = db.connect(tmp_path / "vol.sqlite")
    rng = np.random.default_rng(0)
    walk = {bond: np.cumsum(rng.normal(0, 3, len(DAYS))) for bond in "ABCD"}
    for index, day in enumerate(DAYS):
        for bond in "ABCD":
            for source, scale in (("quote", 1.0), ("trade", 2.0)):
                conn.execute("""INSERT INTO curve_residuals (obs_date, isin, source, tau_years,
                                    observed_yield, fitted_yield, residual_bp, weight)
                                VALUES (?, ?, ?, 5, ?, 10, 0, 1)""",
                             (day, bond, source, 10 + scale * walk[bond][index] / 100))
    conn.commit()
    risk = executed.volatility(conn, horizon=5)
    assert risk["ratio"] == pytest.approx(2.0)
