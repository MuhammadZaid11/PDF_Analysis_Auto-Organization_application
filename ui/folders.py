"""Folder Configuration page: source, output, report, database and optional OCR folders."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pandas as pd
import streamlit as st

from src import folder_picker, settings_store
from src.config import PROJECT_DIR, ConfigError, validate_runtime_paths
from src.processor import exclusion_dirs

from .common import Ctx, block_if_running, count_discoverable, flash

FIELDS = [  # session key, Settings field, label, help
    ("fc_source", "source_dir", "Source PDF folder", "Your PDFs are only ever read from here, including sub-folders."),
    ("fc_output", "output_dir", "Output folder for classified copies",
     "Category sub-folders with COPIES are created here, only when you start copying."),
    ("fc_report", "report_dir", "Report folder", "Excel and CSV reports are written here when you generate them."),
    ("fc_db", "database_path", "SQLite database file", "Stores inventory, results, reviews and the copy manifest."),
    ("fc_ocr", "ocr_work_dir", "OCR working folder (optional)", "Scratch space for OCR page images. Leave empty to use the system temp folder."),
]


def _sig(settings) -> tuple:
    return tuple(str(getattr(settings, field) or "") for _, field, _, _ in FIELDS)


def _load_form(ctx: Ctx) -> None:
    for key, field, _, _ in FIELDS:
        st.session_state[key] = str(getattr(ctx.settings, field) or "")
    st.session_state["fc_sig"] = _sig(ctx.settings)


def _browse(key: str, title: str) -> None:
    current = st.session_state.get(key, "")
    start = current if current and Path(current).is_dir() else str(Path(current).parent) if current else ""
    chosen = folder_picker.pick_folder(start, title)
    if chosen:
        if key == "fc_db":  # the picker chooses a folder; keep the database file name
            chosen = str(Path(chosen) / (Path(current).name or "pdf_analysis.db"))
        st.session_state[key] = chosen


def _to_path(text: str) -> Path | None:
    text = text.strip().strip('"')
    if not text:
        return None
    path = Path(text)
    return (path if path.is_absolute() else PROJECT_DIR / path).resolve()


def render(ctx: Ctx) -> None:
    st.header("Folder Configuration")
    st.caption("These locations are saved in the dashboard and survive restarts. `.env` only provides the first-time defaults. "
               "Original PDFs are read-only: they are never moved, renamed, changed or deleted.")
    if st.session_state.get("fc_sig") != _sig(ctx.settings):
        _load_form(ctx)

    picker_ok = folder_picker.is_available()
    for key, field, label, help_text in FIELDS:
        c1, c2 = st.columns([6, 1])
        c1.text_input(label, key=key, help=help_text)
        c2.markdown("<div style='height:1.9rem'></div>", unsafe_allow_html=True)
        c2.button("Browse…", key=f"{key}_browse", on_click=_browse, args=(key, label), disabled=not picker_ok,
                  help=None if picker_ok else "No native folder dialog is available here - type the path instead.")
    if not picker_ok:
        st.info("A native folder picker is not available in this environment (tkinter missing). Type the folder paths instead.")

    values = {field: _to_path(st.session_state[key]) for key, field, _, _ in FIELDS}
    missing = [label for (key, field, label, _) in FIELDS if field != "ocr_work_dir" and values[field] is None]
    if missing:
        for label in missing:
            st.error(f"{label} must not be empty.")
        return
    candidate = replace(ctx.settings, **values)
    errors, warnings = validate_runtime_paths(candidate.source_dir, candidate.output_dir, candidate.report_dir,
                                              candidate.database_path, candidate.ocr_work_dir)

    st.subheader("Check")
    source_ok = candidate.source_dir.is_dir()
    if source_ok:
        with st.spinner("Counting PDFs…"):
            found = count_discoverable(str(candidate.source_dir), tuple(str(p) for p in exclusion_dirs(candidate)))
        c1, c2 = st.columns([3, 1])
        c1.success(f"Source folder found - **{found:,} PDF file(s)** are discoverable (sub-folders included; "
                   "output, report, database and project folders are skipped).")
        if c2.button("Count again"):
            count_discoverable.clear()
            st.rerun()
    for message in errors:
        st.error(message)
    for message in warnings:
        st.warning(message)
    if not errors:
        st.success("All locations are valid.")
    st.caption("The output, report and database folders are created only when needed "
               "(copying, report generation, first use of the database) - saving does not create them.")

    st.subheader("Changes")
    rows = [{"setting": label, "saved": str(getattr(ctx.settings, field) or "(not set)"),
             "new": str(values[field] or "(not set)")}
            for _, field, label, _ in FIELDS if str(getattr(ctx.settings, field) or "") != str(values[field] or "")]
    if rows:
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
    else:
        st.info("The form matches the saved configuration.")

    source_changed = candidate.source_dir != ctx.settings.source_dir
    db_changed = candidate.database_path != ctx.settings.database_path
    known = ctx.db.stats()["total"]
    confirmed = True
    if source_changed:
        st.warning(
            "**Switching the source folder.** After the next *Refresh Inventory*, the "
            f"{known:,} document(s) currently tracked from the old folder are marked 'missing' (their results, reviews "
            "and copies are kept, but they are no longer counted or processed), and PDFs in the new folder start as pending."
            if known else "Switching the source folder: the next *Refresh Inventory* will discover PDFs in the new folder.")
        confirmed = st.checkbox("I understand and want to switch the source folder", key="fc_confirm_source") or not known
    if db_changed:
        st.warning("**Switching the database.** The new file starts empty (or continues if it already exists). Results in the "
                   "old database stay there untouched.")
        confirmed = st.checkbox("I understand and want to use a different database", key="fc_confirm_db") and confirmed

    busy = block_if_running(ctx, "changing folder locations")
    c1, c2 = st.columns(2)
    if c1.button("💾 Save folder configuration", type="primary",
                 disabled=bool(errors) or not rows or not confirmed or busy):
        try:
            backup = settings_store.save_settings(candidate, ctx.store_path)
        except (ConfigError, OSError) as exc:
            st.error(f"Not saved: {exc}")
        else:
            count_discoverable.clear()
            flash("success", "Folder configuration saved." + (f" Previous version kept as {backup.name}." if backup else ""))
            if source_changed:
                flash("info", "Open **Document Inventory** and press **Refresh Inventory** to scan the new source folder.")
            st.rerun()
    if c2.button("↩ Reset form to saved values"):
        _load_form(ctx)
        st.rerun()

    st.caption(f"Saved settings file: `{ctx.store_path}` · Project folder: `{PROJECT_DIR}`")
