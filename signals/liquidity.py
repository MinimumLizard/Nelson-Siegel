"""How tradeable each bond is, and where it sits in the auction cycle.

Ranking purely by z-score selects for the WRONG bonds. An illiquid bond is
quoted from stale marks that jump when they are finally refreshed, so its
residual moves in big steps and its z-score is large; a liquid benchmark is
quoted tightly and continuously, so its residual barely moves and it never
reaches the top of the list. Measured on this data the effect was stark:
the bonds heading the cheap list had traded on 1 to 5 of the previous 60
days, while the single most-traded bond in the market (Rs 80bn over 60
days) never appeared at all.

Bonds are therefore sorted into three tiers, and the reports lead with the
first:

* **core** — a current auction benchmark that is genuinely trading. This is
  the paper the PDMO is issuing now and the dealers make real prices in;
  it is where a decision can actually be executed in size.
* **active** — not on the run, but trading often enough that a dislocation
  can be acted on.
* **wider** — quoted, rarely traded. Still fitted into the curve, because
  the curve needs the whole cross-section to have a shape, but not
  something to act on.

Note the asymmetry: the wider market stays in the CURVE (dropping it would
leave too few points to define the shape) while being demoted in the
SIGNALS. The broad universe is the measuring stick; the core is what you
trade.

**The auction cycle.** Testing the 16 auctions in this data for the classic
pre-auction concession found the opposite pattern: bonds do not cheapen
going in (+0.5bp over the ten days before, which is nothing), they cheapen
AFTER and stay cheap — about +5.4bp versus their own norm over the following
fortnight, fading to +1.9bp by 15-30 days as the new supply is distributed.
So `post_auction` marks that window, and `days_since_auction` lets a reading
be judged against it. On 47 bond-auctions across 16 auction dates this is
suggestive, not established, and 6bp sits below a typical 16bp bid-offer —
it is context for a decision, not a trade on its own. `python -m
signals.validate` reprints the table as history grows.
"""

import datetime as dt

WINDOW_DAYS = 60           # trailing window for turnover and days traded
MIN_DAYS_TRADED = 10       # under this in the window, treat as untradeable
BENCHMARK_MIN_DAYS = 8     # a current benchmark clears a lower bar, not none
BENCHMARK_DAYS = 120       # auctioned within this many days, inclusive
POST_AUCTION_DAYS = 14     # the window in which auctioned paper sits cheap
# How far the trade feed may lag before its silence stops being a publication
# delay and starts being missing data. Inside this, the window is anchored to
# the last published day so a bond is not penalised for a file that has not
# appeared. Beyond it, the window must end at the scoring date instead, or a
# feed that stopped six months ago would keep a dead bond looking liquid
# forever — which is exactly what a test caught when this was first written.
MAX_TRADE_DATA_LAG_DAYS = 7

EMPTY = {"turnover_lkr": 0, "n_trades": 0, "days_traded": 0,
         "is_benchmark": False, "last_auction": None, "days_since_auction": None,
         "post_auction": False, "bid_to_cover": None, "tier": "wider",
         "last_trade_date": None, "last_trade_yield": None,
         "days_since_trade": None, "trades_through": None,
         "trade_data_lag_days": None}


def last_complete_trade_day(conn, obs_date: str) -> str | None:
    """The newest day at or before `obs_date` whose trade file has published.

    The two feeds run on different clocks. A day's QUOTES publish the same
    evening, without exception across every trading day measured; its TRADES
    publish a day or more later, and on 2026-09-11 that lag stretched to
    three. So the most recent one to three days in any window ending on
    `obs_date` have no trade data at all, whatever actually happened in them.
    """
    row = conn.execute(
        """SELECT MAX(obs_date) AS d FROM trade_summary
            WHERE security_type = 'TBond' AND obs_date <= ?""", (obs_date,)).fetchone()
    latest = row["d"] if row else None
    if not latest:
        return None
    lag = (dt.date.fromisoformat(obs_date) - dt.date.fromisoformat(latest)).days
    # Past the cap this is not a late file, it is an absent one, and freezing
    # the window on it would keep a bond that stopped trading looking liquid.
    return latest if lag <= MAX_TRADE_DATA_LAG_DAYS else None


def profile(conn, obs_date: str) -> dict:
    """{isin: liquidity and auction facts} as of `obs_date`.

    Nothing here uses information published after `obs_date`, so a historical
    date is scored on what was knowable then.

    **The two feeds are windowed differently, on purpose.** Auction facts are
    anchored to `obs_date`, because auction results publish promptly and
    being on the run is true the day it happens. Trading facts are anchored
    to the last day whose trade file has actually published, because the
    newest days in the window are structurally empty rather than quiet.

    That distinction is not cosmetic. `days_traded` feeds tier thresholds at
    8 and 10 days, which are hard cutoffs. Counting a 60-day window with its
    last one to three days always blank understates every bond by that much,
    and on 2026-09-18 four bonds sat within three days of their threshold
    with one exactly on it. A bond would have been demoted for a file that
    had not been published yet.
    """
    today = dt.date.fromisoformat(obs_date)
    benchmark_start = (today - dt.timedelta(days=BENCHMARK_DAYS)).isoformat()
    # Trading facts run to the last COMPLETE day, so the window is 60 real
    # days rather than 60 with holes at the end.
    trades_through = last_complete_trade_day(conn, obs_date) or obs_date
    start = (dt.date.fromisoformat(trades_through)
             - dt.timedelta(days=WINDOW_DAYS)).isoformat()

    out: dict[str, dict] = {}
    for row in conn.execute(
            """SELECT isin, SUM(volume_lkr) AS turnover, SUM(n_trades) AS trades,
                      COUNT(*) AS days_traded
                 FROM trade_summary
                WHERE obs_date > ? AND obs_date <= ? AND security_type = 'TBond'
                GROUP BY isin""", (start, trades_through)):
        out[row["isin"]] = dict(EMPTY, turnover_lkr=row["turnover"] or 0,
                                n_trades=row["trades"] or 0,
                                days_traded=row["days_traded"] or 0)

    # Benchmark status and where each bond sits in its auction cycle.
    #
    # `>=` on the lower bound, so a bond auctioned EXACTLY BENCHMARK_DAYS
    # ago is still on the run. With the strict `>` this replaces, the
    # effective window was 119 days while the constant said 120 — the kind
    # of mismatch nobody notices until it moves a name. On 2026-09-24 the
    # 11.20%2033 reached day 120 after its 2026-05-27 auction and left the
    # core book, though it was still trading (25 of the prior 60 days, and
    # again on the 28th and the 30th).
    #
    # Worth being clear about the size of this: it buys one day per
    # benchmark, at the end of the window. It does not rescue a bond that
    # is genuinely past the cutoff — the 11.20%2033 was 126 days out by
    # month-end and correctly reads "active" there.
    for row in conn.execute(
            """SELECT isin, MAX(auction_date) AS last_auction FROM auctions
                WHERE auction_date >= ? AND auction_date <= ?
                GROUP BY isin""", (benchmark_start, obs_date)):
        entry = out.setdefault(row["isin"], dict(EMPTY))
        since = (today - dt.date.fromisoformat(row["last_auction"])).days
        entry.update(is_benchmark=True, last_auction=row["last_auction"],
                     days_since_auction=since,
                     post_auction=0 <= since <= POST_AUCTION_DAYS)

    # Bid-to-cover from the most recent competitive auction of each bond:
    # how much demand the last supply met.
    for row in conn.execute(
            """SELECT isin, bids_lkr, offered_lkr FROM auctions
                WHERE kind = 'auction' AND bids_lkr IS NOT NULL
                  AND offered_lkr > 0 AND auction_date <= ?
                ORDER BY auction_date""", (obs_date,)):
        if row["isin"] in out:
            out[row["isin"]]["bid_to_cover"] = row["bids_lkr"] / row["offered_lkr"]

    # The last level this bond actually changed hands at. Everything else on
    # the page is derived from QUOTES, which the PDMO publishes as an average
    # buying price and an average selling price across primary dealers — an
    # indicative midpoint of an average, which nobody is obliged to deal on.
    # Executed levels have been running 14 to 46bp above it. A reader should
    # not have to infer that from a market-wide bias line.
    for row in conn.execute(
            """SELECT isin, obs_date, wavg_yield FROM trade_summary
                WHERE security_type = 'TBond' AND wavg_yield IS NOT NULL
                  AND obs_date <= ? ORDER BY obs_date""", (obs_date,)):
        entry = out.setdefault(row["isin"], dict(EMPTY))
        entry.update(last_trade_date=row["obs_date"],
                     last_trade_yield=row["wavg_yield"],
                     days_since_trade=(today - dt.date.fromisoformat(
                         row["obs_date"])).days)

    for facts in out.values():
        facts["tier"] = _tier(facts)
        facts["trades_through"] = trades_through
        facts["trade_data_lag_days"] = (
            today - dt.date.fromisoformat(trades_through)).days
    return out


def _tier(facts: dict) -> str:
    if facts["is_benchmark"] and facts["days_traded"] >= BENCHMARK_MIN_DAYS:
        return "core"
    if facts["days_traded"] >= MIN_DAYS_TRADED:
        return "active"
    return "wider"


def is_tradeable(facts: dict | None) -> bool:
    """Enough recent trading to act on a dislocation in this bond."""
    return bool(facts) and facts["tier"] in ("core", "active")


def is_core(facts: dict | None) -> bool:
    """A current benchmark that is genuinely trading."""
    return bool(facts) and facts["tier"] == "core"


def describe(facts: dict | None) -> str:
    """Short human label for a bond's liquidity, for tables and tooltips."""
    if not facts:
        return "no recent trades"
    parts = [f"Rs {facts['turnover_lkr'] / 1e9:.1f}bn over {facts['days_traded']}d"]
    if facts["is_benchmark"]:
        auctioned = f"auctioned {facts['last_auction']}"
        if facts["post_auction"]:
            auctioned += (f", {facts['days_since_auction']}d ago — inside the window "
                          "that has sat cheap on the screen")
        parts.append(auctioned)
    if facts["bid_to_cover"]:
        parts.append(f"last cover {facts['bid_to_cover']:.1f}x")
    return "; ".join(parts)
