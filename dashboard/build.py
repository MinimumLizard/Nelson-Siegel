"""Build a self-contained dashboard page from the database.

    python -m dashboard.build            # writes docs/index.html

The page is plain HTML with an inline SVG chart and no external requests, so
it works from a file:// path, from GitHub Pages, or anywhere else it is
dropped. The daily job regenerates it, which is why nothing here takes
arguments about what to show: it always renders the most recent day.

It leads with the CORE BOOK — the current auction benchmarks that are
genuinely trading — because that is the paper a decision can actually be
executed in. Bonds that trade but are off the run come second, and the rest
of the market is fitted into the curve but not listed. See
`signals/liquidity.py` for why that ordering is not cosmetic.
"""

import argparse
import datetime as dt
import html
from pathlib import Path

from curves import fit as curve_fit
from curves import nelson_siegel as ns
from dashboard import palette
from pipeline import config, db
from signals import (auctions, bills, carry, curve_shape, dealing, execution, executed,
                     liquidity, policy, zscore)
from signals.report import (MAX_TRADEABLE_SPREAD_BP, _expected_capture,
                            entry_gap, reversion_table)

OUTPUT = Path("docs/index.html")
CHART_WIDTH, CHART_HEIGHT = 880, 400
MARGIN = {"left": 58, "right": 18, "top": 18, "bottom": 44}


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------

def gather(conn) -> dict | None:
    row = conn.execute("SELECT MAX(obs_date) AS d FROM curve_fits").fetchone()
    if not row or not row["d"]:
        return None
    obs_date = row["d"]

    fit = dict(conn.execute("SELECT * FROM curve_fits WHERE obs_date=?", (obs_date,)).fetchone())
    residuals = [dict(r) for r in conn.execute(
        "SELECT * FROM curve_residuals WHERE obs_date=? ORDER BY tau_years", (obs_date,))]
    spreads = {r["isin"]: (r["bid_yield"] - r["offer_yield"]) * 100.0
               for r in conn.execute(
                   """SELECT isin, bid_yield, offer_yield FROM observations
                       WHERE obs_date=? AND source='pdmo_daily'
                         AND bid_yield IS NOT NULL AND offer_yield IS NOT NULL""",
                   (obs_date,))}
    # Liquidity decides who appears at all: ranking on z-score alone selects
    # for illiquid bonds, whose stale quotes jump and so score highest.
    facts = liquidity.profile(conn, obs_date)
    tradeable = {isin for isin, spread in spreads.items()
                 if spread <= MAX_TRADEABLE_SPREAD_BP
                 and liquidity.is_tradeable(facts.get(isin))}

    core_isins = {isin for isin in tradeable if liquidity.is_core(facts.get(isin))}

    # Sorted cheap-first: a positive z means the bond yields more than its own
    # recent norm, which is what "cheap" means here.
    signals = [dict(r) for r in conn.execute(
        """SELECT s.*, b.series_label, b.maturity_date FROM bond_signals s
             JOIN bonds b USING(isin) WHERE s.obs_date=? ORDER BY s.zscore DESC""",
        (obs_date,)) if r["isin"] in tradeable]
    core = [row for row in signals if row["isin"] in core_isins]
    others = [row for row in signals if row["isin"] not in core_isins]
    # A pair is only a trade if you can deal in BOTH sides, so switches are
    # restricted to two core legs rather than anything merely quoted.
    switches = [dict(r) for r in conn.execute(
        """SELECT s.*, ba.series_label AS label_a, bb.series_label AS label_b
             FROM switch_signals s
             JOIN bonds ba ON ba.isin=s.isin_a JOIN bonds bb ON bb.isin=s.isin_b
            WHERE s.obs_date=? ORDER BY ABS(s.zscore) DESC""", (obs_date,))
        if {r["isin_a"], r["isin_b"]} <= core_isins][:8]
    waiting = _waiting(conn, obs_date, facts)
    # Two market-wide facts a level depends on: where trades actually print
    # relative to the screen, and what it costs to fund a position.
    gap = execution.gap(conn, obs_date)
    # Where each bond is expected to actually deal next, and the market's
    # part of that, which is what carry is entered at.
    deals = dealing.forecast(conn, obs_date)
    money = carry.profile(conn, obs_date, entry_gap_bp=entry_gap(deals, gap))
    funding = carry.funding_rate(conn, obs_date)
    reversion = reversion_table(conn)
    trades_through = liquidity.last_complete_trade_day(conn, obs_date) or obs_date
    # The UNCAPPED newest published trade day, used only to word the chart.
    # `last_complete_trade_day` deliberately gives up past a 7-day lag so a
    # dead feed cannot keep a bond looking liquid, and the `or obs_date`
    # above then makes the lag read as zero — which would have the page
    # claim a bond "did not trade" on the strength of a file that never
    # arrived. That is the same mistake in the opposite direction, so the
    # wording works off the real publication date, with None meaning no
    # trade data exists at or before this day at all.
    published_through = conn.execute(
        """SELECT MAX(obs_date) AS d FROM trade_summary
            WHERE security_type = 'TBond' AND obs_date <= ?""",
        (obs_date,)).fetchone()["d"]
    carried_trades = _carried_trades(residuals, facts)
    quotes = {r["isin"]: r["mid_yield"] for r in conn.execute(
        """SELECT isin, mid_yield FROM observations WHERE obs_date=?
             AND source='pdmo_daily' AND mid_yield IS NOT NULL""", (obs_date,))}
    labels = {r["isin"]: r["series_label"] or r["isin"]
              for r in conn.execute("SELECT isin, series_label FROM bonds")}

    coverage = conn.execute(
        """SELECT COUNT(*) AS days, MIN(obs_date) AS first, MAX(obs_date) AS last
             FROM curve_fits""").fetchone()
    # The trade summary for a day is published after its daily report, so the
    # newest curve often has no trades yet. Fall back to the most recent day
    # that does, labelled with its date, rather than showing a blank tile.
    last_checked = curve_fit.trade_check_age(conn, obs_date)

    return {
        "obs_date": obs_date, "fit": fit, "residuals": residuals,
        "spreads": spreads, "signals": signals, "switches": switches,
        "core": core, "others": others, "core_isins": core_isins,
        "waiting": waiting, "liquidity": facts, "labels": labels,
        "carry": money, "funding": funding, "gap": gap, "dealing": deals,
        "reversion": reversion, "quotes": quotes,
        "trades_through": trades_through, "carried_trades": carried_trades,
        "published_through": published_through,
        "coverage": dict(coverage),
        "last_checked": last_checked,
        "hidden": len(spreads) - len(tradeable),
        "curve_shape": curve_shape.on(conn, obs_date),
        "curve_history": curve_shape.history(conn),
        "executed": executed.stored(conn),
        "upcoming": auctions.upcoming(conn, obs_date),
        "auction_pricing": auctions.stored(conn),
        "bills": _bill_data(conn, obs_date),
        "policy": _policy_data(conn, obs_date),
    }


def _policy_data(conn, obs_date) -> dict | None:
    """The policy rate in force, its recent changes with what bonds did
    around them, and whether the screen is still catching up with one."""
    rates = policy.current(conn, obs_date)
    if rates is None:
        return None
    history = policy.events(conn)
    moves = {row["obs_date"]: row for row in history.to_dict("records")}
    changes = [change for change in policy.decisions(conn) if change["obs_date"] <= obs_date]
    recent = policy.recent_change(conn, obs_date)
    return {"rates": rates, "changes": changes[-6:], "moves": moves,
            "recent": recent,
            "warning": policy.describe_recent(recent, history, obs_date) if recent else None}


def _bill_data(conn, obs_date) -> dict | None:
    """The latest bill auction, the last that sold if that one was
    rejected, the next announced, and the nightly test of them."""
    result = bills.latest(conn, obs_date)
    if result is None:
        return None
    return {"latest": result,
            "last_sold": bills.latest(conn, obs_date, sold=True) if result["rejected"] else None,
            "upcoming": bills.upcoming(conn, obs_date),
            "tested": bills.stored(conn)}


# How stale a print may be and still be carried onto the chart. The gap this
# bridges is the trade file publishing a day or more behind the quote sheet,
# which has reached three days. Past this a bond has not simply been waiting
# on a file, it has not been trading, and its last level is no longer where
# anyone would deal.
CARRY_FORWARD_MAX_DAYS = 10


def _trade_feed_lag(data) -> int | None:
    """Days between the day being shown and the newest published trade file.

    0 means the file for this very day has landed, so a bond with no print
    in it simply did not trade. Above 0 means the file has not appeared yet
    and nothing can be said about what traded. None means there is no trade
    data at all at or before this day.
    """
    published = data.get("published_through")
    if not published:
        return None
    return (dt.date.fromisoformat(data["obs_date"])
            - dt.date.fromisoformat(published)).days


def _no_print_reason(data) -> str:
    """Why a bond has no executed level today — quiet, or not yet published.

    These are different facts and the page used to assert the second one
    unconditionally. The distinction is the whole point of carrying marks
    forward: "nobody dealt in this bond" is a market observation, while
    "the file has not arrived" is a statement about the PDMO's publishing
    schedule, and reading one as the other is how a quiet session looks
    like a broken feed. Since 2026-09-21 the trade file has mostly landed
    the same evening, so the wrong branch was the one being shown.
    """
    lag = _trade_feed_lag(data)
    if lag == 0:
        return f'no trade on {data["obs_date"]}'
    return f'not yet published for {data["obs_date"]}'


def _carried_trades(residuals, facts) -> list[dict]:
    """Each bond's last known print, for bonds with none published today.

    Without this the chart loses every executed mark on any day whose trade
    file has not landed — which is most days, and always the newest one. The
    marks are drawn open and tipped with their own date, so a carried level
    reads as what it is rather than as today's.
    """
    traded_today = {row["isin"] for row in residuals if row["source"] == "trade"}
    tau = {row["isin"]: row["tau_years"] for row in residuals
           if row["source"] == "quote"}
    out = []
    for isin, fact in facts.items():
        age = fact.get("days_since_trade")
        # age 0 means the bond DID print today, even if the curve has not been
        # refit to include it yet. That is a same-day trade waiting on a
        # refit, not a carried one, and labelling it "carried forward" would
        # be wrong in the one direction this mark exists to avoid.
        if (isin in traded_today or isin not in tau
                or fact.get("last_trade_yield") is None
                or not age or age > CARRY_FORWARD_MAX_DAYS):
            continue
        out.append({"isin": isin, "tau_years": tau[isin],
                    "observed_yield": fact["last_trade_yield"],
                    "obs_date": fact["last_trade_date"], "days_ago": age})
    return out


def _waiting(conn, obs_date, facts) -> list[dict]:
    """Tradeable bonds quoted today that have no z-score yet.

    A bond auctioned last month is the most tradeable paper on the screen and
    the least likely to have the ~30 days of residual history a z-score needs.
    Dropping it silently would hide exactly what matters most, so it is named
    with the history it has so far.
    """
    scored = {r["isin"] for r in conn.execute(
        "SELECT isin FROM bond_signals WHERE obs_date=?", (obs_date,))}
    quoted = {r["isin"] for r in conn.execute(
        """SELECT isin FROM observations WHERE obs_date=? AND source='pdmo_daily'
             AND bid_yield IS NOT NULL""", (obs_date,))}
    labels = {r["isin"]: r["series_label"]
              for r in conn.execute("SELECT isin, series_label FROM bonds")}
    out = []
    for isin, fact in sorted(facts.items(), key=lambda kv: -kv[1]["turnover_lkr"]):
        if isin not in quoted or isin in scored or not liquidity.is_tradeable(fact):
            continue
        days = conn.execute(
            """SELECT COUNT(*) c FROM curve_residuals
                WHERE isin=? AND source='quote' AND obs_date<=?""",
            (isin, obs_date)).fetchone()["c"]
        out.append({"isin": isin, "label": labels.get(isin) or isin,
                    "days": days, "facts": fact})
    return out


# ---------------------------------------------------------------------------
# The curve chart, as inline SVG
# ---------------------------------------------------------------------------

def _scales(residuals):
    taus = [r["tau_years"] for r in residuals]
    ys = [r["observed_yield"] for r in residuals]
    x_max = max(taus) * 1.06
    y_min, y_max = min(ys), max(ys)
    pad = max((y_max - y_min) * 0.12, 0.15)
    return 0.0, x_max, y_min - pad, y_max + pad


def _nice_ticks(low, high, count=5):
    span = high - low
    if span <= 0:
        return [low]
    raw = span / count
    magnitude = 10 ** int(f"{raw:e}".split("e")[1])
    step = min((m * magnitude for m in (1, 2, 2.5, 5, 10) if m * magnitude >= raw),
               default=magnitude)
    start = (int(low / step) + (1 if low > 0 else 0)) * step
    ticks, value = [], start
    while value <= high:
        ticks.append(round(value, 6))
        value += step
    return ticks


def curve_svg(data) -> str:
    residuals = data["residuals"]
    if not residuals:
        return "<p class='empty'>No residuals for this day.</p>"
    fit = data["fit"]
    x0, x1, y0, y1 = _scales(residuals)
    left, right = MARGIN["left"], CHART_WIDTH - MARGIN["right"]
    top, bottom = MARGIN["top"], CHART_HEIGHT - MARGIN["bottom"]

    def sx(tau):
        return left + (tau - x0) / (x1 - x0) * (right - left)

    def sy(value):
        return bottom - (value - y0) / (y1 - y0) * (bottom - top)

    parts = [f'<svg viewBox="0 0 {CHART_WIDTH} {CHART_HEIGHT}" role="img" '
             f'aria-label="Fitted yield curve for {data["obs_date"]}" class="curve">']

    # Gridlines and axes, recessive.
    for value in _nice_ticks(y0, y1):
        y = sy(value)
        parts.append(f'<line class="grid" x1="{left}" y1="{y:.1f}" x2="{right}" y2="{y:.1f}"/>')
        parts.append(f'<text class="tick" x="{left - 10}" y="{y + 4:.1f}" '
                     f'text-anchor="end">{value:.1f}</text>')
    for tau in _nice_ticks(x0, x1, 7):
        if tau < x0:
            continue
        x = sx(tau)
        parts.append(f'<text class="tick" x="{x:.1f}" y="{bottom + 22}" '
                     f'text-anchor="middle">{tau:.0f}y</text>')
    parts.append(f'<line class="axis" x1="{left}" y1="{bottom}" x2="{right}" y2="{bottom}"/>')

    # The fitted curve itself.
    betas = (fit["beta0"], fit["beta1"], fit["beta2"])
    steps = 160
    points = []
    for index in range(steps + 1):
        tau = max(x0 + (x1 - x0) * index / steps, 0.02)
        points.append(f"{sx(tau):.1f},{sy(float(ns.predict([tau], betas, fit['lambda_years'])[0])):.1f}")
    parts.append(f'<polyline class="fitline" points="{" ".join(points)}"/>')

    # Quote marks, sized by the weight each carried in the fit. Core bonds are
    # drawn solid and the rest faded — an intensity difference, deliberately
    # not a fourth colour, since three categorical hues are already on screen.
    quotes = [r for r in residuals if r["source"] == "quote"]
    core_isins = data.get("core_isins") or set()
    labels = data.get("labels") or {}
    max_weight = max((r["weight"] or 1.0) for r in quotes) if quotes else 1.0
    for row in quotes:
        weight = row["weight"] or 1.0
        radius = 4.0 + 3.5 * (weight / max_weight) ** 0.5
        is_core = row["isin"] in core_isins
        name = labels.get(row["isin"]) or row["isin"]
        tip = (f'{name} · {row["tau_years"]:.1f}y · {row["observed_yield"]:.2f}% · '
               f'{row["residual_bp"]:+.0f}bp vs curve'
               + (" · core book" if is_core else ""))
        parts.append(f'<circle class="quote{" core" if is_core else ""}" '
                     f'cx="{sx(row["tau_years"]):.1f}" '
                     f'cy="{sy(row["observed_yield"]):.1f}" r="{radius:.1f}" '
                     f'data-tip="{html.escape(tip)}"><title>{html.escape(tip)}</title></circle>')

    def diamond(tau, yield_pct, css, tip):
        x, y = sx(tau), sy(yield_pct)
        return (f'<path class="{css}" d="M {x:.1f} {y - 6:.1f} L {x + 6:.1f} {y:.1f} '
                f'L {x:.1f} {y + 6:.1f} L {x - 6:.1f} {y:.1f} Z" '
                f'data-tip="{html.escape(tip)}"><title>{html.escape(tip)}</title></path>')

    # Executed trades, held out of the fit. Solid: this day's own prints.
    for row in (r for r in residuals if r["source"] == "trade"):
        parts.append(diamond(
            row["tau_years"], row["observed_yield"], "trade",
            f'{labels.get(row["isin"]) or row["isin"]} traded · '
            f'{row["tau_years"]:.1f}y · {row["observed_yield"]:.2f}% · '
            f'{row["residual_bp"]:+.0f}bp vs curve'))

    # Hollow: the last known print for a bond whose newer trades have not been
    # published yet. The trade file runs a day or more behind the quote sheet,
    # so on most days this chart would otherwise show no executed levels at
    # all — the marks simply vanish on the one view built to compare them.
    # Carried forward with its date, and drawn open so it can never be mistaken
    # for today's, rather than dropped or silently redated.
    for row in data.get("carried_trades", []):
        parts.append(diamond(
            row["tau_years"], row["observed_yield"], "trade carried",
            f'{labels.get(row["isin"]) or row["isin"]} last traded '
            f'{row["obs_date"]} ({row["days_ago"]}d ago) · '
            f'{row["observed_yield"]:.2f}% · {_no_print_reason(data)}'))

    parts.append(f'<text class="axis-label" x="{(left + right) / 2:.0f}" '
                 f'y="{CHART_HEIGHT - 6}" text-anchor="middle">years to maturity</text>')
    parts.append(f'<text class="axis-label" transform="translate(14,{(top + bottom) / 2:.0f}) '
                 f'rotate(-90)" text-anchor="middle">yield, % p.a.</text>')
    parts.append("</svg>")
    return "".join(parts)


SHAPE_HEIGHT = 300
SHAPE_MARGIN = {"left": 58, "right": 62, "top": 14, "bottom": 34}


def shape_svg(data) -> str:
    """Each curve spread over time, on one bp axis: four lines, end-labelled.

    Hovering anywhere on the plot reads out all four spreads for that date —
    the pointer finds a date, never a 2px line.
    """
    history = data.get("curve_history") or {}
    pairs = [curve_shape.pair_name(*pair) for pair in curve_shape.PAIRS
             if curve_shape.pair_name(*pair) in history]
    if not pairs:
        return "<p class='empty'>No curve spreads stored yet.</p>"
    dates = sorted({when for pair in pairs for when, _ in history[pair]})
    values = {pair: dict(history[pair]) for pair in pairs}
    every = [value for pair in pairs for value in values[pair].values()]
    low, high = min(every), max(every)
    pad = (high - low) * 0.06 or 5.0
    y0, y1 = low - pad, high + pad
    left, right = SHAPE_MARGIN["left"], CHART_WIDTH - SHAPE_MARGIN["right"]
    top, bottom = SHAPE_MARGIN["top"], SHAPE_HEIGHT - SHAPE_MARGIN["bottom"]
    step = (right - left) / max(len(dates) - 1, 1)

    def sx(index):
        return left + index * step

    def sy(value):
        return bottom - (value - y0) / (y1 - y0) * (bottom - top)

    parts = [f'<svg viewBox="0 0 {CHART_WIDTH} {SHAPE_HEIGHT}" role="img" '
             f'aria-label="Curve spreads from {dates[0]} to {dates[-1]}" class="curve">']
    for value in _nice_ticks(y0, y1):
        y = sy(value)
        parts.append(f'<line class="grid" x1="{left}" y1="{y:.1f}" x2="{right}" y2="{y:.1f}"/>')
        parts.append(f'<text class="tick" x="{left - 10}" y="{y + 4:.1f}" '
                     f'text-anchor="end">{value:.0f}</text>')
    # One tick per month, at its first fitted day.
    seen = set()
    for index, when in enumerate(dates):
        month = when[:7]
        if month in seen:
            continue
        seen.add(month)
        label = dt.date.fromisoformat(when).strftime("%b")
        parts.append(f'<text class="tick" x="{sx(index):.1f}" y="{bottom + 20}" '
                     f'text-anchor="middle">{label}</text>')
    parts.append(f'<line class="axis" x1="{left}" y1="{bottom}" x2="{right}" y2="{bottom}"/>')

    for slot, pair in enumerate(pairs, start=1):
        points = " ".join(f"{sx(index):.1f},{sy(values[pair][when]):.1f}"
                          for index, when in enumerate(dates) if when in values[pair])
        parts.append(f'<polyline class="shapeline" style="stroke:var(--series-{slot})" '
                     f'points="{points}"/>')

    # End labels in ink, nudged apart so two close spreads never overprint.
    ends = sorted(((sy(values[pair][dates[-1]]), pair) for pair in pairs
                   if dates[-1] in values[pair]), reverse=True)
    placed = []
    for y, pair in ends:
        if placed and placed[-1] - y < 13:
            y = placed[-1] - 13
        placed.append(y)
        parts.append(f'<text class="endlabel" x="{right + 6}" y="{y + 4:.1f}">'
                     f'{pair} {values[pair][dates[-1]]:.0f}</text>')

    # Hover bands: one per date, the full height of the plot.
    for index, when in enumerate(dates):
        readout = " · ".join(f"{pair} {values[pair][when]:.0f}"
                             for pair in pairs if when in values[pair])
        tip = html.escape(f"{when} · {readout} bp")
        parts.append(f'<rect class="xhair" x="{sx(index) - step / 2:.1f}" y="{top}" '
                     f'width="{max(step, 1):.2f}" height="{bottom - top}" '
                     f'data-tip="{tip}"/>')
    parts.append(f'<text class="axis-label" transform="translate(14,{(top + bottom) / 2:.0f}) '
                 f'rotate(-90)" text-anchor="middle">long less 2-year, bp</text>')
    parts.append("</svg>")
    return "".join(parts)


def _shape_rows(rows) -> str:
    out = []
    for row in rows:
        def show(value, fmt):
            return "–" if value is None else format(value, fmt)
        shown = show(row["reversion_bp"], ".1f")
        clears, verdict = curve_shape.verdict(row)
        colour = "var(--good)" if clears else "var(--warning)"
        out.append(
            f'<tr><td>{row["pair"]}</td><td>{row["spread_bp"]:.0f}</td>'
            f'<td>{show(row["mean_bp"], ".0f")}</td><td>{show(row["zscore"], "+.1f")}</td>'
            f'<td>{show(row["change_20d_bp"], "+.0f")}</td>'
            f'<td>{row["low_bp"]:.0f} – {row["high_bp"]:.0f}</td>'
            f'<td>{show(row["cost_bp"], ".0f")}</td><td>{shown}</td>'
            f'<td><span class="badge"><i style="background:{colour}"></i>{verdict}</span></td></tr>')
    return "".join(out)


# ---------------------------------------------------------------------------
# Page
# ---------------------------------------------------------------------------

STYLE = palette.CSS + """
* { box-sizing: border-box; }
body { margin: 0; background: var(--plane); color: var(--ink);
       font: 14px/1.5 system-ui, -apple-system, "Segoe UI", sans-serif; }
.wrap { max-width: 980px; margin: 0 auto; padding: 28px 20px 56px; }
h1 { font-size: 21px; margin: 0 0 4px; letter-spacing: -0.01em; }
h2 { font-size: 15px; margin: 32px 0 10px; }
.sub { color: var(--ink-2); margin: 0 0 22px; }
.card { background: var(--surface); border: 1px solid var(--border);
        border-radius: 10px; padding: 16px;
        /* Wide tables scroll inside their card rather than pushing the whole
           page sideways on a phone. */
        overflow-x: auto; }
.tiles { display: grid; grid-template-columns: repeat(auto-fit, minmax(124px, 1fr));
         gap: 10px; margin-bottom: 22px; }
.tile .label { color: var(--muted); font-size: 12px; }
.tile .value { font-size: 25px; margin-top: 2px; letter-spacing: -0.02em; }
.tile .note { color: var(--ink-2); font-size: 12px; }
.curve { width: 100%; height: auto; display: block; }
.grid { stroke: var(--grid); stroke-width: 1; }
.axis { stroke: var(--axis); stroke-width: 1; }
.tick, .axis-label { fill: var(--muted); font-size: 11px; }
.fitline { fill: none; stroke: var(--series-1); stroke-width: 2;
           stroke-linecap: round; }
.quote { fill: var(--muted); fill-opacity: .38; stroke: var(--surface);
         stroke-width: 2; }
.quote.core { fill: var(--ink-2); fill-opacity: .95; }
.trade { fill: var(--series-2); stroke: var(--surface); stroke-width: 2; }
.trade.carried { fill: none; stroke: var(--series-2); stroke-width: 2; }
.shapeline { fill: none; stroke-width: 2; stroke-linejoin: round; stroke-linecap: round; }
.endlabel { fill: var(--ink-2); font-size: 11px; }
.xhair { fill: var(--ink); fill-opacity: 0; }
.xhair:hover { fill-opacity: .12; }
.legend { display: flex; gap: 18px; flex-wrap: wrap; color: var(--ink-2);
          font-size: 12px; margin-top: 10px; }
.legend i { display: inline-block; width: 11px; height: 11px; margin-right: 6px;
            vertical-align: -1px; border-radius: 50%; }
.legend .line-key { width: 16px; height: 3px; border-radius: 2px; vertical-align: 3px; }
.legend .muted-key { color: var(--muted); font-style: italic; }
.cols { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; }
/* A grid column is otherwise at least as wide as its widest table, which
   pushed the page sideways on a phone; the card scrolls instead. */
.cols > div { min-width: 0; }
@media (max-width: 720px) { .cols { grid-template-columns: 1fr; } }
table { width: 100%; border-collapse: collapse; font-variant-numeric: tabular-nums; }
th { text-align: right; font-weight: 500; color: var(--muted); font-size: 11px;
     padding: 0 0 6px 14px; border-bottom: 1px solid var(--border);
     white-space: nowrap; }
th:first-child { padding-left: 0; }
th:first-child, td:first-child { text-align: left; }
td { padding: 7px 0 7px 14px; border-bottom: 1px solid var(--border); text-align: right; }
td:first-child { padding-left: 0; }
tr:last-child td { border-bottom: none; }
.bar { position: relative; height: 8px; border-radius: 4px; background: var(--neutral);
       overflow: hidden; min-width: 60px; }
.bar span { position: absolute; top: 0; bottom: 0; border-radius: 4px; }
.cheap span { background: var(--cheap); left: 50%; }
.rich span { background: var(--rich); right: 50%; }
.bench { font-size: 10px; letter-spacing: .04em; text-transform: uppercase;
         color: var(--series-1); border: 1px solid var(--series-1);
         border-radius: 4px; padding: 0 4px; margin-left: 6px; }
.badge { display: inline-flex; align-items: center; gap: 5px; font-size: 12px;
         color: var(--ink-2); white-space: nowrap; }
.badge i { width: 8px; height: 8px; border-radius: 50%; flex: none; }
.hot { color: var(--series-2); font-weight: 600; }
.age { color: var(--muted); font-size: 10px; margin-left: 3px; }
.tier { color: var(--muted); font-size: 12.5px; margin: -4px 0 10px; }
.foot { color: var(--ink-2); font-size: 12.5px; margin-top: 10px; }
.foot code { background: var(--neutral); padding: 1px 5px; border-radius: 4px; }
.empty { color: var(--muted); }
#tip { position: fixed; pointer-events: none; opacity: 0; transition: opacity .1s;
       background: var(--ink); color: var(--surface); font-size: 12px;
       padding: 5px 9px; border-radius: 6px; z-index: 9; white-space: nowrap; }
"""

SCRIPT = """
const tip = document.getElementById('tip');
for (const mark of document.querySelectorAll('[data-tip]')) {
  mark.addEventListener('pointerenter', event => {
    tip.textContent = mark.dataset.tip;
    tip.style.opacity = 1;
    const box = mark.getBoundingClientRect();
    tip.style.left = Math.min(box.left, window.innerWidth - tip.offsetWidth - 12) + 'px';
    tip.style.top = (box.top - tip.offsetHeight - 8) + 'px';
  });
  mark.addEventListener('pointerleave', () => { tip.style.opacity = 0; });
}
"""


def _signal_rows(signals, spreads, cheap: bool, limit=6, facts=None) -> str:
    """One side of a tier: the cheapest, or the richest.

    Split on the SIGN of the z-score rather than by slicing `limit` rows off
    each end of the sorted list. A z-score is the gap divided by a positive
    standard deviation, so its sign is the direction — which means every row
    lands under the right heading, and a list shorter than 2*limit can no
    longer put the same bond in both tables, as end-slicing did.
    """
    side = [row for row in signals if (row["zscore"] >= 0) == cheap]
    rows = side[:limit] if cheap else list(reversed(side[-limit:]))
    widest = max((abs(r["dislocation_bp"]) for r in signals), default=1.0) or 1.0
    cells = []
    for row in rows:
        gap = row["dislocation_bp"]
        share = min(abs(gap) / widest, 1.0) * 50.0
        side = "cheap" if gap >= 0 else "rich"
        spread = spreads.get(row["isin"])
        spread_cell = f"{spread:.0f}" if spread is not None else "–"
        fact = (facts or {}).get(row["isin"], {})
        name = html.escape(row["series_label"] or row["isin"])
        if fact.get("is_benchmark"):
            name += ('<span class="bench" title="named in a recent auction '
                     'announcement">bmk</span>')
        turnover = f'{fact.get("turnover_lkr", 0) / 1e9:.0f}' if fact else "–"
        cells.append(
            f'<tr><td>{name}</td>'
            f'<td>{gap:+.1f}</td><td>{row["zscore"]:.1f}</td>'
            f'<td>{spread_cell}</td><td>{turnover}</td>'
            f'<td style="width:30%"><div class="bar {side}">'
            f'<span style="width:{share:.1f}%"></span></div></td></tr>')
    return "".join(cells)


def _core_rows(core, spreads, facts, money=None, quotes=None, deals=None) -> str:
    """The core book in full, cheapest at the top.

    Unlike the other tables this one is never trimmed. It is only ever a
    handful of bonds, it is the book a decision is executed in, and a
    benchmark sitting in the MIDDLE of the pack is itself worth seeing.
    """
    widest = max((abs(row["dislocation_bp"]) for row in core), default=1.0) or 1.0
    out = []
    for row in core:
        gap = row["dislocation_bp"]
        share = min(abs(gap) / widest, 1.0) * 50.0
        side = "cheap" if gap >= 0 else "rich"
        fact = facts.get(row["isin"], {})
        spread = spreads.get(row["isin"])
        spread_cell = f"{spread:.0f}" if spread is not None else "–"
        since = fact.get("days_since_auction")
        if since is None:
            auction = "–"
        elif fact.get("post_auction"):
            auction = (f'<span class="hot" title="still inside the '
                       f'{liquidity.POST_AUCTION_DAYS}-day window in which freshly '
                       f'auctioned paper has sat cheap">{since}d</span>')
        else:
            auction = f'{since}d'
        cover = f'{fact["bid_to_cover"]:.1f}×' if fact.get("bid_to_cover") else "–"
        held = (money or {}).get(row["isin"])
        carry_cells = (f'<td>{held["carry_bp"]:.0f}</td>'
                       f'<td>{held["roll_bp"]:+.0f}</td>'
                       f'<td><b>{held["per_duration_bp"]:.0f}</b></td>'
                       if held else '<td>–</td><td>–</td><td>–</td>')
        # The quote is an indicative mid of the PDMO's AVERAGE buying and
        # selling prices; `traded` is where the bond last actually changed
        # hands. They have been 14-46bp apart and only one is obtainable.
        quoted = (quotes or {}).get(row["isin"])
        done, age = fact.get("last_trade_yield"), fact.get("days_since_trade")
        traded = (f'{done:.2f}<span class="age">{age}d</span>' if done and age
                  else f'{done:.2f}' if done else "–")
        # One append, one row. An earlier version split this across two
        # appends with a conditional expression spanning the first — it
        # happened to emit valid HTML, but a ternary wrapping a whole row is
        # exactly the shape that once swallowed four cells when a value was
        # missing, so the branch is confined to the one cell it concerns.
        quote_cell = f"{quoted:.2f}" if quoted is not None else "–"
        expected = ((deals or {}).get("bonds") or {}).get(row["isin"])
        deal_cell = f'<b>{expected["expected_yield"]:.2f}</b>' if expected else "–"
        out.append(
            f'<tr><td>{html.escape(row["series_label"] or row["isin"])}</td>'
            f'<td>{quote_cell}</td>'
            f'<td>{traded}</td>'
            f'<td>{deal_cell}</td>'
            f'<td>{gap:+.1f}</td><td>{row["zscore"]:.1f}</td>'
            f'<td>{spread_cell}</td>'
            f'{carry_cells}'
            f'<td>{fact.get("turnover_lkr", 0) / 1e9:.0f}</td>'
            f'<td>{fact.get("days_traded", 0)}</td>'
            f'<td>{auction}</td><td>{cover}</td>'
            f'<td style="width:22%"><div class="bar {side}">'
            f'<span style="width:{share:.1f}%"></span></div></td></tr>')
    return "".join(out)


def _executed_note(data) -> str:
    """What the gap/z columns have been worth on executed trades, and how
    much the screen understates how far yields move. Measured nightly."""
    figures = data.get("executed") or {}
    parts = []
    capture = executed.describe_capture(figures)
    if capture:
        parts.append(f'<b>Tested on trades.</b> The <b>gap</b> and <b>z</b> columns '
                     f'describe the screen, and the screen lags the market by about a '
                     f'day, so much of what reverts there is the screen catching up. '
                     f'Measured instead {html.escape(capture).replace("&gt;=", "≥")}. '
                     f'A switch costs 5 to 17bp '
                     f'to put on, so read the ordering as a description of the screen, '
                     f'not as a trade.')
    risk = executed.describe_risk(figures)
    if risk:
        parts.append(f'<b>Risk.</b> The screen is smoothed as well as late: '
                     f'{html.escape(risk)}. A risk figure built on the screen '
                     f'understates it.')
    return "".join(f'<p class="foot">{part}</p>' for part in parts)


def _upcoming_card(data) -> str:
    """An announced auction still to come, shown only while there is one."""
    coming = data.get("upcoming") or []
    if not coming:
        return ""
    levels = ((data.get("dealing") or {}).get("bonds")) or {}
    rows = []
    for row in coming:
        offered = f'{row["offered_lkr"] / 1e9:.0f}' if row["offered_lkr"] else "–"
        level = levels.get(row["isin"], {}).get("expected_yield")
        rows.append(f'<tr><td style="white-space:nowrap">{html.escape(row["auction_date"])}</td>'
                    f'<td>{html.escape(row["series_label"] or row["isin"])}</td>'
                    f'<td>{offered}</td><td>{f"{level:.2f}" if level else "–"}</td></tr>')
    rows = "".join(rows)
    pricing = auctions.describe_pricing(data.get("auction_pricing") or {})
    note = (f'<p class="foot">Bids go through a primary dealer. Measured over this '
            f'history, {html.escape(pricing)}. Bid where the bond deals, not where '
            f'the screen quotes it.</p>' if pricing else "")
    return (f'<h2>Upcoming auction</h2><div class="card"><table><thead><tr>'
            f'<th>date</th><th>series</th><th>Rs bn offered</th>'
            f'<th title="where this bond is expected to trade now">deal level</th>'
            f'</tr></thead><tbody>{rows}</tbody></table></div>{note}')


def _bill_card(data) -> str:
    """The week's Treasury bill auction: yields by tenor, what was taken of
    what was offered, any outright rejection, and the next auction."""
    info = data.get("bills")
    if not info:
        return ""
    latest, shown = info["latest"], info["latest"]
    lead = ""
    if latest["rejected"]:
        offered = (f' (Rs {latest["offered_lkr"] / 1e9:.0f}bn offered)'
                   if latest["offered_lkr"] else "")
        lead = (f'<p class="tier"><b class="hot">{html.escape(latest["auction_date"])}: '
                f'every bid rejected{offered}.</b> The PDMO accepted none of the '
                f'bids it received.</p>')
        shown = info.get("last_sold")
    rows = []
    for bill in (shown or {}).get("bills", []):
        way = f'{bill["way_pct"]:.2f}' if bill["way_pct"] is not None else "none taken"
        change = f'{bill["change_bp"]:+.0f}' if bill["change_bp"] is not None else "–"
        offered = f'{bill["offered_lkr"] / 1e9:.0f}' if bill["offered_lkr"] else "–"
        taken = (f'{bill["accepted_lkr"] / 1e9:.1f}'
                 if bill["accepted_lkr"] is not None else "–")
        cover = (f'{bill["bids_lkr"] / bill["offered_lkr"]:.1f}x'
                 if bill["bids_lkr"] and bill["offered_lkr"] else "–")
        rows.append(f'<tr><td>{bill["name"]}</td><td>{way}</td><td>{change}</td>'
                    f'<td>{offered}</td><td>{taken}</td><td>{cover}</td></tr>')
    table = ""
    if rows:
        caption = ("" if shown is latest else
                   f'<p class="tier">The last auction that sold, '
                   f'{html.escape(shown["auction_date"])}:</p>')
        table = (f'{caption}<div class="card"><table><thead><tr><th>bill</th>'
                 f'<th>yield %</th><th title="against the previous auction, bp">chg</th>'
                 f'<th title="Rs bn">offered</th><th title="Rs bn">taken</th>'
                 f'<th title="bids over the amount offered">bids</th></tr></thead>'
                 f'<tbody>{"".join(rows)}</tbody></table></div>'
                 f'<p class="foot">Amounts in Rs bn · chg is the yield\'s change '
                 f'against the previous auction, bp · bids is bids over the '
                 f'amount offered.</p>')
    notes = []
    extra = (shown or {}).get("phase2_lkr")
    if extra is not None and shown.get("accepted_lkr") is not None:
        sold = shown["accepted_lkr"] + extra
        offered = (f', against Rs {shown["offered_lkr"] / 1e9:.0f}bn offered'
                   if shown.get("offered_lkr") else "")
        notes.append(
            '<b>Phase II:</b> nothing more was taken at the auction\'s yields the next day.'
            if extra == 0 else
            f'<b>Phase II:</b> dealers took Rs {extra / 1e9:.1f}bn more at the auction\'s '
            f'yields the next day, so Rs {sold / 1e9:.1f}bn was sold in all{offered}. '
            f'The PDMO gives one total for all the bills, so "taken" above is the '
            f'auction alone.')
    coming = info.get("upcoming")
    if coming:
        amounts = ", ".join(f'{bill["name"]} {bill["offered_lkr"] / 1e9:.0f}'
                            for bill in coming["bills"] if bill["offered_lkr"])
        notes.append(f'<b>Next:</b> {html.escape(coming["auction_date"])}, '
                     f'Rs {coming["offered_lkr"] / 1e9:.0f}bn offered ({amounts}).')
    twelve = next((bill for bill in (shown or {}).get("bills", [])
                   if bill["tenor_days"] == 364 and bill["way_pct"] is not None), None)
    funding = data.get("funding")
    if twelve and funding:
        notes.append(f'The 12-month auction yield, {twelve["way_pct"]:.2f}%, against '
                     f'{funding["bill_pct"]:.2f}% for 12-month bills traded in the '
                     f'market, which is what the funding tile uses.')
    test = bills.describe_test(info.get("tested") or {})
    if test:
        notes.append(f'<b>Tested on trades.</b> Bill results are public the moment '
                     f'they print, so the question was whether bonds take days to '
                     f'catch up. Measured on executed trades, {html.escape(test)}.')
    foot = "".join(f'<p class="foot">{note}</p>' for note in notes)
    return (f'<h2>Treasury bills — the weekly auction</h2>'
            f'<p class="tier">The government\'s cost of 3-, 6- and 12-month money, '
            f'auctioned every week. Results to {html.escape(latest["auction_date"])}.'
            f'</p>{lead}{table}{foot}')


def _policy_warning(data) -> str:
    """A banner on the day or two after a policy change, while the screen
    and the deal column still predate it."""
    warning = (data.get("policy") or {}).get("warning")
    if not warning:
        return ""
    return (f'<p class="tier"><b class="hot">Policy rate change.</b> '
            f'{html.escape(warning[0].upper() + warning[1:])}.</p>')


def _policy_card(data) -> str:
    """The Central Bank's recent changes, with what trades and the screen
    did around each one inside the bond data."""
    info = data.get("policy")
    if not info or not info["changes"]:
        return ""

    def bp(value):
        return "–" if value is None or value != value else f"{value:+.0f}"

    rows, later = [], []
    for change in reversed(info["changes"]):
        move = info["moves"].get(change["obs_date"], {})
        rate = (f'{change["opr_pct"]:.2f}' if change["opr_pct"] is not None
                else f'{change["sdfr_pct"]:.2f}–{change["slfr_pct"]:.2f}')
        rows.append(f'<tr><td style="white-space:nowrap">{html.escape(change["obs_date"])}</td>'
                    f'<td style="white-space:nowrap">{rate}</td><td>{change["change_bp"]:+.0f}</td>'
                    f'<td>{bp(move.get("trades_day_bp"))}</td><td>{bp(move.get("screen_day_bp"))}</td></tr>')
        after = move.get("trades_after_bp")
        if after is not None and after == after:
            later.append(f'{bp(after)}bp after {html.escape(change["obs_date"])}')
    first = data["coverage"]["first"]
    week = (f' Over the following week trades moved a further {"; ".join(later)}.'
            if later else "")
    return (f'<h2>Central Bank policy rate — its changes</h2>'
            f'<p class="tier">The rate every other rate is priced off. Each row is a day '
            f'it changed; a review that held it leaves no trace in the published series.</p>'
            f'<div class="card"><table><thead><tr><th>date</th>'
            f'<th title="the OPR, or the corridor before the OPR began">rate %</th>'
            f'<th>chg</th><th title="median bond, the day before to the day, bp">trades</th>'
            f'<th title="the same on the PDMO quote sheet">screen</th>'
            f'</tr></thead><tbody>{"".join(rows)}</tbody></table></div>'
            f'<p class="foot">chg is the change in the rate, bp · trades and screen are the '
            f'median bond\'s change in yield on the day, bp, from the bond data, which '
            f'starts {html.escape(first)}.{week} On each change in it, trades moved on the '
            f'day while the quote sheet only moved the next. Too few changes to call that '
            f'a pattern; the table grows with them. Source: the Central Bank\'s Economic '
            f'Data Library, read nightly.</p>')


def _dealing_note(data) -> str:
    """What the `deal` column is and how far it has been from the truth."""
    deals = data.get("dealing")
    if not deals:
        return ""
    measured = ""
    if deals.get("band50_bp") is not None:
        measured = (f' Tested on every trade in this history, half of the next '
                    f'day\'s trades landed within {deals["band50_bp"]:.0f}bp of it '
                    f'and four in five within {deals["band80_bp"]:.0f}bp.')
        if deals.get("screen_band50_bp") is not None:
            measured += (f' For the screen quote that first figure is '
                         f'{deals["screen_band50_bp"]:.0f}bp.')
    stale = ("" if deals["fresh"] else
             f' The trade file for {data["obs_date"]} is not in yet, so today\'s '
             f'figures rest on trades to {deals["trades_through"]}.')
    return (f'<p class="foot"><b>deal</b> is the yield this bond is expected to '
            f'actually trade at next — the level to judge a price against, where '
            f'<b>quote</b> is only the dealers\' indicative midpoint. It is the '
            f'quote moved by how the bond\'s own last trade printed against its '
            f'screen (fading over a few days) and by how the market\'s trades '
            f'have, which has been {deals["market_gap_bp"]:+.0f}bp over the last '
            f'{deals["market_window"]} trading days with trades.{measured}{stale} '
            f'It is where the day\'s trades should average, not a price anyone '
            f'must show, and not a view on where yields go next.</p>')


def _waiting_note(waiting) -> str:
    """One line naming tradeable bonds that cannot be scored yet."""
    if not waiting:
        return ""
    items = ", ".join(
        f'<b>{html.escape(row["label"])}</b> ({row["days"]} quote days, '
        f'Rs {row["facts"]["turnover_lkr"] / 1e9:.0f}bn traded)' for row in waiting)
    return (f'<p class="foot">Trading, but not scored yet — a z-score needs about '
            f'30 days of history and these have less: {items}. They are on the '
            f'chart and in the curve; they simply have no norm to be measured '
            f'against so far.</p>')


def _switch_rows(switches, spreads, reversion=None) -> str:
    out = []
    reversion = reversion or {}
    for row in switches:
        if row["zscore"] >= 0:
            buy, sell = row["label_a"] or row["isin_a"], row["label_b"] or row["isin_b"]
            buy_isin, sell_isin = row["isin_a"], row["isin_b"]
        else:
            buy, sell = row["label_b"] or row["isin_b"], row["label_a"] or row["isin_a"]
            buy_isin, sell_isin = row["isin_b"], row["isin_a"]
        cost = sum(spreads.get(i, 0.0) for i in (buy_isin, sell_isin)) / 2.0
        capture = _expected_capture(row["zscore"], reversion)
        if capture is None:
            shown, clears, verdict = "–", False, "not measured yet"
        else:
            shown = f"{capture:.1f}"
            clears = capture > cost
            verdict = "clears costs" if clears else ("below costs" if capture
                                                     else "weak signal")
        colour = "var(--good)" if clears else "var(--warning)"
        out.append(
            f'<tr><td>{html.escape(buy)}</td><td>{html.escape(sell)}</td>'
            f'<td>{abs(row["dislocation_bp"]):.1f}</td><td>{row["zscore"]:+.1f}</td>'
            f'<td>{cost:.0f}</td><td>{shown}</td>'
            f'<td><span class="badge"><i style="background:{colour}"></i>{verdict}</span></td></tr>')
    return "".join(out)


def render(data, fragment: bool = False) -> str:
    """The page. `fragment` omits the document wrapper for hosts that supply
    their own <html>/<head>/<body> (an Artifact publish does)."""
    fit, coverage = data["fit"], data["coverage"]
    checked = data["last_checked"]
    # The newest curve day normally has no trades yet — the trade file lands
    # the morning after the quote sheet — so the last real reading is shown
    # with its own date. Past STALE_CHECK_DAYS that is a fault, not a lag,
    # and the tile says so rather than showing a number as if it were today's.
    if fit["trade_bias_bp"] is not None:
        bias_value = f'{fit["trade_bias_bp"]:+.0f}<span style="font-size:15px">bp</span>'
        bias_note = f'{fit["n_trades"]} trades held out'
    elif checked:
        bias_value = f'{checked["bias_bp"]:+.0f}<span style="font-size:15px">bp</span>'
        bias_note = (f'{checked["n_trades"]} trades on {checked["obs_date"]}'
                     f' · {checked["days_old"]}d ago')
        if checked["stale"]:
            bias_note = (f'<b class="hot">{checked["days_old"]} days stale</b> · '
                         f'last checked {checked["obs_date"]}')
    else:
        bias_value, bias_note = "–", "no trades recorded yet"
    core = data.get("core", [])
    core_turnover = sum(data["liquidity"].get(row["isin"], {}).get("turnover_lkr", 0)
                        for row in core) / 1e9
    funding, gap = data.get("funding"), data.get("gap")
    fund_value = (f'{funding["rate_pct"]:.2f}<span style="font-size:15px">%</span>'
                  if funding else "–")
    fund_note = (f'{funding["bill_pct"]:.2f}% 12m bill + {funding["spread_bp"]:.0f}bp'
                 if funding else "no recent bill print")
    deals = data.get("dealing")
    if deals:
        # The short window is the one that predicts the next trade; the
        # 20-day figure stays beside it as the slower-moving background.
        gap_value = f'{deals["market_gap_bp"]:+.0f}<span style="font-size:15px">bp</span>'
        gap_note = (f'trades vs quote mid, last {deals["market_window"]} trading days'
                    + (f' · {gap["gap_bp"]:+.0f} over {gap["window_days"]}d' if gap else ""))
    elif gap:
        gap_value = f'{gap["gap_bp"]:+.0f}<span style="font-size:15px">bp</span>'
        gap_note = f'trades vs quote mid, last {gap["window_days"]}d'
    else:
        gap_value, gap_note = "–", "too few trades to measure"
    rates = (data.get("policy") or {}).get("rates")
    policy_tile = []
    if rates and rates["opr_pct"] is not None:
        change = rates["last_change"]
        policy_tile = [("policy rate", f'{rates["opr_pct"]:.2f}<span style="font-size:15px">%</span>',
                        "OPR" + (f' · {change["change_bp"]:+.0f}bp on {change["obs_date"]}'
                                 if change else ""))]
    tiles = policy_tile + [
        ("core book", f'{len(core)}',
         f'benchmarks trading · Rs {core_turnover:.0f}bn in {liquidity.WINDOW_DAYS} days'),
        ("funding", fund_value, fund_note),
        ("dealing gap", gap_value, gap_note),
        ("fit error", f'{fit["rmse_bp"]:.1f}<span style="font-size:15px">bp</span>',
         f'weighted RMSE over {fit["n_quotes"]} bonds'),
        ("vs executed trades", bias_value, bias_note),
        ("history", f'{coverage["days"]}', f'days from {coverage["first"]}'),
    ]
    tile_html = "".join(
        f'<div class="card tile"><div class="label">{label}</div>'
        f'<div class="value">{value}</div><div class="note">{note}</div></div>'
        for label, value, note in tiles)

    hidden = (f'<p class="foot"><b>The wider market.</b> {data["hidden"]} further '
              f'quoted bond(s) are fitted into the curve but not listed: quoted '
              f'wider than {MAX_TRADEABLE_SPREAD_BP:.0f}bp, or traded on fewer than '
              f'{liquidity.MIN_DAYS_TRADED} of the last {liquidity.WINDOW_DAYS} days. '
              f'They stay in the fit because the curve needs the whole cross-section '
              f'to have a shape, but ranking on z-score alone surfaces exactly these '
              f'— an illiquid bond is quoted from stale marks that jump when '
              f'refreshed, so its score is largest precisely where it is least '
              f'tradeable.</p>' if data["hidden"] else "")

    head = ('<th>series</th><th>gap bp</th><th>z</th><th>b/o</th>'
            '<th title="turnover over the last 60 days">Rs bn</th><th></th>')
    has_trades = any(r["source"] == "trade" for r in data["residuals"])
    trades_through = data.get("trades_through") or data["obs_date"]
    if deals:
        gap_shift = (
            f'over the last {deals["market_window"]} trading days with trades they '
            f'printed {abs(deals["market_gap_bp"]):.0f}bp '
            f'{"above" if deals["market_gap_bp"] > 0 else "below"} the quote mid')
    elif gap:
        gap_shift = (
            f'over the last {gap["window_days"]} days trades printed {abs(gap["gap_bp"]):.0f}bp '
            f'{"above" if gap["gap_bp"] > 0 else "below"} the quote mid')
    else:
        gap_shift = "at the quoted mid, there being too few trades to measure the gap"
    core_table = (
        f'<table><thead><tr><th>series</th>'
        f'<th title="the day\'s indicative mid — a midpoint of the PDMO\'s AVERAGE '
        f'buying and selling prices across dealers, not a level anyone must deal '
        f'on">quote</th>'
        f'<th title="where this bond last actually changed hands, and how long '
        f'ago">traded</th>'
        f'<th title="where this bond is expected to actually trade next: its quote, '
        f'moved by how its own last trade and the market\'s recent trades printed '
        f'against the screen">deal</th>'
        f'<th>gap bp</th><th>z</th><th>b/o</th>'
        f'<th title="entry yield less the cost of funding, bp per year">carry</th>'
        f'<th title="price gain from ageing down the curve, bp per year">roll</th>'
        f'<th title="carry plus rolldown per year of duration — the only one of '
        f'these that is not mostly a bet on duration">per dur</th>'
        f'<th title="turnover over the last {liquidity.WINDOW_DAYS} days">Rs bn</th>'
        f'<th title="days traded in the last {liquidity.WINDOW_DAYS}">days</th>'
        f'<th>auction</th><th title="bids over amount offered">cover</th><th></th>'
        f'</tr></thead><tbody>'
        f'{_core_rows(core, data["spreads"], data["liquidity"], data.get("carry"), data.get("quotes"), deals)}'
        f'</tbody></table>'
        if core else
        f'<p class="empty">No current benchmark cleared the trading floor of '
        f'{liquidity.BENCHMARK_MIN_DAYS} days in the last {liquidity.WINDOW_DAYS} '
        f'today.</p>')
    # Deliberately no promised date. The publication lag is not a fixed rule:
    # through 2026-09-10 a day's trades appeared the same evening, from
    # 2026-09-11 they began arriving the next day or the third, and from
    # 2026-09-21 they have mostly been same-evening again. That first shift
    # is what silently killed the out-of-sample check, so the page states
    # which of the two situations it is actually in rather than a calendar
    # date the PDMO has already moved twice.
    carried = len(data.get("carried_trades", []))
    carried_key = (f'<span><i style="border:2px solid var(--series-2);'
                   f'background:none"></i>last known trade, carried forward '
                   f'({carried} bond(s), {_no_print_reason(data)})</span>'
                   if carried else "")
    if has_trades:
        trade_key = ('<span><i style="background:var(--series-2)"></i>executed '
                     'trades, held out of the fit</span>')
    elif _trade_feed_lag(data) == 0:
        trade_key = (f'<span class="muted-key">the trade file for '
                     f'{data["obs_date"]} has published and none of the bonds '
                     f'on this curve changed hands</span>')
    else:
        trade_key = (f'<span class="muted-key">executed trades for '
                     f'{data["obs_date"]} are not published yet — they arrive a '
                     f'day or so later and the next run picks them up</span>')
    shape_rows = data.get("curve_shape", [])
    first_pair = curve_shape.pair_name(*curve_shape.PAIRS[0])
    shape_first = (data.get("curve_history") or {}).get(first_pair, [("–",)])[0][0]
    shape_legend = "".join(
        f'<span><i class="line-key" style="background:var(--series-{slot})"></i>'
        f'{row["pair"]}</span>' for slot, row in enumerate(shape_rows, start=1))
    window, signal_z = zscore.WINDOW_DAYS, curve_shape.SIGNAL_Z
    horizon = curve_shape.REVERSION_HORIZON_DAYS
    body = f"""<div id="tip"></div>
<div class="wrap">
  <h1>LKR government bond relative value</h1>
  <p class="sub">{data["obs_date"]} · rebuilt automatically each day from
     Sri Lanka PDMO published data</p>

  <div class="tiles">{tile_html}</div>
  {_policy_warning(data)}

  <div class="card">
    {curve_svg(data)}
    <div class="legend">
      <span><i class="line-key" style="background:var(--series-1)"></i>fitted curve</span>
      <span><i style="background:var(--ink-2)"></i>core book (size = weight in the fit)</span>
      <span><i style="background:var(--muted);opacity:.38"></i>the rest of the market, also fitted</span>
      {trade_key}
      {carried_key}
    </div>
  </div>

  {_upcoming_card(data)}

  <h2>Core book — auction benchmarks that are actually trading</h2>
  <p class="tier">Cheapest at the top, richest at the bottom. This is the paper
     the PDMO is issuing now and dealers make real prices in, so it is where a
     decision can be executed in size. Shown in full rather than trimmed to the
     extremes: a benchmark sitting mid-pack is information too.</p>
  <div class="card">{core_table}</div>
  {_dealing_note(data)}
  {_executed_note(data)}
  <p class="foot"><b>carry</b> is the entry yield less the cost of funding and
     <b>roll</b> the price gain from ageing down the curve, both bp per year;
     <b>per dur</b> is the two together per year of duration. Read that column,
     not the other two: across this book carry plus roll correlates +0.995 with
     duration, so ranking on it just ranks by maturity. Per unit of duration the
     ordering reverses, and today the whole book sits within a few bp of the
     same number — the curve is charging about the same for every year of risk
     on it. Carry is quoted at a realistic entry rather than the screen:
     {gap_shift}. That shift is the same for every bond — the market's part of
     the <b>deal</b> column, not each bond's own — so it moves the level of
     carry and not the ordering.</p>
  <p class="foot"><b>Rs bn</b> and <b>days</b> are turnover and days traded over
     the {liquidity.WINDOW_DAYS} days to {trades_through}, the last day whose trade
     file has published — the quote columns run to {data["obs_date"]}, because the
     two feeds publish on different clocks · <b>auction</b> is days since this bond
     was last sold, <span class="hot">highlighted</span> inside the
     {liquidity.POST_AUCTION_DAYS}-day window in which freshly auctioned paper
     has sat about 5bp cheap to its own norm on the screen (1.5 to 3bp on
     executed trades, and not distinguishable from nothing) · <b>cover</b> is bids over the
     amount offered at that auction, so how much demand the last supply met.</p>
  {_waiting_note(data.get("waiting", []))}

  <h2>Also trading — liquid, but not on the run</h2>
  <div class="cols">
    <div>
      <h2>Cheap — yields above its own norm</h2>
      <div class="card"><table><thead><tr>{head}</tr></thead>
        <tbody>{_signal_rows(data.get("others", data["signals"]), data["spreads"],
                             cheap=True, facts=data["liquidity"])}</tbody></table></div>
    </div>
    <div>
      <h2>Rich — yields below its own norm</h2>
      <div class="card"><table><thead><tr>{head}</tr></thead>
        <tbody>{_signal_rows(data.get("others", data["signals"]), data["spreads"],
                             cheap=False, facts=data["liquidity"])}</tbody></table></div>
    </div>
  </div>
  {hidden}

  <h2>Switch candidates — both legs in the core book</h2>
  <div class="card"><table><thead><tr>
    <th>buy</th><th>sell</th><th>gap bp</th><th>z</th><th>cost bp</th>
    <th>expected bp</th><th>verdict</th></tr></thead>
    <tbody>{_switch_rows(data["switches"], data["spreads"], data.get("reversion"))}</tbody></table></div>
  <p class="foot"><b>gap</b> is distance from the pair's own recent norm ·
     <b>z</b> is that in its own standard deviations · <b>cost</b> is half the
     bid-offer on each leg · <b>expected</b> is what a signal this size has
     historically recovered within ten days. Most candidates do not clear their
     own costs as a standalone round trip — the honest use is choosing between
     trades you were doing anyway.</p>

  <h2>Curve shape — how steep, against its own history</h2>
  <p class="tier">The yield at each maturity less the yield at 2 years — the
     same idea as "2s10s", the usual one-number summary of how much more the
     market asks to lend for longer. Rising lines mean the curve is steepening.
     Each point is the fitted curve plus what the bonds near that maturity are
     actually quoting, so a kink the curve cannot bend to follow still shows.</p>
  <div class="card">
    {shape_svg(data)}
    <div class="legend">{shape_legend}</div>
  </div>
  <div class="card" style="margin-top:10px"><table><thead><tr>
    <th>pair</th><th>today bp</th><th title="its own {window}-day average, excluding today">norm</th>
    <th>z</th><th>20d change</th><th>range since {shape_first}</th>
    <th title="half the bid-offer near each point, summed">cost bp</th>
    <th title="how far a spread {signal_z:g} sd from its norm has come back over the next {horizon} trading days, on this history">expected bp</th>
    <th>verdict</th></tr></thead>
    <tbody>{_shape_rows(data.get("curve_shape", []))}</tbody></table></div>
  <p class="foot"><b>Context, not a signal.</b> Tested as a trade — enter the
     day after a spread sits {signal_z:g} sd from its own norm — only 2s5s came
     back clearly more than chance would give, and by less than crossing the
     bid-offer on both legs costs. Read it as where the curve's steepness
     sits against its own recent range, for decisions made on other grounds.
     <code>python -m signals.validate</code> reprints the test as history grows.</p>

  {_bill_card(data)}

  {_policy_card(data)}

  <p class="foot">A bond's raw distance from the curve is not a signal: some
     bonds sit permanently cheap. Each is scored against <b>its own</b> trailing
     60-day window, which excludes the day being scored. Measured over this
     sample the residuals mean-revert with a half-life near 6 days; run
     <code>python -m signals.validate</code> for the current numbers. One
     9-month sample in one regime — evidence the mechanism works, not a
     forecast of what it pays.</p>
</div>"""

    title = "LKR Bond Relative Value"
    if fragment:
        return (f"<title>{title}</title>\n<style>{STYLE}</style>\n"
                f"{body}\n<script>{SCRIPT}</script>")
    return (f"<!doctype html>\n<html lang=\"en\"><head><meta charset=\"utf-8\">\n"
            f"<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">\n"
            f"<title>{title} — {data['obs_date']}</title>\n"
            f"<style>{STYLE}</style></head><body>\n{body}\n"
            f"<script>{SCRIPT}</script>\n</body></html>")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default=str(OUTPUT), help="where to write the page")
    parser.add_argument("--fragment", action="store_true",
                        help="omit the <html>/<head>/<body> wrapper, for hosts "
                             "that supply their own document shell")
    args = parser.parse_args()

    data = gather(db.connect())
    if data is None:
        raise SystemExit("no fitted curves yet — run: python -m curves.fit")
    path = Path(args.out)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render(data, fragment=args.fragment), encoding="utf-8")
    print(f"dashboard written to {path} ({path.stat().st_size // 1024}kB, "
          f"{data['obs_date']})")


if __name__ == "__main__":
    main()
