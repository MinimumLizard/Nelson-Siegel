# Nelson-Siegel — Sri Lanka government bond relative value

Ingests Sri Lanka PDMO secondary-market data — Treasury bond two-way quotes,
per-ISIN traded volumes, per-ISIN executed trades, and primary auction
results for bonds and for the weekly Treasury bills — plus the Central Bank's
policy rate, into a SQLite database (`pipeline/`), then fits a yield curve to
every day and measures how far each bond sits from it (`curves/`), and
ranks rich/cheap and switch candidates from those residuals (`signals/`).

**All three stages are complete** — data layer, curves, signals — and the
whole chain runs itself daily; see "The data updates itself" below.

These reports are ingested (details and quirks in
`docs/DATA_NOTES.md`):

| report | format | what it carries |
|---|---|---|
| Daily Summary Report | legacy Excel `.xls` (despite the URL) | per-bond PD two-way quotes: avg bid/offer price + yield |
| Outright Transactions Volumes | legacy Excel `.xls` | per-ISIN outright traded volume, Rs. mn |
| Secondary Market Trade Summary | PDF | per-ISIN executed trades: OHLC + wavg yield, volume, trade count |
| Treasury Bond Auction press releases | PDF | auction ISIN, series label, weighted average yield, amounts offered/bid/accepted |
| Treasury Bond issuance announcements | PDF | ISIN, series label, **date of issue, coupon payment dates, accrued interest**, amount offered — and which bonds are currently being auctioned |
| Treasury Bill auction results | PDF | weekly 3/6/12-month bills: ISIN, amounts offered/bid/accepted, weighted average yield this auction and last; the phase II follow-up; outright rejections |
| Treasury Bill issue announcements | PDF | the next bill auction: ISINs, amount offered per bill, auction and settlement dates |
| Central Bank policy rates (CBSL Economic Data Library) | HTML table | the Overnight Policy Rate and the corridor around it (deposit and lending facility rates), each business day from January 2024 |

The archive reaches back to **1 Dec 2025** (the site publishes nothing older
under these sections). A full backfill on 2026-09-18 ingested **631 files**
with zero parse failures: 59 bonds, 9,800 daily observations and 3,000
executed-trade rows spanning 2025-12-01 to 2026-09-18.

### One known gap

The quote sheet identifies bonds only by a series label ("10.00%2030A"),
never by ISIN. The auction documents print that label beside its ISIN, so
quotes are resolved by label where one covers the bond and by maturity date
otherwise. The series letter is not printed consistently between sources —
an announcement said "11.20%2033" for the bond the quote sheet calls
"11.20%2033A" — so a letter-insensitive match is tried before falling back
to maturity, used only where it resolves to exactly one bond.

The rest cannot be identified from any published source. Their ISINs cannot
be synthesised either: the quote sheet's tenor column agrees with the tenor
encoded in real ISINs only 33 times out of 44, so a quarter of synthesised
ISINs would be wrong, and a wrong ISIN silently attributes one bond's
history to another.

They are still priced, though, and throwing them away cost the curve its
entire long end. So a bond the releases never name, but which carries a real
two-way quote (single coupon, 18–30bp wide), is keyed on **its own cash
flows** instead — `SYN:<maturity>:<coupon>`, a form that cannot be mistaken
for an ISIN. A wrong key there can only split one bond into two, never merge
two into one, and a split loses history where a merge corrupts it.

That admits 8 bonds a day and takes the curve from **45 bonds ending at 12.9
years to 53 ending at 18.4**, at a cost of 0.1bp in fit. The 38 rows still
left out are the 2023 restructuring block — step-coupon and sub-1% bonds
posted at an administered 13.00/12.00 every day, 100bp wide. Each file's
`parse_note` records the split, so what is in and what is out stays visible.

## The data updates itself

A scheduled GitHub Action (`.github/workflows/daily-update.yml`) runs twice a
day on GitHub's own servers, at 20:00 and 02:00 UTC (GitHub starts scheduled
runs hours late, so the second bounds the delay): it fetches whatever the
PDMO has published since the last run, parses it, refreshes the watched
bonds' charts and commits the result back to this repository. Nothing needs
to be running on your machine.

The last step fails the run if the newest quote sheet or trade summary that
actually parsed is more than 8 days old (`pipeline/freshness.py`). Every
other failure was already loud; that one, the PDMO going quiet or a link
label changing so a report is skipped, used to finish green.

Each run also leaves `data/reports/signals.txt` — the day's core book as
plain text — so the current state can be read straight from the repository
without running anything.

That is why `data/sgcp.sqlite` and `data/reports/*` are committed here
(unusual for a database, deliberate in this case): the Action's runners are
wiped after every job, so the repository itself is where the accumulated
data lives. Cloning gives you current data immediately — the setup below is
only needed to run the pipeline yourself or to extend it.

A day with nothing new (weekend, public holiday) simply makes no commit. To
run it on demand, open the repository's **Actions** tab, pick **Daily PDMO
update**, and press **Run workflow**.

## The dashboard page

`python -m dashboard.build` writes **`docs/index.html`**: a self-contained
page — inline SVG chart, no external requests — showing the day's fitted
curve with the core book drawn solid against the rest of the market, then
the core book in full with its auction cycle, the off-the-run bonds that
still trade, and the switch candidates with their costs. The daily Action
rebuilds and commits it, so it stays current on its own.

It is published as a web page at

**<https://minimumlizard.github.io/Nelson-Siegel/>**

and refreshes every day. (GitHub Pages paths are case-sensitive, so the
capitals matter.) It is served by GitHub Pages from **Settings → Pages →
Source: Deploy from a branch → Branch: `main`, folder: `/docs`**; the file
also opens fine straight from disk in any browser.

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## Commands

```bash
python -m pipeline.backfill                    # download + parse the whole archive (~25 min first run)
python -m pipeline.update                      # fetch only what's new (daily use)
python -m pipeline.report --isin LKB00934F154  # one bond's yield/volume history + chart

python -m curves.fit                           # fit any day that has no curve yet
python -m curves.fit --date 2026-08-28 --plot  # one day, with a chart
python -m curves.fit --calibrate               # re-choose lambda, then refit all

python -m signals.run                          # rebuild rich/cheap + switch signals
python -m signals.report                       # today's ranked candidates vs costs
python -m signals.validate                     # does each signal pay, on the screen and on trades?
python -m signals.fills                        # your own fills vs the deal column (private/fills.csv)
python research/curve_models.py                # seven yield curves, scored out of sample

pytest                                         # offline: runs against committed fixtures

# diagnostics used to design the parsers; still handy when the site changes
python -m pipeline.inspect_samples --list 2026
python -m pipeline.inspect_samples --list-extra bond_auction_2026
python -m pipeline.inspect_samples --download <url>...
python -m pipeline.inspect_samples --dump data/samples/*
```

### Your own fills (kept out of this repository)

`python -m signals.fills` tests the `deal` column against the trades you
actually did. For each dealer fill it shows the deal level and the screen
from the evening before and that day's executed trades in the same bond.
It then splits the gap in two: what you paid against the day's average
trade, and how far the deal column missed the market that day. Auction
fills are measured against the auction's weighted average; forwards are
listed but not compared, because their yield includes the financing.

This repository and its page are public, so the fills never go into
either. Keep them in `private/fills.csv` in your own copy (git ignores
`private/`), or point `--csv` anywhere else. The results print to your
terminal and nowhere else. The CSV format is at the top of
`signals/fills.py`.

## Data flow and layout

```
treasury.gov.lk index pages ──> data/raw/YYYY/<uuid>.{xls,pdf}   (immutable cache)
                                      │
                                      ▼  xlrd / pdfplumber parsing (repeatable)
                                data/sgcp.sqlite
                                      │
                                      ▼  curves/ (reads only the database)
                     one Nelson-Siegel fit per day + residuals
                                      │
                                      ▼  signals/ (reads only the database)
                       rich/cheap z-scores + switch candidates
```

* Every file is cached on disk before parsing; parsing is always repeatable
  from the cache and never mutates raw data.
* Downloads are sequential, ~1.5 s apart, with retries + exponential backoff
  and an honest User-Agent (`pipeline/fetch.py`).
* Re-running backfill is idempotent: cached files are not re-downloaded and
  parses overwrite themselves cleanly.
* A file that cannot be parsed is recorded as `parse_status='failed'` (with
  a one-line reason) in the `files` table and never stops a run.
* The site sometimes answers with a firewall challenge (HTTP 307 and a
  JavaScript page) rather than the report. `fetch.polite_get` refuses to
  return that as content, and an index page that parses to **zero** entries
  counts as a failure rather than as "no news" — a run must never report
  success having quietly fetched nothing.
* Traded volume is published twice, by two files, **two business days
  apart**: the volumes file dates from a remaining-years column quoted to
  T+2 settlement, the trade summary dates to the trade. Everything
  downstream uses the trade summary; see `docs/DATA_NOTES.md`.

## Database schema

Conventions: dates are ISO-8601 strings, yields are **percent per annum**
(9.32 means 9.32%), prices are per 100 face, LKR amounts are **integer
rupees**.

* **bonds** — one row per instrument ever seen: `isin` (PK), `coupon_pct`,
  `maturity_date`, `tenor_years` (decoded from the ISIN), `first_seen_date`,
  `notes` (holds the full step-coupon label, e.g. `12%9%2027A`, for the
  2023-restructuring bonds).
* **observations** — one row per bond/date/source: `obs_date`, `isin`,
  `source` ('pdmo_daily' | 'auction' | 'fct_quote'), `bid_yield`,
  `offer_yield`, `mid_yield`, `bid_price`, `offer_price`, `volume_lkr`,
  `executable` (0/1, default 0 — PD averages are indicative), `raw_ref`.
  For `pdmo_daily`, quotes and volume arrive in different files and merge
  into the same row via partial upserts.
* **trade_summary** — executed trades (bills and bonds): `obs_date`, `isin`,
  `security_type`, `open/high/low/close/wavg_yield`, `volume_lkr`,
  `n_trades`, `raw_ref`. Kept separate from `observations` because its
  OHLC shape fits no other source.
* **fills** — own executions, loaded manually later: `fill_date`, `isin`,
  `side`, `yield`, `clean_price`, `dirty_price`, `face_lkr`, `counterparty`,
  `deal_ref`.
* **auctions** — primary auction / issuance-window results: `auction_date`,
  `isin`, `kind`, `settlement_date`, `way_pct`, `offered_lkr`, `bids_lkr`
  (bids ÷ offered = bid-to-cover), `accepted_lkr`. Bonds only.
* **policy_rates** — the Central Bank's rates, one row per business day:
  `obs_date`, `opr_pct` (Overnight Policy Rate, from 27 November 2024),
  `sdfr_pct` and `slfr_pct` (the corridor's floor and ceiling),
  `fetched_at`. Decisions are read as the days these change.
* **bill_auctions** — Treasury bill auctions, one row per bill per stage:
  `auction_date`, `isin` (LKA…, encodes tenor and maturity), `kind`
  ('announced' | 'auction' | 'phase2'), `tenor_days`, `maturity_date`,
  `settlement_date`, `offered_lkr`, `bids_lkr`, `accepted_lkr`, `way_pct`,
  `previous_way_pct`. An auction where every bid was rejected is stored
  against the bills its announcement offered, with `accepted_lkr` = 0. A
  phase II note prints only its total, so `accepted_lkr` there is set only
  for a single bill or a phase II that raised nothing.
* **phase2_totals** — the second round of an auction, one row per release:
  `raw_ref`, `market` ('bill' for a bill auction's phase II, 'bond' for a
  bond auction's issuance window), `auction_date`, `raised_lkr` (all its
  bills or bonds together; 0 when nobody took it up), `subscribed_lkr`
  (what dealers asked for, when printed). It can be most of a week's
  borrowing: Rs 37.9bn on 2 December 2026 against Rs 6.1bn at the auction.
* **curve_fits** — one fitted curve per day: `beta0` (long-run level),
  `beta1` (slope; `beta0+beta1` is the short end), `beta2` (curvature),
  `lambda_years`, `n_quotes`, `rmse_bp`, and the daily honesty check
  against bonds that traded: `n_trades`, `trade_rmse_bp`, `trade_bias_bp`.
* **curve_residuals** — how far each bond sat from the curve:
  `obs_date`, `isin`, `source` ('quote' = in the fit, 'trade' = held out),
  `tau_years`, `observed_yield`, `fitted_yield`, `residual_bp`, `weight`.
  **Sign convention: positive means the bond yields more than the curve
  says it should — i.e. cheap.** This table is what the signals stage will
  consume.
* **curve_spreads** — the curve's shape: `obs_date`, `pair` ('2s5s',
  '2s8s', '2s10s', '2s12s'), `spread_bp` (long point less the 2-year),
  `curve_only_bp` (the same from the fitted curve alone), `mean_bp`,
  `sd_bp`, `zscore` against its own trailing window, `cost_bp`. Written by
  `signals.run`; see "Curve shape" below.
* **files** — download/parse provenance: `url` (PK), `sha256`, `file_type`,
  `report_date`, `posted_date`, `downloaded_at`, `parse_status`,
  `parse_note`.

### Which date is which?

A report published Monday 31.08 carries quotes *for* 31.08 but transaction
data *for* Friday 28.08; the volumes file listed on the same index row is
also for 28.08. The pipeline therefore keys quotes by the report's own
`REPORTING DATE` and volumes by a date **derived from the data**
(`maturity − remaining_years × 365`, exact by construction), because the
files' free-text titles contain typos and mixed date orders. "Amended"
reports are complete replacements: files are ingested oldest-posted first,
so the amendment simply overwrites.

### What a "quote" actually is

The daily summary's columns are labelled **average buying price** and
**average selling price**. So a quote is already an average across primary
dealers, and the mid this project fits is then the midpoint of those two
averages. It is indicative: nobody is obliged to deal there, which is why
`observations.executable` is 0 for every `pdmo_daily` row and 1 only for
auction yields.

Executed levels sit well above it, consistently and per bond:

| | quote mid | traded | gap |
|---|---|---|---|
| 11.70%2034A, 15 Sep | 11.71% | 12.02% | +31bp |
| 10.75%2034A, 15 Sep | 11.68% | 12.14% | +46bp |
| 10.25%2034A, 17 Sep | 11.77% | 12.19% | +42bp |

On 2026-09-17 every bond that traded went through above its quote mid, from
+14bp to +41bp. So the core book carries **both** numbers: `quote` for the
screen and `traded` for where the bond last actually changed hands, with the
age of that print. Reading the curve alone tells you where dealers are
showing, not where you can get filled.

## The curve

One Nelson-Siegel curve is fitted per day, on the dealers' quote **mids**,
each weighted by **1/spread²** — the bid-offer spread is the dealers' own
statement of how sure they are, and the median spread is about 16bp while
the tail reaches several hundred. Step-coupon restructuring bonds are
excluded: their quotes look administered, and a stepped cash flow is not
comparable with a fixed-coupon bond on one yield axis.

**Executed trades are deliberately held out of the fit.** Quotes cover
44–46 bonds every business day spanning about 1 to 13 years; trades cover
around 11 a day (as few as 2) and typically reach neither the short end
nor past 10 years, so a trade-fitted curve would extrapolate at both ends
and lurch as the traded set changed — which a residual signal would read
as bonds turning rich and cheap overnight. Trades are instead compared
against the finished curve, giving an out-of-sample error (median 20.5bp)
and a measured quote-to-trade gap each day — see "Where trades actually
print" below, because that gap turns out to move far more than it looks.

**Lambda is calibrated once over the whole sample (2.82 years) and then
held fixed**, rather than refitted daily. Refitting it daily fits 0.2bp
better and costs far more than that: it pinned lambda at the top of the
search range on 29% of days, where the slope and curvature factors go
nearly collinear over the maturities actually observed, swinging the
"long-run level" beta0 between 2.4% and 14.6% and moving it by up to
6.9pp overnight.

The same argument decides *which* fixed lambda. The error-minimising value
on the current cross-section is 4.72y, and it is not the one used, because
minimum error is the wrong objective here:

| lambda | median RMSE | beta0 range | largest 1-day move |
|---|---|---|---|
| **2.82y** (used) | 9.74bp | 11.81–14.37 | 0.87pp |
| 4.00y | 9.71bp | 11.47–14.99 | 1.44pp |
| 4.72y (grid min) | 9.62bp | 11.15–15.30 | 1.83pp |

Paying a percentage point of parameter stability for a tenth of a basis
point is a bad trade when the whole purpose of a fixed lambda is that beta
means the same thing on every date. `calibrate_lambda` therefore takes the
**smallest** lambda whose pooled error is within 2% of the best — which on
this sample independently returns 2.82y, the value chosen back when the
curve stopped at 13 years.

Typical fit quality: **9.7bp** median weighted RMSE across 53 bonds a day.

## The signals

A bond's raw distance from the curve is not a signal. Most of that
variation is cross-sectional — some bonds simply sit persistently cheap and
would flag every single day. Measured now, the residual spread across bonds
within a day is 11.0bp against 7.6bp for a typical bond's own residual, a
ratio of 1.5x. So each bond is scored against **its own** trailing 60-day
window, which is the question a switch trade actually asks.

That ratio used to be quoted as 41.6bp against 7.5bp, and it is worth saying
plainly that the case is weaker than that made it sound. The cross-sectional
figure collapsed when the curve gained its long end and started fitting
properly: a smaller residual is the fit doing its job. Demeaning each bond
still helps, because a persistently cheap bond should not flag every day,
but it is a 1.5x effect rather than a 5x one.

**The window excludes the day being scored**, so no z-score has seen the
value it scores and the stored history stays usable as a backtest.

Switch candidates apply the same idea to a pair of bonds: the spread
between their residuals, z-scored against its own history. Positive means
the first leg has become unusually cheap against the second. For ordinary
paper a pair has to mature within two years, otherwise the "switch" is
really a bet on the shape of the whole curve — but bonds that have been
auctioned pair with each other across the entire curve, because that is how
a benchmark book is actually traded.

### Three tiers: the core book, also trading, the wider market

Ranking on z-score alone **selects for the wrong bonds**, and this was a real
defect until it was measured. An illiquid bond is quoted from stale marks
that jump when they are finally refreshed, so its residual moves in steps
and its z-score is large; a liquid benchmark is quoted continuously and
barely moves, so it never reaches the top. Before the fix the cheap list was
headed by bonds that had traded on 1 to 5 of the previous 60 days, while the
single most-traded bond in the market — Rs 80bn over 60 days — did not appear
at all.

Bonds are therefore sorted into three tiers (`signals/liquidity.py`), and
the report and the dashboard both lead with the first:

| tier | test | what it is |
|---|---|---|
| **core** | auctioned in the last 120 days **and** traded on ≥ 8 of the last 60 | the current benchmarks — the paper the PDMO is issuing now and dealers make real prices in |
| **active** | traded on ≥ 10 of the last 60 days | off the run, but liquid enough to act on |
| **wider** | everything else quoted | fitted into the curve, not listed as a signal |

Note the asymmetry: the wider market stays **in the curve** — dropping it
would leave too few points to define the shape — while being demoted in the
**signals**. The broad universe is the measuring stick; the core book is
what you trade. Switch candidates require **two core legs**, since a pair is
only a trade if you can deal in both sides.

The core book is printed in full rather than trimmed to its cheap and rich
extremes: it is only ever a handful of bonds, and a benchmark sitting
mid-pack is information too. Every row carries turnover, days traded, days
since the bond was last auctioned and the bid-to-cover it met there.

Tradeable bonds that do not yet have 30 days of residual history — which is
exactly what a freshly auctioned benchmark looks like — are named separately
with the history they do have, rather than silently dropped.

### Executed marks are carried forward, labelled

Because the trade file lags, the newest day usually has no executed trades,
and the chart used to show none at all on exactly the day a reader opens.
Each bond's last known print is now carried forward as a **hollow** diamond,
tipped with its own date and age, beside the solid diamonds of that day's
own trades. Past ten days a print is dropped rather than carried: that is a
bond not trading, not a file running late.

### The two feeds run on different clocks

A day's quotes publish the same evening; its executed trades publish a day
or more later, and that has stretched to three. So the trade feed's most
recent days are structurally blank, and counting them as zero understates
every bond against tier thresholds that are hard cutoffs.

`signals/liquidity.py` therefore windows the feeds separately: auction facts
anchor to the scoring date, trading facts to the last day whose trade file
has actually published. Both surfaces name both dates rather than letting
the columns look like they share one. A seven-day cap stops the anchor from
freezing a dead feed into permanent liquidity. Details and the measured
effect, which is small and confined to the live reading, are in
`docs/DATA_NOTES.md`.

### The auction cycle

Testing the 15 auctions in this data for the classic pre-auction concession
found the **opposite** pattern. Bonds do not cheapen going in (+0.5bp on
average over the ten days before, which is nothing); they cheapen **after**
and stay cheap — about **+5.4bp** versus their own norm over the following
fortnight, fading to +1.9bp by 15–30 days as the new supply is distributed.
`python -m signals.validate` prints this table, so it can be re-checked as
history grows.

So the reports mark `post_auction` for 14 days after a sale and show
`days_since_auction` on every core row, which lets a reading be judged
against where the bond sits in its cycle: a benchmark showing +5bp cheap a
week after its auction is closer to normal than the number alone suggests.

On 47 events across 16 auction dates this is **suggestive, not
established**, and 6bp sits below a typical 16bp bid-offer — it is
context for a decision, not a trade on its own.

### Where trades actually print

Nobody deals at a quote mid, and the gap between the screen and an executed
trade is not a constant to subtract. Over 2,077 bond-days that both quoted
and traded, the monthly median gap ran:

| | | | |
|---|---|---|---|
| 2026-02 | +0.8bp | 2026-06 | **+51.9bp** |
| 2026-03 | +15.2bp | 2026-08 | −3.6bp |
| 2026-05 | +20.6bp | 2026-09 | −6.6bp |

Early June printed +100 to +134bp market-wide, across 25 of the 31 bonds
that traded, decaying over a fortnight — dealer screens lagging a fast move.
Right now the gap is **negative**, so the whole-sample average of about
+16bp is not merely imprecise, it has the wrong sign for this regime.

The estimate is therefore taken over a **20-day trailing window**, chosen by
out-of-sample error on predicting each day's realised gap:

| window | mean abs error |
|---|---|
| all history | 18.1bp |
| 120 days | 18.0bp |
| 60 days | 16.5bp |
| **20 days** | **13.0bp** |

It is **not** bucketed by tenor, though the whole-sample split looks
convincing (+17.6bp at 0−2y against +8.3bp at 7−10y). Bucketing loses out of
sample: predicting a bucket's next-quarter gap from its own past gives
10.9bp of mean absolute error against 9.2bp for the blended past. The
market-wide level swings by 50bp while the tenor spread is worth about 9bp,
so slicing adds more estimation noise than the structure removes — and the
front-end-is-wider ordering itself reversed in one of the four quarters.
`python -m signals.validate` prints both tables.

The gap does **not** bias a z-score: each bond is measured against its own
trailing mean, so any offset that is stable for that bond divides out. What
it does change is the yield you actually buy at, which is where carry
starts.

### The dealing level: where a bond should actually trade next

That 20-day window was only ever tested against longer ones. Against
shorter ones it loses badly, because the gap moves in days: +25bp on
8 October, −25bp on 5 November. `signals/dealing.py` forecasts each bond's
next dealing yield as its quote plus a blend of **the market's gap over the
last 2 trading days** and **the bond's own last gap**, which counts in full
if the bond traded on the latest day and half as much for every 2 trading
days since. It is the `deal` column on the page and in `signals.txt`.

Walk-forward over 1,856 bond-trades, each forecast using only quotes and
trades from before the trade it is scored against:

| forecast of tomorrow's executed yield | mean abs error | half within |
|---|---|---|
| the screen (quote mid) | 26.0bp | 18.7bp |
| quote + 20-day market gap (the old rule) | 21.0bp | 14.2bp |
| quote + 2-day market gap | 14.8bp | 10.0bp |
| **blend with the bond's own last trade** | **12.4bp** | **7.7bp** |

It holds on each half of the history separately (15.0bp against 24.9bp,
then 10.1bp against 17.6bp), and when the trade file is a day behind it
still scores 16.0bp against 21.6bp. A fitted regression on the same inputs
did worse out of sample than the fixed rule, so the rule stayed simple.
`python -m signals.validate` reruns all of it, and the error bands printed
on the page are remeasured on every rebuild.

The 20-day figure is still shown, as the slower background. Carry is
entered at the market's 2-day gap, the same for every bond, so that a
bond's own noisy last print cannot reorder the per-duration column.

Two things this is **not**. It is where the day's trades should average,
not a price a dealer must show. And it is not a view on where yields go:
quotes do tend to follow trades (after trades printed 15bp or more above
the screen, quotes rose an average 8bp over the next five days, 73% of the
time, against no drift otherwise), but a fitted forecast of that did worse
than "no change" out of sample, so nothing on the page uses it.

### What the screen's signals are worth on trades

`docs/RESEARCH.md` tests every idea for an edge in this data against
executed trades, out of sample and net of costs. The short version: the
screen runs about a day behind the trades (a day's screen move correlates
+0.56 with the previous day's trades; trades don't follow the screen), and
nearly every apparent mispricing was the screen catching up. Scored on
trades and net of the market, the core book's rich/cheap z-score has been
worth +0.2bp over ten days. Executed yields also move 1.7 to 2.1 times as
far as the screen, so risk measured off the screen understates it.
`signals/executed.py` remeasures both every night and the page prints them
beside the core book.

### Auctions

The PDMO announces auctions two to four days ahead. The page lists an
announced auction with each bond's dealing level until its result arrives
(`signals/auctions.py`). Against the screen, auctions look 20bp cheap;
against the bond's own next trade they clear at the market (median +1bp, 47
bond-auctions), so there is no discount for buying at the auction rather
than in the secondary market that day.

### Treasury bill auctions

Every week the PDMO auctions 3-, 6- and 12-month bills. The page shows the
latest result (yields and their change, what was taken of what was
offered, and an outright rejection when there is one, as on 25 November
2026) and the next auction announced (`signals/bills.py`). Tested as a
signal for bonds, it isn't one: bonds move the bills' way in the week
*before* the auction (rank correlation +0.39), and trading them the bills'
way after the result has made −2.9bp (t −0.7, 42 auctions). The bills
follow the bond market. The test is remeasured nightly; see
[docs/RESEARCH.md](docs/RESEARCH.md), section 9.

### The Central Bank's policy rate

The page shows the Overnight Policy Rate as a tile, lists its changes
with what bonds did around each, and the report prints it beside the
bills (`signals/policy.py`). On the two changes inside the bond data
(+100bp on 26 May 2026, +25bp on 20 November 2026), executed trades moved
+37bp and +21bp on the day while the PDMO quote sheet barely moved until
the next. So on the day of a change and the day after, the page and
report warn that the screen and the `deal` column predate it.

The rates come from the CBSL's Economic Data Library
(`pipeline/policy_rates.py`), because cbsl.gov.lk itself refuses
requests from data centres. The nightly update fetches them after the
PDMO files; if the library is unreachable the run carries on, and the
freshness step prints a note once the newest rate is more than 8 days
old. Only changes are visible: a review that held the rate leaves no
trace in the daily series. See [docs/RESEARCH.md](docs/RESEARCH.md),
section 10.

## Curve shape: 2s5s, 2s8s, 2s10s, 2s12s

Everything above is one bond against the curve. These are the curve
itself: the yield at 5, 8, 10 and 12 years less the yield at 2.
"2s10s" ("twos tens") is the usual one-number summary of how steep a
curve is — how much more the market asks to lend for ten years than for
two. Wide is steep, near zero is flat, negative is inverted. The other
three ask the same question at other points, which shows WHERE along the
curve a steepening or flattening is happening.

Each point is the fitted curve **plus** the average residual of the bonds
quoted near that maturity (`signals/curve_shape.py`). The curve alone is
not enough: with three parameters it cannot bend to follow a kink, and in
April-May 2026, when the bonds near 2 years sat 16-18bp cheap to it and
those near 5 years 15-16bp rich, its own 2s5s read about 30bp steeper than
any pair of actual bonds did. Both are stored, so the difference can be
checked.

**It is context, not a trade signal.** Tested as one — enter the day after
a spread sits 1.5 sd from its own 60-day norm — only 2s5s came back
clearly more than a random walk with the same daily moves would, about
5-6bp over 5-10 days, against roughly 16-18bp to cross the bid-offer on
both legs. 2s8s was borderline at five days; 2s10s and 2s12s could not be
told from chance. `signals.report` and the page print the measured figure
and the cost beside each spread, and `python -m signals.validate` reruns
the test against random walks as history grows.

## Carry

The relative-value signal asks whether a bond is mispriced against the
curve. For a book that buys bonds with borrowed money and holds them, the
first question is instead what the position earns just by existing:

* **carry** — the bond's yield less the cost of funding it
* **rolldown** — the price gain as the bond ages down a sloped curve, with
  the curve itself unchanged

Both are known at the outset, unlike a reversion that may not arrive. On the
core book they range over 147bp while the whole spread of relative-value
dislocations is 19bp, so on that comparison carry does about eight times the
work.

**But ranking on carry is a trap, and the number says so.** Across the same
book, carry plus rolldown correlates **+0.995 with duration** — "buy the
most carry" means "buy the longest bond", which is a view on the curve
rather than a choice between bonds. Divide by duration and the ordering
reverses (−0.98). The report therefore leads with **carry per year of
duration**, and on 2026-09-02 that column reads 46 to 50bp across all nine
core bonds: the curve is charging about the same for every year of risk on
it, and duration-adjusted carry does not discriminate between them today.

Funding is the **12-month Treasury bill plus 5bp**, taken from executed bill
trades in this same data (`security_type='Tbill'`, ISINs decoded by
`pipeline/isin.py`). Bills near the one-year point print on about half of
all days and usually one at a time, so prints are volume-weighted over a
short trailing window rather than taken from the latest day alone. Nothing
uses a rate from after the day being scored.

**Tax is not modelled.** Coupon income and price accretion are usually taxed
differently, and the split does vary here — the 2037 at 92.8 earns 97% of
its return as coupon, the 11.00%2030A at 101.5 earns 104% and gives some
back in price. But the whole core book sits within about 8 points of par, so
a 10-point wedge between the two rates moves the ranking by roughly 3bp a
year, which is inside the noise on everything else. It is left out rather
than guessed at.

### Does it work?

`python -m signals.validate` measures it. On this sample the residuals
mean-revert with an **AR(1) of 0.89, a half-life of about 5.7 days**, and
the relationship is monotone across every z bucket at 5, 10 and 20 days:

| signal | 10-day capture | right direction |
|---|---|---|
| single bond, \|z\| > 2 | 5.6bp | 70% |
| switch pair, \|z\| > 2 | 6.9bp | 69% |
| switch pair, \|z\| > 3 | 13.4bp | 81% |

**Every figure on this page is as of 2026-09-18 and moves when the model
does.** They are printed by `python -m signals.validate`, which is the
source; this table is a copy and copies go stale. The switch-pair numbers in
particular are no longer pasted into the code — `signals.run` measures them
on each rebuild and the report reads what it stored, because the previous
hard-coded pair was measured on a 45-bond curve and was still being printed
after the curve grew to 53.

**Read those against costs before trading.** The median bid-offer is 16bp,
so crossing both legs of a switch costs more than a \|z\|>2 signal has
historically returned. `signals.report` therefore prints the cost beside
every candidate and labels it "below costs" when it does not clear —
which, on a typical day, most do not. The realistic use is ranking and
timing trades you were going to do anyway, not a standalone strategy.

Quotes wider than 50bp are hidden from the report entirely: they are not
dealable prices, and they would otherwise top the cheap list every day.

Caveat worth repeating: this is one 9-month sample in one regime, measured
in-sample. It is evidence the mechanism works, not an estimate of what it
would pay.

## Out of scope

Any UI. `pipeline/indicators.py` remains a stub.
