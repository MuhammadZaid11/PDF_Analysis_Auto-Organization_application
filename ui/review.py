"""Classification Review: human decisions with an audit trail, and what the decisions say about the rules.

The automated result is never changed. A decision is stored separately (who, when, the original result, the
new result and the rules version). Re-reviewing records a correction; undo reverts to the previous state; the
full history stays visible.
"""
from __future__ import annotations

import pandas as pd
import streamlit as st

from src import keyword_config as kc
from src import review_insights as RI
from src import review_service as RS
from src import search as S
from src.config import reviewer_names

from .common import Ctx, flash, loads, show_decision
from .explorer import STRENGTHS, preview_tab

QUEUE = {"Pending": ["pending"], "Uncertain": ["uncertain"], "Both": ["pending", "uncertain"]}


def _reset(key: str):
    def callback() -> None:
        st.session_state[key] = 1
    return callback


def _step(key: str, delta: int) -> None:
    st.session_state[key] = max(1, st.session_state.get(key, 1) + delta)


# ------------------------------------------------------------------ reviewer identity
def _reviewer(ctx: Ctx, allowed: list[str]) -> str | None:
    """Who is recording decisions. With a configured list only those names can be chosen."""
    if allowed:
        name = st.selectbox("Reviewer", [None, *allowed], key="reviewer_pick",
                            format_func=lambda n: "— choose your name —" if n is None else n)
        st.caption("Only names on the authorized reviewers list (Application Settings) can record decisions. "
                   "This identifies who decided for the audit trail; it is not a password login.")
        return name
    name = st.text_input("Your name", key="reviewer_name",
                         help="Recorded with every decision. Set an authorized reviewers list in Application Settings to restrict this.")
    st.caption("No authorized reviewers list is configured, so anyone who can open this dashboard can record decisions "
               "under any name. Set a list in Application Settings to restrict it.")
    return name.strip() or None


# ------------------------------------------------------------------ decision form (new decision or correction)
def _decision_form(ctx: Ctx, doc: dict, reviewer: str | None, allowed: list[str], key: str) -> None:
    categories = ctx.analysis.content_categories
    automated = doc["primary_category"]
    choices = [c for c in RS.CHOICES if c != "approve" or automated in categories]
    active = ctx.db.active_review(doc["id"])
    if active:
        st.info(f"This document already has a decision (**{active['decision']}**"
                f"{' · ' + active['chosen_category'] if active['chosen_category'] else ''}) recorded by "
                f"{active['reviewer']} on {active['created_at'][:16].replace('T', ' ')}. Saving now records a "
                "**correction**; the earlier decision stays in the history.")
    matched = [c for c in loads(doc["matched_categories"]) if c in categories]
    preferred = automated if automated in categories else (matched[0] if matched else categories[0])

    def label(choice: str) -> str:
        return RS.CHOICE_LABELS[choice] + (f": {automated}" if choice == "approve" else "")

    with st.form(f"review_form_{key}"):
        choice = st.radio("Decision", choices, index=None, format_func=label, key=f"rv_choice_{key}")
        category = st.selectbox("Category (used when the decision is *Relevant*)", categories,
                                index=categories.index(preferred), key=f"rv_cat_{key}")
        notes = st.text_area("Notes (optional)", key=f"rv_notes_{key}", max_chars=RS.MAX_NOTES)
        submitted = st.form_submit_button("Save decision", type="primary", disabled=reviewer is None)
    if reviewer is None:
        st.caption("Identify yourself above to record a decision.")
    if not submitted:
        return
    if choice is None:
        st.error("Choose a decision first.")
        return
    try:
        RS.submit_decision(ctx.db, doc_id=doc["id"], reviewer=reviewer or "", allowed=allowed, choice=choice,
                           category=category, valid_categories=categories, notes=notes)
    except (RS.ReviewNotAllowed, ValueError) as exc:
        st.error(str(exc))
        return
    flash("success", f"Saved: {doc['file_name']} → {RS.CHOICE_LABELS[choice].lower()}"
                     f"{' (' + (automated if choice == 'approve' else category) + ')' if choice in ('approve', 'relevant') else ''}.")
    st.rerun()


# ------------------------------------------------------------------ queue
def _queue_tab(ctx: Ctx, reviewer: str | None, allowed: list[str]) -> None:
    c1, c2, c3 = st.columns([2, 2, 2])
    which = c1.radio("Show", list(QUEUE), index=2, horizontal=True, key="rq_which", on_change=_reset("rq_page"))
    name = c2.text_input("File name contains", key="rq_name", on_change=_reset("rq_page"))
    strengths = c3.multiselect("Match strength", STRENGTHS, key="rq_str", on_change=_reset("rq_page"))
    st.session_state.setdefault("rq_page", 1)
    q = S.SearchQuery(name_text=name, strengths=strengths, review_statuses=QUEUE[which], processing_status="done",
                      sort_by="file_name", page=st.session_state["rq_page"], page_size=25)
    page = S.search_documents(ctx.db, q)
    st.session_state["rq_page"] = page.page
    st.write(f"**{page.total:,}** document(s) are waiting for a human decision. `REVIEW_REQUIRED` means a person must "
             "decide - it never means the document is irrelevant.")
    if page.total == 0:
        st.success("Nothing to review with these filters.")
        return
    st.dataframe(pd.DataFrame([{
        "ID": r["id"], "File": r["file_name"], "Department": r["department"], "Automated category": r["primary_category"],
        "Strength": r["match_strength"], "Score": r["classification_score"], "Review": r["review_status"],
        "Path": r["relative_path"]} for r in page.rows]), hide_index=True, width="stretch")
    n1, n2, n3 = st.columns([1, 1, 6])
    n1.button("◀ Previous", disabled=page.page <= 1, on_click=_step, args=("rq_page", -1), key="rq_prev")
    n2.button("Next ▶", disabled=page.page >= page.pages, on_click=_step, args=("rq_page", 1), key="rq_next")
    n3.caption(f"Page {page.page} of {page.pages} · {page.first}–{page.last} of {page.total:,}")

    labels = {r["id"]: f"{r['file_name']}  ·  {r['match_strength']}  ·  #{r['id']}" for r in page.rows}
    chosen = st.selectbox("Document to review", [None, *labels], key=f"rq_pick_{page.page}_{hash(tuple(labels))}",
                          format_func=lambda i: "— choose a document —" if i is None else labels[i])
    if chosen is None:
        st.caption("Choose a document to see why it was classified this way and to record a decision.")
        return
    doc = ctx.db.get_document(chosen)
    row = next(r for r in page.rows if r["id"] == chosen)
    _document_panel(ctx, doc, row)
    _decision_form(ctx, doc, reviewer, allowed, f"q{doc['id']}")


def _document_panel(ctx: Ctx, doc: dict, row: dict) -> None:
    st.subheader(doc["file_name"])
    st.caption(doc["relative_path"])
    why, view = st.tabs(["Why this result", "Page preview"])
    evidence = loads(doc["evidence"])
    with why:
        details = loads(doc["classification_details"])
        details = details if isinstance(details, dict) else {}
        show_decision(doc["match_strength"], details.get("rule"), doc["primary_category"], doc["classification_score"],
                      [doc["classification_reason"] or ""], details, evidence)
        for warning in loads(doc["warnings"]):
            st.warning(warning)
    with view:
        preview_tab(ctx, doc, row, evidence, S.SearchQuery(), None)


# ------------------------------------------------------------------ history
def _history_tab(ctx: Ctx, reviewer: str | None, allowed: list[str]) -> None:
    reviewers = [r["reviewer"] for r in ctx.db.query("SELECT DISTINCT reviewer FROM reviews ORDER BY reviewer")]
    if not reviewers:
        st.info("No review decisions have been recorded yet.")
        return
    c1, c2, c3 = st.columns(3)
    who = c1.selectbox("Reviewer", ["(anyone)", *reviewers], key="rh_who", on_change=_reset("rh_page"))
    actions = c2.multiselect("Action", ["decision", "approve", "correction", "undo"], key="rh_actions", on_change=_reset("rh_page"))
    include_voided = c3.checkbox("Include undone / superseded", value=True, key="rh_voided", on_change=_reset("rh_page"))
    st.session_state.setdefault("rh_page", 1)
    size = 25
    rows, total = RS.list_events(ctx.db, reviewer="" if who == "(anyone)" else who, actions=actions,
                                 include_voided=include_voided, limit=size, offset=(st.session_state["rh_page"] - 1) * size)
    pages = max(1, -(-total // size))
    if st.session_state["rh_page"] > pages:
        st.session_state["rh_page"] = pages
    if not rows:
        st.info("No events match.")
        return
    frame = pd.DataFrame(rows).rename(columns={"created_at": "when (UTC)", "file_name": "file", "chosen_category": "chosen",
                                               "previous_category": "before", "new_category": "after",
                                               "automated_category": "automated", "config_hash": "rules version"})
    st.dataframe(frame.drop(columns=["document_id"]), hide_index=True, width="stretch")
    n1, n2, n3 = st.columns([1, 1, 6])
    n1.button("◀ Previous", disabled=st.session_state["rh_page"] <= 1, on_click=_step, args=("rh_page", -1), key="rh_prev")
    n2.button("Next ▶", disabled=st.session_state["rh_page"] >= pages, on_click=_step, args=("rh_page", 1), key="rh_next")
    n3.caption(f"Page {st.session_state['rh_page']} of {pages} · {total:,} event(s). Times are UTC.")

    active = {r["id"]: f"#{r['id']} · {r['file_name']} · {r['decision']} · {r['reviewer']}"
              for r in rows if not r["voided_at"] and r["action"] != "undo"}
    if not active:
        st.caption("No undo-able decisions on this page.")
        return
    st.subheader("Undo or correct a decision")
    picked = st.selectbox("Decision", [None, *active], key=f"rh_pick_{st.session_state['rh_page']}",
                          format_func=lambda i: "— choose a decision —" if i is None else active[i])
    if picked is None:
        return
    event = next(r for r in rows if r["id"] == picked)
    doc = ctx.db.get_document(event["document_id"])
    with st.form(f"undo_form_{picked}"):
        reason = st.text_input("Reason for undoing (optional)")
        sure = st.checkbox("Yes, undo this decision. The document returns to its previous state and the undo is recorded.")
        undo = st.form_submit_button("↩ Undo decision", disabled=reviewer is None)
    if undo:
        if not sure:
            st.error("Tick the confirmation box to undo.")
        else:
            try:
                RS.undo_decision(ctx.db, review_id=picked, reviewer=reviewer or "", allowed=allowed, reason=reason)
            except (RS.ReviewNotAllowed, ValueError) as exc:
                st.error(str(exc))
            else:
                flash("success", f"Undid decision #{picked}. It remains visible in the history.")
                st.rerun()
    st.markdown("**Or record a correction** (the earlier decision is kept and marked as superseded):")
    _decision_form(ctx, doc, reviewer, allowed, f"h{picked}")


# ------------------------------------------------------------------ insights
def _insights_tab(ctx: Ctx) -> None:
    summary = RI.quality_summary(ctx.db)
    if summary["reviewed"] == 0:
        st.info("Insights appear after people have decided some documents (Review queue). Nothing is estimated "
                "from unreviewed documents.")
        return
    st.warning(summary["caveat"])
    m = st.columns(4)
    m[0].metric("Documents decided by people", f"{summary['reviewed']:,}")
    m[1].metric("Marked uncertain", f"{summary['uncertain']:,}")
    m[2].metric("Rules had assigned a category", f"{summary['assigned_by_rules']:,}")
    share = summary["agreement_share"]
    m[3].metric("Of those, confirmed by the reviewer", "—" if share is None else f"{share:.0%}",
                help=f"{summary['agreed']} of {summary['assigned_by_rules']} reviewed documents. Reviewed sample only.")
    st.caption(f"{summary['resolved_from_review_required']} reviewed document(s) were sent to review by the rules and "
               "then resolved by a person; they are not counted as errors.")
    if summary["by_category"]:
        st.subheader("Agreement by category (reviewed documents only)")
        st.dataframe(pd.DataFrame(summary["by_category"]), hide_index=True, width="stretch")

    cats = ["(all)", *ctx.analysis.content_categories]
    pick = st.selectbox("Category", cats, key="ri_cat")
    category = None if pick == "(all)" else pick
    left, right = st.columns(2)
    with left:
        st.subheader("False positives")
        st.caption("The rules assigned the category; the reviewer did not confirm it.")
        fp = RI.error_examples(ctx.db, "false_positive", category)
        st.dataframe(pd.DataFrame(fp), hide_index=True, width="stretch") if fp else st.info("None among reviewed documents.")
    with right:
        st.subheader("False negatives")
        st.caption("The reviewer chose the category; the rules did not assign it.")
        fn = RI.error_examples(ctx.db, "false_negative", category)
        st.dataframe(pd.DataFrame(fn), hide_index=True, width="stretch") if fn else st.info("None among reviewed documents.")

    st.subheader("Keywords in reviewed documents")
    stats = RI.keyword_stats(ctx.db)
    if category:
        stats = [s for s in stats if s["category"] == category]
    if stats:
        st.dataframe(pd.DataFrame(stats), hide_index=True, width="stretch")
        st.caption("A keyword that often appears in rejected documents is worth a look: lower its weight, require more "
                   "keywords, or add a negative keyword. Appearing in a rejected document does not prove it caused the mistake.")
    else:
        st.caption("No keyword statistics yet.")
    _suggestions(ctx, category)


def _suggestions(ctx: Ctx, category: str | None) -> None:
    st.subheader("Suggested keyword and synonym improvements")
    st.caption("Candidates come from documents reviewers put in a category that the rules did not assign. Suggestions are "
               "only added to the **draft** in Keyword Management; nothing is saved and no document is reclassified "
               "unless you save the rules and re-analyze.")
    if category is None:
        st.info("Choose a category above to look for suggestions.")
        return
    key = f"ri_suggest_{category}"
    if st.button(f"Analyze reviewed documents for {category}",
                 help="Reads up to 80 reviewed PDFs from the source folder (read-only) for this analysis only. "
                      "Nothing is stored or logged."):
        bar = st.progress(0.0, text="Reading reviewed PDFs…")
        result = RI.suggest_terms(ctx.db, ctx.analysis, ctx.settings.source_dir, category,
                                  progress=lambda n, t: bar.progress(n / max(t, 1), text=f"Reading… {n}/{t}"))
        bar.empty()
        st.session_state[key] = (ctx.analysis.content_hash, result)
    saved = st.session_state.get(key)
    if not saved:
        return
    version, result = saved
    if version != ctx.analysis.content_hash:
        st.warning("The rules changed since this analysis. Run it again for current suggestions.")
        return
    for note in result.notes:
        st.info(note)
    if result.unreadable:
        st.warning(f"{result.unreadable} reviewed PDF(s) could not be read.")
    if not result.suggestions:
        return
    st.caption(f"Read {result.target_read} document(s) in this category and {result.other_read} other reviewed document(s).")
    options = {f"{s.term}  ({'spelling variant of “' + s.similar_to + '”' if s.kind == 'variant' else 'new keyword'}; "
               f"{s.description})": s for s in result.suggestions}
    chosen = st.multiselect("Suggestions to add to the draft", list(options), key=f"{key}_pick")
    if st.button("Add selected to the draft rules", disabled=not chosen, key=f"{key}_add"):
        _add_to_draft(ctx, category, [options[c] for c in chosen])


def _add_to_draft(ctx: Ctx, category: str, picked: list[RI.TermSuggestion]) -> None:
    from .keywords import _reset_draft  # the draft lives in the Keyword Management session state
    if "kw_draft" not in st.session_state:
        _reset_draft(ctx)
    draft = st.session_state["kw_draft"]
    added, skipped = 0, []
    for s in picked:
        if s.kind == "variant" and s.similar_to:
            ok = kc.add_alias(draft, category, s.similar_to, s.term)
        else:
            ok = bool(kc.add_keywords(draft, category, s.term)[0])
        added += ok
        if not ok:
            skipped.append(s.term)
    st.session_state["kw_rev"] = st.session_state.get("kw_rev", 0) + 1
    message = (f"Added {added} suggestion(s) to the draft rules. Nothing is saved yet: open **Keyword Management**, "
               "review the changes and press *Save changes*. Documents are not reclassified until you re-analyze.")
    flash("success", message)
    if skipped:
        flash("warning", "Already present or not addable, skipped: " + ", ".join(skipped))
    st.rerun()


# ------------------------------------------------------------------ page
def render(ctx: Ctx) -> None:
    st.header("Classification Review")
    st.caption("The automated result is always kept. Your decision is stored separately with your name, a timestamp, the "
               "original result and the rules version, and can be corrected or undone.")
    allowed = reviewer_names(ctx.settings.authorized_reviewers)
    reviewer = _reviewer(ctx, allowed)
    queue, history, insights = st.tabs(["Review queue", "Decision history", "Rule insights"])
    with queue:
        _queue_tab(ctx, reviewer, allowed)
    with history:
        _history_tab(ctx, reviewer, allowed)
    with insights:
        _insights_tab(ctx)
