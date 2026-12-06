"""Прогнозное ядро: базовая модель + Ridge + HistGradientBoosting, валидация rolling origin."""
from __future__ import annotations

import logging
from datetime import date

import numpy as np
import pandas as pd
from sklearn.compose import ColumnTransformer, TransformedTargetRegressor
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.linear_model import Ridge
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler

from .db import upsert

log = logging.getLogger(__name__)

NUM = ["t_mean", "t_max", "t_min", "precip_mm", "wind_max_kmh", "is_weekend", "is_holiday",
       "month_sin", "month_cos", "lag7", "roll28_lag7", "area_ha"]
CAT = ["dow", "park_id"]
BASELINE = "seasonal_naive"


def make_models() -> dict:
    """Предобработка внутри Pipeline: масштаб и one-hot учатся только на обучающей части фолда."""
    ridge = Pipeline([
        ("prep", ColumnTransformer([("num", StandardScaler(), NUM),
                                    ("cat", OneHotEncoder(handle_unknown="ignore"), CAT)])),
        ("model", Ridge(alpha=1.0)),
    ])
    hgb = Pipeline([
        ("prep", ColumnTransformer([("num", "passthrough", NUM),
                                    ("cat", OneHotEncoder(handle_unknown="ignore", sparse_output=False), CAT)])),
        ("model", HistGradientBoostingRegressor(max_iter=300, learning_rate=0.05, random_state=42)),
    ])
    # лог-преобразование цели: влияние погоды и дня недели мультипликативное
    return {
        "ridge": TransformedTargetRegressor(ridge, func=np.log1p, inverse_func=np.expm1),
        "hist_gb": TransformedTargetRegressor(hgb, func=np.log1p, inverse_func=np.expm1),
    }


def metrics(y_true, y_pred) -> dict:
    y_true, y_pred = np.asarray(y_true, float), np.asarray(y_pred, float)
    err = y_pred - y_true
    nz = y_true > 0
    return {"mae": float(np.mean(np.abs(err))),
            "mape": float(np.mean(np.abs(err[nz]) / y_true[nz]) * 100),
            "rmse": float(np.sqrt(np.mean(err ** 2))),
            "n_test": int(len(y_true))}


def split_frames(df: pd.DataFrame, horizon: int):
    """Обучающая выборка — дни с фактом и полными признаками; будущее — следующие horizon дней."""
    df = df.copy()
    df["date"] = pd.to_datetime(df["date"])
    ready = df[NUM].notna().all(axis=1)
    train = df[df["visitors"].notna() & ready]
    last_fact = df.loc[df["visitors"].notna(), "date"].max()
    future = df[(df["date"] > last_fact) & (df["date"] <= last_fact + pd.Timedelta(days=horizon)) & ready]
    return train, future, last_fact


def rolling_origin(train: pd.DataFrame, folds: int, test_days: int):
    """Скользящее окно по времени: фолд k тестирует 28 дней сразу после своей обучающей части."""
    dates = np.sort(train["date"].unique())
    for k in range(folds):
        end = len(dates) - (folds - 1 - k) * test_days
        test_dates = dates[end - test_days:end]
        tr = train[train["date"] < test_dates[0]]
        te = train[train["date"].isin(test_dates)]
        yield k + 1, tr, te


def train_and_forecast(conn, cfg: dict, run_id: str, mart: pd.DataFrame) -> dict:
    m = cfg["model"]
    run_date = cfg["project"]["today"].isoformat()
    train, future, last_fact = split_frames(mart, m["horizon_days"])
    if train["date"].nunique() < (m["cv_folds"] + 2) * m["test_days"]:
        log.warning("мало истории для обучения (%d дней) — прогноз пропущен", train["date"].nunique())
        return {}

    # ---------- валидация ----------
    rows = []
    for fold, tr, te in rolling_origin(train, m["cv_folds"], m["test_days"]):
        rng = (te["date"].min().date().isoformat(), te["date"].max().date().isoformat())
        rows.append({"model": BASELINE, "fold": str(fold), "test_from": rng[0], "test_to": rng[1],
                     **metrics(te["visitors"], te["lag7"])})
        for name, model in make_models().items():
            model.fit(tr[NUM + CAT], tr["visitors"])
            rows.append({"model": name, "fold": str(fold), "test_from": rng[0], "test_to": rng[1],
                         **metrics(te["visitors"], model.predict(te[NUM + CAT]))})
    cv = pd.DataFrame(rows)
    summary = cv.groupby("model")[["mae", "mape", "rmse", "n_test"]].mean().reset_index()
    best = summary.sort_values("mae").iloc[0]["model"]
    base_mae = float(summary.loc[summary["model"] == BASELINE, "mae"].iloc[0])
    best_mae = float(summary.loc[summary["model"] == best, "mae"].iloc[0])
    gain = 1 - best_mae / base_mae
    log.info("валидация (MAE): %s; лучшая — %s, выигрыш у базовой %.1f%%",
             dict(zip(summary["model"], summary["mae"].round(1))), best, gain * 100)
    if gain < m["min_improvement_vs_baseline"]:
        log.warning("лучшая модель обгоняет базовую меньше чем на %.0f%%", m["min_improvement_vs_baseline"] * 100)

    metric_rows = [{"run_id": run_id, "run_date": run_date, **r} for r in cv.to_dict("records")]
    metric_rows += [{"run_id": run_id, "run_date": run_date, "model": r["model"], "fold": "mean",
                     "test_from": cv["test_from"].min(), "test_to": cv["test_to"].max(),
                     "mae": r["mae"], "mape": r["mape"], "rmse": r["rmse"], "n_test": int(r["n_test"])}
                    for r in summary.to_dict("records")]
    upsert(conn, "mart_model_metrics", metric_rows, ["run_date", "model", "fold"])

    # ---------- прогноз: модели переобучаются на всей истории ----------
    preds = {BASELINE: future["lag7"].to_numpy()}
    for name, model in make_models().items():
        model.fit(train[NUM + CAT], train["visitors"])
        preds[name] = model.predict(future[NUM + CAT])
    fc_rows = []
    for name, y in preds.items():
        for (_, r), yp in zip(future.iterrows(), y):
            fc_rows.append({"run_id": run_id, "run_date": run_date, "model": name, "park_id": r["park_id"],
                            "date": r["date"].date().isoformat(), "horizon": int((r["date"] - last_fact).days),
                            "y_pred": round(float(max(yp, 0)), 1), "is_best": int(name == best)})
    # перезапуск в тот же день заменяет прогноз этого дня целиком
    conn.execute("DELETE FROM mart_forecast WHERE run_date = ?", (run_date,))
    upsert(conn, "mart_forecast", fc_rows, ["run_date", "model", "park_id", "date"])
    conn.commit()
    log.info("прогноз: %d строк на %s … %s", len(fc_rows),
             future["date"].min().date() if len(future) else "—", future["date"].max().date() if len(future) else "—")
    return {"best": best, "gain": gain, "summary": summary}
