"""What your book is worth, what it earns, and what a curve move does to it.

    python -m book.risk                      # private/positions.csv, newest day
    python -m book.risk --csv my.csv --date 2026-12-18 --mark screen

Everything else in this repository is about the market. This is about a
position in it, which is the fourth item on docs/RESEARCH.md's list of what
could work ("with holdings entered, the page can mark them at dealing
levels rather than the screen, and show risk on executed volatility").

**Marks.** Each bond is valued at one of three yields:

* `deal` (the default): where it is expected to trade next, from
  `signals/dealing.py`. Walk-forward it has missed the next day's trades by
  12.4bp on average, against 26.0bp for the screen, so it is the better
  estimate of what the bond would fetch.
* `screen`: the PDMO quote mid. Indicative, and about a day behind trades.
* `curve`: the fitted Nelson-Siegel yield at the bond's maturity, which
  says what the bond would be worth if it sat exactly on the curve.

A line with its own `mark_pct` in the file is valued at that yield
whatever the mode, and labelled `own`.

The screen-against-deal difference is printed for the whole book, because
on a day when the two disagree a valuation built on the screen is the one
the market will not pay.

**Risk** is measured by full repricing on real cash-flow dates
(`curves/bondmath.py`), not by duration arithmetic, so it stays right for
large moves and short bonds:

* DV01: rupees lost for a 1bp rise in every yield, by line and by maturity
  bucket.
* Factor DV01s: rupees lost for a 1bp rise in each Nelson-Siegel factor.
  Level moves every maturity alike; slope moves the short end most and the
  long end hardly at all; curvature moves the middle. These are the same
  three pieces `book.pnl` splits a day's curve move into, so a P&L can be
  read against them.
* Scenarios: parallel moves, steepeners and flatteners, a belly move, a
  one-standard-deviation 20-day move as executed trades have actually
  moved (about 1.6x what the screen shows), and the worst 20-day move the
  fitted curve has made in this data, replayed on today's book. The shaped
  scenarios are drawn through the curve's own factors, so a "2s10s +50bp
  steepener" bends smoothly the way this curve can bend rather than
  pivoting on a kink.

**Carry**, a year ahead at an unchanged curve:

* income: each bond's yield on its dirty value (coupon plus the pull
  towards 100);
* roll: the price gain as each bond ages a quarter down the fitted curve,
  annualised, the same rule `signals/carry.py` uses;
* funding: the REPO rows in the file at their own rates, less what any
  CASH rows earn at theirs. With neither
  the book is shown funded in full at the 12-month bill plus 5bp, as the
  public report does, and labelled as an assumption.

**Not modelled**, and said here so it is not assumed: repo haircuts and
margin calls, tax, the bond-specific move in a scenario (every bond moves
with the curve), and anything settled after the valuation date.
"""

import argparse
import datetime as dt
import math

import numpy as np

from book import positions as positions_module
from curves import bondmath as bm
from curves import nelson_siegel as ns
from pipeline import db

MARKS = ("deal", "screen", "curve")
STALE_QUOTE_DAYS = 7                    # an older quote is not a mark
ROLL_HORIZON_YEARS = 0.25               # as signals/carry.py
BUCKETS = ((0, 2), (2, 5), (5, 8), (8, 12), (12, 99))
WORST_MOVE_DAYS = 20                    # trading days, for the historical stress
DAYS_A_YEAR = 365.0


# ---------------------------------------------------------------------------
# Market inputs
# ---------------------------------------------------------------------------

def latest_date(conn) -> str | None:
    row = conn.execute("SELECT MAX(obs_date) AS d FROM curve_fits").fetchone()
    return row["d"] if row and row["d"] else None


def curve_on(conn, obs_date: str) -> dict:
    row = conn.execute("SELECT * FROM curve_fits WHERE obs_date = ?", (obs_date,)).fetchone()
    if not row:
        raise SystemExit(f"no fitted curve on {obs_date}: run python -m curves.fit")
    return {"betas": np.array([row["beta0"], row["beta1"], row["beta2"]], dtype=float),
            "lam": float(row["lambda_years"]), "obs_date": obs_date}


def screen_yield(conn, isin: str, obs_date: str) -> tuple[float, str] | None:
    """The newest quote mid on or before `obs_date`, if recent enough."""
    earliest = (dt.date.fromisoformat(obs_date)
                - dt.timedelta(days=STALE_QUOTE_DAYS)).isoformat()
    row = conn.execute(
        """SELECT obs_date, mid_yield FROM observations
            WHERE isin = ? AND source = 'pdmo_daily' AND mid_yield IS NOT NULL
              AND obs_date <= ? AND obs_date >= ?
            ORDER BY obs_date DESC LIMIT 1""", (isin, obs_date, earliest)).fetchone()
    return (float(row["mid_yield"]), row["obs_date"]) if row else None


def tau_years(maturity: str, obs_date: str) -> float:
    """Years to maturity on the curve fit's own clock (curves/fit.py)."""
    return (dt.date.fromisoformat(maturity) - dt.date.fromisoformat(obs_date)).days / 365.25


def deal_yields(conn, obs_date: str) -> dict:
    """{isin: expected dealing yield}, or {} if the forecast cannot be made."""
    from signals import dealing
    try:
        forecast = dealing.forecast(conn, obs_date)
    except Exception:          # a forecast is a refinement; never block a valuation
        return {}
    if not forecast:
        return {}
    return {isin: facts["expected_yield"] for isin, facts in forecast["bonds"].items()}


# ---------------------------------------------------------------------------
# One line
# ---------------------------------------------------------------------------

def line_value(bond, yield_pct: float, settle: dt.date) -> dict:
    """Value and risk of one bond line at a yield, in rupees."""
    maturity = dt.date.fromisoformat(bond.maturity)
    quote = bm.price(yield_pct, bond.coupon_pct, maturity, settle)
    scale = bond.face_lkr / 100.0
    return {"yield": yield_pct, "clean": quote.clean, "dirty": quote.dirty,
            "accrued": quote.accrued,
            "value_lkr": scale * quote.dirty,
            "dv01_lkr": scale * bm.dv01(yield_pct, bond.coupon_pct, maturity, settle),
            "duration": bm.modified_duration(yield_pct, bond.coupon_pct, maturity, settle)}


def reprice(bond, yield_pct: float, shift_bp: float, settle: dt.date) -> float:
    """Rupee P&L of one line if its yield moves by `shift_bp`."""
    maturity = dt.date.fromisoformat(bond.maturity)
    before = bm.price(yield_pct, bond.coupon_pct, maturity, settle).dirty
    after = bm.price(yield_pct + shift_bp / 100.0, bond.coupon_pct, maturity, settle).dirty
    return bond.face_lkr / 100.0 * (after - before)


def loadings(tau: float, lam: float) -> np.ndarray:
    """How much each Nelson-Siegel factor moves the yield at `tau`."""
    return ns.design_matrix([tau], lam)[0]


# ---------------------------------------------------------------------------
# The book
# ---------------------------------------------------------------------------

def snapshot(conn, book, obs_date: str, mark: str = "deal") -> dict:
    """Every line marked and measured. Raises if a bond has no usable mark."""
    if mark not in MARKS:
        raise ValueError(f"mark must be one of {MARKS}")
    curve = curve_on(conn, obs_date)
    deals = deal_yields(conn, obs_date) if mark == "deal" else {}
    settle = dt.date.fromisoformat(obs_date)
    lines, notes = [], []
    for bond in book.bonds:
        tau = tau_years(bond.maturity, obs_date)
        if tau <= 0:
            raise SystemExit(f"{bond.label} matured on {bond.maturity}; take it out of the file")
        fitted = float(ns.predict([tau], curve["betas"], curve["lam"])[0])
        screen = screen_yield(conn, bond.isin, obs_date)
        if bond.mark_pct is not None:
            used, source = bond.mark_pct, "own"
        elif mark == "curve":
            used, source = fitted, "curve"
        elif mark == "deal" and bond.isin in deals:
            used, source = deals[bond.isin], "deal"
        elif screen:
            used, source = screen[0], "screen"
            if mark == "deal":
                notes.append(f"{bond.label}: no dealing forecast, marked at the screen")
        else:
            used, source = fitted, "curve"
            notes.append(f"{bond.label}: no quote within {STALE_QUOTE_DAYS} days, "
                         f"marked on the fitted curve")
        if screen and screen[1] != obs_date and source == "screen":
            notes.append(f"{bond.label}: last quoted {screen[1]}")
        line = line_value(bond, used, settle)
        screen_value = (line_value(bond, screen[0], settle)["value_lkr"]
                        if screen else line["value_lkr"])
        line.update({"bond": bond, "tau": tau, "mark": source, "fitted": fitted,
                     "screen": screen[0] if screen else None,
                     "screen_value_lkr": screen_value,
                     "loadings": loadings(tau, curve["lam"])})
        lines.append(line)
    return {"obs_date": obs_date, "mark": mark, "curve": curve, "lines": lines,
            "notes": notes, "funding": book.funding}


def totals(snap: dict) -> dict:
    lines = snap["lines"]
    value = sum(line["value_lkr"] for line in lines)
    cash = sum(f.cash_lkr for f in snap["funding"])
    dv01 = sum(line["dv01_lkr"] for line in lines)
    out = {"value_lkr": value, "screen_value_lkr": sum(l["screen_value_lkr"] for l in lines),
           "face_lkr": sum(line["bond"].face_lkr for line in lines),
           "repo_lkr": cash, "equity_lkr": value + cash, "dv01_lkr": dv01,
           "duration": dv01 / value * 1e4 if value else 0.0}
    out["leverage"] = value / out["equity_lkr"] if out["equity_lkr"] > 0 else None
    return out


def bucket_dv01(snap: dict) -> list[tuple[str, float]]:
    out = []
    for low, high in BUCKETS:
        amount = sum(l["dv01_lkr"] for l in snap["lines"] if low <= l["tau"] < high)
        name = f"{low}-{high}y" if high < 99 else f"{low}y+"
        out.append((name, amount))
    return out


def factor_dv01(snap: dict) -> dict:
    """Rupees lost for a 1bp rise in each factor, by full repricing."""
    settle = dt.date.fromisoformat(snap["obs_date"])
    names = ("level", "slope", "curvature")
    return {name: -sum(reprice(l["bond"], l["yield"], float(l["loadings"][k]), settle)
                       for l in snap["lines"])
            for k, name in enumerate(names)}


# ---------------------------------------------------------------------------
# Scenarios
# ---------------------------------------------------------------------------

def _two_point(lam: float, short_bp: float, long_bp: float,
               short_tau: float = 2.0, long_tau: float = 10.0) -> np.ndarray:
    """Factor moves (level, slope, 0) that move `short_tau` and `long_tau` by
    the given amounts. Through the curve's own factors, so it bends smoothly."""
    a = np.array([[1.0, loadings(short_tau, lam)[1]], [1.0, loadings(long_tau, lam)[1]]])
    level, slope = np.linalg.solve(a, np.array([short_bp, long_bp]))
    return np.array([level, slope, 0.0])


def worst_curve_move(conn, snap: dict, days: int = WORST_MOVE_DAYS) -> dict | None:
    """The fitted curve's `days`-trading-day move that would have hurt this
    book most, replayed on today's lines. Only pairs of days on the same
    lambda are compared, so a factor change means the same thing at both."""
    fits = conn.execute(
        """SELECT obs_date, beta0, beta1, beta2, lambda_years FROM curve_fits
            ORDER BY obs_date""").fetchall()
    if len(fits) <= days:
        return None
    lam = snap["curve"]["lam"]
    load = np.array([l["loadings"] for l in snap["lines"]])        # lines x 3
    dv01 = np.array([l["dv01_lkr"] for l in snap["lines"]])
    worst = None
    for start, end in zip(fits[:-days], fits[days:]):
        if not (math.isclose(start["lambda_years"], lam)
                and math.isclose(end["lambda_years"], lam)):
            continue
        move = np.array([end[k] - start[k] for k in ("beta0", "beta1", "beta2")]) * 100.0
        first_order = -float(dv01 @ (load @ move))     # quick screen, then reprice the worst
        if worst is None or first_order < worst[0]:
            worst = (first_order, start["obs_date"], end["obs_date"], move)
    if worst is None:
        return None
    _, start, end, move = worst
    return {"name": f"worst {days}-day curve move ({start} to {end})",
            "factors_bp": move}


def scenario_list(conn, snap: dict) -> list[dict]:
    lam = snap["curve"]["lam"]
    out = [{"name": f"parallel {bp:+d}bp", "factors_bp": np.array([bp, 0.0, 0.0])}
           for bp in (-100, -50, -25, 25, 50, 100)]
    out += [
        {"name": "bear steepener: 2y flat, 10y +50bp", "factors_bp": _two_point(lam, 0, 50)},
        {"name": "bull flattener: 2y flat, 10y -50bp", "factors_bp": _two_point(lam, 0, -50)},
        {"name": "bear flattener: 2y +50bp, 10y flat", "factors_bp": _two_point(lam, 50, 0)},
        {"name": "front-end hike: 2y +100bp, 10y +25bp",
         "factors_bp": _two_point(lam, 100, 25)},
        {"name": "belly +50bp at 5y (curvature)",
         "factors_bp": np.array([0.0, 0.0, 50.0 / loadings(5.0, lam)[2]])},
    ]
    from signals import executed
    figures = executed.stored(conn)
    if "executed_vol_bp" in figures:
        size = figures["executed_vol_bp"]
        out.append({"name": f"20-day 1 sd on executed trades: +{size:.0f}bp "
                            f"(screen shows {figures['screen_vol_bp']:.0f}bp)",
                    "factors_bp": np.array([size, 0.0, 0.0])})
    worst = worst_curve_move(conn, snap)
    if worst:
        out.append(worst)
    return out


def run_scenario(snap: dict, factors_bp: np.ndarray) -> dict:
    """Full repricing of every line under a factor move. Returns rupees."""
    settle = dt.date.fromisoformat(snap["obs_date"])
    by_line = []
    for line in snap["lines"]:
        shift = float(line["loadings"] @ factors_bp)
        by_line.append((line["bond"].label, shift,
                        reprice(line["bond"], line["yield"], shift, settle)))
    return {"pnl_lkr": sum(item[2] for item in by_line), "by_line": by_line}


# ---------------------------------------------------------------------------
# Carry
# ---------------------------------------------------------------------------

def carry(conn, snap: dict) -> dict:
    """A year's income, roll and funding at an unchanged curve, in rupees."""
    curve = snap["curve"]
    income = roll = 0.0
    for line in snap["lines"]:
        income += line["value_lkr"] * line["yield"] / 100.0
        aged = max(line["tau"] - ROLL_HORIZON_YEARS, 0.02)
        drop_bp = (float(ns.predict([line["tau"]], curve["betas"], curve["lam"])[0])
                   - float(ns.predict([aged], curve["betas"], curve["lam"])[0])) * 100.0
        roll += line["dv01_lkr"] * drop_bp / ROLL_HORIZON_YEARS
    if snap["funding"]:
        cost = sum(f.cash_lkr * f.rate_pct / 100.0 for f in snap["funding"])
        basis = "repo and cash rows in the file"
        rate = None
    else:
        from signals import carry as public_carry
        money = public_carry.funding_rate(conn, snap["obs_date"])
        rate = money["rate_pct"] if money else None
        value = sum(line["value_lkr"] for line in snap["lines"])
        cost = -value * rate / 100.0 if rate is not None else 0.0
        basis = ("assumed: the whole book funded at the 12m bill + 5bp"
                 if rate is not None else "no funding rate available")
    net = income + roll + cost
    return {"income_lkr": income, "roll_lkr": roll, "funding_lkr": cost,
            "net_lkr": net, "per_day_lkr": net / DAYS_A_YEAR, "basis": basis,
            "coupons_lkr": sum(line["bond"].face_lkr * line["bond"].coupon_pct / 100.0
                               for line in snap["lines"]),
            "rate_pct": rate}


# ---------------------------------------------------------------------------
# Printing
# ---------------------------------------------------------------------------

def _m(amount: float) -> str:
    """Rupees as millions with two decimals, signed."""
    return f"{amount / 1e6:+,.2f}"


def report(conn, book, obs_date: str, mark: str = "deal") -> str:
    snap = snapshot(conn, book, obs_date, mark)
    total = totals(snap)
    out = [f"Book as of {obs_date}, marked at {mark} levels ({book.source})",
           "Rupee amounts in millions. Nothing here is written anywhere.", ""]

    out.append(f"  {'bond':<16}{'face':>10}{'mark':>8}{'yield':>8}{'screen':>8}"
               f"{'curve':>8}{'clean':>8}{'value':>10}{'dur':>6}{'DV01':>9}")
    for l in snap["lines"]:
        screen = f"{l['screen']:.2f}" if l["screen"] is not None else "-"
        out.append(f"  {l['bond'].label:<16}{l['bond'].face_lkr / 1e6:>10,.1f}"
                   f"{l['mark']:>8}{l['yield']:>8.2f}{screen:>8}{l['fitted']:>8.2f}"
                   f"{l['clean']:>8.2f}{l['value_lkr'] / 1e6:>10,.2f}{l['duration']:>6.2f}"
                   f"{l['dv01_lkr'] / 1e6:>9.3f}"
                   + (f"  {l['bond'].note}" if l["bond"].note else ""))
    out.append("")
    out.append(f"  value {total['value_lkr'] / 1e6:,.2f} (at the screen "
               f"{total['screen_value_lkr'] / 1e6:,.2f}, difference "
               f"{_m(total['value_lkr'] - total['screen_value_lkr'])})")
    if snap["funding"]:
        lev = f", leverage {total['leverage']:.2f}x" if total["leverage"] else ""
        out.append(f"  repo and cash {_m(total['repo_lkr'])}, equity (bonds plus repo and cash) "
                   f"{total['equity_lkr'] / 1e6:,.2f}{lev}")
    out.append(f"  DV01 {total['dv01_lkr'] / 1e6:.3f} per bp (lost if every yield rises 1bp); "
               f"duration {total['duration']:.2f}y")
    out.append("  DV01 by maturity: " + ", ".join(
        f"{name} {amount / 1e6:.3f}" for name, amount in bucket_dv01(snap) if amount))
    factors = factor_dv01(snap)
    out.append(f"  DV01 by curve factor: level {factors['level'] / 1e6:.3f}, "
               f"slope {factors['slope'] / 1e6:.3f}, curvature {factors['curvature'] / 1e6:.3f}")

    out += ["", "Scenarios (full repricing, every bond moving with the curve):"]
    for scenario in scenario_list(conn, snap):
        result = run_scenario(snap, scenario["factors_bp"])
        out.append(f"  {scenario['name']:<58}{_m(result['pnl_lkr']):>10}")
    out.append("  The screen-based curve moves understate executed moves; see the 1 sd line.")

    money = carry(conn, snap)
    out += ["", "Carry over a year at an unchanged curve:",
            f"  income {_m(money['income_lkr'])} (coupons {_m(money['coupons_lkr'])}, the rest "
            f"is the pull to par), roll {_m(money['roll_lkr'])}, "
            f"funding {_m(money['funding_lkr'])}",
            f"  net {_m(money['net_lkr'])} a year, {money['per_day_lkr'] / 1e3:+,.0f} thousand a day"
            f"  (funding: {money['basis']})"]
    if snap["funding"] and total["equity_lkr"] > 0:
        out.append(f"  on equity of {total['equity_lkr'] / 1e6:,.2f}: "
                   f"{money['net_lkr'] / total['equity_lkr'] * 100:.1f}% a year")
    breakeven = money["net_lkr"] / total["dv01_lkr"] if total["dv01_lkr"] else None
    if breakeven is not None:
        out.append(f"  a year's carry is used up by a rise of {breakeven:.0f}bp in every yield")
    if snap["notes"]:
        out += [""] + [f"  note: {note}" for note in snap["notes"]]
    out += ["", "Not modelled: repo haircuts and margin calls, tax, bond-specific moves "
                "in the scenarios."]
    return "\n".join(out)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--csv", help="positions file (default private/positions.csv)")
    parser.add_argument("--date", help="valuation date (default: the newest fitted day)")
    parser.add_argument("--mark", choices=MARKS, default="deal")
    args = parser.parse_args()
    conn = db.connect()
    obs_date = args.date or latest_date(conn)
    if not obs_date:
        raise SystemExit("no fitted curves yet: run python -m curves.fit")
    book = positions_module.load(conn, args.csv)
    print(report(conn, book, obs_date, args.mark))


if __name__ == "__main__":
    main()
