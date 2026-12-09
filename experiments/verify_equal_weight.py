"""
verify_equal_weight.py
======================
Checks, on every stored rebalance date, that QAOA returned the exact optimum
among equally weighted portfolios (REVIEW points 8 and 9).

For each date in the results database the script rebuilds the request the
orchestrator sent (Ledoit-Wolf Sigma x MU_HAT_HORIZON_DAYS, caps, mu_hat) and
confirms that its SHA-256 hashes match the stored ones, so every number comes
from the inputs the solvers actually saw. It then computes f*_EW with
qaoa-service's brute_force_solver, which enumerates every cap-admissible
cardinality B and every B-subset of the eligible assets, and splits the gap to
the Markowitz objective, (F(w*) - f_QAOA) / |F(w*)|, into the cost of the
equal-weight restriction and QAOA suboptimality (paper eq. 4).

Block search alone only guarantees swap-optimality; this enumeration is what
shows the returned portfolio is the global equal-weight optimum.

DB_PATH selects the results database (default: results.db at the repo root,
as for the orchestrator). MU_HAT_FILE and RETURNS_FILE must point at the files
that backtest used; a hash mismatch means they don't.

    DB_PATH=experiments/output/full/nn_q1.0.db python -m experiments.verify_equal_weight

Writes one row per date to experiments/output/verify_equal_weight.csv.
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys

import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "qaoa-service"))
sys.path.insert(0, ROOT)
from app.solver import brute_force_solver  # noqa: E402
from backtest_orchestrator.config import settings  # noqa: E402
from backtest_orchestrator.forecaster import MU_HAT_HORIZON_DAYS, get_mu_hat  # noqa: E402
from data_loader.lookup import caps_for_date, sigma_for_date  # noqa: E402
from results_store.db import compute_hash  # noqa: E402

OUT_FILE = os.path.join(ROOT, "experiments", "output", "verify_equal_weight.csv")
ARMS = ("markowitz", "qaoa")
# OSQP leaves weights of order 1e-9 on assets it does not hold; they are not holdings.
HOLDING_TOL = 1e-4


def objective(weights_json: str, tickers: list[str], mu: np.ndarray, sigma: np.ndarray, q: float) -> tuple[float, int]:
    w = json.loads(weights_json)
    w = np.array([w[t] for t in tickers])
    return float(mu @ w - q * w @ sigma @ w), int((w > HOLDING_TOL).sum())


def load_results(db_path: str) -> dict[str, pd.DataFrame]:
    """Stored records by rebalance date (indexed by arm), for dates where both arms have one."""
    with sqlite3.connect(db_path) as conn:
        results = pd.read_sql_query("SELECT * FROM backtest_results", conn)
    return {date: g.set_index("arm_name") for date, g in results.groupby("rebalance_date")
            if set(ARMS) <= set(g["arm_name"])}


def rebuild_request(date: str, records: pd.DataFrame) -> dict:
    """The request the orchestrator sent on `date`, and whether it hashes to what was stored."""
    sigma_df = sigma_for_date(date, settings.window_days)
    tickers = list(sigma_df.columns)
    caps = caps_for_date(date, settings.window_days)
    mu_hat = get_mu_hat(date, tickers)
    sigma = (sigma_df * MU_HAT_HORIZON_DAYS).values.tolist()

    hashes = (compute_hash(sigma), compute_hash(mu_hat), compute_hash(caps))
    stored = [tuple(records.loc[arm, ["sigma_hash", "mu_hat_hash", "caps_hash"]]) for arm in ARMS]
    return {"tickers": tickers, "mu_hat": mu_hat, "sigma": sigma, "caps": caps,
            "risk_aversion": float(records.loc["qaoa", "risk_aversion"]),
            "inputs_match": all(h == hashes for h in stored)}


def verify_date(date: str, records: pd.DataFrame) -> dict:
    req = rebuild_request(date, records)
    tickers, q = req["tickers"], req["risk_aversion"]
    mu, S = np.array(req["mu_hat"]), np.array(req["sigma"])
    f_qaoa, b = objective(records.loc["qaoa", "weights"], tickers, mu, S, q)
    f_markowitz, n_markowitz = objective(records.loc["markowitz", "weights"], tickers, mu, S, q)
    _, f_ew = brute_force_solver(tickers, req["mu_hat"], req["sigma"], q, req["caps"])

    return {"rebalance_date": date, "inputs_match": req["inputs_match"],
            "qaoa_cardinality": b, "markowitz_holdings": n_markowitz,
            "f_markowitz": f_markowitz, "f_ew": f_ew, "f_qaoa": f_qaoa}


def main() -> None:
    db_path = os.environ.get("DB_PATH", os.path.join(ROOT, "results.db"))
    rows = [verify_date(date, records) for date, records in load_results(db_path).items()]
    out = pd.DataFrame(rows)
    out["qaoa_is_ew_optimum"] = np.isclose(out.f_qaoa, out.f_ew, rtol=1e-9, atol=0)
    scale = out.f_markowitz.abs()
    out["gap"] = (out.f_markowitz - out.f_qaoa) / scale
    out["gap_restriction"] = (out.f_markowitz - out.f_ew) / scale
    out["gap_qaoa"] = (out.f_ew - out.f_qaoa) / scale

    os.makedirs(os.path.dirname(OUT_FILE), exist_ok=True)
    out.to_csv(OUT_FILE, index=False)

    def iqr(s: pd.Series) -> str:
        q1, med, q3 = s.quantile([0.25, 0.5, 0.75])
        return f"{med:.2%} (IQR {q1:.2%} to {q3:.2%})"

    print(f"Results database:            {db_path}")
    print(f"Dates with both arms:        {len(out)}")
    print(f"Rebuilt inputs match hashes: {out.inputs_match.mean():.2%}")
    print(f"QAOA = enumerated f*_EW:     {out.qaoa_is_ew_optimum.mean():.2%} "
          f"(max |f_QAOA - f*_EW| = {np.abs(out.f_qaoa - out.f_ew).max():.2e})")
    print(f"Markowitz >= f*_EW:          {(out.f_markowitz >= out.f_ew - 1e-12).mean():.2%}")
    print(f"Relative gap:                {iqr(out.gap)}")
    print(f"  equal-weight restriction:  {iqr(out.gap_restriction)}")
    print(f"  QAOA suboptimality:        max {out.gap_qaoa.max():.2e}")
    print("QAOA cardinality (%):        "
          + ", ".join(f"B={b}: {s:.1f}" for b, s in (out.qaoa_cardinality.value_counts(normalize=True).sort_index() * 100).items()))
    print(f"Markowitz holdings:          mean {out.markowitz_holdings.mean():.2f} "
          f"(range {out.markowitz_holdings.min()} to {out.markowitz_holdings.max()})")
    print(f"\nWrote {OUT_FILE}")


if __name__ == "__main__":
    main()
