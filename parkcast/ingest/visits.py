"""Источник 3 — CSV-файлы счётчиков. Загружаются только новые или изменившиеся файлы."""
from __future__ import annotations

import csv
import hashlib
import logging
import shutil
from pathlib import Path

from ..db import now_iso
from ..loadlog import LoadLog

log = logging.getLogger(__name__)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def ingest_visits(conn, cfg: dict, run_id: str) -> None:
    incoming = Path(cfg["visits"]["incoming_dir"])
    files = sorted(incoming.glob("visits_*.csv")) if incoming.exists() else []
    known = {r["file_name"]: r["sha256"] for r in conn.execute("SELECT file_name, sha256 FROM meta_file_registry")}
    new = [(f, _sha256(f)) for f in files]
    new = [(f, h) for f, h in new if known.get(f.name) != h]

    with LoadLog(conn, run_id, "visits", {"incoming_dir": str(incoming), "new_files": len(new)}) as ll:
        if not new:
            ll.skip("новых файлов нет")
            return
        dest = Path(cfg["project"]["landing_dir"]) / "visits" / ll.load_id
        dest.mkdir(parents=True, exist_ok=True)
        ts, raw_rows = now_iso(), []
        for f, h in new:
            shutil.copy2(f, dest / f.name)  # landing: файл в неизменном виде
            with f.open(encoding="utf-8", newline="") as fh:
                reader = csv.DictReader(fh)
                missing = {"park_id", "date", "visitors"} - set(reader.fieldnames or [])
                if missing:
                    raise ValueError(f"{f.name}: нет обязательных колонок {missing}")
                for i, row in enumerate(reader, start=1):
                    raw_rows.append((ll.load_id, f.name, i, row.get("park_id"), row.get("date"),
                                     row.get("visitors"), ts))
        before = conn.total_changes
        conn.executemany("INSERT OR IGNORE INTO raw_visits VALUES (?,?,?,?,?,?,?)", raw_rows)
        ll.rows_read, ll.rows_written = len(raw_rows), conn.total_changes - before
        conn.executemany(
            "INSERT INTO meta_file_registry VALUES (?,?,?,?) ON CONFLICT(file_name) DO UPDATE SET "
            "sha256=excluded.sha256, load_id=excluded.load_id, registered_at=excluded.registered_at",
            [(f.name, h, ll.load_id, ts) for f, h in new])
        ll.landing_path, ll.request_url = str(dest), f"file://{incoming}"
        conn.commit()
