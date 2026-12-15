"""Statistical comparison and short-term PM2.5 forecasting pipeline."""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from scipy import stats
from sklearn.compose import ColumnTransformer
from sklearn.ensemble import RandomForestRegressor
from sklearn.impute import SimpleImputer
from sklearn.linear_model import Ridge
from sklearn.metrics import mean_absolute_error, root_mean_squared_error
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler

REQUIRED_DAILY_HOURS = {0, 6, 12, 18}


def load_primary_observations(db_path: str | Path) -> pd.DataFrame:
    """Load primary observations joined with location metadata."""
    query = """
        SELECT
            o.observation_id,
            o.slot_id,
            o.location_id,
            l.city_name,
            l.model_domain,
            o.valid_utc,
            o.collected_at_utc,
            o.returned_latitude,
            o.returned_longitude,
            o.pm2_5,
            o.pm10,
            o.european_aqi
        FROM observations o
        JOIN locations l ON o.location_id = l.location_id
        WHERE o.is_primary = 1
        ORDER BY o.valid_utc ASC, l.city_name ASC
    """
    with sqlite3.connect(str(db_path)) as conn:
        df = pd.read_sql_query(query, conn)

    if df.empty:
        return df

    df["valid_utc"] = pd.to_datetime(df["valid_utc"], utc=True)
    df["collected_at_utc"] = pd.to_datetime(df["collected_at_utc"], utc=True)
    return df


def build_daily_city_comparison(
    df: pd.DataFrame,
    city_a: str = "London",
    city_b: str = "Paris",
) -> pd.DataFrame:
    """Compute paired daily mean PM2.5 using the all-four-slots completeness rule."""
    if df.empty:
        return pd.DataFrame(columns=["utc_date", "pm2_5_a", "pm2_5_b", "diff"])

    subset = df[df["city_name"].isin([city_a, city_b])].copy()
    if subset.empty:
        return pd.DataFrame(columns=["utc_date", "pm2_5_a", "pm2_5_b", "diff"])

    subset["utc_date"] = subset["valid_utc"].dt.date
    subset["utc_hour"] = subset["valid_utc"].dt.hour

    grouped = (
        subset.groupby(["utc_date", "city_name"], as_index=False)
        .agg(
            mean_pm2_5=("pm2_5", "mean"),
            hours=("utc_hour", lambda s: set(s.tolist())),
        )
    )
    complete = grouped[grouped["hours"] == REQUIRED_DAILY_HOURS]
    pivoted = complete.pivot(index="utc_date", columns="city_name", values="mean_pm2_5")

    if city_a not in pivoted.columns or city_b not in pivoted.columns:
        return pd.DataFrame(columns=["utc_date", "pm2_5_a", "pm2_5_b", "diff"])

    paired = pivoted[[city_a, city_b]].dropna().sort_index()
    result = pd.DataFrame(
        {
            "utc_date": paired.index,
            "pm2_5_a": paired[city_a].to_numpy(dtype=float),
            "pm2_5_b": paired[city_b].to_numpy(dtype=float),
        }
    )
    result["diff"] = result["pm2_5_a"] - result["pm2_5_b"]
    return result.reset_index(drop=True)


def newey_west_paired_test(
    daily_df: pd.DataFrame,
    lags: tuple[int, ...] = (1, 2, 3),
    alpha: float = 0.05,
) -> dict[str, Any]:
    """Run paired Newey-West HAC test preserving calendar gaps with Student-t inference."""
    n = int(len(daily_df))
    if n < 2:
        return {
            "status": "insufficient_data",
            "n_complete_days": n,
            "reason": "At least 2 complete four-slot paired UTC days are required.",
        }

    ordered = daily_df.sort_values("utc_date").reset_index(drop=True)
    dates = pd.to_datetime(ordered["utc_date"])
    diffs = ordered["diff"].to_numpy(dtype=float)
    mean_diff = float(np.mean(diffs))
    centered = diffs - mean_diff

    date_to_val = {d: float(v) for d, v in zip(dates, centered)}
    gamma_0 = float(np.sum(centered**2) / n)
    df_t = n - 1
    t_crit = float(stats.t.ppf(1.0 - alpha / 2.0, df=df_t))

    lag_results: dict[str, Any] = {}
    for max_lag in lags:
        eff_lag = min(max_lag, n - 1)
        lrv = gamma_0
        for k in range(1, eff_lag + 1):
            weight = 1.0 - (k / (eff_lag + 1.0))
            cov_sum = 0.0
            for d, val in date_to_val.items():
                prev_day = d - pd.Timedelta(days=k)
                if prev_day in date_to_val:
                    cov_sum += val * date_to_val[prev_day]
            gamma_k = cov_sum / n
            lrv += 2.0 * weight * gamma_k

        # Guard against negative finite-sample variance estimates.
        lrv = max(lrv, 0.0)
        se = math.sqrt(lrv / n) if lrv > 0.0 else 0.0
        if se > 0.0:
            t_stat = mean_diff / se
            p_value = float(2.0 * stats.t.sf(abs(t_stat), df=df_t))
            ci_low = mean_diff - t_crit * se
            ci_high = mean_diff + t_crit * se
        else:
            t_stat = 0.0 if mean_diff == 0.0 else float("inf")
            p_value = 1.0 if mean_diff == 0.0 else 0.0
            ci_low = mean_diff
            ci_high = mean_diff

        lag_results[f"lag_{max_lag}"] = {
            "effective_lag": eff_lag,
            "hac_se": round(se, 4),
            "t_stat": round(t_stat, 4) if math.isfinite(t_stat) else None,
            "p_value": round(p_value, 6),
            "ci_95": [round(ci_low, 4), round(ci_high, 4)],
            "reject_null": bool(p_value < alpha),
        }

    return {
        "status": "ok",
        "n_complete_days": n,
        "alpha": alpha,
        "mean_diff_london_minus_paris": round(mean_diff, 4),
        "degrees_of_freedom": df_t,
        "lag_sensitivity": lag_results,
    }


def build_forecast_dataset(df: pd.DataFrame) -> pd.DataFrame:
    """Build strictly timestamp-matched T -> T+6h supervised rows per city."""
    if df.empty:
        return pd.DataFrame()

    base = df[["city_name", "valid_utc", "pm2_5", "pm10", "european_aqi"]].copy()
    lookup = base.set_index(["city_name", "valid_utc"])["pm2_5"]

    rows: list[dict[str, Any]] = []
    for rec in base.itertuples(index=False):
        target_ts = rec.valid_utc + pd.Timedelta(hours=6)
        target_key = (rec.city_name, target_ts)
        if target_key not in lookup.index:
            continue

        hour = rec.valid_utc.hour
        angle = 2.0 * math.pi * hour / 24.0
        rows.append(
            {
                "city_name": rec.city_name,
                "valid_utc": rec.valid_utc,
                "target_valid_utc": target_ts,
                "pm2_5": float(rec.pm2_5),
                "pm10": float(rec.pm10) if pd.notna(rec.pm10) else np.nan,
                "european_aqi": float(rec.european_aqi) if pd.notna(rec.european_aqi) else np.nan,
                "pm2_5_lag_6h": float(lookup.get((rec.city_name, rec.valid_utc - pd.Timedelta(hours=6)), np.nan)),
                "pm2_5_lag_12h": float(lookup.get((rec.city_name, rec.valid_utc - pd.Timedelta(hours=12)), np.nan)),
                "pm2_5_lag_24h": float(lookup.get((rec.city_name, rec.valid_utc - pd.Timedelta(hours=24)), np.nan)),
                "hour_sin": math.sin(angle),
                "hour_cos": math.cos(angle),
                "target_pm2_5": float(lookup.loc[target_key]),
            }
        )

    if not rows:
        return pd.DataFrame()

    return pd.DataFrame(rows).sort_values(["valid_utc", "city_name"]).reset_index(drop=True)


def evaluate_forecast_models(
    dataset: pd.DataFrame,
    train_ratio: float = 0.7,
) -> dict[str, Any]:
    """Compare Persistence, Ridge, and Random Forest on a chronological split."""
    n_pairs = int(len(dataset))
    if n_pairs < 10:
        return {
            "status": "insufficient_data",
            "n_pairs": n_pairs,
            "reason": "At least 10 consecutive T -> T+6h pairs are required for chronological evaluation.",
        }

    unique_times = sorted(dataset["valid_utc"].unique())
    if len(unique_times) < 2:
        return {
            "status": "insufficient_data",
            "n_pairs": n_pairs,
            "reason": "At least 2 distinct source timestamps are required for a chronological split.",
        }

    split_idx = max(1, min(len(unique_times) - 1, int(len(unique_times) * train_ratio)))
    split_ts = unique_times[split_idx]

    train_df = dataset[dataset["valid_utc"] < split_ts]
    test_df = dataset[dataset["valid_utc"] >= split_ts]
    if train_df.empty or test_df.empty:
        return {
            "status": "insufficient_data",
            "n_pairs": n_pairs,
            "reason": "Chronological split produced an empty train or test partition.",
        }

    numeric_cols = [
        "pm2_5",
        "pm10",
        "european_aqi",
        "pm2_5_lag_6h",
        "pm2_5_lag_12h",
        "pm2_5_lag_24h",
        "hour_sin",
        "hour_cos",
    ]
    cat_cols = ["city_name"]
    feature_cols = numeric_cols + cat_cols

    X_train, y_train = train_df[feature_cols], train_df["target_pm2_5"].to_numpy(dtype=float)
    X_test, y_test = test_df[feature_cols], test_df["target_pm2_5"].to_numpy(dtype=float)

    # 1. Persistence baseline: y_hat(T+6h) = y(T)
    y_pred_persist = test_df["pm2_5"].to_numpy(dtype=float)

    # 2. Ridge Regression (imputation and scaling fit strictly inside training fold)
    ridge_pre = ColumnTransformer(
        transformers=[
            (
                "num",
                Pipeline([("imputer", SimpleImputer(strategy="median")), ("scaler", StandardScaler())]),
                numeric_cols,
            ),
            ("cat", OneHotEncoder(handle_unknown="ignore"), cat_cols),
        ]
    )
    ridge_pipe = Pipeline([("pre", ridge_pre), ("model", Ridge(alpha=1.0))])
    ridge_pipe.fit(X_train, y_train)
    y_pred_ridge = ridge_pipe.predict(X_test)

    # 3. Random Forest Regressor
    rf_pre = ColumnTransformer(
        transformers=[
            ("num", SimpleImputer(strategy="median"), numeric_cols),
            ("cat", OneHotEncoder(handle_unknown="ignore"), cat_cols),
        ]
    )
    rf_pipe = Pipeline(
        [
            ("pre", rf_pre),
            ("model", RandomForestRegressor(n_estimators=100, random_state=42)),
        ]
    )
    rf_pipe.fit(X_train, y_train)
    y_pred_rf = rf_pipe.predict(X_test)

    def _metrics(y_true: np.ndarray, y_pred: np.ndarray) -> dict[str, float]:
        return {
            "mae": round(float(mean_absolute_error(y_true, y_pred)), 4),
            "rmse": round(float(root_mean_squared_error(y_true, y_pred)), 4),
        }

    return {
        "status": "ok",
        "n_pairs": n_pairs,
        "train_rows": int(len(train_df)),
        "test_rows": int(len(test_df)),
        "split_utc": pd.Timestamp(split_ts).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "models": {
            "persistence": _metrics(y_test, y_pred_persist),
            "ridge_regression": _metrics(y_test, y_pred_ridge),
            "random_forest": _metrics(y_test, y_pred_rf),
        },
    }


def run_analysis(db_path: str | Path) -> dict[str, Any]:
    """Execute full statistical comparison and short-term forecasting workflow."""
    df = load_primary_observations(db_path)
    daily_df = build_daily_city_comparison(df, city_a="London", city_b="Paris")
    hac_result = newey_west_paired_test(daily_df)
    forecast_df = build_forecast_dataset(df)
    model_result = evaluate_forecast_models(forecast_df)

    return {
        "database": str(db_path),
        "primary_observations": int(len(df)),
        "cities_present": sorted(df["city_name"].unique().tolist()) if not df.empty else [],
        "london_vs_paris_hac": hac_result,
        "short_term_pm2_5_models": model_result,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Run air-quality statistical and modelling analysis.")
    parser.add_argument(
        "--db",
        default="data/assessed/air_quality_assessed.db",
        help="Path to SQLite database.",
    )
    args = parser.parse_args()
    summary = run_analysis(args.db)
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()