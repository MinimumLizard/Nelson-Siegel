# Your own book: value, risk, carry and P&L

Everything else in this repository describes the market. `book/` describes
a position in it: what it is worth at dealing levels, how much a curve move
costs, what it earns a year at an unchanged curve, and why it made or lost
money between two days. It is the fourth item on the "What could work" list
in `docs/RESEARCH.md`.

**Your positions never enter this repository.** The repository and its page
are public, so they live in `private/positions.csv` in your own copy
(`private/.gitignore` keeps everything in that folder out of git; a test
checks it) or wherever `--csv` points. `book/` reads the database and never
writes to it, the page or the docs: results print to your terminal only.

## The positions file

The figures below are made up.

```
bond,face_lkr,rate_pct,mark_pct,note
11.50%2032A,80000000,,,
LKB00530H016,60000000,,11.25,a counterparty's mark
REPO,-100000000,9.50,,
CASH,20000000,8.75,,money market fund
```

* `bond`: an ISIN, a series label as the quote sheet prints it, `REPO` or
  `CASH`.
* `face_lkr`: face in rupees; negative is short. For `REPO`, the cash
  borrowed, negative. For `CASH`, the money held, positive.
* `rate_pct`: the repo rate, or what the cash earns.
* `mark_pct`: optional, your own yield for a bond line.
* Amounts may carry commas and `Rs`. A row that cannot be read, or a bond
  the database does not know, stops the run and names the row.

## Commands

```bash
python -m book.risk                                  # newest day, deal levels
python -m book.risk --date 2026-12-16 --mark screen  # or --mark curve
python -m book.pnl                                   # newest day against the one before
python -m book.pnl --from 2026-11-18 --to 2026-12-18
```

## What `book.risk` prints

* **Each line** at its mark (`deal` by default: where the bond is expected
  to trade next, 12.4bp out on average against 26bp for the screen), beside
  its screen and fitted-curve yields, clean price, value, duration and DV01.
* **The book's value** at that mark and at the screen, and the difference.
* **DV01**, rupees lost for a 1bp rise: in total, by maturity bucket, and
  by curve factor (level, slope, curvature).
* **Scenarios**, by full repricing on real cash-flow dates: parallel moves
  of 25, 50 and 100bp each way; a 2s10s steepener and flattener; a front-end
  hike; a belly move; a one-standard-deviation 20-day move as executed
  trades have moved (the screen shows about 60% of it); and the worst
  20-day move the fitted curve has made in the data, replayed on today's
  book. Shaped moves go through the curve's own factors, so they bend the
  way this curve can.
* **Carry over a year** at an unchanged curve: yield on dirty value (coupons
  plus the pull to par), roll down the curve, less funding. With no REPO or
  CASH rows, funding is the 12-month bill plus 5bp, as on the public page.
  The yield rise that would use up a year's carry is printed with it.

## What `book.pnl` prints

The change in each line's value, coupons included, split into carry, roll,
the curve's level, slope and curvature, and the bond's own move against the
curve. The pieces add up exactly. It runs on screen levels, because that is
what the curve is fitted to, so over a day or two the curve pieces include
the screen catching up with the previous day's trades.

## Not modelled

Repo haircuts and margin calls, forwards, tax, and bond-specific moves in
the scenarios (every bond moves with the curve). Step-coupon bonds are
refused rather than mispriced.
