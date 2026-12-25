"""Human review: authorization, audit trail, corrections, undo, quality insights, rule suggestions."""
from __future__ import annotations

import hashlib
from dataclasses import replace
from pathlib import Path

import pytest

from src import keyword_config as kc
from src import review_insights as RI
from src import review_service as RS
from src.config import ConfigError, load_analysis_config, reviewer_names
from src.review_service import ReviewNotAllowed
from src.settings_store import load_effective_settings, save_settings
from tests.conftest import make_pdf

CATS = ["SDPMS_PROJECT", "FINANCE_BUDGET", "PROCUREMENT"]
LONG = " This paragraph repeats ordinary words so that the document is long enough to count as readable text. " * 2


def by_name(db, name):
    return next(d for d in db.list_documents() if d["file_name"] == name)


@pytest.fixture
def reviewed(workspace):
    """Documents processed, then decided by people (some agree with the rules, some do not)."""
    ws = workspace
    for i in range(3):
        make_pdf(ws.source / f"tender_{i}.pdf", [f"Open tender for procurement of goods number {i}." + LONG])
    make_pdf(ws.source / "gap_a.pdf", ["The annual development programme covers roads." + LONG])
    make_pdf(ws.source / "gap_b.pdf", ["Review of the annual development programme for schools." + LONG])
    make_pdf(ws.source / "unclear.pdf", ["Minutes of a meeting about nothing in particular." + LONG])
    ws.processor.scan()
    ws.processor.run()
    db = ws.db
    r = lambda name, choice, cat=None: RS.submit_decision(  # noqa: E731
        db, doc_id=by_name(db, name)["id"], reviewer="Ana", allowed=[], choice=choice, category=cat,
        valid_categories=CATS, notes="checked")
    r("tender_0.pdf", "approve")
    r("tender_1.pdf", "approve")
    r("tender_2.pdf", "not_relevant")                          # false positive: rules said PROCUREMENT
    r("gap_a.pdf", "relevant", "SDPMS_PROJECT")                # false negatives: rules sent them to review
    r("gap_b.pdf", "relevant", "SDPMS_PROJECT")
    r("unclear.pdf", "uncertain")
    return ws


# ------------------------------------------------------------------------------------ authorization
def test_reviewer_name_parsing_and_allowlist():
    assert reviewer_names("Ana, bilal;  Ana\nSara  Khan ,,") == ["Ana", "bilal", "Sara Khan"]
    assert reviewer_names(None) == [] and reviewer_names("  ") == []
    assert len(reviewer_names(",".join(f"n{i}" for i in range(500)))) == 100
    assert RS.check_reviewer(" bilal ", ["Ana", "Bilal"]) == "Bilal"          # listed spelling is used
    assert RS.check_reviewer("Whoever", []) == "Whoever"                      # no list configured: any named person
    with pytest.raises(ReviewNotAllowed, match="not on the authorized"):
        RS.check_reviewer("Mallory", ["Ana"])
    with pytest.raises(ReviewNotAllowed, match="Enter your name"):
        RS.check_reviewer("   ", [])


def test_unauthorized_or_unnamed_reviewer_writes_nothing(workspace):
    ws = workspace
    make_pdf(ws.source / "a.pdf", ["hello"])
    ws.processor.scan()
    ws.processor.run()
    doc = ws.db.list_documents()[0]
    for name in ("Mallory", ""):
        with pytest.raises(ReviewNotAllowed):
            RS.submit_decision(ws.db, doc_id=doc["id"], reviewer=name, allowed=["Ana"], choice="not_relevant",
                               category=None, valid_categories=CATS)
    assert ws.db.reviews_for(doc["id"]) == [] and ws.db.get_document(doc["id"])["review_status"] == "pending"
    with pytest.raises(ReviewNotAllowed):
        RS.undo_decision(ws.db, review_id=1, reviewer="Mallory", allowed=["Ana"])


def test_authorized_reviewers_setting_persists_and_round_trips(workspace, tmp_path):
    store = tmp_path / "settings.json"
    new = replace(workspace.settings, authorized_reviewers="Ana\nBilal")
    save_settings(new, store)
    assert reviewer_names(load_effective_settings(workspace.settings, store).authorized_reviewers) == ["Ana", "Bilal"]
    store.write_text('{"settings": {"authorized_reviewers": ["not text"]}}', encoding="utf-8")
    with pytest.raises(ConfigError):
        load_effective_settings(workspace.settings, store)


# ------------------------------------------------------------------------------------ decisions & audit
def test_approve_records_the_automated_category_and_keeps_automated_result(reviewed):
    db = reviewed.db
    doc = by_name(db, "tender_0.pdf")
    assert doc["primary_category"] == "PROCUREMENT" and doc["review_status"] == "relevant"
    assert doc["reviewed_category"] == "PROCUREMENT"
    event = db.reviews_for(doc["id"])[0]
    assert event["action"] == "approve" and event["decision"] == "relevant" and event["reviewer"] == "Ana"
    assert event["automated_category"] == "PROCUREMENT" and event["config_hash"] == doc["config_hash"]
    assert event["created_at"] and event["new_category"] == "PROCUREMENT" and event["notes"] == "checked"


def test_approve_is_refused_when_there_is_no_automated_category(reviewed):
    unclear = by_name(reviewed.db, "unclear.pdf")
    assert unclear["primary_category"] == "REVIEW_REQUIRED"
    with pytest.raises(ValueError, match="no automated category"):
        RS.submit_decision(reviewed.db, doc_id=unclear["id"], reviewer="Ana", allowed=[], choice="approve",
                           category=None, valid_categories=CATS)


def test_decision_validation(reviewed):
    doc = by_name(reviewed.db, "unclear.pdf")
    base = dict(doc_id=doc["id"], reviewer="Ana", allowed=[], valid_categories=CATS)
    with pytest.raises(ValueError, match="configured categories"):
        RS.submit_decision(reviewed.db, choice="relevant", category="MADE_UP", **base)
    with pytest.raises(ValueError, match="configured categories"):
        RS.submit_decision(reviewed.db, choice="relevant", category=None, **base)
    with pytest.raises(ValueError, match="Unknown decision"):
        RS.submit_decision(reviewed.db, choice="delete", category=None, **base)
    with pytest.raises(ValueError, match="Unknown document"):
        RS.submit_decision(reviewed.db, **{**base, "doc_id": 99999}, choice="uncertain", category=None)


def test_re_review_is_a_correction_that_keeps_the_history(reviewed):
    db = reviewed.db
    doc = by_name(db, "tender_2.pdf")
    first = db.reviews_for(doc["id"])[0]
    before = {k: doc[k] for k in ("primary_category", "classification_score", "match_strength", "config_hash")}
    RS.submit_decision(db, doc_id=doc["id"], reviewer="Bilal", allowed=[], choice="relevant", category="FINANCE_BUDGET",
                       valid_categories=CATS, notes="actually budget related")
    after = db.get_document(doc["id"])
    assert after["review_status"] == "relevant" and after["reviewed_category"] == "FINANCE_BUDGET"
    assert {k: after[k] for k in before} == before                       # automated result untouched
    history = db.reviews_for(doc["id"])
    assert [h["action"] for h in history] == ["correction", "decision"]
    assert history[0]["corrects_review_id"] == first["id"] and history[0]["previous_category"] == "NOT_RELEVANT"
    assert history[1]["voided_at"] and history[1]["voided_by"] == "Bilal"      # old decision kept, marked superseded
    assert db.active_review(doc["id"])["id"] == history[0]["id"]


def test_undo_returns_to_the_automated_state_and_is_audited(reviewed):
    db = reviewed.db
    doc = by_name(db, "gap_a.pdf")
    review = db.active_review(doc["id"])
    RS.undo_decision(db, review_id=review["id"], reviewer="Ana", allowed=["Ana"], reason="wrong file")
    back = db.get_document(doc["id"])
    assert back["review_status"] == "pending" and back["reviewed_category"] is None
    assert back["primary_category"] == "REVIEW_REQUIRED"
    events = db.reviews_for(doc["id"])
    assert [e["action"] for e in events] == ["undo", "decision"] and events[1]["void_reason"] == "wrong file"
    with pytest.raises(ValueError, match="cannot be undone"):
        RS.undo_decision(db, review_id=review["id"], reviewer="Ana", allowed=[])        # not twice


def test_reviews_never_change_source_files(reviewed):
    digest = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in reviewed.source.glob("*.pdf")}
    RI.suggest_terms(reviewed.db, load_analysis_config(reviewed.settings.word_analysis_file), reviewed.source, "SDPMS_PROJECT")
    assert {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in reviewed.source.glob("*.pdf")} == digest


# ------------------------------------------------------------------------------------ quality insights
def test_quality_summary_counts_only_reviewed_documents(reviewed):
    q = RI.quality_summary(reviewed.db)
    assert q["reviewed"] == 5 and q["uncertain"] == 1                       # 'uncertain' is not a decision
    assert q["assigned_by_rules"] == 3 and q["agreed"] == 2 and q["agreement_share"] == pytest.approx(0.667, abs=0.001)
    assert q["resolved_from_review_required"] == 2 and "not the accuracy" in q["caveat"]
    rows = {r["category"]: r for r in q["by_category"]}
    assert rows["PROCUREMENT"]["assigned by rules (reviewed)"] == 3 and rows["PROCUREMENT"]["confirmed"] == 2
    assert rows["PROCUREMENT"]["rejected"] == 1 and rows["PROCUREMENT"]["share confirmed"] == pytest.approx(0.667, abs=0.001)
    assert rows["SDPMS_PROJECT"]["reviewers put here"] == 2 and rows["SDPMS_PROJECT"]["of which rules had sent to review"] == 2
    assert rows["SDPMS_PROJECT"]["share found by rules"] == 0.0


def test_quality_summary_is_empty_without_reviews(workspace):
    q = RI.quality_summary(workspace.db)
    assert q["reviewed"] == 0 and q["agreement_share"] is None and q["by_category"] == []


def test_false_positive_and_false_negative_examples(reviewed):
    fp = RI.error_examples(reviewed.db, "false_positive")
    assert [(e["file"], e["rules said"], e["reviewer said"]) for e in fp] == [("tender_2.pdf", "PROCUREMENT", "NOT_RELEVANT")]
    assert fp[0]["what happened"] == "reviewer: not relevant" and fp[0]["reviewer"] == "Ana"
    fn = RI.error_examples(reviewed.db, "false_negative")
    assert sorted(e["file"] for e in fn) == ["gap_a.pdf", "gap_b.pdf"]
    assert all(e["what happened"] == "rules had sent it to review" for e in fn)
    assert RI.error_examples(reviewed.db, "false_negative", category="FINANCE_BUDGET") == []
    with pytest.raises(ValueError):
        RI.error_examples(reviewed.db, "nonsense")


def test_keyword_stats_show_how_reviewers_treated_each_keyword(reviewed):
    stats = {(s["category"], s["keyword"]): s for s in RI.keyword_stats(reviewed.db)}
    tender = stats[("PROCUREMENT", "tender")]
    assert tender["reviewed documents with it"] == 3 and tender["confirmed"] == 2 and tender["rejected"] == 1
    assert tender["share confirmed"] == pytest.approx(0.667, abs=0.001) and tender["look at"] == ""   # 2 of 3: not flagged
    assert RI.keyword_stats(reviewed.db, min_documents=4) == []


# ------------------------------------------------------------------------------------ suggestions
def test_suggestions_find_terms_from_documents_the_rules_missed(reviewed):
    config = load_analysis_config(reviewed.settings.word_analysis_file)
    result = RI.suggest_terms(reviewed.db, config, reviewed.source, "SDPMS_PROJECT")
    terms = {s.term: s for s in result.suggestions}
    assert "annual development programme" in terms
    top = terms["annual development programme"]
    assert (top.in_target, top.target_total) == (2, 2) and top.kind == "keyword"
    assert "tender" not in terms and "procurement" not in terms         # existing keywords are never re-suggested
    assert not any(t in ("the", "and", "covers") or t.startswith("the ") for t in terms)
    assert result.target_read == 2 and result.unreadable == 0
    assert "2 of 2" in top.description


def test_suggestions_need_enough_reviewed_examples(reviewed):
    config = load_analysis_config(reviewed.settings.word_analysis_file)
    result = RI.suggest_terms(reviewed.db, config, reviewed.source, "FINANCE_BUDGET")
    assert result.suggestions == [] and "At least 2" in result.notes[0]


def test_suggestions_skip_unreadable_files_without_failing(reviewed):
    config = load_analysis_config(reviewed.settings.word_analysis_file)
    (reviewed.source / "gap_a.pdf").unlink()
    result = RI.suggest_terms(reviewed.db, config, reviewed.source, "SDPMS_PROJECT")
    assert result.unreadable == 1 and result.suggestions == []
    assert any("Too few" in n for n in result.notes)


def test_suggested_spelling_variants_point_to_the_existing_keyword(workspace):
    ws = workspace
    for i in range(2):
        make_pdf(ws.source / f"typo_{i}.pdf", ["Details of the developement scheme for the region." + LONG])
    make_pdf(ws.source / "other.pdf", ["Quarterly newsletter about gardens." + LONG])
    ws.processor.scan()
    ws.processor.run()
    for name in ("typo_0.pdf", "typo_1.pdf"):
        RS.submit_decision(ws.db, doc_id=by_name(ws.db, name)["id"], reviewer="Ana", allowed=[], choice="relevant",
                           category="SDPMS_PROJECT", valid_categories=CATS)
    config = load_analysis_config(ws.settings.word_analysis_file)
    result = RI.suggest_terms(ws.db, config, ws.source, "SDPMS_PROJECT")
    variant = next(s for s in result.suggestions if s.term == "developement scheme")
    assert variant.kind == "variant" and variant.similar_to == "development scheme"


def test_adding_a_suggestion_changes_only_the_draft(reviewed):
    path = reviewed.settings.word_analysis_file
    saved = path.read_bytes()
    config = load_analysis_config(path)
    draft = kc.draft_from_config(config)
    added, skipped = kc.add_keywords(draft, "SDPMS_PROJECT", "annual development programme")
    assert added == ["annual development programme"] and not skipped
    assert kc.add_alias(draft, "SDPMS_PROJECT", "development scheme", "developement scheme") is True
    assert kc.add_alias(draft, "SDPMS_PROJECT", "development scheme", "Developement  Scheme") is False   # duplicate
    assert kc.add_alias(draft, "SDPMS_PROJECT", "no such keyword", "x y") is False
    changes = kc.diff_drafts(kc.draft_from_config(config), draft)
    assert any("annual development programme" in c for c in changes)
    assert path.read_bytes() == saved                                          # nothing saved
    assert reviewed.db.get_document(by_name(reviewed.db, "gap_a.pdf")["id"])["primary_category"] == "REVIEW_REQUIRED"
