"""Cash-flow bond maths, matching the PDMO's own price convention.

Checked against every quoted price on three dates across the year (16
March, 3 August and 27 November 2026): the PDMO's bid and offer prices are
CLEAN prices for settlement on the quote date itself, with semiannual
compounding and the first period discounted by the fraction of the coupon
period still to run. Median error 0.0000 per 100, largest 0.02 (on bonds
weeks from maturity). Used by research/curve_models.py to fit zero curves
to prices rather than yields.
"""
import datetime as dt
import numpy as np
from dateutil.relativedelta import relativedelta

def schedule(maturity: dt.date, settle: dt.date, freq=2):
    """Coupon dates after settle, plus the previous coupon date."""
    step = relativedelta(months=12 // freq)
    dates = [maturity]
    while dates[-1] > settle:
        dates.append(maturity - step * len(dates))
    prev = dates[-1]
    future = sorted(d for d in dates if d > settle)
    return prev, future

def cashflows(coupon, maturity, settle, freq=2):
    prev, future = schedule(maturity, settle, freq)
    nxt = future[0]
    period_days = (nxt - prev).days
    f = (nxt - settle).days / period_days          # fraction of period to next coupon
    times = np.array([f + k for k in range(len(future))])  # in coupon periods
    cfs = np.full(len(future), coupon / freq)
    cfs[-1] += 100.0
    accrued = coupon / freq * (1 - f)
    return times, cfs, accrued, prev, nxt

def price(y_pct, coupon, maturity, settle, freq=2):
    times, cfs, accrued, *_ = cashflows(coupon, maturity, settle, freq)
    disc = (1 + y_pct / 100 / freq) ** (-times)
    dirty = float((cfs * disc).sum())
    return dirty, dirty - accrued, accrued

def ytm(dirty, coupon, maturity, settle, freq=2, guess=10.0):
    times, cfs, *_ = cashflows(coupon, maturity, settle, freq)
    y = guess / 100
    for _ in range(50):
        d = (1 + y / freq) ** (-times)
        p = (cfs * d).sum()
        dp = (cfs * (-times / freq) * (1 + y / freq) ** (-times - 1)).sum()
        step = (p - dirty) / dp
        y -= step
        if abs(step) < 1e-12:
            break
    return y * 100

def mod_duration(y_pct, coupon, maturity, settle, freq=2):
    times, cfs, *_ = cashflows(coupon, maturity, settle, freq)
    y = y_pct / 100
    d = (1 + y / freq) ** (-times)
    p = (cfs * d).sum()
    mac = (cfs * d * times / freq).sum() / p
    return mac / (1 + y / freq)
