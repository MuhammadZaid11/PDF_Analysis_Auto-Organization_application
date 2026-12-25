"""Overview and Document Inventory pages."""
from __future__ import annotations

import json

import pandas as pd
import streamlit as st

from src.config import ConfigError
from src import reporting
from src.organizer import count_awaiting_copy, count_held_back

from .common import Ctx, block_if_running, count_discoverable, flash, make_processor, start_job


def _category_frame(ctx: Ctx, stats: dict) -> pd.DataFrame:
    counts = dict(stats["categories"])
    names = list(ctx.analysis.categories) if ctx.analysis else []
    names += [n for n in counts if n not in names]
    return pd.DataFrame({"category": names, "documents": [counts.get(n, 0) for n in names]})


# ------------------------------------------------------------------ Overview
def render_overview(ctx: Ctx) -> None:
    st.header("Overview")
    stats = ctx.db.stats()
    total = max(stats["total"], 1)
    cols = st.columns(4)
    cols[0].metric("PDFs discovered", f"{stats['total']:,}")
    cols[1].metric("Processed", f"{stats['processed']:,}")
    cols[2].metric("Pending", f"{stats['remaining']:,}")
    cols[3].metric("Needs manual review", f"{stats['review_queue']:,}")
    cols = st.columns(4)
    cols[0].metric("Processing errors", f"{stats['errors']:,}")
    cols[1].metric("Exact duplicates", f"{stats['duplicates']:,}")
    cols[2].metric("Copied / verified", f"{stats['copied']:,}")
    cols[3].metric("Copy failures", f"{stats['copy_failed']:,}")
    st.progress(min(stats["processed"] / total, 1.0),
                text=f"{stats['processed']:,} of {stats['total']:,} analyzed (includes {stats['errors']:,} that failed)")

    strengths = {r["s"]: r["n"] for r in ctx.db.query(
        "SELECT COALESCE(match_strength, 'unknown') AS s, COUNT(*) AS n FROM documents "
        "WHERE processing_status = 'done' GROUP BY s")}
    metrics = {r["Metric"]: r["Value"] for r in reporting.operational_frame(ctx.db).to_dict("records")}
    rate = metrics.get("Documents per minute (analysis jobs)")
    cols = st.columns(4)
    cols[0].metric("Strong matches", f"{strengths.get('strong', 0):,}")
    cols[1].metric("Weak / ambiguous", f"{strengths.get('weak', 0) + strengths.get('ambiguous', 0):,}",
                   help="Rule-based strength of the evidence, not a probability. These need a person to decide.")
    cols[2].metric("Image-only, no text yet", f"{stats['no_text']:,}", help="Scanned PDFs; OCR is optional and off by default.")
    cols[3].metric("Documents per minute", f"{rate}" if isinstance(rate, (int, float)) else "no data yet",
                   help="Measured from finished analysis jobs; shown only once a job has run for at least a second.")
    if stats["processed"]:
        held = count_held_back(ctx.db, ctx.analysis, False) if ctx.analysis else 0
        if held:
            st.info(f"{held:,} classified document(s) are held back from copying until a person decides them "
                    "(Classification Review).")

    if stats["categories"]:
        st.subheader("Category distribution")
        st.bar_chart(_category_frame(ctx, stats), x="category", y="documents")
    else:
        st.info("Nothing has been analyzed yet.")
    st.caption("`REVIEW_REQUIRED` means a person must decide - it never means the document is irrelevant.")

    st.subheader("Getting started")
    st.markdown(
        "1. **Folder Configuration** - check the source and output folders.\n"
        "2. **Document Inventory** - press *Refresh Inventory* to count the PDFs (nothing is read yet).\n"
        "3. **Processing Jobs** - run a small pilot (20 or 50 PDFs) and check the evidence.\n"
        "4. **Keyword Management** - adjust keywords, then re-analyze.\n"
        "5. **Classification Review** - decide the ambiguous documents.\n"
        "6. **Copy Management** - preview, confirm, copy.  7. **Reports** - export Excel/CSV.")
    st.caption(f"Source: `{ctx.settings.source_dir}` · Rules version: "
               f"`{ctx.analysis.content_hash if ctx.analysis else 'invalid'}` · Database: `{ctx.settings.database_path}`")


# ------------------------------------------------------------------ Document Inventory
def _refresh(ctx: Ctx) -> None:
    try:
        with st.spinner("Scanning the source folder (names, sizes and dates only)…"):
            counts = make_processor(ctx).scan()
    except ConfigError as exc:
        st.error("The inventory was not refreshed:")
        for problem in exc.problems:
            st.write(f"- {problem}")
        return
    count_discoverable.clear()
    flash("success", f"Inventory refreshed: {counts['discovered']:,} PDFs found · {counts['new']} new · "
                     f"{counts['changed']} changed · {counts['missing']} removed · {counts['restored']} returned · "
                     f"{counts['unchanged']} unchanged. Existing results were kept.")
    st.rerun()


def _scan_differences(ctx: Ctx) -> None:
    scans = ctx.db.list_scans(10)
    if not scans:
        st.info("The inventory has not been refreshed yet. Press **Refresh Inventory**.")
        return
    last = scans[0]
    st.markdown(f"**Last refresh:** {last['ts']} · source `{last['source_dir']}` · {last['discovered']:,} PDFs found")
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("New files", last["new_count"])
    c2.metric("Changed files", last["changed_count"])
    c3.metric("Removed files", last["removed_count"])
    c4.metric("Returned files", last["restored_count"])
    details = json.loads(last["details"] or "{}")
    for key, label in (("new", "New"), ("changed", "Changed (will be re-analyzed)"), ("missing", "Removed / not found"),
                       ("restored", "Returned")):
        names = details.get(key, [])
        if names:
            with st.expander(f"{label}: {len(names)}" + (" (first 1000 shown)" if len(names) >= 1000 else "")):
                st.write("\n".join(f"- {n}" for n in names[:200]) + (f"\n- … and {len(names) - 200} more" if len(names) > 200 else ""))
    if len(scans) > 1:
        with st.expander("Refresh history"):
            st.dataframe(pd.DataFrame(scans)[["ts", "source_dir", "discovered", "new_count", "changed_count",
                                              "removed_count", "restored_count"]], hide_index=True, width="stretch")


def render_inventory(ctx: Ctx) -> None:
    st.header("Document Inventory")
    source = ctx.settings.source_dir
    st.write(f"Source folder: `{source}`")
    if not source.is_dir():
        st.error("The source folder does not exist. Fix it in **Folder Configuration**.")

    c1, c2 = st.columns([1, 3])
    busy = block_if_running(ctx, "refreshing the inventory")
    if c1.button("🔄 Refresh Inventory", type="primary", disabled=busy or not source.is_dir()):
        _refresh(ctx)
    c2.caption("Rescans the source folder: finds new, changed and removed PDFs. It does not read or extract PDF contents, "
               "does not reset earlier results and never creates duplicate records.")

    stats = ctx.db.stats()
    st.subheader("Counts")
    awaiting = count_awaiting_copy(ctx.db, ctx.analysis, ctx.settings.copy_review_required)
    items = [
        ("Total discovered PDFs", stats["total"]), ("Processed PDFs", stats["processed"]),
        ("Pending PDFs", stats["remaining"]), ("Successfully extracted", stats["extracted_ok"]),
        ("No extractable text", stats["no_text"]), ("Processing errors", stats["errors"]),
        ("Exact duplicate files", stats["duplicates"]), ("Matching ≥1 category", stats["matched_any"]),
        ("Need manual review", stats["review_queue"]), ("Copied successfully", stats["copied"]),
        ("Awaiting copying", awaiting), ("Copy failures", stats["copy_failed"]),
    ]
    for start in range(0, len(items), 4):
        for col, (label, value) in zip(st.columns(4), items[start:start + 4]):
            col.metric(label, f"{value:,}")
    if stats["duplicate_groups"]:
        st.caption(f"{stats['duplicates']} extra copies in {stats['duplicate_groups']} groups of identical files. "
                   "Duplicates are detected with SHA-256 during analysis or hash verification.")
    if stats["missing"]:
        st.caption(f"{stats['missing']} previously known file(s) are no longer in the source folder (results kept, not counted).")
    st.progress(min(stats["processed"] / max(stats["total"], 1), 1.0),
                text=f"Processing progress: {stats['processed']:,} of {stats['total']:,}")

    st.subheader("Documents per category")
    frame = _category_frame(ctx, stats)
    left, right = st.columns([1, 2])
    left.dataframe(frame, hide_index=True, width="stretch")
    if stats["categories"]:
        right.bar_chart(frame, x="category", y="documents")
    else:
        right.info("Category counts appear after documents are analyzed.")

    st.subheader("Changes since the previous inventory")
    _scan_differences(ctx)

    st.subheader("Hash verification (exact duplicates)")
    st.caption("Computes SHA-256 for exact-duplicate detection without extracting text. Normal analysis also hashes every file.")
    h1, h2 = st.columns(2)
    if h1.button("Compute missing hashes", disabled=ctx.jobs.running):
        proc = make_processor(ctx)
        start_job(ctx, "hash verification", lambda stop, progress: proc.verify_hashes(
            only_missing=True, stop_event=stop, progress=progress))
        st.rerun()
    if h2.button("Re-verify all hashes", disabled=ctx.jobs.running,
                 help="Re-hashes every file; files whose content no longer matches are queued for re-analysis."):
        proc = make_processor(ctx)
        start_job(ctx, "hash verification", lambda stop, progress: proc.verify_hashes(
            only_missing=False, stop_event=stop, progress=progress))
        st.rerun()

    st.subheader("Browse and search documents")
    st.info("Searching, filtering and previewing individual documents moved to **Document Explorer**, which loads "
            "one page of results at a time instead of the whole inventory.")
