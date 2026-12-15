"""Offline unit tests for statistical comparison and forecasting pipeline."""

from __future__ import annotations

import pandas as pd

from src.analysis import (
    build_daily_city_comparison,
    build_forecast_dataset,
    evaluate_forecast_models,
    newey_west_paired_test,
)


def _make_sample_observations(days: int = 8) -> pd.DataFrame:
    """Create deterministic 6-hourly primary observations for London and Paris."""
    rows = []
    start = pd.Timestamp("2026-11-01T00:00:00Z")
    for step in range(days * 4):
        ts = start + pd.Timedelta(hours=6 * step)
        diurnal = 2.0 if ts.hour in (6, 18) else 0.0
        london_pm25 = 18.0 + 0.3 * step + diurnal
        paris_pm25 = 12.0 + 0.25 * step + diurnal
        rows.append(
            {
                "city_name": "London",
                "valid_utc": ts,
                "pm2_5": london_pm25,
                "pm10": london_pm25 + 4.0,
                "european_aqi": 35.0 + diurnal,
            }
        )
        rows.append(
            {
                "city_name": "Paris",
                "valid_utc": ts,
                "pm2_5": paris_pm25,
                "pm10": paris_pm25 + 3.0,
                "european_aqi": 28.0 + diurnal,
            }
        )
    return pd.DataFrame(rows)


def test_daily_comparison_enforces_all_four_slots() -> None:
    df = _make_sample_observations(days=3)
    # Drop one slot on day 2 for Paris so day 2 must be excluded.
    drop_ts = pd.Timestamp("2026-11-02T12:00:00Z")
    df = df[~((df["city_name"] == "Paris") & (df["valid_utc"] == drop_ts))]

    daily = build_daily_city_comparison(df, "London", "Paris")
    assert len(daily) == 2
    assert pd.Timestamp("2026-11-02").date() not in set(daily["utc_date"])


def test_newey_west_hac_returns_valid_lag_sensitivity() -> None:
    df = _make_sample_observations(days=8)
    daily = build_daily_city_comparison(df, "London", "Paris")
    result = newey_west_paired_test(daily, lags=(1, 2, 3), alpha=0.05)

    assert result["status"] == "ok"
    assert result["n_complete_days"] == 8
    assert result["mean_diff_london_minus_paris"] > 0
    for lag_key in ("lag_1", "lag_2", "lag_3"):
        entry = result["lag_sensitivity"][lag_key]
        assert entry["hac_se"] >= 0.0
        assert 0.0 <= entry["p_value"] <= 1.0
        assert entry["reject_null"] is True


def test_newey_west_hac_handles_insufficient_days() -> None:
    daily = pd.DataFrame(columns=["utc_date", "pm2_5_a", "pm2_5_b", "diff"])
    result = newey_west_paired_test(daily)
    assert result["status"] == "insufficient_data"
    assert result["n_complete_days"] == 0


def test_forecast_dataset_does_not_pair_across_missing_gaps() -> None:
    rows = [
        {
            "city_name": "London",
            "valid_utc": pd.Timestamp("2026-11-01T00:00:00Z"),
            "pm2_5": 10.0,
            "pm10": 15.0,
            "european_aqi": 25.0,
        },
        # 12-hour gap instead of 6 hours; must not form a T -> T+6h pair.
        {
            "city_name": "London",
            "valid_utc": pd.Timestamp("2026-11-01T12:00:00Z"),
            "pm2_5": 14.0,
            "pm10": 20.0,
            "european_aqi": 30.0,
        },
    ]
    dataset = build_forecast_dataset(pd.DataFrame(rows))
    assert dataset.empty


def test_evaluate_forecast_models_chronological_split() -> None:
    df = _make_sample_observations(days=8)
    dataset = build_forecast_dataset(df)
    result = evaluate_forecast_models(dataset, train_ratio=0.7)

    assert result["status"] == "ok"
    assert result["train_rows"] > 0
    assert result["test_rows"] > 0
    for model_name in ("persistence", "ridge_regression", "random_forest"):
        metrics = result["models"][model_name]
        assert metrics["mae"] >= 0.0
        assert metrics["rmse"] >= 0.0