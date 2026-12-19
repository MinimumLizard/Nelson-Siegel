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
  CASH rows earn at theirs. With neither, the book is shown funded in full
  at the 12-month bill plus 5bp, as the public report does, and labelled as
  an assumption.

**Margin cushion.** A REPO row with a `leg` and a `haircut_pct` is matched
to the bond rows pledged to that leg. Its cushion is their value after the
haircut less the cash owed, shown now and after parallel rises, with the
rise that would use it up. Negative means the lender can call for more.

**Forwards** are priced for their settlement date at an unchanged yield,
less what the contract pays, and discounted at their own rate if given. They
count in the DV01 and the scenarios, and earn no carry until they settle.

**Not modelled**, and said here so it is not assumed: tax, the
bond-specific move in a scenario (every bond moves with the curve), the
margin a forward itself needs, and repo interest accrued since the last
roll (enter the amount to repay if you want the cushion on that).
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

def _priced_on(bond, as_of: dt.date) -> tuple[dt.date, float]:
    """(the date the line is priced for, the factor its value is scaled by).

    A holding is priced for settlement today at face/100. A forward is
    priced for its own settlement date at an unchanged yield, the way a
    dealer prices one, and discounted back at its own rate if it has one.
    """
    scale = bond.face_lkr / 100.0
    if not bond.is_forward:
        return as_of, scale
    settle = dt.date.fromisoformat(bond.settle)
    if settle <= as_of:
        raise SystemExit(f"the {bond.label} forward settled on {bond.settle}; "
                         f"enter it as a holding")
    if bond.discount_pct:
        scale /= 1.0 + bond.discount_pct / 100.0 * (settle - as_of).days / DAYS_A_YEAR
    return settle, scale


def line_value(bond, yield_pct: float, as_of: dt.date) -> dict:
    """Value and risk of one line at a yield, in rupees.

    For a holding `value_lkr` is its dirty value. For a forward it is the
    mark-to-market: the bonds at this yield for the settlement date, less
    what the contract pays for them, so zero at the contract yield.
    """
    maturity = dt.date.fromisoformat(bond.maturity)
    priced_on, scale = _priced_on(bond, as_of)
    quote = bm.price(yield_pct, bond.coupon_pct, maturity, priced_on)
    value = scale * quote.dirty
    out = {"yield": yield_pct, "clean": quote.clean, "dirty": quote.dirty,
           "accrued": quote.accrued, "value_lkr": value, "notional_lkr": 0.0,
           "dv01_lkr": scale * bm.dv01(yield_pct, bond.coupon_pct, maturity, priced_on),
           "duration": bm.modified_duration(yield_pct, bond.coupon_pct, maturity, priced_on)}
    if bond.is_forward:
        contract = bm.price(bond.trade_yield_pct, bond.coupon_pct, maturity, priced_on).dirty
        out["value_lkr"] = value - scale * contract
        out["notional_lkr"] = bond.face_lkr / 100.0 * contract
    return out


def reprice(bond, yield_pct: float, shift_bp: float, as_of: dt.date) -> float:
    """Rupee P&L of one line if its yield moves by `shift_bp`."""
    maturity = dt.date.fromisoformat(bond.maturity)
    priced_on, scale = _priced_on(bond, as_of)
    before = bm.price(yield_pct, bond.coupon_pct, maturity, priced_on).dirty
    after = bm.price(yield_pct + shift_bp / 100.0, bond.coupon_pct, maturity, priced_on).dirty
    return scale * (after - before)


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


def holdings(snap: dict) -> list[dict]:
    return [line for line in snap["lines"] if not line["bond"].is_forward]


def forwards(snap: dict) -> list[dict]:
    return [line for line in snap["lines"] if line["bond"].is_forward]


def totals(snap: dict) -> dict:
    held = holdings(snap)
    value = sum(line["value_lkr"] for line in held)
    forward_mtm = sum(line["value_lkr"] for line in forwards(snap))
    cash = sum(f.cash_lkr for f in snap["funding"])
    held_dv01 = sum(line["dv01_lkr"] for line in held)
    dv01 = sum(line["dv01_lkr"] for line in snap["lines"])
    out = {"value_lkr": value,
           "screen_value_lkr": sum(l["screen_value_lkr"] for l in held),
           "face_lkr": sum(line["bond"].face_lkr for line in held),
           "forward_mtm_lkr": forward_mtm,
           "forward_screen_mtm_lkr": sum(l["screen_value_lkr"] for l in forwards(snap)),
           "forward_face_lkr": sum(line["bond"].face_lkr for line in forwards(snap)),
           "forward_cash_lkr": sum(line["notional_lkr"] for line in forwards(snap)),
           "repo_lkr": cash, "equity_lkr": value + cash + forward_mtm, "dv01_lkr": dv01,
           "held_dv01_lkr": held_dv01,
           "duration": held_dv01 / value * 1e4 if value else 0.0}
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
# Margin: what each repo leg's collateral covers
# ---------------------------------------------------------------------------

CUSHION_SHIFTS_BP = (25, 50, 100)
MAX_SEARCH_BP = 2000.0


def cushions(snap: dict, shift_bp: float = 0.0) -> list[dict]:
    """Each repo leg with a haircut: pledged value after the haircut, less
    the cash owed, after every yield moves by `shift_bp`.

    Negative means the lender would ask for more collateral or cash. The
    value is at this report's marks; a lender that values collateral at its
    own (often the Central Bank's average yields) will see a different
    number, which is why the yield rise that uses the cushion up is printed
    beside it: it reads the same whoever marks.
    """
    as_of = dt.date.fromisoformat(snap["obs_date"])
    out = []
    for leg in snap["funding"]:
        if not leg.leg or leg.haircut_pct is None or leg.cash_lkr >= 0:
            continue
        pledged = [line for line in holdings(snap) if line["bond"].leg == leg.leg]
        value = sum(line["value_lkr"] for line in pledged)
        if shift_bp:
            value += sum(reprice(line["bond"], line["yield"], shift_bp, as_of)
                         for line in pledged)
        cover = value * (1.0 - leg.haircut_pct / 100.0)
        out.append({"leg": leg.leg, "pledged_lkr": value, "haircut_pct": leg.haircut_pct,
                    "owed_lkr": -leg.cash_lkr, "cushion_lkr": cover + leg.cash_lkr,
                    "bonds": [line["bond"].label for line in pledged]})
    return out


def cushion_breakeven_bp(snap: dict, leg: str) -> float | None:
    """The parallel rise in yields that takes a leg's cushion to zero, by
    full repricing. None if it is already negative or nothing is pledged."""
    def cushion(shift):
        return next(c["cushion_lkr"] for c in cushions(snap, shift) if c["leg"] == leg)
    if cushion(0.0) <= 0:
        return None
    low, high = 0.0, MAX_SEARCH_BP
    if cushion(high) > 0:
        return float("inf")
    for _ in range(50):
        middle = (low + high) / 2.0
        low, high = (middle, high) if cushion(middle) > 0 else (low, middle)
    return (low + high) / 2.0


# ---------------------------------------------------------------------------
# Carry
# ---------------------------------------------------------------------------

def carry(conn, snap: dict) -> dict:
    """A year's income, roll and funding at an unchanged curve, in rupees."""
    curve = snap["curve"]
    income = roll = 0.0
    for line in holdings(snap):    # a forward earns nothing until it settles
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
        value = sum(line["value_lkr"] for line in holdings(snap))
        cost = -value * rate / 100.0 if rate is not None else 0.0
        basis = ("assumed: the whole book funded at the 12m bill + 5bp"
                 if rate is not None else "no funding rate available")
    net = income + roll + cost
    return {"income_lkr": income, "roll_lkr": roll, "funding_lkr": cost,
            "net_lkr": net, "per_day_lkr": net / DAYS_A_YEAR, "basis": basis,
            "coupons_lkr": sum(line["bond"].face_lkr * line["bond"].coupon_pct / 100.0
                               for line in holdings(snap)),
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
    for l in holdings(snap):
        screen = f"{l['screen']:.2f}" if l["screen"] is not None else "-"
        out.append(f"  {l['bond'].label:<16}{l['bond'].face_lkr / 1e6:>10,.1f}"
                   f"{l['mark']:>8}{l['yield']:>8.2f}{screen:>8}{l['fitted']:>8.2f}"
                   f"{l['clean']:>8.2f}{l['value_lkr'] / 1e6:>10,.2f}{l['duration']:>6.2f}"
                   f"{l['dv01_lkr'] / 1e6:>9.3f}"
                   + (f"  {l['bond'].note}" if l["bond"].note else ""))
    if forwards(snap):
        out += ["", "  Forwards, priced for their settlement date at an unchanged yield:",
                f"  {'bond':<16}{'face':>10}{'settles':>12}{'contract':>9}{'mark':>8}"
                f"{'yield':>8}{'pays':>10}{'MTM':>9}{'DV01':>9}"]
        for l in forwards(snap):
            b = l["bond"]
            out.append(f"  {b.label:<16}{b.face_lkr / 1e6:>10,.1f}{b.settle:>12}"
                       f"{b.trade_yield_pct:>9.2f}{l['mark']:>8}{l['yield']:>8.2f}"
                       f"{l['notional_lkr'] / 1e6:>10,.2f}{l['value_lkr'] / 1e6:>+9.2f}"
                       f"{l['dv01_lkr'] / 1e6:>9.3f}" + (f"  {b.note}" if b.note else ""))
    out.append("")
    out.append(f"  value {total['value_lkr'] / 1e6:,.2f} (at the screen "
               f"{total['screen_value_lkr'] / 1e6:,.2f}, difference "
               f"{_m(total['value_lkr'] - total['screen_value_lkr'])})")
    if forwards(snap):
        out.append(f"  forwards: MTM {_m(total['forward_mtm_lkr'])} (at the screen "
                   f"{_m(total['forward_screen_mtm_lkr'])}); settling them pays "
                   f"{total['forward_cash_lkr'] / 1e6:,.2f} for "
                   f"{total['forward_face_lkr'] / 1e6:,.1f} face")
    if snap["funding"]:
        lev = f", leverage {total['leverage']:.2f}x" if total["leverage"] else ""
        out.append(f"  repo and cash {_m(total['repo_lkr'])}, equity (bonds plus repo and cash) "
                   f"{total['equity_lkr'] / 1e6:,.2f}{lev}")
    with_forwards = (f", of which forwards {(total['dv01_lkr'] - total['held_dv01_lkr']) / 1e6:.3f}"
                     if forwards(snap) else "")
    out.append(f"  DV01 {total['dv01_lkr'] / 1e6:.3f} per bp (lost if every yield rises 1bp)"
               f"{with_forwards}; duration of the holdings {total['duration']:.2f}y")
    out.append("  DV01 by maturity: " + ", ".join(
        f"{name} {amount / 1e6:.3f}" for name, amount in bucket_dv01(snap) if amount))
    factors = factor_dv01(snap)
    out.append(f"  DV01 by curve factor: level {factors['level'] / 1e6:.3f}, "
               f"slope {factors['slope'] / 1e6:.3f}, curvature {factors['curvature'] / 1e6:.3f}")

    legs = cushions(snap)
    if legs:
        out += ["", "Margin cushion by repo leg (pledged value after the haircut, less cash owed):",
                f"  {'leg':<10}{'pledged':>10}{'haircut':>9}{'owed':>10}{'cushion':>10}"
                + "".join(f"{f'+{bp}bp':>9}" for bp in CUSHION_SHIFTS_BP) + f"{'uses it up':>12}"]
        shifted = {bp: {c["leg"]: c["cushion_lkr"] for c in cushions(snap, bp)}
                   for bp in CUSHION_SHIFTS_BP}
        for c in legs:
            edge = cushion_breakeven_bp(snap, c["leg"])
            edge_text = ("short now" if edge is None else "never" if edge == float("inf")
                         else f"+{edge:.0f}bp")
            out.append(f"  {c['leg']:<10}{c['pledged_lkr'] / 1e6:>10,.2f}"
                       f"{c['haircut_pct']:>8.1f}%{c['owed_lkr'] / 1e6:>10,.2f}"
                       f"{_m(c['cushion_lkr']):>10}"
                       + "".join(f"{_m(shifted[bp][c['leg']]):>9}" for bp in CUSHION_SHIFTS_BP)
                       + f"{edge_text:>12}")
        free = sum(l["value_lkr"] for l in holdings(snap) if not l["bond"].leg)
        cash_held = sum(f.cash_lkr for f in snap["funding"] if f.cash_lkr > 0)
        out.append(f"  not pledged: bonds {free / 1e6:,.2f}, cash {cash_held / 1e6:,.2f}. "
                   f"At this report's marks; a lender's own marks will differ.")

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
    if forwards(snap):
        out.append("  Forwards earn no carry until they settle, so they are left out of it.")
    out += ["", "Not modelled: tax, bond-specific moves in the scenarios, and margin a "
                "forward needs" + ("" if legs else "; give REPO rows a leg and a haircut "
                                   "for the margin cushion") + "."]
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
