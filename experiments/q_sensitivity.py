"""
q_sensitivity.py
================
Sensitivity of the paper's out-of-sample conclusions to the risk aversion q
(REVIEW point 4). The paper reports one setting: q = 1, a 40% cap, 10 bp
costs, weekly rebalancing. Its conclusions at that setting are:

  1. Markowitz and QAOA net Sharpe ratios do not differ significantly.
  2. Both beat the naive 1/N portfolio before costs and trail it after costs.

This re-runs the live backtest for each q in Q_GRID, everything else
unchanged, and reports for each q the net and gross Sharpe ratio, turnover
and annual cost of Markowitz, QAOA and 1/N, with the Ledoit-Wolf (2008) HAC
test of each Sharpe difference (Bartlett kernel, HAC_LAGS lags, as in the
paper).

orchestrator.py, config.py and the solvers are not changed: the script sets
the existing `settings.risk_aversion` and points DB_PATH at a separate
results file per q under experiments/output/, so the main results.db is
never written. The cap and the rebalancing frequency are hard-coded in
data_loader/lookup.py and orchestrator.py, so they are not swept.

1/N is computed outside the pipeline, as in the paper: all assets at 1/N on
the same rebalance dates and holding periods as the optimizers, with the
same cost per unit turnover. Its target weights never change, so it pays
cost only at the first rebalance.

Requires markowitz-service and qaoa-service at settings.markowitz_url and
settings.qaoa_url (e.g. `docker compose up -d markowitz-service
qaoa-service`) and experiments/requirements.txt. BACKTEST_START_DATE and
BACKTEST_END_DATE limit the window, as for the orchestrator.

    python -m experiments.q_sensitivity

Writes experiments/output/q_sensitivity.csv (one row per q and strategy) and
q_sensitivity_tests.csv (one row per q and pair of strategies).
"""
from __future__ import annotations

import os
import sys

import numpy as np
import pandas as pd
from scipy.stats import norm

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from backtest_orchestrator import orchestrator  # noqa: E402
from backtest_orchestrator.config import settings  # noqa: E402

OUT_DIR = os.environ.get("EXPERIMENTS_OUT_DIR", os.path.join(ROOT, "experiments", "output"))
Q_GRID = [0.25, 0.5, 1.0, 2.0, 5.0]
# BACKTEST_REBALANCE selects the schedule; lags follow floor(4 (T/100)^(2/9)) on the full sample.
PERIODS_PER_YEAR = {"weekly": 52, "monthly": 12}[settings.rebalance]
HAC_LAGS = {"weekly": 9, "monthly": 6}[settings.rebalance]
PAIRS = [("markowitz", "qaoa"), ("markowitz", "naive_1n"), ("qaoa", "naive_1n")]


def sharpe(r: np.ndarray) -> float:
    """Annualised Sharpe ratio of per-period returns, as results_api computes it."""
    sd = np.std(r, ddof=1)
    return float(r.mean() / sd * np.sqrt(PERIODS_PER_YEAR)) if sd > 0 else 0.0


def sharpe_diff_hac(r1: np.ndarray, r2: np.ndarray, lags: int = HAC_LAGS) -> tuple[float, float, float]:
    """
    Ledoit & Wolf (2008) HAC test of equal Sharpe ratios, Bartlett kernel.

    Delta method on u = (mean1, mean2, E[r1^2], E[r2^2]). Returns the
    annualised difference SR1 - SR2, its standard error, and the two-sided
    p-value.
    """
    x = np.column_stack([r1, r2, r1**2, r2**2])
    n = len(x)
    u = x.mean(axis=0)
    m1, m2, g1, g2 = u
    v1, v2 = g1 - m1**2, g2 - m2**2
    diff = m1 / np.sqrt(v1) - m2 / np.sqrt(v2)
    grad = np.array([g1 / v1**1.5, -g2 / v2**1.5, -m1 / (2 * v1**1.5), m2 / (2 * v2**1.5)])

    y = x - u
    psi = y.T @ y / n
    for j in range(1, lags + 1):
        gamma = y[j:].T @ y[:-j] / n
        psi += (1 - j / (lags + 1)) * (gamma + gamma.T)
    se = float(np.sqrt(grad @ psi @ grad / n))

    scale = np.sqrt(PERIODS_PER_YEAR)
    return float(diff * scale), se * scale, float(2 * norm.sf(abs(diff) / se))


def naive_1n(rebalance_dates: pd.DatetimeIndex) -> pd.DataFrame:
    """1/N on the optimizers' rebalance dates and holding periods, with the orchestrator's cost model."""
    returns_file = os.environ.get("RETURNS_FILE", os.path.join(ROOT, "data", "processed", "daily_returns.csv"))
    returns_df = pd.read_csv(returns_file, index_col="date", parse_dates=["date"])
    start, end = orchestrator.resolve_backtest_bounds(
        returns_df,
        os.environ.get("BACKTEST_START_DATE", settings.start_date),
        os.environ.get("BACKTEST_END_DATE", settings.end_date),
        min_window_days=settings.window_days,
    )
    period = returns_df.loc[start:end]
    fridays = pd.DatetimeIndex(orchestrator.rebalance_dates(period.index, settings.rebalance))

    weights = {t: 1.0 / len(returns_df.columns) for t in returns_df.columns}
    rows = []
    for i, date in enumerate(rebalance_dates):
        later = fridays[fridays > date]
        next_date = later[0] if len(later) else end
        gross = orchestrator.compute_realized_return(returns_df, date, next_date, weights)
        turnover = 1.0 if i == 0 else 0.0
        cost = settings.tcost_bps / 10000.0 * turnover
        rows.append({"rebalance_date": date, "arm_name": "naive_1n", "turnover": turnover,
                     "transaction_cost": cost, "realized_return": gross - cost})
    return pd.DataFrame(rows)


def summarize(results: pd.DataFrame, q: float) -> tuple[pd.DataFrame, pd.DataFrame]:
    results = results.assign(rebalance_date=pd.to_datetime(results["rebalance_date"]))
    dates = pd.DatetimeIndex(sorted(results["rebalance_date"].unique()))
    frame = pd.concat([results, naive_1n(dates)], ignore_index=True)
    frame["gross_return"] = frame["realized_return"] + frame["transaction_cost"]

    net = frame.pivot(index="rebalance_date", columns="arm_name", values="realized_return")
    gross = frame.pivot(index="rebalance_date", columns="arm_name", values="gross_return")
    both = net.dropna().index   # dates where every strategy has a record

    metrics = []
    for arm, group in frame.groupby("arm_name"):
        metrics.append({
            "q": q, "strategy": arm, "weeks": len(group),
            "net_sharpe": sharpe(group["realized_return"].values),
            "gross_sharpe": sharpe(group["gross_return"].values),
            "avg_weekly_turnover": float(group["turnover"].mean()),
            "annual_cost_pct": float(group["transaction_cost"].mean() * PERIODS_PER_YEAR * 100),
        })

    tests = []
    for a, b in PAIRS:
        row = {"q": q, "pair": f"{a} - {b}", "weeks": len(both)}
        for label, table in (("net", net), ("gross", gross)):
            d, se, p = sharpe_diff_hac(table.loc[both, a].values, table.loc[both, b].values)
            row.update({f"{label}_diff": d, f"{label}_se": se, f"{label}_p": p})
        tests.append(row)
    return pd.DataFrame(metrics), pd.DataFrame(tests)


def main() -> None:
    os.makedirs(OUT_DIR, exist_ok=True)
    original_q = settings.risk_aversion
    original_db = os.environ.get("DB_PATH")
    metrics, tests = [], []

    try:
        for q in Q_GRID:
            settings.risk_aversion = q
            os.environ["DB_PATH"] = os.path.join(OUT_DIR, f"results_q{q}.db")
            print(f"Running backtest at q={q} -> {os.environ['DB_PATH']}")
            results = orchestrator.run_backtest()
            if results.empty:
                print(f"  no results for q={q}")
                continue
            m, t = summarize(results, q)
            metrics.append(m)
            tests.append(t)
    finally:
        settings.risk_aversion = original_q
        if original_db is None:
            os.environ.pop("DB_PATH", None)
        else:
            os.environ["DB_PATH"] = original_db

    if not metrics:
        print("No results produced; are markowitz-service and qaoa-service running?")
        return

    metrics, tests = pd.concat(metrics, ignore_index=True), pd.concat(tests, ignore_index=True)
    metrics.to_csv(os.path.join(OUT_DIR, "q_sensitivity.csv"), index=False)
    tests.to_csv(os.path.join(OUT_DIR, "q_sensitivity_tests.csv"), index=False)

    with pd.option_context("display.width", 200, "display.max_columns", None, "display.precision", 3):
        print(metrics.to_string(index=False))
        print("\nSharpe differences (annualised), Ledoit-Wolf HAC test:")
        print(tests.to_string(index=False))
    print(f"\nWrote q_sensitivity.csv and q_sensitivity_tests.csv to {OUT_DIR}")


if __name__ == "__main__":
    main()
