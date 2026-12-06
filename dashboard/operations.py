"""Операционный дашборд — для инженера данных: свежесть, загрузки, качество, происхождение, история."""
import sqlite3
from contextlib import closing

import pandas as pd
import plotly.express as px
import streamlit as st

from dashboard import queries as Q
from dashboard.common import cached, cfg, require_data
from parkcast import lineage as L

require_data("meta_load_log", "meta_pipeline_runs")

runs = cached("runs")
if runs.empty:
    st.info("Запусков ещё не было.")
    st.stop()
last = runs.iloc[0]
STATUS_ICON = {"SUCCESS": "🟢", "PARTIAL": "🟡", "BLOCKED_BY_DQ": "🔴", "FAILED": "🔴", "RUNNING": "⚪"}

st.title("Состояние конвейера данных")
st.markdown(f"Последний запуск **{last['run_id']}** за {last['run_date']}: "
            f"{STATUS_ICON.get(last['status'], '')} **{last['status']}**, проверки качества — **{last['dq_status']}**"
            + (f". {last['message']}" if last["message"] else ""))

# ---------------- 1. свежесть ----------------
st.subheader("Свежие ли данные?")
fr = cached("freshness", last["run_date"])
norm = {"osm": 7, "weather_archive": cfg()["weather"]["archive_lag_days"] + 1, "weather_forecast": -3, "visits": 2}
cols = st.columns(len(fr))
for col, (_, r) in zip(cols, fr.iterrows()):
    ok = r["lag_days"] is not None and r["lag_days"] <= norm[r["source"]]
    value = "нет данных" if r["data_until"] is None else f"до {pd.Timestamp(r['data_until']):%d.%m}"
    col.metric(r["title"], value, "в норме" if ok else "отстаёт", delta_color="normal" if ok else "inverse",
               help=f"Последняя успешная загрузка: {r['last_success'] or '—'}; последняя ошибка: {r['last_failure'] or '—'}")

# ---------------- 2. журнал загрузок ----------------
st.subheader("Успешны ли загрузки?")
log = cached("load_log")
c1, c2, c3 = st.columns([2, 2, 1])
sources = c1.multiselect("Источник", sorted(log["source"].unique()), default=sorted(log["source"].unique()))
statuses = c2.multiselect("Статус", ["SUCCESS", "SKIPPED", "FAILED", "RUNNING"], default=["SUCCESS", "SKIPPED", "FAILED"])
n_runs = c3.number_input("Запусков", 1, 50, 10)
recent = runs["run_id"].head(int(n_runs))
lf = log[log["source"].isin(sources) & log["status"].isin(statuses) & log["run_id"].isin(recent)]

agg = lf.groupby(["run_id", "status"]).size().reset_index(name="загрузок")
agg = agg.merge(runs[["run_id", "run_date", "started_at"]], on="run_id").sort_values("started_at")
agg["запуск"] = agg["run_date"] + " · " + agg["run_id"].str[-6:]
fig = px.bar(agg, x="запуск", y="загрузок", color="status",
             color_discrete_map={"SUCCESS": "#16a34a", "SKIPPED": "#94a3b8", "FAILED": "#dc2626", "RUNNING": "#f59e0b"})
fig.update_layout(height=260, margin=dict(l=10, r=10, t=10, b=10), xaxis_title=None, legend_title=None)
st.plotly_chart(fig, use_container_width=True)
st.caption("SKIPPED — новых данных нет (инкрементальная загрузка), FAILED — источник недоступен, "
           "конвейер продолжил работу на накопленных данных.")
show = lf[["started_at", "source", "status", "rows_read", "rows_written", "attempts", "error", "load_id", "landing_path"]]
st.dataframe(show, use_container_width=True, hide_index=True, height=260)

# ---------------- 3. качество ----------------
st.subheader("Есть ли проблемы с качеством?")
dq = cached("dq_results")
left, right = st.columns([3, 2])
with left:
    passed, failed = int((dq["status"] == "PASS").sum()), int((dq["status"] != "PASS").sum())
    st.markdown(f"Последний запуск: **{passed}** проверок пройдено, **{failed}** не пройдено.")
    st.dataframe(
        dq.style.apply(lambda r: ["background-color: #fecaca" if r["status"] != "PASS" and r["severity"] == "error"
                                  else "background-color: #fef3c7" if r["status"] != "PASS" else ""] * len(r), axis=1),
        use_container_width=True, hide_index=True, height=320)
with right:
    rej = cached("rejects")
    st.markdown(f"**Карантин stg_rejects:** {int(rej['rows'].sum()) if not rej.empty else 0} строк")
    if not rej.empty:
        fig = px.bar(rej, x="rows", y="reason", color="source", orientation="h")
        fig.update_layout(height=260, margin=dict(l=10, r=10, t=10, b=10), yaxis_title=None, xaxis_title="строк",
                          legend_title=None)
        st.plotly_chart(fig, use_container_width=True)
    st.caption("Строки с ошибками не попадают в core. Ошибка уровня error в проверках блокирует пересчёт витрин.")

# ---------------- 4. происхождение ----------------
st.subheader("Откуда взялся показатель?")
lin = cached("lineage")
titles = lin.drop_duplicates("metric").set_index("metric")["title"].to_dict()
metric = st.selectbox("Показатель", list(titles), format_func=titles.get)
steps = lin[lin["metric"] == metric]
g, t = st.columns([2, 3])
g.graphviz_chart(Q.lineage_dot(steps), use_container_width=True)
t.dataframe(steps[["step_no", "layer", "object", "detail"]], hide_index=True, use_container_width=True)

if metric == "forecast_visitors":
    st.markdown("**Трассировка конкретного значения прогноза**")
    fc = cached("latest_forecast")
    best = fc[fc["is_best"] == 1]
    if not best.empty:
        a, b = st.columns(2)
        park = a.selectbox("Парк", sorted(best["park_name"].unique()))
        day = b.selectbox("Дата", sorted(best["date"].dt.date.unique()))
        pid = best.loc[best["park_name"] == park, "park_id"].iloc[0]
        with closing(sqlite3.connect(f"file:{cfg()['project']['db_path']}?mode=ro", uri=True)) as c:
            c.row_factory = sqlite3.Row
            trace = L.trace_forecast(c, pid, day.isoformat())
        st.dataframe(pd.DataFrame(trace), hide_index=True, use_container_width=True)

# ---------------- 5. история справочника ----------------
st.subheader("Как менялся справочник парков?")
ph = cached("park_history")
changed = ph[ph["versions"] > 1]["park_id"].nunique()
st.caption(f"dim_park ведётся как SCD тип 2: при изменении названия, координат, площади или тегов в OpenStreetMap "
           f"старая версия закрывается датой valid_to. Парков с историей изменений: {changed}.")
st.dataframe(ph.drop(columns=["attr_hash"]), hide_index=True, use_container_width=True, height=300)
