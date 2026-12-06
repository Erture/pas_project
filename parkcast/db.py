"""Работа с SQLite: подключение, инициализация схемы, идемпотентный upsert."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Sequence

from .config import ROOT


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def connect(db_path: str) -> sqlite3.Connection:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript((ROOT / "sql" / "ddl.sql").read_text(encoding="utf-8"))
    conn.commit()


def upsert(
    conn: sqlite3.Connection,
    table: str,
    rows: Iterable[dict],
    key_cols: Sequence[str],
    update_cols: Sequence[str] | None = None,
    extra_where: str | None = None,
) -> int:
    """INSERT ... ON CONFLICT DO UPDATE, но только если значения реально изменились.

    Возвращает число вставленных или изменённых строк — поэтому повторный запуск
    на тех же данных честно показывает 0 (идемпотентность видна в журнале).
    extra_where — дополнительное условие обновления (например, приоритет источника).
    """
    rows = list(rows)
    if not rows:
        return 0
    cols = list(rows[0].keys())
    update_cols = [c for c in (update_cols or cols) if c not in key_cols]
    placeholders = ", ".join("?" for _ in cols)
    changed = " OR ".join(f"{table}.{c} IS NOT excluded.{c}" for c in update_cols)
    where = f"({changed})" if changed else "0"
    if extra_where:
        where = f"{where} AND ({extra_where})"
    set_clause = ", ".join(f"{c} = excluded.{c}" for c in update_cols)
    sql = (
        f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({placeholders}) "
        f"ON CONFLICT({', '.join(key_cols)}) "
        + (f"DO UPDATE SET {set_clause} WHERE {where}" if update_cols else "DO NOTHING")
    )
    before = conn.total_changes
    conn.executemany(sql, [tuple(r[c] for c in cols) for r in rows])
    return conn.total_changes - before


def scalar(conn: sqlite3.Connection, sql: str, params: Sequence = ()):
    row = conn.execute(sql, params).fetchone()
    return row[0] if row else None
