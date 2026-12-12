"""Your own fills, against the deal column, the screen and the market.

    python -m signals.fills                        # reads private/fills.csv
    python -m signals.fills --csv path/to/fills.csv

**The fills never go into this repository.** It is public, and so is the
page, so a book's trades (dates, sizes, levels) would be readable by
anyone. The CSV lives in `private/`, which git ignores, or wherever
`--csv` points, and the comparison prints to your terminal only. Nothing
here writes to the database or the page.

**The CSV**, one row per fill (a header row, then any order):

    trade_date,isin,side,yield_pct,face_lkr,venue,settle_date,ref,note
    2026-03-02,LKB01530E152,buy,11.40,10000000,secondary,2026-03-04,REF1,an example

`trade_date`, `isin`, `side` (buy/sell) and `yield_pct` are required.
`venue` says what the fill can be tested against:

* `secondary` (the default): a trade with a dealer. Tested against the
  `deal` column the evening before, the screen, and the day's executed
  trades in the same bond;
* `auction`: bought at a primary auction. Tested against the auction's
  weighted average yield and the deal level the evening before;
* `forward`: forward settlement. Its yield includes the financing to the
  forward date, so it is listed but not compared with spot levels.

**What the test measures.** The `deal` column is a forecast, made the
evening before, of where a bond will trade. For each dealer fill:

    fill less deal  =  (fill less that day's market)  +  (market less deal)
                        what you paid against            the deal column's
                        the day's average trade          own error that day

so it says separately how well you dealt and how well the column
forecast the day you dealt on. Costs are signed so that positive is worse
for you: a buy at a lower yield, or a sale at a higher yield, than the
reference.

"The evening before" is the last day with a fitted curve before the
trade date, using every file now published up to that day. On the night
itself the trade file for that day was sometimes not yet in, so this is a
little kinder to the deal column than what you saw at the time.
"""

import argparse
import csv
import re
import sys
from pathlib import Path

import numpy as np
import pandas as pd

from pipeline import config, db
from signals import dealing

DEFAULT_CSV = config.REPO_ROOT / "private" / "fills.csv"
REQUIRED = ("trade_date", "isin", "side", "yield_pct")
VENUES = ("secondary", "auction", "forward")
ISIN_RE = re.compile(r"^LK[AB]\d{5}[A-L]\d{3}$")
MAX_PLAUSIBLE_YIELD_PCT = 40.0


def load(path) -> list[dict]:
    """The fills in a CSV, checked. Raises ValueError naming the bad row."""
    with open(path, newline="", encoding="utf-8-sig") as handle:
        rows = list(csv.DictReader(handle))
    if not rows:
        raise ValueError(f"{path}: no fills in it")
    missing = [column for column in REQUIRED if column not in rows[0]]
    if missing:
        raise ValueError(f"{path}: missing column(s) {', '.join(missing)}")
    fills = []
    for number, row in enumerate(rows, start=2):           # row 1 is the header
        where = f"{path}, row {number}"
        side = row["side"].strip().lower()
        venue = (row.get("venue") or "secondary").strip().lower()
        isin = row["isin"].strip().upper()
        try:
            day = pd.Timestamp(row["trade_date"].strip()).date().isoformat()
            fill_yield = float(row["yield_pct"])
        except (ValueError, TypeError) as error:
            raise ValueError(f"{where}: {error}") from error
        if side not in ("buy", "sell"):
            raise ValueError(f"{where}: side must be buy or sell, not {row['side']!r}")
        if venue not in VENUES:
            raise ValueError(f"{where}: venue must be one of {', '.join(VENUES)}")
        if not ISIN_RE.match(isin):
            raise ValueError(f"{where}: {isin!r} is not a Sri Lankan government ISIN")
        if not 0.0 < fill_yield < MAX_PLAUSIBLE_YIELD_PCT:
            raise ValueError(f"{where}: {fill_yield} is not a yield in percent")
        face = row.get("face_lkr") or ""
        fills.append({"trade_date": day, "isin": isin, "side": side,
                      "yield_pct": fill_yield, "venue": venue,
                      "face_lkr": float(face) if face.strip() else None,
                      "note": (row.get("note") or "").strip()})
    return sorted(fills, key=lambda fill: fill["trade_date"])


def _cost(fill: dict, reference) -> float:
    """bp; positive = the fill was worse for you than `reference`."""
    if reference is None or reference != reference:
        return np.nan
    gap = (reference - fill["yield_pct"]) * 100.0
    return gap if fill["side"] == "buy" else -gap


def compare(conn, fills: list[dict]) -> pd.DataFrame:
    """One row per fill: the levels around it and what it cost against each."""
    days = [row["obs_date"] for row in
            conn.execute("SELECT obs_date FROM curve_fits ORDER BY obs_date")]
    forecasts: dict = {}
    rows = []
    for fill in fills:
        day, isin = fill["trade_date"], fill["isin"]
        before = [known for known in days if known < day]
        prior = before[-1] if before else None
        if prior and prior not in forecasts:
            forecasts[prior] = dealing.forecast(conn, prior) or {}
        deal = (forecasts.get(prior) or {}).get("bonds", {}).get(isin, {}).get("expected_yield")
        screen = conn.execute(
            """SELECT mid_yield FROM observations WHERE obs_date = ? AND isin = ?
                 AND source = 'pdmo_daily'""", (prior, isin)).fetchone() if prior else None
        market = conn.execute(
            "SELECT wavg_yield FROM trade_summary WHERE obs_date = ? AND isin = ?",
            (day, isin)).fetchone()
        auction = conn.execute(
            """SELECT way_pct FROM auctions WHERE auction_date = ? AND isin = ?
                 AND kind = 'auction'""", (day, isin)).fetchone()
        label = conn.execute("SELECT series_label FROM bonds WHERE isin = ?", (isin,)).fetchone()
        levels = {"deal": deal,
                  "screen": screen["mid_yield"] if screen else None,
                  "market": market["wavg_yield"] if market else None,
                  "auction": auction["way_pct"] if auction else None}
        comparable = fill["venue"] != "forward"
        rows.append({**fill, "bond": (label["series_label"] if label else None) or isin,
                     "prior_day": prior, **{f"{key}_pct": value for key, value in levels.items()},
                     **{f"cost_vs_{key}_bp": _cost(fill, value) if comparable else np.nan
                        for key, value in levels.items()},
                     # The deal column's own error that day, before anyone's spread.
                     "deal_error_bp": ((levels["market"] - deal) * 100.0
                                       if levels["market"] is not None and deal is not None
                                       else np.nan),
                     "screen_error_bp": ((levels["market"] - levels["screen"]) * 100.0
                                         if levels["market"] is not None
                                         and levels["screen"] is not None else np.nan)})
    return pd.DataFrame(rows)


def summarise(frame: pd.DataFrame) -> dict:
    """The headline figures, dealer fills and auction fills apart."""
    out = {}
    dealer = frame[frame["venue"] == "secondary"] if not frame.empty else frame
    if not dealer.empty:
        out["secondary"] = {
            "n": len(dealer),
            "miss_vs_deal_bp": float((dealer["cost_vs_deal_bp"]).abs().median()),
            "miss_vs_screen_bp": float((dealer["cost_vs_screen_bp"]).abs().median()),
            "cost_vs_market_bp": float(dealer["cost_vs_market_bp"].median()),
            "n_market": int(dealer["cost_vs_market_bp"].notna().sum()),
            "deal_error_bp": float(dealer["deal_error_bp"].abs().median()),
            "screen_error_bp": float(dealer["screen_error_bp"].abs().median()),
            "n_error": int(dealer["deal_error_bp"].notna().sum())}
    auction = frame[frame["venue"] == "auction"] if not frame.empty else frame
    if not auction.empty:
        out["auction"] = {"n": len(auction),
                          "cost_vs_auction_bp": float(auction["cost_vs_auction_bp"].median()),
                          "cost_vs_deal_bp": float(auction["cost_vs_deal_bp"].median())}
    return out


def _show(value, width=7, sign=False):
    if value is None or value != value:
        return f"{'-':>{width}}"
    if sign:
        value = round(value, 1) + 0.0          # no "-0.0"
        return f"{value:>+{width}.1f}"
    return f"{value:>{width}.2f}"


def report(frame: pd.DataFrame) -> None:
    print(f"\nYOUR FILLS against the deal column, the screen and the market "
          f"({len(frame)} fills)")
    print(f"  {'date':<11}{'bond':<15}{'side':<5}{'venue':<10}{'fill':>7}{'deal':>7}"
          f"{'screen':>7}{'market':>7}{'auction':>8}   cost vs: deal  screen  market  auction")
    for row in frame.to_dict("records"):
        print(f"  {row['trade_date']:<11}{row['bond'][:14]:<15}{row['side']:<5}{row['venue']:<10}"
              f"{row['yield_pct']:>7.2f}{_show(row['deal_pct'])}{_show(row['screen_pct'])}"
              f"{_show(row['market_pct'])}{_show(row['auction_pct'], 8)}   "
              f"{_show(row['cost_vs_deal_bp'], 10, True)}{_show(row['cost_vs_screen_bp'], 8, True)}"
              f"{_show(row['cost_vs_market_bp'], 8, True)}{_show(row['cost_vs_auction_bp'], 9, True)}"
              + (f"  {row['note']}" if row["note"] else ""))
    print("  deal and screen are as of the evening before; market is the day's executed "
          "average in that bond;\n  cost is bp, positive = worse for you than that level; "
          "forwards are listed, not compared.")
    summary = summarise(frame)
    dealer = summary.get("secondary")
    if dealer:
        print(f"\n  DEALER FILLS ({dealer['n']}): your fill was a median "
              f"{dealer['miss_vs_deal_bp']:.1f}bp from the deal column and "
              f"{dealer['miss_vs_screen_bp']:.1f}bp from the screen.")
        print(f"  Split that in two. Against the day's average trade in the same bond, "
              f"you paid a median\n  {dealer['cost_vs_market_bp']:+.1f}bp "
              f"({dealer['n_market']} fills on days it traded). On those days the deal column "
              f"missed the market\n  by a median {dealer['deal_error_bp']:.1f}bp and the screen "
              f"by {dealer['screen_error_bp']:.1f}bp ({dealer['n_error']} days).")
    auction = summary.get("auction")
    if auction:
        print(f"\n  AUCTION FILLS ({auction['n']}): a median {auction['cost_vs_auction_bp']:+.1f}bp "
              f"against the auction's weighted average,\n  {auction['cost_vs_deal_bp']:+.1f}bp "
              f"against the deal level the evening before.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--csv", default=str(DEFAULT_CSV),
                        help="your fills (default: private/fills.csv, which git ignores)")
    args = parser.parse_args()
    path = Path(args.csv)
    if not path.exists():
        raise SystemExit(f"no fills at {path}: see the CSV format in signals/fills.py")
    try:
        fills = load(path)
    except ValueError as error:
        raise SystemExit(str(error)) from error
    report(compare(db.connect(), fills))


if __name__ == "__main__":
    main()
