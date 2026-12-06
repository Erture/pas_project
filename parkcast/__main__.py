"""CLI: python -m parkcast <команда>."""
from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from .config import load_config


def setup_logging(cfg: dict) -> None:
    log_dir = Path(cfg["project"]["log_dir"])
    log_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=cfg["project"]["log_level"],
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        handlers=[logging.StreamHandler(sys.stdout),
                  logging.FileHandler(log_dir / "parkcast.log", encoding="utf-8")],
    )


def cmd_status(cfg: dict) -> None:
    from .db import connect, init_db
    conn = connect(cfg["project"]["db_path"])
    init_db(conn)
    print("Последние запуски:")
    for r in conn.execute("SELECT run_id, run_date, status, dq_status, message FROM meta_pipeline_runs "
                          "ORDER BY started_at DESC, rowid DESC LIMIT 5"):
        print(f"  {r['run_id']}  {r['run_date']}  {r['status']:<14} DQ={r['dq_status']}  {r['message'] or ''}")
    print("\nСтрок по слоям:")
    for t in ("raw_weather", "raw_visits", "stg_weather", "stg_visits", "stg_rejects", "dim_park",
              "fact_weather", "fact_visits", "mart_forecast"):
        print(f"  {t:<16} {conn.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0]}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="parkcast", description="ParkCast — прогноз посещаемости парков")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="полный цикл: загрузка → слои → DQ → витрины → прогноз")
    r.add_argument("--force-osm", action="store_true", help="обновить снимок OSM, даже если он свежий")
    r.add_argument("--full-refresh", action="store_true", help="заново разобрать весь raw в staging")
    r.add_argument("--offline", action="store_true", help="работать без интернета (генераторы источников)")
    sub.add_parser("status", help="последние запуски и объёмы слоёв")
    sub.add_parser("init-db", help="создать таблицы")
    args = ap.parse_args(argv)

    if getattr(args, "offline", False):
        import os
        os.environ["PARKCAST_SOURCE_MODE"] = "offline"
    cfg = load_config()
    setup_logging(cfg)

    if args.cmd == "run":
        from .pipeline import run
        status = run(cfg, force_osm=args.force_osm, full_refresh=args.full_refresh)
        return 0 if status in ("SUCCESS", "PARTIAL") else 1
    if args.cmd == "status":
        cmd_status(cfg)
    if args.cmd == "init-db":
        from .db import connect, init_db
        init_db(connect(cfg["project"]["db_path"]))
        print("ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
