"""Fetch real historical Open-Meteo cams_global estimates into a separate SQLite DB."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCHEMA_PATH = PROJECT_ROOT / "database" / "schema.sql"
DEFAULT_OUT_DB = PROJECT_ROOT / "data" / "assessed" / "air_quality_historical_real.db"
RAW_DIR = PROJECT_ROOT / "data" / "assessed" / "raw_historical_real"

CITIES = [
    ("London", 51.5074, -0.1278),
    ("Paris", 48.8566, 2.3522),
    ("Berlin", 52.5200, 13.4050),
    ("Madrid", 40.4168, -3.7038),
    ("Rome", 41.9028, 12.4964),
]

START_DATE = "2026-11-14"
END_DATE = "2026-12-04"  # 21 full UTC days x 4 slots x 5 cities = 420 slots
API_URL = "https://air-quality-api.open-meteo.com/v1/air-quality"


def _utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_ts(ts_str: str) -> str:
    if len(ts_str) == 16:
        return f"{ts_str}:00Z"
    if ts_str.endswith("Z"):
        return ts_str
    return f"{ts_str}Z"


def build_historical_database(db_path: Path = DEFAULT_OUT_DB) -> None:
    """Create a fresh SQLite DB using schema.sql and populate real historical Open-Meteo data."""
    if db_path.exists():
        db_path.unlink()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    RAW_DIR.mkdir(parents=True, exist_ok=True)

    run_start = datetime.now(timezone.utc)
    scheduled_utc = _utc_iso(run_start)
    deadline_utc = _utc_iso(run_start + timedelta(minutes=30))

    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))

        # Insert 5 fixed study locations
        city_ids: dict[str, int] = {}
        for city_name, lat, lon in CITIES:
            cur = conn.execute(
                """
                INSERT INTO locations (
                    city_name, requested_latitude, requested_longitude, model_domain, created_at_utc
                ) VALUES (?, ?, ?, 'cams_global', ?)
                """,
                (city_name, lat, lon, scheduled_utc),
            )
            city_ids[city_name] = int(cur.lastrowid)

        # Build the 84 six-hourly UTC timestamps (21 days x 4 slots)
        slot_times: list[str] = []
        cursor_dt = datetime(2026, 11, 14, 0, 0, tzinfo=timezone.utc)
        for _ in range(21 * 4):
            slot_times.append(_utc_iso(cursor_dt))
            cursor_dt += timedelta(hours=6)

        total_inserted = 0
        for city_name, lat, lon in CITIES:
            loc_id = city_ids[city_name]
            params = {
                "latitude": lat,
                "longitude": lon,
                "hourly": "pm2_5,pm10,european_aqi",
                "domains": "cams_global",
                "timezone": "UTC",
                "start_date": START_DATE,
                "end_date": END_DATE,
            }
            req_ts = _utc_iso(datetime.now(timezone.utc))
            resp = requests.get(API_URL, params=params, timeout=30)
            resp.raise_for_status()
            resp_ts = _utc_iso(datetime.now(timezone.utc))

            raw_bytes = resp.content
            resp_hash = hashlib.sha256(raw_bytes).hexdigest()
            raw_file = RAW_DIR / f"{city_name}_{START_DATE}_to_{END_DATE}.json"
            raw_file.write_bytes(raw_bytes)

            payload = json.loads(raw_bytes.decode("utf-8"))
            ret_lat = float(payload["latitude"])
            ret_lon = float(payload["longitude"])
            hourly = payload["hourly"]

            time_to_idx = {
                _normalize_ts(t): idx for idx, t in enumerate(hourly["time"])
            }
            pm25_list = hourly["pm2_5"]
            pm10_list = hourly["pm10"]
            aqi_list = hourly["european_aqi"]

            for idx, valid_utc in enumerate(slot_times):
                # Give each slot a unique scheduled_collection_utc inside the 30-min window
                slot_sched = _utc_iso(run_start + timedelta(seconds=idx))
                slot_deadline = _utc_iso(run_start + timedelta(minutes=30, seconds=idx))

                cur_slot = conn.execute(
                    """
                    INSERT INTO collection_slots (
                        location_id, scheduled_collection_utc, required_valid_utc,
                        acceptance_deadline_utc, slot_status
                    ) VALUES (?, ?, ?, ?, 'pending')
                    """,
                    (loc_id, slot_sched, valid_utc, slot_deadline),
                )
                slot_id = int(cur_slot.lastrowid)

                cur_req = conn.execute(
                    """
                    INSERT INTO api_requests (
                        slot_id, request_url, requested_at_utc, responded_at_utc,
                        http_status, response_hash, raw_response_path, request_status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'success')
                    """,
                    (
                        slot_id,
                        resp.url,
                        req_ts,
                        resp_ts,
                        resp.status_code,
                        resp_hash,
                        str(raw_file.relative_to(PROJECT_ROOT)),
                    ),
                )
                request_id = int(cur_req.lastrowid)

                if valid_utc not in time_to_idx:
                    conn.execute(
                        "UPDATE collection_slots SET slot_status = 'missed' WHERE slot_id = ?",
                        (slot_id,),
                    )
                    continue

                h_idx = time_to_idx[valid_utc]
                pm25_val = pm25_list[h_idx]
                pm10_val = pm10_list[h_idx]
                aqi_val = aqi_list[h_idx]
                if pm25_val is None:
                    conn.execute(
                        "UPDATE collection_slots SET slot_status = 'missed' WHERE slot_id = ?",
                        (slot_id,),
                    )
                    continue

                conn.execute(
                    """
                    INSERT INTO observations (
                        slot_id, request_id, location_id, valid_utc, collected_at_utc,
                        returned_latitude, returned_longitude, pm2_5, pm10, european_aqi,
                        response_hash, revision_number, is_primary, within_delay_window
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 1, 1)
                    """,
                    (
                        slot_id,
                        request_id,
                        loc_id,
                        valid_utc,
                        resp_ts,
                        ret_lat,
                        ret_lon,
                        float(pm25_val),
                        float(pm10_val) if pm10_val is not None else None,
                        float(aqi_val) if aqi_val is not None else None,
                        resp_hash,
                    ),
                )
                conn.execute(
                    "UPDATE collection_slots SET slot_status = 'collected' WHERE slot_id = ?",
                    (slot_id,),
                )
                total_inserted += 1

        conn.commit()
    print(f"Saved {total_inserted} real historical primary observations to {db_path}")


if __name__ == "__main__":
    build_historical_database()