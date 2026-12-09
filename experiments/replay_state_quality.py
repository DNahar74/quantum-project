"""
replay_state_quality.py
=======================
Table 2 state-quality and cost rows, and the depth study (Fig. 2), computed on
the exact requests of a stored backtest (REVIEW points 6 and 10).

Every stored request is rebuilt and hash-checked (see verify_equal_weight),
then re-solved by qaoa-service's solve_qaoa with its default settings. The
service's _qaoa_select is replaced by a copy that performs the same steps and
also records the trained state of every QAOA run, block-search blocks
included. A replay counts as faithful only if every rebuilt portfolio equals
the stored QAOA portfolio; the summary reports that share.

Per QAOA run (one register of k qubits, cardinality b) it records:
  p_sol                 probability of the bitstring the readout returns
  p_sol / 2^-k          against the uniform state over all bitstrings
  p_sol / (1/C(k,b))    against the uniform distribution over feasible bitstrings
  p_sol | feasible      the same, with the trained state conditioned on feasibility
  rank, whether the returned / most probable bitstrings coincide, the feasible
  mass, the most-probable-feasible readout and its normalised loss
  (f_returned - f_mpf) / (f_max - f_min), the feasible-conditioned approximation
  ratio, and COBYLA's evaluation count.

The depth study re-solves every DEPTH_EVERY-th date at p = 2 and 3 (p = 1 comes
from the main pass) and checks whether the returned portfolio changes.

DB_PATH, MU_HAT_FILE and RETURNS_FILE work as in verify_equal_weight.
REPLAY_WORKERS sets the number of processes (default: all cores).

    DB_PATH=experiments/output/full/nn_q1.0.db python -m experiments.replay_state_quality

Writes replay_runs.csv (one row per QAOA run), replay_dates.csv (one row per
date and depth), replay_table2.csv and replay_depth.csv to experiments/output/.
"""
from __future__ import annotations

import json
import os
import sys
from concurrent.futures import ProcessPoolExecutor

import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "qaoa-service"))
sys.path.insert(0, ROOT)
import app.solver as solver  # noqa: E402
from experiments.verify_equal_weight import HOLDING_TOL, load_results, rebuild_request  # noqa: E402

OUT_DIR = os.path.join(ROOT, "experiments", "output")
DEPTHS = (1, 2, 3)
DEPTH_EVERY = 10

_runs: list[dict] = []


def state_metrics(states: np.ndarray, probs: np.ndarray, values: np.ndarray, feasible: np.ndarray, i: int) -> dict:
    k = states.shape[1]
    f, p = values[feasible], probs[feasible]
    fmax, fmin = f.max(), f.min()
    span = fmax - fmin
    n_feasible = int(feasible.sum())
    p_sol = float(probs[i])
    most_probable = int(np.argmax(probs))
    mpf = int(np.flatnonzero(feasible)[np.argmax(p)])
    return {
        "p_sol": p_sol,
        "p_sol_over_2k": p_sol * 2**k,
        "p_sol_over_feasible_uniform": p_sol * n_feasible,
        "p_sol_given_feasible_over_uniform": p_sol / p.sum() * n_feasible,
        "rank": int((probs > p_sol).sum()) + 1,
        "returned_is_most_probable": most_probable == i,
        "most_probable_is_feasible": bool(feasible[most_probable]),
        "mpf_is_returned": mpf == i,
        "mpf_loss": float((values[i] - values[mpf]) / span) if span > 0 else 0.0,
        "feasible_mass": float(p.sum()),
        "feasible_mass_uniform": n_feasible / 2**k,
        "approx_ratio": float(((p @ f) / p.sum() - fmin) / span) if span > 0 else np.nan,
        "approx_ratio_uniform": float((f.mean() - fmin) / span) if span > 0 else np.nan,
        "all_feasible_sampled": bool((p >= solver.MIN_PROBABILITY).all()),
        "readout_is_register_optimum": bool(values[i] >= fmax - 1e-12 * abs(fmax)),
    }


def recording_select(lin, quad, b, penalty, reps, maxiter):
    """solver._qaoa_select, step for step, recording the trained state of the run."""
    k = len(lin)
    L, Q = solver._qubo(lin, quad, b, penalty)
    states = ((np.arange(2**k)[:, None] >> np.arange(k)) & 1).astype(np.int8)
    energy = states @ L + ((states @ Q) * states).sum(axis=1)

    probabilities = solver._qaoa_circuit(energy)
    res = solver.COBYLA(maxiter=maxiter).minimize(
        lambda a: float(probabilities(a) @ energy), x0=np.full(2 * reps, np.pi / 4)
    )
    probs = probabilities(res.x)
    feasible = states.sum(axis=1) == b
    sampled = feasible & (probs >= solver.MIN_PROBABILITY)
    run = {"depth": reps, "k": k, "b": b, "nfev": res.nfev, "maxiter": maxiter}
    if not sampled.any():
        _runs.append(run)
        return None, None
    i = int(np.flatnonzero(sampled)[np.argmin(energy[sampled])])
    values = states @ lin + ((states @ quad) * states).sum(axis=1)
    _runs.append({**run, **state_metrics(states, probs, values, feasible, i)})
    return states[i].astype(int), float(probs[i])


def _patch_solver() -> None:
    solver._qaoa_select = recording_select   # solve_qaoa and _block_search look it up in the module


def replay_date(task: tuple[str, pd.DataFrame, tuple[int, ...]]) -> tuple[list[dict], list[dict]]:
    date, records, depths = task
    req = rebuild_request(date, records)
    tickers = req["tickers"]
    stored = json.loads(records.loc["qaoa", "weights"])
    runs, dates = [], []
    for reps in depths:
        _runs.clear()
        weights, _, _, status, meta = solver.solve_qaoa(
            tickers, req["mu_hat"], req["sigma"], req["risk_aversion"], req["caps"], reps=reps)
        dates.append({
            "rebalance_date": date, "depth": reps, "inputs_match": req["inputs_match"], "status": status,
            "B": meta["B"], "qaoa_runs": meta["qaoa_runs"], "n_qubits": meta["n_qubits"],
            "cobyla_evals": sum(r["nfev"] for r in _runs),
            "holdings": "|".join(t for t in tickers if weights[t] > HOLDING_TOL),
            "matches_stored": bool(np.allclose([weights[t] for t in tickers], [stored[t] for t in tickers],
                                               rtol=0, atol=1e-12)),
        })
        runs.extend({"rebalance_date": date, **r} for r in _runs)
    return runs, dates


def _iqr(s: pd.Series, fmt: str) -> str:
    q1, med, q3 = s.quantile([0.25, 0.5, 0.75])
    return f"{format(med, fmt)} ({format(q1, fmt)} to {format(q3, fmt)})"


def table2(runs: pd.DataFrame, dates: pd.DataFrame, solve_ms: pd.Series) -> pd.DataFrame:
    r = runs[runs.depth == 1]
    d = dates[dates.depth == 1]
    differs = r[~r.mpf_is_returned.astype(bool)]
    rows = [
        ("Dates replayed", f"{len(d)}"),
        ("Rebuilt inputs match stored hashes", f"{d.inputs_match.mean():.2%}"),
        ("Replayed portfolio equals stored QAOA portfolio", f"{d.matches_stored.mean():.2%}"),
        ("QAOA runs", f"{len(r)}"),
        ("Register size k, mean (max)", f"{r.k.mean():.1f} ({r.k.max()})"),
        ("p_sol, median (IQR)", _iqr(r.p_sol, ".2%")),
        ("p_sol / 2^-k, median", f"{r.p_sol_over_2k.median():.2f}"),
        ("p_sol / (1/C(k,B)), median (IQR)", _iqr(r.p_sol_over_feasible_uniform, ".3f")),
        ("  runs with p_sol below feasible-uniform", f"{(r.p_sol_over_feasible_uniform < 1).mean():.1%}"),
        ("p_sol given feasible / (1/C(k,B)), median", f"{r.p_sol_given_feasible_over_uniform.median():.3f}"),
        ("Returned bitstring is the most probable state", f"{r.returned_is_most_probable.mean():.1%}"),
        ("Most probable state is feasible", f"{r.most_probable_is_feasible.mean():.1%}"),
        ("Probability on feasible bitstrings (uniform)",
         f"{r.feasible_mass.mean():.1%} ({r.feasible_mass_uniform.mean():.1%})"),
        ("Most probable feasible bitstring is the returned one", f"{r.mpf_is_returned.mean():.1%}"),
        ("Normalized loss of most-probable-feasible readout, when it differs",
         f"{differs.mpf_loss.mean():.3f}" if len(differs) else "n/a"),
        ("Approximation ratio (uniform feasible)",
         f"{r.approx_ratio.mean():.3f} ({r.approx_ratio_uniform.mean():.3f})"),
        ("Every feasible bitstring above the readout threshold", f"{r.all_feasible_sampled.mean():.1%} of runs"),
        ("Readout returned the register's best feasible bitstring", f"{r.readout_is_register_optimum.mean():.1%}"),
        ("QAOA runs per rebalance", f"{d.qaoa_runs.mean():.1f}"),
        ("COBYLA evaluations per run (budget 100)", f"{r.nfev.mean():.1f}"),
        ("  runs that used the whole budget", f"{(r.nfev >= r.maxiter).mean():.1%}"),
        ("Circuit evaluations per rebalance", f"{d.cobyla_evals.mean():,.0f}"),
        ("Median solve time in the stored backtest, QAOA / QP (ms)",
         f"{solve_ms['qaoa']:.0f} / {solve_ms['markowitz']:.1f}"),
    ]
    return pd.DataFrame(rows, columns=["row", "value"])


def depth_table(runs: pd.DataFrame, dates: pd.DataFrame) -> tuple[pd.DataFrame, float]:
    study = dates.groupby("rebalance_date").depth.nunique() == len(DEPTHS)
    study = study[study].index
    r = runs[runs.rebalance_date.isin(study)]
    out = r.groupby("depth").agg(
        runs=("p_sol", "size"),
        p_sol_over_2k_median=("p_sol_over_2k", "median"),
        p_sol_over_feasible_uniform_median=("p_sol_over_feasible_uniform", "median"),
        feasible_mass=("feasible_mass", "mean"),
        approx_ratio=("approx_ratio", "mean"),
        approx_ratio_uniform=("approx_ratio_uniform", "mean"),
        nfev_mean=("nfev", "mean"),
        budget_exhausted=("nfev", lambda s: (s >= r.loc[s.index, "maxiter"]).mean()),
    ).reset_index()
    out.insert(1, "dates", len(study))
    same = (dates[dates.rebalance_date.isin(study)].groupby("rebalance_date").holdings.nunique() == 1).mean()
    return out, float(same)


def main() -> None:
    db_path = os.environ.get("DB_PATH", os.path.join(ROOT, "results.db"))
    workers = int(os.environ.get("REPLAY_WORKERS", os.cpu_count() or 1))
    results = load_results(db_path)
    all_dates = sorted(results)
    study = set(all_dates[::DEPTH_EVERY])
    tasks = [(date, results[date], DEPTHS if date in study else (1,)) for date in all_dates]
    print(f"Replaying {len(tasks)} dates from {db_path} ({len(study)} with the depth study) on {workers} processes")

    runs, dates = [], []
    _patch_solver()
    with ProcessPoolExecutor(max_workers=workers, initializer=_patch_solver) as pool:
        for n, (r, d) in enumerate(pool.map(replay_date, tasks, chunksize=8), 1):
            runs.extend(r)
            dates.extend(d)
            if n % 500 == 0:
                print(f"  {n} / {len(tasks)} dates")
    runs, dates = pd.DataFrame(runs), pd.DataFrame(dates)

    solve_ms = pd.Series({arm: np.median([float(rec.loc[arm, "solve_time_ms"]) for rec in results.values()])
                          for arm in ("markowitz", "qaoa")})
    t2 = table2(runs, dates, solve_ms)
    depth, same = depth_table(runs, dates)

    os.makedirs(OUT_DIR, exist_ok=True)
    runs.to_csv(os.path.join(OUT_DIR, "replay_runs.csv"), index=False)
    dates.to_csv(os.path.join(OUT_DIR, "replay_dates.csv"), index=False)
    t2.to_csv(os.path.join(OUT_DIR, "replay_table2.csv"), index=False)
    depth.to_csv(os.path.join(OUT_DIR, "replay_depth.csv"), index=False)

    with pd.option_context("display.width", 220, "display.max_columns", None, "display.precision", 3,
                           "display.max_colwidth", 80):
        print("\n== Table 2: trained state and cost (p = 1) ==")
        print(t2.to_string(index=False))
        print(f"\n== Depth study ({depth.dates.iloc[0]} dates); same portfolio at every depth on {same:.1%} ==")
        print(depth.to_string(index=False))
    print(f"\nWrote replay_runs.csv, replay_dates.csv, replay_table2.csv and replay_depth.csv to {OUT_DIR}")


if __name__ == "__main__":
    main()
