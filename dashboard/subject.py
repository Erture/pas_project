"""Предметный дашборд — для отдела планирования парков."""
import numpy as np
import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from dashboard import queries as Q
from dashboard.common import cached, cfg, require_data

require_data("mart_park_day", "mart_forecast", "mart_model_metrics")

hist = cached("history")
fc_all = cached("latest_forecast")
metrics = cached("model_metrics")
if fc_all.empty:
    st.info("Прогноза пока нет: недостаточно истории или витрины заблокированы проверками качества.")
    st.stop()

MODEL_NAMES = {"hist_gb": "Градиентный бустинг", "ridge": "Ridge-регрессия", "seasonal_naive": "Базовая (неделя назад)"}
best_model = fc_all.loc[fc_all["is_best"] == 1, "model"].iloc[0]
run_date = pd.Timestamp(fc_all["run_date"].iloc[0])

# ---------------- фильтры ----------------
with st.sidebar:
    st.header("Фильтры")
    all_parks = sorted(hist["park_name"].unique())
    parks = st.multiselect("Парки", all_parks, default=all_parks)
    models = list(MODEL_NAMES)
    model = st.selectbox("Модель прогноза", models, index=models.index(best_model),
                         format_func=lambda m: MODEL_NAMES[m] + (" — лучшая" if m == best_model else ""))
    hist_days = st.slider("Показать факт за последние, дней", 14, 180, 28, step=7)
    st.caption(f"Прогноз от {run_date:%d.%m.%Y}. Данные обновляются после каждого запуска конвейера.")
if not parks:
    st.warning("Выберите хотя бы один парк.")
    st.stop()

fc = fc_all[(fc_all["model"] == model) & fc_all["park_name"].isin(parks)]
h = hist[hist["park_name"].isin(parks)]
thr = Q.peak_thresholds(hist, cfg()["model"]["peak_quantile"])

st.title("Сколько людей придёт в парки на этой неделе")

# ---------------- KPI ----------------
by_day = fc.groupby("date")["y_pred"].sum()
last7 = h.dropna(subset=["visitors"])
last7 = last7[last7["date"] > last7["date"].max() - pd.Timedelta(days=7)]["visitors"].sum()
grid, peak_mask = Q.forecast_grid(fc, hist, thr)
summ = metrics[metrics["fold"] == "mean"].set_index("model")
mae, base_mae = summ.loc[model, "mae"], summ.loc["seasonal_naive", "mae"]

c1, c2, c3, c4 = st.columns(4)
c1.metric("Ожидается за 7 дней", f"{by_day.sum():,.0f}".replace(",", " "),
          f"{(by_day.sum() / last7 - 1) * 100:+.0f}% к прошлой неделе" if last7 else None,
          help="Сумма прогноза по выбранным паркам")
c2.metric("Пиковых дней", int(peak_mask.values.sum()),
          help=f"Парк × день, где прогноз выше {int(cfg()['model']['peak_quantile'] * 100)}-го перцентиля "
               "посещаемости этого парка за последние 8 недель")
top = by_day.idxmax()
c3.metric("Самый загруженный день", f"{Q.DOW[top.weekday()]} {top:%d.%m}",
          f"{by_day.max():,.0f} чел.".replace(",", " "), delta_color="off")
c4.metric("Средняя ошибка прогноза", f"±{mae:,.0f} чел./день".replace(",", " "),
          f"{(1 - mae / base_mae) * 100:.0f}% точнее базовой" if model != "seasonal_naive" else "базовая модель",
          delta_color="normal" if mae < base_mae else "off",
          help="MAE на скользящей проверке по времени, по одному парку за день")

# ---------------- 1. факт + прогноз ----------------
st.subheader("Прогноз на 7 дней и факт последних недель")
mode = st.radio("Показать", ["Сумма по выбранным паркам", "По паркам"], horizontal=True, label_visibility="collapsed")
hh = h[h["date"] > h["date"].max() - pd.Timedelta(days=hist_days)]
hh = hh[hh["date"] <= fc["date"].min() - pd.Timedelta(days=1)]
fig = go.Figure()
if mode.startswith("Сумма"):
    fact = hh.groupby("date")["visitors"].sum(min_count=1)
    fig.add_scatter(x=fact.index, y=fact.values, name="Факт", mode="lines", line=dict(color="#475569", width=2))
    fig.add_scatter(x=by_day.index, y=by_day.values, name="Прогноз", mode="lines+markers",
                    line=dict(color="#2563eb", width=2.5, dash="dash"))
else:
    palette = ["#2563eb", "#16a34a", "#dc2626", "#9333ea", "#ea580c", "#0891b2", "#ca8a04", "#db2777", "#4b5563", "#65a30d"]
    for i, p in enumerate(parks):
        col = palette[i % len(palette)]
        f = hh[hh["park_name"] == p]
        fig.add_scatter(x=f["date"], y=f["visitors"], name=p, mode="lines", line=dict(color=col, width=1.5),
                        legendgroup=p)
        g = fc[fc["park_name"] == p]
        fig.add_scatter(x=g["date"], y=g["y_pred"], name=p, mode="lines", showlegend=False, legendgroup=p,
                        line=dict(color=col, width=2, dash="dash"))
fig.add_vline(x=fc["date"].min(), line_dash="dot", line_color="#94a3b8")
fig.add_annotation(x=fc["date"].min(), y=1, yref="paper", text="сегодня", showarrow=False, xanchor="left")
fig.update_layout(height=380, margin=dict(l=10, r=10, t=10, b=10), hovermode="x unified",
                  yaxis_title="посетителей в день", legend=dict(orientation="h", y=-0.15))
st.plotly_chart(fig, use_container_width=True)

# ---------------- 2. где и когда нужен персонал ----------------
st.subheader("Где и когда нужен усиленный персонал")
st.caption("Выделены пиковые дни: прогноз выше 90-го перцентиля посещаемости парка за последние 8 недель. "
           "В заголовке столбца — средняя по городу температура и осадки по прогнозу.")
styled = grid.style.format(lambda v: f"{v:,.0f}".replace(",", " ") if pd.notna(v) else "—").apply(
    lambda _: pd.DataFrame(np.where(peak_mask, "background-color: #fde68a; font-weight: 600", ""),
                           index=grid.index, columns=grid.columns), axis=None)
st.dataframe(styled, use_container_width=True)

# ---------------- 3. погода ----------------
left, right = st.columns([3, 2])
with left:
    st.subheader("Как погода меняет посещаемость")
    eff = Q.weather_effect(h)
    fig2 = go.Figure()
    for name, color in (("сухо", "#f59e0b"), ("с осадками (≥1 мм)", "#3b82f6")):
        e = eff[eff["осадки"] == name]
        fig2.add_bar(x=e["temp_bin"].astype(str), y=e["index"], name=name, marker_color=color,
                     customdata=e["days"], hovertemplate="%{x}: %{y:.0f}<br>дней: %{customdata}<extra>" + name + "</extra>")
    fig2.add_hline(y=100, line_dash="dot", line_color="#64748b", annotation_text="обычный день",
                   annotation_position="top left")
    fig2.update_layout(barmode="group", height=340, margin=dict(l=10, r=10, t=10, b=10),
                       yaxis_title="индекс посещаемости (100 = обычно)", legend=dict(orientation="h", y=-0.2))
    st.plotly_chart(fig2, use_container_width=True)
    st.caption("Индекс = посещаемость дня / среднее парка для того же дня недели × 100. Вся история выбранных парков.")

# ---------------- 4. доверие к прогнозу ----------------
with right:
    st.subheader("Насколько можно доверять прогнозу")
    t = summ[["mae", "mape", "rmse"]].copy()
    t.index = [MODEL_NAMES.get(m, m) + (" ★" if m == best_model else "") for m in t.index]
    t.columns = ["MAE, чел./день", "MAPE, %", "RMSE"]
    st.dataframe(t.sort_values("MAE, чел./день").style.format("{:,.1f}"), use_container_width=True)
    folds = metrics[metrics["fold"] != "mean"]
    st.caption(f"Проверка по времени: {folds['fold'].nunique()} периода по "
               f"{cfg()['model']['test_days']} дней ({folds['test_from'].min()} — {folds['test_to'].max()}), "
               "модель каждый раз обучается только на прошлом. ★ — модель, которая идёт в прогноз. "
               "При обучении используется фактическая погода, в прогнозе — прогноз погоды, "
               "поэтому реальная ошибка будет немного выше.")
