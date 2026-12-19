# Where the edge is, and where it isn't

*Research note, 29 November 2026. Data: the PDMO's published quote sheets
and trade summaries, 1 December 2025 to 27 November 2026 (244 trading days,
59 bonds, 2,768 bond-days with an executed trade), plus 18 bond auctions,
52 Treasury bill auctions and the Central Bank's daily policy rates from
January 2024.*

## The question

Can a model built on the PDMO's public data beat the primary dealers? In
particular, is the Sri Lankan government bond market undeveloped enough that
there are mispricings or arbitrages to take simply by reacting faster?

## How each idea was tested

Most of what looks like an edge in this market fails one of three tests, so
every idea below had to pass all three:

1. **Scored on executed trades, not the screen.** The screen is the PDMO's
   quote sheet: the midpoint of the dealers' *average* buying and selling
   yields. Nobody is obliged to deal there, and (section 1) it runs about a
   day behind the trades. A signal that predicts the screen predicts a
   number, not a price.
2. **Out of sample.** Parameters were chosen on the first half of the year
   and judged on the second, or forecasts were made walk-forward using only
   what was published before the outcome.
3. **Net of the market and of costs.** A switch trade hedges the market, so
   a bond's move is measured against what every other bond did over the
   same days. Putting a switch on costs half the bid-offer on each leg:
   about 17bp on the quoted spreads, perhaps 5bp at the tightest executed
   levels.

## The findings

| Idea | Result | Verdict |
|---|---|---|
| Rich/cheap against the curve (the core book's z-scores) | Strong on the screen (rank correlation −0.3 with the next 10 days' quote moves, June–November). On executed trades, net of the market: **+0.2bp**, right 53% of the time, t 0.2 | Not an edge. Now said on the page |
| React faster: predict tomorrow's market from today's data | Executed yields have no day-to-day memory (autocorrelation +0.08). Every predictor did worse than "no change" out of sample | Not available from this data |
| The screen lags the trades | Today's screen move correlates **+0.56** with yesterday's trades; trades don't follow the screen (+0.05) | The real finding. See section 1 |
| Where a bond will actually deal | Quote plus recent trade gaps: **12.4bp** error against 26.0bp for the screen (built 16 November) | Edge kept: the `deal` column |
| Deal column: allow for the screen catching up | Take half the screen's move since a bond's last trade out of its gap: **11.95 → 11.92bp** with the trade file in, **15.45 → 15.22bp** a day behind (13.42 → 13.07 on the second half, chosen on the first) | Small gain, kept (December). See `signals/dealing.py` |
| Deal column: ignore far-off prints | Clipping a bond's own gap harder (10 to 30bp from the market) or dropping it: **12.0 to 13.6bp**, all worse than 11.95 | Rejected: costs more on ordinary days than it saves on rare blocks |
| Deal column: smooth bonds whose trades bounce | Average of the last 2 or 3 gaps: **13.4 and 14.3bp** | Rejected: the latest gap carries the news |
| Buy at auctions instead of the secondary market | Auctions clear **+1.0bp** from the bond's next trade (median, n 47, cheaper 51% of the time) | No discount. The "+20bp" against the screen is the lag again |
| Freshly auctioned bonds run cheap | 5bp on the screen; **1.5 to 3bp** on trades, t 0.5 to 1.1 | Small and unproven. Page wording corrected |
| Near-identical "twin" bonds | Deviations exceed one switch's cost on **0 to 3%** of days | No arbitrage |
| T-bills lead bonds | Correlations of +0.02, −0.14 and +0.19 at 3, 6 and 12 months: no consistent sign | No |
| Bonds lag a policy rate change | Trades moved **+37bp** and **+21bp** on the day of the two changes in the data; the screen moved −3 and +3bp, and moved the next day (+42, +11) | Two events: a description. The page now warns on decision days. See section 10 |
| Bonds lag the weekly bill auction | Bonds move with the bill result the week *before* (rank correlation **+0.39**). Trading them the bill's way after the result: **−2.9bp**, t −0.7, 42 auctions | No. The bills follow the bonds. See section 9 |
| Better curve models | Best alternative is 7 to 11% better on left-out bonds, and no better on trades | Production curve kept |
| Carry plus roll per year of duration | Rank correlation with realised return per duration +0.03 to +0.07, t under 0.5, sign flips between halves | Unconfirmed in one year |
| Risk off the screen | Executed yields move **1.7 to 2.1 times** as much as the screen | Screen-based risk understates it. Now on the page |

Short version: the trading market, meaning where bonds actually change
hands, is efficient with respect to everything the PDMO publishes, at the
horizons this data can test. Nearly every apparent mispricing was the
screen, not the market.

## 1. The screen is not the market

This one fact explains most of the rest.

Market-wide daily yield changes, median across bonds:

|  | lag 1 | lag 2 | lag 3 |
|---|---|---|---|
| screen, against its own past | **+0.35** | +0.16 | +0.09 |
| executed, against its own past | +0.08 | −0.02 | +0.10 |
| screen today, against trades yesterday | **+0.56** | | |
| trades today, against screen yesterday | +0.05 | | |

(n ≈ 200 days; correlations beyond ±0.14 are past chance.)

The screen follows the trades a day late and drifts in steps, which is why
its own changes look predictable. The trades don't follow the screen at
all. So anything forecast from the screen is a forecast of the screen
catching up, which nobody can trade. It also means the screen is
**smoothed**:

| horizon | screen sd | executed sd | ratio |
|---|---|---|---|
| 1 day | 6.5bp | 11.8bp | 1.8 |
| 5 days | 15.6bp | 32.5bp | 2.1 |
| 20 days | 32.9bp | 55.2bp | 1.7 |

(The 14 bonds that traded on at least 80 days, same bonds and days in both
columns.) Some of the one-day difference is trades landing on either side
of the spread, but over twenty days that accounts for a few basis points
and the gap is twenty. For a bond with about 6.5 years of duration, such
as the 10.85% 2036A, one standard deviation over a month is about 3.6
points per 100 on executed levels against 2.1 on the screen.

## 2. Rich/cheap signals

On the screen the core book's z-scores look like a strong signal. Ranked
against how far each bond's quote then moved relative to its neighbours,
the rank correlation over June–November is about −0.3 at ten days, with
t-statistics of 3.5 to 6. From December to May it is near zero.

Scored the way a switch would actually be traded, almost nothing is left.
Entry is the bond's next trade, exit its first trade ten or more days
later, and the result is the move against the curve net of every other
scored bond:

| z at the signal | capture | median | right way | n |
|---|---|---|---|---|
| \|z\| < 1 | +0.9bp | +1.3bp | 54% | 1,609 |
| 1 to 2 | −0.0bp | +0.8bp | 53% | 896 |
| 2 or more | +0.8bp | +2.0bp | 54% | 400 |

That is against costs of 5 to 17bp. Scoring the signal from trades instead
of quotes (a bond's last traded level against its own norm) looked far
better before the market was taken out, and the same after: +2 to +4bp,
not significant. The page now prints the executed figure beside the core
book, remeasured every night.

## 3. "React faster"

Three ways of being early were tested, all on executed yields:

* **Momentum or reversal in the market.** Tomorrow's and next week's
  executed moves were forecast from yesterday's trade moves, the past
  week's, screen moves, and the trade-versus-screen gap. All were walk-
  forward, and all were worse than predicting no change (out-of-sample R²
  −0.03 to −0.68). Direction was right 36% to 57% of the time.
* **T-bills leading bonds.** Bill trades are in the same file and trade
  more. The correlation of a day's bill moves with the next day's bond
  trades is +0.02 at 3 months, −0.14 at 6 and +0.19 at 12: no consistent
  sign.
* **Trades leading quotes.** Real and strong (section 1). It only pays
  against someone who deals at screen levels, and the dealers see the
  trades as they happen.

The publications arrive after the market has moved: the quote sheet around
1pm Colombo time, the trade summary that evening or the next morning. By
then the trades already reflect what they report. Being faster than the
*screen* is possible and is what the `deal` column does. Being faster than
the *dealers* needs data the dealers don't have first (see "What could
work").

## 4. Auctions

Against the screen, auctions look cheap: the weighted average yield came in
a median 20bp above the bond's quote the day before, in 80% of auctions.
Against the bond's own trades:

| auction yield less | median | mean | cheaper | n |
|---|---|---|---|---|
| the same day's trades | −1.0bp | −2.9bp | 30% | 47 |
| the bond's next trade | +1.0bp | +1.0bp | 51% | 47 |
| the deal level the evening before | +5.7bp | +13.1bp | 67% | 46 |

Auctions clear at the market. They do clear a few basis points above the
previous evening's dealing level, mostly in May–July 2026 when yields were
rising fast and every forecast was a step behind. 27 May looked like a
114bp concession until it became clear that yields rose about 150bp that
week. The auction matched the same day's trades.

After the auction, on executed trades, auctioned bonds sat 1.5 to 3.2bp
cheaper than their own pre-auction norm relative to other bonds over the
following month (t 0.5 to 1.1). The direction the screen shows (5bp), but
too small and too noisy to trade. The page's wording now says so.

What the model adds: announcements arrive two to four days ahead (13
October was announced on the 9th), so the page now lists any announced
auction with each bond's current dealing level, and says to bid where the
bond deals, not where the screen quotes it.

## 5. Arbitrage between near-identical bonds

Pairs maturing within about six months of each other were compared: 141
pairs, including seven same-coupon twins such as 9.00% 2033A/B and
10.75% 2028A/B. The spread between twins is stable (9.00% 2033A/B: −4.5bp
± 4.0; 10.75% 2028A/B: −2.2bp ± 7.3) and reverts within days. For those
seven, departures from the spread's own recent level bigger than one
switch's cost happened on 0 to 3% of days. Trades confirm the quoted spreads. The market is internally
consistent.

## 6. The curve itself

Seven curves were fitted to every day: Nelson-Siegel and Svensson, fitted
to yields (as production does) or as a zero-coupon curve fitted to prices
from each bond's cash flows, and with a liquidity term. Lambdas came from
the first half; scores are from the second (bp):

| model | left-out bond, median | left-out bond, RMS | trades, median |
|---|---|---|---|
| NS on yields (production) | 5.13 | 9.20 | 6.79 |
| Svensson on yields | 4.85 | 8.95 | 6.72 |
| NS zero curve (prices) | 5.29 | 9.47 | 6.93 |
| Svensson zero curve | 5.18 | 8.91 | 6.71 |
| NS + liquidity | 4.76 | 8.38 | 6.99 |
| Svensson zero + liquidity | 4.99 | 8.17 | 6.83 |

The best alternatives are 7 to 11% better at pricing a bond left out of
the fit, and none is better at explaining where trades printed, which is
what a relative-value call depends on. Not worth the change. Two things
the comparison showed about the market:

* Bonds nobody trades are quoted about **5bp rich** to the curve, and the
  busiest about 2bp cheap: the opposite of a liquidity premium, so stale
  marks rather than value.
* Most of each bond's distance from the curve is a fixed offset of its own
  (34% to 73% of the variance), which is why the page scores every bond
  against its own history.

The bond maths used for the price-based curves reproduces the PDMO's own
quoted prices exactly (clean, settled on the quote date, semiannual): median
error 0.0000 per 100. `research/curve_models.py` reruns the table.

## 7. Carry and roll

The page tells you to read carry plus roll per year of duration. Ranked
against the excess return each bond actually earned per unit of duration
over the next 20, 40 and 60 days, the rank correlation is +0.03 to +0.07
(t under 0.5), and its sign flips between the two halves of the year. One
year of a moving curve can't confirm it or rule it out. It stays on the
page as a description of what the curve pays for risk, not as a forecast.

## 8. A data error, fixed

The 29 January 2026 auction release wraps its yield label differently, and
the parser stored the accepted amounts as yields: 60,000%, 80,000% and
39,062%. The parser now reads it correctly (9.72, 10.92 and 11.08%),
rejects any "yield" outside 0 to 40%, and the database re-reads any
release stored with one, so the next nightly run repairs it.

## 9. Treasury bill auctions (added 29 November)

Bill auctions were the first item on the list below: weekly, public the
moment they print, and a plausible place for a slow market to lag. The
results and announcements are now in the pipeline (`bill_auctions`, from
December 2025): 52 auctions, 51 phase II notes, and one auction, 25
November 2026, where the PDMO accepted none of the bids.

The event is the bill move: each auction's yields less the previous
auction's, averaged over the 3-, 6- and 12-month bills. The response is
the median bond's change in executed yield over a window around it, in
trading days, with the auction on day 0:

| rank correlation of the bill move with bonds' move | executed | screen |
|---|---|---|
| the week before (−5 to −1) | **+0.39** (n 43) | +0.39 (n 50) |
| around the result (−1 to +1) | +0.39 (n 46) | +0.26 (n 51) |
| the week after (+1 to +5) | +0.07 (n 45) | **+0.25** (n 51) |

Bill yields follow the bond market. Bonds have usually moved before the
auction prints, the result lands with the move that's already happened,
and afterwards there is nothing left on trades. Positioning in bonds the
bill's way from the day after the result to a week after the auction
earned −2.9bp on average (right 50% of the time, t −0.7, 42 auctions with
a bill move), and +0.0bp without the May–June sell-off. The only thing
still moving afterwards is the screen, which is the one-day lag of
section 1 again.

How much the PDMO refuses tells the same story. In 23 of the 51 auctions
that sold it took less than 90% of what it offered. Bonds had risen a
median 2bp in yield in the week before those, against 0.5bp before a
filled auction, and were flat after.

The 25 November rejection fits that pattern, though one event proves
nothing. Executed yields rose a median 29bp in the week before, and most
of that was the Central Bank raising its policy rate 25bp on 20 November
(section 10): the 10.85%2036A went from 12.00% on 18 November to 12.38%
on the 23rd. The day after the rejection, trades were mixed: the median
bond 2.5bp lower, the 2036A at 12.29%, 9bp below its last trade, the
2030s a little higher.

The 12-month auction yield also checks the funding rate in section 7's
carry. It sat a median 2bp above the 12-month bill in the secondary
market the day before (0.6bp since July), so the two agree and the
funding rate is unchanged.

The page now shows the week's auction (yields, change, what was taken of
what was offered, any rejection) and the next one announced. It also
prints this test, remeasured nightly.

## 10. Central Bank policy rate changes (added 29 November)

The second item on the list below. The Central Bank's own site refuses
this pipeline (its CloudFront answers 403 to every data-centre request),
but its Economic Data Library publishes the Overnight Policy Rate (OPR)
and the corridor around it for every business day, and the pipeline now
reads it nightly (`pipeline/policy_rates.py`). A decision shows as a day
the rate changed; a review that held the rate leaves no trace.

Six changes since January 2024, two of them inside the bond data:

| change | rate | trades, day | screen, day | trades, next day | screen, next day | trades, week after |
|---|---|---|---|---|---|---|
| 26 May 2026 | OPR +100bp to 8.75% | **+37bp** | −3bp | +0bp | **+42bp** | +27bp |
| 20 Nov 2026 | OPR +25bp to 9.00% | **+21bp** | +3bp | +7bp | +11bp | not yet |

(median change in yield across the bonds that traded, or were quoted, on
both days; 3 to 6 bonds traded in each window.)

The Central Bank announces before the market opens, so the decision day's
trades already reflect it. The quote sheet published that afternoon does
not: it moved the next day, fully after the 100bp hike and by half after
the 25bp one. That is section 1's lag at its largest,
and a decision day is when it matters most. The `deal` column is built on
the screen, so it predates the decision too. The page now shows the policy
rate as a tile, the changes with the trades and screen beside them, and a
warning on the day of a change and the day after, while the screen is
still behind.

After the 100bp hike the market kept going: bonds traded another 27bp
higher over the following week. One event can't say whether that was
slow repricing or more news. Two changes in a year are a description, not
a test; the table grows with each decision, and
`python -m signals.validate` prints it.

The rate also explains the bill section's two big weeks. The 26 May bill
auction's 118 to 143bp jump came the day of the 100bp hike, and the
sell-off before the 25 November rejection followed the 20 November hike.

## What the model does now

* **`deal` column** (16 November): where each bond should actually trade,
  12.4bp out against 26bp for the screen. This is the one proven edge, and
  it is the answer to "react faster than the screen".
* **Tested on trades** (this note): the page prints what the rich/cheap
  ordering has been worth on executed trades, remeasured nightly, beside
  the core book. Today: +0.2bp, not a trade.
* **Risk from trades**: the page says how much the screen understates how
  far yields move.
* **Upcoming auctions**: listed as soon as they're announced, with dealing
  levels and how auctions have priced against the secondary market.
* **Bill auctions** (section 9): the week's result and the next auction,
  with the test of whether bonds follow them, remeasured nightly.
* **Policy rate** (section 10): the OPR as a tile, its changes with what
  trades and the screen did, and a warning on a decision day that the
  screen and the `deal` column predate it.
* **`python -m signals.validate`** reruns sections 1 to 4, 9 and 10:
  lead-lag, the on-trades test, screen-versus-executed risk, auction
  pricing, the bill-auction test and the policy-rate changes.

## What could work

None of this says an edge is impossible. It says this data doesn't contain
one. The places to look next:

1. **Data the dealers don't have first.** Weekly T-bill auction results
   are now in and tested (section 9): bonds don't lag them. Central Bank
   policy changes are in too (section 10). Trades react the same day and
   the screen a day later, but two changes are too few to test whether
   anything is left to trade after the first day.
2. **Intraday prices.** Dealer runs, broker screens, or exchange-traded debt
   on the CSE would let the model see the market as it moves, not a day
   later.
3. **Your own executions.** `python -m signals.fills` now measures them
   against the deal column, the screen and the day's executed trades. It
   reads them from a private file and prints locally, so neither the
   fills nor the results are in this public repository. More of them
   would pin down the real cost of dealing (the 5-to-17bp uncertainty
   above), which decides whether anything near the line is worth doing.
4. **Your positions.** With holdings entered, the page can mark them at
   dealing levels rather than the screen, and show risk on executed
   volatility.
5. **More history.** One year with one big regime (May–July). The signal's
   June–November strength on the screen is worth re-checking on trades as
   2027 comes in, and `validate` will show it if it starts to pay.

The practical edge from this year is discipline: deal off the `deal`
column, don't pay away 5 to 17bp switching on screen signals that haven't
made money on trades, bid at auctions at the market rather than expecting
a discount, and size positions on executed volatility.
