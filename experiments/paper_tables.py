"""
paper_tables.py
===============
Tables 3 and 4, the statistics quoted in Section VI-C, and Figures 2-5 of the
paper, all computed from one results database so that every number comes from
the same requests (REVIEW point 6).

Table 3, per strategy and net of costs: annualised geometric return over
calendar time, annualised volatility, net and gross Sharpe ratio, maximum
drawdown and the date it was reached, average turnover per rebalance, and
annual cost (total cost per calendar year). Naive 1/N is built as in
q_sensitivity (target-weight turnover, so it pays cost once); its drift-based
turnover and net Sharpe ratio are reported as well.
Table 4: net Sharpe ratio by sub-period, with the HAC p-value of Markowitz
versus QAOA.
Section VI-C: HAC tests of every pair, net and gross; correlation of the two
arms' returns; holdings in common; how often QAOA's selection repeats; and
the concentration of the Markowitz portfolio.
Fig. 2 reads replay_depth.csv, written by replay_state_quality.

    DB_PATH=experiments/output/full/nn_q1.0.db python -m experiments.paper_tables

RETURNS_FILE, BACKTEST_REBALANCE, BACKTEST_START_DATE and BACKTEST_END_DATE
must match the run. Requires matplotlib. Writes CSV tables and PDF figures to
experiments/output/paper/.
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys

import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from backtest_orchestrator import orchestrator  # noqa: E402
from backtest_orchestrator.config import settings  # noqa: E402
from experiments.q_sensitivity import PAIRS, PERIODS_PER_YEAR, naive_1n, sharpe, sharpe_diff_hac  # noqa: E402
from experiments.verify_equal_weight import HOLDING_TOL  # noqa: E402

OUT_DIR = os.path.join(os.environ.get("EXPERIMENTS_OUT_DIR", os.path.join(ROOT, "experiments", "output")), "paper")
DEPTH_FILE = os.path.join(ROOT, "experiments", "output", "replay_depth.csv")
STRATEGIES = {"markowitz": "Markowitz QP", "qaoa": "QAOA", "naive_1n": "Naive 1/N"}
SUBPERIODS = [("1931-1969", None, "1969-12-31"), ("1970-1999", "1970-01-01", "1999-12-31"),
              ("2000-2026", "2000-01-01", None)]
CAP_CEILING = 0.40   # hard_ceiling of data_loader.lookup.caps_for_date


def load(db_path: str) -> tuple[dict[str, pd.DataFrame], dict[str, pd.DataFrame]]:
    """Per-date series (columns = strategies, 1/N included) and each arm's weights."""
    with sqlite3.connect(db_path) as conn:
        df = pd.read_sql_query("SELECT * FROM backtest_results", conn)
    df["rebalance_date"] = pd.to_datetime(df["rebalance_date"])
    dates = pd.DatetimeIndex(sorted(df["rebalance_date"].unique()))
    frame = pd.concat([df, naive_1n(dates)], ignore_index=True)
    frame["gross"] = frame["realized_return"] + frame["transaction_cost"]
    series = {col: frame.pivot(index="rebalance_date", columns="arm_name", values=col).dropna()
              for col in ("realized_return", "gross", "turnover", "transaction_cost")}
    weights = {}
    for arm, g in df.sort_values("rebalance_date").groupby("arm_name"):
        weights[arm] = pd.DataFrame([json.loads(w) for w in g["weights"]], index=g["rebalance_date"])
    return series, weights


def backtest_window() -> tuple[pd.DataFrame, pd.Timestamp]:
    returns_file = os.environ.get("RETURNS_FILE", os.path.join(ROOT, "data", "processed", "daily_returns.csv"))
    returns_df = pd.read_csv(returns_file, index_col="date", parse_dates=["date"])
    start, end = orchestrator.resolve_backtest_bounds(
        returns_df,
        os.environ.get("BACKTEST_START_DATE", settings.start_date),
        os.environ.get("BACKTEST_END_DATE", settings.end_date),
        min_window_days=settings.window_days,
    )
    return returns_df.loc[start:end], end


def naive_drift_turnover(period: pd.DataFrame, dates: pd.DatetimeIndex, end: pd.Timestamp) -> pd.Series:
    """1/N turnover measured against the weights after each holding period's price moves."""
    schedule = pd.DatetimeIndex(orchestrator.rebalance_dates(period.index, settings.rebalance))
    w = np.full(period.shape[1], 1.0 / period.shape[1])
    turnover, drifted = [], None
    for date in dates:
        later = schedule[schedule > date]
        hold = period.loc[(period.index > date) & (period.index <= (later[0] if len(later) else end))]
        growth = (1 + hold).prod().values
        turnover.append(1.0 if drifted is None else float(np.abs(w - drifted).sum()))
        drifted = w * growth / (w @ growth)
    return pd.Series(turnover, index=dates)


def performance(net: pd.Series, gross: pd.Series, turnover: pd.Series, cost: pd.Series, years: float) -> dict:
    wealth = (1 + net).cumprod()
    drawdown = 1 - wealth / np.maximum(wealth.cummax(), 1.0)
    return {
        "ann_return_pct": (wealth.iloc[-1] ** (1 / years) - 1) * 100,
        "ann_volatility_pct": net.std(ddof=1) * np.sqrt(PERIODS_PER_YEAR) * 100,
        "sharpe": sharpe(net.values),
        "gross_sharpe": sharpe(gross.values),
        "max_drawdown_pct": drawdown.max() * 100,
        "max_drawdown_date": drawdown.idxmax().date().isoformat(),
        "avg_turnover": turnover.mean(),
        "ann_cost_pct": cost.sum() / years * 100,
    }


def hac_tests(net: pd.DataFrame, gross: pd.DataFrame) -> pd.DataFrame:
    rows = []
    for a, b in PAIRS:
        row = {"pair": f"{a} - {b}"}
        for label, table in (("net", net), ("gross", gross)):
            d, se, p = sharpe_diff_hac(table[a].values, table[b].values)
            row.update({f"{label}_diff": d, f"{label}_se": se, f"{label}_p": p})
        rows.append(row)
    return pd.DataFrame(rows)


def subperiods(net: pd.DataFrame) -> pd.DataFrame:
    rows = []
    for label, lo, hi in SUBPERIODS:
        sub = net.loc[lo:hi]
        _, _, p = sharpe_diff_hac(sub["markowitz"].values, sub["qaoa"].values)
        rows.append({"period": label, "periods": len(sub), **{s: sharpe(sub[s].values) for s in STRATEGIES},
                     "p_markowitz_vs_qaoa": p})
    return pd.DataFrame(rows)


def arm_statistics(net: pd.DataFrame, weights: dict[str, pd.DataFrame]) -> pd.DataFrame:
    w_m, w_q = (weights[arm].loc[net.index] for arm in ("markowitz", "qaoa"))
    held_m, held_q = w_m > HOLDING_TOL, w_q > HOLDING_TOL
    n_m = held_m.sum(axis=1)
    stats = {
        "Correlation of net returns, Markowitz vs QAOA": net["markowitz"].corr(net["qaoa"]),
        "Industries held in common, mean": (held_m & held_q).sum(axis=1).mean(),
        "Dates on which every QAOA holding is also held by Markowitz": ((held_q & ~held_m).sum(axis=1) == 0).mean(),
        "Dates on which QAOA keeps the previous selection": (held_q == held_q.shift()).all(axis=1).iloc[1:].mean(),
        "Dates on which Markowitz keeps the previous holdings": (held_m == held_m.shift()).all(axis=1).iloc[1:].mean(),
        "Markowitz holdings, mean": n_m.mean(),
        "Markowitz holdings, min": n_m.min(),
        "Markowitz holdings, max": n_m.max(),
        f"Dates with a Markowitz weight at the {CAP_CEILING:.0%} ceiling": (w_m.max(axis=1) >= CAP_CEILING - 1e-6).mean(),
        "QAOA holdings, mean": held_q.sum(axis=1).mean(),
    }
    return pd.DataFrame({"statistic": list(stats), "value": list(stats.values())})


def figures(net: pd.DataFrame, weights: dict[str, pd.DataFrame]) -> list[str]:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    plt.rcParams.update({"font.size": 8, "axes.spines.top": False, "axes.spines.right": False})
    labels = {"markowitz": STRATEGIES["markowitz"], "qaoa": STRATEGIES["qaoa"]}
    written = []

    def save(fig, name):
        path = os.path.join(OUT_DIR, name)
        fig.savefig(path, bbox_inches="tight")
        plt.close(fig)
        written.append(name)

    if os.path.exists(DEPTH_FILE):
        depth = pd.read_csv(DEPTH_FILE)
        fig, (left, right) = plt.subplots(1, 2, figsize=(3.5, 1.6))
        left.plot(depth.depth, depth.p_sol_over_2k_median, "o-", label=r"$p_{sol}/2^{-k}$")
        left.plot(depth.depth, depth.p_sol_over_feasible_uniform_median, "s-",
                  label=r"$p_{sol}/\binom{k}{B}^{-1}$")
        left.axhline(1.0, color="gray", ls="--", lw=0.8)
        left.set(xlabel="Depth $p$", ylabel="Ratio to uniform", xticks=depth.depth, ylim=(0, 3.4))
        left.legend(frameon=False, fontsize=6, loc="upper center", ncol=2, handlelength=1.2, columnspacing=0.8)
        right.plot(depth.depth, depth.approx_ratio, "o-")
        right.plot(depth.depth, depth.approx_ratio_uniform, "--", color="gray", lw=0.8)
        right.set(xlabel="Depth $p$", ylabel="Approximation ratio", xticks=depth.depth, ylim=(0.40, 0.60))
        fig.tight_layout()
        save(fig, "fig2_depth.pdf")

    fig, ax = plt.subplots(figsize=(3.5, 2.0))
    for arm, label in labels.items():
        ax.plot(net.index, (1 + net[arm]).cumprod(), lw=0.8, label=label)
    ax.set(yscale="log", ylabel="Growth of \\$1 (log scale)")
    ax.legend(frameon=False)
    save(fig, "fig3_cumulative.pdf")

    fig, ax = plt.subplots(figsize=(3.5, 2.0))
    for arm, label in labels.items():
        wealth = (1 + net[arm]).cumprod()
        ax.plot(net.index, -100 * (1 - wealth / np.maximum(wealth.cummax(), 1.0)), lw=0.6, label=label)
    ax.set(ylabel="Drawdown (%)")
    ax.legend(frameon=False, ncol=2)
    save(fig, "fig4_drawdown.pdf")

    yearly = {arm: weights[arm].loc[net.index].groupby(net.index.year).mean() for arm in labels}
    vmax = max(y.values.max() for y in yearly.values())
    fig, axes = plt.subplots(2, 1, figsize=(7.16, 4.2), sharex=True)
    for ax, (arm, label) in zip(axes, labels.items()):
        y = yearly[arm]
        im = ax.imshow(y.T.values, aspect="auto", cmap="Greys", vmin=0, vmax=vmax,
                       extent=(y.index[0] - 0.5, y.index[-1] + 0.5, len(y.columns) - 0.5, -0.5))
        ax.set(yticks=range(len(y.columns)), yticklabels=y.columns, title=label)
    axes[-1].set_xlabel("Year")
    fig.colorbar(im, ax=axes, label="Mean weight over the year")
    save(fig, "fig5_weights.pdf")
    return written


def main() -> None:
    db_path = os.environ.get("DB_PATH", os.path.join(ROOT, "results.db"))
    series, weights = load(db_path)
    net, gross, turnover, cost = (series[k] for k in ("realized_return", "gross", "turnover", "transaction_cost"))
    period, end = backtest_window()
    years = (end - net.index[0]).days / 365.25

    table3 = pd.DataFrame([{"strategy": label, **performance(net[s], gross[s], turnover[s], cost[s], years)}
                           for s, label in STRATEGIES.items()])
    drift = naive_drift_turnover(period, net.index, end)
    drift_net = gross["naive_1n"] - settings.tcost_bps / 1e4 * drift
    tests, table4, stats = hac_tests(net, gross), subperiods(net), arm_statistics(net, weights)
    stats = pd.concat([stats, pd.DataFrame({
        "statistic": ["Naive 1/N drift-based turnover, mean", "Naive 1/N net Sharpe with drift-based turnover",
                      "Rebalances", "Calendar years"],
        "value": [drift.mean(), sharpe(drift_net.values), len(net), years]})], ignore_index=True)

    os.makedirs(OUT_DIR, exist_ok=True)
    table3.to_csv(os.path.join(OUT_DIR, "table3.csv"), index=False)
    table4.to_csv(os.path.join(OUT_DIR, "table4.csv"), index=False)
    tests.to_csv(os.path.join(OUT_DIR, "hac_tests.csv"), index=False)
    stats.to_csv(os.path.join(OUT_DIR, "section_vi_c.csv"), index=False)
    written = figures(net, weights)

    with pd.option_context("display.width", 220, "display.max_columns", None, "display.precision", 3,
                           "display.max_colwidth", 70):
        print(f"Results database: {db_path} ({len(net)} rebalances, {net.index[0].date()} to {end.date()}, "
              f"{settings.rebalance}, {settings.tcost_bps:g} bp)")
        print("\n== Table 3 ==")
        print(table3.to_string(index=False))
        print("\n== HAC tests (annualised Sharpe differences) ==")
        print(tests.to_string(index=False))
        print("\n== Table 4 ==")
        print(table4.to_string(index=False))
        print("\n== Section VI-C ==")
        print(stats.to_string(index=False))
    print(f"\nWrote table3.csv, table4.csv, hac_tests.csv, section_vi_c.csv and {', '.join(written)} to {OUT_DIR}")


if __name__ == "__main__":
    main()
