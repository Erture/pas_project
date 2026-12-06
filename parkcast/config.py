"""Загрузка конфигурации: config/config.yaml + .env + переменные окружения."""
from __future__ import annotations

import os
from datetime import date, timedelta
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent


def _load_dotenv(path: Path) -> None:
    """Минимальный разбор .env без внешних зависимостей. Окружение имеет приоритет."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip("'\""))


def _abs(path: str) -> str:
    p = Path(path)
    return str(p if p.is_absolute() else ROOT / p)


def load_config(path: str | None = None) -> dict:
    _load_dotenv(ROOT / ".env")
    cfg_path = Path(path or os.environ.get("PARKCAST_CONFIG", ROOT / "config" / "config.yaml"))
    cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))

    p = cfg["project"]
    p["db_path"] = _abs(os.environ.get("PARKCAST_DB_PATH", p["db_path"]))
    p["landing_dir"] = _abs(os.environ.get("PARKCAST_LANDING_DIR", p["landing_dir"]))
    p["log_dir"] = _abs(p.get("log_dir", "logs"))
    p["source_mode"] = os.environ.get("PARKCAST_SOURCE_MODE", p["source_mode"]).lower()
    p["log_level"] = os.environ.get("PARKCAST_LOG_LEVEL", p.get("log_level", "INFO"))
    if p["source_mode"] not in ("online", "offline"):
        raise ValueError("source_mode должен быть online или offline")

    today = os.environ.get("PARKCAST_TODAY")
    p["today"] = date.fromisoformat(today) if today else date.today()
    p["history_start"] = date.fromisoformat(str(p["history_start"]))

    cfg["visits"]["incoming_dir"] = _abs(
        os.environ.get("PARKCAST_INCOMING_DIR", cfg["visits"]["incoming_dir"])
    )
    cfg["dq"]["rules_file"] = _abs(cfg["dq"]["rules_file"])
    cfg["lineage"]["file"] = _abs(cfg["lineage"]["file"])
    return cfg


def archive_end(cfg: dict) -> date:
    """Последняя дата, которую берём из архива погоды."""
    return cfg["project"]["today"] - timedelta(days=cfg["weather"]["archive_lag_days"])
