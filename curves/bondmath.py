"""Cash-flow bond maths on real dates: pure functions, no database, no I/O.

The PDMO's quoted prices are CLEAN prices for settlement on the quote date
itself, semiannual, with the first period discounted by the fraction of the
coupon period still to run. `research/bondmath.py` checked that convention
against every quoted price on three dates (median error 0.0000 per 100,
largest 0.02 on bonds weeks from maturity), and this module follows it, so
a value computed here is a value the PDMO would print.

It is the production copy of that research module, with two additions a
book needs and the research did not: coupons PAID between two dates (the
cash a P&L has to count) and dirty-price risk measured by bumping the yield
rather than by formula, which keeps it correct for short and odd periods.

Kept free of `dateutil` on purpose: a semiannual schedule only ever steps
six months back from maturity, which `_months_back` does in a few lines,
and requirements.txt stays as it is.

    from curves import bondmath as bm
    bm.price(11.95, 10.85, date(2036, 8, 15), date(2026, 12, 18))
    # -> Price(dirty=..., clean=..., accrued=...)
"""

import calendar
import datetime as dt
from typing import NamedTuple

FREQUENCY = 2          # Sri Lankan government bonds pay semiannually


class Price(NamedTuple):
    dirty: float       # per 100 face, what settlement actually pays
    clean: float       # per 100 face, what the PDMO quotes
    accrued: float     # per 100 face


def _months_back(day: dt.date, months: int) -> dt.date:
    """`day` moved back by whole months, clamped to the month's end.

    A bond maturing on the 31st pays on the 30th or 28th in shorter months;
    clamping is the usual convention and what the PDMO's prices imply.
    """
    month_index = day.year * 12 + (day.month - 1) - months
    year, month = divmod(month_index, 12)
    month += 1
    last = calendar.monthrange(year, month)[1]
    return dt.date(year, month, min(day.day, last))


def schedule(maturity: dt.date, settle: dt.date,
             frequency: int = FREQUENCY) -> tuple[dt.date, list[dt.date]]:
    """(previous coupon date, coupon dates strictly after `settle`).

    Dates are generated backwards from maturity, so a short or long first
    period is handled by whatever fraction of it actually remains.
    """
    if maturity <= settle:
        raise ValueError(f"bond matured on {maturity}, before settlement {settle}")
    step = 12 // frequency
    dates = [maturity]
    while dates[-1] > settle:
        dates.append(_months_back(maturity, step * len(dates)))
    previous = dates[-1]
    return previous, sorted(day for day in dates if day > settle)


def cashflows(coupon_pct: float, maturity: dt.date, settle: dt.date,
              frequency: int = FREQUENCY):
    """(times in coupon periods, amounts per 100, accrued per 100, dates)."""
    previous, future = schedule(maturity, settle, frequency)
    period_days = (future[0] - previous).days
    fraction = (future[0] - settle).days / period_days
    times = [fraction + k for k in range(len(future))]
    amounts = [coupon_pct / frequency] * len(future)
    amounts[-1] += 100.0
    accrued = coupon_pct / frequency * (1.0 - fraction)
    return times, amounts, accrued, future


def price(yield_pct: float, coupon_pct: float, maturity: dt.date, settle: dt.date,
          frequency: int = FREQUENCY) -> Price:
    """Dirty, clean and accrued per 100 face at a yield (percent)."""
    times, amounts, accrued, _ = cashflows(coupon_pct, maturity, settle, frequency)
    base = 1.0 + yield_pct / 100.0 / frequency
    dirty = sum(amount * base ** -time for time, amount in zip(times, amounts))
    return Price(dirty, dirty - accrued, accrued)


def yield_from_clean(clean: float, coupon_pct: float, maturity: dt.date,
                     settle: dt.date, frequency: int = FREQUENCY,
                     guess_pct: float = 10.0) -> float:
    """The yield (percent) at which a clean price is fair. Newton's method;
    price is smooth and monotone in yield, so it converges in a few steps."""
    times, amounts, accrued, _ = cashflows(coupon_pct, maturity, settle, frequency)
    target = clean + accrued
    rate = guess_pct / 100.0
    for _ in range(60):
        base = 1.0 + rate / frequency
        value = sum(a * base ** -t for t, a in zip(times, amounts))
        slope = sum(-t / frequency * a * base ** (-t - 1) for t, a in zip(times, amounts))
        step = (value - target) / slope
        rate -= step
        if abs(step) < 1e-12:
            break
    return rate * 100.0


def dv01(yield_pct: float, coupon_pct: float, maturity: dt.date, settle: dt.date,
         frequency: int = FREQUENCY) -> float:
    """Fall in dirty price per 100 face for a 1bp RISE in yield.

    Positive for a long position. Central difference over +-1bp, so it is
    the slope at the yield rather than a one-sided step.
    """
    up = price(yield_pct + 0.01, coupon_pct, maturity, settle, frequency).dirty
    down = price(yield_pct - 0.01, coupon_pct, maturity, settle, frequency).dirty
    return (down - up) / 2.0


def modified_duration(yield_pct: float, coupon_pct: float, maturity: dt.date,
                      settle: dt.date, frequency: int = FREQUENCY) -> float:
    """Years: percent change in dirty price per 1 percentage point of yield."""
    dirty = price(yield_pct, coupon_pct, maturity, settle, frequency).dirty
    return dv01(yield_pct, coupon_pct, maturity, settle, frequency) / dirty * 1e4


def convexity(yield_pct: float, coupon_pct: float, maturity: dt.date,
              settle: dt.date, frequency: int = FREQUENCY) -> float:
    """Second-order price sensitivity, in years squared."""
    h = 0.01  # 1bp, in percent
    mid = price(yield_pct, coupon_pct, maturity, settle, frequency).dirty
    up = price(yield_pct + h, coupon_pct, maturity, settle, frequency).dirty
    down = price(yield_pct - h, coupon_pct, maturity, settle, frequency).dirty
    return (up + down - 2.0 * mid) / (mid * (h / 100.0) ** 2)


def coupons_paid(coupon_pct: float, maturity: dt.date, start: dt.date, end: dt.date,
                 frequency: int = FREQUENCY) -> float:
    """Cash per 100 face paid on dates in (start, end], principal included.

    This is the cash a holder from `start` to `end` receives. A P&L over the
    period is the change in dirty value PLUS this: a coupon date makes the
    dirty price drop by the coupon, and that drop is not a loss.
    """
    if end <= start:
        return 0.0
    paid = 0.0
    step = 12 // frequency
    k = 0
    while True:
        day = _months_back(maturity, step * k)
        if day <= start:
            break
        if day <= end:
            paid += coupon_pct / frequency + (100.0 if k == 0 else 0.0)
        k += 1
    return paid
