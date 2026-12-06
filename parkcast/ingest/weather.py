"""Источник 2 — Open-Meteo (REST, JSON). Архив — инкрементально, прогноз — скользящее окно."""
from __future__ import annotations

import json
import logging
import time
from datetime import date, timedelta
from pathlib import Path

from .. import offline
from ..config import archive_end
from ..db import now_iso, scalar
from ..http import HttpClient
from ..loadlog import LoadLog

log = logging.getLogger(__name__)


def current_parks(conn) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT park_id, name, lat, lon FROM dim_park WHERE is_current = 1 ORDER BY park_id")]


def _save(cfg, ll: LoadLog, park_id: str, endpoint: str, url: str, payload: dict, n_days: int) -> None:
    out_dir = Path(cfg["project"]["landing_dir"]) / "weather" / endpoint
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{ll.load_id}.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    ll.landing_path, ll.request_url, ll.rows_read = str(path), url, n_days
    before = ll.conn.total_changes
    ll.conn.execute(
        "INSERT OR IGNORE INTO raw_weather (load_id, park_id, endpoint, request_url, payload, loaded_at) "
        "VALUES (?,?,?,?,?,?)",
        (ll.load_id, park_id, endpoint, url, json.dumps(payload, ensure_ascii=False), now_iso()),
    )
    ll.rows_written = n_days if ll.conn.total_changes > before else 0
    ll.conn.commit()


def _check_payload(payload: dict) -> int:
    daily = payload.get("daily")
    if not daily or "time" not in daily:
        raise ValueError(f"в ответе нет daily.time: {str(payload)[:200]}")
    return len(daily["time"])


def ingest_weather(conn, cfg: dict, run_id: str, http: HttpClient | None) -> None:
    w, p = cfg["weather"], cfg["project"]
    offline_mode = p["source_mode"] == "offline"
    today, start_all, end_archive = p["today"], p["history_start"], archive_end(cfg)
    parks = current_parks(conn)
    if not parks:
        log.warning("справочник парков пуст — погоду загружать не для чего")
        return

    for park in parks:
        # ---- архив: только даты после водяного знака ----
        wm = scalar(conn, "SELECT MAX(date) FROM stg_weather WHERE park_id=? AND source='archive'",
                    (park["park_id"],))
        start = max(start_all, date.fromisoformat(wm) + timedelta(days=1)) if wm else start_all
        params = {"park_id": park["park_id"], "start_date": start, "end_date": end_archive}
        with LoadLog(conn, run_id, "weather_archive", params) as ll:
            if start > end_archive:
                ll.skip(f"новых дат нет (водяной знак {wm})")
            else:
                if offline_mode:
                    payload, ll.attempts, url = offline.archive_response(park["lat"], park["lon"], start, end_archive), 1, "offline://archive"
                else:
                    payload, ll.attempts, url = http.get_json(w["archive_url"], {
                        "latitude": park["lat"], "longitude": park["lon"],
                        "start_date": start.isoformat(), "end_date": end_archive.isoformat(),
                        "daily": ",".join(w["daily_vars"]), "timezone": w["timezone"]})
                    time.sleep(w["request_pause_sec"])
                _save(cfg, ll, park["park_id"], "archive", url, payload, _check_payload(payload))

        # ---- прогноз: окно [today - past_days; today + forecast_days) перезаписывается ----
        params = {"park_id": park["park_id"], "past_days": w["past_days"], "forecast_days": w["forecast_days"],
                  "issued": today}
        with LoadLog(conn, run_id, "weather_forecast", params) as ll:
            done = scalar(conn, "SELECT COUNT(*) FROM meta_load_log WHERE source='weather_forecast' "
                                "AND status='SUCCESS' AND json_extract(params,'$.park_id')=? "
                                "AND json_extract(params,'$.issued')=?", (park["park_id"], today.isoformat()))
            if done:
                ll.skip(f"прогноз от {today} уже загружен")
                continue
            if offline_mode:
                payload, ll.attempts, url = offline.forecast_response(
                    park["lat"], park["lon"], today, w["past_days"], w["forecast_days"]), 1, "offline://forecast"
            else:
                payload, ll.attempts, url = http.get_json(w["forecast_url"], {
                    "latitude": park["lat"], "longitude": park["lon"],
                    "past_days": w["past_days"], "forecast_days": w["forecast_days"],
                    "daily": ",".join(w["daily_vars"]), "timezone": w["timezone"]})
                time.sleep(w["request_pause_sec"])
            _save(cfg, ll, park["park_id"], "forecast", url, payload, _check_payload(payload))
