"""Show today's relative-value signals.

    python -m signals.report                    # latest day
    python -m signals.report --date 2026-08-28 --top 8

The report leads with the CORE book — current auction benchmarks that are
genuinely trading, which is the paper a decision can be executed in. Bonds
that trade but are not on the run follow; the rest of the market is fitted
into the curve (it needs the whole cross-section to have a shape) but is
not listed, because a dislocation you cannot deal on is not an opportunity.

That ordering exists because ranking on z-score alone selects for the
opposite: an illiquid bond is quoted from stale marks that jump when
refreshed, so its residual moves in steps and its z-score is large, while a
liquid benchmark is quoted continuously and barely moves.

Every line puts the opportunity next to what it costs to take. The gap is
how far a bond (or a pair) sits from its own recent norm; the cost is what
crossing the bid-offer would take out of it. Over this sample a |z| above 2
reverted about 7bp in ten days and above 3 about 13bp, while the median
bond's bid-offer is 16bp — so most signals do NOT clear their own costs as
a standalone trade, and the table says so rather than leaving it implied.
"""

import argparse

from curves import fit as curve_fit
from curves import uncertainty
from pipeline import db
from signals import (auctions, bills, carry, curve_shape, dealing, execution, executed,
                     liquidity, policy, zscore)

# How far a pair spread has actually come back over the following 10 days,
# per z threshold. NOT a constant: `signals.run` measures it from the stored
# signals on every rebuild (see `measure_reversion`) and this reads what it
# stored. The previous version was a pasted-in pair of numbers taken on a
# 45-bond curve, still being printed after the curve grew to 53, understating
# the capture by about 1bp at |z|>2 and 1.7bp at |z|>3 — enough to flip a
# "below costs" verdict on a marginal candidate.
REVERSION_THRESHOLDS = (3.0, 2.0)          # checked high to low

# A quote wider than this is not a price you can deal on, so a "signal" in
# it is not an opportunity. The widest quotes in this data run to several
# hundred basis points and would otherwise top the cheap list every day.
MAX_TRADEABLE_SPREAD_BP = 50.0


def reversion_table(conn) -> dict:
    """{z threshold: measured 10-day capture, bp}, from the last rebuild.

    Empty until `python -m signals.run` has measured it, in which case the
    report says the capture is unmeasured rather than quietly calling every
    candidate weak.
    """
    stats = db.signal_stats(conn)
    table = {}
    for threshold in REVERSION_THRESHOLDS:
        row = stats.get(f"switch_reversion_10d_z{threshold:g}")
        if row:
            table[threshold] = row["value"]
    return table


def _expected_capture(zscore: float, table: dict) -> float | None:
    """What a signal this size has historically returned, or None if unknown."""
    if not table:
        return None
    magnitude = abs(zscore)
    for threshold in sorted(table, reverse=True):
        if magnitude >= threshold:
            return table[threshold]
    return 0.0


def entry_gap(deals: dict | None, gap: dict | None) -> float:
    """The shift from screen to a realistic entry yield, for carry.

    The market's part of the dealing forecast, and deliberately NOT each
    bond's own: carry is compared across the book per year of duration,
    where the whole book sits within a few bp, and a bond-specific
    adjustment with a 12bp error would reorder that column with noise.
    """
    if deals:
        return deals["market_gap_bp"]
    return gap["gap_bp"] if gap else 0.0


def describe_dealing(deals: dict, obs_date: str) -> str:
    """One line for the report header: the market's part of the forecast."""
    size = deals["market_gap_bp"]
    days = deals["market_window"]
    line = (f"expect trades {abs(size):.0f}bp "
            f"{'above' if size > 0 else 'below'} the quote mid "
            f"(last {days} trading day{'s' if days != 1 else ''} of trades, "
            f"to {deals['trades_through']})")
    if deals["band50_bp"] is not None:
        line += (f"; half of next-day trades have landed within "
                 f"{deals['band50_bp']:.0f}bp of the deal column, "
                 f"four in five within {deals['band80_bp']:.0f}bp")
    if not deals["fresh"]:
        line += f"\n  (the trade file for {obs_date} is not in yet, so this is a day staler)"
    return line


NOISE_MULTIPLE = 2.0      # standard errors inside which a residual is curve noise
NOISE_TENORS = (1, 2, 5, 10, 15)


def residual_text(residual_bp: float, se_bp: float | None) -> str:
    """A residual, with `~` when it sits inside the curve's own uncertainty.

    The curve is estimated from about 50 quotes, so it is itself a few
    basis points uncertain, more at the ends than in the middle
    (`curves/uncertainty.py`). A bond 1bp from a curve that is unsure to
    within 3bp at that maturity is not rich or cheap to it by anything the
    fit can measure, and the mark says so rather than leaving the number to
    look meaningful.
    """
    inside = se_bp is not None and abs(residual_bp) < NOISE_MULTIPLE * se_bp
    return f"{residual_bp:+.1f}" + ("~" if inside else " ")


def curve_noise_line(conn, obs_date: str) -> str | None:
    """One line: the curve's own standard error at a few maturities."""
    fit = conn.execute("SELECT lambda_years FROM curve_fits WHERE obs_date = ?",
                       (obs_date,)).fetchone()
    rows = conn.execute(
        """SELECT tau_years, residual_bp, weight FROM curve_residuals
            WHERE obs_date = ? AND source = 'quote' AND weight IS NOT NULL""",
        (obs_date,)).fetchall()
    if not fit or not rows:
        return None
    cov = uncertainty.covariance([r["tau_years"] for r in rows],
                                 [r["residual_bp"] for r in rows],
                                 [r["weight"] for r in rows], fit["lambda_years"])
    if cov is None:
        return None
    errors = uncertainty.standard_error_bp(NOISE_TENORS, cov, fit["lambda_years"])
    return ("curve's own uncertainty (1 s.e.): " + ", ".join(
        f"{error:.1f}bp at {tenor}y" for tenor, error in zip(NOISE_TENORS, errors)))


def latest_date(conn) -> str | None:
    row = conn.execute("SELECT MAX(obs_date) AS d FROM bond_signals").fetchone()
    return row["d"] if row else None


def spreads_on(conn, obs_date: str) -> dict:
    """Each bond's bid-offer that day, in bp — the cost of touching it."""
    return {row["isin"]: (row["bid_yield"] - row["offer_yield"]) * 100.0
            for row in conn.execute(
                """SELECT isin, bid_yield, offer_yield FROM observations
                    WHERE obs_date = ? AND source = 'pdmo_daily'
                      AND bid_yield IS NOT NULL AND offer_yield IS NOT NULL""",
                (obs_date,))}


def show(conn, obs_date: str, top: int) -> None:
    fit = conn.execute("SELECT * FROM curve_fits WHERE obs_date = ?", (obs_date,)).fetchone()
    print(f"\nLKR government bond relative value — {obs_date}")
    if fit:
        line = (f"curve: {fit['n_quotes']} bonds, fit RMSE {fit['rmse_bp']:.1f}bp, "
                f"lambda {fit['lambda_years']:.2f}y")
        if fit["n_trades"]:
            line += (f"; vs {fit['n_trades']} trades bias {fit['trade_bias_bp']:+.1f}bp")
        print(line)
        noise = curve_noise_line(conn, obs_date)
        if noise:
            print(noise)

    check = curve_fit.trade_check_age(conn, obs_date)
    if check:
        line = (f"vs executed trades: {check['bias_bp']:+.1f}bp bias over "
                f"{check['n_trades']} trades on {check['obs_date']}")
        if check["days_old"]:
            line += f" ({check['days_old']}d ago)"
        print(line)
        if check["stale"]:
            print(f"  !! that check is {check['days_old']} days old. The curve is "
                  f"fitted to QUOTES and\n     this is its only test against where "
                  f"bonds actually change hands.")
    else:
        print("vs executed trades: never checked — no day has both a curve and trades")

    gap = execution.gap(conn, obs_date)
    print(f"execution: {execution.describe(gap)}")
    deals = dealing.forecast(conn, obs_date)
    if deals:
        print(f"dealing: {describe_dealing(deals, obs_date)}")
    _policy_rate(conn, obs_date)
    tested = executed.stored(conn)
    for label, line in (("rich/cheap", executed.describe_capture(tested)),
                        ("risk", executed.describe_risk(tested))):
        if line:
            print(f"{label}: {line}")
    _upcoming_auctions(conn, obs_date, deals)
    money = carry.funding_rate(conn, obs_date)
    if money:
        print(f"funding: {money['rate_pct']:.2f}% "
              f"= {money['bill_pct']:.2f}% 12m bill + {money['spread_bp']:.0f}bp"
              + (f" (bill as of {money['as_of']})" if money["stale_days"] > 1 else ""))
    _bill_auctions(conn, obs_date)

    spreads = spreads_on(conn, obs_date)
    quotes = {row["isin"]: row["mid_yield"] for row in conn.execute(
        """SELECT isin, mid_yield FROM observations
            WHERE obs_date = ? AND source = 'pdmo_daily'
              AND mid_yield IS NOT NULL""", (obs_date,))}
    facts = liquidity.profile(conn, obs_date)
    curve_se = uncertainty.on(conn, obs_date)
    # Trading figures run to the last day whose trade file has published; the
    # quote columns run to obs_date. Naming both stops a reader assuming one.
    trades_through = liquidity.last_complete_trade_day(conn, obs_date) or obs_date
    # Carry is quoted at a realistic entry, not the screen mid. The shift is
    # the same for every bond, so it moves the level and not the ranking.
    money_facts = carry.profile(conn, obs_date, entry_gap_bp=entry_gap(deals, gap))
    tradeable = {isin for isin, spread in spreads.items()
                 if spread <= MAX_TRADEABLE_SPREAD_BP
                 and liquidity.is_tradeable(facts.get(isin))}
    all_rows = conn.execute(
        """SELECT s.*, b.series_label, b.maturity_date
             FROM bond_signals s JOIN bonds b USING(isin)
            WHERE s.obs_date = ? ORDER BY s.zscore DESC""", (obs_date,)).fetchall()
    rows = [row for row in all_rows if row["isin"] in tradeable]
    hidden = len(all_rows) - len(rows)
    if not rows:
        print("no signals for this date (a bond needs ~30 days of history first)")
        return

    def bond_table(title, subset, show_auction=False):
        """One tier's rows, cheapest first. Empty subsets print nothing."""
        if not subset:
            return
        print(f"\n{title}")
        header = (f"  {'series':<18}{'quote':>8}{'traded':>10}{'deal':>7}{'resid':>8}"
                  f"{'gap':>8}{'z':>7}{'b/o':>6}")
        if show_auction:                      # the core book carries more
            header += f"{'carry':>7}{'roll':>6}{'per dur':>9}"
        header += f"{'Rs bn':>8}{'days':>6}"
        print(header + (f"{'auction':>10}{'cover':>7}" if show_auction else ""))
        for row in subset:
            spread = spreads.get(row["isin"])
            fact = facts.get(row["isin"], {})
            # The quote is an indicative mid; `traded` is where the bond last
            # actually changed hands, with its age, because the two have been
            # 14-46bp apart and only one of them is a price you can get.
            quoted = quotes.get(row["isin"])
            done = fact.get("last_trade_yield")
            age = fact.get("days_since_trade")
            traded = (f"{done:.2f}" + (f"/{age}d" if age else "") if done else "-")
            # `deal` is where the bond is expected to actually trade next:
            # its quote moved by how trades have been printing against the
            # screen. See signals/dealing.py for the test behind it.
            expected = (deals or {}).get("bonds", {}).get(row["isin"])
            deal = f"{expected['expected_yield']:.2f}" if expected else "-"
            line = (f"  {(row['series_label'] or row['isin']):<18}"
                    f"{(f'{quoted:.2f}' if quoted else '-'):>8}{traded:>10}{deal:>7}"
                    f"{residual_text(row['residual_bp'], curve_se.get(row['isin'])):>8}"
                    f"{row['dislocation_bp']:>+8.1f}{row['zscore']:>7.1f}"
                    f"{(f'{spread:.0f}' if spread else '-'):>6}")
            if show_auction:
                held = money_facts.get(row["isin"])
                line += ((f"{held['carry_bp']:>7.0f}{held['roll_bp']:>+6.0f}"
                          f"{held['per_duration_bp']:>9.0f}") if held
                         else f"{'-':>7}{'-':>6}{'-':>9}")
            line += (f"{fact.get('turnover_lkr', 0) / 1e9:>8.1f}"
                     f"{fact.get('days_traded', 0):>6}")
            if show_auction:
                since = fact.get("days_since_auction")
                marker = (f"{since}d" + ("*" if fact.get("post_auction") else "")
                          if since is not None else "-")
                cover = f"{fact['bid_to_cover']:.1f}x" if fact.get("bid_to_cover") else "-"
                line += f"{marker:>10}{cover:>7}"
            print(line)

    def both_ends(subset, count):
        """The cheap and the rich end of a tier, never the same bond twice.

        Split on the SIGN of the z-score rather than by slicing `count` rows
        off each end. A z-score is the gap divided by a positive standard
        deviation, so its sign is the direction: every bond lands under the
        heading that is true of it, and a tier with fewer than 2*count bonds
        can no longer appear in both lists, as end-slicing made it.
        """
        cheap = [row for row in subset if row["zscore"] >= 0]
        rich = [row for row in subset if row["zscore"] < 0]
        bond_table("cheap to their own norm", cheap[:count])
        bond_table("rich to their own norm", list(reversed(rich[-count:])))

    core = [row for row in rows if liquidity.is_core(facts.get(row["isin"]))]
    other = [row for row in rows if not liquidity.is_core(facts.get(row["isin"]))]

    # The core book is printed in FULL, however long, rather than trimmed to
    # the cheap and rich ends. It is only ever a handful of bonds, it is the
    # book a decision is actually executed in, and where a benchmark sits in
    # the middle of the pack is itself information.
    print(f"\n=== CORE BOOK — {len(core)} auction benchmark(s), actually trading ===")
    if core:
        bond_table("cheapest at the top, richest at the bottom", core, show_auction=True)
    else:
        print("  none today: no current benchmark cleared the trading floor of "
              f"{liquidity.BENCHMARK_MIN_DAYS} days in the last {liquidity.WINDOW_DAYS}")
    if any(facts.get(row["isin"], {}).get("post_auction") for row in core):
        print("\n  * still inside the post-auction window: on the screen, freshly "
              "auctioned\n    bonds have sat about 5bp cheap to their own norm for "
              "a fortnight; on\n    executed trades it has been 1.5-3bp and not "
              "distinguishable from nothing.")
    _building(conn, obs_date, facts)

    if other:
        print(f"\n=== ALSO TRADING — {len(other)} liquid, but not on the run ===")
        both_ends(other, max(top - 2, 3))

    # Switches are restricted to two core legs. A pair is only a trade if you
    # can deal in BOTH sides, and the core book is where that is true.
    reversion = reversion_table(conn)
    switches = [row for row in conn.execute(
        """SELECT s.*, ba.series_label AS label_a, bb.series_label AS label_b
             FROM switch_signals s
             JOIN bonds ba ON ba.isin = s.isin_a
             JOIN bonds bb ON bb.isin = s.isin_b
            WHERE s.obs_date = ? ORDER BY ABS(s.zscore) DESC""", (obs_date,))
        if {row["isin_a"], row["isin_b"]} <= {r["isin"] for r in core}][:top]
    if switches:
        print("\nSWITCH CANDIDATES — both legs in the core book; buy the cheap, "
              "sell the rich")
        print(f"  {'buy':<20}{'sell':<20}{'gap':>8}{'z':>7}{'cost':>7}{'exp':>7}  verdict")
        for row in switches:
            # Positive z: A is cheap versus B. Negative: the other way round.
            if row["zscore"] >= 0:
                buy, sell = (row["label_a"] or row["isin_a"]), (row["label_b"] or row["isin_b"])
                buy_isin, sell_isin = row["isin_a"], row["isin_b"]
            else:
                buy, sell = (row["label_b"] or row["isin_b"]), (row["label_a"] or row["isin_a"])
                buy_isin, sell_isin = row["isin_b"], row["isin_a"]
            # Crossing the spread on both legs costs roughly half of each.
            cost = sum(spreads.get(i, 0.0) for i in (buy_isin, sell_isin)) / 2.0
            capture = _expected_capture(row["zscore"], reversion)
            if capture is None:
                shown, verdict = "-", "not measured yet"
            else:
                shown = f"{capture:.1f}"
                verdict = ("clears costs" if capture > cost
                           else "below costs" if capture else "weak signal")
            print(f"  {buy:<20}{sell:<20}{abs(row['dislocation_bp']):>8.1f}"
                  f"{row['zscore']:>7.1f}{cost:>7.0f}{shown:>7}  {verdict}")

    _curve_shape(conn, obs_date)

    print("\nquote = the day's indicative mid, which is a midpoint of the PDMO's "
          "AVERAGE\nbuying and selling prices across dealers — not a level anyone "
          "must deal on\ntraded = where it last actually changed hands, and how "
          "long ago\ndeal = where it is expected to trade next: its quote, moved "
          "by its own last\ntrade against the screen (fading over a few days) and "
          "by the market's"
          "\nresid = distance from the fitted curve, bp (positive = cheap); ~ = inside "
          "two\nstandard errors of the curve's own fit at that maturity, so the curve "
          "cannot tell\nit from zero | gap = "
          "from its OWN\nrecent norm | z = that in its own standard deviations | "
          "cost = half the bid-offer\non each leg | exp = historical 10-day "
          "reversion at this z\ncarry = entry yield less funding, bp p.a. | roll = "
          "price gain from ageing down\nthe curve | per dur = the two together per "
          "year of duration, which is the only\none of them that is not mostly a "
          f"bet on duration\nRs bn / days = turnover and days traded over the "
          f"{liquidity.WINDOW_DAYS} days to {trades_through} — the last day\nwhose "
          f"trade file has published. The quote columns run to {obs_date}; the two "
          f"feeds\npublish on different clocks.\nauction = days since it was last "
          f"sold | * = inside the "
          f"{liquidity.POST_AUCTION_DAYS}-day post-auction window")
    if hidden:
        print(f"{hidden} scored bond(s) not shown: quoted wider than "
              f"{MAX_TRADEABLE_SPREAD_BP:.0f}bp, or traded on fewer than "
              f"{liquidity.MIN_DAYS_TRADED} of the last {liquidity.WINDOW_DAYS} days.\n"
              "They stay IN the curve — it needs the whole cross-section to have a\n"
              "shape — but a dislocation you cannot deal on is not an opportunity.")


def _upcoming_auctions(conn, obs_date, deals) -> None:
    """Announced auctions still to come, with each bond's dealing level."""
    coming = auctions.upcoming(conn, obs_date)
    if not coming:
        return
    levels = (deals or {}).get("bonds", {})
    print("\nUPCOMING AUCTION — bid through a primary dealer")
    for row in coming:
        level = levels.get(row["isin"], {}).get("expected_yield")
        print(f"  {row['auction_date']}  {(row['series_label'] or row['isin']):<14}"
              + (f"Rs {row['offered_lkr'] / 1e9:>5.0f}bn offered" if row["offered_lkr"]
                 else f"{'amount not stated':>18}")
              + (f"   deal level now {level:.2f}" if level else ""))
    pricing = auctions.describe_pricing(auctions.stored(conn))
    if pricing:
        print(f"  {pricing}")


def _policy_rate(conn, obs_date) -> None:
    """The Central Bank's rate, and a warning on the days the screen has not
    caught up with a change to it."""
    rates = policy.current(conn, obs_date)
    if not rates:
        return
    print(f"policy: {policy.describe_current(rates, bills.latest(conn, obs_date, sold=True))}")
    change = policy.recent_change(conn, obs_date)
    if change:
        print(f"  !! {policy.describe_recent(change, policy.events(conn), obs_date)}")


def _bill_auctions(conn, obs_date) -> None:
    """The week's bill auction: short rates, and what the PDMO refused."""
    result = bills.latest(conn, obs_date)
    if not result:
        return
    last_sold = bills.latest(conn, obs_date, sold=True) if result["rejected"] else None
    print(f"bills: {bills.describe_latest(result, last_sold)}")
    coming = bills.upcoming(conn, obs_date)
    if coming:
        amounts = ", ".join(f"{bill['name']} {bill['offered_lkr'] / 1e9:.0f}"
                            for bill in coming["bills"] if bill["offered_lkr"])
        print(f"  next: {coming['auction_date']}, Rs {coming['offered_lkr'] / 1e9:.0f}bn "
              f"offered ({amounts})")
    test = bills.describe_test(bills.stored(conn))
    if test:
        print(f"  tested: {test}")


def _curve_shape(conn, obs_date) -> None:
    """How steep the curve is against its own history. Context, not a trade:
    the verdict column says what trading it would have paid, measured."""
    rows = curve_shape.on(conn, obs_date)
    if not rows:
        return
    first = conn.execute("SELECT MIN(obs_date) AS d FROM curve_spreads").fetchone()["d"]
    print("\nCURVE SHAPE — yield at the long point less the 2-year, bp "
          "(+ = upward sloping)")
    print(f"  {'pair':<7}{'today':>7}{'norm':>7}{'z':>6}{'20d':>6}"
          f"{'range since ' + first:>26}{'cost':>6}{'exp':>6}  verdict")
    for row in rows:
        norm = f"{row['mean_bp']:.0f}" if row["mean_bp"] is not None else "-"
        z = f"{row['zscore']:+.1f}" if row["zscore"] is not None else "-"
        moved = (f"{row['change_20d_bp']:+.0f}" if row["change_20d_bp"] is not None
                 else "-")
        cost = f"{row['cost_bp']:.0f}" if row["cost_bp"] is not None else "-"
        shown = (f"{row['reversion_bp']:.1f}" if row["reversion_bp"] is not None
                 else "-")
        verdict = curve_shape.verdict(row)[1]
        print(f"  {row['pair']:<7}{row['spread_bp']:>7.0f}{norm:>7}{z:>6}{moved:>6}"
              f"{row['low_bp']:>19.0f} .. {row['high_bp']:<3.0f}{cost:>6}{shown:>6}"
              f"  {verdict}")
    print(f"  norm = its own {zscore.WINDOW_DAYS}-day average, excluding today | z = "
          f"today against that,\n  + = steeper than usual | cost = half the "
          f"bid-offer near each point, summed |\n  exp = how far a spread "
          f"{curve_shape.SIGNAL_Z:g} sd from its norm has come back over the "
          f"next\n  {curve_shape.REVERSION_HORIZON_DAYS} trading days, measured "
          f"on this history. Context for a decision made\n  on other grounds, "
          f"not a signal: see signals/curve_shape.py")


def _building(conn, obs_date, facts) -> None:
    """Tradeable bonds that have no z-score yet, listed rather than hidden.

    A freshly auctioned benchmark is the most tradeable paper on the screen
    and the least likely to have 30 days of residual history, so silently
    dropping it hides exactly what matters most. Naming it, with the history
    it has so far, is more useful than an empty row.
    """
    scored = {row["isin"] for row in conn.execute(
        "SELECT isin FROM bond_signals WHERE obs_date = ?", (obs_date,))}
    quoted = {row["isin"] for row in conn.execute(
        """SELECT isin FROM observations WHERE obs_date = ? AND source = 'pdmo_daily'
             AND bid_yield IS NOT NULL""", (obs_date,))}
    waiting = [(isin, fact) for isin, fact in facts.items()
               if isin in quoted and isin not in scored and liquidity.is_tradeable(fact)]
    if not waiting:
        return
    labels = {row["isin"]: row["series_label"]
              for row in conn.execute("SELECT isin, series_label FROM bonds")}
    print("\nNOT SCORED YET — tradeable, but short of the 30 days a z-score needs")
    for isin, fact in sorted(waiting, key=lambda kv: -kv[1]["turnover_lkr"]):
        days = conn.execute(
            """SELECT COUNT(*) c FROM curve_residuals
                WHERE isin = ? AND source = 'quote' AND obs_date <= ?""",
            (isin, obs_date)).fetchone()["c"]
        tag = " (benchmark)" if fact["is_benchmark"] else ""
        print(f"  {(labels.get(isin) or isin) + tag:<26}"
              f"{liquidity.describe(fact)}; {days} quote days so far")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", help="which day to show (default: the latest)")
    parser.add_argument("--top", type=int, default=6, help="rows per section")
    args = parser.parse_args()

    conn = db.connect()
    obs_date = args.date or latest_date(conn)
    if not obs_date:
        raise SystemExit("no signals stored — run: python -m signals.run")
    show(conn, obs_date, args.top)


if __name__ == "__main__":
    main()
