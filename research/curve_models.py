"""Does a more elaborate yield curve make better fair values?

    python research/curve_models.py         # from the repository root, ~1 minute

Seven curves are fitted to every day's quotes with the production weights
(1/bid-offer^2), with lambdas calibrated on the FIRST half of the history
only, and scored on the second:

* leave-one-out: each bond's quote predicted by a curve fitted without it,
  over the bonds that trade at least 10 days in 60; and
* held-out trades: executed yields against each curve's fair value, with
  each day's market-wide gap removed, which is the cross-section a
  relative-value call relies on.

Result on the data to 27 November 2026 (second half, bp):

    model                         LOO median  LOO RMS   trades
    NS on yields (production)        5.13      9.20      6.79
    Svensson on yields               4.85      8.95      6.72
    NS zero curve (prices)           5.29      9.47      6.93
    Svensson zero curve              5.18      8.91      6.71
    NS on yields + liquidity         4.76      8.38      6.99
    Svensson zero + liquidity        4.99      8.17      6.83

("liquidity" adds each bond's days traded in the last 60 as a term in the
fit. Bonds nobody trades are quoted about 5bp RICH, which bends a curve
fitted through them.) The best alternatives cut leave-one-out error by 7
to 11%, and none explains where trades printed any better than the
production curve: 6.71 against 6.79bp. So the
production curve stays, and docs/RESEARCH.md says why.
"""
import datetime as dt
import sqlite3
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
import curvelib as cl  # noqa: E402

DB = Path(__file__).resolve().parent.parent / "data" / "sgcp.sqlite"
PRODUCTION_LAMBDA = 2.8218


def load() -> pd.DataFrame:
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    frame = pd.read_sql_query(
        """SELECT r.obs_date, r.isin, r.tau_years AS tau, r.observed_yield AS mid,
                  r.weight, b.coupon_pct, b.maturity_date
             FROM curve_residuals r JOIN bonds b USING(isin)
            WHERE r.source = 'quote'""", conn)
    trades = pd.read_sql_query(
        """SELECT obs_date, isin, wavg_yield AS traded FROM trade_summary
            WHERE security_type = 'TBond' AND wavg_yield IS NOT NULL""", conn)
    # Liquidity known at each day: days traded in the trailing 60 days.
    trades["date"] = pd.to_datetime(trades["obs_date"])
    counted = []
    for isin, group in trades.groupby("isin"):
        group = group.set_index("date").sort_index()
        counted.append(pd.DataFrame({
            "isin": isin, "date": group.index,
            "turnover": group["traded"].rolling("60D", closed="left").count().values}))
    frame["date"] = pd.to_datetime(frame["obs_date"])
    frame = pd.merge_asof(frame.sort_values("date"), pd.concat(counted).sort_values("date"),
                          on="date", by="isin", direction="backward")
    frame["days60"] = frame["turnover"].fillna(0)
    frame["liquidity"] = np.log1p(frame["days60"])
    frame = frame.merge(trades[["obs_date", "isin", "traded"]], on=["obs_date", "isin"], how="left")
    days = sorted(frame["obs_date"].unique())
    frame["day"] = frame["obs_date"].map({d: i for i, d in enumerate(days)})
    return frame.sort_values(["day", "tau"]).reset_index(drop=True)


def main() -> None:
    frame = load()
    groups = {day: group for day, group in frame.groupby("day")}
    days = sorted(groups)
    first = [day for day in days if day < len(days) // 2]
    flows = {}

    def arrays(group):
        weight = group["weight"].to_numpy(float)
        return group["tau"].to_numpy(float), group["mid"].to_numpy(float), weight / weight.mean()

    def cash(day):
        if day not in flows:
            group = groups[day]
            flows[day] = cl.CashFlows(group["coupon_pct"].to_numpy(float),
                                      [dt.date.fromisoformat(m) for m in group["maturity_date"]],
                                      dt.date.fromisoformat(group["obs_date"].iloc[0]))
        return flows[day]

    def fit(day, kind, lams, extra):
        group = groups[day]
        tau, mid, weight = arrays(group)
        more = group["liquidity"].to_numpy() if extra else None
        if kind == "yield":
            return cl.fit_ytm(tau, mid, weight, lams, more)[:2]
        start = cl.wls(cl.design(tau, lams), mid, weight)
        return cl.fit_zero(cash(day), mid, weight, lams, start, more)[:2]

    def pooled(kind, lams, sample):
        total = 0.0
        for day in sample:
            _, loo = fit(day, kind, lams, False)
            total += np.sum(arrays(groups[day])[2] * loo ** 2)
        return total

    grid = np.geomspace(0.3, 15, 22)
    svensson = min(((a, b) for a in grid for b in grid if b > a * 1.5),
                   key=lambda pair: pooled("yield", pair, first))
    coarse = np.geomspace(0.5, 12, 12)
    zero_ns = min(coarse, key=lambda lam: pooled("zero", (lam,), first[::6]))
    zero_sv = min(((a, b) for a in coarse[::2] for b in coarse[::2] if b > a * 1.5),
                  key=lambda pair: pooled("zero", pair, first[::6]))
    models = {
        "NS on yields (production)": ("yield", (PRODUCTION_LAMBDA,), False),
        "Svensson on yields": ("yield", svensson, False),
        "NS zero curve (prices)": ("zero", (zero_ns,), False),
        "Svensson zero curve": ("zero", zero_sv, False),
        "NS on yields + liquidity": ("yield", (PRODUCTION_LAMBDA,), True),
        "Svensson zero + liquidity": ("zero", zero_sv, True),
    }
    print("lambdas calibrated on the first half: Svensson %.2f/%.2f, zero NS %.2f, "
          "zero Svensson %.2f/%.2f" % (*svensson, zero_ns, *zero_sv))
    print(f"\n{'model (second half, bp)':<30}{'LOO median':>12}{'LOO RMS':>10}{'trades':>9}")
    for name, (kind, lams, extra) in models.items():
        loo_errors, trade_errors = [], []
        for day in days:
            if day < len(days) // 2:
                continue
            group = groups[day]
            fitted, loo = fit(day, kind, lams, extra)
            liquid = group["days60"].to_numpy() >= 10
            loo_errors.append(loo[liquid] * 100)
            traded = group["traded"].to_numpy(float)
            gap = (traded - fitted) * 100
            gap = gap[~np.isnan(gap)]
            if len(gap) >= 3:
                trade_errors.append(gap - np.median(gap))
        loo_all = np.concatenate(loo_errors)
        trade_all = np.concatenate(trade_errors)
        print(f"{name:<30}{np.median(np.abs(loo_all)):>12.2f}{np.sqrt(np.mean(loo_all ** 2)):>10.2f}"
              f"{np.median(np.abs(trade_all)):>9.2f}")


if __name__ == "__main__":
    main()
