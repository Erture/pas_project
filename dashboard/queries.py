"""Запросы дашбордов. Дашборды читают только витрины (mart_*) и служебные таблицы (meta_*, dim_park)."""
from __future__ import annotations

import sqlite3

import numpy as np
import pandas as pd

TEMP_BINS = [-100, 0, 10, 18, 25, 100]
TEMP_LABELS = ["ниже 0°", "0…10°", "10…18°", "18…25°", "выше 25°"]
DOW = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]


def q(conn: sqlite3.Connection, sql: str, params=()) -> pd.DataFrame:
    return pd.read_sql(sql, conn, params=params)


def has_table(conn, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE name=?", (name,)).fetchone() is not None


# ------------------------------------------------------------ предметный дашборд
def latest_forecast(conn) -> pd.DataFrame:
    df = q(conn, """
        SELECT f.run_date, f.model, f.is_best, f.park_id, p.name AS park_name, f.date, f.horizon, f.y_pred
        FROM mart_forecast f JOIN dim_park p ON p.park_id = f.park_id AND p.is_current = 1
        WHERE f.run_date = (SELECT MAX(run_date) FROM mart_forecast)""")
    df["date"] = pd.to_datetime(df["date"])
    return df


def history(conn) -> pd.DataFrame:
    df = q(conn, """SELECT park_id, park_name, area_ha, date, dow, is_weekend, is_holiday, holiday_name,
                           t_mean, precip_mm, wind_max_kmh, weather_text, weather_source, visitors
                    FROM mart_park_day""")
    df["date"] = pd.to_datetime(df["date"])
    return df


def model_metrics(conn) -> pd.DataFrame:
    return q(conn, """SELECT model, fold, test_from, test_to, mae, mape, rmse, n_test FROM mart_model_metrics
                      WHERE run_date = (SELECT MAX(run_date) FROM mart_model_metrics)""")


def peak_thresholds(hist: pd.DataFrame, quantile: float, days: int = 56) -> pd.Series:
    """Порог пикового дня: квантиль фактической посещаемости парка за последние 8 недель (текущий сезон)."""
    h = hist.dropna(subset=["visitors"])
    h = h[h["date"] > h["date"].max() - pd.Timedelta(days=days)]
    return h.groupby("park_id")["visitors"].quantile(quantile)


def forecast_grid(fc: pd.DataFrame, hist: pd.DataFrame, thr: pd.Series) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Таблица парк × день и маска пиковых ячеек. В заголовке столбца — день и погода."""
    weather = (hist[hist["date"].isin(fc["date"].unique())]
               .groupby("date").agg(t=("t_mean", "mean"), p=("precip_mm", "mean")))

    def header(d):
        w = weather.loc[d] if d in weather.index else None
        wtxt = f" · {w['t']:+.0f}° · {w['p']:.0f} мм" if w is not None else ""
        return f"{DOW[d.weekday()]} {d:%d.%m}{wtxt}"

    grid = fc.pivot_table(index="park_name", columns="date", values="y_pred", aggfunc="sum")
    ids = fc.drop_duplicates("park_name").set_index("park_name")["park_id"]
    mask = grid.apply(lambda col: col > ids.reindex(grid.index).map(thr).values)
    grid.columns = [header(d) for d in grid.columns]
    mask.columns = grid.columns
    grid = grid.round(-1)
    return grid, mask


def weather_effect(hist: pd.DataFrame) -> pd.DataFrame:
    """Индекс посещаемости (100 = среднее парка за тот же день недели) по температуре и осадкам."""
    h = hist.dropna(subset=["visitors", "t_mean"]).copy()
    norm = h.groupby(["park_id", "dow"])["visitors"].transform("mean")
    h["index"] = h["visitors"] / norm * 100
    h["temp_bin"] = pd.cut(h["t_mean"], TEMP_BINS, labels=TEMP_LABELS)
    h["осадки"] = np.where(h["precip_mm"] >= 1, "с осадками (≥1 мм)", "сухо")
    out = (h.groupby(["temp_bin", "осадки"], observed=True)
             .agg(index=("index", "mean"), days=("index", "size")).reset_index())
    return out


# ------------------------------------------------------------ операционный дашборд
def runs(conn, limit: int = 30) -> pd.DataFrame:
    return q(conn, "SELECT * FROM meta_pipeline_runs ORDER BY started_at DESC, rowid DESC LIMIT ?", (limit,))


def load_log(conn, limit: int = 2000) -> pd.DataFrame:
    return q(conn, """SELECT run_id, load_id, source, status, started_at, finished_at, rows_read, rows_written,
                             attempts, request_url, landing_path, error, params
                      FROM meta_load_log ORDER BY started_at DESC, rowid DESC LIMIT ?""", (limit,))


def freshness(conn, today) -> pd.DataFrame:
    """По каждому источнику: последняя успешная загрузка и последняя дата данных."""
    today = pd.Timestamp(today)
    data_dates = {
        "osm": "SELECT MAX(snapshot_date) FROM stg_parks",
        "weather_archive": "SELECT MAX(date) FROM fact_weather WHERE source='archive'",
        "weather_forecast": "SELECT MAX(date) FROM fact_weather WHERE source='forecast'",
        "visits": "SELECT MAX(date) FROM fact_visits",
    }
    titles = {"osm": "OpenStreetMap", "weather_archive": "Open-Meteo, архив",
              "weather_forecast": "Open-Meteo, прогноз", "visits": "Счётчики (CSV)"}
    rows = []
    for src, sql in data_dates.items():
        last_ok = conn.execute("SELECT MAX(started_at) FROM meta_load_log WHERE source=? AND status='SUCCESS'",
                               (src,)).fetchone()[0]
        last_fail = conn.execute("SELECT MAX(started_at) FROM meta_load_log WHERE source=? AND status='FAILED'",
                                 (src,)).fetchone()[0]
        d = conn.execute(sql).fetchone()[0]
        rows.append({"source": src, "title": titles[src], "last_success": last_ok, "last_failure": last_fail,
                     "data_until": d, "lag_days": (today - pd.Timestamp(d)).days if d else None})
    return pd.DataFrame(rows)


def dq_results(conn, run_id: str | None = None) -> pd.DataFrame:
    if run_id is None:
        run_id = conn.execute("SELECT run_id FROM meta_dq_results ORDER BY checked_at DESC LIMIT 1").fetchone()
        run_id = run_id[0] if run_id else ""
    return q(conn, """SELECT rule_id, check_type, table_name, severity, status, failed_rows, total_rows,
                             description, details FROM meta_dq_results WHERE run_id = ?
                      ORDER BY CASE status WHEN 'PASS' THEN 1 ELSE 0 END, severity, rule_id""", (run_id,))


def dq_history(conn) -> pd.DataFrame:
    return q(conn, """SELECT r.run_date, d.run_id, SUM(d.status='PASS') AS passed, SUM(d.status<>'PASS') AS failed
                      FROM meta_dq_results d JOIN meta_pipeline_runs r ON r.run_id = d.run_id
                      GROUP BY d.run_id ORDER BY r.started_at""")


def rejects(conn) -> pd.DataFrame:
    return q(conn, "SELECT source, reason, COUNT(*) AS rows FROM stg_rejects GROUP BY 1, 2 ORDER BY rows DESC")


def lineage(conn) -> pd.DataFrame:
    return q(conn, "SELECT * FROM meta_lineage ORDER BY metric, step_no")


def park_history(conn) -> pd.DataFrame:
    return q(conn, """SELECT park_id, name, area_ha, lat, lon, valid_from, valid_to, is_current, attr_hash, load_id,
                             COUNT(*) OVER (PARTITION BY park_id) AS versions
                      FROM dim_park ORDER BY versions DESC, park_id, valid_from""")


def lineage_dot(steps: pd.DataFrame) -> str:
    """Граф Graphviz: дашборд сверху, источник снизу."""
    colors = {"dashboard": "#dbeafe", "mart": "#e0e7ff", "model": "#ede9fe", "core": "#dcfce7",
              "staging": "#fef9c3", "raw": "#ffedd5", "ingest": "#fee2e2", "source": "#f3f4f6"}
    lines = ['digraph G { rankdir=BT; node [shape=box, style="rounded,filled", fontname="Helvetica", fontsize=11];']
    for _, s in steps.iterrows():
        label = f"{s['layer'].upper()}\\n{s['object']}".replace('"', "'")
        lines.append(f'n{s["step_no"]} [label="{label}", fillcolor="{colors.get(s["layer"], "#fff")}"];')
    nums = list(steps["step_no"])
    for a, b in zip(nums[1:], nums[:-1]):
        lines.append(f"n{a} -> n{b};")
    lines.append("}")
    return "\n".join(lines)
