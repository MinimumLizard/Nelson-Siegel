"""Curve models compared in research/curve_models.py.

Two spaces and two shapes. In YIELD space the curve is fitted straight to
quoted yields against maturity, as the production fit does
(curves/nelson_siegel.py). In PRICE space a zero-coupon curve is fitted,
each bond is priced off it from its own cash flows (research/bondmath.py),
and the model yield is the yield of that price, which is how a desk builds
a discount curve. Each can be Nelson-Siegel (one hump) or Svensson (two).
Leave-one-out errors come from the hat matrix: exact for the linear yield-
space fits, a first-order approximation for the Gauss-Newton price fits.
"""
import datetime as dt
import numpy as np
import bondmath as bm

def f1(t, lam):
    x = np.maximum(np.asarray(t, float), 1e-6) / lam
    return (1 - np.exp(-x)) / x
def f2(t, lam):
    x = np.maximum(np.asarray(t, float), 1e-6) / lam
    return (1 - np.exp(-x)) / x - np.exp(-x)
def design(t, lams):
    """[1, f1(l1), f2(l1), (f2(l2))] — NS if one lambda, Svensson if two."""
    t = np.asarray(t, float)
    cols = [np.ones_like(t), f1(t, lams[0]), f2(t, lams[0])]
    if len(lams) > 1:
        cols.append(f2(t, lams[1]))
    return np.column_stack(cols)

def wls(X, y, w):
    r = np.sqrt(w)
    b, *_ = np.linalg.lstsq(X * r[:, None], y * r, rcond=None)
    return b

def hat_diag(J, w):
    A = J.T @ (J * w[:, None])
    Ainv = np.linalg.pinv(A)
    return np.einsum('ij,jk,ik->i', J, Ainv, J * w[:, None])

class CashFlows:
    """Padded cash-flow matrices for one day's bonds (periods, amounts)."""
    def __init__(self, coupons, maturities, settle):
        rows = [bm.cashflows(c, m, settle) for c, m in zip(coupons, maturities)]
        n = max(len(r[0]) for r in rows)
        self.T = np.zeros((len(rows), n)); self.C = np.zeros((len(rows), n))
        for i, (t, cf, *_ ) in enumerate(rows):
            self.T[i, :len(t)] = t; self.C[i, :len(t)] = cf
        self.mask = self.C > 0
    def price_from_zero(self, beta, lams):
        yrs = np.where(self.mask, self.T / 2.0, 1.0)
        z = (design(yrs.ravel(), lams) @ beta).reshape(yrs.shape)   # zero rate, % s.a.
        disc = np.where(self.mask, (1 + z / 200.0) ** (-self.T), 0.0)
        return (self.C * disc).sum(axis=1)
    def ytm(self, P, guess):
        y = np.array(guess, float).copy()
        for _ in range(30):
            base = 1 + y[:, None] / 200.0
            d = np.where(self.mask, base ** (-self.T), 0.0)
            f = (self.C * d).sum(axis=1) - P
            fp = (self.C * np.where(self.mask, -self.T / 200.0 * base ** (-self.T - 1), 0.0)).sum(axis=1)
            step = f / fp; y -= step
            if np.max(np.abs(step)) < 1e-10:
                break
        return y

def fit_ytm(tau, y, w, lams, extra=None):
    """Linear WLS in YTM space. Returns fitted, LOO residuals, beta."""
    X = design(tau, lams)
    if extra is not None:
        X = np.column_stack([X, extra])
    b = wls(X, y, w); fit = X @ b; e = y - fit
    h = hat_diag(X, w)
    return fit, e / np.clip(1 - h, 1e-6, None), b

def fit_zero(cf, y, w, lams, beta0, extra=None, iters=15):
    """Gauss-Newton: zero curve (NS/Svensson) fitted to observed YTMs through prices."""
    p = len(beta0) + (0 if extra is None else 1)
    b = np.concatenate([beta0, [0.0]]) if extra is not None else np.array(beta0, float)
    def model(bb):
        core = bb[:len(beta0)]
        ym = cf.ytm(cf.price_from_zero(core, lams), y)
        return ym + (bb[-1] * extra if extra is not None else 0.0)
    for _ in range(iters):
        m = model(b); e = y - m
        J = np.empty((len(y), p))
        for j in range(p):
            d = np.zeros(p); d[j] = 1e-4
            J[:, j] = (model(b + d) - model(b - d)) / 2e-4
        A = J.T @ (J * w[:, None]); g = J.T @ (w * e)
        step = np.linalg.solve(A + 1e-10 * np.eye(p), g); b = b + step
        if np.max(np.abs(step)) < 1e-9:
            break
    m = model(b); e = y - m
    h = hat_diag(J, w)
    return m, e / np.clip(1 - h, 1e-6, None), b
