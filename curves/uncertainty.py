"""How sure the fitted curve is of itself, maturity by maturity.

A bond's residual is its quote less the fitted curve. Part of any residual
is the curve's own estimation error: fitted on about 50 quotes a day, the
three betas are estimated, not known, and where quotes are sparse (the very
short end, past 12 years) the curve can sit a few basis points away from
where another day's sample would have put it. A residual smaller than that
says nothing about the bond.

For a fixed lambda the fit is weighted least squares, so the standard
textbook covariance applies:

    sigma^2  = sum(w * r^2) / (n - 3)              (weights averaging 1)
    cov(b)   = sigma^2 * (X' W X)^-1
    se(tau)  = sqrt(x(tau)' cov(b) x(tau))

Measured on the second half of the history (June to December 2026), the
median standard error is about 2.1bp at 1 year, 1.3bp at 2 and 5 years,
1.9bp at 10 and 3.1bp at 15, and about a third of the liquid bonds sit
within two standard errors of the curve on a typical day.

What it assumes, said plainly: independent quote errors and a curve of the
right shape. Neither is quite true (most of a bond's residual is a fixed
offset of its own, docs/RESEARCH.md section 6), so read it as a floor on
the uncertainty, not a confidence interval to trade on.
"""

import numpy as np

from curves import nelson_siegel as ns

N_BETAS = 3


def covariance(tau, residual_bp, weights, lam: float) -> np.ndarray | None:
    """The betas' covariance in bp^2, or None with too few quotes."""
    tau = np.asarray(tau, dtype=float)
    residual_bp = np.asarray(residual_bp, dtype=float)
    weights = np.asarray(weights, dtype=float)
    n = len(tau)
    if n <= N_BETAS:
        return None
    weights = weights / weights.mean()
    sigma2 = float(np.sum(weights * residual_bp ** 2) / (n - N_BETAS))
    design = ns.design_matrix(tau, lam)
    information = design.T @ (design * weights[:, None])
    return sigma2 * np.linalg.pinv(information)


def standard_error_bp(tau, cov: np.ndarray, lam: float) -> np.ndarray:
    """The fitted curve's standard error at each maturity, in bp."""
    design = ns.design_matrix(np.atleast_1d(np.asarray(tau, dtype=float)), lam)
    return np.sqrt(np.einsum("ij,jk,ik->i", design, cov, design))


def on(conn, obs_date: str) -> dict:
    """{isin: the curve's standard error at that bond's maturity, bp} for
    every bond quoted on `obs_date`; {} if the day has no usable fit."""
    fit = conn.execute("SELECT lambda_years FROM curve_fits WHERE obs_date = ?",
                       (obs_date,)).fetchone()
    if not fit:
        return {}
    rows = conn.execute(
        """SELECT isin, tau_years, residual_bp, weight FROM curve_residuals
            WHERE obs_date = ? AND source = 'quote' AND weight IS NOT NULL""",
        (obs_date,)).fetchall()
    if not rows:
        return {}
    tau = [row["tau_years"] for row in rows]
    cov = covariance(tau, [row["residual_bp"] for row in rows],
                     [row["weight"] for row in rows], fit["lambda_years"])
    if cov is None:
        return {}
    errors = standard_error_bp(tau, cov, fit["lambda_years"])
    return {row["isin"]: float(error) for row, error in zip(rows, errors)}
