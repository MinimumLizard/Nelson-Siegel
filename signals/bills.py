"""Treasury bill auctions: the latest result, the next one, and whether
they are a signal for bonds.

    python -m signals.validate      # prints the full tables behind this

**What they are.** Every week, usually on a Wednesday, the PDMO auctions
3-, 6- and 12-month bills (91, 182 and 364 days). The weighted average
yield is the government's cost of short money that week, and the release
says how much was offered, bid and taken. Two things in it are news: the
yields against the previous week's, and how much the PDMO refused. It
takes less than it offered when the bids ask more than it will pay, and on
25 November 2026 it turned every bid down. `latest` and `upcoming` put
the most recent result and the next announced auction on the page.

**Is it a signal for bonds?** Bills are public the moment the result is
out, so the question was whether bonds take days to catch up after a
surprise, which would let a faster trader move first. They don't. Over
the 51 auctions that sold between December 2025 and November 2026,
measured on executed trades (the median bond's change in traded yield):

    bill yields' move against the previous auction, rank correlation with
      bonds' move over the week BEFORE the auction            +0.39
      bonds' move from the day before to the day after        +0.39
      bonds' move from the day after to a week after          +0.07

(in trading days: -5 to -1, -1 to +1 and +1 to +5 around the auction.)

Bill yields follow the bond market rather than lead it: by the time the
auction prints a higher yield, bonds have mostly already moved. Trading
bonds the bill's way from the day after the result to a week after the
auction made -2.9bp on average (t -0.7, 42 auctions with a bill move;
+0.0bp without the May-June 2026 sell-off). Under-filled auctions, where
the PDMO took under 90% of what it offered (23 of the 51), tell the same
story: bonds had risen a median 2bp in yield the week before, against
0.5bp before a filled one, and were flat after. Only the screen keeps
moving the bill's way afterwards (+0.25), which is the quote sheet's
usual one-day lag (see `signals/executed.py`), not a price anyone can
deal at.

`measure` reruns the test every night and the page prints it, so if bonds
start lagging the bill market it will show.

**As a funding check.** The 12-month auction yield has sat a median 2bp
above the 12-month bill in the secondary market the day before (0.6bp
since July 2026), so the funding rate `signals/carry.py` takes from
executed bill trades agrees with it.
"""

import numpy as np
import pandas as pd

from pipeline import db

TENOR_NAMES = {91: "3m", 182: "6m", 364: "12m"}
WINDOWS = {"before": (-5, -1), "reaction": (-1, 1), "after": (1, 5)}
MIN_BONDS = 3     # bonds traded at both ends of a window, for its median
MIN_EVENTS = 20   # auctions needed before the test is quoted at all


def latest(conn, obs_date: str, sold: bool = False) -> dict | None:
    """The most recent bill auction held on or before `obs_date`.

    `sold=True` skips auctions where every bid was rejected, which is
    where the yields shown beside a rejection come from.
    """
    dates = [row["auction_date"] for row in conn.execute(
        """SELECT auction_date FROM bill_auctions
            WHERE kind = 'auction' AND auction_date <= ?
            GROUP BY auction_date
           HAVING NOT ? OR MAX(accepted_lkr) > 0
            ORDER BY auction_date DESC LIMIT 1""", (obs_date, sold))]
    if not dates:
        return None
    rows = [dict(row) for row in conn.execute(
        """SELECT * FROM bill_auctions WHERE kind = 'auction' AND auction_date = ?
            ORDER BY tenor_days""", (dates[0],))]
    for row in rows:
        row["name"] = TENOR_NAMES.get(row["tenor_days"], f"{row['tenor_days']}d")
        row["change_bp"] = ((row["way_pct"] - row["previous_way_pct"]) * 100.0
                            if row["way_pct"] is not None
                            and row["previous_way_pct"] is not None else None)

    def total(key):
        values = [row[key] for row in rows]
        return sum(values) if all(value is not None for value in values) else None

    # The second round, a day later: one total for all the bills, or None
    # until its note is in (or when the note states no amount).
    phase2 = [row["raised_lkr"] for row in conn.execute(
        "SELECT raised_lkr FROM phase2_totals WHERE market = 'bill' AND auction_date = ?",
        (dates[0],))]
    return {"auction_date": dates[0], "settlement_date": rows[0]["settlement_date"],
            "rejected": all(row["accepted_lkr"] == 0 for row in rows),
            "offered_lkr": total("offered_lkr"), "bids_lkr": total("bids_lkr"),
            "accepted_lkr": total("accepted_lkr"),
            "phase2_lkr": sum(phase2) if phase2 and None not in phase2 else None,
            "bills": rows}


def upcoming(conn, obs_date: str) -> dict | None:
    """The next announced bill auction whose result is not in yet.

    The day itself counts: an auction held today may not have published.
    """
    held = {row["auction_date"] for row in conn.execute(
        "SELECT DISTINCT auction_date FROM bill_auctions WHERE kind = 'auction'")}
    for row in conn.execute(
            """SELECT DISTINCT auction_date FROM bill_auctions
                WHERE kind = 'announced' AND auction_date >= ?
                ORDER BY auction_date""", (obs_date,)):
        if row["auction_date"] in held:
            continue
        bills = [dict(bill) for bill in conn.execute(
            """SELECT tenor_days, offered_lkr FROM bill_auctions
                WHERE kind = 'announced' AND auction_date = ? ORDER BY tenor_days""",
            (row["auction_date"],))]
        for bill in bills:
            bill["name"] = TENOR_NAMES.get(bill["tenor_days"], f"{bill['tenor_days']}d")
        return {"auction_date": row["auction_date"], "bills": bills,
                "offered_lkr": sum(bill["offered_lkr"] or 0 for bill in bills)}
    return None


def _bond_yields(conn, source: str) -> tuple[list[str], pd.DataFrame]:
    """The trading-day calendar, and each bond's yield on it: where it
    traded (`source='trade'`) or the screen's quote mid (`'quote'`)."""
    days = [row["obs_date"] for row in
            conn.execute("SELECT obs_date FROM curve_fits ORDER BY obs_date")]
    query = ("""SELECT obs_date, isin, wavg_yield AS yield FROM trade_summary
                 WHERE security_type = 'TBond' AND wavg_yield IS NOT NULL"""
             if source == "trade" else
             """SELECT obs_date, isin, mid_yield AS yield FROM observations
                 WHERE source = 'pdmo_daily' AND isin LIKE 'LKB%'
                   AND mid_yield IS NOT NULL""")
    frame = pd.read_sql_query(query, conn)
    if frame.empty:
        return days, pd.DataFrame(index=days)
    wide = frame.pivot(index="obs_date", columns="isin", values="yield")
    return days, wide.reindex(days)


def _move(wide: pd.DataFrame, start: int, end: int) -> float:
    """Median change in yield, bp, over the bonds with a yield on both days."""
    if start < 0 or end >= len(wide):
        return np.nan
    change = ((wide.iloc[end] - wide.iloc[start]) * 100.0).dropna()
    return float(change.median()) if len(change) >= MIN_BONDS else np.nan


def events(conn, source: str = "trade") -> pd.DataFrame:
    """One row per auction that sold: the bill move, and bonds around it.

    `bill_bp` is the average across the bills of this auction's yield less
    the previous auction's, as the release prints it. The bond columns are
    the median change in yield over each of WINDOWS, in trading days
    relative to the auction day: on executed trades by default, or on the
    screen with `source='quote'`.
    """
    days, wide = _bond_yields(conn, source)
    position = {day: index for index, day in enumerate(days)}
    bills = pd.read_sql_query(
        """SELECT auction_date, way_pct, previous_way_pct, offered_lkr, accepted_lkr
             FROM bill_auctions WHERE kind = 'auction'""", conn)
    rows = []
    for auction_date, group in bills.groupby("auction_date"):
        at = position.get(auction_date)
        moved = (group["way_pct"] - group["previous_way_pct"]).dropna() * 100.0
        if at is None or moved.empty:
            continue                     # rejected outright, or not a trading day
        row = {"auction_date": auction_date, "bill_bp": float(moved.mean()),
               "fill": (group["accepted_lkr"].sum() / group["offered_lkr"].sum()
                        if group["offered_lkr"].notna().all() else np.nan)}
        for name, (start, end) in WINDOWS.items():
            row[name + "_bp"] = _move(wide, at + start, at + end)
        rows.append(row)
    return pd.DataFrame(rows)


def _rank_correlation(frame, column) -> float | None:
    both = frame[["bill_bp", column]].dropna()
    if len(both) < MIN_EVENTS or both.nunique().min() < 2:
        return None              # too few, or one side never varies
    return float(both["bill_bp"].rank().corr(both[column].rank()))


def summarise(frame: pd.DataFrame) -> dict | None:
    """The test: does trading bonds the bill's way after the result pay?

    `capture` is the bonds' move over the window after, in the direction
    the bill yields moved, so positive means bonds kept following the
    bills. Weekly auctions give after-windows that do not overlap (bar a
    holiday week), so each auction counts once in the t-statistic.
    """
    if frame.empty:
        return None
    moved = frame[(frame["bill_bp"] != 0) & frame["after_bp"].notna()]
    if len(moved) < MIN_EVENTS:
        return None
    capture = np.sign(moved["bill_bp"]) * moved["after_bp"]
    spread = capture.std()
    return {"capture_bp": float(capture.mean()), "n": len(capture),
            "t": float(capture.mean() / spread * np.sqrt(len(capture))) if spread else 0.0,
            "right_share": float((capture > 0).mean()),
            "before_corr": _rank_correlation(frame, "before_bp"),
            "reaction_corr": _rank_correlation(frame, "reaction_bp"),
            "after_corr": _rank_correlation(frame, "after_bp")}


def measure(conn) -> dict | None:
    """Store the figures the page quotes; remeasured nightly."""
    summary = summarise(events(conn))
    if summary:
        db.store_signal_stat(conn, "bill_after_capture_bp", summary["capture_bp"],
                             summary["n"])
        db.store_signal_stat(conn, "bill_after_capture_t", summary["t"], summary["n"])
        if summary["before_corr"] is not None:
            db.store_signal_stat(conn, "bill_before_corr", summary["before_corr"],
                                 summary["n"])
    return summary


def stored(conn) -> dict:
    stats = db.signal_stats(conn)
    return {key: stats[key] for key in
            ("bill_after_capture_bp", "bill_after_capture_t", "bill_before_corr")
            if key in stats}


def describe_test(figures: dict) -> str | None:
    """One line: what bill auctions have been worth as a signal for bonds."""
    if "bill_after_capture_bp" not in figures or "bill_after_capture_t" not in figures:
        return None
    capture = figures["bill_after_capture_bp"]
    t = figures["bill_after_capture_t"]["value"]
    line = ""
    if "bill_before_corr" in figures:
        line = (f"bond yields have moved the bills' way in the week BEFORE each "
                f"auction (rank correlation {figures['bill_before_corr']['value']:+.2f}); ")
    verdict = ("not a signal" if abs(t) < 2
               else "bonds have kept following the bills" if capture["value"] > 0
               else "bonds have reversed after the bills")
    return (line + f"trading bonds the bills' way from the day after the result to a "
            f"week after the auction has made {capture['value']:+.1f}bp "
            f"(t {t:.1f}, {capture['n']} auctions): {verdict}")


def describe_latest(result: dict, last_sold: dict | None = None) -> str:
    """One line on an auction: yields and changes, or the rejection."""
    if result["rejected"]:
        line = (f"{result['auction_date']}: every bid rejected"
                + (f" (Rs {result['offered_lkr'] / 1e9:.0f}bn offered)"
                   if result["offered_lkr"] else ""))
        if last_sold:
            line += f"; last sold {last_sold['auction_date']}: " + _yields(last_sold)
        return line
    line = f"{result['auction_date']}: " + _yields(result)
    if result["offered_lkr"] and result["accepted_lkr"] is not None:
        line += (f"; Rs {result['accepted_lkr'] / 1e9:.0f}bn taken of "
                 f"{result['offered_lkr'] / 1e9:.0f}bn offered")
        if result["bids_lkr"]:
            line += f", bids {result['bids_lkr'] / result['offered_lkr']:.1f}x"
        line += _phase2_words(result)
    return line


def _phase2_words(result: dict) -> str:
    """"; Rs 39bn more in phase II, Rs 64bn in all", or nothing before the
    phase II note is in."""
    extra = result.get("phase2_lkr")
    if extra is None or result["accepted_lkr"] is None:
        return ""
    if extra == 0:
        return "; nothing more in phase II"
    return (f"; Rs {extra / 1e9:.0f}bn more in phase II, "
            f"Rs {(result['accepted_lkr'] + extra) / 1e9:.0f}bn in all")


def _yields(result: dict) -> str:
    """ "3m 9.35% (+0), 6m 9.43% (-1), ...": each bill's yield and change."""
    parts = []
    for bill in result["bills"]:
        if bill["way_pct"] is None:
            parts.append(f"{bill['name']} none taken")
            continue
        change = (f" ({bill['change_bp']:+.0f})" if bill["change_bp"] is not None else "")
        parts.append(f"{bill['name']} {bill['way_pct']:.2f}%{change}")
    return ", ".join(parts)
