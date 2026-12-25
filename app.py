"""SD-PMS PDF Analyzer - Streamlit dashboard entry point.

Start with:  streamlit run app.py
Nothing is analyzed or copied until you press the matching button.
"""
from __future__ import annotations

import os
from pathlib import Path

import streamlit as st

from src.config import ConfigError, load_analysis_config, setup_logging
from src.settings_store import STORE_PATH, load_effective_settings
from ui import app_settings, copying, explorer, folders, inventory, jobs, keywords, reports, review
from ui.common import Ctx, get_base_settings, get_db, get_jobs, job_status_panel, show_flash

st.set_page_config(page_title="SD-PMS PDF Analyzer", page_icon="📄", layout="wide")

PAGES = {
    "Overview": inventory.render_overview,
    "Keyword Management": keywords.render,
    "Folder Configuration": folders.render,
    "Document Inventory": inventory.render_inventory,
    "Processing Jobs": jobs.render,
    "Document Explorer": explorer.render,
    "Classification Review": review.render,
    "Copy Management": copying.render,
    "Reports": reports.render,
    "Application Settings": app_settings.render,
}
NEEDS_VALID_RULES = {"Document Inventory", "Processing Jobs", "Classification Review", "Copy Management"}

st.title("📄 SD-PMS PDF Analyzer")
st.caption("Local analysis only - no document leaves this computer. Original PDFs are never modified.")

# ---------------------------------------------------------------- bootstrap (each step reports problems clearly)
store_path = Path(os.environ.get("SDPMS_SETTINGS_FILE") or STORE_PATH)  # override is for tests
try:
    base_settings = get_base_settings(os.environ.get("SDPMS_ENV_FILE", ""))
except ConfigError as exc:
    st.error("The `.env` defaults are invalid. Fix `.env` (see `.env.example`) and refresh this page.")
    for problem in exc.problems:
        st.write(f"- {problem}")
    st.stop()

show_flash()
try:
    settings = load_effective_settings(base_settings, store_path)
except ConfigError as exc:
    app_settings.render_recovery(base_settings, store_path, exc.problems)
    st.stop()

setup_logging(settings.log_dir)
try:
    db = get_db(str(settings.database_path))
except Exception as exc:  # noqa: BLE001 - e.g. unwritable folder, corrupt database file
    app_settings.render_recovery(base_settings, store_path, [f"{type(exc).__name__}: {exc}"],
                                 title=f"The database cannot be opened ({settings.database_path})")
    st.stop()

try:
    analysis, analysis_problems = load_analysis_config(settings.word_analysis_file, settings.min_keyword_matches), []
except ConfigError as exc:
    analysis, analysis_problems = None, exc.problems

ctx = Ctx(base_settings, settings, analysis, analysis_problems, db, get_jobs(), store_path)

# ---------------------------------------------------------------- navigation
with st.sidebar:
    st.header("Navigation")
    page = st.radio("Page", list(PAGES), label_visibility="collapsed", key="page")
    st.divider()
    st.subheader("Task status")
    job_status_panel(ctx.jobs, ctx.db)
    st.divider()
    if analysis is None:
        st.error("Keyword rules need attention.")
    else:
        st.caption(f"Rules version `{analysis.content_hash}`")
    st.caption(f"Database: `{settings.database_path}`")

if analysis is None and page in NEEDS_VALID_RULES:
    st.error("This page needs valid keyword rules. Open **Keyword Management** to fix or restore them.")
    for problem in analysis_problems:
        st.write(f"- {problem}")
    st.stop()

PAGES[page](ctx)
