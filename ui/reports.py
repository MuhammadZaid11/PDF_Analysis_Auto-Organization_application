"""Reports page: Excel workbook and UTF-8 CSV exports."""
from __future__ import annotations

from pathlib import Path

import streamlit as st

from src import reporting
from src.review_insights import CAVEAT

from .common import Ctx


def render(ctx: Ctx) -> None:
    st.header("Reports")
    st.write(f"Reports are written to `{ctx.settings.report_dir}` (Excel workbook + UTF-8 CSV files; the folder is created now if "
             "needed). They contain metadata and short evidence snippets only. Earlier reports are never overwritten.")
    if ctx.db.stats()["total"] == 0:
        st.info("The inventory is empty - a report would be empty. Refresh the inventory and run a pilot first.")
    if st.button("Generate Excel + CSV reports", type="primary"):
        with st.spinner("Building reportsâ€¦"):
            xlsx, csvs = reporting.generate_reports(ctx.db, ctx.settings.report_dir)
        st.session_state["last_report"] = (str(xlsx), [str(c) for c in csvs])
    last = st.session_state.get("last_report")
    if last:
        xlsx_path, csv_paths = last
        st.success(f"Created `{xlsx_path}`")
        st.download_button("Download Excel report", Path(xlsx_path).read_bytes(), Path(xlsx_path).name,
                           "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        with st.expander("CSV files"):
            for csv_path in csv_paths:
                st.download_button(Path(csv_path).name, Path(csv_path).read_bytes(), Path(csv_path).name, "text/csv",
                                   key=f"dl_{csv_path}")

    st.subheader("Operational metrics")
    st.caption("Speed and workload from job records and recorded timings. These describe how the processing went, "
               "not how correct the classifications are.")
    st.dataframe(reporting.operational_frame(ctx.db).astype(str), hide_index=True, width="stretch")

    st.subheader("Review feedback")
    st.warning(CAVEAT)
    feedback = reporting.review_feedback_frame(ctx.db).drop(columns=["Caveat"])
    st.dataframe(feedback, hide_index=True, width="stretch")

    with st.expander("What is in the workbook"):
        st.markdown(
            "- **Summary / Category Summary / Operational Metrics** - counts, per-category breakdown (automated vs reviewer-changed, "
            "strength, review, copy), speed and failure figures.\n"
            "- **All Documents** - one row per PDF with rules version, match strength, decision rule, evidence pages and snippets, "
            "human decision, copy verification and timings. No full text.\n"
            "- **Matched Documents / Review Required / Duplicates / Processing Errors** - filtered views of the same rows.\n"
            "- **Review Feedback** - agreement between the rules and reviewers on the reviewed sample only (not accuracy).\n"
            "- **Review Audit** - every review event, including corrected and undone ones.\n"
            "- **Keyword Summary** - in how many documents each keyword was found.\n"
            "- **Copy Manifest** - one row per copy attempt with verification hashes.")
