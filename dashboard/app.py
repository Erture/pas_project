"""ParkCast — дашборды. Запуск: streamlit run dashboard/app.py"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import streamlit as st  # noqa: E402

st.set_page_config(page_title="ParkCast", page_icon=":material/park:", layout="wide")

pages = [
    st.Page(str(Path(__file__).parent / "subject.py"), title="Прогноз посещаемости",
            icon=":material/park:", default=True),
    st.Page(str(Path(__file__).parent / "operations.py"), title="Операционный",
            icon=":material/monitor_heart:"),
]
st.navigation(pages).run()
