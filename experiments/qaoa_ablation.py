"""
qaoa_ablation.py
================
Checks whether the near-uniform trained QAOA state reported in the paper
(Table 2, Fig. 2) comes from the formulation or from under-training
(REVIEW point 3). qaoa-service is not modified.

Instances: for a random sample of rebalance dates the script rebuilds the
request the orchestrator sends (mu_hat from MU_HAT_FILE, 5 x Ledoit-Wolf
Sigma, caps, q = 1), runs the service's solve_qaoa on it, and records every
QAOA sub-problem the service solves, block-search blocks included. A sample
of those sub-problems is re-trained under each condition:

  default        COBYLA, 100 evaluations, angles at pi/4 (the service's setting)
  budget_1000    COBYLA, 1,000 evaluations, angles at pi/4
  random_init    COBYLA, 1,000 evaluations, random angles, N_RANDOM_INITS per instance
                 (random_init_best keeps the run with the lowest <H_C> per instance)
  penalty_x0.25, penalty_x0.1
                 smaller penalty, COBYLA, 1,000 evaluations, angles at pi/4
  grid           p = 1: grid over (gamma, beta), best GRID_POLISH points polished
                 by COBYLA with 1,000 evaluations

default, budget_1000 and random_init run at depths 1-3; the rest at p = 1.
The normalised energies are not integers, so <H_C> is not periodic in gamma:
the grid covers gamma up to 2 pi / (spread of the feasible energies), where
the cost layer has turned the feasible states' phases through one full turn.

Each trained state gets the paper's Table 2 metrics: p_sol / 2^-k, where
p_sol is the probability of the bitstring the service's readout returns;
whether that bitstring is the exact optimum; the probability on feasible
bitstrings; and the feasible-conditioned approximation ratio. The last two
are reported next to their values for the uniform state.

Run from the repo root with experiments/requirements.txt installed. These
are the services' pinned versions; COBYLA's evaluation counts differ across
scipy versions.

    python -m experiments.qaoa_ablation

ABLATION_DATES (default 40) and ABLATION_PER_DATE (default 3) set the sample
size. MU_HAT_FILE and RETURNS_FILE work as in the orchestrator. Writes the
runs, a summary by condition and depth, and the versions and inputs used to
experiments/output/.
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import sys
from importlib.metadata import version

import numpy as np
import pandas as pd
from qiskit_algorithms.optimizers import COBYLA

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "qaoa-service"))
sys.path.insert(0, ROOT)
import app.solver as solver  # noqa: E402
from backtest_orchestrator.forecaster import DEFAULT_MU_HAT_FILE, MU_HAT_HORIZON_DAYS, get_mu_hat  # noqa: E402
from data_loader.lookup import caps_for_date, sigma_for_date  # noqa: E402

OUT_DIR = os.path.join(ROOT, "experiments", "output")
RISK_AVERSION = 1.0      # the paper's q
WINDOW_DAYS = 252
SEED = 0
DEPTHS = (1, 2, 3)
DEFAULT_MAXITER = 100    # solve_qaoa's default
LONG_MAXITER = 1000
N_RANDOM_INITS = 5
PENALTY_SCALES = (0.25, 0.1)
GRID_GAMMA = 400
GRID_BETA = 60           # beta in [0, pi): the mixer's output probabilities repeat with period pi
GRID_POLISH = 5


class Instance:
    """One QAOA sub-problem: maximise lin.x + x.quad.x subject to sum(x) = b."""

    def __init__(self, lin: np.ndarray, quad: np.ndarray, b: int, penalty: float | None = None):
        self.lin, self.quad, self.b, self.k = lin, quad, b, len(lin)
        L, Q = solver._qubo(lin, quad, b, penalty)
        self.states = ((np.arange(2**self.k)[:, None] >> np.arange(self.k)) & 1).astype(np.int8)
        self.energy = self.states @ L + ((self.states @ Q) * self.states).sum(axis=1)
        self.probabilities = solver._qaoa_circuit(self.energy)
        self.feasible = self.states.sum(axis=1) == b
        self.values = self.states @ lin + ((self.states @ quad) * self.states).sum(axis=1)

    def with_penalty(self, scale: float) -> "Instance":
        quad_u = np.triu(self.quad) + np.triu(self.quad.T, 1)   # as solver._qubo folds it
        default = 2.0 * (np.abs(self.lin).sum() + np.abs(quad_u).sum()) or 1.0
        return Instance(self.lin, self.quad, self.b, default * scale)

    def expectation(self, angles: np.ndarray) -> float:
        return float(self.probabilities(angles) @ self.energy)

    def score(self, angles: np.ndarray) -> dict:
        probs = self.probabilities(angles)
        f, p = self.values[self.feasible], probs[self.feasible]
        fmax, fmin = f.max(), f.min()
        span = fmax - fmin

        # The service's readout: lowest-energy feasible bitstring with probability >= MIN_PROBABILITY.
        sampled = self.feasible & (probs >= solver.MIN_PROBABILITY)
        if sampled.any():
            i = np.flatnonzero(sampled)[np.argmin(self.energy[sampled])]
            p_sol, exact = float(probs[i]), bool(self.values[i] >= fmax - 1e-12 * abs(fmax))
        else:
            p_sol, exact = float("nan"), False

        return {
            "expected_energy": float(probs @ self.energy),
            "p_sol_ratio": p_sol * 2**self.k,
            "readout_exact": exact,
            "feasible_mass": float(p.sum()),
            "feasible_mass_uniform": float(self.feasible.mean()),
            "approx_ratio": float(((p @ f) / p.sum() - fmin) / span) if span > 0 else float("nan"),
            "approx_ratio_uniform": float((f.mean() - fmin) / span) if span > 0 else float("nan"),
        }


def qaoa_instances(date: pd.Timestamp) -> list[Instance]:
    """Every QAOA sub-problem qaoa-service solves for the orchestrator's request on `date`."""
    sigma_df = sigma_for_date(date, WINDOW_DAYS)
    tickers = list(sigma_df.columns)
    caps = caps_for_date(date, WINDOW_DAYS)
    mu_hat = get_mu_hat(date, tickers)
    sigma = (sigma_df * MU_HAT_HORIZON_DAYS).values.tolist()

    captured = []
    original = solver._qaoa_select

    def recording(lin, quad, b, penalty, reps, maxiter):
        captured.append(Instance(lin.copy(), quad.copy(), b))
        return original(lin, quad, b, penalty, reps, maxiter)

    solver._qaoa_select = recording   # solve_qaoa and _block_search look it up in the module
    try:
        solver.solve_qaoa(tickers, mu_hat, sigma, RISK_AVERSION, caps)
    finally:
        solver._qaoa_select = original
    return captured


def train(inst: Instance, maxiter: int, x0: np.ndarray) -> tuple[np.ndarray, int]:
    res = COBYLA(maxiter=maxiter).minimize(inst.expectation, x0=x0)
    return res.x, res.nfev


def grid_p1(inst: Instance) -> tuple[np.ndarray, int, float]:
    """Best p = 1 angles from a (gamma, beta) grid, its best points polished by COBYLA."""
    spread = np.ptp(inst.energy[inst.feasible])
    gamma_max = max(2 * np.pi, 2 * np.pi / spread) if spread > 0 else 2 * np.pi
    gammas = np.linspace(0, gamma_max, GRID_GAMMA, endpoint=False)
    betas = np.linspace(0, np.pi, GRID_BETA, endpoint=False)
    values = np.array([[inst.expectation(np.array([g, b])) for b in betas] for g in gammas])

    best_angles, best_value, nfev = None, np.inf, values.size
    for flat in np.argsort(values, axis=None)[:GRID_POLISH]:
        gi, bi = np.unravel_index(flat, values.shape)
        angles, n = train(inst, LONG_MAXITER, np.array([gammas[gi], betas[bi]]))
        nfev += n
        if inst.expectation(angles) < best_value:
            best_angles, best_value = angles, inst.expectation(angles)
    return best_angles, nfev, gamma_max


def random_angles(rng: np.random.Generator, reps: int) -> np.ndarray:
    return np.concatenate([rng.uniform(0, 2 * np.pi, reps), rng.uniform(0, np.pi, reps)])


def run_instance(inst: Instance, rng: np.random.Generator) -> list[dict]:
    rows = []

    def record(condition, depth, maxiter, nfev, angles, scored_on=inst, **extra):
        rows.append({"condition": condition, "depth": depth, "maxiter": maxiter, "nfev": nfev,
                     "b": inst.b, "k": inst.k, **extra, **scored_on.score(angles)})

    for reps in DEPTHS:
        pi4 = np.full(2 * reps, np.pi / 4)
        for condition, maxiter in (("default", DEFAULT_MAXITER), ("budget_1000", LONG_MAXITER)):
            angles, nfev = train(inst, maxiter, pi4)
            record(condition, reps, maxiter, nfev, angles)
        for i in range(N_RANDOM_INITS):
            angles, nfev = train(inst, LONG_MAXITER, random_angles(rng, reps))
            record("random_init", reps, LONG_MAXITER, nfev, angles, init=i)

    for scale in PENALTY_SCALES:
        penalised = inst.with_penalty(scale)
        angles, nfev = train(penalised, LONG_MAXITER, np.full(2, np.pi / 4))
        record(f"penalty_x{scale}", 1, LONG_MAXITER, nfev, angles, scored_on=penalised)

    angles, nfev, gamma_max = grid_p1(inst)
    record("grid", 1, LONG_MAXITER, nfev, angles, grid_gamma_max=gamma_max)
    return rows


def summarize(runs: pd.DataFrame) -> pd.DataFrame:
    random = runs[runs["condition"] == "random_init"]
    best = random.loc[random.groupby(["instance", "depth"])["expected_energy"].idxmin()]
    runs = pd.concat([runs, best.assign(condition="random_init_best")], ignore_index=True)

    runs["budget_exhausted"] = (runs["condition"] != "grid") & (runs["nfev"] >= runs["maxiter"])
    runs["ar_minus_uniform"] = runs["approx_ratio"] - runs["approx_ratio_uniform"]
    return runs.groupby(["condition", "depth"], sort=False).agg(
        runs=("instance", "size"),
        budget_exhausted=("budget_exhausted", "mean"),
        nfev_mean=("nfev", "mean"),
        p_sol_ratio_median=("p_sol_ratio", "median"),
        readout_exact=("readout_exact", "mean"),
        feasible_mass=("feasible_mass", "mean"),
        feasible_mass_uniform=("feasible_mass_uniform", "mean"),
        approx_ratio=("approx_ratio", "mean"),
        approx_ratio_uniform=("approx_ratio_uniform", "mean"),
        ar_minus_uniform_mean=("ar_minus_uniform", "mean"),
        ar_minus_uniform_max=("ar_minus_uniform", "max"),
    ).reset_index()


def main() -> None:
    n_dates = int(os.environ.get("ABLATION_DATES", 40))
    per_date = int(os.environ.get("ABLATION_PER_DATE", 3))
    mu_hat_file = os.environ.get("MU_HAT_FILE", DEFAULT_MU_HAT_FILE)
    rng = np.random.default_rng(SEED)

    available = pd.read_csv(mu_hat_file, index_col="date", parse_dates=["date"]).index
    dates = sorted(pd.Timestamp(d) for d in rng.choice(available, n_dates, replace=False))

    rows = []
    for date in dates:
        instances = qaoa_instances(date)
        chosen = rng.choice(len(instances), min(per_date, len(instances)), replace=False)
        for j in sorted(chosen):
            for row in run_instance(instances[j], rng):
                rows.append({"date": date.date().isoformat(), "instance": f"{date.date()}#{j}", **row})
        print(f"{date.date()}: {len(instances)} QAOA sub-problems, {len(chosen)} re-trained")

    runs = pd.DataFrame(rows)
    summary = summarize(runs)

    with open(mu_hat_file, "rb") as fh:
        mu_hat_sha256 = hashlib.sha256(fh.read()).hexdigest()
    env = {
        "python": platform.python_version(),
        **{pkg: version(pkg) for pkg in ("numpy", "scipy", "qiskit", "qiskit-algorithms", "pandas")},
        "seed": SEED,
        "mu_hat_file": os.path.relpath(mu_hat_file, ROOT),
        "mu_hat_sha256": mu_hat_sha256,
        "risk_aversion": RISK_AVERSION,
        "dates": [d.date().isoformat() for d in dates],
    }

    os.makedirs(OUT_DIR, exist_ok=True)
    runs.to_csv(os.path.join(OUT_DIR, "qaoa_ablation_runs.csv"), index=False)
    summary.to_csv(os.path.join(OUT_DIR, "qaoa_ablation_summary.csv"), index=False)
    with open(os.path.join(OUT_DIR, "qaoa_ablation_env.json"), "w") as fh:
        json.dump(env, fh, indent=2)

    with pd.option_context("display.width", 200, "display.max_columns", None, "display.precision", 3):
        print(summary.to_string(index=False))
    print(f"\nWrote qaoa_ablation_runs.csv, qaoa_ablation_summary.csv and qaoa_ablation_env.json to {OUT_DIR}")


if __name__ == "__main__":
    main()
