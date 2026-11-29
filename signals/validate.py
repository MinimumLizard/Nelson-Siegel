"""Does the signal actually predict anything? Re-run this as history grows.

    python -m signals.validate

Every number below is measured on stored signals, using only information
available on the signal date: the z-score's window ends the day before the
observation it scores, and the outcome is the change in the following days.
It is still a single 9-month sample in one regime, so treat it as evidence
that the mechanism works, not as an estimate of what it will pay.
"""

import argparse

import numpy as np
import pandas as pd

from pipeline import db
from signals import auctions, bills, curve_shape, dealing, execution, executed, policy, zscore

HORIZONS = (5, 10, 20)
BUCKETS = [-np.inf, -3, -2, -1, 1, 2, 3, np.inf]
BUCKET_LABELS = ["z<-3", "-3..-2", "-2..-1", "-1..1", "1..2", "2..3", "z>3"]


def _forward_changes(frame, key, value_column):
    """Add the change in `value_column` over each horizon, per series."""
    out = []
    for _, group in frame.groupby(key):
        group = group.sort_values("obs_date").copy()
        for horizon in HORIZONS:
            group[f"fwd{horizon}"] = group[value_column].shift(-horizon) - group[value_column]
        out.append(group)
    return pd.concat(out)


def _report(frame, title):
    print(f"\n{title}")
    frame = frame.copy()
    frame["bucket"] = pd.cut(frame["zscore"], BUCKETS, labels=BUCKET_LABELS)
    header = "  " + f"{'z bucket':<10}" + "".join(f"{f'{h}d':>10}" for h in HORIZONS) + f"{'n':>8}"
    print(header)
    for label in BUCKET_LABELS:
        subset = frame[frame["bucket"] == label]
        if subset.empty:
            continue
        cells = "".join(f"{subset[f'fwd{h}'].mean():>+10.1f}" for h in HORIZONS)
        print(f"  {label:<10}{cells}{len(subset):>8}")
    print("  (reversion = sign opposite to the bucket: cheap should narrow)")

    for horizon in HORIZONS:
        valid = frame.dropna(subset=[f"fwd{horizon}"])
        if len(valid) > 10:
            correlation = np.corrcoef(valid["zscore"], valid[f"fwd{horizon}"])[0, 1]
            extreme = valid[abs(valid["zscore"]) > 2]
            capture = (-np.sign(extreme["zscore"]) * extreme[f"fwd{horizon}"]).mean()
            hit = ((-np.sign(extreme["zscore"]) * extreme[f"fwd{horizon}"]) > 0).mean()
            print(f"  {horizon:>2}d: corr(z, change) {correlation:+.3f} | "
                  f"|z|>2 captures {capture:+.1f}bp, right direction {hit:.0%} "
                  f"(n={len(extreme)})")


# Calendar-day windows around an auction date. Calendar rather than business
# days because that is how the auction date itself is published.
AUCTION_WINDOWS = [(-10, -6, "10-6 days before"), (-5, -1, "5-1 days before"),
                   (0, 0, "auction day"), (1, 7, "1-7 days after"),
                   (8, 14, "8-14 days after"), (15, 30, "15-30 days after")]


def auction_cycle(conn) -> None:
    """Where in the auction cycle a bond sits cheap to its own norm.

    The textbook expectation is a pre-auction concession: the market cheapens
    the bond going in, to make room for the new supply. Measured here it is
    the other way round, which is why `signals/liquidity.py` marks the days
    AFTER a sale rather than the days before.

    `dislocation_bp` is the bond's residual minus its own trailing mean, so a
    positive average means "cheaper than this bond normally is" — the same
    quantity the reports show in the `gap` column.
    """
    events = pd.read_sql_query(
        "SELECT DISTINCT auction_date, isin FROM auctions WHERE kind = 'auction'", conn)
    signals = pd.read_sql_query(
        "SELECT obs_date, isin, dislocation_bp FROM bond_signals", conn)
    if events.empty or signals.empty:
        return
    events["auction_date"] = pd.to_datetime(events["auction_date"])
    signals["obs_date"] = pd.to_datetime(signals["obs_date"])

    merged = signals.merge(events, on="isin")
    merged["offset"] = (merged["obs_date"] - merged["auction_date"]).dt.days
    print(f"\nAUCTION CYCLE: gap to the bond's own norm (bp), by day relative to "
          f"its auction\n  {len(events)} bond-auctions on "
          f"{events['auction_date'].nunique()} auction dates")
    print(f"  {'window':<20}{'mean gap':>10}{'n':>8}")
    for low, high, label in AUCTION_WINDOWS:
        subset = merged[merged["offset"].between(low, high)]
        if subset.empty:
            continue
        print(f"  {label:<20}{subset['dislocation_bp'].mean():>+10.1f}{len(subset):>8}")
    print("  (positive = cheaper than this bond's own recent norm)")


def dispersion(conn) -> None:
    """The figures the README quotes for WHY a z-score is used at all.

    They live here, not in prose, because every one of them moved when the
    curve gained its long end: the cross-sectional spread fell from 41.6bp to
    about 11bp as the fit improved, and the residual half-life roughly halved.
    A number pasted into a document is a number that will be wrong later, so
    the document should cite this command instead of repeating it.
    """
    residuals = pd.read_sql_query(
        "SELECT obs_date, isin, residual_bp FROM curve_residuals WHERE source='quote'",
        conn)
    if residuals.empty:
        return
    across = residuals.groupby("obs_date").residual_bp.std().mean()
    own = residuals.groupby("isin").residual_bp.std().mean()

    # AR(1) per bond on its own residual series, then averaged. Measured on
    # consecutive ROWS: 93.4% of consecutive rows really are one business day
    # apart, and the rest are two or three. The gaps bias rho slightly DOWN
    # (a two-day move is larger than a one-day move), so the half-life below
    # is if anything a little short. Not worth date-indexing for that.
    coefficients = []
    for _, group in residuals.sort_values("obs_date").groupby("isin"):
        values = group.residual_bp.values
        if len(values) > 40 and values.std() > 0:
            coefficients.append(np.corrcoef(values[:-1], values[1:])[0, 1])
    rho = float(np.mean(coefficients)) if coefficients else float("nan")
    half_life = np.log(0.5) / np.log(rho) if 0 < rho < 1 else float("nan")

    spreads = pd.read_sql_query(
        """SELECT (bid_yield - offer_yield) * 100 AS s FROM observations
            WHERE source='pdmo_daily' AND bid_yield IS NOT NULL
              AND offer_yield IS NOT NULL""", conn)
    fits = pd.read_sql_query("SELECT rmse_bp, n_quotes FROM curve_fits", conn)

    print("\nDISPERSION: why each bond is scored against its OWN history")
    print(f"  residual spread ACROSS bonds, within a day   {across:>6.1f}bp")
    print(f"  a bond's OWN residual, standard deviation    {own:>6.1f}bp")
    print(f"  ratio                                        {across / own:>6.1f}x")
    print(f"  residual AR(1) {rho:.2f}, half-life {half_life:.1f} days "
          f"(over {len(coefficients)} bonds)")
    print(f"  median quoted bid-offer                      {spreads.s.median():>6.0f}bp")
    print(f"  median weighted fit RMSE                     {fits.rmse_bp.median():>6.1f}bp"
          f"  over {fits.n_quotes.median():.0f} bonds")


def execution_gap(conn) -> None:
    """How far executed trades print from the dealers' quote screen.

    Two ways of slicing it. By MONTH the gap swings enormously, which is the
    finding: a single blended number cannot describe a quantity that ran
    +52bp in June and is negative now. By TENOR it looks structured on the
    whole sample, but that structure does not survive out of sample (see
    `signals/execution.py`), which is why nothing here is bucketed by tenor.
    """
    rows = pd.read_sql_query(
        """SELECT q.obs_date, q.tau_years AS tau,
                  (t.observed_yield - q.observed_yield) * 100.0 AS gap_bp
             FROM curve_residuals q
             JOIN curve_residuals t ON t.obs_date = q.obs_date
              AND t.isin = q.isin AND t.source = 'trade'
            WHERE q.source = 'quote'""", conn)
    if rows.empty:
        return
    rows["obs_date"] = pd.to_datetime(rows["obs_date"])
    print(f"\nQUOTE-TO-TRADE GAP: executed yield less the quoted mid, bp"
          f"\n  {len(rows)} bond-days that both quoted and traded"
          f"\n  (positive = trades print cheaper than the screen)")

    print(f"\n  by month{'median':>12}{'iqr':>20}{'n':>8}")
    for month, group in rows.groupby(rows["obs_date"].dt.to_period("M")):
        span = f"{group.gap_bp.quantile(.25):+.0f} to {group.gap_bp.quantile(.75):+.0f}"
        print(f"  {str(month):<8}{group.gap_bp.median():>+12.1f}{span:>20}{len(group):>8}")

    print(f"\n  by tenor (diagnostic only — not used to adjust any bond)")
    print(f"  {'bucket':<8}{'median':>12}{'n':>8}")
    for low, high, label in execution.BUCKETS:
        subset = rows[(rows.tau >= low) & (rows.tau < high)]
        if len(subset):
            print(f"  {label:<8}{subset.gap_bp.median():>+12.1f}{len(subset):>8}")
    print("  the tenor split loses out of sample (10.9bp mean abs error against "
          "9.2bp\n  for the blended past), so the estimate stays blended and the "
          f"window\n  short: {execution.WINDOW_DAYS} days, chosen the same way.")


# Random walks per spread for the chance comparison. 500 puts the reported
# percentage within about 2 points of where a far larger run would.
CHANCE_RUNS = 500


def _shape_test(series, horizon):
    """(corr of z with the next move, mean capture at |z| >= SIGNAL_Z)."""
    z = zscore._rolling_z(series)["zscore"]
    # Entered the day AFTER the signal, so one bad quote is not "reversion".
    forward = series.shift(-(horizon + 1)) - series.shift(-1)
    valid = z.notna() & forward.notna()
    stretched = valid & (z.abs() >= curve_shape.SIGNAL_Z)
    if valid.sum() < 10 or stretched.sum() == 0:
        return float("nan"), float("nan")
    capture = (-np.sign(z[stretched]) * forward[stretched]).mean()
    return float(np.corrcoef(z[valid], forward[valid])[0, 1]), float(capture)


def curve_shape_test(conn) -> None:
    """Do stretched curve spreads come back by more than chance would give?

    The comparison matters more than the raw number. Any series measured
    against its own trailing average shows SOME pull back in a short
    sample, random walks included, because a window that ends where the
    series has wandered off is the window it is then compared with. So each
    spread is set against random walks with the same daily volatility and
    the same day-to-day persistence, and the line says how often chance
    alone did as well. On a year of data that is the honest test.
    """
    frame = pd.read_sql_query(
        "SELECT obs_date, pair, spread_bp, cost_bp FROM curve_spreads", conn)
    if frame.empty:
        return
    frame["obs_date"] = pd.to_datetime(frame["obs_date"])
    wide = frame.pivot(index="obs_date", columns="pair", values="spread_bp")
    order = [curve_shape.pair_name(*pair) for pair in curve_shape.PAIRS
             if curve_shape.pair_name(*pair) in wide]

    print(f"\nCURVE SHAPE: long point less the 2-year, bp — monthly average")
    print("  " + f"{'month':<9}" + "".join(f"{pair:>8}" for pair in order))
    for month, group in wide.groupby(wide.index.to_period("M")):
        print(f"  {str(month):<9}" + "".join(f"{group[pair].mean():>8.0f}" for pair in order))

    rng = np.random.default_rng(0)
    print(f"\n  stretched = {curve_shape.SIGNAL_Z:g} sd from its own "
          f"{zscore.WINDOW_DAYS}-day norm, entered the next day | chance = "
          f"how often a\n  random walk with the same daily moves did at least "
          f"as well ({CHANCE_RUNS} runs)")
    for pair in order:
        series = wide[pair].dropna().reset_index(drop=True)
        moves = series.diff().dropna()
        persistence = moves.autocorr()
        cost = frame.loc[frame["pair"] == pair, "cost_bp"].median()
        lines = []
        for horizon in HORIZONS:
            correlation, capture = _shape_test(series, horizon)
            beaten = 0
            for _ in range(CHANCE_RUNS):
                shocks = rng.normal(0.0, 1.0, len(series))
                steps = np.empty_like(shocks)
                steps[0] = shocks[0]
                for i in range(1, len(shocks)):
                    steps[i] = persistence * steps[i - 1] + shocks[i]
                walk = pd.Series(np.cumsum(steps * moves.std() / steps.std()))
                beaten += _shape_test(walk, horizon)[1] >= capture
            lines.append(f"{horizon:>2}d corr {correlation:+.2f}, comes back "
                         f"{capture:+5.1f}bp, chance {beaten / CHANCE_RUNS:4.0%}")
        print(f"  {pair:<6} " + "\n         ".join(lines)
              + f"\n         cost to trade it, half the bid-offer on each leg: "
                f"{cost:.0f}bp")


def dealing_test(conn) -> None:
    """How close each way of guessing tomorrow's dealing yield has come.

    Walk-forward: every forecast uses only quotes and trades from before
    the trade it is scored against. See `signals/dealing.py`.
    """
    scored = dealing.backtest(conn)
    if scored.empty:
        return
    summary = dealing.summarise(scored)
    fresh = scored[scored["lag"] == 1]
    print(f"\nDEALING LEVEL: tomorrow's executed yield, forecast against outcome"
          f"\n  {len(fresh)} bond-trades from {fresh['obs_date'].min()} to "
          f"{fresh['obs_date'].max()}, bp of yield")
    print(f"  {'forecast':<42}{'mean abs error':>15}{'half within':>13}")
    columns = (("the screen (quote mid)", "screen_error"),
               ("quote + 20-day market gap (old rule)", "old_error"),
               (f"quote + {dealing.MARKET_DAYS}-day market gap", "market_error"),
               ("blend with the bond's own last trade", "error"))
    for label, column in columns:
        size = fresh[column].abs()
        print(f"  {label:<42}{size.mean():>15.1f}{size.median():>13.1f}")
    if 2 in summary:
        print(f"  with the trade file a day behind: blend {summary[2]['mae_bp']:.1f}, "
              f"old rule {summary[2]['old_mae_bp']:.1f}")

    # The same comparison on each half, so a reader can see it is not one
    # stretch of the history carrying the whole result.
    days = sorted(fresh["obs_date"].unique())
    cut = days[len(days) // 2]
    for name, part in (("first half", fresh[fresh["obs_date"] < cut]),
                       ("second half", fresh[fresh["obs_date"] >= cut])):
        print(f"  {name:<12} blend {part['error'].abs().mean():>5.1f}   old rule "
              f"{part['old_error'].abs().mean():>5.1f}   screen "
              f"{part['screen_error'].abs().mean():>5.1f}   (n={len(part)})")

    # How the error grows as a bond's own last trade ages.
    print(f"  by age of the bond's own last trade (trading days):")
    ages = pd.cut(fresh["own_age_days"].fillna(999), [-1, 0, 2, 5, 10_000],
                  labels=["latest day", "1-2 days", "3-5 days", "older or never"])
    for label, part in fresh.groupby(ages, observed=True):
        size = part["error"].abs()
        print(f"    {label:<16} mean {size.mean():>5.1f}   half within "
              f"{size.median():>5.1f}   four in five within {size.quantile(.8):>5.1f}"
              f"   (n={len(part)})")


def screen_lag(conn) -> None:
    """Do the dealers' quotes follow the trades?

    When trades print well away from the screen, the screen tends to move
    towards them over the following days. Split by the size of the gap
    rather than fitted as a line: a straight-line forecast of the quote
    change from the gap did worse than "no change" out of sample, so this
    is shown as a tendency to be aware of and nothing on the page uses it.
    """
    mids, _, gaps = dealing.load_gaps(conn)
    daily = gaps.median(axis=1).where(gaps.notna().sum(axis=1) >= 3)
    recent = daily.rolling(dealing.MARKET_DAYS, min_periods=1).median()
    print(f"\nSCREEN LAG: average change in quote mids after a trade gap, bp")
    print(f"  {'trade gap that day':<22}{'next day':>10}{'5 days':>9}"
          f"{'rose within 5d':>17}{'n':>6}")
    change = {h: (mids.shift(-h) - mids).mean(axis=1) * 100.0 for h in (1, 5)}
    for label, mask in (("+15bp or more", recent >= 15),
                        ("within 15bp", recent.abs() < 15),
                        ("-15bp or less", recent <= -15)):
        mask = mask & change[5].notna()
        if not mask.any():
            print(f"  {label:<22}{'-':>10}{'-':>9}{'-':>17}{0:>6}")
            continue
        print(f"  {label:<22}{change[1][mask].mean():>+10.1f}{change[5][mask].mean():>+9.1f}"
              f"{(change[5][mask] > 0).mean():>17.0%}{int(mask.sum()):>6}")
    print("  (positive gap = trades printing at higher yields than the screen)")


def lead_lag(conn) -> None:
    """Which leads: the screen or the trades? And is either predictable?

    Market-wide daily changes: the median change in quote mids, and the
    median change in executed yields among bonds that traded on both days.
    The screen following yesterday's trades is what makes its own changes
    look predictable; executed yields showing no such pattern is why that
    cannot be traded.
    """
    mids, traded, _ = dealing.load_gaps(conn)
    screen = (mids - mids.shift(1)).mul(100).median(axis=1)
    moved = (traded - traded.shift(1)).mul(100)
    trades = moved.median(axis=1).where(moved.notna().sum(axis=1) >= 3)

    def corr(a, b):
        both = pd.concat([a, b], axis=1).dropna()
        return both.iloc[:, 0].corr(both.iloc[:, 1]), len(both)

    print("\nLEAD-LAG: market-wide daily yield changes, screen against executed")
    print(f"  {'':<34}{'lag 1':>8}{'lag 2':>8}{'lag 3':>8}")
    for label, series in (("screen, against its own past", screen),
                          ("executed, against its own past", trades)):
        print(f"  {label:<34}" + "".join(f"{corr(series, series.shift(lag))[0]:>+8.2f}"
                                         for lag in (1, 2, 3)))
    ahead, n = corr(screen, trades.shift(1))
    behind, _ = corr(trades, screen.shift(1))
    print(f"  screen today against trades yesterday   {ahead:+.2f}   (n {n})")
    print(f"  trades today against screen yesterday   {behind:+.2f}")
    print(f"  (|correlation| above {2 / np.sqrt(max(n, 1)):.2f} is beyond chance)")


def executed_test(conn) -> None:
    """The rich/cheap z-score scored on executed trades, net of the market.
    See signals/executed.py for the construction."""
    frame = executed.backtest(conn)
    if frame.empty:
        return
    print(f"\nRICH/CHEAP ON EXECUTED TRADES: entry at the next trade, exit "
          f"{executed.HORIZON_DAYS}+ trading days later, net of the market"
          f"\n  {len(frame)} scored bond-days with both trades")
    print(f"  {'z at the signal':<16}{'capture':>9}{'median':>9}{'right way':>11}{'n':>7}")
    buckets = pd.cut(frame["zscore"].abs(), [0, 1, 2, 99],
                     labels=["|z| < 1", "1 to 2", "2 or more"], right=False)
    for label, part in frame.groupby(buckets, observed=True):
        print(f"  {label:<16}{part['capture'].mean():>+9.1f}{part['capture'].median():>+9.1f}"
              f"{(part['capture'] > 0).mean():>11.0%}{len(part):>7}")
    days = sorted(frame["obs_date"].unique())
    cut = days[len(days) // 2]
    for name, part in (("first half", frame[frame["obs_date"] < cut]),
                       ("second half", frame[frame["obs_date"] >= cut])):
        summary = executed.summarise(part)
        if summary:
            print(f"  {name}, |z| >= {executed.SIGNAL_Z:g}: {summary['mean_bp']:+.1f}bp, "
                  f"t {summary['t']:.1f}, right way {summary['right_share']:.0%} "
                  f"(n {summary['n']})")
    print("  (capture = bp the bond moved in the signal's favour against the "
          "market; a switch\n   costs 5 to 17bp to put on)")
    print(f"\nRISK: sd of yield changes, screen against executed, median over "
          f"often-traded bonds")
    for horizon in (1, 5, executed.VOL_HORIZON_DAYS):
        risk = executed.volatility(conn, horizon)
        if risk:
            print(f"  {horizon:>2} trading days: screen {risk['screen_bp']:>5.1f}bp, executed "
                  f"{risk['executed_bp']:>5.1f}bp, ratio {risk['ratio']:.2f} "
                  f"({risk['bonds']} bonds)")


def auction_test(conn) -> None:
    """How auctions priced against the bond's own trades around them, and
    what auctioned bonds did on executed trades afterwards."""
    frame = auctions.pricing(conn)
    if frame.empty:
        return
    print(f"\nAUCTION PRICING: auction yield less the comparison, bp "
          f"(+ = the auction was cheaper)\n  {len(frame)} bond-auctions on "
          f"{frame['auction_date'].nunique()} dates")
    for column, label in (("vs_same_day_bp", "the same day's trades"),
                          ("vs_next_trade_bp", "the bond's next trade"),
                          ("vs_deal_bp", "the deal level the evening before")):
        summary = auctions.summarise(frame, column)
        if summary:
            print(f"  vs {label:<36} median {summary['median_bp']:>+6.1f}  mean "
                  f"{summary['mean_bp']:>+6.1f}  cheaper {summary['cheaper_share']:.0%}  "
                  f"(n {summary['n']})")
    cycle = auctions.cycle(conn)
    if not cycle.empty:
        print("  after the auction, on executed trades: the bond against its own "
              "pre-auction\n  norm, less the same for every other bond, bp")
        for label in [w[2] for w in auctions.CYCLE_WINDOWS]:
            part = cycle[cycle["window"] == label]["relative_bp"]
            if len(part) >= 5:
                print(f"    {label:<18} mean {part.mean():>+5.1f}  median "
                      f"{part.median():>+5.1f}  t {part.mean() / part.std() * np.sqrt(len(part)):>+5.2f}"
                      f"  (n {len(part)})")


def bill_test(conn) -> None:
    """Do bonds follow the weekly bill auction, and is there anything left
    to trade after the result is out?"""
    traded = bills.events(conn)
    if traded.empty:
        return
    screen = bills.events(conn, source="quote")
    print(f"\nBILL AUCTIONS: the bill move (yield less the previous auction's, "
          f"averaged over the bills)\n  against the median bond's move around it, "
          f"{len(traded)} auctions that sold, {traded['auction_date'].min()} .. "
          f"{traded['auction_date'].max()}")
    labels = {"before": "before (-5..-1)", "reaction": "reaction (-1..+1)",
              "after": "after (+1..+5)"}
    print("  rank correlation       " + "".join(f"{label:>20}" for label in labels.values()))
    for name, frame in (("executed trades", traded), ("the screen", screen)):
        cells = []
        for window in labels:
            both = frame[["bill_bp", window + "_bp"]].dropna()
            cells.append(f"{both['bill_bp'].rank().corr(both[window + '_bp'].rank()):>+14.2f}"
                         f" (n {len(both):>2})" if len(both) >= 10 else f"{'-':>20}")
        print(f"  {name:<23}" + "".join(cells))
    for label, frame in (("all auctions", traded),
                         ("without 20 May-10 Jun 2026", traded[~traded["auction_date"].between(
                             "2026-05-20", "2026-06-10")])):
        summary = bills.summarise(frame)
        if summary:
            print(f"  trading bonds the bills' way, +1 to +5, {label:<27} mean "
                  f"{summary['capture_bp']:>+5.1f}bp  right {summary['right_share']:.0%}  "
                  f"t {summary['t']:>+5.2f}  (n {summary['n']})")
    filled = traded.dropna(subset=["fill"])
    for label, part in (("under-filled (< 90% taken)", filled[filled["fill"] < 0.9]),
                        ("filled", filled[filled["fill"] >= 0.9])):
        if len(part) >= 5:
            print(f"  {label:<27} median bond move before {part['before_bp'].median():>+5.1f}bp, "
                  f"after {part['after_bp'].median():>+5.1f}bp  (n {len(part)})")


def policy_test(conn) -> None:
    """Each policy-rate change inside the bond data: what trades and the
    screen did before it, on the day, the day after and the week after."""
    changes = policy.decisions(conn)
    if not changes:
        return
    print(f"\nPOLICY RATE CHANGES: {len(changes)} since {changes[0]['obs_date']} "
          f"(a review that held the rate leaves no trace)")
    for change in changes:
        rate = (f"OPR {change['opr_pct']:.2f}%" if change["opr_pct"] is not None
                else f"corridor {change['sdfr_pct']:.2f}-{change['slfr_pct']:.2f}%")
        print(f"  {change['obs_date']}  {change['change_bp']:+5.0f}bp  {rate}")
    history = policy.events(conn)
    if history.empty:
        return
    print("  median bond's change in yield around each change inside the bond data, bp"
          "\n  (trades / screen; windows in trading days, the change on day 0)")
    labels = {"before": "-5..-1", "day": "-1..0", "next": "0..+1", "after": "+1..+5"}
    print("  " + " " * 18 + "".join(f"{label:>16}" for label in labels.values()))
    for row in history.to_dict("records"):
        cells = []
        for window in labels:
            trades, screen = row[f"trades_{window}_bp"], row[f"screen_{window}_bp"]
            cells.append(f"{trades:+6.0f} / {screen:+5.0f}" if trades == trades and screen == screen
                         else f"{'-':>14}")
        print(f"  {row['obs_date']} {row['change_bp']:+5.0f}bp" + "".join(f"{cell:>16}" for cell in cells))


def main() -> None:
    argparse.ArgumentParser(description=__doc__).parse_args()
    conn = db.connect()

    bonds = pd.read_sql_query(
        "SELECT obs_date, isin, residual_bp, zscore FROM bond_signals", conn)
    switches = pd.read_sql_query(
        "SELECT obs_date, isin_a, isin_b, spread_bp, zscore FROM switch_signals", conn)
    if bonds.empty:
        raise SystemExit("no signals stored — run: python -m signals.run")

    bonds["obs_date"] = pd.to_datetime(bonds["obs_date"])
    print(f"{len(bonds)} bond-days, {bonds['isin'].nunique()} bonds, "
          f"{bonds['obs_date'].dt.date.min()} .. {bonds['obs_date'].dt.date.max()}")
    _report(_forward_changes(bonds, "isin", "residual_bp"),
            "PER-BOND: mean change in residual (bp) after the signal")

    if not switches.empty:
        switches["obs_date"] = pd.to_datetime(switches["obs_date"])
        switches["pair"] = switches["isin_a"] + "/" + switches["isin_b"]
        print(f"\n{len(switches)} pair-days across "
              f"{switches['pair'].nunique()} candidate switch pairs")
        _report(_forward_changes(switches, "pair", "spread_bp"),
                "SWITCH PAIRS: mean change in the pair spread (bp) after the signal")

    dispersion(conn)
    dealing_test(conn)
    screen_lag(conn)
    lead_lag(conn)
    executed_test(conn)
    auction_test(conn)
    bill_test(conn)
    policy_test(conn)
    curve_shape_test(conn)
    auction_cycle(conn)
    execution_gap(conn)

    print("\nOne 9-month sample, one regime, in-sample throughout: evidence that the "
          "residuals mean-revert,\nnot a forecast of what a strategy would earn. "
          "Compare any capture against the bid-offer\ncost shown by "
          "`python -m signals.report` before concluding a trade is worth doing.")


if __name__ == "__main__":
    main()
