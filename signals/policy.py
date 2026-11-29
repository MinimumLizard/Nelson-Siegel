"""The Central Bank's policy rate: where it is, when it last changed, and
what bonds and the screen did around each change.

    python -m signals.validate      # prints the full table behind this

The data (pipeline/policy_rates.py) is the rate on each business day, so a
decision is read as a day the rate changed. A review that held the rate
leaves no trace, and the list below is changes only.

**What the decisions did.** Two changes fall inside the bond data, which
starts in December 2025. On both, executed trades moved on the day and the
PDMO's quote sheet did not:

    decision                       trades, day   screen, day   trades, week after
    26 May 2026  OPR +100bp, 8.75%   +37bp          -3bp          +27bp
    20 Nov 2026  OPR  +25bp, 9.00%   +21bp          +3bp       (not yet)

(median change in yield across the bonds that traded or were quoted on both
days; "day" is the day before to the decision day; trades on 3 to 6 bonds.)

The Central Bank announces before the market opens, so the day's trades
are already after the decision, while the quote sheet published that
afternoon is not: it moved the next day (+42bp and +11bp). On a decision
day the screen and the `deal` column, which is built on it, predate the
decision. The page says so on those days (`recent_change`).

Two events are a description, not a test: nothing here is a measured
edge, and `events` simply lists what happened around each change so the
table grows as the decisions do.
"""

import numpy as np
import pandas as pd

COLUMNS = ("opr_pct", "sdfr_pct", "slfr_pct")
WINDOWS = {"before": (-5, -1), "day": (-1, 0), "next": (0, 1), "after": (1, 5)}
MIN_BONDS = 3          # bonds with a yield at both ends of a window, for its median
RECENT_DAYS = 1        # trading days after a change that the page still flags


def _clean(rows) -> list[tuple[str, dict]]:
    """Each day's rates with blanks carried forward and one-day slips undone.

    A blank cell is a gap in the library, not a change. A value that moves
    for a single day and comes straight back is a slip in the data: the
    deposit and lending rates read 9.00% and 10.00% on 1 April 2024 alone,
    between 8.50% and 9.50% on either side, when no decision was taken.
    """
    known = {column: None for column in COLUMNS}
    days = []
    for row in rows:
        for column in COLUMNS:
            if row[column] is not None:
                known[column] = row[column]
        days.append((row["obs_date"], dict(known)))
    for index in range(1, len(days) - 1):
        before, now, after = days[index - 1][1], days[index][1], days[index + 1][1]
        for column in COLUMNS:
            if now[column] != before[column] and after[column] == before[column]:
                now[column] = before[column]
    return days


def decisions(conn) -> list[dict]:
    """Every day the policy rate or its corridor changed, oldest first.

    `change_bp` is measured on the OPR when it is known on both sides of
    the change, and on the corridor's floor before the OPR existed.
    """
    rows = conn.execute(
        "SELECT obs_date, opr_pct, sdfr_pct, slfr_pct FROM policy_rates ORDER BY obs_date"
    ).fetchall()
    days = _clean(rows)
    out = []
    for (_, before), (day, now) in zip(days, days[1:]):
        moved = [column for column in COLUMNS if before[column] is not None
                 and now[column] is not None and now[column] != before[column]]
        if not moved:
            continue
        basis = "opr_pct" if "opr_pct" in moved else moved[0]
        out.append({"obs_date": day, **now,
                    "change_bp": round((now[basis] - before[basis]) * 100.0, 2),
                    "previous_pct": before[basis], "measured_on": basis})
    return out


def current(conn, obs_date: str) -> dict | None:
    """The rates in force on `obs_date`, and the last change on or before it."""
    rows = conn.execute(
        """SELECT obs_date, opr_pct, sdfr_pct, slfr_pct FROM policy_rates
            WHERE obs_date <= ? ORDER BY obs_date""", (obs_date,)).fetchall()
    if not rows:
        return None
    as_of, rates = _clean(rows)[-1]
    changes = [row for row in decisions(conn) if row["obs_date"] <= obs_date]
    return {"as_of": as_of, **rates, "last_change": changes[-1] if changes else None}


def _bond_yields(conn, source: str) -> tuple[list[str], pd.DataFrame]:
    """The trading-day calendar and each bond's yield on it: where it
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
    return days, frame.pivot(index="obs_date", columns="isin", values="yield").reindex(days)


def _move(wide: pd.DataFrame, start: int, end: int) -> tuple[float, int]:
    """Median change in yield, bp, over bonds with a yield on both days."""
    if start < 0 or end >= len(wide):
        return np.nan, 0
    change = ((wide.iloc[end] - wide.iloc[start]) * 100.0).dropna()
    return (float(change.median()) if len(change) >= MIN_BONDS else np.nan), len(change)


def events(conn) -> pd.DataFrame:
    """Each change that falls inside the bond data, with the median bond
    move over each of WINDOWS (trading days around it), on executed trades
    and on the screen."""
    trade_days, traded = _bond_yields(conn, "trade")
    _, quoted = _bond_yields(conn, "quote")
    position = {day: index for index, day in enumerate(trade_days)}
    rows = []
    for change in decisions(conn):
        at = position.get(change["obs_date"])
        if at is None:
            continue                     # before the bond data, or not a trading day
        row = {"obs_date": change["obs_date"], "opr_pct": change["opr_pct"],
               "change_bp": change["change_bp"]}
        for name, (start, end) in WINDOWS.items():
            row[f"trades_{name}_bp"], row[f"trades_{name}_n"] = _move(traded, at + start, at + end)
            row[f"screen_{name}_bp"], _ = _move(quoted, at + start, at + end)
        rows.append(row)
    return pd.DataFrame(rows)


def recent_change(conn, obs_date: str) -> dict | None:
    """The change, if the last one was on `obs_date` or RECENT_DAYS trading
    days before it: the window in which the screen has not caught up."""
    days = [row["obs_date"] for row in conn.execute(
        "SELECT obs_date FROM curve_fits WHERE obs_date <= ? ORDER BY obs_date DESC LIMIT ?",
        (obs_date, RECENT_DAYS + 1))]
    latest = current(conn, obs_date)
    change = latest and latest["last_change"]
    return change if change and days and change["obs_date"] >= days[-1] else None


def _word(change_bp: float) -> str:
    return "raised" if change_bp > 0 else "cut" if change_bp < 0 else "changed"


def describe_current(rates: dict, bills_latest: dict | None = None) -> str:
    """One line: the rate, its corridor, the last change, and the bills
    against it."""
    if rates["opr_pct"] is not None:
        line = f"OPR {rates['opr_pct']:.2f}%"
        if rates["sdfr_pct"] is not None and rates["slfr_pct"] is not None:
            line += f" (corridor {rates['sdfr_pct']:.2f}-{rates['slfr_pct']:.2f})"
    else:
        line = f"corridor {rates['sdfr_pct']:.2f}-{rates['slfr_pct']:.2f}%"
    change = rates["last_change"]
    if change:
        line += (f", {_word(change['change_bp'])} {abs(change['change_bp']):.0f}bp "
                 f"on {change['obs_date']}")
    spreads = [f"{bill['name']} bill {bill['way_pct']:.2f}% ({(bill['way_pct'] - rates['opr_pct']) * 100:+.0f}bp)"
               for bill in (bills_latest or {}).get("bills", [])
               if bill["way_pct"] is not None and rates["opr_pct"] is not None
               and bill["tenor_days"] in (91, 364)]
    if spreads:
        line += "; against it, " + ", ".join(spreads)
    return line


def describe_recent(change: dict, history: pd.DataFrame, obs_date: str) -> str:
    """The warning for a decision day: what moved on the day of each change
    so far, trades against the screen, this one included once its trades
    are in."""
    line = (f"the Central Bank {_word(change['change_bp'])} the policy rate "
            f"{abs(change['change_bp']):.0f}bp on {change['obs_date']}, and the quote "
            f"sheet (and the deal column built on it) catches up over a day or so")
    past = history.dropna(subset=["trades_day_bp", "screen_day_bp"]) if not history.empty else history
    past = past[past["obs_date"] <= obs_date] if not past.empty else past
    if not past.empty:
        line += ". On the day of " + "; of ".join(
            f"{row.obs_date} ({row.change_bp:+.0f}bp) trades moved {row.trades_day_bp:+.0f}bp "
            f"and the screen {row.screen_day_bp:+.0f}bp" for row in past.itertuples())
    return line
