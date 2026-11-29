"""What the screen's signals are worth on executed trades.

    python -m signals.validate      # prints the full tables behind this

Everything that ranks bonds on the page is computed from the PDMO's quote
sheet: the indicative midpoint of the dealers' AVERAGE buying and selling
yields. On that screen, a bond far from its own norm reverts strongly. Over
June to November 2026, a bond's z-score had a rank correlation of -0.3
with how far its quote moved against its neighbours over the next ten
days.

On trades most of that disappears, because the screen is not the market.
It lags it: across the curve, a day's change in the screen correlates
+0.56 with the PREVIOUS day's change in executed yields, and executed
yields do not follow the screen at all (+0.05). A screen that is catching
up with yesterday's trades produces exactly the reversion the z-scores
pick up, and none of it is money anyone could have made.

So the test here is the one that matters for a trade. For every bond on
every day with a z-score:

* the entry is the bond's next TRADE, within `ENTRY_WITHIN` trading days;
* the exit is its first trade at least `HORIZON_DAYS` trading days later;
* the move is the change in its traded yield against the fitted curve
  between the two, with the average move of every other bond scored that
  day taken out, which is the market a switch hedges away.

A cheap reading is worth something if the bond then traded richer than
the rest of the market, net. Measured on the data to 27 November 2026, a
reading of |z| >= 1 was worth +0.2bp over ten trading days (1,296 cases
on 195 days), in the right direction 53% of the time, with a t-statistic
of 0.2. At |z| >= 2 it was +0.8bp. The second half of the year was
kinder (+2.5bp) but no more significant (t 0.4). None of that is
distinguishable from nothing, and a switch costs 5 to 17bp to put on.
The page says so beside the core book. `measure` reruns it every night,
so if the market changes and the signal starts to pay on trades, the page
will show that too.

**Risk is measured from trades for the same reason.** The screen is
smoothed as well as late. For the 14 bonds that trade often, executed
yields moved about twice as much as their quotes over one to five days
(5 days: 33bp against 16bp, 1 sd) and 1.7 times as much over twenty
(55bp against 33bp). Some of the short-horizon difference is
trades landing on either side of the spread, but over twenty days that is
a few basis points and the gap is twenty. A risk figure built on the
screen understates the risk by around a third.
"""

import numpy as np
import pandas as pd

from pipeline import db

HORIZON_DAYS = 10      # trading days from the entry trade to the exit trade
ENTRY_WITHIN = 3       # the entry must be a trade within this many days
EXIT_SLACK = 4         # the exit may come up to this many days late
SIGNAL_Z = 1.0         # how far from its norm a reading must be to count
MIN_BONDS = 4          # bonds scored on a day, to measure the market's part
VOL_HORIZON_DAYS = 20  # horizon for the screen-versus-trades risk comparison
VOL_MIN_TRADE_DAYS = 80  # a bond must have traded this often to be compared


def _days(conn) -> list[str]:
    """The trading-day calendar: every day a curve was fitted."""
    return [row["obs_date"] for row in
            conn.execute("SELECT obs_date FROM curve_fits ORDER BY obs_date")]


def backtest(conn) -> pd.DataFrame:
    """One row per scored bond-day that had an entry and an exit trade.

    `move` is the change in the bond's traded residual between the two
    trades, bp (+ = it cheapened against the curve); `relative` removes the
    average move of the day's other scored bonds; `capture` is that in the
    direction the signal pointed, so positive means the signal paid.
    """
    days = _days(conn)
    position = {day: index for index, day in enumerate(days)}
    trades = pd.read_sql_query(
        """SELECT obs_date, isin, residual_bp FROM curve_residuals
            WHERE source = 'trade'""", conn)
    trades["at"] = trades["obs_date"].map(position)
    by_bond = {isin: (group.sort_values("at")["at"].to_numpy(),
                      group.sort_values("at")["residual_bp"].to_numpy())
               for isin, group in trades.dropna(subset=["at"]).groupby("isin")}

    signals = pd.read_sql_query(
        "SELECT obs_date, isin, zscore FROM bond_signals WHERE zscore IS NOT NULL", conn)
    rows = []
    for row in signals.itertuples():
        if row.isin not in by_bond or row.obs_date not in position:
            continue
        at, residual = by_bond[row.isin]
        start = position[row.obs_date]
        entry = int(np.searchsorted(at, start + 1))
        if entry >= len(at) or at[entry] > start + ENTRY_WITHIN:
            continue
        leave = int(np.searchsorted(at, at[entry] + HORIZON_DAYS))
        if leave >= len(at) or at[leave] > at[entry] + HORIZON_DAYS + EXIT_SLACK:
            continue
        rows.append((row.obs_date, row.isin, row.zscore,
                     residual[leave] - residual[entry]))
    frame = pd.DataFrame(rows, columns=["obs_date", "isin", "zscore", "move"])
    if frame.empty:
        return frame
    day = frame.groupby("obs_date")["move"]
    frame = frame[day.transform("size") >= MIN_BONDS].copy()
    frame["relative"] = frame["move"] - frame.groupby("obs_date")["move"].transform("mean")
    frame["capture"] = -np.sign(frame["zscore"]) * frame["relative"]
    return frame.reset_index(drop=True)


def summarise(frame: pd.DataFrame, threshold: float = SIGNAL_Z) -> dict | None:
    """Mean capture of readings at least `threshold` from the norm.

    The t-statistic treats each day as one observation (bonds on the same
    day share a market) and scales for the overlap between ten-day windows
    that start a day apart.
    """
    if frame.empty:
        return None
    strong = frame[frame["zscore"].abs() >= threshold]
    if len(strong) < 30:
        return None
    daily = strong.groupby("obs_date")["capture"].mean()
    spread = daily.std()
    return {"mean_bp": float(strong["capture"].mean()),
            "median_bp": float(strong["capture"].median()),
            "right_share": float((strong["capture"] > 0).mean()),
            "n": len(strong), "days": len(daily),
            "t": float(daily.mean() / spread * np.sqrt(len(daily) / HORIZON_DAYS))
            if spread > 0 else 0.0}


def volatility(conn, horizon: int = VOL_HORIZON_DAYS) -> dict | None:
    """Median over frequently traded bonds of the sd of `horizon`-day yield
    changes, executed against screen, measured on the same pairs of days."""
    frame = pd.read_sql_query(
        "SELECT obs_date, isin, source, observed_yield FROM curve_residuals", conn)
    quotes = frame[frame["source"] == "quote"].pivot(
        index="obs_date", columns="isin", values="observed_yield").sort_index()
    traded = frame[frame["source"] == "trade"].pivot(
        index="obs_date", columns="isin", values="observed_yield").reindex(quotes.index)
    pairs = []
    for isin in traded.columns:
        if traded[isin].notna().sum() < VOL_MIN_TRADE_DAYS or isin not in quotes:
            continue
        screen = (quotes[isin].shift(-horizon) - quotes[isin]) * 100.0
        executed = (traded[isin].shift(-horizon) - traded[isin]) * 100.0
        both = pd.concat([screen, executed], axis=1).dropna()
        if len(both) >= 15:
            pairs.append((both.iloc[:, 0].std(), both.iloc[:, 1].std()))
    if not pairs:
        return None
    screen_sd, executed_sd = (float(np.median(column)) for column in zip(*pairs))
    return {"screen_bp": screen_sd, "executed_bp": executed_sd,
            "ratio": executed_sd / screen_sd if screen_sd else None,
            "bonds": len(pairs), "horizon_days": horizon}


def measure(conn) -> dict:
    """Store both figures for the report and page, remeasured every rebuild."""
    out = {}
    summary = summarise(backtest(conn))
    if summary:
        db.store_signal_stat(conn, "executed_capture_bp", summary["mean_bp"], summary["n"])
        db.store_signal_stat(conn, "executed_capture_t", summary["t"], summary["days"])
        db.store_signal_stat(conn, "executed_capture_right", summary["right_share"],
                             summary["n"])
        out["capture"] = summary
    risk = volatility(conn)
    if risk and risk["ratio"]:
        db.store_signal_stat(conn, "executed_vol_bp", risk["executed_bp"], risk["bonds"])
        db.store_signal_stat(conn, "screen_vol_bp", risk["screen_bp"], risk["bonds"])
        out["risk"] = risk
    return out


def stored(conn) -> dict:
    """The figures `measure` stored, as one dict; empty before the first run."""
    stats = db.signal_stats(conn)
    out = {}
    if "executed_capture_bp" in stats and "executed_capture_t" in stats:
        out["capture_bp"] = stats["executed_capture_bp"]["value"]
        out["capture_n"] = stats["executed_capture_bp"]["n"]
        out["capture_t"] = stats["executed_capture_t"]["value"]
        out["capture_right"] = stats.get("executed_capture_right", {}).get("value")
    if "executed_vol_bp" in stats and "screen_vol_bp" in stats:
        out["executed_vol_bp"] = stats["executed_vol_bp"]["value"]
        out["screen_vol_bp"] = stats["screen_vol_bp"]["value"]
    return out


def describe_capture(figures: dict) -> str | None:
    """One line: what a rich/cheap reading has been worth on trades."""
    if "capture_bp" not in figures:
        return None
    verdict = ("not distinguishable from nothing" if abs(figures["capture_t"]) < 2
               else "a real effect" if figures["capture_bp"] > 0 else "the wrong way")
    return (f"on executed trades, net of the market, a reading of |z| >= {SIGNAL_Z:g} has "
            f"been worth {figures['capture_bp']:+.1f}bp over the next {HORIZON_DAYS} "
            f"trading days (t {figures['capture_t']:.1f}, {figures['capture_n']:,} cases): "
            f"{verdict}")


def describe_risk(figures: dict) -> str | None:
    """One line: how much the screen understates how far yields move."""
    if "executed_vol_bp" not in figures:
        return None
    ratio = figures["executed_vol_bp"] / figures["screen_vol_bp"]
    return (f"over {VOL_HORIZON_DAYS} trading days executed yields have moved "
            f"{ratio:.1f}x as much as the screen ({figures['executed_vol_bp']:.0f}bp "
            f"against {figures['screen_vol_bp']:.0f}bp, 1 sd, median often-traded bond)")
