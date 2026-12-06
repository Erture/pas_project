"""Слой CORE: справочники (dim_*), факты (fact_*), история изменений парков (SCD2)."""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import date, timedelta

from .db import upsert

log = logging.getLogger(__name__)

# Нерабочие праздничные дни РФ (ст. 112 ТК РФ), без учёта переносов
_HOLIDAYS = {
    (1, 1): "Новогодние каникулы", (1, 2): "Новогодние каникулы", (1, 3): "Новогодние каникулы",
    (1, 4): "Новогодние каникулы", (1, 5): "Новогодние каникулы", (1, 6): "Новогодние каникулы",
    (1, 7): "Рождество Христово", (1, 8): "Новогодние каникулы",
    (2, 23): "День защитника Отечества", (3, 8): "Международный женский день",
    (5, 1): "Праздник Весны и Труда", (5, 9): "День Победы",
    (6, 12): "День России", (11, 4): "День народного единства",
}


def ru_holiday(d: date) -> str | None:
    return _HOLIDAYS.get((d.month, d.day))


WEATHER_CODES = {
    0: ("Ясно", 0), 1: ("Преимущественно ясно", 0), 2: ("Переменная облачность", 0), 3: ("Пасмурно", 0),
    45: ("Туман", 0), 48: ("Изморозь", 0),
    51: ("Слабая морось", 1), 53: ("Морось", 1), 55: ("Сильная морось", 1),
    56: ("Ледяная морось", 1), 57: ("Сильная ледяная морось", 1),
    61: ("Слабый дождь", 1), 63: ("Дождь", 1), 65: ("Сильный дождь", 1),
    66: ("Ледяной дождь", 1), 67: ("Сильный ледяной дождь", 1),
    71: ("Слабый снег", 1), 73: ("Снег", 1), 75: ("Сильный снег", 1), 77: ("Снежные зёрна", 1),
    80: ("Слабый ливень", 1), 81: ("Ливень", 1), 82: ("Сильный ливень", 1),
    85: ("Снегопад", 1), 86: ("Сильный снегопад", 1),
    95: ("Гроза", 1), 96: ("Гроза с градом", 1), 99: ("Сильная гроза с градом", 1),
}


def build_reference(conn, cfg: dict) -> None:
    start = cfg["project"]["history_start"]
    end = cfg["project"]["today"] + timedelta(days=60)
    rows = []
    d = start
    while d <= end:
        hol = ru_holiday(d)
        rows.append({"date": d.isoformat(), "year": d.year, "month": d.month, "day": d.day,
                     "dow": d.weekday(), "is_weekend": int(d.weekday() >= 5),
                     "is_holiday": int(hol is not None), "holiday_name": hol})
        d += timedelta(days=1)
    upsert(conn, "dim_date", rows, ["date"])
    upsert(conn, "dim_weather_code",
           [{"code": c, "description": t, "is_precip": p} for c, (t, p) in WEATHER_CODES.items()], ["code"])
    conn.commit()


ATTRS = ("name", "lat", "lon", "area_ha", "tags")


def attr_hash(p: dict) -> str:
    return hashlib.sha256(json.dumps([p[a] for a in ATTRS], ensure_ascii=False).encode()).hexdigest()[:16]


def apply_scd2(conn, parks: list[dict], snapshot_date: str, load_id: str | None) -> dict:
    """SCD тип 2: изменился хеш атрибутов → закрываем старую версию и открываем новую."""
    stats = {"inserted": 0, "changed": 0, "closed": 0}
    current = {r["park_id"]: dict(r) for r in conn.execute("SELECT * FROM dim_park WHERE is_current = 1")}
    seen = set()
    for p in parks:
        h = attr_hash(p)
        seen.add(p["park_id"])
        cur = current.get(p["park_id"])
        if cur and cur["attr_hash"] == h:
            continue  # ничего не изменилось — повторный запуск ничего не пишет
        if cur:
            conn.execute("UPDATE dim_park SET valid_to=?, is_current=0 WHERE park_sk=?", (snapshot_date, cur["park_sk"]))
            stats["changed"] += 1
        else:
            stats["inserted"] += 1
        conn.execute(
            "INSERT INTO dim_park (park_id, name, lat, lon, area_ha, tags, attr_hash, valid_from, valid_to, is_current, load_id) "
            "VALUES (?,?,?,?,?,?,?,?,NULL,1,?)",
            (p["park_id"], p["name"], p["lat"], p["lon"], p["area_ha"], p["tags"], h, snapshot_date, load_id))
    for park_id, cur in current.items():
        if park_id not in seen:  # парк пропал из снимка
            conn.execute("UPDATE dim_park SET valid_to=?, is_current=0 WHERE park_sk=?", (snapshot_date, cur["park_sk"]))
            stats["closed"] += 1
    conn.commit()
    if any(stats.values()):
        log.info("dim_park (SCD2): %s", stats)
    return stats


def load_facts(conn) -> dict:
    """Переносит из staging в core только строки актуальных парков. Идемпотентно (upsert)."""
    res = {}
    for table, src, cols in (
        ("fact_weather", "stg_weather",
         ["park_id", "date", "t_mean", "t_max", "t_min", "precip_mm", "wind_max_kmh", "weather_code", "source", "load_id"]),
        ("fact_visits", "stg_visits", ["park_id", "date", "visitors", "load_id"]),
    ):
        upd = [c for c in cols if c not in ("park_id", "date")]
        changed_cond = " OR ".join(f"{table}.{c} IS NOT excluded.{c}" for c in upd)
        before = conn.total_changes
        conn.execute(
            f"INSERT INTO {table} ({', '.join(cols)}) "
            f"SELECT {', '.join('s.' + c for c in cols)} FROM {src} s "
            f"JOIN dim_park p ON p.park_id = s.park_id AND p.is_current = 1 WHERE true "
            f"ON CONFLICT(park_id, date) DO UPDATE SET {', '.join(f'{c}=excluded.{c}' for c in upd)} "
            f"WHERE {changed_cond}")
        res[table] = conn.total_changes - before
    conn.commit()
    log.info("core: изменено строк %s", res)
    return res
