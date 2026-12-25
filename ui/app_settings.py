"""Application Settings page, plus the recovery screen shown when saved settings are unreadable."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pandas as pd
import streamlit as st

from src import pdf_extractor, settings_store
from src.config import PROJECT_DIR, ConfigError, Settings, reviewer_names

from .common import Ctx, block_if_running, flash


def render_recovery(base: Settings, store_path: Path, problems: list[str], title: str = "Saved settings cannot be used") -> None:
    """Shown instead of the dashboard when the saved settings file is malformed. Nothing is changed automatically."""
    st.error(f"{title}. The application will not guess - choose how to recover.")
    for problem in problems:
        st.write(f"- {problem}")
    st.write(f"Settings file: `{store_path}`")
    backups = settings_store.list_backups(store_path)
    st.markdown("**A. Fix the file** in a text editor, then reload this page.")
    st.markdown("**B. Restore the newest valid backup** (the broken file is kept next to it as `*.broken_*`).")
    if st.button("Restore newest valid backup", disabled=not backups):
        try:
            used = settings_store.restore_latest_backup(base, store_path)
            flash("success", f"Restored {used.name}.")
            st.rerun()
        except (ConfigError, OSError) as exc:
            st.error(str(exc))
    if not backups:
        st.caption("No backups exist yet.")
    st.markdown("**C. Go back to the `.env` defaults** (the saved settings are kept as `*.broken_*`).")
    confirm = st.checkbox("Yes, set the broken file aside and use the `.env` defaults")
    if st.button("Use .env defaults", disabled=not confirm):
        settings_store.reset_to_env_defaults(store_path)
        flash("success", "Using the .env defaults. Re-enter your folder locations in Folder Configuration.")
        st.rerun()


def render(ctx: Ctx) -> None:
    st.header("Application Settings")
    s = ctx.settings
    st.caption("Saved in the dashboard (data/app_settings.json). `.env` supplies first-time defaults only.")

    with st.form("app_settings_form"):
        st.subheader("Processing")
        c1, c2 = st.columns(2)
        batch = c1.number_input("Batch size (documents between housekeeping steps)", 1, 10_000, s.batch_size)
        max_pages = c2.number_input("Maximum pages read per PDF", 1, 100_000, s.max_pages_per_pdf,
                                    help="Very large PDFs are read only up to this many pages.")
        floor = c1.number_input("Minimum keyword matches (floor)", 1, 50, s.min_keyword_matches,
                                help="The larger of this value and the setting in the keyword rules applies.")
        full_text = c2.checkbox("Store page text for search (Document Explorer)", s.store_full_text,
                                help="Off by default: documents may be confidential. When on, the text of every page analyzed "
                                     "afterwards is kept in the local database so it can be searched. Documents already analyzed "
                                     "must be re-analyzed to be searchable. Otherwise only short evidence snippets are stored.")
        st.subheader("Copying defaults")
        auto_copy = st.checkbox("Start with the copy switch enabled", s.auto_copy_enabled,
                                help="Copying never starts by itself. Preview and typing COPY are always required.")
        copy_review = st.checkbox("Include REVIEW_REQUIRED documents when copying by default", s.copy_review_required)
        st.subheader("Optional OCR")
        ocr_enabled = st.checkbox("Enable OCR features", s.ocr_enabled)
        c3, c4 = st.columns(2)
        langs = c3.text_input("OCR languages (e.g. eng or eng+urd)", s.ocr_languages)
        tess = c4.text_input("Tesseract program path (blank = auto-detect)", s.tesseract_cmd)
        st.subheader("Reviewers")
        reviewers = st.text_area("Authorized reviewers (one name per line; leave empty to allow any named person)",
                                 s.authorized_reviewers, height=100,
                                 help="Only these names can record review decisions. This identifies who decided for the audit "
                                      "trail; it is not a password login.")
        submitted = st.form_submit_button("💾 Save settings", type="primary")

    if submitted:
        if not block_if_running(ctx, "changing settings"):
            new = replace(s, batch_size=int(batch), max_pages_per_pdf=int(max_pages), min_keyword_matches=int(floor),
                          store_full_text=full_text, auto_copy_enabled=auto_copy, copy_review_required=copy_review,
                          ocr_enabled=ocr_enabled, ocr_languages=langs.strip(), tesseract_cmd=tess.strip().strip('"'),
                          authorized_reviewers="\n".join(reviewer_names(reviewers)))
            try:
                settings_store.save_settings(new, ctx.store_path)
            except ConfigError as exc:
                st.error("Not saved - the previous settings are unchanged:")
                for p in exc.problems:
                    st.write(f"- {p}")
            else:
                flash("success", "Settings saved. They apply to the next job.")
                st.rerun()

    if ocr_enabled:
        ok, message = pdf_extractor.check_ocr_available(langs.strip() or "eng", tess.strip().strip('"'))
        (st.success if ok else st.warning)(message)

    st.subheader("Stored page text")
    indexed = ctx.db.count_indexed_documents()
    st.write(f"Page text is currently stored for **{indexed:,}** document(s)"
             f" · search index: {'SQLite FTS5' if ctx.db.fts_available else 'not available (slower fallback search)'}.")
    if indexed:
        c1, c2 = st.columns([3, 1])
        sure = c1.checkbox("Yes, delete all stored page text. Classification results, evidence snippets and reviews are kept; "
                           "only text search over full pages is lost until documents are re-analyzed.", key="clear_text_ok")
        if c2.button("Delete stored page text", disabled=not sure or ctx.jobs.running):
            removed = ctx.db.clear_all_page_text()
            flash("success", f"Deleted stored page text for {removed:,} document(s).")
            st.rerun()

    st.subheader("Locations (read-only here)")
    st.write(f"- Project folder: `{PROJECT_DIR}`\n- Keyword rules file: `{s.word_analysis_file}` (set by `WORD_ANALYSIS_FILE` in `.env`)\n"
             f"- Log folder: `{s.log_dir}` (never contains document text)\n- Saved settings: `{ctx.store_path}`\n"
             f"- Backups of saved settings and rules: `{settings_store.backup_dir(ctx.store_path)}`")
    st.caption("Change source, output, report, database and OCR folders in **Folder Configuration**.")

    st.subheader("Keyword rule versions used so far")
    versions = ctx.db.query("SELECT config_hash AS version, first_used_at FROM config_versions ORDER BY first_used_at DESC LIMIT 20")
    if versions:
        st.dataframe(pd.DataFrame(versions), hide_index=True, width="stretch")
        st.caption("Each job records the version it used; the exact rules text is kept in the database (see Processing Jobs → Job history).")
    else:
        st.info("No job has run yet.")
