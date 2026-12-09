# Quantum Portfolio Optimization Pipeline

This project simulates a weekly (optionally monthly) portfolio backtest comparing classical Markowitz Mean-Variance Optimization against a Quantum Approximate Optimization Algorithm (QAOA) subset selector, using historical Fama-French industry returns.

For how the pipeline and both optimizers work, see [ARCHITECTURE.md](ARCHITECTURE.md). For known issues and open design questions, see [REVIEW.md](REVIEW.md).

## Prerequisites

1. **Docker Desktop** installed and running.
2. Ensure you have allocated at least 4GB of RAM and sufficient disk space to your Docker VM.

## Quickstart

Follow these exact steps to spin up the services and run the backtest locally:

### 1. Start the Core Services
Start the frontend, APIs, and optimization solvers in the background. Note that `qaoa-service` compiles Qiskit primitives on startup and may take 30-60 seconds to become healthy.

```bash
docker compose up -d --build
```

You can check the health of the services using `docker compose ps`. Wait until both `markowitz-service` and `qaoa-service` report as `(healthy)`.

### 2. Prepare the Dataset
The raw Fama-French CSV needs to be cleaned and formatted into a structured daily returns CSV. We run this one-off task using the `data-loader` profile:

```bash
docker compose run --rm data-loader
```
*(This will output: `Successfully built tidy returns at /app/data/processed/daily_returns.csv`)*

### 2b. Build the Return Forecasts
The neural-network forecaster trains walk-forward on the processed returns (one retrain per year) and writes one week-ahead expected-return vector per rebalance Friday to `mu_hat.csv` in the `processed_data` volume, where the orchestrator reads it. Rerun it whenever the returns file changes:

```bash
docker compose run --rm forecaster
```
*(Fridays in the first five years of data have no forecast and are skipped by the backtest.)*

The repo's `data/processed/mu_hat.csv` is this command's output on the committed returns file, and the paper's results use it. The 96 retrains took about 2½ hours on a 16-core CPU and reproduce the file byte for byte. To check, compare its SHA-256 with `e78dd3afe6ea24bb8f8b6b612a4d62ba7908da95f42f868b6939755004dcce48`:

```bash
docker run --rm -v quantum-project_processed_data:/p alpine sha256sum /p/mu_hat.csv
```

To skip the retraining, copy the committed file into the volume instead:

```bash
docker run --rm -v quantum-project_processed_data:/p -v "$PWD/data/processed":/src alpine cp /src/mu_hat.csv /p/mu_hat.csv
```

### 3. Run the Backtest Orchestrator
The orchestrator drives the backtest. It loops through the historical Fridays, calculates trailing 252-day covariance matrices, and hits both optimization solvers concurrently. The results are stored in a persistent SQLite database volume.

```bash
docker compose run --rm backtest-orchestrator
```
*(The full 1931–2026 sample, 4,777 weekly rebalances, takes about 25 minutes. It will print "Backtest complete. Saved to SQLite database." when finished.)*

The backtest settings are environment variables, passed the same way as the dataset variables below:

| Variable | Default | Meaning |
|---|---|---|
| `BACKTEST_RISK_AVERSION` | `1.0` | Risk aversion q, shared by both optimizers |
| `BACKTEST_TCOST_BPS` | `10.0` | Transaction cost per unit of turnover, in basis points |
| `BACKTEST_REBALANCE` | `weekly` | `weekly` (every trading Friday) or `monthly` (first trading Friday of each month) |
| `BACKTEST_START_DATE`, `BACKTEST_END_DATE` | full sample | Limit the backtest window |
| `MU_HAT_CSV` | `mu_hat.csv` | Forecast file in the `processed_data` volume |
| `RESULTS_DB` | `results.db` | Results database; give each run its own so runs don't overwrite each other |

### 4. View the Dashboard
Once the backtest is complete, open your browser to view the interactive results:

**http://localhost:8080**

### Running another dataset
Steps 2–4 use the 12-industry file by default. To run the 5-industry file without overwriting those results, give it its own processed file and results database. Put these in a `.env` file next to `docker-compose.yml`, or pass them with `docker compose --env-file <file>`:

```bash
RAW_RETURNS_CSV=5_Industry_Portfolios_Daily.csv
RETURNS_CSV=daily_returns_5_industry.csv
RESULTS_DB=results_5_industry.db
```

Then repeat steps 2 and 3, and run `docker compose up -d results-api` so the dashboard reads the new database. Remove the variables and run `docker compose up -d results-api` again to switch back. See [ARCHITECTURE.md](ARCHITECTURE.md#configuration-and-datasets) for details.

## Reproducing the Paper's Analyses

`experiments/` holds the analyses behind the paper and the reviewer response. They run outside Docker, from the repo root, on Python 3.10 with the pinned versions in `experiments/requirements.txt` (the same pins as the services, so results match). Outputs go to `experiments/output/`, which git ignores.

```bash
pip install -r experiments/requirements.txt
```

| Script | What it does | Run with |
|---|---|---|
| `paper_tables.py` | Tables 3–4, the Section VI-C statistics, the HAC Sharpe tests and Figures 2–5 from one results database | `DB_PATH=<run>.db python -m experiments.paper_tables` |
| `q_sensitivity.py` | Re-runs the backtest for q = 0.25–5 against the live services, and holds the 1/N benchmark and HAC test the other scripts use | `python -m experiments.q_sensitivity` (services at ports 8000/8001) |
| `cost_sensitivity.py` | Re-scores stored runs at 0–50 bp, with break-even costs against 1/N | `python -m experiments.cost_sensitivity <run>.db [...]` |
| `verify_equal_weight.py` | Rebuilds every stored request, checks its input hashes and confirms QAOA's portfolio is the enumerated equal-weight optimum | `DB_PATH=<run>.db python -m experiments.verify_equal_weight` |
| `replay_state_quality.py` | Re-solves every stored request, recording each trained QAOA state (Table 2), plus a depth study at p = 1–3 | `DB_PATH=<run>.db python -m experiments.replay_state_quality` |
| `qaoa_ablation.py` | Re-trains sampled QAOA sub-problems with a larger budget, random starts, smaller penalties and a p = 1 grid search | `python -m experiments.qaoa_ablation` |
| `forecast_accuracy.py` | MSE, sign accuracy, information coefficient and dispersion of one or more forecast files | `python -m experiments.forecast_accuracy nn=data/processed/mu_hat.csv [...]` |

The baseline forecasts (`zero` and `historical_mean`) come from `forecaster/baseline_mu_hat.py`. Point `MU_HAT_FILE` at its output and `DB_PATH` at a separate database to backtest them. Every script's docstring lists its environment variables. `RETURNS_FILE`, `BACKTEST_REBALANCE` and the date range must match the run being analysed.

## Troubleshooting

- **Container is unhealthy**: If `qaoa-service` fails to start, ensure Docker has enough memory. Qiskit can be memory intensive during the QAOA compilation.
- **Docker Read-Only File System**: If you see `input/output error` or `read-only file system` crashes during build/run, your Docker WSL2 disk image is likely out of space. Run `docker system prune -a --volumes` to clear old cache layers.
- **Empty Dashboard**: If the dashboard is running but empty, ensure Step 3 completed successfully. The `results-api` requires the orchestrator to populate the database volume first.
