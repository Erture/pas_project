"""Метаданные: загрузка описания происхождения показателей в meta_lineage и трассировка строки."""
from __future__ import annotations

import yaml


def load_lineage(conn, cfg: dict) -> int:
    spec = yaml.safe_load(open(cfg["lineage"]["file"], encoding="utf-8"))["metrics"]
    rows = []
    for metric, m in spec.items():
        for i, step in enumerate(m["chain"], start=1):
            rows.append((metric, m["title"], i, step["layer"], step["object"], step.get("detail")))
    with conn:  # транзакция: описание заменяется целиком
        conn.execute("DELETE FROM meta_lineage")
        conn.executemany("INSERT INTO meta_lineage VALUES (?,?,?,?,?,?)", rows)
    return len(rows)


def trace_forecast(conn, park_id: str, date: str) -> list[dict]:
    """Конкретная цепочка для одной точки прогноза: прогноз → витрина → факты → загрузки → источник."""
    out = []
    f = conn.execute("SELECT * FROM mart_forecast WHERE park_id=? AND date=? AND is_best=1 "
                     "ORDER BY run_date DESC LIMIT 1", (park_id, date)).fetchone()
    if f:
        out.append({"шаг": "mart_forecast", "что": f"y_pred = {f['y_pred']:.0f}, модель {f['model']}",
                    "ключ": f"run_id {f['run_id']}"})
    w = conn.execute("SELECT * FROM fact_weather WHERE park_id=? AND date=?", (park_id, date)).fetchone()
    if w:
        out.append({"шаг": "fact_weather", "что": f"t_mean {w['t_mean']} °C, осадки {w['precip_mm']} мм ({w['source']})",
                    "ключ": f"load_id {w['load_id']}"})
        ll = conn.execute("SELECT * FROM meta_load_log WHERE load_id=?", (w["load_id"],)).fetchone()
        if ll:
            out.append({"шаг": "meta_load_log", "что": f"{ll['source']}, {ll['started_at']}, {ll['status']}",
                        "ключ": f"файл {ll['landing_path']}"})
            out.append({"шаг": "источник", "что": "Open-Meteo", "ключ": ll["request_url"]})
    lag_row = conn.execute("SELECT v.*, s.file_name FROM fact_visits v LEFT JOIN stg_visits s "
                           "ON s.park_id=v.park_id AND s.date=v.date WHERE v.park_id=? AND v.date=date(?, '-7 day')",
                           (park_id, date)).fetchone()
    if lag_row:
        out.append({"шаг": "fact_visits (lag7)", "что": f"{lag_row['date']}: {lag_row['visitors']} чел.",
                    "ключ": f"load_id {lag_row['load_id']}"})
        out.append({"шаг": "источник", "что": "CSV счётчиков", "ключ": lag_row["file_name"]})
    return out
