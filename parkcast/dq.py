"""Контроль качества данных: декларативные правила из config/dq_rules.yaml."""
from __future__ import annotations

import logging
from datetime import date, timedelta

import yaml

from .config import archive_end
from .db import now_iso, scalar

log = logging.getLogger(__name__)
_RANK = {"OK": 0, "WARN": 1, "ERROR": 2}


def _subst(value, cfg):
    if not isinstance(value, str):
        return value
    today = cfg["project"]["today"]
    return value.format(history_start=cfg["project"]["history_start"].isoformat(),
                        today=today.isoformat(), yesterday=(today - timedelta(days=1)).isoformat(),
                        archive_end=archive_end(cfg).isoformat())


def _check(conn, rule: dict, cfg: dict) -> tuple[int, int, str]:
    """Возвращает (нарушений, всего проверено, пояснение)."""
    t, typ = rule["table"], rule["type"]
    total = scalar(conn, f"SELECT COUNT(*) FROM {t}") or 0
    col = rule.get("column")
    if typ == "not_null":
        return scalar(conn, f"SELECT COUNT(*) FROM {t} WHERE {col} IS NULL"), total, ""
    if typ == "unique":
        cols = ", ".join(rule["columns"])
        where = f"WHERE {rule['where']}" if rule.get("where") else ""
        bad = scalar(conn, f"SELECT COALESCE(SUM(n - 1), 0) FROM (SELECT COUNT(*) n FROM {t} {where} "
                           f"GROUP BY {cols} HAVING n > 1)")
        return bad, total, ""
    if typ == "accepted_values":
        bad = scalar(conn, f"SELECT COUNT(*) FROM {t} WHERE {col} IS NOT NULL AND {col} NOT IN "
                           f"(SELECT {rule['ref_column']} FROM {rule['ref_table']})")
        return bad, total, ""
    if typ == "in_list":
        vals = ", ".join(f"'{v}'" for v in rule["values"])
        return scalar(conn, f"SELECT COUNT(*) FROM {t} WHERE {col} NOT IN ({vals}) OR {col} IS NULL"), total, ""
    if typ == "column_type":
        return scalar(conn, f"SELECT COUNT(*) FROM {t} WHERE typeof({col}) <> ?", (rule["expected"],)), total, ""
    if typ == "iso_date":
        return scalar(conn, f"SELECT COUNT(*) FROM {t} WHERE date({col}) IS NULL OR date({col}) <> {col}"), total, ""
    if typ == "range":
        return scalar(conn, f"SELECT COUNT(*) FROM {t} WHERE {col} < ? OR {col} > ?",
                      (rule["min"], rule["max"])), total, ""
    if typ == "referential":
        bad = scalar(conn, f"SELECT COUNT(*) FROM {t} x WHERE NOT EXISTS (SELECT 1 FROM {rule['ref_table']} r "
                           f"WHERE r.{rule['ref_column']} = x.{col})")
        return bad, total, ""
    if typ == "freshness":
        last = scalar(conn, f"SELECT MAX({col}) FROM {t}")
        if last is None:
            return 1, 0, "таблица пуста"
        lag = (cfg["project"]["today"] - date.fromisoformat(last[:10])).days
        return int(lag > rule["max_lag_days"]), 1, f"последняя дата {last[:10]}, отставание {lag} дн."
    if typ == "calendar_completeness":
        d_from, d_to = _subst(rule["date_from"], cfg), _subst(rule["date_to"], cfg)
        expected = scalar(conn, "SELECT COUNT(*) FROM dim_park p CROSS JOIN dim_date d "
                                "WHERE p.is_current = 1 AND d.date BETWEEN ? AND ?", (d_from, d_to)) or 0
        present = scalar(conn, f"SELECT COUNT(*) FROM {t} x JOIN dim_park p ON p.park_id = x.park_id "
                               f"AND p.is_current = 1 WHERE x.date BETWEEN ? AND ?", (d_from, d_to)) or 0
        missing = expected - present
        share = missing / expected if expected else 0
        allowed = rule.get("max_missing_share", 0)
        return (missing if share > allowed else 0), expected, f"пропущено {missing} из {expected} ({share:.2%})"
    raise ValueError(f"неизвестный тип проверки {typ}")


def run_dq(conn, cfg: dict, run_id: str) -> str:
    """Выполняет все правила, пишет meta_dq_results. Возвращает OK / WARN / ERROR."""
    rules = yaml.safe_load(open(cfg["dq"]["rules_file"], encoding="utf-8"))["rules"]
    worst = "OK"
    for rule in rules:
        try:
            bad, total, details = _check(conn, rule, cfg)
            status = "PASS" if bad == 0 else "FAIL"
        except Exception as e:  # сломанное правило тоже видно в отчёте
            bad, total, details, status = None, None, f"{type(e).__name__}: {e}", "ERROR"
        conn.execute("INSERT OR REPLACE INTO meta_dq_results VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                     (run_id, rule["id"], rule["type"], rule["table"], rule["severity"],
                      rule.get("description"), bad, total, status, details, now_iso()))
        if status != "PASS":
            level = "ERROR" if rule["severity"] == "error" else "WARN"
            log.warning("DQ %s [%s]: %s (%s нарушений) %s", rule["id"], rule["severity"], status, bad, details)
            worst = max(worst, level, key=_RANK.get)
    conn.commit()
    log.info("DQ: итог %s", worst)
    return worst
