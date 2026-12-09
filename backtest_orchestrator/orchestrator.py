import pandas as pd
import numpy as np
import httpx
import logging
from typing import Dict, Any, List
import uuid
import sys
import os
from tenacity import retry, wait_exponential, stop_after_attempt, retry_if_exception_type

# Setup path so we can import data_loader
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from data_loader.lookup import sigma_for_date, caps_for_date
from backtest_orchestrator.config import settings
from backtest_orchestrator.forecaster import get_mu_hat, MuHatUnavailableError, MU_HAT_HORIZON_DAYS
from shared_contracts.contracts import OptimizationRequest, OptimizationResult
from results_store.db import init_db, insert_result, compute_hash

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("backtest")

@retry(wait=wait_exponential(multiplier=1, min=1, max=10),
       stop=stop_after_attempt(3),
       retry=retry_if_exception_type(httpx.RequestError))
def send_optimization_request(client: httpx.Client, url: str, req: OptimizationRequest) -> OptimizationResult:
    resp = client.post(url, json=req.model_dump())
    resp.raise_for_status()
    return OptimizationResult.model_validate(resp.json())

def compute_realized_return(
    returns_df: pd.DataFrame,
    start_date: pd.Timestamp,
    end_date: pd.Timestamp,
    weights: Dict[str, float]
) -> float:
    """
    Computes portfolio return from day after start_date up to and including end_date.
    """
    # Exclude start_date (the rebalance day itself)
    mask = (returns_df.index > start_date) & (returns_df.index <= end_date)
    period_returns = returns_df.loc[mask]
    
    if period_returns.empty:
        return 0.0
        
    # Compound returns for each asset
    # (1 + r1) * (1 + r2) ... - 1
    asset_compounded = (1.0 + period_returns).prod() - 1.0
    
    port_return = 0.0
    for t, w in weights.items():
        if t in asset_compounded:
            port_return += w * asset_compounded[t]
            
    return port_return

def resolve_backtest_bounds(returns_df: pd.DataFrame, start_date: str | pd.Timestamp | None = None, end_date: str | pd.Timestamp | None = None, min_window_days: int = 252) -> tuple[pd.Timestamp, pd.Timestamp]:
    """Return the inclusive date range to evaluate the backtest.

    By default this uses the full history in the cleaned returns file so every
    available weekly rebalance can be assessed. When explicit bounds are passed,
    they override the dataset defaults.
    """
    dataset_start = returns_df.index.min()
    dataset_end = returns_df.index.max()

    if start_date is not None and str(start_date).strip() == "":
        start_date = None
    if end_date is not None and str(end_date).strip() == "":
        end_date = None

    resolved_start = pd.to_datetime(start_date) if start_date is not None else dataset_start
    resolved_end = pd.to_datetime(end_date) if end_date is not None else dataset_end

    if resolved_start < dataset_start:
        resolved_start = dataset_start
    if resolved_end > dataset_end:
        resolved_end = dataset_end

    if resolved_start > resolved_end:
        raise ValueError(f"Backtest start date {resolved_start} is after end date {resolved_end}.")

    if (resolved_end - resolved_start).days + 1 < min_window_days:
        logger.warning(
            "Requested backtest window is shorter than the default lookback window (%s days); "
            "the optimizer may skip early weeks until enough history exists.",
            min_window_days,
        )

    return resolved_start, resolved_end


def rebalance_dates(index: pd.DatetimeIndex, frequency: str = "weekly") -> list[pd.Timestamp]:
    """Every trading Friday ("weekly"), or the first trading Friday of each calendar month ("monthly")."""
    fridays = index[index.dayofweek == 4]
    if frequency == "weekly":
        return fridays.tolist()
    if frequency == "monthly":
        return fridays.to_series().groupby(fridays.to_period("M")).min().tolist()
    raise ValueError(f"Unknown rebalance frequency: {frequency!r}")


def run_backtest():
    db_path = os.environ.get("DB_PATH", os.path.join(os.path.dirname(os.path.dirname(__file__)), "results.db"))
    init_db(db_path)
    
    daily_file = os.environ.get("RETURNS_FILE", os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "processed", "daily_returns.csv"))
    returns_df = pd.read_csv(daily_file, index_col="date", parse_dates=["date"])

    start_date = os.environ.get("BACKTEST_START_DATE", settings.start_date)
    end_date = os.environ.get("BACKTEST_END_DATE", settings.end_date)
    start_date, end_date = resolve_backtest_bounds(returns_df, start_date, end_date, min_window_days=settings.window_days)
    
    mask = (returns_df.index >= start_date) & (returns_df.index <= end_date)
    backtest_period = returns_df.loc[mask]
    
    fridays = rebalance_dates(backtest_period.index, settings.rebalance)
    
    if not fridays:
        logger.warning("No Fridays found in backtest period.")
        return pd.DataFrame()
        
    # We need pairs of rebalance dates to compute realized returns
    # Add a final dummy date (end_date) if it's past the last Friday to capture the last partial week,
    # or just only evaluate up to the last Friday. We'll evaluate up to the last Friday.
    
    results = []
    
    # State tracking
    prev_weights = {"markowitz": {}, "qaoa": {}}
    
    with httpx.Client(timeout=settings.request_timeout) as client:
        for i in range(len(fridays)):
            reb_date = fridays[i]
            
            try:
                sigma_df = sigma_for_date(reb_date, settings.window_days)
                caps = caps_for_date(reb_date, settings.window_days)
            except ValueError as e:
                logger.warning(f"Skipping {reb_date} due to missing data: {e}")
                continue
                
            tickers = list(sigma_df.columns)
            try:
                mu_hat = get_mu_hat(reb_date, tickers)
            except MuHatUnavailableError as e:
                logger.warning(f"Skipping {reb_date}: {e}")
                continue

            # mu_hat forecasts a MU_HAT_HORIZON_DAYS-day return while sigma_for_date is a daily
            # covariance. Scale sigma once here so every arm gets both in the same units.
            sigma = (sigma_df * MU_HAT_HORIZON_DAYS).values.tolist()
            sigma_hash = compute_hash(sigma)
            mu_hat_hash = compute_hash(mu_hat)
            caps_hash = compute_hash(caps)

            req_id = f"reb-{reb_date.strftime('%Y%m%d')}-{uuid.uuid4().hex[:8]}"
            
            # Formulate the single request
            req = OptimizationRequest(
                tickers=tickers,
                mu_hat=mu_hat,
                sigma=sigma,
                risk_aversion=settings.risk_aversion,
                caps=caps,
                long_only=True,
                request_id=req_id
            )
            
            arm_responses = {}
            for arm, url in [("markowitz", settings.markowitz_url), ("qaoa", settings.qaoa_url)]:
                try:
                    res = send_optimization_request(client, url, req)
                    arm_responses[arm] = res
                    if res.solver_status != "optimal":
                        logger.warning(f"Arm {arm} returned status {res.solver_status} for date {reb_date}")
                except Exception as e:
                    logger.error(f"Arm {arm} failed completely on {reb_date}: {e}")
                    arm_responses[arm] = None
                    
            # Compute next rebalance date to define the return window
            next_date = fridays[i+1] if i + 1 < len(fridays) else end_date
            
            for arm in ["markowitz", "qaoa"]:
                res = arm_responses.get(arm)
                if not res:
                    continue
                    
                w = res.weights
                
                # Turnover
                turnover = 0.0
                if prev_weights[arm]:
                    for t in tickers:
                        turnover += abs(w.get(t, 0.0) - prev_weights[arm].get(t, 0.0))
                else:
                    turnover = 1.0 # Initial allocation is 100% turnover
                    
                prev_weights[arm] = w
                
                # Realized return
                gross_ret = compute_realized_return(returns_df, reb_date, next_date, w)
                
                # Transaction cost
                tcost = (settings.tcost_bps / 10000.0) * turnover
                net_ret = gross_ret - tcost

                res_dict = {
                    "request_id": res.request_id,
                    "rebalance_date": reb_date.strftime('%Y-%m-%d'),
                    "arm_name": arm,
                    "weights": w,
                    "turnover": turnover,
                    "realized_return": net_ret,
                    "transaction_cost": tcost,
                    "solver_status": res.solver_status,
                    "solve_time_ms": res.solve_time_ms,
                    "sigma_hash": sigma_hash,
                    "mu_hat_hash": mu_hat_hash,
                    "caps_hash": caps_hash,
                    "risk_aversion": settings.risk_aversion
                }
                results.append(res_dict)
                insert_result(db_path, res_dict)
                
    results_df = pd.DataFrame(results)
    return results_df

if __name__ == "__main__":
    df = run_backtest()
    if not df.empty:
        print("Backtest complete. Saved to SQLite database.")
        print(df.head(10))
    else:
        print("Backtest yielded no results.")
