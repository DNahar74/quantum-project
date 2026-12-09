"""
forecast_accuracy.py
====================
Out-of-sample accuracy of one or more mu_hat files (Section VI-A and REVIEW
point 5), scored against the realized 5-day return after each rebalance
Friday (the forecast horizon, MU_HAT_HORIZON_DAYS).

Reports, per file: MSE and MAE; the share of positive forecasts; the sign hit
rate against that of always predicting a positive return; the information
coefficient (mean weekly cross-sectional Spearman correlation, with its
t-statistic); and the dispersion of the forecasts, both cross-sectional
(mean over dates of the standard deviation across assets) and pooled (over
all asset-weeks). A forecast of zero has no sign, IC or dispersion.

    python -m experiments.forecast_accuracy nn=data/processed/mu_hat.csv \
        historical_mean=experiments/output/full/mu_hat_historical_mean.csv \
        zero=experiments/output/full/mu_hat_zero.csv

RETURNS_FILE overrides the daily returns. Writes forecast_accuracy.csv to
experiments/output/.
"""
from __future__ import annotations

import os
import sys

import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from backtest_orchestrator.forecaster import MU_HAT_HORIZON_DAYS  # noqa: E402

OUT_FILE = os.path.join(ROOT, "experiments", "output", "forecast_accuracy.csv")


def realized_horizon_returns(returns_file: str) -> pd.DataFrame:
    """Return over the MU_HAT_HORIZON_DAYS trading days after each date."""
    returns = pd.read_csv(returns_file, index_col="date", parse_dates=["date"])
    prices = (1 + returns).cumprod()
    return prices.shift(-MU_HAT_HORIZON_DAYS) / prices - 1


def accuracy(forecast: pd.DataFrame, realized: pd.DataFrame) -> dict:
    r = realized.loc[forecast.index, forecast.columns].dropna(how="any")
    f = forecast.loc[r.index]
    err = (f - r).values.ravel()
    is_zero = bool((f.values == 0).all())

    fr, rr = f.rank(axis=1), r.rank(axis=1)
    fc, rc = fr.sub(fr.mean(axis=1), axis=0), rr.sub(rr.mean(axis=1), axis=0)
    ic = (fc * rc).sum(axis=1) / np.sqrt((fc**2).sum(axis=1) * (rc**2).sum(axis=1))

    return {
        "dates": len(r),
        "mse_e4": float(np.mean(err**2) * 1e4),
        "mae_pct": float(np.mean(np.abs(err)) * 100),
        "positive_forecast_share": np.nan if is_zero else float((f.values > 0).mean()),
        "sign_hit": np.nan if is_zero else float((np.sign(f.values) == np.sign(r.values)).mean()),
        "always_positive_hit": float((r.values > 0).mean()),
        "ic_mean": np.nan if is_zero else float(ic.mean()),
        "ic_t": np.nan if is_zero else float(ic.mean() / ic.std() * np.sqrt(ic.count())),
        "cross_sectional_sd_pct": float(f.std(axis=1).mean() * 100),
        "pooled_sd_pct": float(np.std(f.values, ddof=1) * 100),
    }


def main() -> None:
    specs = sys.argv[1:]
    if not specs or any("=" not in s for s in specs):
        sys.exit("usage: python -m experiments.forecast_accuracy label=mu_hat.csv [...]")
    returns_file = os.environ.get("RETURNS_FILE", os.path.join(ROOT, "data", "processed", "daily_returns.csv"))
    realized = realized_horizon_returns(returns_file)

    rows = []
    for spec in specs:
        label, path = spec.split("=", 1)
        forecast = pd.read_csv(path, index_col="date", parse_dates=["date"])
        rows.append({"forecaster": label, **accuracy(forecast, realized)})
    out = pd.DataFrame(rows)

    os.makedirs(os.path.dirname(OUT_FILE), exist_ok=True)
    out.to_csv(OUT_FILE, index=False)
    with pd.option_context("display.width", 220, "display.max_columns", None, "display.precision", 4):
        print(out.to_string(index=False))
    print(f"\nWrote {OUT_FILE}")


if __name__ == "__main__":
    main()
