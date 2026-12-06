"""Слой STAGING: типизация, нормализация, дедупликация, разрешение сущностей, карантин."""
from __future__ import annotations

import json
import logging
import math
import re
from datetime import date

from .db import now_iso, upsert

log = logging.getLogger(__name__)


def _unprocessed(conn, source: str) -> list[str]:
    return [r[0] for r in conn.execute(
        "SELECT load_id FROM meta_load_log WHERE source=? AND status='SUCCESS' AND processed=0 "
        "ORDER BY started_at, load_id", (source,))]


def _mark_processed(conn, load_ids: list[str]) -> None:
    conn.executemany("UPDATE meta_load_log SET processed=1 WHERE load_id=?", [(x,) for x in load_ids])


def _reject(conn, source: str, key: str, reason: str, record, load_id: str) -> None:
    conn.execute("INSERT OR IGNORE INTO stg_rejects VALUES (?,?,?,?,?,?)",
                 (source, key, reason, json.dumps(record, ensure_ascii=False, default=str), load_id, now_iso()))


# ------------------------------------------------------------------ парки
def normalize_name(name: str) -> str:
    s = name.lower().replace("ё", "е")
    s = re.sub(r"[«»\"'.,()\-]", " ", s)
    s = re.sub(r"\b(парк|имени|им|культуры и отдыха)\b", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def bbox_area_ha(b: dict) -> float:
    """Площадь по габаритному прямоугольнику, га (приближённо)."""
    lat = (b["minlat"] + b["maxlat"]) / 2
    dx = (b["maxlon"] - b["minlon"]) * 111.32 * math.cos(math.radians(lat))
    dy = (b["maxlat"] - b["minlat"]) * 110.57
    return round(dx * dy * 100, 1)


def stage_parks(conn, cfg: dict) -> tuple[list[dict], str | None]:
    """Разбирает последний снимок OSM. Возвращает (парки, load_id) или ([], None) если нового снимка нет."""
    loads = _unprocessed(conn, "osm")
    if not loads:
        return [], None
    load_id = loads[-1]  # снимок полный — нужен только последний
    o = cfg["osm"]
    excl = [p.lower() for p in o["exclude_name_patterns"]]
    candidates = {}
    for r in conn.execute("SELECT osm_type, osm_id, payload FROM raw_osm_parks WHERE load_id=?", (load_id,)):
        el = json.loads(r["payload"])
        key = f"{r['osm_type']}/{r['osm_id']}"
        name = (el.get("tags") or {}).get("name")
        b = el.get("bounds")
        if not name or not b:
            _reject(conn, "osm", key, "нет имени или габаритов", el, load_id)
            continue
        if any(p in name.lower() for p in excl):
            continue
        park = {
            "park_id": f"{r['osm_type'][0]}{r['osm_id']}",
            "osm_type": r["osm_type"], "osm_id": r["osm_id"], "name": name.strip(),
            "name_norm": normalize_name(name),
            "lat": round((b["minlat"] + b["maxlat"]) / 2, 5), "lon": round((b["minlon"] + b["maxlon"]) / 2, 5),
            "area_ha": bbox_area_ha(b),
            "tags": json.dumps(el.get("tags"), ensure_ascii=False, sort_keys=True),
            "snapshot_date": cfg["project"]["today"].isoformat(), "load_id": load_id,
        }
        # разрешение сущностей: один парк бывает и way, и relation — оставляем больший объект
        prev = candidates.get(park["name_norm"])
        if prev is None or park["area_ha"] > prev["area_ha"]:
            if prev is not None:
                _reject(conn, "osm", f"{prev['osm_type']}/{prev['osm_id']}", "дубль сущности (склеен по имени)", prev, load_id)
            candidates[park["name_norm"]] = park
        else:
            _reject(conn, "osm", key, "дубль сущности (склеен по имени)", park, load_id)

    parks = [p for p in candidates.values() if p["area_ha"] >= o["min_area_ha"]]
    parks = sorted(parks, key=lambda p: (-p["area_ha"], p["park_id"]))[: o["top_n"]]
    conn.execute("DELETE FROM stg_parks")  # staging парков = последний снимок
    upsert(conn, "stg_parks", parks, ["park_id"])
    _mark_processed(conn, loads)
    conn.commit()
    log.info("staging: парков в снимке — %d (из %d кандидатов)", len(parks), len(candidates))
    return parks, load_id


# ------------------------------------------------------------------ погода
WEATHER_MAP = {
    "t_mean": "temperature_2m_mean", "t_max": "temperature_2m_max", "t_min": "temperature_2m_min",
    "precip_mm": "precipitation_sum", "wind_max_kmh": "wind_speed_10m_max", "weather_code": "weather_code",
}
REQUIRED = {"temperature_2m_max", "temperature_2m_min", "precipitation_sum"}


def stage_weather(conn, cfg: dict) -> int:
    changed = 0
    loads = _unprocessed(conn, "weather_archive") + _unprocessed(conn, "weather_forecast")
    loads = [r[0] for r in conn.execute(  # в порядке загрузки, чтобы свежий прогноз перекрывал старый
        f"SELECT load_id FROM meta_load_log WHERE load_id IN ({','.join('?' * len(loads))}) ORDER BY started_at, load_id",
        loads)] if loads else []
    for load_id in loads:
        r = conn.execute("SELECT park_id, endpoint, payload FROM raw_weather WHERE load_id=?", (load_id,)).fetchone()
        if r is None:
            continue
        payload = json.loads(r["payload"])
        daily = payload.get("daily", {})
        missing = REQUIRED - set(daily)
        if missing:  # изменение схемы источника: пропало обязательное поле
            raise ValueError(f"{load_id}: в ответе нет полей {missing}")
        extra = set(daily) - set(WEATHER_MAP.values()) - {"time"}
        if extra:
            log.warning("%s: новые поля источника проигнорированы: %s", load_id, extra)
        rows, hist = [], []
        issued = None
        if r["endpoint"] == "forecast":
            issued = json.loads(conn.execute("SELECT params FROM meta_load_log WHERE load_id=?",
                                             (load_id,)).fetchone()[0])["issued"]
        for i, d in enumerate(daily["time"]):
            row = {"park_id": r["park_id"], "date": d}
            for col, src in WEATHER_MAP.items():
                vals = daily.get(src)
                row[col] = vals[i] if vals is not None else None
            if row["t_mean"] is None and row["t_max"] is not None and row["t_min"] is not None:
                row["t_mean"] = round((row["t_max"] + row["t_min"]) / 2, 1)
            key = f"{load_id}:{d}"
            try:
                date.fromisoformat(d)
            except ValueError:
                _reject(conn, "weather", key, "некорректная дата", row, load_id)
                continue
            if row["t_mean"] is None:
                _reject(conn, "weather", key, "нет температуры", row, load_id)
                continue
            if not -60 <= row["t_mean"] <= 60 or (row["precip_mm"] is not None and row["precip_mm"] < 0):
                _reject(conn, "weather", key, "значение вне физического диапазона", row, load_id)
                continue
            row["weather_code"] = int(row["weather_code"]) if row["weather_code"] is not None else None
            row["source"], row["load_id"] = r["endpoint"], load_id
            rows.append(row)
            if issued and d >= issued:
                hist.append({"park_id": r["park_id"], "target_date": d, "issued_date": issued,
                             "t_mean": row["t_mean"], "precip_mm": row["precip_mm"],
                             "wind_max_kmh": row["wind_max_kmh"], "weather_code": row["weather_code"],
                             "load_id": load_id})
        data_cols = [c for c in rows[0] if c != "load_id"] if rows else []
        if r["endpoint"] == "archive":
            # архив — эталон: перезаписывает прогнозные значения
            changed += upsert(conn, "stg_weather", rows, ["park_id", "date"],
                              update_cols=data_cols + ["load_id"])
        else:
            # прогноз не затирает архив
            changed += upsert(conn, "stg_weather", rows, ["park_id", "date"],
                              update_cols=data_cols + ["load_id"], extra_where="stg_weather.source = 'forecast'")
            upsert(conn, "hist_weather_forecast", hist, ["park_id", "target_date", "issued_date"])
    _mark_processed(conn, loads)
    conn.commit()
    log.info("staging: погода — изменено строк %d", changed)
    return changed


# ------------------------------------------------------------------ посещаемость
def stage_visits(conn, cfg: dict) -> int:
    loads = _unprocessed(conn, "visits")
    if not loads:
        return 0
    known_parks = {r[0] for r in conn.execute("SELECT DISTINCT park_id FROM dim_park")}
    best: dict[tuple, dict] = {}
    for load_id in loads:
        for r in conn.execute("SELECT * FROM raw_visits WHERE load_id=? ORDER BY file_name, row_num", (load_id,)):
            rec = dict(r)
            key = f"{r['file_name']}:{r['row_num']}"
            try:
                d = date.fromisoformat((r["date"] or "").strip()).isoformat()
            except ValueError:
                _reject(conn, "visits", key, "некорректная дата", rec, load_id)
                continue
            v_raw = (r["visitors"] or "").strip()
            if not v_raw.lstrip("-").isdigit():
                _reject(conn, "visits", key, "visitors не целое число", rec, load_id)
                continue
            v = int(v_raw)
            if not 0 <= v <= 200_000:
                _reject(conn, "visits", key, "visitors вне диапазона 0–200000", rec, load_id)
                continue
            park_id = (r["park_id"] or "").strip()
            if park_id not in known_parks:
                _reject(conn, "visits", key, "неизвестный park_id", rec, load_id)
                continue
            k = (park_id, d)
            if k in best:
                _reject(conn, "visits", key, "дубль (park_id, date)", rec, load_id)
            best[k] = {"park_id": park_id, "date": d, "visitors": v, "file_name": r["file_name"], "load_id": load_id}
    changed = upsert(conn, "stg_visits", list(best.values()), ["park_id", "date"],
                     update_cols=["visitors", "file_name", "load_id"])
    _mark_processed(conn, loads)
    conn.commit()
    log.info("staging: посещаемость — изменено строк %d", changed)
    return changed
