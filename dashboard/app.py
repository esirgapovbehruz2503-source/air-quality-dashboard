"""Interactive Streamlit dashboard for European CAMS air-quality monitoring."""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pandas as pd
import streamlit as st

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.analysis import load_primary_observations, run_analysis

DEFAULT_DB = str(PROJECT_ROOT / "data" / "assessed" / "air_quality_assessed.db")


def load_monitoring_summary(db_path: str) -> dict[str, int]:
    """Read collection slot and observation counts directly from SQLite."""
    with sqlite3.connect(db_path) as conn:
        cur = conn.cursor()
        total_slots = cur.execute("SELECT COUNT(*) FROM collection_slots").fetchone()[0]
        collected_slots = cur.execute(
            "SELECT COUNT(*) FROM collection_slots WHERE slot_status = 'collected'"
        ).fetchone()[0]
        missed_slots = cur.execute(
            "SELECT COUNT(*) FROM collection_slots WHERE slot_status = 'missed'"
        ).fetchone()[0]
        primary_obs = cur.execute(
            "SELECT COUNT(*) FROM observations WHERE is_primary = 1"
        ).fetchone()[0]
        failed_requests = cur.execute(
            "SELECT COUNT(*) FROM api_requests WHERE request_status != 'success'"
        ).fetchone()[0]

    return {
        "total_slots": int(total_slots),
        "collected_slots": int(collected_slots),
        "missed_slots": int(missed_slots),
        "primary_observations": int(primary_obs),
        "failed_requests": int(failed_requests),
    }


def main() -> None:
    st.set_page_config(
        page_title="Air Quality Monitoring & PM2.5 Dashboard",
        layout="wide",
    )
    st.title("European Air Quality Monitoring & Short-Term PM2.5 Dashboard")
    st.info(
        "Data provenance notice: Values are hourly model-based grid estimates from the "
        "Open-Meteo Air Quality API (Copernicus cams_global domain), not direct "
        "ground-station measurements or official health advice."
    )

    st.sidebar.header("Configuration")
    db_path = st.sidebar.text_input("SQLite database path", value=DEFAULT_DB)

    if not Path(db_path).exists():
        st.error(f"Database file not found: {db_path}")
        return

    summary = load_monitoring_summary(db_path)
    df = load_primary_observations(db_path)

    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric("Scheduled Slots", summary["total_slots"])
    c2.metric("Collected Slots", summary["collected_slots"])
    c3.metric("Missed Slots", summary["missed_slots"])
    c4.metric("Primary Observations", summary["primary_observations"])
    c5.metric("Failed Requests", summary["failed_requests"])

    all_cities = sorted(df["city_name"].unique().tolist()) if not df.empty else []
    selected_cities = st.sidebar.multiselect(
        "Filter cities",
        options=all_cities,
        default=all_cities,
    )
    filtered = df[df["city_name"].isin(selected_cities)] if selected_cities else df

    tab_overview, tab_trends, tab_analysis = st.tabs(
        ["Overview & Latest Estimates", "Observations & Trends", "Statistical & ML Analysis"]
    )

    with tab_overview:
        if filtered.empty:
            st.warning("No primary observations available for the selected filter.")
        else:
            latest = (
                filtered.sort_values("valid_utc")
                .groupby("city_name", as_index=False)
                .last()
            )
            st.subheader("Latest Primary Estimates by City")
            st.bar_chart(latest.set_index("city_name")["pm2_5"])
            st.dataframe(
                latest[
                    [
                        "city_name",
                        "valid_utc",
                        "pm2_5",
                        "pm10",
                        "european_aqi",
                        "returned_latitude",
                        "returned_longitude",
                    ]
                ],
                use_container_width=True,
            )

    with tab_trends:
        if filtered.empty:
            st.warning("No primary observations available.")
        else:
            st.subheader("PM2.5 Primary Estimates Over Time (UTC)")
            pivot = filtered.pivot_table(
                index="valid_utc", columns="city_name", values="pm2_5"
            )
            st.line_chart(pivot)

            st.subheader("Top PM2.5 Primary Readings")
            top_df = filtered.sort_values("pm2_5", ascending=False).head(10)
            st.dataframe(
                top_df[["city_name", "valid_utc", "pm2_5", "pm10", "european_aqi"]],
                use_container_width=True,
            )

    with tab_analysis:
        analysis_res = run_analysis(db_path)

        st.subheader("London vs. Paris Daily Paired Comparison (Newey-West HAC)")
        hac = analysis_res["london_vs_paris_hac"]
        if hac["status"] == "ok":
            st.write(
                f"Complete 4-slot paired UTC days: **{hac['n_complete_days']}** | "
                f"Mean difference (London - Paris): **{hac['mean_diff_london_minus_paris']} µg/m³**"
            )
            lag_rows = [
                {"lag": k, **v} for k, v in hac["lag_sensitivity"].items()
            ]
            st.dataframe(pd.DataFrame(lag_rows), use_container_width=True)
        else:
            st.warning(
                f"Statistical test not executed ({hac['n_complete_days']} complete days): "
                f"{hac['reason']}"
            )

        st.subheader("Short-Term PM2.5 Forecasting (T -> T+6h)")
        ml = analysis_res["short_term_pm2_5_models"]
        if ml["status"] == "ok":
            st.write(
                f"Paired rows: **{ml['n_pairs']}** | "
                f"Train: **{ml['train_rows']}** | Test: **{ml['test_rows']}** | "
                f"Chronological split: `{ml['split_utc']}`"
            )
            model_rows = [
                {"model": name, **metrics} for name, metrics in ml["models"].items()
            ]
            st.dataframe(pd.DataFrame(model_rows), use_container_width=True)
        else:
            st.warning(
                f"Forecasting models not executed ({ml['n_pairs']} T -> T+6h pairs): "
                f"{ml['reason']}"
            )


if __name__ == "__main__":
    main()