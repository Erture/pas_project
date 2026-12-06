"""Симулятор счётчиков на входах в парки (источник 3, синтетический).

Открытых дневных данных о посещаемости парков нет, поэтому целевая переменная
генерируется по реальной погоде, площади парка, календарю и сезону.
Результат детерминирован: seed = (seed из конфига, парк, дата) — повторный запуск
создаёт байт-в-байт те же файлы. Часть строк намеренно портится, чтобы было что ловить DQ.
"""
from __future__ import annotations

import csv
import hashlib
import logging
import math
from datetime import date, timedelta
from pathlib import Path

import numpy as np

from .core import ru_holiday

log = logging.getLogger(__name__)

DOW_FACTOR = [0.85, 0.82, 0.85, 0.9, 1.1, 1.6, 1.5]  # пн..вс


def expected_visitors(area_ha: float, d: date, t_mean: float, precip: float, wind: float) -> float:
    base = 600 * math.sqrt(max(area_ha, 1))
    f_temp = 0.15 + 0.85 * math.exp(-((t_mean - 22) / 11) ** 2)
    f_rain = 1 / (1 + 0.25 * max(precip, 0))
    f_wind = 1 - min(0.3, max(0.0, wind - 20) / 60)
    f_dow = DOW_FACTOR[d.weekday()]
    f_hol = 1.5 if ru_holiday(d) else 1.0
    f_season = 1.15 if d.month in (6, 7, 8) else 1.0
    return base * f_temp * f_rain * f_wind * f_dow * f_hol * f_season


def _rng(seed, *parts):
    h = hashlib.md5("|".join(map(str, (seed, *parts))).encode()).hexdigest()
    return np.random.default_rng(int(h[:12], 16))


def simulate(conn, cfg: dict) -> int:
    """Создаёт недостающие файлы visits_YYYY-MM-DD.csv до вчерашнего дня включительно."""
    sim = cfg["visits"]["simulator"]
    if not sim["enabled"]:
        return 0
    out = Path(cfg["visits"]["incoming_dir"])
    out.mkdir(parents=True, exist_ok=True)
    yesterday = cfg["project"]["today"] - timedelta(days=1)
    parks = {r["park_id"]: r["area_ha"] for r in conn.execute(
        "SELECT park_id, area_ha FROM dim_park WHERE is_current = 1")}
    if not parks:
        return 0
    rows = conn.execute(
        "SELECT park_id, date, t_mean, precip_mm, wind_max_kmh FROM stg_weather WHERE date <= ? ORDER BY date",
        (yesterday.isoformat(),)).fetchall()
    by_date: dict[str, list] = {}
    for r in rows:
        if r["park_id"] in parks:
            by_date.setdefault(r["date"], []).append(r)

    created = 0
    for d_str, day_rows in by_date.items():
        path = out / f"visits_{d_str}.csv"
        if path.exists() or len(day_rows) < len(parks):
            continue  # файл уже есть или погода по дню ещё неполная
        d = date.fromisoformat(d_str)
        lines = []
        for r in sorted(day_rows, key=lambda x: x["park_id"]):
            rng = _rng(sim["seed"], r["park_id"], d_str)
            mu = expected_visitors(parks[r["park_id"]], d, r["t_mean"], r["precip_mm"] or 0, r["wind_max_kmh"] or 0)
            visitors = str(int(round(mu * rng.lognormal(0, 0.12))))
            park_id = r["park_id"]
            # --- намеренные ошибки «счётчиков» ---
            roll = rng.random()
            er = sim["error_rate"]
            if roll < er * 0.25:
                visitors = str(-int(visitors))          # отрицательное значение
            elif roll < er * 0.5:
                visitors = ""                           # пропуск
            elif roll < er * 0.75:
                park_id = "x_unknown"                   # неизвестный парк
            lines.append([park_id, d_str, visitors])
            if er * 0.75 <= roll < er:
                lines.append([park_id, d_str, visitors])  # дубль строки
        with path.open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["park_id", "date", "visitors"])
            w.writerows(lines)
        created += 1
    if created:
        log.info("симулятор: создано файлов посещаемости — %d", created)
    return created
