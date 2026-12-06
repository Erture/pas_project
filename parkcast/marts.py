"""Слой MART: витрина «парк × день» с признаками для модели и дашбордов."""
from __future__ import annotations

import logging

import numpy as np
import pandas as pd

log = logging.getLogger(__name__)

MART_SQL = """
SELECT p.park_id, p.name AS park_name, p.area_ha,
       d.date, d.dow, d.is_weekend, d.is_holiday, d.holiday_name, d.month,
       w.t_mean, w.t_max, w.t_min, w.precip_mm, w.wind_max_kmh, w.weather_code,
       wc.description AS weather_text, w.source AS weather_source, w.load_id AS weather_load_id,
       v.visitors, v.load_id AS visits_load_id
FROM dim_park p
CROSS JOIN dim_date d
LEFT JOIN fact_weather w ON w.park_id = p.park_id AND w.date = d.date
LEFT JOIN fact_visits  v ON v.park_id = p.park_id AND v.date = d.date
LEFT JOIN dim_weather_code wc ON wc.code = w.weather_code
WHERE p.is_current = 1
  AND d.date >= ?
  AND d.date <= (SELECT MAX(date) FROM fact_weather)
ORDER BY p.park_id, d.date
"""


def add_features(df: pd.DataFrame, horizon: int = 7) -> pd.DataFrame:
    """Признаки строятся только из прошлого: сдвиг не меньше горизонта прогноза."""
    df = df.sort_values(["park_id", "date"]).copy()
    # пропуски (строки в карантине) закрываем последним известным значением — только из прошлого
    df["visitors_ffill"] = df.groupby("park_id")["visitors"].ffill()
    g = df.groupby("park_id")["visitors_ffill"]
    df["lag7"] = g.shift(horizon)
    df["roll28_lag7"] = g.transform(lambda s: s.shift(horizon).rolling(28, min_periods=14).mean())
    df["month_sin"] = np.sin(2 * np.pi * df["month"] / 12)
    df["month_cos"] = np.cos(2 * np.pi * df["month"] / 12)
    df["is_rainy"] = (df["precip_mm"] >= 1).astype("Int64")
    return df


def build_mart_park_day(conn, cfg: dict) -> pd.DataFrame:
    df = pd.read_sql(MART_SQL, conn, params=(cfg["project"]["history_start"].isoformat(),))
    df = add_features(df, cfg["model"]["horizon_days"])
    df.to_sql("mart_park_day", conn, if_exists="replace", index=False)  # пересборка целиком = идемпотентно
    conn.commit()
    log.info("mart_park_day: %d строк, %d парков", len(df), df["park_id"].nunique())
    return df
