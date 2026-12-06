"""Общее для страниц: подключение к БД и кэш (данные перечитываются раз в минуту)."""
from __future__ import annotations

import os
import sqlite3
from contextlib import closing

import streamlit as st

from dashboard import queries
from parkcast.config import load_config

CACHE_TTL = 60


@st.cache_resource
def cfg() -> dict:
    return load_config()


def _connect() -> sqlite3.Connection:
    c = sqlite3.connect(f"file:{cfg()['project']['db_path']}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    return c


@st.cache_data(ttl=CACHE_TTL, show_spinner=False)
def cached(name: str, *args):
    """queries.<name>(conn, *args) с кэшем на минуту — дашборд сам подхватывает обновлённые витрины."""
    with closing(_connect()) as c:
        return getattr(queries, name)(c, *args)


def require_data(*tables: str) -> None:
    if not os.path.exists(cfg()["project"]["db_path"]):
        st.warning("Хранилище ещё не создано. Запустите конвейер: `python -m parkcast run`")
        st.stop()
    with closing(_connect()) as c:
        missing = [t for t in tables if not queries.has_table(c, t)]
    if missing:
        st.warning(f"Нет таблиц {', '.join(missing)} — конвейер ещё не дошёл до витрин. "
                   "Запустите `python -m parkcast run` и проверьте операционный дашборд.")
        st.stop()
