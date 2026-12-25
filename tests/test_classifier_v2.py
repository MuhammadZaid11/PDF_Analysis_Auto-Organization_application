"""Advanced classification: variants, negative keywords, case sensitivity, strengths, explanations, normalization."""
import json

import pytest

from src import classifier as clfmod
from src.classifier import AMBIGUOUS, STRONG, UNMATCHED, WEAK, Classifier
from src.config import ConfigError, parse_analysis_data

SYSTEM = {"REVIEW_REQUIRED": {}, "PROCESSING_ERROR": {}}


def build(categories, **top):
    rules = {"categories": {**categories, **SYSTEM}, **top}
    return Classifier(parse_analysis_data(rules, json.dumps(rules).encode(), "rules.json"))


def run(clf, *pages):
    return clf.classify([(i + 1, p) for i, p in enumerate(pages)])


def config_problems(categories, **top):
    rules = {"categories": {**categories, **SYSTEM}, **top}
    with pytest.raises(ConfigError) as exc:
        parse_analysis_data(rules, json.dumps(rules).encode(), "rules.json")
    return " ".join(exc.value.problems)


# ------------------------------------------------------------------ synonyms, spelling variants, case
def test_aliases_and_spelling_variants_count_as_the_keyword_and_are_one_distinct_keyword():
    clf = build({"ORG": {"keywords": [{"term": "organization chart", "aliases": ["org structure"],
                                       "variants": ["organisation chart"]}]}}, minimum_keyword_matches=2)
    r = run(clf, "The organisation chart and the org structure and the Organization Chart.")
    assert r.matched_keywords == ["organization chart"]
    assert r.keyword_hits["ORG"]["organization chart"]["count"] == 3
    assert r.strength == WEAK                                    # three hits of ONE keyword are not two distinct keywords
    assert r.evidence[0]["matched_text"].lower() == "organisation chart"   # the surface form that was really found


def test_case_sensitive_keyword_only_matches_the_written_form():
    clf = build({"OPS": {"keywords": [{"term": "SOP", "case_sensitive": True}, "procedure manual"]}})
    assert run(clf, "Follow the SOP strictly.").matched_keywords == ["SOP"]
    assert run(clf, "Not a sop at all, just a sop.").matched_keywords == []
    assert run(clf, "the Procedure MANUAL").matched_keywords == ["procedure manual"]   # others stay case-insensitive


def test_every_prefiltered_result_equals_a_brute_force_run(monkeypatch):
    cats = {"A": {"keywords": [{"term": "road construction", "aliases": ["highway works"], "variants": ["road-construction"]},
                               {"term": "SOP", "case_sensitive": True}, "tender"],
                  "negative_keywords": ["tender offer"]},
            "B": {"keywords": ["budget allocation", "ڈیولپمنٹ", "café"]}}
    texts = ["Road-Construction tender", "a tender offer for shares and a tender", "sop SOP", "budget\nallocation",
             "ڈيولپمنٹ and cafe", "nothing here", "HIGHWAY WORKS of road construction", ""]
    fast = build(cats)
    slow = build(cats)
    monkeypatch.setattr(clfmod._Matcher, "candidate", lambda self, text, lower: True)
    for text in texts:
        monkeypatch.undo()
        a = run(fast, text)
        monkeypatch.setattr(clfmod._Matcher, "candidate", lambda self, text, lower: True)
        b = run(slow, text)
        assert (a.primary_category, a.score, a.matched_keywords, a.category_scores) == \
               (b.primary_category, b.score, b.matched_keywords, b.category_scores), text


# ------------------------------------------------------------------ negative keywords and exclusions
def test_negative_keywords_lower_the_score_and_are_explained():
    clf = build({"PROC": {"keywords": ["tender", "bid"], "negative_keywords": [{"term": "stock exchange", "weight": 0.5}]}})
    plain = run(clf, "tender and bid")
    penalised = run(clf, "tender and bid. Listed on the stock exchange.")
    assert penalised.score == pytest.approx(plain.score - 0.5)
    assert penalised.details["categories"]["PROC"]["penalties"][0]["term"] == "stock exchange"
    assert "negative keywords" in penalised.reason and penalised.primary_category == "PROC"


def test_negative_keywords_can_cancel_weak_evidence_into_review():
    clf = build({"PROC": {"keywords": ["tender"], "negative_keywords": [{"term": "stock market", "weight": 5}]}})
    r = run(clf, "A tender in the stock market.")
    assert r.primary_category == "REVIEW_REQUIRED" and r.strength == WEAK and r.needs_review
    assert "negative keywords cancelled" in r.reason and r.matched_categories == ["PROC"]   # still recorded


def test_a_keyword_cannot_be_positive_and_negative_in_the_same_category():
    assert "both a keyword and a negative keyword" in config_problems(
        {"A": {"keywords": ["tender"], "negative_keywords": ["Tender"]}})


# ------------------------------------------------------------------ strengths and explanations
def test_strong_weak_ambiguous_and_unmatched_are_distinguished_and_documented():
    clf = build({"A": {"keywords": ["alpha one", "alpha two"], "minimum_keyword_matches": 2},
                 "B": {"keywords": ["beta one", "beta two"]}}, weak_score_threshold=2.0, ambiguity_ratio=0.8)
    strong = run(clf, "alpha one alpha two")
    assert (strong.strength, strong.decision_rule, strong.primary_category) == (STRONG, "primary_category", "A")
    assert not strong.needs_review

    few = run(clf, "alpha one only")                                   # per-category minimum of 2 distinct keywords
    assert (few.strength, few.decision_rule) == (WEAK, "too_few_distinct_keywords") and few.needs_review
    assert few.details["categories"]["A"]["required_keywords"] == 2

    low = run(clf, "beta one")                                         # score 1.0 < threshold 2.0
    assert (low.strength, low.decision_rule) == (WEAK, "score_below_threshold")

    both = run(clf, "alpha one alpha two beta one beta two")
    assert (both.strength, both.decision_rule, both.primary_category) == (AMBIGUOUS, "ambiguous_categories", "REVIEW_REQUIRED")
    assert set(both.matched_categories) == {"A", "B"}                  # every matching category is preserved

    none = run(clf, "nothing relevant")
    assert (none.strength, none.primary_category) == (UNMATCHED, "REVIEW_REQUIRED") and none.needs_review
    assert "does not mean the document is irrelevant" in none.reason


def test_ambiguous_match_can_keep_the_top_category_when_manual_review_is_off_but_stays_labelled_ambiguous():
    clf = build({"A": {"keywords": ["alpha one", "alpha two"]}, "B": {"keywords": ["beta one"]}},
                require_manual_review_for_ambiguous_matches=False, ambiguity_ratio=0.4)
    r = run(clf, "alpha one alpha two beta one")
    assert r.primary_category == "A" and r.strength == AMBIGUOUS and not r.needs_review
    assert r.decision_rule == "ambiguous_top_kept" and "Close scores" in r.reason


def test_details_explain_every_category_and_the_thresholds_used():
    clf = build({"A": {"keywords": ["alpha one"]}, "B": {"keywords": ["beta one"], "exclusions": ["not beta"]}},
                weak_score_threshold=0.5)
    r = run(clf, "alpha one. beta one but not beta here.")
    d = r.details
    assert d["rule"] == "primary_category" and d["primary"] == "A"
    assert d["thresholds"]["weak_score_threshold"] == 0.5
    assert d["categories"]["B"]["excluded_by"] == "not beta" and d["categories"]["A"]["qualified"]
    assert r.explanation and r.reason == " ".join(r.explanation)
    json.dumps(d)                                                      # storable as JSON


def test_equal_scores_pick_the_category_listed_first_when_ambiguity_is_not_enforced():
    clf = build({"FIRST": {"keywords": ["gamma"]}, "SECOND": {"keywords": ["delta"]}},
                require_manual_review_for_ambiguous_matches=False)
    assert run(clf, "gamma delta").primary_category == "FIRST"


# ------------------------------------------------------------------ normalization
def test_hyphenated_line_breaks_are_joined_but_acronym_breaks_are_not():
    clf = build({"A": {"keywords": ["development", "PC-I"]}})
    assert run(clf, "the devel-\nopment of roads").matched_keywords == ["development"]
    assert run(clf, "form PC-\nI approved").matched_keywords == ["PC-I"]       # capital continues: stays a separator
    off = build({"A": {"keywords": ["development"]}}, normalization={"join_hyphenated_line_breaks": False})
    assert run(off, "the devel-\nopment of roads").matched_keywords == []


def test_urdu_letter_variants_tatweel_and_digits_match():
    clf = build({"U": {"keywords": ["ڈیولپمنٹ", "2024"]}})
    assert run(clf, "ڈيولپمنٹ").matched_keywords == ["ڈیولپمنٹ"]               # Arabic yeh typed instead of Urdu yeh
    assert run(clf, "ڈیــولپمنٹ").matched_keywords == ["ڈیولپمنٹ"]              # tatweel
    assert run(clf, "سال ۲۰۲۴").matched_keywords == ["2024"]                    # Urdu digits
    off = build({"U": {"keywords": ["ڈیولپمنٹ"]}}, normalization={"normalize_arabic_script": False})
    assert run(off, "ڈيولپمنٹ").matched_keywords == []


def test_latin_accents_and_zero_width_characters_are_ignored():
    clf = build({"A": {"keywords": ["cafe", "road works"]}})
    assert run(clf, "the café").matched_keywords == ["cafe"]
    assert run(clf, "road\u200b works").matched_keywords == ["road works"]


def test_word_boundaries_still_prevent_partial_matches():
    clf = build({"A": {"keywords": ["SOP"]}})
    assert run(clf, "sophisticated sopranos").matched_keywords == []


# ------------------------------------------------------------------ evidence and incremental use
def test_evidence_has_page_numbers_and_the_incremental_run_equals_batch():
    clf = build({"A": {"keywords": ["alpha one", "beta two"]}})
    pages = [(1, "intro"), (2, "alpha one is here"), (7, "and beta two there")]
    batch = clf.classify(pages)
    assert {(e["keyword"], e["page"]) for e in batch.evidence} == {("alpha one", 2), ("beta two", 7)}
    assert batch.evidence_pages == [2, 7]
    run_ = clf.start()
    for n, t in pages:
        run_.add_page(n, t)
    inc = run_.finish()
    assert (inc.score, inc.evidence, inc.details) == (batch.score, batch.evidence, batch.details)
    assert not any(isinstance(v, str) and "alpha one is here" in v for v in vars(run_).values())  # no page text kept


# ------------------------------------------------------------------ configuration validation
def test_new_rule_fields_are_validated():
    assert "no letters or digits" in config_problems({"A": {"keywords": ["-"]}})
    assert "no letters or digits" in config_problems({"A": {"keywords": [{"term": "ok", "aliases": ["//"]}]}})
    assert "variants" in config_problems({"A": {"keywords": [{"term": "ok", "variants": "bad"}]}})
    assert "case_sensitive" in config_problems({"A": {"keywords": [{"term": "ok", "case_sensitive": "yes"}]}})
    assert "negative_keywords" in config_problems({"A": {"keywords": ["ok"], "negative_keywords": "x"}})
    assert "minimum_keyword_matches" in config_problems({"A": {"keywords": ["ok"], "minimum_keyword_matches": 0}})
    assert "exclusion" in config_problems({"A": {"keywords": ["ok"], "exclusions": ["--"]}})
    assert "normalization" in config_problems({"A": {"keywords": ["ok"]}}, normalization={"join_hyphenated_line_breaks": "yes"})
    assert "Unknown normalization" in config_problems({"A": {"keywords": ["ok"]}}, normalization={"magic": True})


def test_rules_come_from_the_file_not_from_python():
    one = build({"X": {"keywords": ["zebra crossing"]}})
    two = build({"Y": {"keywords": ["zebra crossing"]}})
    assert run(one, "a zebra crossing").primary_category == "X" and run(two, "a zebra crossing").primary_category == "Y"
