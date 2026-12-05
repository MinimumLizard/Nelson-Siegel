"""Testing the deal column against your own fills. Every fill here is made
up: real ones stay in private/, which git ignores."""

import pandas as pd
import pytest

from pipeline import db
from signals import fills

BOND = "LKB01530E152"


def _csv(tmp_path, body):
    path = tmp_path / "fills.csv"
    path.write_text("trade_date,isin,side,yield_pct,face_lkr,venue,note\n" + body)
    return path


def test_the_csv_is_read_and_checked(tmp_path):
    rows = fills.load(_csv(tmp_path, f"2026-03-03,{BOND},BUY,11.40,10000000,,made up\n"
                                     f"2026-03-02,{BOND},sell,11.30,,auction,\n"))
    assert [row["trade_date"] for row in rows] == ["2026-03-02", "2026-03-03"]   # sorted
    assert rows[1]["side"] == "buy" and rows[1]["venue"] == "secondary"           # the default
    assert rows[0]["face_lkr"] is None
    for bad, message in (("2026-03-03,LKB0113,buy,11.40,,,", "not a Sri Lankan"),
                         (f"2026-03-03,{BOND},hold,11.40,,,", "buy or sell"),
                         (f"2026-03-03,{BOND},buy,1140,,,", "not a yield"),
                         (f"2026-03-03,{BOND},buy,11.40,,repo,", "venue")):
        with pytest.raises(ValueError, match=message):
            fills.load(_csv(tmp_path, bad + "\n"))


def _market(conn):
    """One bond over four days: quoted at 11.00, traded at 11.10 on the 4th."""
    days = [day.date().isoformat() for day in pd.bdate_range("2026-03-02", periods=4)]
    for day in days:
        conn.execute("""INSERT INTO curve_fits (obs_date, beta0, beta1, beta2, lambda_years,
                            n_quotes, rmse_bp, n_trades, fitted_at)
                        VALUES (?, 12, 0, 0, 2.8, 1, 5, 1, 'x')""", (day,))
        db.upsert_quote(conn, day, BOND, 11.08, 10.92, 100.0, 100.0, "t")
    db.upsert_trade_summary(conn, days[3], BOND, "TBond", None, None, None, None,
                            11.10, 10**9, 4, "t")
    db.upsert_auction(conn, days[3], BOND, "auction", None, 11.20, 10**10, 2 * 10**10,
                      10**10, "t")
    conn.commit()
    return days


def test_costs_are_signed_so_positive_is_worse_for_you(tmp_path, monkeypatch):
    conn = db.connect(tmp_path / "f.sqlite")
    days = _market(conn)
    # The deal column the evening before said 11.05.
    monkeypatch.setattr(fills.dealing, "forecast",
                        lambda conn, day: {"bonds": {BOND: {"expected_yield": 11.05}}})
    frame = fills.compare(conn, [
        {"trade_date": days[3], "isin": BOND, "side": "buy", "yield_pct": 11.00,
         "venue": "secondary", "face_lkr": None, "note": ""},
        {"trade_date": days[3], "isin": BOND, "side": "sell", "yield_pct": 11.15,
         "venue": "secondary", "face_lkr": None, "note": ""},
        {"trade_date": days[3], "isin": BOND, "side": "buy", "yield_pct": 11.30,
         "venue": "auction", "face_lkr": None, "note": ""},
        {"trade_date": days[3], "isin": BOND, "side": "buy", "yield_pct": 11.40,
         "venue": "forward", "face_lkr": None, "note": ""}])
    bought, sold, auctioned, forward = frame.to_dict("records")
    assert bought["prior_day"] == days[2]
    # Bought at 11.00: 5bp richer than the deal level, 10bp richer than the
    # day's trades -- both worse for you.
    assert bought["cost_vs_deal_bp"] == pytest.approx(5.0)
    assert bought["cost_vs_market_bp"] == pytest.approx(10.0)
    assert bought["cost_vs_screen_bp"] == pytest.approx(0.0)
    # Sold at 11.15, 5bp cheaper than the day's trades: worse for you.
    assert sold["cost_vs_market_bp"] == pytest.approx(5.0)
    # The deal column's own miss that day: the market traded 5bp above it.
    assert sold["deal_error_bp"] == pytest.approx(5.0)
    assert sold["screen_error_bp"] == pytest.approx(10.0)
    # An auction fill above the weighted average is a cheaper purchase.
    assert auctioned["cost_vs_auction_bp"] == pytest.approx(-10.0)
    # A forward is listed, never compared with spot levels.
    assert forward["cost_vs_deal_bp"] != forward["cost_vs_deal_bp"]        # NaN

    summary = fills.summarise(frame)
    assert summary["secondary"]["n"] == 2
    assert summary["secondary"]["cost_vs_market_bp"] == pytest.approx(7.5)
    assert summary["auction"] == {"n": 1, "cost_vs_auction_bp": pytest.approx(-10.0),
                                  "cost_vs_deal_bp": pytest.approx(-25.0)}


def test_private_fills_are_kept_out_of_git():
    from pathlib import Path
    ignored = (Path(__file__).parent.parent / ".gitignore").read_text().splitlines()
    assert "private/" in ignored
    assert fills.DEFAULT_CSV.parent.name == "private"
