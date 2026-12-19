"""The SQLite schema and every read/write the pipeline does against it.

Design decisions (agreed during sample inspection):

* Yields are stored in PERCENT (9.32 means 9.32% p.a.) even though the
  daily-summary workbook stores fractions (0.0932) — percent is what every
  human-facing source (trade summary PDF, FCT quotes) uses.
* LKR amounts are INTEGER rupees. The source files report millions with
  three decimals (232.825), so `round(mn * 1_000_000)` is exact.
* Dates are ISO-8601 TEXT ("2026-08-31"). SQLite has no date type; ISO
  strings sort correctly, which is all we need.
* Quotes and traded volumes for the same (day, ISIN) arrive in two
  different files, so `observations` rows are built up by two upserts that
  each touch only their own columns (think of it as a left-join done
  incrementally instead of in one merge() call).
* Executed trades (trade summary PDFs) get their own `trade_summary`
  table rather than extra OHLC columns on `observations`: two tidy tables
  beat one wide table where half the columns are NULL for half the rows.
"""

import datetime as dt
import logging
import sqlite3
from pathlib import Path

from pipeline import config

log = logging.getLogger(__name__)

SCHEMA = """
-- One row per bond we have ever seen. ISINs are synthesised/verified from
-- tenor + maturity (see pipeline/isin.py), so coupon and maturity are also
-- recorded here as the human-readable identity of the bond.
CREATE TABLE IF NOT EXISTS bonds (
    isin            TEXT PRIMARY KEY,
    coupon_pct      REAL,      -- e.g. 11.25 (percent per annum)
    maturity_date   TEXT,      -- ISO date
    tenor_years     INTEGER,   -- original tenor encoded in the ISIN
    series_label    TEXT,      -- canonical "10.00%2030A"; joins quotes to ISINs
    issue_date      TEXT,      -- from the auction announcement
    coupon_dates    TEXT,      -- "02-01,08-01": the two coupon month-days
    first_seen_date TEXT,      -- first obs_date this bond appeared on
    notes           TEXT
);

-- Primary auction / issuance-window results, one row per bond per auction.
CREATE TABLE IF NOT EXISTS auctions (
    auction_date    TEXT NOT NULL,
    isin            TEXT NOT NULL,
    kind            TEXT,      -- 'announced' | 'auction' | 'issuance'
    accrued_per_100 REAL,      -- accrued interest at settlement (announcements)
    settlement_date TEXT,
    way_pct         REAL,      -- weighted average yield accepted, percent
    offered_lkr     INTEGER,
    bids_lkr        INTEGER,   -- bids_lkr / offered_lkr = bid-to-cover
    accepted_lkr    INTEGER,
    raw_ref         TEXT,
    PRIMARY KEY (auction_date, isin, kind)
);

-- Treasury BILL auctions (91, 182 and 364 days), one row per bill per
-- stage. Kept apart from `auctions` on purpose: that table is bonds only,
-- and everything that reads it (the curve, the on-the-run flags, the
-- upcoming-auction card) assumes a bond. See pipeline/parse_bill_auction.py.
--   kind 'announced': posted a few days ahead; offered_lkr only.
--   kind 'auction'  : the result. An auction where every bid was turned
--                     down is stored too, one row per bill announced, with
--                     accepted_lkr = 0 and no yield: the rejection is news.
--   kind 'phase2'   : the follow-up sale at the auction's yields. The PDMO
--                     prints only the TOTAL raised, so accepted_lkr is set
--                     only when one bill was on offer or nothing was sold;
--                     the total itself is in `phase2_totals`.
CREATE TABLE IF NOT EXISTS bill_auctions (
    auction_date     TEXT NOT NULL,
    isin             TEXT NOT NULL,   -- LKA...: encodes tenor and maturity
    kind             TEXT NOT NULL,   -- 'announced' | 'auction' | 'phase2'
    tenor_days       INTEGER,         -- 91 | 182 | 364
    maturity_date    TEXT,
    settlement_date  TEXT,
    offered_lkr      INTEGER,
    bids_lkr         INTEGER,         -- bids_lkr / offered_lkr = bid-to-cover
    accepted_lkr     INTEGER,
    way_pct          REAL,            -- weighted average yield, percent
    previous_way_pct REAL,            -- the previous auction's, as printed
    raw_ref          TEXT,
    PRIMARY KEY (auction_date, isin, kind)
);

-- The second round of an auction, one row per release: a bill auction's
-- "phase II" and a bond auction's issuance window, where dealers buy more
-- at the yields the auction set. The release gives ONE total for all the
-- bills or bonds in it, never a split, so the total lives here and not on
-- the per-bill or per-bond rows. It can be most of the week's borrowing:
-- Rs 37.9bn against Rs 6.1bn at the auction itself on 2 December 2026.
CREATE TABLE IF NOT EXISTS phase2_totals (
    raw_ref        TEXT PRIMARY KEY,   -- the release (its file id)
    market         TEXT NOT NULL,      -- 'bill' | 'bond'
    auction_date   TEXT NOT NULL,      -- the auction it follows
    raised_lkr     INTEGER,            -- sold in this round; 0 = nobody took it up
    subscribed_lkr INTEGER             -- what dealers asked for, when the release says
);

-- The Central Bank's policy rates, one row per day its data library
-- publishes them (business days). See pipeline/policy_rates.py; decisions
-- are read from the days the rate changed, in signals/policy.py.
CREATE TABLE IF NOT EXISTS policy_rates (
    obs_date   TEXT PRIMARY KEY,
    opr_pct    REAL,   -- Overnight Policy Rate, from 27 November 2024
    sdfr_pct   REAL,   -- Standing Deposit Facility Rate: the corridor's floor
    slfr_pct   REAL,   -- Standing Lending Facility Rate: its ceiling
    fetched_at TEXT
);

-- One row per (day, bond, source). For source='pdmo_daily' the yield/price
-- columns come from the daily summary published ON obs_date and volume_lkr
-- from the volumes file covering obs_date.
CREATE TABLE IF NOT EXISTS observations (
    obs_date    TEXT NOT NULL,
    isin        TEXT NOT NULL,
    source      TEXT NOT NULL,   -- 'pdmo_daily' | 'auction' | 'fct_quote'
    bid_yield   REAL,            -- percent p.a.; bid = dealer buys from you
    offer_yield REAL,
    mid_yield   REAL,            -- simple average of bid and offer
    bid_price   REAL,            -- per 100 face value
    offer_price REAL,
    volume_lkr  INTEGER,         -- rupees traded outright that day
    executable  INTEGER NOT NULL DEFAULT 0,  -- 1 only for firm/executable quotes
    raw_ref     TEXT,            -- uuid of the source file (see `files`)
    PRIMARY KEY (obs_date, isin, source)
);

-- Executed trades from the secondary-market trade summary PDFs. Bills and
-- bonds both appear (bills have LKA... ISINs); yields already in percent.
CREATE TABLE IF NOT EXISTS trade_summary (
    obs_date      TEXT NOT NULL,
    isin          TEXT NOT NULL,
    security_type TEXT,          -- 'Tbill' | 'TBond' as printed in the PDF
    open_yield    REAL,
    high_yield    REAL,
    low_yield     REAL,
    close_yield   REAL,
    wavg_yield    REAL,          -- weighted-average yield: the headline number
    volume_lkr    INTEGER,
    n_trades      INTEGER,
    raw_ref       TEXT,
    PRIMARY KEY (obs_date, isin)
);

-- Own executed fills. Deliberately left EMPTY: this database is committed
-- to a public repository, so fills stay in private/fills.csv instead and
-- signals/fills.py reads them from there. Kept so older databases match.
CREATE TABLE IF NOT EXISTS fills (
    fill_date    TEXT NOT NULL,
    isin         TEXT NOT NULL,
    side         TEXT,           -- 'buy' | 'sell'
    yield        REAL,
    clean_price  REAL,
    dirty_price  REAL,
    face_lkr     INTEGER,
    counterparty TEXT,
    deal_ref     TEXT
);

-- Settings the curve stage calibrates once and then reuses (lambda_years).
CREATE TABLE IF NOT EXISTS curve_settings (
    key   TEXT PRIMARY KEY,
    value TEXT
);

-- One fitted Nelson-Siegel curve per day (written by the curves/ package).
-- The trade_* columns are the daily honesty check: how the curve, fitted on
-- dealer quotes, compares with the bonds that actually traded that day.
CREATE TABLE IF NOT EXISTS curve_fits (
    obs_date      TEXT PRIMARY KEY,
    beta0         REAL,     -- long-run level, percent
    beta1         REAL,     -- slope: beta0+beta1 is the very short end
    beta2         REAL,     -- curvature (the hump)
    lambda_years  REAL,     -- where the hump sits
    n_quotes      INTEGER,  -- bonds the curve was fitted on
    rmse_bp       REAL,     -- weighted fit error, basis points
    n_trades      INTEGER,  -- traded bonds available to check against
    trade_rmse_bp REAL,
    trade_bias_bp REAL,     -- mean(traded - fitted); the quote/trade gap
    fitted_at     TEXT
);

-- Per-bond distance from the fitted curve. This is what the signals stage
-- consumes. SIGN CONVENTION: residual_bp = observed - fitted, so POSITIVE
-- means the bond yields more than the curve says it should — i.e. CHEAP.
CREATE TABLE IF NOT EXISTS curve_residuals (
    obs_date       TEXT NOT NULL,
    isin           TEXT NOT NULL,
    source         TEXT NOT NULL,  -- 'quote' (in the fit) | 'trade' (check)
    tau_years      REAL,
    observed_yield REAL,
    fitted_yield   REAL,
    residual_bp    REAL,
    weight         REAL,           -- relative weight this point carried
    PRIMARY KEY (obs_date, isin, source)
);

-- Per-bond rich/cheap signals (written by the signals/ package).
-- zscore is the bond against ITS OWN trailing window, excluding the day
-- being scored. dislocation_bp = residual_bp - mean_bp is the same thing in
-- money: a large z on a tiny sd is not an opportunity, so both are stored.
CREATE TABLE IF NOT EXISTS bond_signals (
    obs_date       TEXT NOT NULL,
    isin           TEXT NOT NULL,
    residual_bp    REAL,
    mean_bp        REAL,
    sd_bp          REAL,
    dislocation_bp REAL,   -- residual - mean; + = cheap vs its own norm
    zscore         REAL,
    n_window       INTEGER,
    PRIMARY KEY (obs_date, isin)
);

-- Switch candidates: the residual spread within a pair of nearby bonds,
-- z-scored against its own trailing window. Positive z = A has become
-- unusually cheap against B, so the trade is sell B, buy A.
CREATE TABLE IF NOT EXISTS switch_signals (
    obs_date       TEXT NOT NULL,
    isin_a         TEXT NOT NULL,
    isin_b         TEXT NOT NULL,
    tau_a          REAL,
    tau_b          REAL,
    spread_bp      REAL,
    mean_bp        REAL,
    sd_bp          REAL,
    dislocation_bp REAL,
    zscore         REAL,
    n_window       INTEGER,
    PRIMARY KEY (obs_date, isin_a, isin_b)
);

-- The curve's shape: yield at the long point less yield at the 2-year
-- point, one row per pair ('2s10s' etc.) per day. Written by
-- signals/curve_shape.py, which explains how each point is measured.
-- Unlike the tables above, days too early for a z-score are kept.
CREATE TABLE IF NOT EXISTS curve_spreads (
    obs_date       TEXT NOT NULL,
    pair           TEXT NOT NULL,
    short_years    REAL,
    long_years     REAL,
    spread_bp      REAL,   -- long less short; + = upward sloping
    curve_only_bp  REAL,   -- the same from the fitted curve alone
    mean_bp        REAL,   -- trailing window, excluding this day
    sd_bp          REAL,
    zscore         REAL,   -- + = steeper than its own recent norm
    n_window       INTEGER,
    cost_bp        REAL,   -- half the bid-offer near each point, summed
    PRIMARY KEY (obs_date, pair)
);

-- What the stored signals were worth, measured FROM those signals rather
-- than pasted in from a note. Every empirical constant in this project has
-- gone stale at least once: the reversion figures the report quotes were
-- measured on a 45-bond curve and were still being printed after the curve
-- grew to 53, understating the 10-day capture by about 1bp at |z|>2 and
-- 1.7bp at |z|>3 — enough to flip a "below costs" verdict. Recomputing on
-- every rebuild is cheap (under a second) and cannot drift.
CREATE TABLE IF NOT EXISTS signal_stats (
    key         TEXT PRIMARY KEY,  -- e.g. 'switch_reversion_10d_z2'
    value       REAL NOT NULL,
    n           INTEGER,           -- observations behind it
    measured_at TEXT
);

-- Bookkeeping for every remote file: what we downloaded, its hash, which
-- report date it turned out to cover, and whether parsing succeeded.
-- parse_status: 'pending' | 'ok' | 'failed'
CREATE TABLE IF NOT EXISTS files (
    url           TEXT PRIMARY KEY,
    sha256        TEXT,
    file_type     TEXT,   -- the index kind: 'daily_summary', 'bill_auction', ...
    report_date   TEXT,   -- the observation date the file covers
    posted_date   TEXT,   -- the date on the index row it was listed under
    downloaded_at TEXT,
    parse_status  TEXT NOT NULL DEFAULT 'pending',
    parse_note    TEXT    -- one-line summary: row counts, or the error
);
"""

# Indexes are created after the column migration below, since one of them
# is on a column that older databases gain only at migration time.
INDEXES = """
CREATE INDEX IF NOT EXISTS bonds_series ON bonds(series_label);
CREATE INDEX IF NOT EXISTS observations_isin ON observations(isin, source);
CREATE INDEX IF NOT EXISTS trade_summary_date ON trade_summary(obs_date);
CREATE INDEX IF NOT EXISTS curve_residuals_isin ON curve_residuals(isin, source);
CREATE INDEX IF NOT EXISTS bond_signals_date ON bond_signals(obs_date);
CREATE INDEX IF NOT EXISTS switch_signals_date ON switch_signals(obs_date);
"""


def connect(db_path: Path | None = None) -> sqlite3.Connection:
    """Open (creating if needed) the pipeline database and ensure the schema.

    Every caller goes through here, so the schema is always up before any
    query runs — the same idea as source()-ing a setup script at the top of
    an R analysis.
    """
    path = Path(db_path) if db_path else config.DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row  # rows behave like named lists, not tuples
    conn.executescript(SCHEMA)
    _migrate(conn)
    conn.executescript(INDEXES)
    _repair(conn)
    conn.commit()
    return conn


# Columns added after the first databases were built. CREATE TABLE IF NOT
# EXISTS leaves an existing table untouched, so new columns are added here
# instead; the pipeline is expected to run against a database that has been
# accumulating data since before they existed.
ADDED_COLUMNS = {
    "bonds": {"series_label": "TEXT", "issue_date": "TEXT", "coupon_dates": "TEXT"},
    "auctions": {"accrued_per_100": "REAL"},
}


def _repair(conn) -> None:
    """Clear `notes` that contradicts the bond's own series label.

    `notes` records the printed step-coupon label ("12%9%2027A"). Before the
    quote-to-ISIN join required the coupon to agree, a step-coupon bond's
    quotes could be attributed to an ordinary bond maturing the same day,
    stamping that bond with a step label. COALESCE in upsert_bond means a
    re-parse can never clear it, so it is cleared here. Idempotent.
    """
    from pipeline import series  # local: keeps the import graph one-way

    for row in conn.execute(
            "SELECT isin, series_label, notes FROM bonds WHERE notes IS NOT NULL"):
        # A step-coupon note on a bond whose own label has a single coupon
        # is the contradiction: the note came from another bond's quote.
        note_is_stepped = len(series.coupon_steps(row["notes"])) > 1
        bond_is_stepped = len(series.coupon_steps(row["series_label"])) > 1
        if note_is_stepped and not bond_is_stepped:
            conn.execute("UPDATE bonds SET notes = NULL WHERE isin = ?", (row["isin"],))



    # Auction releases read with the wrapped-label bug (see
    # parse_auction._find_field) stored amounts as yields. Marking those
    # files as failed makes the next ingest re-read them with the fixed
    # parser, which clears and rewrites their rows. Once re-read the
    # condition is false, so this does nothing on later runs.
    conn.execute(
        """UPDATE files SET parse_status = 'failed',
                            parse_note = 'implausible auction yield: re-read with the fixed parser'
            WHERE parse_status = 'ok' AND substr(url, -36) IN (
                  SELECT raw_ref FROM auctions WHERE way_pct >= 40)""")

    # Phase II notes and bond issuance windows read before `phase2_totals`
    # existed: their total was only ever written into the parse note. The
    # same trick re-reads them once; each re-read stores its total (NULL if
    # the release states none), after which this matches nothing.
    conn.execute(
        """UPDATE files SET parse_status = 'failed',
                            parse_note = 'phase II total not stored yet: re-read'
            WHERE parse_status = 'ok'
              AND ((file_type = 'bill_auction' AND parse_note LIKE 'bill phase II:%')
                   OR (file_type = 'bond_auction' AND parse_note LIKE 'issuance:%'))
              AND substr(url, -36) NOT IN (SELECT raw_ref FROM phase2_totals)""")


def _migrate(conn) -> None:
    for table, columns in ADDED_COLUMNS.items():
        existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
        for column, column_type in columns.items():
            if column not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {column_type}")
                log.info("migrated: added %s.%s", table, column)
    conn.commit()


def upsert_bond(conn, isin, coupon_pct, maturity_date, tenor_years, first_seen_date,
                notes=None, series_label=None, issue_date=None, coupon_dates=None):
    """Insert a bond, or fill in blanks on an existing row.

    COALESCE(old, new) keeps an already-known coupon if a later file
    doesn't provide one; first_seen_date only ever moves earlier. `notes`
    records e.g. the full step-coupon label ("12%9%2027A") of restructured
    bonds, whose single coupon_pct only holds the first step.
    """
    conn.execute(
        """INSERT INTO bonds (isin, coupon_pct, maturity_date, tenor_years,
                              first_seen_date, notes, series_label,
                              issue_date, coupon_dates)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(isin) DO UPDATE SET
               coupon_pct      = COALESCE(bonds.coupon_pct, excluded.coupon_pct),
               maturity_date   = COALESCE(bonds.maturity_date, excluded.maturity_date),
               tenor_years     = COALESCE(bonds.tenor_years, excluded.tenor_years),
               notes           = COALESCE(bonds.notes, excluded.notes),
               series_label    = COALESCE(bonds.series_label, excluded.series_label),
               issue_date      = COALESCE(bonds.issue_date, excluded.issue_date),
               coupon_dates    = COALESCE(bonds.coupon_dates, excluded.coupon_dates),
               first_seen_date = MIN(COALESCE(bonds.first_seen_date, excluded.first_seen_date),
                                     COALESCE(excluded.first_seen_date, bonds.first_seen_date))""",
        (isin, coupon_pct, maturity_date, tenor_years, first_seen_date, notes,
         series_label, issue_date, coupon_dates),
    )


def upsert_quote(conn, obs_date, isin, bid_yield, offer_yield, bid_price, offer_price, raw_ref):
    """Write the quote half of a pdmo_daily observation (yields/prices only)."""
    mid = (bid_yield + offer_yield) / 2 if bid_yield is not None and offer_yield is not None else None
    conn.execute(
        """INSERT INTO observations
               (obs_date, isin, source, bid_yield, offer_yield, mid_yield,
                bid_price, offer_price, raw_ref)
           VALUES (?, ?, 'pdmo_daily', ?, ?, ?, ?, ?, ?)
           ON CONFLICT(obs_date, isin, source) DO UPDATE SET
               bid_yield   = excluded.bid_yield,
               offer_yield = excluded.offer_yield,
               mid_yield   = excluded.mid_yield,
               bid_price   = excluded.bid_price,
               offer_price = excluded.offer_price,
               raw_ref     = excluded.raw_ref""",
        (obs_date, isin, bid_yield, offer_yield, mid, bid_price, offer_price, raw_ref),
    )


def upsert_volume(conn, obs_date, isin, volume_lkr):
    """Write the traded-volume half of a pdmo_daily observation.

    Deliberately leaves the yield/price columns alone: the volumes file for
    day D and the quotes for day D arrive in different workbooks, and either
    may be parsed first (or be missing entirely).
    """
    conn.execute(
        """INSERT INTO observations (obs_date, isin, source, volume_lkr)
           VALUES (?, ?, 'pdmo_daily', ?)
           ON CONFLICT(obs_date, isin, source) DO UPDATE SET
               volume_lkr = excluded.volume_lkr""",
        (obs_date, isin, volume_lkr),
    )


def upsert_trade_summary(conn, obs_date, isin, security_type, open_yield, high_yield,
                         low_yield, close_yield, wavg_yield, volume_lkr, n_trades, raw_ref):
    """One executed-trades row from a trade summary PDF (replace on re-parse)."""
    conn.execute(
        """INSERT INTO trade_summary
               (obs_date, isin, security_type, open_yield, high_yield, low_yield,
                close_yield, wavg_yield, volume_lkr, n_trades, raw_ref)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(obs_date, isin) DO UPDATE SET
               security_type = excluded.security_type,
               open_yield    = excluded.open_yield,
               high_yield    = excluded.high_yield,
               low_yield     = excluded.low_yield,
               close_yield   = excluded.close_yield,
               wavg_yield    = excluded.wavg_yield,
               volume_lkr    = excluded.volume_lkr,
               n_trades      = excluded.n_trades,
               raw_ref       = excluded.raw_ref""",
        (obs_date, isin, security_type, open_yield, high_yield, low_yield,
         close_yield, wavg_yield, volume_lkr, n_trades, raw_ref),
    )


def _drop_empty_observations(conn):
    """Delete observation rows left with no data at all after a clear."""
    conn.execute("""DELETE FROM observations
                    WHERE bid_yield IS NULL AND offer_yield IS NULL
                      AND bid_price IS NULL AND offer_price IS NULL
                      AND volume_lkr IS NULL""")


def clear_quotes(conn, raw_ref):
    """Forget the quotes a previous parse of this file wrote.

    Called before re-ingesting a daily summary so the database always
    reflects what the CURRENT parser produces: if a fixed parser no longer
    emits a row, the stale row must not survive. The volume half of the
    row is left untouched (it came from a different file).
    """
    conn.execute("""UPDATE observations
                       SET bid_yield = NULL, offer_yield = NULL, mid_yield = NULL,
                           bid_price = NULL, offer_price = NULL, raw_ref = NULL
                     WHERE raw_ref = ?""", (raw_ref,))
    _drop_empty_observations(conn)


def clear_volumes(conn, obs_date):
    """Forget the traded volumes previously recorded for one date.

    Volume rows carry no raw_ref (the column belongs to the quote half),
    so they are cleared by date — exactly the scope one volumes file owns.
    """
    conn.execute("""UPDATE observations SET volume_lkr = NULL
                     WHERE obs_date = ? AND source = 'pdmo_daily'""", (obs_date,))
    _drop_empty_observations(conn)


def clear_trade_summary(conn, raw_ref):
    """Forget the executed trades a previous parse of this file wrote."""
    conn.execute("DELETE FROM trade_summary WHERE raw_ref = ?", (raw_ref,))


def upsert_auction(conn, auction_date, isin, kind, settlement_date, way_pct,
                   offered_lkr, bids_lkr, accepted_lkr, raw_ref, accrued_per_100=None):
    """One bond's result from one auction (replace on re-parse)."""
    conn.execute(
        """INSERT INTO auctions (auction_date, isin, kind, settlement_date, way_pct,
                                 offered_lkr, bids_lkr, accepted_lkr, raw_ref,
                                 accrued_per_100)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(auction_date, isin, kind) DO UPDATE SET
               settlement_date = excluded.settlement_date,
               way_pct         = excluded.way_pct,
               offered_lkr     = excluded.offered_lkr,
               bids_lkr        = excluded.bids_lkr,
               accepted_lkr    = excluded.accepted_lkr,
               accrued_per_100 = excluded.accrued_per_100,
               raw_ref         = excluded.raw_ref""",
        (auction_date, isin, kind, settlement_date, way_pct,
         offered_lkr, bids_lkr, accepted_lkr, raw_ref, accrued_per_100))


def upsert_auction_observation(conn, obs_date, isin, way_pct, volume_lkr, raw_ref):
    """The auction's weighted-average yield as an observation.

    executable=1: unlike the dealers' indicative daily quotes, an auction
    yield is a level at which money actually changed hands.
    """
    conn.execute(
        """INSERT INTO observations (obs_date, isin, source, mid_yield,
                                     volume_lkr, executable, raw_ref)
           VALUES (?, ?, 'auction', ?, ?, 1, ?)
           ON CONFLICT(obs_date, isin, source) DO UPDATE SET
               mid_yield  = excluded.mid_yield,
               volume_lkr = excluded.volume_lkr,
               executable = 1,
               raw_ref    = excluded.raw_ref""",
        (obs_date, isin, way_pct, volume_lkr, raw_ref))


def clear_auction(conn, raw_ref):
    """Forget what a previous parse of this release wrote."""
    conn.execute("DELETE FROM auctions WHERE raw_ref = ?", (raw_ref,))
    conn.execute("DELETE FROM observations WHERE source='auction' AND raw_ref = ?", (raw_ref,))
    conn.execute("DELETE FROM phase2_totals WHERE raw_ref = ?", (raw_ref,))


def upsert_phase2_total(conn, raw_ref, market, auction_date, raised_lkr, subscribed_lkr):
    """The total one phase II / issuance-window release sold (see the
    `phase2_totals` table). Replaced if the release is read again."""
    conn.execute(
        """INSERT INTO phase2_totals (raw_ref, market, auction_date, raised_lkr, subscribed_lkr)
           VALUES (?, ?, ?, ?, ?)
           ON CONFLICT(raw_ref) DO UPDATE SET
               market         = excluded.market,
               auction_date   = excluded.auction_date,
               raised_lkr     = excluded.raised_lkr,
               subscribed_lkr = excluded.subscribed_lkr""",
        (raw_ref, market, auction_date, raised_lkr, subscribed_lkr))


def upsert_bill_auction(conn, auction_date, kind, settlement_date, bill, raw_ref):
    """One bill from one bill-auction document (replace on re-parse).

    `bill` is a dict as pipeline/parse_bill_auction.py returns it; keys a
    document does not provide (bids in an announcement, say) are NULL.
    """
    maturity = bill.get("maturity_date")
    conn.execute(
        """INSERT INTO bill_auctions (auction_date, isin, kind, tenor_days,
                                      maturity_date, settlement_date, offered_lkr,
                                      bids_lkr, accepted_lkr, way_pct,
                                      previous_way_pct, raw_ref)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(auction_date, isin, kind) DO UPDATE SET
               tenor_days       = excluded.tenor_days,
               maturity_date    = excluded.maturity_date,
               settlement_date  = excluded.settlement_date,
               offered_lkr      = excluded.offered_lkr,
               bids_lkr         = excluded.bids_lkr,
               accepted_lkr     = excluded.accepted_lkr,
               way_pct          = excluded.way_pct,
               previous_way_pct = excluded.previous_way_pct,
               raw_ref          = excluded.raw_ref""",
        (auction_date, bill["isin"], kind, bill.get("tenor_days"),
         maturity.isoformat() if maturity else None, settlement_date,
         bill.get("offered_lkr"), bill.get("bids_lkr"), bill.get("accepted_lkr"),
         bill.get("way_pct"), bill.get("previous_way_pct"), raw_ref))


def clear_bill_auction(conn, raw_ref):
    """Forget what a previous parse of this bill document wrote."""
    conn.execute("DELETE FROM bill_auctions WHERE raw_ref = ?", (raw_ref,))
    conn.execute("DELETE FROM phase2_totals WHERE raw_ref = ?", (raw_ref,))


def record_file(conn, url, **fields):
    """Insert or update one row in `files`. Only the passed fields change.

    Called twice per file in practice: once after download (sha256,
    file_type, posted_date, downloaded_at) and once after parsing
    (report_date, parse_status, parse_note).
    """
    allowed = {"sha256", "file_type", "report_date", "posted_date",
               "downloaded_at", "parse_status", "parse_note"}
    unknown = set(fields) - allowed
    if unknown:
        raise ValueError(f"unknown files columns: {unknown}")
    conn.execute("INSERT INTO files (url) VALUES (?) ON CONFLICT(url) DO NOTHING", (url,))
    if fields:
        assignments = ", ".join(f"{column} = ?" for column in fields)
        conn.execute(f"UPDATE files SET {assignments} WHERE url = ?",
                     (*fields.values(), url))


def store_signal_stat(conn, key: str, value: float, n: int) -> None:
    """Record an empirical figure measured from the stored signals."""
    conn.execute(
        """INSERT INTO signal_stats (key, value, n, measured_at)
           VALUES (?, ?, ?, ?)
           ON CONFLICT(key) DO UPDATE SET
               value = excluded.value, n = excluded.n,
               measured_at = excluded.measured_at""",
        (key, float(value), int(n),
         dt.datetime.now(dt.UTC).isoformat(timespec="seconds")))


def signal_stats(conn) -> dict:
    """{key: {'value', 'n', 'measured_at'}} — empty before the first rebuild."""
    return {row["key"]: {"value": row["value"], "n": row["n"],
                         "measured_at": row["measured_at"]}
            for row in conn.execute("SELECT * FROM signal_stats")}


def lkr_from_millions(millions: float) -> int:
    """Rs. millions (as the sources report) -> integer rupees, exactly."""
    return round(millions * 1_000_000)
