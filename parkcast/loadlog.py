"""Журнал загрузок meta_load_log: одна запись на каждое обращение к источнику."""
from __future__ import annotations

import json
import logging
import sqlite3
import uuid
from datetime import datetime

from .db import now_iso

log = logging.getLogger(__name__)


def new_id(prefix: str) -> str:
    return f"{prefix}_{datetime.now().strftime('%Y%m%dT%H%M%S')}_{uuid.uuid4().hex[:6]}"


class LoadLog:
    """Контекстный менеджер загрузки.

    with LoadLog(conn, run_id, "weather_archive", params) as ll:
        ...  # ll.rows_read / ll.rows_written / ll.attempts / ll.request_url / ll.landing_path
        ll.skip("нет новых дат")  # если делать нечего

    Ошибка внутри блока фиксируется в журнале как FAILED и (по умолчанию) не роняет конвейер:
    это и есть устойчивость к недоступности источника.
    """

    def __init__(self, conn: sqlite3.Connection, run_id: str, source: str,
                 params: dict | None = None, step: str = "ingest", swallow: bool = True):
        self.conn, self.run_id, self.source, self.step = conn, run_id, source, step
        self.params = params or {}
        self.swallow = swallow
        self.load_id = new_id(source)
        self.rows_read = self.rows_written = self.attempts = 0
        self.request_url = self.landing_path = None
        self.status = "SUCCESS"
        self.message = None
        self.failed = False

    def skip(self, message: str) -> None:
        self.status, self.message = "SKIPPED", message

    def __enter__(self) -> "LoadLog":
        self.conn.execute(
            "INSERT INTO meta_load_log (load_id, run_id, source, step, params, started_at, status) "
            "VALUES (?, ?, ?, ?, ?, ?, 'RUNNING')",
            (self.load_id, self.run_id, self.source, self.step,
             json.dumps(self.params, ensure_ascii=False, default=str), now_iso()),
        )
        self.conn.commit()
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if exc is not None:
            self.conn.rollback()  # данные этой загрузки не должны попасть в БД частично
            self.status, self.message, self.failed = "FAILED", f"{exc_type.__name__}: {exc}", True
            log.error("[%s] загрузка %s не удалась: %s", self.source, self.load_id, self.message)
        self.conn.execute(
            "UPDATE meta_load_log SET finished_at=?, status=?, rows_read=?, rows_written=?, attempts=?, "
            "request_url=?, landing_path=?, error=? WHERE load_id=?",
            (now_iso(), self.status, self.rows_read, self.rows_written, self.attempts,
             self.request_url, self.landing_path, self.message, self.load_id),
        )
        self.conn.commit()
        if exc is None:
            log.info("[%s] %s: %s, прочитано %d, записано %d%s", self.source, self.load_id, self.status,
                     self.rows_read, self.rows_written, f" ({self.message})" if self.message else "")
        return self.swallow
