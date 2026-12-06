"""Проверки ключевых свойств системы: идемпотентность, инкремент, устойчивость, SCD2, отсутствие утечек, DQ."""
import hashlib
from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from parkcast import core, dq, pipeline
from parkcast.config import load_config
from parkcast.db import connect, init_db
from parkcast.http import HttpClient, SourceUnavailable
from parkcast.marts import add_features

TODAY = date(2025, 6, 30)


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("PARKCAST_SOURCE_MODE", "offline")
    monkeypatch.setenv("PARKCAST_DB_PATH", str(tmp_path / "wh.db"))
    monkeypatch.setenv("PARKCAST_LANDING_DIR", str(tmp_path / "landing"))
    monkeypatch.setenv("PARKCAST_INCOMING_DIR", str(tmp_path / "incoming"))
    monkeypatch.setenv("PARKCAST_TODAY", TODAY.isoformat())
    c = load_config()
    c["project"]["history_start"] = date(2024, 12, 1)  # короткая история — быстрые тесты
    c["project"]["log_dir"] = str(tmp_path / "logs")
    return c


def table_digest(conn, table, exclude=("run_id",)):
    df = pd.read_sql(f"SELECT * FROM {table}", conn)
    df = df.drop(columns=[c for c in exclude if c in df.columns])
    df = df.sort_values(list(df.columns)).reset_index(drop=True)
    return hashlib.md5(pd.util.hash_pandas_object(df, index=False).values.tobytes()).hexdigest()


TABLES = ["stg_weather", "stg_visits", "dim_park", "fact_weather", "fact_visits", "mart_park_day", "mart_forecast"]


def test_rerun_is_idempotent(cfg):
    assert pipeline.run(cfg) == "SUCCESS"
    conn = connect(cfg["project"]["db_path"])
    before = {t: table_digest(conn, t) for t in TABLES}
    assert pipeline.run(cfg) == "SUCCESS"
    after = {t: table_digest(conn, t) for t in TABLES}
    assert before == after
    last_run = conn.execute("SELECT run_id FROM meta_pipeline_runs ORDER BY rowid DESC LIMIT 1").fetchone()[0]
    statuses = {r[0] for r in conn.execute("SELECT status FROM meta_load_log WHERE run_id=?", (last_run,))}
    assert statuses == {"SKIPPED"}, "повторный запуск не должен ничего догружать"


def test_next_day_loads_only_new_dates(cfg):
    pipeline.run(cfg)
    cfg["project"]["today"] = TODAY + timedelta(days=1)
    pipeline.run(cfg)
    conn = connect(cfg["project"]["db_path"])
    last_run = conn.execute("SELECT run_id FROM meta_pipeline_runs ORDER BY rowid DESC LIMIT 1").fetchone()[0]
    reads = [r[0] for r in conn.execute(
        "SELECT rows_read FROM meta_load_log WHERE run_id=? AND source='weather_archive'", (last_run,))]
    assert reads and all(n == 1 for n in reads)  # ровно один новый день по каждому парку


def test_unavailable_source_does_not_stop_pipeline(cfg, monkeypatch):
    pipeline.run(cfg)  # накопили данные
    cfg["project"]["source_mode"] = "online"
    cfg["project"]["today"] = TODAY + timedelta(days=1)

    class DeadHttp:
        def get_json(self, *a, **k):
            raise SourceUnavailable("timeout после 5 попыток")
        post_json = get_json

    monkeypatch.setattr(HttpClient, "from_config", classmethod(lambda cls, c: DeadHttp()))
    status = pipeline.run(cfg)
    conn = connect(cfg["project"]["db_path"])
    failed = conn.execute("SELECT COUNT(*) FROM meta_load_log WHERE status='FAILED' AND error LIKE '%timeout%'").fetchone()[0]
    assert failed > 0
    assert status in ("PARTIAL", "BLOCKED_BY_DQ")
    assert conn.execute("SELECT COUNT(*) FROM fact_weather").fetchone()[0] > 0  # накопленные данные целы


def test_scd2_versions(cfg):
    conn = connect(cfg["project"]["db_path"])
    init_db(conn)
    park = {"park_id": "r1", "name": "Парк", "lat": 55.7, "lon": 37.6, "area_ha": 100.0, "tags": "{}"}
    core.apply_scd2(conn, [park], "2025-01-01", "l1")
    assert core.apply_scd2(conn, [park], "2025-01-02", "l2") == {"inserted": 0, "changed": 0, "closed": 0}
    core.apply_scd2(conn, [{**park, "name": "Парк культуры"}], "2025-02-01", "l3")
    rows = conn.execute("SELECT name, valid_from, valid_to, is_current FROM dim_park ORDER BY park_sk").fetchall()
    assert [tuple(r) for r in rows] == [("Парк", "2025-01-01", "2025-02-01", 0),
                                        ("Парк культуры", "2025-02-01", None, 1)]
    core.apply_scd2(conn, [], "2025-03-01", "l4")  # парк пропал из снимка
    assert conn.execute("SELECT COUNT(*) FROM dim_park WHERE is_current=1").fetchone()[0] == 0


def test_features_use_only_past():
    dates = pd.date_range("2025-01-01", periods=60)
    df = pd.DataFrame({"park_id": "p", "date": dates, "month": dates.month,
                       "visitors": np.arange(60, dtype=float), "precip_mm": 0.0})
    out = add_features(df, horizon=7)
    # lag7 в день d — это посещаемость ровно d-7, а не позже
    assert out["lag7"].iloc[7:].tolist() == list(np.arange(53, dtype=float))
    # скользящее среднее заканчивается на d-7: для дня 40 это среднее дней 6..33
    assert out["roll28_lag7"].iloc[40] == pytest.approx(np.mean(np.arange(6, 34)))


def test_http_retries_then_succeeds():
    class Resp:
        def __init__(self, code):
            self.status_code, self.headers, self.url, self.text = code, {}, "http://x", ""
        def json(self):
            return {"ok": True}

    class Session:
        headers = {}
        calls = 0
        def request(self, *a, **k):
            Session.calls += 1
            return Resp(503 if Session.calls < 3 else 200)

    http = HttpClient(max_retries=5, backoff=0, session=Session(), sleep=lambda s: None)
    data, attempts, _ = http.get_json("http://x")
    assert data == {"ok": True} and attempts == 3


def test_dq_catches_bad_values(cfg):
    pipeline.run(cfg)
    conn = connect(cfg["project"]["db_path"])
    conn.execute("UPDATE fact_visits SET visitors = -5 WHERE rowid = 1")
    conn.commit()
    assert dq.run_dq(conn, cfg, "test_run") == "ERROR"
    status = conn.execute("SELECT status FROM meta_dq_results WHERE run_id='test_run' AND rule_id='visitors_range'").fetchone()[0]
    assert status == "FAIL"
