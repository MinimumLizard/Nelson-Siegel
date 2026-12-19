"""The fitted curve's own standard error (curves/uncertainty.py), and the
report's mark for a residual inside it."""

import numpy as np
import pytest

from curves import nelson_siegel as ns
from curves import uncertainty
from pipeline import db
from signals import report

LAM = 2.82
TAU = np.array([0.5, 1, 1.5, 2, 3, 4, 5, 6, 7, 8, 9, 10, 12])


def _noisy(seed=1, size=3.0):
    rng = np.random.default_rng(seed)
    truth = ns.predict(TAU, [12.5, -2.0, 1.0], LAM)
    return truth + rng.normal(0, size / 100, len(TAU))


def test_matches_the_textbook_formula_with_equal_weights():
    y = _noisy()
    _, fitted, _ = ns.fit_fixed(TAU, y, LAM)
    residual_bp = (y - fitted) * 100
    cov = uncertainty.covariance(TAU, residual_bp, np.ones_like(TAU), LAM)
    x = ns.design_matrix(TAU, LAM)
    sigma2 = np.sum(residual_bp ** 2) / (len(TAU) - 3)
    assert cov == pytest.approx(sigma2 * np.linalg.inv(x.T @ x))


def test_error_is_largest_where_quotes_are_thin():
    y = _noisy()
    _, fitted, _ = ns.fit_fixed(TAU, y, LAM)
    cov = uncertainty.covariance(TAU, (y - fitted) * 100, np.ones_like(TAU), LAM)
    middle, long_end = uncertainty.standard_error_bp([5.0, 20.0], cov, LAM)
    assert long_end > 2 * middle > 0


def test_scales_with_the_noise_in_the_quotes():
    errors = []
    for size in (1.0, 4.0):
        y = _noisy(size=size)
        _, fitted, _ = ns.fit_fixed(TAU, y, LAM)
        cov = uncertainty.covariance(TAU, (y - fitted) * 100, np.ones_like(TAU), LAM)
        errors.append(uncertainty.standard_error_bp([5.0], cov, LAM)[0])
    assert errors[1] / errors[0] == pytest.approx(4.0, rel=1e-6)


def test_too_few_quotes_gives_nothing():
    assert uncertainty.covariance([1, 2, 3], [1, -1, 0], [1, 1, 1], LAM) is None


def test_on_reads_the_stored_fit(tmp_path):
    conn = db.connect(tmp_path / "u.sqlite")
    conn.execute("""INSERT INTO curve_fits (obs_date, beta0, beta1, beta2, lambda_years,
                                            n_quotes, rmse_bp, n_trades)
                    VALUES ('2026-12-18', 12.5, -2, 1, ?, 13, 3, 0)""", (LAM,))
    rng = np.random.default_rng(3)
    conn.executemany(
        """INSERT INTO curve_residuals (obs_date, isin, source, tau_years, observed_yield,
                                        fitted_yield, residual_bp, weight)
           VALUES ('2026-12-18', ?, 'quote', ?, 12, 12, ?, 1.0)""",
        [(f"B{k}", float(t), float(rng.normal(0, 3))) for k, t in enumerate(TAU)])
    errors = uncertainty.on(conn, "2026-12-18")
    assert set(errors) == {f"B{k}" for k in range(len(TAU))}
    assert all(value > 0 for value in errors.values())
    assert "at 15y" in report.curve_noise_line(conn, "2026-12-18")
    assert uncertainty.on(conn, "2026-12-17") == {}


@pytest.mark.parametrize("residual, se, text", [
    (1.9, 1.2, "+1.9~"), (-6.5, 1.2, "-6.5 "), (3.0, None, "+3.0 "), (-2.4, 1.2, "-2.4 ")])
def test_residual_mark(residual, se, text):
    assert report.residual_text(residual, se) == text
