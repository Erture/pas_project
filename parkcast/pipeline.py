"""Оркестрация полного цикла: ingest → staging → core → DQ → mart → модели."""
from __future__ import annotations

import logging

from . import core, dq, lineage, marts, models, simulator, staging
from .db import connect, init_db, now_iso
from .http import HttpClient
from .ingest.osm import ingest_osm
from .ingest.visits import ingest_visits
from .ingest.weather import ingest_weather
from .loadlog import new_id

log = logging.getLogger(__name__)


def run(cfg: dict, force_osm: bool = False, full_refresh: bool = False) -> str:
    conn = connect(cfg["project"]["db_path"])
    init_db(conn)
    run_id = new_id("run")
    conn.execute("INSERT INTO meta_pipeline_runs (run_id, started_at, status, source_mode, run_date) "
                 "VALUES (?,?, 'RUNNING', ?, ?)",
                 (run_id, now_iso(), cfg["project"]["source_mode"], cfg["project"]["today"].isoformat()))
    conn.commit()
    log.info("=== запуск %s (режим %s, дата %s) ===", run_id, cfg["project"]["source_mode"], cfg["project"]["today"])
    http = HttpClient.from_config(cfg) if cfg["project"]["source_mode"] == "online" else None
    status, dq_status, message = "SUCCESS", None, None
    try:
        if full_refresh:  # полная переобработка raw → staging (сами данные из источников не перекачиваются)
            conn.execute("UPDATE meta_load_log SET processed = 0 WHERE status = 'SUCCESS'")
            conn.commit()
        lineage.load_lineage(conn, cfg)
        core.build_reference(conn, cfg)

        # 1. справочник парков
        ingest_osm(conn, cfg, run_id, http, force=force_osm)
        parks, load_id = staging.stage_parks(conn, cfg)
        if load_id:
            core.apply_scd2(conn, parks, cfg["project"]["today"].isoformat(), load_id)

        # 2. погода
        ingest_weather(conn, cfg, run_id, http)
        staging.stage_weather(conn, cfg)

        # 3. посещаемость (симулятор → CSV → загрузка)
        simulator.simulate(conn, cfg)
        ingest_visits(conn, cfg, run_id)
        staging.stage_visits(conn, cfg)

        # 4. core
        core.load_facts(conn)

        failed = conn.execute("SELECT COUNT(*) FROM meta_load_log WHERE run_id=? AND status='FAILED'",
                              (run_id,)).fetchone()[0]
        if failed:
            status, message = "PARTIAL", f"неудачных загрузок: {failed}, работаем на накопленных данных"

        # 5. качество
        dq_status = dq.run_dq(conn, cfg, run_id)
        if dq_status == "ERROR" and cfg["dq"]["block_on_error"]:
            status, message = "BLOCKED_BY_DQ", "есть ошибки качества уровня error — витрины и прогноз не обновлены"
            log.error(message)
        else:
            # 6. витрины и прогноз
            mart = marts.build_mart_park_day(conn, cfg)
            models.train_and_forecast(conn, cfg, run_id, mart)
    except Exception as e:
        status, message = "FAILED", f"{type(e).__name__}: {e}"
        log.exception("конвейер упал")
    finally:
        conn.execute("UPDATE meta_pipeline_runs SET finished_at=?, status=?, dq_status=?, message=? WHERE run_id=?",
                     (now_iso(), status, dq_status, message, run_id))
        conn.commit()
        conn.close()
    log.info("=== %s: %s %s ===", run_id, status, message or "")
    return status
