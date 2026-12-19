"""Why the book made or lost money between two days.

    python -m book.pnl                              # the newest day against the one before
    python -m book.pnl --from 2026-11-18 --to 2026-12-18
    python -m book.pnl --csv my.csv --from 2026-12-01

The positions file is read as held over the whole period (no trades in
between). Each bond's change in value, coupons received included, is split
into six pieces that add up exactly, because each one is a full repricing
from where the previous one left off:

1. **carry** — the bond ageing at an unchanged yield: accrued interest
   building, the price pulling towards 100, and any coupon paid.
2. **roll** — ageing down the starting day's curve: a bond a little shorter
   should yield what the curve said a bond that short yields.
3. **level**, 4. **slope**, 5. **curvature** — the fitted curve's own move,
   split into its three Nelson-Siegel factors (`curves/nelson_siegel.py`).
   Level moves every maturity alike; slope mostly the short end; curvature
   the middle. Lambda is held fixed across the history, which is what makes
   a factor change mean the same thing on both days.
6. **bond** — what is left: the bond moving against the curve (its residual
   changing), which is the part a relative-value view is about.

On the screen, level and curvature often move against each other on the
same day (with lambda at 2.8 years the two factors overlap between about 3
and 10 years), so read their sum as the curve's move and the split as a
guide to its shape.

Funding is the REPO and CASH rows' interest over the calendar days of the
period, actual/365.

It runs on the SCREEN (quote mids), because the screen is what the curve is
fitted to and so the only level that splits cleanly into curve and bond.
The screen runs about a day behind executed trades (docs/RESEARCH.md,
section 1), so over a day or two the curve pieces show the screen catching
up as much as the market moving; over weeks that washes out. For what the
book would fetch today, use `python -m book.risk`, which marks at dealing
levels.
"""

import argparse
import datetime as dt
import math

from book import positions as positions_module
from book import risk
from curves import bondmath as bm
from curves import nelson_siegel as ns
from pipeline import db

PIECES = ("carry", "roll", "level", "slope", "curvature", "bond")


def previous_fitted_day(conn, obs_date: str) -> str | None:
    row = conn.execute("SELECT MAX(obs_date) AS d FROM curve_fits WHERE obs_date < ?",
                       (obs_date,)).fetchone()
    return row["d"] if row and row["d"] else None


def attribute_line(bond, y0: float, y1: float, curve0: dict, curve1: dict,
                   start: dt.date, end: dt.date) -> dict:
    """Rupee P&L of one line split into PIECES, plus the total.

    `y0` and `y1` are the bond's yields on the two days; the curves are
    {"betas", "lam"} as stored in curve_fits.
    """
    maturity = dt.date.fromisoformat(bond.maturity)
    if maturity <= end:
        raise ValueError(f"{bond.label} matures by {end}; take it out of the file")
    scale = bond.face_lkr / 100.0
    tau0 = (maturity - start).days / 365.25
    tau1 = (maturity - end).days / 365.25

    def dirty(yield_pct, settle):
        return bm.price(yield_pct, bond.coupon_pct, maturity, settle).dirty

    def curve_at(curve, tau):
        return float(ns.predict([tau], curve["betas"], curve["lam"])[0])

    paid = bm.coupons_paid(bond.coupon_pct, maturity, start, end)
    p0 = dirty(y0, start)
    aged = dirty(y0, end)
    y_roll = y0 + curve_at(curve0, tau1) - curve_at(curve0, tau0)
    rolled = dirty(y_roll, end)

    pieces = {"carry": aged + paid - p0, "roll": rolled - aged}
    residual0 = y0 - curve_at(curve0, tau0)
    if math.isclose(curve0["lam"], curve1["lam"]):
        move = curve1["betas"] - curve0["betas"]
        load = risk.loadings(tau1, curve0["lam"])
        y_now, p_now = y_roll, rolled
        for k, name in enumerate(("level", "slope", "curvature")):
            y_next = y_now + float(move[k] * load[k])
            p_next = dirty(y_next, end)
            pieces[name] = p_next - p_now
            y_now, p_now = y_next, p_next
    else:
        # A recalibrated lambda changes what the factors mean, so the curve
        # move is reported whole, under level, rather than split wrongly.
        y_now = curve_at(curve1, tau1) + residual0
        p_now = dirty(y_now, end)
        pieces.update({"level": p_now - rolled, "slope": 0.0, "curvature": 0.0})
    pieces["bond"] = dirty(y1, end) - p_now
    total = dirty(y1, end) + paid - p0
    out = {name: scale * value for name, value in pieces.items()}
    out["total"] = scale * total
    out["coupons_lkr"] = scale * paid
    out["y0"], out["y1"] = y0, y1
    out["residual_change_bp"] = ((y1 - curve_at(curve1, tau1)) - residual0) * 100.0
    return out


def attribute(conn, book, start: str, end: str) -> dict:
    curve0, curve1 = risk.curve_on(conn, start), risk.curve_on(conn, end)
    day0, day1 = dt.date.fromisoformat(start), dt.date.fromisoformat(end)
    lines, notes = [], []
    for bond in book.bonds:
        if bond.is_forward:
            notes.append(f"{bond.label} forward left out: its value is not split here")
            continue
        first = risk.screen_yield(conn, bond.isin, start)
        last = risk.screen_yield(conn, bond.isin, end)
        if not first or not last:
            raise SystemExit(f"{bond.label} has no quote near {start if not first else end}")
        for (value, quoted), day in ((first, start), (last, end)):
            if quoted != day:
                notes.append(f"{bond.label}: no quote on {day}, used {quoted}")
        line = attribute_line(bond, first[0], last[0], curve0, curve1, day0, day1)
        line["bond_line"] = bond
        lines.append(line)
    if not math.isclose(curve0["lam"], curve1["lam"]):
        notes.append("lambda was recalibrated between the two days, so the curve "
                     "move is shown whole under level")
    days = (day1 - day0).days
    funding = sum(f.cash_lkr * f.rate_pct / 100.0 * days / 365.0 for f in book.funding)
    total = {name: sum(line[name] for line in lines) for name in (*PIECES, "total")}
    return {"start": start, "end": end, "days": days, "lines": lines, "total": total,
            "funding_lkr": funding, "net_lkr": total["total"] + funding, "notes": notes,
            "has_repo": bool(book.funding)}


def report(conn, book, start: str, end: str) -> str:
    result = attribute(conn, book, start, end)
    width = 10
    head = "".join(f"{name:>{width}}" for name in (*PIECES, "total"))
    out = [f"P&L from {start} to {end} ({result['days']} days), on screen levels, "
           f"rupees in millions",
           "Read as held throughout. Each column is a full repricing from the last.", "",
           f"  {'bond':<16}{'yield':>13}{head}"]
    for line in result["lines"]:
        cells = "".join(f"{line[name] / 1e6:>{width}.2f}" for name in (*PIECES, "total"))
        move = f"{line['y0']:.2f}>{line['y1']:.2f}"
        out.append(f"  {line['bond_line'].label:<16}{move:>13}{cells}")
    cells = "".join(f"{result['total'][name] / 1e6:>{width}.2f}" for name in (*PIECES, "total"))
    out.append(f"  {'book':<16}{'':>13}{cells}")
    out.append("")
    if result["has_repo"]:
        out.append(f"  repo and cash interest {result['funding_lkr'] / 1e6:+.2f}, "
                   f"net {result['net_lkr'] / 1e6:+.2f}")
    coupons = sum(line["coupons_lkr"] for line in result["lines"])
    if coupons:
        out.append(f"  coupons paid in the period: {coupons / 1e6:,.2f} (inside carry)")
    out.append("  carry = ageing at an unchanged yield | roll = down the starting curve | "
               "level/slope/curvature = the curve's own move | bond = against the curve")
    out += [f"  note: {note}" for note in result["notes"]]
    return "\n".join(out)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--csv", help="positions file (default private/positions.csv)")
    parser.add_argument("--from", dest="start", help="first day (default: the fitted day before --to)")
    parser.add_argument("--to", dest="end", help="last day (default: the newest fitted day)")
    args = parser.parse_args()
    conn = db.connect()
    end = args.end or risk.latest_date(conn)
    start = args.start or previous_fitted_day(conn, end)
    if not end or not start:
        raise SystemExit("need two fitted days: run python -m curves.fit")
    if start >= end:
        raise SystemExit("--from must be before --to")
    book = positions_module.load(conn, args.csv)
    print(report(conn, book, start, end))


if __name__ == "__main__":
    main()
