"""Источник 1 — OpenStreetMap (Overpass API). Пакетная выгрузка: JSON → снимок CSV → raw."""
from __future__ import annotations

import csv
import json
import logging
from datetime import datetime, timedelta
from pathlib import Path

from .. import offline
from ..db import now_iso, scalar
from ..http import HttpClient, SourceUnavailable
from ..loadlog import LoadLog

log = logging.getLogger(__name__)

# Только way/relation с названием; «out tags bb» — теги и габариты, без тяжёлой геометрии
QUERY = """[out:json][timeout:120];
(
  way["leisure"="park"]["name"]({south},{west},{north},{east});
  relation["leisure"="park"]["name"]({south},{west},{north},{east});
);
out tags bb;"""


def _fetch(cfg: dict, http: HttpClient | None) -> tuple[dict, int, str]:
    if cfg["project"]["source_mode"] == "offline":
        return offline.overpass_response(), 1, "offline://overpass"
    query = QUERY.format(**cfg["osm"]["bbox"])
    errors = []
    for endpoint in cfg["osm"]["endpoints"]:  # основное зеркало, затем запасные
        try:
            data, attempts, _ = http.post_json(endpoint, data={"data": query})
            return data, attempts, endpoint
        except SourceUnavailable as e:
            errors.append(str(e))
            log.warning("Overpass %s недоступен, пробую следующее зеркало", endpoint)
    raise SourceUnavailable("; ".join(errors))


def ingest_osm(conn, cfg: dict, run_id: str, http: HttpClient | None, force: bool = False) -> None:
    today = cfg["project"]["today"]
    with LoadLog(conn, run_id, "osm", {"area": cfg["osm"]["area_name"], "bbox": cfg["osm"]["bbox"]}) as ll:
        last = scalar(conn, "SELECT MAX(snapshot_date) FROM stg_parks")
        if last and not force:
            last_d = datetime.fromisoformat(last).date()
            if timedelta(0) <= (today - last_d) < timedelta(days=cfg["osm"]["refresh_days"]):
                ll.skip(f"снимок от {last_d} ещё свежий (обновление раз в {cfg['osm']['refresh_days']} дн.)")
                return

        data, ll.attempts, ll.request_url = _fetch(cfg, http)
        elements = data.get("elements")
        if elements is None:
            raise ValueError("в ответе Overpass нет поля elements — изменилась схема источника?")
        ll.rows_read = len(elements)

        out_dir = Path(cfg["project"]["landing_dir"]) / "osm"
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / f"{ll.load_id}.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        csv_path = out_dir / f"{ll.load_id}.csv"
        with csv_path.open("w", newline="", encoding="utf-8") as f:  # снимок в CSV — пакетный формат
            w = csv.writer(f)
            w.writerow(["osm_type", "osm_id", "name", "minlat", "minlon", "maxlat", "maxlon", "tags_json"])
            for el in elements:
                b = el.get("bounds", {})
                w.writerow([el.get("type"), el.get("id"), el.get("tags", {}).get("name"),
                            b.get("minlat"), b.get("minlon"), b.get("maxlat"), b.get("maxlon"),
                            json.dumps(el.get("tags", {}), ensure_ascii=False)])
        ll.landing_path = str(csv_path)

        ts = now_iso()
        before = conn.total_changes
        conn.executemany(
            "INSERT OR IGNORE INTO raw_osm_parks (load_id, osm_type, osm_id, payload, loaded_at) VALUES (?,?,?,?,?)",
            [(ll.load_id, el["type"], el["id"], json.dumps(el, ensure_ascii=False), ts) for el in elements],
        )
        ll.rows_written = conn.total_changes - before
        conn.commit()
