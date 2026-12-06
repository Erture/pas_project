# ParkCast — основные команды
PY ?= python3

.PHONY: install run run-offline dashboard test status clean

install:            ## окружение и зависимости
	$(PY) -m venv .venv && .venv/bin/pip install -r requirements.txt

run:                ## полный цикл с реальными источниками
	.venv/bin/python -m parkcast run

run-offline:        ## полный цикл без интернета (генераторы источников)
	.venv/bin/python -m parkcast run --offline

dashboard:          ## дашборды на http://localhost:8501
	.venv/bin/streamlit run dashboard/app.py

test:
	.venv/bin/python -m pytest -q

status:
	.venv/bin/python -m parkcast status

clean:              ## удалить хранилище и загруженные файлы
	rm -rf data logs
