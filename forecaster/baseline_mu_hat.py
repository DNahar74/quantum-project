"""
baseline_mu_hat.py
===================
Diagnostic script for REVIEW.md point 5 ("address the weak forecaster").
The NN forecaster does worse than a zero forecast on MSE (7.52 vs
7.39e-4) and worse than "always positive" on sign accuracy (55.2% vs
56.0%). This writes an alternate mu_hat.csv, in exactly the schema
build_mu_hat.py produces (date index, one column per asset, values = a
predicted `horizon`-day return), using a trivial baseline instead of the
NN:

  - "zero":   mu_hat = 0 for every asset/date (what the paper already
              compares MSE against).
  - "historical_mean": mu_hat(date) = trailing mean of realized
              `horizon`-day returns up to that date, i.e. what you would
              forecast next if you simply extrapolated the recent average
              - no model, no training, no leakage (only uses prices up to
              and including `date`).

Swap it into a backtest the same way the NN file is: point MU_HAT_FILE at
the output, and DB_PATH at a separate results file. The results store
replaces rows with the same (rebalance_date, arm_name), so leaving DB_PATH
at its default would overwrite the main backtest in results.db:

    MU_HAT_FILE=data/processed/mu_hat_baseline.csv python -m forecaster.baseline_mu_hat
    mkdir -p experiments/output
    MU_HAT_FILE=data/processed/mu_hat_baseline.csv \
    DB_PATH=experiments/output/results_baseline_historical_mean.db \
        python -m backtest_orchestrator.orchestrator

Comparing that run's results to the NN-forecaster run shows whether the
paper's Markowitz-vs-QAOA conclusions depend on the forecaster's quality.

BASELINE (env var) selects "zero" or "historical_mean" (default).
RETURNS_FILE and MU_HAT_FILE override the default input/output paths, same
as build_mu_hat.py.
"""
from __future__ import annotations

import logging
import os

import pandas as pd

from forecaster.config import DATA, WALK_FORWARD

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_RETURNS_FILE = os.path.join(ROOT_DIR, "data", "processed", "daily_returns.csv")
DEFAULT_OUT_FILE = os.path.join(ROOT_DIR, "data", "processed", "mu_hat_baseline.csv")

logger = logging.getLogger("forecaster.baseline_mu_hat")


# Deliberately NOT imported from build_mu_hat.py: that module pulls in
# dataset.py -> torch, and the whole point of this script is to show the
# backtest's conclusions without the NN. These three mirror it exactly
# (same rules, same docstrings) so the rebalance schedule matches.

def load_price_index(returns_file: str) -> pd.DataFrame:
    """Reads the data loader's daily returns and compounds them into a price index."""
    returns = pd.read_csv(returns_file, index_col="date", parse_dates=["date"])
    return (1.0 + returns).cumprod()


def rebalance_fridays(index: pd.DatetimeIndex) -> pd.DatetimeIndex:
    """Same rule as the orchestrator: every Friday that is a trading day in the returns file."""
    return index[index.dayofweek == 4]


def retrain_dates(index: pd.DatetimeIndex, min_train_years: int) -> list[pd.Timestamp]:
    """First rebalance Friday of each calendar year, once `min_train_years` of history exist."""
    fridays = rebalance_fridays(index)
    eligible = fridays[fridays >= index[0] + pd.DateOffset(years=min_train_years)]
    return list(eligible.to_series().groupby(eligible.year).min())


def historical_mean_mu_hat(prices: pd.DataFrame, horizon: int, window_days: int = 252) -> pd.DataFrame:
    """
    Trailing mean of realized `horizon`-day returns, one row per date.

    Row `t` uses only prices up to and including `t` (returns[t] is the
    return realized BY day t, over the preceding `horizon` days), so this
    carries no more information about the future than a real forecast
    could have used at that date - same leakage-safety rule as
    forecaster/features.py, without any trained model.
    """
    horizon_returns = prices.pct_change(periods=horizon)
    return horizon_returns.rolling(window_days, min_periods=horizon).mean()


def build_baseline(prices: pd.DataFrame, mode: str, horizon: int = DATA.horizon,
                    min_train_years: int = WALK_FORWARD.min_train_years) -> pd.DataFrame:
    """Same rebalance-Friday schedule as build_mu_hat.py's walk-forward NN, for a fair comparison."""
    fridays = rebalance_fridays(prices.index)
    retrains = retrain_dates(prices.index, min_train_years)
    if not retrains:
        raise ValueError(f"Need at least {min_train_years} years of prices before the first retrain.")
    eligible_fridays = fridays[fridays >= retrains[0]]

    if mode == "zero":
        table = pd.DataFrame(0.0, index=eligible_fridays, columns=prices.columns)
    elif mode == "historical_mean":
        full = historical_mean_mu_hat(prices, horizon)
        table = full.loc[full.index.isin(eligible_fridays)].dropna(how="any")
    else:
        raise ValueError(f"Unknown baseline mode: {mode!r} (expected 'zero' or 'historical_mean')")

    table.index.name = "date"
    return table


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    mode = os.environ.get("BASELINE", "historical_mean")
    returns_file = os.environ.get("RETURNS_FILE", DEFAULT_RETURNS_FILE)
    out_file = os.environ.get("MU_HAT_FILE", DEFAULT_OUT_FILE)

    table = build_baseline(load_price_index(returns_file), mode)

    os.makedirs(os.path.dirname(out_file), exist_ok=True)
    table.to_csv(out_file)
    logger.info("Wrote %s mu_hat for %d rebalance dates (%s to %s), %d assets, to %s",
                mode, len(table), table.index.min().date(), table.index.max().date(),
                len(table.columns), out_file)


if __name__ == "__main__":
    main()
