"""Copy Management page: dry-run preview, explicit confirmation, verified copying."""
from __future__ import annotations

import pandas as pd
import streamlit as st

from src.config import ConfigError, validate_runtime_paths
from src.organizer import (
    BLOCKED, COPY, HELD, ISSUE_HELP, SKIP_DUPLICATE, SKIP_VERIFIED, categories_to_copy, count_awaiting_copy,
    count_held_back, export_reconciliation_csv, failure_report, plan_copy, reconcile_copies, run_copy,
)

from .common import Ctx, start_job

MAX_ROWS_SHOWN = 500


def render(ctx: Ctx) -> None:
    st.header("Copy Management")
    s = ctx.settings
    st.write("Copies matching PDFs into category folders under the output folder. Originals are never moved, renamed, "
             "changed or deleted. Failed (`PROCESSING_ERROR`) documents are never copied, and documents that still "
             "need a human decision (ambiguous or awaiting review) are held back until they are decided in "
             "Classification Review.")
    errors, warnings = validate_runtime_paths(s.source_dir, s.output_dir, s.report_dir, s.database_path, s.ocr_work_dir,
                                              require_source_exists=False)
    for message in errors:
        st.error(message)
    for message in warnings:
        st.warning(message)
    st.write(f"Output folder: `{s.output_dir}` " + ("(will be created when copying starts)" if not s.output_dir.exists() else ""))

    unlocked = st.toggle("Enable copying", value=s.auto_copy_enabled,
                         help="Copying stays locked until this is on and you confirm below.")
    c1, c2 = st.columns(2)
    inc_review = c1.checkbox("Also copy REVIEW_REQUIRED documents into a REVIEW_REQUIRED folder", value=s.copy_review_required)
    skip_dups = c2.checkbox("Skip duplicate documents (copy only the first of identical files)", value=False)
    awaiting = count_awaiting_copy(ctx.db, ctx.analysis, inc_review)
    held = count_held_back(ctx.db, ctx.analysis, inc_review)
    m1, m2 = st.columns(2)
    m1.metric("Documents awaiting copying", f"{awaiting:,}")
    m2.metric("Held back (need a human decision)", f"{held:,}",
              help="Ambiguous results and documents with a pending/uncertain review are never copied automatically.")
    params = (str(s.source_dir), str(s.output_dir), inc_review, skip_dups, ctx.analysis.content_hash)

    if st.button("1️⃣ Generate dry-run preview (copies nothing)", disabled=bool(errors)):
        try:
            st.session_state["copy_plan"] = (params, plan_copy(
                ctx.db, ctx.analysis, s.source_dir, s.output_dir, include_review_required=inc_review, skip_duplicates=skip_dups))
        except ConfigError as exc:
            st.session_state.pop("copy_plan", None)
            st.error(str(exc))

    stored = st.session_state.get("copy_plan")
    if stored and stored[0] != params:
        st.warning("Settings changed since the preview - generate a new dry-run preview.")
        stored = None
    if stored:
        plan = stored[1]
        st.markdown("**Dry-run preview - category counts**")
        counts = plan.counts()
        if counts:
            st.dataframe(pd.DataFrame(
                [{"category": c, "will copy": v[COPY], "already present (verified)": v[SKIP_VERIFIED],
                  "skipped duplicates": v[SKIP_DUPLICATE], "held back (needs review)": v[HELD],
                  "blocked (source missing/changed)": v[BLOCKED]} for c, v in counts.items()]),
                hide_index=True, width="stretch")
        else:
            st.info("No documents are ready to copy.")
        st.write(f"{plan.to_copy:,} new copies · categories considered: {', '.join(categories_to_copy(ctx.analysis, inc_review))}")
        with st.expander("File-level preview (first 300)"):
            st.dataframe(pd.DataFrame([vars(i) for i in plan.items[:300]]), hide_index=True, width="stretch")
        if any(i.action == BLOCKED for i in plan.items):
            st.warning("Some documents are blocked because the original is missing or changed since analysis. "
                       "They will not be copied; refresh the inventory and re-analyze them.")

        st.markdown("**2️⃣ Confirm**")
        typed = st.text_input("Type COPY to confirm")
        ready = bool(unlocked and typed.strip() == "COPY" and plan.items and not ctx.jobs.running and not errors)
        if not unlocked:
            st.caption("Turn on **Enable copying** above to unlock the button.")
        if st.button("3️⃣ Start copying", type="primary", disabled=not ready):
            src, out = s.source_dir, s.output_dir
            if start_job(ctx, "copy", lambda stop, progress: str(
                    run_copy(ctx.db, plan, src, out, enabled=True, stop_event=stop, progress=progress))):
                st.session_state.pop("copy_plan", None)
                st.rerun()
    st.caption("Progress and the Stop button are in the sidebar; the final summary (copied / skipped / failed / verified) appears there too.")

    st.subheader("Copy manifest")
    manifest = ctx.db.manifest()
    if manifest:
        mf = pd.DataFrame(manifest)
        if len(mf) > MAX_ROWS_SHOWN:
            st.caption(f"Showing the most recent {MAX_ROWS_SHOWN:,} of {len(mf):,} manifest rows; the CSV has all of them.")
        st.dataframe(mf.tail(MAX_ROWS_SHOWN).iloc[::-1], hide_index=True, width="stretch")
        st.download_button("Download manifest CSV", mf.to_csv(index=False).encode("utf-8-sig"), "copy_manifest.csv", "text/csv")
        st.write(f"copied: {(mf.copy_status == 'copied').sum()} · skipped: {mf.copy_status.str.startswith('skipped').sum()} · "
                 f"failed: {(mf.copy_status == 'failed').sum()} · hash-verified: {int(mf.verified.sum())}")
    else:
        st.info("No copy operations yet.")

    _reconciliation(ctx, inc_review)
    _failures(ctx)


def _reconciliation(ctx: Ctx, inc_review: bool) -> None:
    s = ctx.settings
    st.subheader("Reconciliation")
    st.caption("Compares classification results, the manifest and the files on disk. It only reads: nothing is repaired, "
               "moved or deleted. Quick mode checks existence and size; full mode also re-computes SHA-256 of copies and "
               "originals and runs as a background job.")
    c1, c2 = st.columns(2)
    if c1.button("Run quick reconciliation"):
        st.session_state["reconciliation"] = reconcile_copies(
            ctx.db, ctx.analysis, s.output_dir, s.source_dir, include_review_required=inc_review)
    if c2.button("Run full SHA-256 verification (background, slow)"):
        out, src, analysis, review = s.output_dir, s.source_dir, ctx.analysis, inc_review

        def task(stop, progress):
            result = reconcile_copies(ctx.db, analysis, out, src, full=True, include_review_required=review,
                                      stop_event=stop, progress=progress)
            path = export_reconciliation_csv(result, out / "manifest" / "reconciliation.csv")
            note = "stopped early - partial result; " if stop.is_set() else ""
            return (f"{note}{result.manifest_rows} copies checked, {result.consistent} consistent, "
                    f"{len(result.issues)} issue(s). Details: {path}")

        start_job(ctx, "reconcile", task)

    result = st.session_state.get("reconciliation")
    if result is None:
        st.info("No reconciliation has been run in this session.")
        return
    st.write(f"Mode: {result.mode} - {result.manifest_rows:,} copies checked, {result.consistent:,} consistent, "
             f"{len(result.issues):,} issue(s); {result.awaiting:,} awaiting copy, {result.held_back:,} held back.")
    if result.truncated:
        st.warning("The output folder scan was capped; untracked files beyond the cap are not listed.")
    if result.per_category:
        st.dataframe(pd.DataFrame(result.per_category), hide_index=True, width="stretch")
    if result.clean:
        st.success("No inconsistencies found in the checked items.")
        return
    for kind, n in sorted(result.counts_by_kind().items()):
        st.write(f"- **{kind}** x {n} - {ISSUE_HELP.get(kind, '')}")
    shown = result.issues[:MAX_ROWS_SHOWN]
    st.dataframe(pd.DataFrame([vars(i) for i in shown]), hide_index=True, width="stretch")
    if len(result.issues) > len(shown):
        st.caption(f"Showing the first {len(shown):,} of {len(result.issues):,} issues; export the CSV for all of them.")
    if st.button("Export reconciliation CSV"):
        path = export_reconciliation_csv(result, s.output_dir / "manifest" / "reconciliation.csv")
        st.success(f"Written to {path}")


def _failures(ctx: Ctx) -> None:
    rows = failure_report(ctx.db)
    st.subheader("Failure report")
    if not rows:
        st.info("No unresolved copy failures.")
        return
    st.error(f"{len(rows):,} document(s) failed to copy and have not been copied since. "
             "Fix the cause (for example disk space or permissions) and run the copy again.")
    st.dataframe(pd.DataFrame(rows[:MAX_ROWS_SHOWN]), hide_index=True, width="stretch")
