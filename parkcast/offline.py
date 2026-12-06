"""Offline-режим: генераторы ответов в ТОМ ЖЕ формате, что OpenStreetMap и Open-Meteo.

Нужны для тестов и демонстрации без интернета. Все значения детерминированы
(зависят только от даты и парка), поэтому повторный запуск даёт тот же результат.
"""
from __future__ import annotations

import hashlib
import math
from datetime import date, timedelta

import numpy as np

# 10 крупных парков Москвы + дубль (way и relation одного парка) для проверки склейки сущностей.
# Координаты и габариты приблизительные.
_PARKS = [
    ("relation", 1001, "Парк Горького", 55.7298, 37.6031, 0.0105, 0.0260),
    ("way", 2001, "Парк Горького", 55.7302, 37.6020, 0.0060, 0.0120),   # дубль
    ("relation", 1002, "Парк Сокольники", 55.7942, 37.6766, 0.0230, 0.0300),
    ("relation", 1003, "Измайловский парк", 55.7740, 37.7700, 0.0200, 0.0450),
    ("relation", 1004, "Царицыно", 55.6156, 37.6820, 0.0150, 0.0250),
    ("relation", 1005, "Коломенское", 55.6680, 37.6710, 0.0180, 0.0230),
    ("relation", 1006, "Кузьминки", 55.6990, 37.7880, 0.0170, 0.0260),
    ("way", 2002, "Нескучный сад", 55.7180, 37.5900, 0.0080, 0.0150),
    ("relation", 1007, "Филёвский парк", 55.7480, 37.4870, 0.0100, 0.0200),
    ("way", 2003, "Парк Зарядье", 55.7512, 37.6280, 0.0030, 0.0070),
    ("relation", 1008, "Парк Победы на Поклонной горе", 55.7310, 37.5060, 0.0070, 0.0130),
    ("way", 2004, "Сквер у театра", 55.7600, 37.6200, 0.0010, 0.0010),  # отсеется фильтром
]


def _rng(*parts) -> np.random.Generator:
    h = hashlib.md5("|".join(map(str, parts)).encode()).hexdigest()
    return np.random.default_rng(int(h[:12], 16))


def overpass_response() -> dict:
    elements = []
    for osm_type, osm_id, name, lat, lon, dlat, dlon in _PARKS:
        elements.append({
            "type": osm_type,
            "id": osm_id,
            "bounds": {"minlat": lat - dlat / 2, "minlon": lon - dlon / 2,
                       "maxlat": lat + dlat / 2, "maxlon": lon + dlon / 2},
            "tags": {"leisure": "park", "name": name},
        })
    return {"version": 0.6, "generator": "ParkCast offline", "elements": elements}


def _truth(d: date, lat: float) -> dict:
    """«Истинная» погода дня: сезонность + медленные колебания + шум."""
    doy = d.timetuple().tm_yday
    yr = _rng("year", d.year)
    ph1, ph2 = yr.uniform(0, 2 * math.pi, 2)
    r = _rng("day", d.isoformat(), round(lat, 1))
    season = 6.0 + 13.5 * math.sin(2 * math.pi * (doy - 115) / 365.25)
    anomaly = 3.0 * math.sin(2 * math.pi * doy / 9 + ph1) + 2.0 * math.sin(2 * math.pi * doy / 23 + ph2)
    t_mean = season + anomaly + r.normal(0, 1.5)
    amp = 3 + 2.5 * max(0.0, math.sin(2 * math.pi * (doy - 80) / 365.25))
    rain = r.random() < 0.45
    precip = float(r.gamma(0.8, 4.0)) if rain else 0.0
    wind = 8 + float(r.gamma(2.0, 4.0))
    if precip >= 0.2:
        snow = t_mean < 0
        code = (73 if precip > 4 else 71) if snow else (65 if precip > 10 else 63 if precip > 3 else 61)
    else:
        code = int(r.choice([0, 1, 2, 3]))
    return {"t_mean": round(t_mean, 1), "t_max": round(t_mean + amp, 1), "t_min": round(t_mean - amp, 1),
            "precip": round(precip, 1), "wind": round(wind, 1), "code": code}


def _response(lat: float, lon: float, days: list[date], noise_seed=None) -> dict:
    keys = ["temperature_2m_mean", "temperature_2m_max", "temperature_2m_min",
            "precipitation_sum", "wind_speed_10m_max", "weather_code"]
    daily = {"time": [d.isoformat() for d in days], **{k: [] for k in keys}}
    for d in days:
        t = _truth(d, lat)
        if noise_seed is not None and d > noise_seed:  # прогноз на будущее — с ошибкой
            r = _rng("fc", noise_seed.isoformat(), d.isoformat(), round(lat, 2))
            err = (d - noise_seed).days
            t["t_mean"] = round(t["t_mean"] + r.normal(0, 0.6 * err), 1)
            t["t_max"] = round(t["t_mean"] + 4, 1)
            t["t_min"] = round(t["t_mean"] - 4, 1)
            t["precip"] = round(max(0.0, t["precip"] + r.normal(0, 0.8 * err)), 1)
        for k, v in zip(keys, ["t_mean", "t_max", "t_min", "precip", "wind", "code"]):
            daily[k].append(t[v])
    return {"latitude": lat, "longitude": lon, "timezone": "Europe/Moscow",
            "daily_units": {"time": "iso8601", "temperature_2m_mean": "°C", "precipitation_sum": "mm"},
            "daily": daily}


def archive_response(lat: float, lon: float, start: date, end: date) -> dict:
    n = (end - start).days + 1
    return _response(lat, lon, [start + timedelta(days=i) for i in range(n)])


def forecast_response(lat: float, lon: float, today: date, past_days: int, forecast_days: int) -> dict:
    days = [today + timedelta(days=i) for i in range(-past_days, forecast_days)]
    return _response(lat, lon, days, noise_seed=today)
