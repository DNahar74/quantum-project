"""
cost_sensitivity.py
===================
Sensitivity of the out-of-sample conclusions to the transaction cost
(REVIEW point 4). Turnover does not depend on the cost rate, so each stored
backtest is re-scored at every rate in COST_GRID_BPS from its gross returns
and turnover, net = gross - c x turnover, without re-running anything.

For each results database given on the command line and each cost it reports
the net Sharpe ratio and annual cost of Markowitz, QAOA and the naive 1/N
portfolio (built as in q_sensitivity), the Ledoit-Wolf HAC test of each
Sharpe difference, and the break-even cost at which each optimizer's net
Sharpe ratio equals that of 1/N.

    python -m experiments.cost_sensitivity experiments/output/full/nn_q*.db

RETURNS_FILE, BACKTEST_START_DATE and BACKTEST_END_DATE must match the runs,
as for q_sensitivity. Writes cost_sensitivity.csv, cost_sensitivity_tests.csv
and cost_breakeven.csv to experiments/output/.
"""
from __future__ import annotations

import os
import sqlite3
import sys

import numpy as np
import pandas as pd
from scipy.optimize import brentq

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from experiments.q_sensitivity import OUT_DIR, PAIRS, PERIODS_PER_YEAR, naive_1n, sharpe, sharpe_diff_hac  # noqa: E402

COST_GRID_BPS = [0.0, 2.5, 5.0, 10.0, 20.0, 50.0]
MAX_BREAKEVEN_BPS = 200.0


def gross_and_turnover(db_path: str) -> tuple[pd.DataFrame, pd.DataFrame, float]:
    """Gross returns and turnover by date (columns = strategies, 1/N included), and the run's q."""
    with sqlite3.connect(db_path) as conn:
        df = pd.read_sql_query("SELECT * FROM backtest_results", conn)
    df["rebalance_date"] = pd.to_datetime(df["rebalance_date"])
    dates = pd.DatetimeIndex(sorted(df["rebalance_date"].unique()))
    frame = pd.concat([df, naive_1n(dates)], ignore_index=True)
    frame["gross"] = frame["realized_return"] + frame["transaction_cost"]
    gross = frame.pivot(index="rebalance_date", columns="arm_name", values="gross").dropna()
    turnover = frame.pivot(index="rebalance_date", columns="arm_name", values="turnover").loc[gross.index]
    return gross, turnover, float(df["risk_aversion"].iloc[0])


def breakeven_bps(gross: pd.DataFrame, turnover: pd.DataFrame, arm: str) -> float:
    """Cost (bp) at which `arm` has the same net Sharpe ratio as 1/N; NaN if none below MAX_BREAKEVEN_BPS."""
    def gap(c: float) -> float:
        net = gross - c / 1e4 * turnover
        return sharpe(net[arm].values) - sharpe(net["naive_1n"].values)
    lo, hi = gap(0.0), gap(MAX_BREAKEVEN_BPS)
    if lo <= 0:
        return 0.0
    return float(brentq(gap, 0.0, MAX_BREAKEVEN_BPS)) if hi < 0 else np.nan


def main() -> None:
    db_paths = sys.argv[1:]
    if not db_paths:
        sys.exit("usage: python -m experiments.cost_sensitivity <results.db> [...]")

    metrics, tests, breakeven = [], [], []
    for db_path in db_paths:
        run = os.path.splitext(os.path.basename(db_path))[0]
        gross, turnover, q = gross_and_turnover(db_path)
        for c in COST_GRID_BPS:
            net = gross - c / 1e4 * turnover
            for arm in net.columns:
                metrics.append({"run": run, "q": q, "cost_bps": c, "strategy": arm, "weeks": len(net),
                                "net_sharpe": sharpe(net[arm].values),
                                "annual_cost_pct": float((c / 1e4 * turnover[arm]).mean() * PERIODS_PER_YEAR * 100)})
            for a, b in PAIRS:
                d, se, p = sharpe_diff_hac(net[a].values, net[b].values)
                tests.append({"run": run, "q": q, "cost_bps": c, "pair": f"{a} - {b}", "diff": d, "se": se, "p": p})
        for arm in ("markowitz", "qaoa"):
            breakeven.append({"run": run, "q": q, "strategy": arm,
                              "avg_turnover_per_rebalance": float(turnover[arm].mean()),
                              "breakeven_vs_1n_bps": breakeven_bps(gross, turnover, arm)})
        print(f"{run}: {len(gross)} dates")

    metrics, tests, breakeven = pd.DataFrame(metrics), pd.DataFrame(tests), pd.DataFrame(breakeven)
    os.makedirs(OUT_DIR, exist_ok=True)
    metrics.to_csv(os.path.join(OUT_DIR, "cost_sensitivity.csv"), index=False)
    tests.to_csv(os.path.join(OUT_DIR, "cost_sensitivity_tests.csv"), index=False)
    breakeven.to_csv(os.path.join(OUT_DIR, "cost_breakeven.csv"), index=False)

    with pd.option_context("display.width", 220, "display.max_columns", None, "display.precision", 3):
        print("\n== Net Sharpe ratio by cost (bp) ==")
        print(metrics.pivot_table(index=["run", "strategy"], columns="cost_bps", values="net_sharpe").to_string())
        print("\n== HAC p-value of the Sharpe difference by cost (bp) ==")
        print(tests.pivot_table(index=["run", "pair"], columns="cost_bps", values="p").to_string())
        print("\n== Break-even cost against 1/N ==")
        print(breakeven.to_string(index=False))
    print(f"\nWrote cost_sensitivity.csv, cost_sensitivity_tests.csv and cost_breakeven.csv to {OUT_DIR}")


if __name__ == "__main__":
    main()
