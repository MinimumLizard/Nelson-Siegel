"""Cash-flow bond maths on real dates (curves/bondmath.py).

The convention is pinned against the PDMO's own printed prices in
research/bondmath.py; these tests pin the arithmetic itself, and the
pieces a P&L depends on: coupons paid between two dates, and the dirty
price dropping by exactly the coupon on a coupon date.
"""

import datetime as dt

import pytest

from curves import bondmath as bm

MATURITY = dt.date(2036, 8, 15)    # 10.85%2036A: pays 15 Feb and 15 Aug
COUPON = 10.85


def test_at_par_yield_on_a_coupon_date_the_price_is_par():
    settle = dt.date(2026, 8, 15)
    quote = bm.price(COUPON, COUPON, MATURITY, settle)
    assert quote.clean == pytest.approx(100.0, abs=1e-9)
    assert quote.accrued == pytest.approx(0.0, abs=1e-12)


def test_clean_price_and_yield_invert_each_other():
    settle = dt.date(2026, 12, 18)
    clean = bm.price(12.14, COUPON, MATURITY, settle).clean
    assert bm.yield_from_clean(clean, COUPON, MATURITY, settle) == pytest.approx(12.14, abs=1e-9)


def test_accrued_interest_runs_in_proportion_to_days():
    # 15 Aug to 15 Feb is 184 days; 125 of them have run by 18 Dec.
    quote = bm.price(12.0, COUPON, MATURITY, dt.date(2026, 12, 18))
    assert quote.accrued == pytest.approx(COUPON / 2 * 125 / 184, rel=1e-12)


def test_month_end_maturity_steps_back_to_the_last_day_of_shorter_months():
    previous, future = bm.schedule(dt.date(2030, 8, 31), dt.date(2030, 1, 10))
    assert previous == dt.date(2029, 8, 31)
    assert future == [dt.date(2030, 2, 28), dt.date(2030, 8, 31)]


def test_matured_bond_is_refused():
    with pytest.raises(ValueError):
        bm.price(10.0, COUPON, dt.date(2026, 1, 1), dt.date(2026, 6, 1))


def test_duration_and_dv01_agree_with_a_large_move():
    settle = dt.date(2026, 12, 18)
    dirty = bm.price(12.0, COUPON, MATURITY, settle).dirty
    duration = bm.modified_duration(12.0, COUPON, MATURITY, settle)
    convexity = bm.convexity(12.0, COUPON, MATURITY, settle)
    assert 5.0 < duration < 6.0
    moved = bm.price(13.0, COUPON, MATURITY, settle).dirty
    estimate = dirty * (-duration * 0.01 + 0.5 * convexity * 0.01 ** 2)
    assert moved - dirty == pytest.approx(estimate, rel=0.01)


def test_coupons_paid_counts_dates_inside_the_period_only():
    assert bm.coupons_paid(COUPON, MATURITY, dt.date(2026, 8, 1),
                           dt.date(2026, 8, 15)) == pytest.approx(COUPON / 2)
    # The start date is excluded: whoever held on the 15th was paid it.
    assert bm.coupons_paid(COUPON, MATURITY, dt.date(2026, 8, 15),
                           dt.date(2027, 2, 14)) == 0.0
    assert bm.coupons_paid(COUPON, MATURITY, dt.date(2026, 1, 1),
                           dt.date(2027, 1, 1)) == pytest.approx(COUPON)
    assert bm.coupons_paid(COUPON, MATURITY, dt.date(2036, 1, 1),
                           dt.date(2036, 12, 31)) == pytest.approx(COUPON + 100.0)


def test_holding_through_a_coupon_date_at_an_unchanged_yield_is_not_a_loss():
    """The dirty price drops by the coupon on the coupon date. Counting the
    coupon paid, a holder at a constant yield earns roughly yield x time.
    Roughly: time is counted in fractions of each coupon period, and the
    period before 15 Aug has 181 days against 184 after, so ten days across
    the boundary earn a few percent less than a flat 10/365 would say."""
    start, end = dt.date(2026, 8, 10), dt.date(2026, 8, 20)
    before = bm.price(12.0, COUPON, MATURITY, start).dirty
    after = bm.price(12.0, COUPON, MATURITY, end).dirty
    assert after < before                                  # the drop
    earned = after + bm.coupons_paid(COUPON, MATURITY, start, end) - before
    assert earned == pytest.approx(before * 0.12 * 10 / 365, rel=0.1)
