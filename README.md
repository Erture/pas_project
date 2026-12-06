# ParkCast — прогноз посещаемости парков по погоде

Учебный проект по дисциплине «Прогнозно-аналитические системы» (профиль «Управление данными»).

Система каждый день собирает данные о парках Москвы (OpenStreetMap) и погоде (Open-Meteo), раскладывает их по слоям хранилища, проверяет качество, строит прогноз числа посетителей каждого парка на 7 дней вперёд и показывает результат в двух дашбордах.

## Быстрый старт

Нужен Python 3.10+.

```bash
python3 -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env                 # при необходимости поправить параметры

python -m parkcast run               # полный цикл с реальными источниками
streamlit run dashboard/app.py       # дашборды на http://localhost:8501
```

Без интернета (или для демонстрации): `python -m parkcast run --offline` — источники заменяются генераторами того же формата.

Другие команды:

| Команда | Что делает |
| --- | --- |
| `python -m parkcast run --force-osm` | обновить снимок OSM, даже если он свежий |
| `python -m parkcast run --full-refresh` | заново разобрать весь raw в staging |
| `python -m parkcast status` | последние запуски и объёмы слоёв |
| `python -m pytest -q` | тесты: идемпотентность, инкремент, сбой источника, SCD2, утечки, DQ |
| `make install / run / run-offline / dashboard / test` | то же через Makefile |

**Запуск по расписанию** (каждый день в 06:15), `crontab -e`:

```
15 6 * * * cd /путь/к/проекту && .venv/bin/python -m parkcast run >> logs/cron.log 2>&1
```

**Демонстрация инкремента**: дату «сегодня» можно подменить — `PARKCAST_TODAY=2026-10-30 python -m parkcast run --offline` догрузит ровно один новый день.

## Источники данных

| Источник | Способ и формат | Что даёт | Инкремент |
| --- | --- | --- | --- |
| OpenStreetMap, Overpass API | пакет: JSON → снимок CSV | справочник парков: имя, центр, площадь, теги | снимок раз в 7 дней, в справочник пишутся только изменения (SCD2) |
| Open-Meteo Archive API | REST, JSON | фактическая погода по дням с 2023-01-01 | с даты `max(date) + 1` по каждому парку |
| Open-Meteo Forecast API | REST, JSON | прогноз на 7 дней + 7 прошедших дней | один раз в день на парк |
| Счётчики на входах | CSV, файл на день | число посетителей (цель) | только новые или изменившиеся файлы (sha256) |

Открытых дневных данных о посещаемости парков нет, поэтому она **синтетическая** (это разрешено методичкой): `parkcast/simulator.py` считает посетителей по реальной погоде, площади парка, дню недели, праздникам и сезону с детерминированным шумом и намеренно портит ~1% строк (дубли, пропуски, отрицательные значения, неизвестный парк), чтобы было что ловить контролю качества.

## Архитектура

```mermaid
flowchart TB
    subgraph SRC[Источники]
        OSM[OpenStreetMap<br/>Overpass JSON → CSV]
        OM[Open-Meteo<br/>Archive + Forecast]
        CSV[Счётчики входов<br/>CSV в день]
    end
    ING[Загрузка: retry, таймауты, зеркала,<br/>инкремент, файлы в data/landing]
    RAW[RAW: raw_osm_parks, raw_weather, raw_visits]
    STG[STAGING: stg_parks, stg_weather, stg_visits<br/>брак → stg_rejects]
    CORE[CORE: dim_park SCD2, dim_date, dim_weather_code,<br/>fact_weather, fact_visits, hist_weather_forecast]
    DQ{DQ: 18 правил}
    MART[MART: mart_park_day,<br/>mart_forecast, mart_model_metrics]
    ML[Модели: naive, Ridge, HistGB<br/>rolling-origin CV]
    META[(META: meta_load_log, meta_dq_results,<br/>meta_lineage, meta_pipeline_runs)]
    D1[Предметный дашборд]
    D2[Операционный дашборд]
    OSM & OM & CSV --> ING --> RAW --> STG --> CORE --> DQ
    DQ -- ok / warning --> MART
    DQ -- error: витрины не обновляются --> META
    MART <--> ML
    MART --> D1
    META --> D2
    ING -.журнал.-> META
```

| Слой | Ответственность | Как пишется |
| --- | --- | --- |
| landing (`data/landing`) | исходные файлы без изменений, имя = load_id | только добавление |
| raw | то же в таблицах: JSON/CSV как текст + load_id | только добавление |
| staging | типы, нормализация, дедупликация, склейка сущностей, карантин | upsert по ключу |
| core | справочники и факты с ключами и историей | upsert, SCD2 для парков |
| mart | таблицы под вопросы дашбордов и модели | пересборка целиком |
| meta | журнал загрузок и запусков, результаты DQ, lineage | добавление |

## Требования методички → где реализовано

| Требование | Реализация |
| --- | --- |
| ≥ 2 разнородных источника | `parkcast/ingest/osm.py` (пакет CSV), `weather.py` (REST JSON), `visits.py` (файлы CSV) |
| Инкрементальная загрузка | водяной знак `MAX(date)` по парку; реестр файлов `meta_file_registry` |
| Идемпотентность | upsert с проверкой «значение изменилось» (`db.upsert`), флаг `processed`, пересборка витрин; тест `test_rerun_is_idempotent` |
| Устойчивость к сбоям | `http.py`: таймаут, 5 повторов с экспоненциальной паузой, `Retry-After`; запасные зеркала Overpass; ошибка источника → `FAILED` в журнале, конвейер продолжает работу (`PARTIAL`) |
| Журнал загрузок | `meta_load_log`: параметры, URL, попытки, строки, файл в landing, ошибка |
| Слои хранения | `sql/ddl.sql`, префикс таблицы = слой |
| Дедупликация, справочники | `staging.py`; `dim_park`, `dim_date`, `dim_weather_code` |
| Изменение схемы | raw хранит ответ целиком; новые поля → предупреждение, пропало обязательное → ошибка шага |
| 2 дашборда | `dashboard/subject.py`, `dashboard/operations.py`, кэш 60 с — обновляются сами |
| ≥ 2 модели + базовая | `parkcast/models.py`: seasonal naive, Ridge, HistGradientBoosting |
| Валидация без утечек | rolling origin (4 × 28 дней), признаки сдвинуты ≥ 7 дней, предобработка внутри Pipeline; тест `test_features_use_only_past` |
| Контроль качества | `config/dq_rules.yaml` — 7 типов проверок, `meta_dq_results`, `stg_rejects`, блокировка витрин при error |
| Метаданные / lineage | `config/lineage.yaml` → `meta_lineage`; трассировка точки прогноза до URL и CSV в операционном дашборде |
| Историзация | `dim_park` (SCD2), `hist_weather_forecast` (все выпуски прогноза погоды) |
| Конфигурируемость | `config/*.yaml` + `.env` / переменные окружения |

## Структура

```
config/          config.yaml, dq_rules.yaml, lineage.yaml
sql/ddl.sql      схема всех слоёв
parkcast/        конвейер: ingest/, staging.py, core.py, dq.py, marts.py, models.py, pipeline.py
dashboard/       app.py (навигация), subject.py, operations.py, queries.py
tests/           pytest
data/            хранилище и landing (создаётся при запуске, в git не попадает)
```

`parsing_open_meteo.py` — первый прототип парсера OSM; его логика (bbox Москвы, повторы, журнал) перенесена в `parkcast/ingest/osm.py`.

## Ограничения

- Посещаемость синтетическая: модель восстанавливает закономерность, заложенную в симулятор, поэтому ошибка ниже, чем была бы на реальных данных.
- Площадь парка считается по габаритному прямоугольнику объекта OSM — это приближение.
- При обучении используется фактическая погода, в прогнозе — прогноз погоды, поэтому реальная ошибка немного выше валидационной. Сравнить можно по `mart_forecast` (хранит прогнозы всех дней) и `fact_visits`.
- Праздники РФ — фиксированный список без переносов выходных.
