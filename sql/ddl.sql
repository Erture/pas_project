-- ParkCast: схема хранилища (SQLite). Префикс таблицы = слой.
-- Скрипт идемпотентен: можно выполнять при каждом запуске.

-- ============ META: журнал, качество, происхождение ============
CREATE TABLE IF NOT EXISTS meta_pipeline_runs (
    run_id       TEXT PRIMARY KEY,
    started_at   TEXT NOT NULL,
    finished_at  TEXT,
    status       TEXT,            -- RUNNING / SUCCESS / PARTIAL / FAILED / BLOCKED_BY_DQ
    source_mode  TEXT,
    run_date     TEXT,            -- «сегодня» с точки зрения конвейера
    dq_status    TEXT,
    message      TEXT
);

CREATE TABLE IF NOT EXISTS meta_load_log (
    load_id      TEXT PRIMARY KEY,
    run_id       TEXT NOT NULL,
    source       TEXT NOT NULL,   -- osm / weather_archive / weather_forecast / visits
    step         TEXT NOT NULL,   -- ingest
    params       TEXT,            -- JSON с параметрами запроса
    request_url  TEXT,
    started_at   TEXT NOT NULL,
    finished_at  TEXT,
    status       TEXT NOT NULL,   -- RUNNING / SUCCESS / SKIPPED / FAILED
    rows_read    INTEGER DEFAULT 0,
    rows_written INTEGER DEFAULT 0,
    attempts     INTEGER DEFAULT 0,
    landing_path TEXT,
    error        TEXT,
    processed    INTEGER DEFAULT 0  -- 1 = уже разобрано в staging
);

CREATE TABLE IF NOT EXISTS meta_file_registry (
    file_name     TEXT PRIMARY KEY,
    sha256        TEXT NOT NULL,
    load_id       TEXT NOT NULL,
    registered_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS meta_dq_results (
    run_id      TEXT NOT NULL,
    rule_id     TEXT NOT NULL,
    check_type  TEXT,
    table_name  TEXT,
    severity    TEXT,
    description TEXT,
    failed_rows INTEGER,
    total_rows  INTEGER,
    status      TEXT,             -- PASS / FAIL / ERROR
    details     TEXT,
    checked_at  TEXT,
    PRIMARY KEY (run_id, rule_id)
);

CREATE TABLE IF NOT EXISTS meta_lineage (
    metric   TEXT NOT NULL,
    title    TEXT,
    step_no  INTEGER NOT NULL,
    layer    TEXT,
    object   TEXT,
    detail   TEXT,
    PRIMARY KEY (metric, step_no)
);

-- ============ RAW: как пришло из источника ============
CREATE TABLE IF NOT EXISTS raw_osm_parks (
    load_id   TEXT NOT NULL,
    osm_type  TEXT NOT NULL,
    osm_id    INTEGER NOT NULL,
    payload   TEXT NOT NULL,      -- элемент Overpass целиком (JSON)
    loaded_at TEXT NOT NULL,
    PRIMARY KEY (load_id, osm_type, osm_id)
);

CREATE TABLE IF NOT EXISTS raw_weather (
    load_id     TEXT NOT NULL,
    park_id     TEXT NOT NULL,
    endpoint    TEXT NOT NULL,    -- archive / forecast
    request_url TEXT,
    payload     TEXT NOT NULL,    -- ответ Open-Meteo целиком (JSON)
    loaded_at   TEXT NOT NULL,
    PRIMARY KEY (load_id, park_id)
);

CREATE TABLE IF NOT EXISTS raw_visits (
    load_id   TEXT NOT NULL,
    file_name TEXT NOT NULL,
    row_num   INTEGER NOT NULL,
    park_id   TEXT,               -- всё хранится как текст: типизация — задача staging
    date      TEXT,
    visitors  TEXT,
    loaded_at TEXT NOT NULL,
    PRIMARY KEY (load_id, file_name, row_num)
);

-- ============ STAGING: типы, чистка, дедупликация ============
CREATE TABLE IF NOT EXISTS stg_parks (
    park_id       TEXT PRIMARY KEY,  -- w123 / r456 (тип + id OSM)
    osm_type      TEXT,
    osm_id        INTEGER,
    name          TEXT,
    name_norm     TEXT,
    lat           REAL,
    lon           REAL,
    area_ha       REAL,
    tags          TEXT,
    snapshot_date TEXT,
    load_id       TEXT
);

CREATE TABLE IF NOT EXISTS stg_weather (
    park_id      TEXT NOT NULL,
    date         TEXT NOT NULL,
    t_mean       REAL,
    t_max        REAL,
    t_min        REAL,
    precip_mm    REAL,
    wind_max_kmh REAL,
    weather_code INTEGER,
    source       TEXT NOT NULL,   -- archive (приоритет) / forecast
    load_id      TEXT NOT NULL,
    PRIMARY KEY (park_id, date)
);

CREATE TABLE IF NOT EXISTS stg_visits (
    park_id   TEXT NOT NULL,
    date      TEXT NOT NULL,
    visitors  INTEGER NOT NULL,
    file_name TEXT,
    load_id   TEXT NOT NULL,
    PRIMARY KEY (park_id, date)
);

CREATE TABLE IF NOT EXISTS stg_rejects (
    source      TEXT NOT NULL,
    record_key  TEXT NOT NULL,    -- где лежит исходная строка
    reason      TEXT NOT NULL,
    record      TEXT,
    load_id     TEXT,
    rejected_at TEXT,
    PRIMARY KEY (source, record_key, reason)
);

-- ============ CORE: справочники, факты, история ============
CREATE TABLE IF NOT EXISTS dim_park (       -- SCD тип 2
    park_sk    INTEGER PRIMARY KEY AUTOINCREMENT,
    park_id    TEXT NOT NULL,
    name       TEXT,
    lat        REAL,
    lon        REAL,
    area_ha    REAL,
    tags       TEXT,
    attr_hash  TEXT NOT NULL,
    valid_from TEXT NOT NULL,
    valid_to   TEXT,                -- NULL = версия действует
    is_current INTEGER NOT NULL,
    load_id    TEXT
);
CREATE INDEX IF NOT EXISTS ix_dim_park_current ON dim_park (park_id, is_current);

CREATE TABLE IF NOT EXISTS dim_date (
    date         TEXT PRIMARY KEY,
    year         INTEGER,
    month        INTEGER,
    day          INTEGER,
    dow          INTEGER,           -- 0 = понедельник
    is_weekend   INTEGER,
    is_holiday   INTEGER,
    holiday_name TEXT
);

CREATE TABLE IF NOT EXISTS dim_weather_code (
    code        INTEGER PRIMARY KEY,
    description TEXT,
    is_precip   INTEGER
);

CREATE TABLE IF NOT EXISTS fact_weather (
    park_id      TEXT NOT NULL,
    date         TEXT NOT NULL,
    t_mean       REAL,
    t_max        REAL,
    t_min        REAL,
    precip_mm    REAL,
    wind_max_kmh REAL,
    weather_code INTEGER,
    source       TEXT,
    load_id      TEXT,
    PRIMARY KEY (park_id, date)
);

CREATE TABLE IF NOT EXISTS fact_visits (
    park_id  TEXT NOT NULL,
    date     TEXT NOT NULL,
    visitors INTEGER,
    load_id  TEXT,
    PRIMARY KEY (park_id, date)
);

CREATE TABLE IF NOT EXISTS hist_weather_forecast (  -- история выпусков прогноза погоды
    park_id      TEXT NOT NULL,
    target_date  TEXT NOT NULL,
    issued_date  TEXT NOT NULL,
    t_mean       REAL,
    precip_mm    REAL,
    wind_max_kmh REAL,
    weather_code INTEGER,
    load_id      TEXT,
    PRIMARY KEY (park_id, target_date, issued_date)
);

-- ============ MART: витрины ============
-- mart_park_day пересобирается целиком (marts.build_mart_park_day)
CREATE TABLE IF NOT EXISTS mart_forecast (
    run_id   TEXT,
    run_date TEXT NOT NULL,
    model    TEXT NOT NULL,
    park_id  TEXT NOT NULL,
    date     TEXT NOT NULL,
    horizon  INTEGER,
    y_pred   REAL,
    is_best  INTEGER,
    PRIMARY KEY (run_date, model, park_id, date)
);

CREATE TABLE IF NOT EXISTS mart_model_metrics (
    run_id   TEXT,
    run_date TEXT NOT NULL,
    model    TEXT NOT NULL,
    fold     TEXT NOT NULL,       -- 1..N или mean
    test_from TEXT,
    test_to  TEXT,
    mae      REAL,
    mape     REAL,
    rmse     REAL,
    n_test   INTEGER,
    PRIMARY KEY (run_date, model, fold)
);
