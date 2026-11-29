"""Treasury bond auctions: what is coming, and how auctions have priced.

    python -m signals.validate      # prints the full tables behind this

**What is coming.** The PDMO announces each auction two to four days ahead
(13 October 2026 was announced on the 9th, 29 October on the 27th), and the
announcement names the bonds and the amounts. `upcoming` lists any
announced auction that has not happened yet, so the page can show it with
each bond's current dealing level beside it. Bidding goes through a primary
dealer.

**How auctions have priced.** Against the screen, auctions look cheap: the
weighted average yield came in a median 20bp above the bond's quote the day
before, in 80% of auctions. That is the stale screen again (see
`signals/executed.py`). Against the bond's own executed trades it vanishes:

    auction yield less the same day's trades     median -1.0bp  (n 47)
    auction yield less the bond's next trade     median +1.0bp  (n 47)
    auction yield less the deal level the
      evening before                             median +5.7bp  (n 46)

(51 bond-auctions on 18 dates, December 2025 to October 2026; cheaper
than the next trade 51% of the time.)

So there is no reliable discount for buying at an auction rather than in
the secondary market that day. Auctions clear at the market, which on
average sat a few basis points above the previous evening's dealing level,
mostly in May to July 2026 when yields were rising fast and every
forecast was a step behind. `measure` stores the median gap to the next
day's trades and to the evening-before dealing level so the page can say
what to expect.

**After the auction.** On the screen, freshly auctioned bonds have sat
about 5bp cheap to their own norm for a fortnight (`signals.validate`,
AUCTION CYCLE). On executed trades the effect is smaller: auctioned bonds
traded 1.5 to 3.2bp cheaper than their own pre-auction norm, relative to
other bonds, over the following month, with t-statistics of 0.5 to 1.1.
In the same direction, but not distinguishable from nothing. `cycle` reruns
that.
"""

import numpy as np
import pandas as pd

from pipeline import db
from pipeline.parse_auction import MAX_PLAUSIBLE_YIELD_PCT
from signals import dealing

NEXT_TRADE_WITHIN = 3   # trading days after the auction to find the bond's next trade
CYCLE_WINDOWS = [(1, 7, "1-7 days after"), (8, 14, "8-14 days after"),
                 (15, 30, "15-30 days after")]
NORM_DAYS = 30          # trading days before the auction that set the bond's norm


def upcoming(conn, obs_date: str) -> list[dict]:
    """Announced auctions on or after `obs_date` whose results are not in
    yet. The day itself counts: the quote sheet for an auction day arrives
    before that afternoon's result."""
    held = {row["auction_date"] for row in conn.execute(
        "SELECT DISTINCT auction_date FROM auctions WHERE kind = 'auction'")}
    rows = conn.execute(
        """SELECT a.auction_date, a.isin, a.offered_lkr, b.series_label,
                  b.maturity_date
             FROM auctions a LEFT JOIN bonds b USING(isin)
            WHERE a.kind = 'announced' AND a.auction_date >= ?
            ORDER BY a.auction_date, b.maturity_date""", (obs_date,)).fetchall()
    return [dict(row) for row in rows if row["auction_date"] not in held]


def _calendar(conn) -> list[str]:
    return [row["obs_date"] for row in
            conn.execute("SELECT obs_date FROM curve_fits ORDER BY obs_date")]


def pricing(conn) -> pd.DataFrame:
    """Each bond-auction's yield against the secondary market around it, bp.

    Positive means the auction cleared at a HIGHER yield (cheaper) than the
    comparison.
    """
    days = _calendar(conn)
    position = {day: index for index, day in enumerate(days)}
    _, traded, _ = dealing.load_gaps(conn)
    results = pd.read_sql_query(
        """SELECT a.auction_date, a.isin, a.way_pct, b.series_label
             FROM auctions a LEFT JOIN bonds b USING(isin)
            WHERE a.kind = 'auction' AND a.way_pct IS NOT NULL
              AND a.way_pct < ?""", conn, params=(MAX_PLAUSIBLE_YIELD_PCT,))
    evening_before = {}
    rows = []
    for row in results.itertuples():
        at = position.get(row.auction_date)
        if at is None or at == 0:
            continue
        prior = days[at - 1]
        if prior not in evening_before:
            evening_before[prior] = dealing.forecast(conn, prior)
        deals = (evening_before[prior] or {}).get("bonds", {})
        same = traded.at[row.auction_date, row.isin] if row.isin in traded else np.nan
        after = np.nan
        if row.isin in traded:
            later = traded[row.isin].iloc[at + 1:at + 1 + NEXT_TRADE_WITHIN].dropna()
            after = later.iloc[0] if len(later) else np.nan
        expected = deals.get(row.isin, {}).get("expected_yield")
        rows.append({"auction_date": row.auction_date, "isin": row.isin,
                     "series_label": row.series_label, "way_pct": row.way_pct,
                     "vs_same_day_bp": (row.way_pct - same) * 100.0,
                     "vs_next_trade_bp": (row.way_pct - after) * 100.0,
                     "vs_deal_bp": (row.way_pct - expected) * 100.0
                     if expected is not None else np.nan})
    return pd.DataFrame(rows)


def summarise(frame: pd.DataFrame, column: str) -> dict | None:
    values = frame[column].dropna() if not frame.empty else frame
    if len(values) < 10:
        return None
    return {"median_bp": float(values.median()), "mean_bp": float(values.mean()),
            "cheaper_share": float((values > 0).mean()), "n": len(values),
            "auctions": int(frame.loc[values.index, "auction_date"].nunique())}


def cycle(conn) -> pd.DataFrame:
    """Auctioned bonds' traded residual against their own pre-auction norm,
    less the same for every other bond that traded, by window after."""
    days = _calendar(conn)
    position = {day: index for index, day in enumerate(days)}
    trades = pd.read_sql_query(
        "SELECT obs_date, isin, residual_bp FROM curve_residuals WHERE source = 'trade'", conn)
    wide = trades.pivot(index="obs_date", columns="isin",
                        values="residual_bp").reindex(days)
    events = conn.execute(
        """SELECT DISTINCT auction_date, isin FROM auctions
            WHERE kind = 'auction' AND way_pct IS NOT NULL AND way_pct < ?""",
        (MAX_PLAUSIBLE_YIELD_PCT,)).fetchall()
    stamps = pd.to_datetime(pd.Series(days))
    rows = []
    for event in events:
        at = position.get(event["auction_date"])
        if at is None or event["isin"] not in wide:
            continue
        norm = wide.iloc[max(at - NORM_DAYS, 0):at].mean()
        offset = (stamps - pd.Timestamp(event["auction_date"])).dt.days
        for low, high, label in CYCLE_WINDOWS:
            inside = offset.between(low, high).to_numpy()
            if not inside.any():
                continue
            drift = wide[inside].mean() - norm
            own = drift.get(event["isin"])
            others = drift.drop(event["isin"]).dropna()
            if own is None or np.isnan(own) or len(others) < 5:
                continue
            rows.append({"window": label, "auction_date": event["auction_date"],
                         "relative_bp": own - others.median()})
    return pd.DataFrame(rows)


def measure(conn) -> dict:
    """Store the two pricing figures the page quotes; remeasured nightly."""
    frame = pricing(conn)
    out = {}
    for column, key in (("vs_next_trade_bp", "auction_vs_next_trade_bp"),
                        ("vs_deal_bp", "auction_vs_deal_bp")):
        summary = summarise(frame, column) if not frame.empty else None
        if summary:
            db.store_signal_stat(conn, key, summary["median_bp"], summary["n"])
            out[column] = summary
    return out


def stored(conn) -> dict:
    stats = db.signal_stats(conn)
    return {key: stats[key] for key in ("auction_vs_next_trade_bp", "auction_vs_deal_bp")
            if key in stats}


def describe_pricing(figures: dict) -> str | None:
    """One line on how auctions have priced against the secondary market."""
    if "auction_vs_next_trade_bp" not in figures:
        return None
    after = figures["auction_vs_next_trade_bp"]
    line = (f"auctions have cleared a median {after['value']:+.1f}bp from the bond's "
            f"next trades ({after['n']} bond-auctions)")
    if "auction_vs_deal_bp" in figures:
        before = figures["auction_vs_deal_bp"]
        line += (f" and {before['value']:+.1f}bp from the deal level the evening "
                 f"before: no discount for buying at the auction")
    return line
