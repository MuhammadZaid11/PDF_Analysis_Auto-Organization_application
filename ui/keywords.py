"""Keyword Management page: edit categories and keywords, preview, save, import, export, recover."""
from __future__ import annotations

import pandas as pd
import streamlit as st

from src import keyword_config as kc
from src.classifier import STRENGTH_HELP, Classifier
from src.config import SYSTEM_CATEGORIES, ConfigError
from src.settings_store import backup_dir

from .common import Ctx, flash, show_decision


# ------------------------------------------------------------------ draft state
def _reset_draft(ctx: Ctx) -> None:
    st.session_state["kw_draft"] = kc.draft_from_config(ctx.analysis)
    st.session_state["kw_base"] = ctx.analysis.content_hash
    st.session_state["kw_renames"] = []
    st.session_state["kw_rev"] = st.session_state.get("kw_rev", 0) + 1


def _bump() -> None:
    st.session_state["kw_rev"] += 1


def _changed(ctx: Ctx, action) -> None:
    """Run an edit on the draft, show any error, and refresh the page on success."""
    try:
        action()
    except ValueError as exc:
        st.error(str(exc))
    else:
        _bump()
        st.rerun()


# ------------------------------------------------------------------ recovery when the rules file is broken
def _render_recovery(ctx: Ctx) -> None:
    st.error("The saved keyword rules (`word_analysis.json`) cannot be used. No rules are applied until this is fixed - "
             "the application never falls back to hidden defaults.")
    for problem in ctx.analysis_problems:
        st.write(f"- {problem}")
    path = ctx.settings.word_analysis_file
    floor = ctx.settings.min_keyword_matches
    st.write(f"Rules file: `{path}`")
    st.subheader("Recovery options")
    st.markdown("**A. Fix the file yourself** in a text editor, then check it again.")
    st.button("Check the file again")

    st.markdown("**B. Restore a valid earlier version**")
    backups = kc.valid_backups(path, backup_dir(ctx.store_path), floor)
    if backups:
        choice = st.selectbox("Valid backups (newest first)", backups, format_func=lambda p: p.name)
        ok = st.checkbox("Replace the current file with this backup (the broken file is kept next to it as *.broken_*)")
        if st.button("Restore backup", disabled=not ok):
            try:
                kc.restore_backup(path, choice, floor=floor)
                flash("success", f"Restored {choice.name}.")
                st.rerun()
            except (ConfigError, OSError) as exc:
                st.error(str(exc))
    else:
        st.caption("No valid backups found.")

    st.markdown("**C. Import a configuration from a JSON file**")
    upload = st.file_uploader("Choose a keyword configuration (.json)", type=["json"], key="kw_recover_upload")
    if upload is not None:
        try:
            draft = kc.import_draft(upload.getvalue(), floor)
        except ConfigError as exc:
            st.error("This file is not valid, so nothing was changed:")
            for problem in exc.problems:
                st.write(f"- {problem}")
        else:
            st.success(f"Valid: {len(draft['categories'])} categories.")
            ok = st.checkbox("Use this file as the keyword rules", key="kw_recover_confirm")
            if st.button("Save imported rules", disabled=not ok):
                try:
                    kc.save_draft(draft, path, floor=floor, backup_dir=backup_dir(ctx.store_path), overwrite=True)
                    flash("success", "Imported and saved.")
                    st.rerun()
                except (ConfigError, OSError) as exc:
                    st.error(str(exc))


# ------------------------------------------------------------------ tabs
def _tab_categories(ctx: Ctx, draft: dict) -> None:
    rev = st.session_state["kw_rev"]
    cats = list(draft["categories"])
    if "kw_cat_next" in st.session_state:
        st.session_state["kw_cat"] = st.session_state.pop("kw_cat_next")
    if st.session_state.get("kw_cat") not in cats:
        st.session_state["kw_cat"] = cats[0]

    left, right = st.columns([1, 2.4])
    with left:
        st.selectbox("Category", cats, key="kw_cat")
        overview = pd.DataFrame([{"category": n, "keywords": len(c["keywords"]),
                                  "type": "system" if n in SYSTEM_CATEGORIES else ""} for n, c in draft["categories"].items()])
        st.dataframe(overview, hide_index=True, width="stretch")
        with st.form(f"kw_add_category_{rev}", clear_on_submit=True):
            st.markdown("**Add a category**")
            new_name = st.text_input("Name (letters, digits, _ or -)")
            new_desc = st.text_input("Description (optional)")
            if st.form_submit_button("Add category"):
                try:
                    created = kc.add_category(draft, new_name, new_desc)
                except ValueError as exc:
                    st.error(str(exc))
                else:
                    st.session_state["kw_cat_next"] = created
                    flash("info", f"Category {created} added to the draft. Add at least one keyword, then save.")
                    _bump()
                    st.rerun()

    with right:
        name = st.session_state["kw_cat"]
        cat = draft["categories"][name]
        if name in SYSTEM_CATEGORIES:
            st.subheader(name)
            st.info(f"{name} is a system category. It has no keywords and cannot be renamed or deleted. "
                    + ("Documents without enough evidence, with ambiguous matches or without any keyword match land here "
                       "for a human decision - they are never declared irrelevant." if name == "REVIEW_REQUIRED" else
                       "Documents that could not be processed (corrupted, password-protected...) are reported here and never copied."))
            return
        st.subheader(name)

        with st.form(f"kw_meta_{rev}_{name}"):
            description = st.text_input("Description", cat["description"])
            weight = st.number_input("Category weight", min_value=0.01, value=float(cat["weight"]), step=0.1,
                                     help="Multiplies the score of this category when ranking categories.")
            exclusions = st.text_area("Exclusion phrases (one per line)", "\n".join(cat["exclusions"]),
                                      help="If any of these phrases appears in a document, this category is switched off for it.")
            cat_min = st.number_input("Minimum distinct keywords for this category (0 = use the global value)", 0, 50,
                                      int(cat.get("minimum_keyword_matches") or 0))
            if st.form_submit_button("Apply category settings"):
                _changed(ctx, lambda: kc.update_category(draft, name, description=description, weight=weight,
                                                         exclusions=exclusions.splitlines(),
                                                         minimum_keyword_matches=int(cat_min) or None))

        st.markdown("**Keywords and phrases**")
        rows = pd.DataFrame([{"term": k["term"], "weight": k["weight"], "aliases": ", ".join(k["aliases"]),
                              "variants": ", ".join(k.get("variants", [])), "case_sensitive": bool(k.get("case_sensitive"))}
                             for k in cat["keywords"]], columns=["term", "weight", "aliases", "variants", "case_sensitive"])
        edited = st.data_editor(
            rows, num_rows="dynamic", width="stretch", key=f"kw_editor_{rev}_{name}", hide_index=True,
            column_config={
                "term": st.column_config.TextColumn("Keyword or phrase", required=True),
                "weight": st.column_config.NumberColumn("Weight", min_value=0.01, default=1.0, step=0.1),
                "aliases": st.column_config.TextColumn("Synonyms / aliases (comma separated)"),
                "variants": st.column_config.TextColumn("Spelling variants (comma separated)",
                                                        help="e.g. organisation, organization"),
                "case_sensitive": st.column_config.CheckboxColumn("Match case", default=False,
                                                                  help="Only count the exact capitalization (useful for acronyms)."),
            })
        st.caption("Edit cells directly, add rows at the bottom, or select a row and press Delete to remove it. "
                   "Then press the button below.")
        if st.button("Apply keyword edits to draft", key=f"kw_apply_{rev}_{name}"):
            records = edited.astype(object).where(edited.notna(), None).to_dict("records")
            errors = kc.set_keywords(draft, name, records)
            if errors:
                for e in errors:
                    st.error(e)
            else:
                _bump()
                st.rerun()

        bulk = st.text_area("Add several keywords at once (one per line)", key=f"kw_bulk_{rev}_{name}", height=110)
        if st.button("Add these keywords", key=f"kw_bulk_btn_{rev}_{name}"):
            if not bulk.strip():
                st.warning("Type or paste at least one keyword.")
            else:
                added, skipped = kc.add_keywords(draft, name, bulk)
                if added:
                    flash("success", f"Added {len(added)} keyword(s) to the draft: {', '.join(added)}")
                if skipped:
                    flash("warning", f"Skipped {len(skipped)} duplicate(s): {', '.join(skipped)}")
                if not added and not skipped:
                    flash("warning", "Nothing to add.")
                _bump()
                st.rerun()

        with st.expander(f"Negative keywords ({len(cat.get('negative_keywords', []))}) - lower the score of this category"):
            st.caption("When one of these appears, its weight is SUBTRACTED from the score of this category. Use it for "
                       "phrases that look relevant but are not. (Exclusion phrases above switch the category off completely.)")
            neg_rows = pd.DataFrame([{"term": k["term"], "weight": k["weight"], "aliases": ", ".join(k["aliases"]),
                                      "variants": ", ".join(k.get("variants", []))}
                                     for k in cat.get("negative_keywords", [])],
                                    columns=["term", "weight", "aliases", "variants"])
            neg_edited = st.data_editor(
                neg_rows, num_rows="dynamic", width="stretch", key=f"kw_neg_editor_{rev}_{name}", hide_index=True,
                column_config={"term": st.column_config.TextColumn("Negative keyword", required=True),
                               "weight": st.column_config.NumberColumn("Penalty", min_value=0.01, default=1.0, step=0.1),
                               "aliases": st.column_config.TextColumn("Synonyms (comma separated)"),
                               "variants": st.column_config.TextColumn("Spelling variants (comma separated)")})
            if st.button("Apply negative keywords to draft", key=f"kw_neg_apply_{rev}_{name}"):
                errors = kc.set_negative_keywords(
                    draft, name, neg_edited.astype(object).where(neg_edited.notna(), None).to_dict("records"))
                if errors:
                    for e in errors:
                        st.error(e)
                else:
                    _bump()
                    st.rerun()

        st.markdown("**Rename**")
        r1, r2 = st.columns([3, 1])
        new_name = r1.text_input("New name", key=f"kw_rename_{rev}_{name}", label_visibility="collapsed",
                                 placeholder="New category name")
        if r2.button("Rename", key=f"kw_rename_btn_{rev}_{name}"):
            def do_rename():
                created = kc.rename_category(draft, name, new_name)
                st.session_state["kw_renames"] = kc.compose_renames(st.session_state["kw_renames"], name, created)
                st.session_state["kw_cat_next"] = created
            _changed(ctx, do_rename)

        with st.expander("🗑 Delete this category"):
            count = ctx.db.count_in_category(name)
            st.warning(f"Deleting {name} removes its {len(cat['keywords'])} keywords from the draft. "
                       f"{count} existing document record(s) are currently in this category; the records, reviews and "
                       "reports are kept, but those documents need re-analysis to be placed again.")
            confirm = st.checkbox(f"Yes, delete {name}", key=f"kw_del_{rev}_{name}")
            if st.button("Delete category", disabled=not confirm, key=f"kw_del_btn_{rev}_{name}"):
                def do_delete():
                    kc.delete_category(draft, name)
                    st.session_state["kw_renames"] = [(a, b) for a, b in st.session_state["kw_renames"] if b != name]
                    flash("info", f"Category {name} removed from the draft. Save to apply.")
                _changed(ctx, do_delete)


def _tab_settings(ctx: Ctx, draft: dict) -> None:
    rev = st.session_state["kw_rev"]
    st.write("These settings control how matches become a decision.")
    with st.expander("How a decision is made (the only rules the application uses)"):
        st.markdown(
            "1. A category **qualifies** if it has at least *minimum distinct keywords* different keywords.\n"
            "2. Its **score** = sum(keyword weight × repeat factor) − negative-keyword penalties (never below 0) × category weight. "
            "These are rule-based scores, **not** probabilities or AI confidence.\n"
            "3. The qualified category with the **highest score** is the candidate; equal scores → the category listed first.\n"
            "4. Below the *weak-score threshold* → **weak** → `REVIEW_REQUIRED`.\n"
            "5. If the runner-up scores at least the *ambiguity ratio* of the candidate → **ambiguous** → `REVIEW_REQUIRED`.\n"
            "6. No keyword at all → **unmatched** → `REVIEW_REQUIRED` (never \"irrelevant\").\n"
            "7. Every matching category is kept in the record, not only the primary one.")
        for label, text in STRENGTH_HELP.items():
            st.caption(f"**{label}** - {text}")
    with st.form(f"kw_settings_{rev}"):
        c1, c2 = st.columns(2)
        min_matches = c1.number_input("Minimum distinct keywords for a category to count", 1, 50,
                                      int(draft["minimum_keyword_matches"]))
        manual = c2.checkbox("Send ambiguous documents to manual review", draft["require_manual_review_for_ambiguous_matches"],
                             help="Recommended. If off, the highest-scoring category wins even when scores are close.")
        ratio = c1.number_input("Ambiguity ratio (0-1)", 0.0, 1.0, float(draft["ambiguity_ratio"]), 0.05,
                                help="If the runner-up category scores at least this fraction of the winner, the document is ambiguous.")
        weak = c2.number_input("Weak-score threshold", 0.0, 100.0, float(draft["weak_score_threshold"]), 0.1,
                               help="A best score below this goes to manual review.")
        st.markdown("**Text normalization** (applied to documents and keywords alike)")
        n1, n2, n3 = st.columns(3)
        join_breaks = n1.checkbox("Join hyphenated line breaks", draft["normalization"]["join_hyphenated_line_breaks"],
                                  help='"devel-" at the end of a line + "opment" -> "development".')
        arabic = n2.checkbox("Treat Arabic/Urdu letter variants as equal", draft["normalization"]["normalize_arabic_script"],
                             help="Arabic yeh/kaf/heh vs Urdu forms, tatweel, diacritics, Arabic-Indic digits.")
        accents = n3.checkbox("Ignore Latin accents", draft["normalization"]["ignore_latin_diacritics"],
                              help='"cafe" matches "café".')
        chars = c1.number_input("Evidence snippet length (characters)", 40, 1000, int(draft["evidence"]["snippet_chars"]))
        snippets = c2.number_input("Evidence snippets per category", 1, 20, int(draft["evidence"]["max_snippets_per_category"]))
        if st.form_submit_button("Apply to draft"):
            kc.update_settings(draft, minimum_keyword_matches=int(min_matches),
                               require_manual_review_for_ambiguous_matches=manual, ambiguity_ratio=float(ratio),
                               weak_score_threshold=float(weak), snippet_chars=int(chars),
                               max_snippets_per_category=int(snippets), join_hyphenated_line_breaks=join_breaks,
                               normalize_arabic_script=arabic, ignore_latin_diacritics=accents)
            _bump()
            st.rerun()
    if ctx.settings.min_keyword_matches > 1:
        st.caption(f"Note: Application Settings sets a floor of {ctx.settings.min_keyword_matches} for the minimum "
                   "keyword matches; the larger value applies.")


def _tab_test(ctx: Ctx, draft: dict) -> None:
    st.write("Paste text from a document to see how the rules would decide - **nothing is stored or logged**, and no "
             "document is changed. Use it to check a keyword before saving.")
    source = st.radio("Test with", ["Draft (including unsaved changes)", "Saved rules"], horizontal=True, key="kw_test_source")
    sample = st.text_area("Sample text (one page)", height=170, key="kw_test_text")
    if not sample.strip():
        st.info("Paste some text above.")
        return
    if source.startswith("Draft"):
        config, problems = kc.validate_draft(draft, ctx.settings.min_keyword_matches, ctx.settings.word_analysis_file)
        if problems:
            st.error("The draft is not valid yet, so it cannot be tested:")
            for problem in problems:
                st.write(f"- {problem}")
            return
    else:
        config = ctx.analysis
    result = Classifier(config).classify([(1, sample)])
    show_decision(result.strength, result.decision_rule, result.primary_category, result.score, result.explanation,
                  result.details, result.evidence)


def _tab_import_export(ctx: Ctx, draft: dict) -> None:
    rev = st.session_state["kw_rev"]
    saved_draft = kc.draft_from_config(ctx.analysis)
    st.subheader("Export")
    e1, e2 = st.columns(2)
    e1.download_button("⬇ Export saved configuration", ctx.analysis.raw_json.encode("utf-8"),
                       "word_analysis.json", "application/json")
    e2.download_button("⬇ Export current draft (unsaved)", kc.export_text(draft).encode("utf-8"),
                       "word_analysis_draft.json", "application/json")
    st.subheader("Import")
    st.caption("The file is checked first. If it is invalid, nothing changes. If valid, it is loaded into the draft so you "
               "can preview it; it is only written after you press Save.")
    upload = st.file_uploader("Choose a keyword configuration (.json)", type=["json"], key=f"kw_upload_{rev}")
    if upload is None:
        return
    try:
        imported = kc.import_draft(upload.getvalue(), ctx.settings.min_keyword_matches)
    except ConfigError as exc:
        st.error("This file is not valid. Your current configuration was **not** changed.")
        for problem in exc.problems:
            st.write(f"- {problem}")
        return
    st.success(f"Valid file with {len(imported['categories'])} categories.")
    diff = kc.diff_drafts(saved_draft, imported)
    st.code("\n".join(diff) if diff else "Identical to the saved configuration.")
    if st.button("Load into draft (not saved yet)"):
        st.session_state["kw_draft"] = imported
        st.session_state["kw_renames"] = []
        flash("info", "Imported file loaded into the draft. Review it in 'Preview & save'.")
        _bump()
        st.rerun()


def _tab_save(ctx: Ctx, draft: dict, changes: list[str]) -> None:
    path = ctx.settings.word_analysis_file
    floor = ctx.settings.min_keyword_matches
    _, problems = kc.validate_draft(draft, floor, path)
    st.subheader("1. Validation")
    if problems:
        st.error("The draft cannot be saved yet:")
        for p in problems:
            st.write(f"- {p}")
    else:
        st.success("The draft is valid.")
    for warning in kc.cross_category_warnings(draft):
        st.warning(warning)

    st.subheader("2. Preview of changes")
    if changes:
        st.code("\n".join(changes))
    else:
        st.info("No unsaved changes.")

    st.subheader("3. Save")
    if ctx.jobs.running:
        st.info("A job is running. It keeps the rules it started with; saved changes apply to the next job.")
    destructive = [c for c in changes if c.startswith(("DELETED", "RENAMED"))]
    confirm = True
    if destructive:
        st.warning("This draft deletes or renames categories. Existing document records, reviews and reports are kept, "
                   "but affected documents need re-analysis (Processing Jobs).")
        confirm = st.checkbox("I understand and want to save these category changes", key="kw_confirm_destructive")
    external = path.exists() and kc.file_version(path.read_bytes()) != st.session_state["kw_base"]
    overwrite = False
    if external:
        st.warning("`word_analysis.json` was changed outside the dashboard after this draft was started.")
        overwrite = st.checkbox("Overwrite it with my draft (a backup of the current file is kept)", key="kw_overwrite")
    c1, c2 = st.columns(2)
    if c1.button("💾 Save changes", type="primary", disabled=bool(problems) or not changes or not confirm
                 or (external and not overwrite)):
        try:
            new_config = kc.save_draft(draft, path, floor=floor, base_version=st.session_state["kw_base"],
                                       backup_dir=backup_dir(ctx.store_path), overwrite=overwrite)
            renamed_records = 0
            for old, new in st.session_state["kw_renames"]:
                renamed_records += ctx.db.rename_category(old, new)
            stale = ctx.db.count_stale(new_config.content_hash)
            flash("success", f"Saved rules version {new_config.content_hash}. The next processing job will use it.")
            if renamed_records:
                flash("info", f"{renamed_records} document record(s) were moved to the renamed categories.")
            if stale:
                flash("warning", f"{stale} processed document(s) were analyzed with older rules. Re-analyze them from "
                                 "Processing Jobs when you are ready (nothing was deleted or changed).")
            st.session_state.pop("kw_draft", None)
            st.rerun()
        except ConfigError as exc:
            st.error("Not saved - the saved configuration is unchanged.")
            for p in exc.problems:
                st.write(f"- {p}")
    if c2.button("↩ Discard draft and reload saved configuration"):
        st.session_state.pop("kw_draft", None)
        flash("info", "Reloaded the saved configuration.")
        st.rerun()


# ------------------------------------------------------------------ page
def render(ctx: Ctx) -> None:
    st.header("Keyword Management")
    if ctx.analysis is None:
        _render_recovery(ctx)
        return

    if "kw_draft" not in st.session_state:
        _reset_draft(ctx)
    draft = st.session_state["kw_draft"]
    changes = kc.diff_drafts(kc.draft_from_config(ctx.analysis), draft, st.session_state["kw_renames"])
    if not changes and st.session_state["kw_base"] != ctx.analysis.content_hash:
        _reset_draft(ctx)  # the saved file changed and there are no edits to lose
        draft = st.session_state["kw_draft"]

    st.caption(f"Saved rules: `{ctx.analysis.source_file}` · version `{ctx.analysis.content_hash}`. "
               "Edit the draft below; nothing is saved until you press **Save changes** on the last tab.")
    if changes:
        st.warning(f"You have {len(changes)} unsaved change(s) in the draft.")
    tabs = st.tabs(["Categories & keywords", "Matching settings", "Test rules", "Import / export", "Preview & save"])
    with tabs[0]:
        _tab_categories(ctx, draft)
    with tabs[1]:
        _tab_settings(ctx, draft)
    with tabs[2]:
        _tab_test(ctx, draft)
    with tabs[3]:
        _tab_import_export(ctx, draft)
    with tabs[4]:
        _tab_save(ctx, draft, changes)
