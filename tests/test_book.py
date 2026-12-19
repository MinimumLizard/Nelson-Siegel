"""The private book tools (book/): positions, risk, scenarios, carry, P&L.

Every position here is made up. Real positions live in private/, which git
ignores, and nothing in book/ writes to the database or the page.
"""

import datetime as dt
import subprocess
from pathlib import Path

import numpy as np
import pytest

from book import pnl, positions, risk
from curves import bondmath as bm
from curves import nelson_siegel as ns
from pipeline import db, isin

LAM = 2.82
BETAS = {"2026-12-17": (13.0, -3.0, 1.0), "2026-12-18": (13.1, -3.1, 1.2)}
BONDS = [  # (series label, coupon, maturity)
    ("10.85%2036A", 10.85, dt.date(2036, 8, 15)),
    ("11.70%2034A", 11.70, dt.date(2034, 10, 15)),
    ("11.00%2029A", 11.00, dt.date(2029, 5, 15)),
]


def _isin(maturity: dt.date) -> str:
    return isin.build(10, maturity)


@pytest.fixture
def conn(tmp_path):
    conn = db.connect(tmp_path / "book.sqlite")
    for label, coupon, maturity in BONDS:
        db.upsert_bond(conn, _isin(maturity), coupon, maturity.isoformat(), 10,
                       "2026-01-01", series_label=label)
    for day, betas in BETAS.items():
        conn.execute(
            """INSERT INTO curve_fits (obs_date, beta0, beta1, beta2, lambda_years,
                                       n_quotes, rmse_bp, n_trades)
               VALUES (?, ?, ?, ?, ?, 10, 5.0, 0)""", (day, *betas, LAM))
        for k, (label, coupon, maturity) in enumerate(BONDS):
            tau = (maturity - dt.date.fromisoformat(day)).days / 365.25
            mid = float(ns.predict([tau], betas, LAM)[0]) + 0.05 * (k - 1)
            if day == "2026-12-18":
                mid += 0.02 * k          # some bond-specific move
            db.upsert_quote(conn, day, _isin(maturity), mid + 0.08, mid - 0.08,
                            None, None, "t")
    conn.commit()
    return conn


def _write(tmp_path, text: str) -> Path:
    path = tmp_path / "positions.csv"
    path.write_text(text)
    return path


BOOK_CSV = """bond,face_lkr,rate_pct,note
10.85%2036A,"200,000,000",,
LKB01034J151,Rs 150000000,,by ISIN
11.00%2029 'A',-50000000,,a short
REPO,-250000000,9.50,
"""


# ---------------------------------------------------------------------------
# Positions
# ---------------------------------------------------------------------------

def test_positions_resolve_by_label_isin_and_quoted_letter(conn, tmp_path):
    book = positions.load(conn, _write(tmp_path, BOOK_CSV.replace(
        "LKB01034J151", _isin(dt.date(2034, 10, 15)))))
    assert [b.label for b in book.bonds] == ["10.85%2036A", "11.70%2034A", "11.00%2029A"]
    assert [b.face_lkr for b in book.bonds] == [200e6, 150e6, -50e6]
    assert book.funding[0].cash_lkr == -250e6 and book.funding[0].rate_pct == 9.50


def test_letter_free_match_only_when_unique(conn):
    assert positions.resolve(conn, "10.85%2036")["series_label"] == "10.85%2036A"
    db.upsert_bond(conn, isin.build(11, dt.date(2036, 9, 15)), 10.85, "2036-09-15", 11,
                   "2026-01-01", series_label="10.85%2036B")
    assert positions.resolve(conn, "10.85%2036") is None       # two candidates: no guess
    assert positions.resolve(conn, "10.85%2036B")["maturity_date"] == "2036-09-15"


@pytest.mark.parametrize("text, message", [
    ("bond,face_lkr\n9.99%2031A,100\n", "not a bond"),
    ("bond,face_lkr\n10.85%2036A,lots\n", "not a number"),
    ("bond,face_lkr,rate_pct\nREPO,-100,\n", "needs rate_pct"),
    ("bond,face_lkr,rate_pct\n10.85%2036A,1\nREPO,-100,55\n", "implausible"),
    ("bond\n10.85%2036A\n", "missing column"),
])
def test_bad_rows_stop_the_run_and_name_the_row(conn, tmp_path, text, message):
    with pytest.raises(positions.PositionError, match=message):
        positions.load(conn, _write(tmp_path, text))


def test_the_private_folder_is_ignored_by_git():
    root = Path(__file__).resolve().parent.parent
    if not (root / ".git").exists():
        pytest.skip("not a git checkout")
    ignored = subprocess.run(["git", "check-ignore", "-q", "private/positions.csv"],
                             cwd=root, check=False)
    assert ignored.returncode == 0, "private/positions.csv would be committed"


# ---------------------------------------------------------------------------
# Risk
# ---------------------------------------------------------------------------

@pytest.fixture
def book(conn, tmp_path):
    return positions.load(conn, _write(tmp_path, BOOK_CSV.replace(
        "LKB01034J151", _isin(dt.date(2034, 10, 15)))))


def test_snapshot_values_lines_exactly_and_nets_the_repo(conn, book):
    snap = risk.snapshot(conn, book, "2026-12-18", mark="screen")
    first = snap["lines"][0]
    expected = bm.price(first["yield"], 10.85, dt.date(2036, 8, 15), dt.date(2026, 12, 18))
    assert first["value_lkr"] == pytest.approx(200e6 / 100 * expected.dirty)
    total = risk.totals(snap)
    assert total["equity_lkr"] == pytest.approx(total["value_lkr"] - 250e6)
    assert total["dv01_lkr"] == pytest.approx(sum(l["dv01_lkr"] for l in snap["lines"]))
    # A short line carries negative risk.
    assert snap["lines"][2]["dv01_lkr"] < 0


def test_curve_mark_uses_the_fitted_yield(conn, book):
    snap = risk.snapshot(conn, book, "2026-12-18", mark="curve")
    for line in snap["lines"]:
        assert line["yield"] == pytest.approx(line["fitted"])
        assert line["mark"] == "curve"


def test_deal_mark_falls_back_to_the_screen_and_says_so(conn, book):
    snap = risk.snapshot(conn, book, "2026-12-18", mark="deal")   # no trades: no forecast
    assert all(line["mark"] == "screen" for line in snap["lines"])
    assert any("no dealing forecast" in note for note in snap["notes"])


def test_parallel_scenario_matches_full_repricing_and_level_dv01(conn, book):
    snap = risk.snapshot(conn, book, "2026-12-18", mark="screen")
    result = risk.run_scenario(snap, np.array([100.0, 0.0, 0.0]))
    settle = dt.date(2026, 12, 18)
    direct = sum(risk.reprice(l["bond"], l["yield"], 100.0, settle) for l in snap["lines"])
    assert result["pnl_lkr"] == pytest.approx(direct)
    # A small parallel move is the DV01 to first order.
    small = risk.run_scenario(snap, np.array([1.0, 0.0, 0.0]))["pnl_lkr"]
    assert small == pytest.approx(-risk.totals(snap)["dv01_lkr"], rel=0.01)
    assert risk.factor_dv01(snap)["level"] == pytest.approx(-small, rel=1e-9)


def test_two_point_twist_hits_both_maturities():
    factors = risk._two_point(LAM, 0.0, 50.0)
    assert float(risk.loadings(2.0, LAM) @ factors) == pytest.approx(0.0, abs=1e-9)
    assert float(risk.loadings(10.0, LAM) @ factors) == pytest.approx(50.0)


def test_scenarios_include_the_worst_historical_move(conn, book):
    snap = risk.snapshot(conn, book, "2026-12-18", mark="screen")
    worst = risk.worst_curve_move(conn, snap, days=1)
    assert worst["factors_bp"] == pytest.approx(np.array([10.0, -10.0, 20.0]))
    names = [s["name"] for s in risk.scenario_list(conn, snap)]
    assert any(name.startswith("parallel +100") for name in names)
    assert any("steepener" in name for name in names)


def test_carry_uses_the_repo_rows(conn, book):
    snap = risk.snapshot(conn, book, "2026-12-18", mark="screen")
    money = risk.carry(conn, snap)
    assert money["funding_lkr"] == pytest.approx(-250e6 * 0.095)
    assert money["net_lkr"] == pytest.approx(
        money["income_lkr"] + money["roll_lkr"] + money["funding_lkr"])


def test_report_prints_without_error(conn, book):
    text = risk.report(conn, book, "2026-12-18", mark="screen")
    assert "DV01" in text and "Scenarios" in text and "Carry" in text


# ---------------------------------------------------------------------------
# P&L attribution
# ---------------------------------------------------------------------------

def test_pieces_add_up_to_the_total_exactly(conn, book):
    result = pnl.attribute(conn, book, "2026-12-17", "2026-12-18")
    for line in result["lines"]:
        assert sum(line[name] for name in pnl.PIECES) == pytest.approx(line["total"], abs=1e-6)
    assert result["funding_lkr"] == pytest.approx(-250e6 * 0.095 / 365)


def test_factor_pieces_follow_the_curve_move(conn, book):
    """The curve's level rose 10bp and slope fell 10bp: a long line loses on
    level, and the bond pieces carry only the residual change."""
    result = pnl.attribute(conn, book, "2026-12-17", "2026-12-18")
    long_2036 = result["lines"][0]
    assert long_2036["level"] < 0
    assert long_2036["residual_change_bp"] == pytest.approx(0.0, abs=1e-6)
    third = result["lines"][2]
    assert third["residual_change_bp"] == pytest.approx(4.0, abs=1e-6)
    assert third["bond"] > 0        # short line, its yield rose against the curve


def test_unchanged_yield_through_a_coupon_earns_the_coupon(tmp_path):
    bond = positions.Bond("X", "10.85%2036A", 10.85, "2036-08-15", 100e6)
    curve = {"betas": np.array([12.0, 0.0, 0.0]), "lam": LAM}      # flat: no roll
    line = pnl.attribute_line(bond, 12.0, 12.0, curve, curve,
                              dt.date(2026, 8, 1), dt.date(2026, 8, 31))
    assert line["coupons_lkr"] == pytest.approx(100e6 * 10.85 / 200)
    assert line["carry"] > 0
    assert line["roll"] == pytest.approx(0.0, abs=1e-6)
    assert line["level"] == line["slope"] == line["curvature"] == pytest.approx(0.0, abs=1e-6)
    assert line["total"] == pytest.approx(line["carry"])


def test_own_mark_overrides_the_mode_for_that_line(conn, tmp_path):
    book = positions.load(conn, _write(
        tmp_path, "bond,face_lkr,mark_pct\n10.85%2036A,100000000,12.50\n11.70%2034A,1000000,\n"))
    snap = risk.snapshot(conn, book, "2026-12-18", mark="curve")
    assert snap["lines"][0]["mark"] == "own" and snap["lines"][0]["yield"] == 12.50
    assert snap["lines"][1]["mark"] == "curve"
    with pytest.raises(positions.PositionError, match="implausible"):
        positions.load(conn, _write(tmp_path, "bond,face_lkr,mark_pct\n10.85%2036A,1,95\n"))


def test_cash_rows_add_to_equity_and_earn_their_rate(conn, tmp_path):
    book = positions.load(conn, _write(tmp_path, BOOK_CSV.replace(
        "LKB01034J151", _isin(dt.date(2034, 10, 15))) + "CASH,40000000,9.0,MMF\n"))
    snap = risk.snapshot(conn, book, "2026-12-18", mark="screen")
    total = risk.totals(snap)
    assert total["equity_lkr"] == pytest.approx(total["value_lkr"] - 250e6 + 40e6)
    assert risk.carry(conn, snap)["funding_lkr"] == pytest.approx(-250e6 * 0.095 + 40e6 * 0.09)
    with pytest.raises(positions.PositionError, match="positive"):
        positions.load(conn, _write(tmp_path, "bond,face_lkr,rate_pct\n10.85%2036A,1,\nCASH,-5,9\n"))


# ---------------------------------------------------------------------------
# Margin cushion and forwards
# ---------------------------------------------------------------------------

LEGS_CSV = """bond,face_lkr,rate_pct,mark_pct,leg,haircut_pct,settle,trade_yield_pct,note
10.85%2036A,100000000,,12.00,A,,,,
11.70%2034A,50000000,,12.00,A,,,,
11.70%2034A,20000000,,12.00,,,,,free
REPO,-120000000,9.50,,A,10,,,
10.85%2036A,40000000,9.50,12.00,,,2027-03-15,12.40,forward
"""


@pytest.fixture
def legged(conn, tmp_path):
    return positions.load(conn, _write(tmp_path, LEGS_CSV))


def test_cushion_is_pledged_value_after_haircut_less_cash_owed(conn, legged):
    snap = risk.snapshot(conn, legged, "2026-12-18")
    pledged = sum(l["value_lkr"] for l in risk.holdings(snap) if l["bond"].leg == "A")
    (leg,) = risk.cushions(snap)
    assert leg["pledged_lkr"] == pytest.approx(pledged)
    assert leg["cushion_lkr"] == pytest.approx(pledged * 0.90 - 120e6)
    assert len(leg["bonds"]) == 2                       # the free slice is not pledged


def test_cushion_breakeven_is_where_the_cushion_reaches_zero(conn, legged):
    snap = risk.snapshot(conn, legged, "2026-12-18")
    edge = risk.cushion_breakeven_bp(snap, "A")
    assert edge and 0 < edge < 2000
    assert risk.cushions(snap, edge)[0]["cushion_lkr"] == pytest.approx(0.0, abs=1.0)
    assert risk.cushions(snap, 25.0)[0]["cushion_lkr"] < risk.cushions(snap)[0]["cushion_lkr"]


def test_forward_is_worth_nothing_at_its_contract_yield_and_gains_below_it(conn, tmp_path):
    at_contract = positions.load(conn, _write(tmp_path, LEGS_CSV.replace(
        "9.50,12.00,,,2027-03-15", "9.50,12.40,,,2027-03-15")))
    snap = risk.snapshot(conn, at_contract, "2026-12-18")
    assert risk.forwards(snap)[0]["value_lkr"] == pytest.approx(0.0, abs=1e-6)

    snap = risk.snapshot(conn, positions.load(conn, _write(tmp_path, LEGS_CSV)), "2026-12-18")
    fwd = risk.forwards(snap)[0]
    settle, maturity = dt.date(2027, 3, 15), dt.date(2036, 8, 15)
    discount = 1 + 0.095 * (settle - dt.date(2026, 12, 18)).days / 365
    expected = 40e6 / 100 * (bm.price(12.00, 10.85, maturity, settle).dirty
                             - bm.price(12.40, 10.85, maturity, settle).dirty) / discount
    assert fwd["value_lkr"] == pytest.approx(expected)
    assert fwd["value_lkr"] > 0 and fwd["dv01_lkr"] > 0


def test_forwards_count_in_risk_and_equity_but_not_in_carry_or_value(conn, legged):
    snap = risk.snapshot(conn, legged, "2026-12-18")
    total = risk.totals(snap)
    fwd = risk.forwards(snap)[0]
    assert total["value_lkr"] == pytest.approx(sum(l["value_lkr"] for l in risk.holdings(snap)))
    assert total["equity_lkr"] == pytest.approx(total["value_lkr"] - 120e6 + fwd["value_lkr"])
    assert total["dv01_lkr"] == pytest.approx(total["held_dv01_lkr"] + fwd["dv01_lkr"])
    income = sum(l["value_lkr"] * l["yield"] / 100 for l in risk.holdings(snap))
    assert risk.carry(conn, snap)["income_lkr"] == pytest.approx(income)
    text = risk.report(conn, legged, "2026-12-18")
    assert "Margin cushion" in text and "Forwards" in text


@pytest.mark.parametrize("text, message", [
    ("bond,face_lkr,leg\n10.85%2036A,1,Z\n", "no REPO row has that leg"),
    ("bond,face_lkr,settle\n10.85%2036A,1,2027-01-01\n", "needs both"),
    ("bond,face_lkr,settle,trade_yield_pct\n10.85%2036A,1,next week,12\n", "not a date"),
    ("bond,face_lkr,settle,trade_yield_pct\n10.85%2036A,1,2037-01-01,12\n", "matures"),
    ("bond,face_lkr,rate_pct,leg,haircut_pct\n10.85%2036A,1,,,\nREPO,-1,9,A,95\n", "haircut"),
])
def test_bad_leg_and_forward_rows_are_refused(conn, tmp_path, text, message):
    with pytest.raises(positions.PositionError, match=message):
        positions.load(conn, _write(tmp_path, text))


def test_pnl_leaves_forwards_out_and_says_so(conn, legged):
    result = pnl.attribute(conn, legged, "2026-12-17", "2026-12-18")
    assert len(result["lines"]) == 3
    assert any("forward left out" in note for note in result["notes"])
