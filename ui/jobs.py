"""Processing Jobs page: choose how many PDFs to analyze, see the plan, start explicitly."""
from __future__ import annotations

from dataclasses import replace

import pandas as pd
import streamlit as st

from src import pdf_extractor
from src import search as S
from src.config import validate_paths

from .common import Ctx, block_if_running, make_processor, start_job

CHOICES: dict[str, tuple[str, int | None]] = {
    "First 20 PDFs": ("first_n", 20),
    "First 50 PDFs": ("first_n", 50),
    "First 100 PDFs": ("first_n", 100),
    "Custom number of PDFs": ("first_n", None),
    "All discovered PDFs": ("all", None),
    "Only pending PDFs": ("pending", None),
    "Retry failed PDFs": ("retry_failed", None),
}
CHOICE_HELP = {
    "first_n": "Takes the first N PDFs of the inventory. Ones that are already processed and unchanged are skipped.",
    "all": "Covers every discovered PDF. Ones that are already processed and unchanged are skipped.",
    "pending": "Processes PDFs that have not been analyzed yet (new, changed, or never run). Optional limit.",
    "retry_failed": "Tries again only the PDFs whose last attempt failed (corrupted, locked, unreadable). Optional limit.",
}
CONFIRM_ABOVE = 100


def render(ctx: Ctx) -> None:
    st.header("Processing Jobs")
    stats = ctx.db.stats()
    last_scan = (ctx.db.list_scans(1) or [None])[0]
    st.write(f"Inventory: **{stats['total']:,}** PDFs · processed **{stats['processed']:,}** · pending "
             f"**{stats['remaining']:,}** · failed **{stats['errors']:,}**"
             + (f" · last refresh {last_scan['ts']}" if last_scan else ""))
    if stats["total"] == 0:
        st.info("The inventory is empty. Open **Document Inventory** and press **Refresh Inventory** first. "
                "Nothing is ever processed automatically.")

    st.subheader("1. Choose what to process")
    choice = st.selectbox("Documents to process", list(CHOICES))
    mode, count = CHOICES[choice]
    force = False
    if choice == "Custom number of PDFs":
        count = int(st.number_input("How many PDFs?", min_value=1, value=25, step=1))
    elif mode in ("pending", "retry_failed"):
        limit = int(st.number_input("Limit (0 = no limit)", min_value=0, value=0, step=10))
        count = limit or None
    if mode in ("first_n", "all"):
        force = st.checkbox("Also re-analyze PDFs that are already processed and unchanged", value=False,
                            help="Normally unchanged files are skipped to save time. Use this only if you really want a full redo.")
    st.caption(CHOICE_HELP[mode])

    proc = make_processor(ctx)
    try:
        plan = proc.plan_job(mode, count, force)
    except ValueError as exc:
        st.error(str(exc))
        return

    st.subheader("2. Planned job")
    c1, c2, c3 = st.columns(3)
    c1.metric("Will be processed", f"{plan.planned:,}")
    c2.metric("In the selection", f"{plan.in_scope:,}")
    c3.metric("Skipped (already processed)", f"{plan.already_processed:,}")
    st.caption(f"The job will use keyword rules version `{ctx.analysis.content_hash}` from start to finish. "
               "If you save new keywords while it runs, they apply to the next job.")
    if plan.planned == 0 and stats["total"]:
        st.info("Nothing to process for this selection.")

    problems = validate_paths(ctx.settings.source_dir, ctx.settings.output_dir)
    for problem in problems:
        st.error(problem)
    confirmed = True
    if plan.planned > CONFIRM_ABOVE:
        confirmed = st.checkbox(f"I confirm I want to analyze {plan.planned:,} PDFs now", key=f"jobs_confirm_{mode}")
    busy = block_if_running(ctx, "starting another job")

    st.subheader("3. Start")
    if st.button(f"▶ Start job ({plan.planned:,} PDFs)", type="primary",
                 disabled=busy or plan.planned == 0 or not confirmed or bool(problems)):
        fresh = proc.plan_job(mode, count, force)         # recomputed at the moment of starting
        start_job(ctx, f"analysis - {choice.lower()}", lambda stop, progress: proc.run(
            doc_ids=fresh.doc_ids, mode=mode, stop_event=stop, progress=progress))
        st.rerun()
    st.caption("Progress and the Stop button appear in the sidebar. Stopping saves progress; start the job again to resume - "
               "finished PDFs are never repeated.")

    st.subheader("Re-analysis after changing keywords")
    stale_rows = ctx.db.query("SELECT id FROM documents WHERE processing_status = 'done' AND "
                              "(config_hash IS NULL OR config_hash != ?)", (ctx.analysis.content_hash,))
    st.write(f"**{len(stale_rows):,}** processed document(s) were analyzed with older keyword rules.")
    if st.button(f"Re-analyze {len(stale_rows):,} document(s) with the current rules",
                 disabled=ctx.jobs.running or not stale_rows):
        ids = [r["id"] for r in stale_rows]
        start_job(ctx, "analysis - re-analysis", lambda stop, progress: proc.run(
            doc_ids=ids, mode="reanalysis", stop_event=stop, progress=progress))
        st.rerun()
    st.caption("Human review decisions are kept for unchanged files. Nothing is deleted.")

    _render_ocr(ctx, proc)
    _render_history(ctx)


@st.cache_data(ttl=60, show_spinner=False)
def _ocr_env(languages: str, tesseract_cmd: str, nonce: int) -> pdf_extractor.OcrEnvironment:
    return pdf_extractor.ocr_environment(languages, tesseract_cmd)


def _render_ocr(ctx: Ctx, proc) -> None:
    with st.expander("🔤 OCR for scanned PDFs (optional, off by default)"):
        s = ctx.settings
        if not s.ocr_enabled:
            st.info("OCR is disabled. Install Tesseract (see README, 'Optional OCR') and enable OCR in "
                    "**Application Settings**. Nothing is OCR'd automatically.")
            return
        st.session_state.setdefault("ocr_env_nonce", 0)
        env = _ocr_env(s.ocr_languages, s.tesseract_cmd, st.session_state["ocr_env_nonce"])
        (st.success if env.ready else st.error)(env.message)
        if env.tesseract_path:
            st.caption(f"{env.version or 'Tesseract'} · `{env.tesseract_path}`")
        st.table(pd.DataFrame([{"language": lang, "configured": "yes" if lang in env.requested else "no",
                                "language data installed": "yes" if lang in env.installed else "NO"}
                               for lang in dict.fromkeys([*env.requested, *("eng", "urd")])]).set_index("language"))
        st.caption("OCR is only used for languages whose data is installed. English (`eng`) and Urdu (`urd`) both need "
                   "their `.traineddata` files; if one is missing OCR is blocked rather than guessing.")
        if st.button("Re-check Tesseract", key="ocr_recheck"):
            st.session_state["ocr_env_nonce"] += 1
            st.rerun()

        c1, c2, c3 = st.columns([2, 2, 1])
        name = c1.text_input("File name contains", key="ocr_name")
        queue_only = c2.checkbox("Only documents waiting in the review queue", key="ocr_queue")
        redo = c2.checkbox("Also redo documents OCR has already finished", key="ocr_redo",
                           help="Normally a document is OCR'd once per language setting. Tick this to run it again.")
        limit = int(c3.number_input("At most", 1, 500, 20, key="ocr_limit"))
        q = S.SearchQuery(name_text=name, processing_status="done", extraction_statuses=["scanned", "empty"],
                          ocr_statuses=["recommended", "failed", "not_run", *(["ok", "no_text"] if redo else [])],
                          review_statuses=["pending", "uncertain"] if queue_only else [])
        ids, total = S.matching_ids(ctx.db, q, limit=500)
        st.write(f"**{total:,}** document(s) have little or no readable text"
                 + (" and are waiting for review" if queue_only else "") + ". OCR is slow and less exact than normal text "
                 "extraction; it only runs on the documents chosen here.")
        names = {r["id"]: f"{r['file_name']}  ·  #{r['id']}" for r in S.search_documents(
            ctx.db, replace(q, sort_by="file_name", page_size=100)).rows}
        specific = st.multiselect("Choose specific documents (leave empty to take the first ones)", list(names),
                                  format_func=names.get, key="ocr_pick")
        chosen = specific or ids[:limit]
        st.caption(f"{len(chosen)} document(s) selected for OCR.")
        confirm = st.checkbox("I confirm I want to run OCR on the selected documents.", key="ocr_confirm")
        busy = block_if_running(ctx, "starting OCR")
        if st.button(f"Run OCR on {len(chosen)} document(s)", disabled=not (env.ready and chosen and confirm) or busy):
            if start_job(ctx, "OCR", lambda stop, progress: proc.run_ocr(chosen, force=redo, stop_event=stop, progress=progress)):
                st.rerun()
        if not env.ready:
            st.caption("The button stays disabled until Tesseract and every configured language are available.")

        recent = ctx.db.query(
            "SELECT file_name, ocr_status, ocr_languages, ocr_duration_ms, ocr_attempted_at, ocr_error FROM documents "
            "WHERE ocr_attempted_at IS NOT NULL ORDER BY ocr_attempted_at DESC LIMIT 20")
        if recent:
            st.markdown("**Recent OCR results**")
            st.dataframe(pd.DataFrame(recent).rename(columns={"ocr_duration_ms": "ms", "ocr_attempted_at": "attempted",
                                                              "ocr_languages": "languages", "ocr_error": "error"}),
                         hide_index=True, width="stretch")
            st.caption("`failed` documents are tried again the next time you select them. Failures keep the earlier classification.")


def _render_history(ctx: Ctx) -> None:
    st.subheader("Job history")
    jobs = ctx.db.list_jobs(15)
    if not jobs:
        st.info("No jobs have run yet.")
        return
    frame = pd.DataFrame(jobs)[["id", "kind", "mode", "status", "planned", "processed", "failed", "config_hash",
                                "started_at", "finished_at"]].rename(columns={"config_hash": "rules_version", "failed": "failed/mismatch"})
    st.dataframe(frame, hide_index=True, width="stretch")
    with st.expander("View the keyword rules a job used"):
        job_id = st.selectbox("Job", [j["id"] for j in jobs])
        job = next(j for j in jobs if j["id"] == job_id)
        snapshot = ctx.db.get_config_version(job["config_hash"]) if job["config_hash"] else None
        st.code(snapshot or "No snapshot recorded.", language="json")
