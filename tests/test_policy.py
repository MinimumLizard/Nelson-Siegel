"""The policy rate as the report and page use it: decisions read from the
daily rates, the rate in force, and what bonds did around each change."""

import pandas as pd
import pytest

from pipeline import db, policy_rates
from signals import policy


def _rates(conn, days):
    """{date: (opr, sdfr, slfr)} into policy_rates; None is a blank cell."""
    policy_rates.store(conn, {day: {"opr_pct": opr, "sdfr_pct": sdfr, "slfr_pct": slfr}
                              for day, (opr, sdfr, slfr) in days.items()})


def test_decisions_are_the_days_the_rate_changed(tmp_path):
    conn = db.connect(tmp_path / "p.sqlite")
    _rates(conn, {
        "2024-03-25": (None, 9.0, 10.0),
        "2024-03-26": (None, 8.5, 9.5),     # a corridor cut, before the OPR
        "2024-03-27": (None, 8.5, 9.5),
        "2024-04-01": (None, 9.0, 10.0),    # a one-day slip in the data...
        "2024-04-02": (None, 8.5, 9.5),     # ...undone the next day
        "2024-11-29": (8.0, 7.5, 8.5),      # the OPR appears: not a change in it
        "2024-12-27": (None, 7.5, 8.5),     # a blank OPR is a gap, not a change
        "2024-12-30": (8.0, 7.5, 8.5),
        "2025-05-22": (7.75, 7.25, 8.25),
    })
    found = [(row["obs_date"], row["change_bp"], row["measured_on"])
             for row in policy.decisions(conn)]
    assert found == [("2024-03-26", -50.0, "sdfr_pct"),
                     ("2024-11-29", -100.0, "sdfr_pct"),
                     ("2025-05-22", -25.0, "opr_pct")]


def test_the_rate_in_force_and_its_last_change(tmp_path):
    conn = db.connect(tmp_path / "p.sqlite")
    _rates(conn, {"2026-11-19": (8.75, 8.25, 9.25), "2026-11-20": (9.0, 8.5, 9.5),
                  "2026-11-23": (None, 8.5, 9.5)})
    rates = policy.current(conn, "2026-11-23")
    assert rates["opr_pct"] == 9.0                       # carried over the blank
    assert rates["last_change"]["obs_date"] == "2026-11-20"
    line = policy.describe_current(rates, {"bills": [
        {"name": "3m", "tenor_days": 91, "way_pct": 9.35},
        {"name": "12m", "tenor_days": 364, "way_pct": 9.95}]})
    assert line == ("OPR 9.00% (corridor 8.50-9.50), raised 25bp on 2026-11-20; "
                    "against it, 3m bill 9.35% (+35bp), 12m bill 9.95% (+95bp)")
    assert policy.current(conn, "2026-11-18") is None


def _market(conn, days, traded, quoted):
    """Four bonds: their traded and quoted yields by day."""
    for day in days:
        conn.execute("""INSERT INTO curve_fits (obs_date, beta0, beta1, beta2,
                            lambda_years, n_quotes, rmse_bp, n_trades, fitted_at)
                        VALUES (?, 10, 0, 0, 2.8, 4, 5, 4, 'x')""", (day,))
        for bond in ("LKB00527I150", "LKB00428B156", "LKB00934F154", "LKB01136H151"):
            db.upsert_trade_summary(conn, day, bond, "TBond", None, None, None, None,
                                    traded[day], 10**9, 3, "t")
            db.upsert_quote(conn, day, bond, quoted[day] + 0.1, quoted[day] - 0.1,
                            100.0, 100.0, "t")
    conn.commit()


def test_around_a_change_trades_move_on_the_day_and_the_screen_the_day_after(tmp_path):
    conn = db.connect(tmp_path / "p.sqlite")
    days = [day.date().isoformat() for day in pd.bdate_range("2026-11-09", periods=15)]
    change = days[7]
    # Trades jump 21bp on the day of the change; the screen only the next day.
    traded = {day: 11.0 + (0.21 if index >= 7 else 0.0) for index, day in enumerate(days)}
    quoted = {day: 11.0 + (0.21 if index >= 8 else 0.0) for index, day in enumerate(days)}
    _market(conn, days, traded, quoted)
    _rates(conn, {day: ((9.0, 8.5, 9.5) if day >= change else (8.75, 8.25, 9.25))
                  for day in days})
    row = policy.events(conn).iloc[0]
    assert row["obs_date"] == change
    assert row["trades_day_bp"] == pytest.approx(21.0)
    assert row["screen_day_bp"] == pytest.approx(0.0)
    assert row["screen_next_bp"] == pytest.approx(21.0)
    # The page warns on the day and the day after, and not once the screen
    # has caught up.
    assert policy.recent_change(conn, change)["obs_date"] == change
    assert policy.recent_change(conn, days[8])["obs_date"] == change
    assert policy.recent_change(conn, days[9]) is None
    warning = policy.describe_recent(policy.recent_change(conn, days[8]),
                                     policy.events(conn), days[8])
    assert warning.startswith(f"the Central Bank raised the policy rate 25bp on {change}")
    assert f"of {change} (+25bp) trades moved +21bp and the screen +0bp" in warning
