"""Document Explorer: search, filter, sort, paginate, inspect and preview documents.

Only one page of results is read from the database at a time, and only the document being inspected is
rendered. PDFs are opened read-only by document id (never by a typed path).
"""
from __future__ import annotations

from dataclasses import replace
from datetime import date
from pathlib import Path

import pandas as pd
import streamlit as st

from src import search as S
from src.pdf_preview import (
    PagePreview, UnsafePathError, highlight_terms, query_words, render_page, resolve_document_path,
)

from .common import Ctx, format_mtime, loads, md_snippet, open_pdf_button, plain_snippet, show_decision

LIVE = "live"
SCOPES = {
    "Keywords & evidence snippets": S.SCOPE_EVIDENCE,
    "Stored page text": S.SCOPE_PAGES,
    "Inside the PDFs now (slow)": LIVE,
}
SCOPE_HELP = (
    "**Keywords & evidence snippets** - always available; searches the matched keywords and the evidence excerpts "
    "the classifier saved (substring match).\n\n"
    "**Stored page text** - whole-word full-text search over page text; only for documents analyzed while "
    "*Store page text for search* was enabled in Application Settings.\n\n"
    "**Inside the PDFs now** - reads the filtered PDFs from disk (read-only) for this search only; limited to a "
    "maximum number of documents. Nothing is stored."
)
SORT_LABELS = {
    "relevance": "Relevance (text searches)", "file_name": "File name", "path": "Path", "department": "Department",
    "category": "Final category", "match_strength": "Match strength", "score": "Rule-based score",
    "review_status": "Review status", "processing_status": "Processing status", "pages": "Page count",
    "modified": "File modified", "pdf_created": "PDF created", "processed": "Processed at",
}
ANY = "(any)"
DATE_MIN, DATE_MAX = date(1990, 1, 1), date(2100, 12, 31)
STRENGTHS = ["strong", "weak", "ambiguous", "unmatched", "error"]
FORM_KEYS = ["xf_name", "xf_text", "xf_scope", "xf_exact", "xf_cats", "xf_str", "xf_dept", "xf_proc", "xf_rev", "xf_ext",
             "xf_ocr", "xf_dup", "xf_mf", "xf_mt", "xf_cf", "xf_ct", "xf_livemax"]


# ------------------------------------------------------------------ state helpers
def _reset_page() -> None:
    st.session_state["xf_page"] = 1


def _step(delta: int) -> None:
    st.session_state["xf_page"] = max(1, st.session_state.get("xf_page", 1) + delta)


def _clear() -> None:
    for key in FORM_KEYS:
        st.session_state.pop(key, None)
    for key in ("explorer_q", "explorer_scope", "explorer_live", "explorer_live_info"):
        st.session_state.pop(key, None)
    st.session_state["xf_page"] = 1


def _none(value: str) -> str | None:
    return None if value == ANY else value


# ------------------------------------------------------------------ filter form
def _filter_form(ctx: Ctx) -> None:
    categories = sorted(set(S.distinct_values(ctx.db, "final_category")) | set(ctx.analysis.categories if ctx.analysis else []))
    departments = S.distinct_values(ctx.db, "department")
    indexed = ctx.db.count_indexed_documents()

    with st.form("xf_form"):
        c1, c2 = st.columns(2)
        name_text = c1.text_input("File name, path or PDF title contains", key="xf_name", placeholder="e.g. budget 2024")
        text = c2.text_input("Text to find", key="xf_text", placeholder="e.g. development scheme")
        s1, s2 = st.columns([4, 1])
        scope_label = s1.radio("Search the text in", list(SCOPES), key="xf_scope", horizontal=True, help=SCOPE_HELP)
        exact = s2.checkbox("Exact phrase", key="xf_exact",
                            help="Words must appear together and in order. Otherwise all words must appear (same page).")
        f1, f2, f3 = st.columns(3)
        cats = f1.multiselect("Final category", categories, key="xf_cats",
                              help="The category used for reports and copying: a human decision overrides the automated one.")
        strengths = f2.multiselect("Match strength", STRENGTHS, key="xf_str")
        depts = f3.multiselect("Department (top-level folder)", departments, key="xf_dept")
        g = st.columns(5)
        proc = g[0].selectbox("Processing status", [ANY, "done", "pending", "processing", "failed", "missing"], key="xf_proc")
        rev = g[1].selectbox("Review status", [ANY, "not_required", "pending", "relevant", "not_relevant", "uncertain"], key="xf_rev")
        ext = g[2].selectbox("Extraction", [ANY, "ok", "empty", "scanned", "password", "corrupted", "unsupported", "error"], key="xf_ext")
        ocr = g[3].selectbox("OCR", [ANY, "not_run", "recommended", "ok", "no_text", "failed"], key="xf_ocr")
        dup = g[4].selectbox("Duplicate", [ANY, "unique", "original", "duplicate"], key="xf_dup")
        d = st.columns(4)
        mod_from = d[0].date_input("File modified from", value=None, key="xf_mf", min_value=DATE_MIN, max_value=DATE_MAX)
        mod_to = d[1].date_input("File modified to", value=None, key="xf_mt", min_value=DATE_MIN, max_value=DATE_MAX)
        cre_from = d[2].date_input("PDF created from", value=None, key="xf_cf", min_value=DATE_MIN, max_value=DATE_MAX,
                                   help="Uses the creation date stored inside the PDF; documents without one are excluded.")
        cre_to = d[3].date_input("PDF created to", value=None, key="xf_ct", min_value=DATE_MIN, max_value=DATE_MAX)
        live_max = st.number_input("Maximum documents for an in-PDF search", min_value=10, max_value=1000, value=200,
                                   step=10, key="xf_livemax")
        b1, _ = st.columns([1, 5])
        submitted = b1.form_submit_button("🔎 Search", type="primary")
    st.button("Clear filters", on_click=_clear)
    if indexed == 0:
        st.caption("Page text has not been stored for any document, so *Stored page text* search is empty. "
                   "Turn on *Store page text for search* in Application Settings, then re-analyze.")
    else:
        st.caption(f"Page text is stored for {indexed:,} document(s).")

    if not submitted:
        return
    for label, lo, hi in (("File modified", mod_from, mod_to), ("PDF created", cre_from, cre_to)):
        if lo and hi and lo > hi:
            st.error(f"{label}: the start date is after the end date.")
            return
    scope = SCOPES[scope_label]
    query = S.SearchQuery(
        name_text=name_text, text=text, text_scope=S.SCOPE_EVIDENCE if scope == LIVE else scope, exact_phrase=exact,
        categories=cats, strengths=strengths, departments=depts, processing_status=_none(proc), review_status=_none(rev),
        extraction_status=_none(ext), ocr_status=_none(ocr), duplicate_status=_none(dup), modified_from=mod_from,
        modified_to=mod_to, created_from=cre_from, created_to=cre_to,
    )
    st.session_state.update(explorer_q=query, explorer_scope=scope)
    st.session_state.pop("explorer_live", None)
    st.session_state.pop("explorer_live_info", None)
    _reset_page()
    if scope != LIVE:
        return
    if not query.has_text:
        st.warning("Enter the text to look for before searching inside the PDFs.")
        return
    bar = st.progress(0.0, text="Reading PDFs (read-only)…")
    result = S.live_scan(ctx.db, query, ctx.settings.source_dir, max_docs=int(live_max),
                         progress=lambda n, total: bar.progress(n / max(total, 1), text=f"Reading PDFs… {n}/{total}"))
    bar.empty()
    st.session_state["explorer_live"] = result.hits
    st.session_state["explorer_live_info"] = result


# ------------------------------------------------------------------ results
def _live_summary() -> None:
    info = st.session_state.get("explorer_live_info")
    if info is None:
        return
    text = f"Read {info.scanned:,} PDF(s); {len(info.hits):,} contain the text."
    if info.truncated:
        st.warning(text + " More documents matched the filters than the limit allows, so some were **not** read. "
                          "Add filters or raise the limit.")
    else:
        st.caption(text)
    if info.unreadable or info.skipped:
        st.warning(f"{info.unreadable} PDF(s) could not be read and {info.skipped} were skipped "
                   "(missing or outside the source folder).")


def _results_table(page: S.SearchPage) -> None:
    show_hits = page.text_mode is not None
    records = []
    for r in page.rows:
        rec = {
            "ID": r["id"], "File": r["file_name"], "Department": r["department"],
            "Final category": r["final_category"] or "—", "Strength": r["match_strength"] or "—",
            "Score": r["classification_score"], "Review": r["review_status"], "Status": r["processing_status"],
            "Pages": r["page_count"],
        }
        if show_hits:
            listed = r.get("hit_pages_list", [])
            rec["Matching pages"] = ", ".join(map(str, listed)) + (" …" if r.get("hit_pages", 0) > len(listed) else "")
            snip = r.get("snippets") or []
            rec["Snippet"] = plain_snippet(snip[0]["snippet"]) if snip else ""
        rec["Modified"] = format_mtime(r["modified_time"])
        rec["Path"] = r["relative_path"]
        records.append(rec)
    st.dataframe(pd.DataFrame(records), hide_index=True, width="stretch", height=min(40 + 35 * len(records), 620))


@st.cache_data(max_entries=24, ttl=600, show_spinner=False)
def _cached_render(path: str, mtime_ns: int, page_no: int, terms: tuple[str, ...]) -> PagePreview:
    return render_page(Path(path), page_no, list(terms))


def preview_tab(ctx: Ctx, doc: dict, row: dict, evidence: list[dict], q: S.SearchQuery, scope: str | None) -> None:
    if doc["processing_status"] == "missing":
        st.warning("This file was not found in the last inventory refresh. Results are kept, but it cannot be previewed.")
    try:
        path = resolve_document_path(ctx.db, doc["id"], ctx.settings.source_dir)
    except UnsafePathError as exc:
        st.error(str(exc))
        return
    page_count = doc["page_count"] or 1
    hits = list(row.get("hit_pages_list") or [])
    ev_pages = sorted({e["page"] for e in evidence if e.get("page")})
    default = (hits or ev_pages or [1])[0]
    c1, c2 = st.columns([1, 3])
    page_no = c1.number_input("Page", 1, max(page_count, 1), min(default, page_count), key=f"xf_pg_{doc['id']}")
    highlight = c2.checkbox("Highlight matched keywords and search words", value=True, key=f"xf_hl_{doc['id']}")
    if hits:
        st.caption("Pages matching your search: " + ", ".join(map(str, hits)))
    if ev_pages:
        st.caption("Pages with classification evidence: " + ", ".join(map(str, ev_pages)))
    extra = query_words(q.text, q.exact_phrase) if scope is not None and q.has_text else []
    terms = tuple(highlight_terms(evidence, ctx.analysis, extra)) if highlight else ()
    preview = _cached_render(str(path), path.stat().st_mtime_ns, int(page_no), terms)
    if preview.error:
        st.error(preview.error)
    else:
        st.image(preview.png, width="stretch", caption=f"Page {preview.page_no} of {preview.page_count}")
        if preview.highlighted_terms:
            st.caption(f"{preview.highlight_count} highlight(s): " + ", ".join(f"“{t}”" for t in preview.highlighted_terms))
        if preview.note:
            st.info(preview.note)
    st.caption("The preview is an in-memory image. The original PDF is opened read-only and never changed.")
    open_pdf_button(ctx, doc["id"], f"xf_open_{doc['id']}")


def _status_tab(doc: dict) -> None:
    items = [
        ("Source path", doc["source_path"]), ("Department", doc["department"]), ("Pages", doc["page_count"]),
        ("File size (bytes)", doc["file_size"]), ("File modified", format_mtime(doc["modified_time"])),
        ("PDF title", doc["pdf_title"]), ("PDF created", doc["pdf_created"]), ("SHA-256", doc["sha256"]),
        ("Processing status", doc["processing_status"]), ("Processed at", doc["processed_at"]),
        ("Processing time (ms)", doc["processing_ms"]), ("Extraction", doc["extraction_status"]),
        ("Text characters", doc["text_length"]), ("Text source", doc["text_source"]),
        ("OCR status", doc["ocr_status"]), ("OCR languages", doc["ocr_languages"]), ("OCR time (ms)", doc["ocr_duration_ms"]),
        ("OCR error", doc["ocr_error"]), ("Rules version used", doc["config_hash"]),
        ("Duplicate status", doc["duplicate_status"]), ("Duplicate of document", doc["duplicate_of"]),
        ("Copy status", doc["copy_status"]), ("Destination", doc["destination_path"]),
        ("Copy verified", "yes" if doc["copy_verified_hash"] else "no"),
    ]
    frame = pd.DataFrame([(k, "" if v is None else str(v)) for k, v in items], columns=["Field", "Value"])
    st.dataframe(frame, hide_index=True, width="stretch")
    for warning in loads(doc["warnings"]):
        st.warning(warning)
    if doc["error_details"]:
        st.error(doc["error_details"])


def _detail(ctx: Ctx, row: dict, q: S.SearchQuery, scope: str | None) -> None:
    doc = ctx.db.get_document(row["id"])
    if doc is None:
        st.warning("That document no longer exists.")
        return
    evidence = loads(doc["evidence"])
    st.subheader(doc["file_name"])
    st.caption(doc["relative_path"])
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Final category", row["final_category"] or "—")
    c2.metric("Automated category", doc["primary_category"] or "—")
    c3.metric("Match strength", doc["match_strength"] or "—")
    c4.metric("Review", doc["review_status"])
    names = ["Preview", "Classification", "File & status", "Review history"]
    snippets = row.get("snippets") or []
    if snippets:
        names.insert(1, "Search matches")
    tabs = dict(zip(names, st.tabs(names)))
    with tabs["Preview"]:
        preview_tab(ctx, doc, row, evidence, q, scope)
    if snippets:
        with tabs["Search matches"]:
            st.caption(f"{row.get('hit_pages', len(snippets))} matching page(s); first excerpts shown.")
            for s in snippets:
                st.markdown(f"**Page {s['page']}**  \n{md_snippet(s['snippet'])}")
    with tabs["Classification"]:
        details = loads(doc["classification_details"])
        show_decision(doc["match_strength"], (details or {}).get("rule") if isinstance(details, dict) else None,
                      doc["primary_category"], doc["classification_score"], [doc["classification_reason"] or ""],
                      details if isinstance(details, dict) else {}, evidence)
    with tabs["File & status"]:
        _status_tab(doc)
    with tabs["Review history"]:
        history = ctx.db.reviews_for(doc["id"])
        if history:
            st.dataframe(pd.DataFrame(history).drop(columns=["document_id"], errors="ignore"), hide_index=True, width="stretch")
        else:
            st.info("No human review decisions have been recorded for this document.")


# ------------------------------------------------------------------ page
def render(ctx: Ctx) -> None:
    st.header("Document Explorer")
    st.caption("Find documents by name, category, status, date or content; see why they were classified and preview "
               "the matching page. Results load one page at a time.")
    if ctx.db.stats()["total"] == 0:
        st.info("There are no documents yet. Open **Document Inventory** and press *Refresh Inventory* first.")
        return
    _filter_form(ctx)

    q: S.SearchQuery = st.session_state.get("explorer_q") or S.SearchQuery()
    scope = st.session_state.get("explorer_scope")
    st.session_state.setdefault("xf_page", 1)

    s1, s2, s3 = st.columns([2, 1, 1])
    sort_by = s1.selectbox("Sort by", list(SORT_LABELS), format_func=SORT_LABELS.get, key="xf_sort", on_change=_reset_page)
    descending = s2.checkbox("Descending", key="xf_desc", on_change=_reset_page)
    size = s3.selectbox("Results per page", S.PAGE_SIZES, index=1, key="xf_size", on_change=_reset_page)
    q = replace(q, sort_by=sort_by, descending=descending, page=st.session_state["xf_page"], page_size=size)

    live_hits = None
    if scope == LIVE and q.has_text:
        live_hits = st.session_state.get("explorer_live")
        if live_hits is None:
            st.info("Press **Search** to read the PDFs for this text.")
            return
        _live_summary()
    page = S.search_documents(ctx.db, q, live_hits=live_hits)
    st.session_state["xf_page"] = page.page

    for note in page.notes:
        st.info(note)
    if page.total == 0:
        st.warning("No documents match. Try fewer filters, other words, or a different *Search the text in* option.")
        return
    mode = {"pages": "stored page text", "evidence": "keywords and evidence snippets", "live": "the PDFs"}.get(page.text_mode or "")
    st.markdown(f"**{page.total:,}** document(s) · showing {page.first:,}–{page.last:,}"
                + (f" · text searched in {mode}" if mode else ""))
    _results_table(page)

    n1, n2, n3 = st.columns([1, 1, 6])
    n1.button("◀ Previous", disabled=page.page <= 1, on_click=_step, args=(-1,), key="xf_prev")
    n2.button("Next ▶", disabled=page.page >= page.pages, on_click=_step, args=(1,), key="xf_next")
    n3.caption(f"Page {page.page} of {page.pages}")

    labels = {r["id"]: f"{r['file_name']}  ·  {r['department']}  ·  #{r['id']}" for r in page.rows}
    signature = f"{page.page}_{hash(tuple(labels))}"
    chosen = st.selectbox("Inspect a document from this page", [None, *labels], key=f"xf_pick_{signature}",
                          format_func=lambda i: "— choose a document —" if i is None else labels[i])
    if chosen is None:
        st.caption("Choose a document to see its classification evidence, file details and a page preview.")
        return
    _detail(ctx, next(r for r in page.rows if r["id"] == chosen), q, scope if live_hits is not None or q.has_text else None)
