import json

from src.classifier import Classifier, normalize_text
from src.config import load_analysis_config
from tests.conftest import TEST_RULES, write_rules


def classify(analysis, *pages):
    return Classifier(analysis).classify([(i + 1, p) for i, p in enumerate(pages)])


def test_single_category_match_with_evidence(analysis):
    r = classify(analysis, "Intro page.", "This is the tender notice for road works. The tender closes soon.")
    assert r.primary_category == "PROCUREMENT"
    assert r.matched_keywords == ["tender"]
    assert r.evidence[0]["page"] == 2 and "tender" in r.evidence[0]["snippet"].lower()
    assert r.evidence_pages == [2]
    assert r.keyword_hits["PROCUREMENT"]["tender"]["count"] == 2
    assert r.score_type == "rule_based"
    assert not r.needs_review


def test_matching_ignores_case_and_punctuation_variants(analysis):
    for text in ["sd-pms report", "SD PMS report", "Sd\u2011Pms report", "the SD_PMS portal", "SD\u2013PMS"]:
        assert classify(analysis, text).primary_category == "SDPMS_PROJECT", text


def test_roman_numerals_are_distinct(analysis):
    r = classify(analysis, "Approved under PC-II procedure.")
    assert r.matched_keywords == ["PC-II"]  # must not also match PC-I


def test_whole_word_matching(analysis):
    assert classify(analysis, "We are in a procurements and tendering mood.").matched_keywords == []
    assert classify(analysis, "tenders were opened").matched_keywords == []  # plural is a different word


def test_alias_counts_as_canonical_keyword(analysis):
    r = classify(analysis, "The SD PMS system")
    assert r.matched_keywords == ["SD-PMS"]


def test_unmatched_document_goes_to_review_not_irrelevant(analysis):
    r = classify(analysis, "A lovely letter about gardening and flowers.")
    assert r.primary_category == "REVIEW_REQUIRED"
    assert r.needs_review and r.matched_categories == []
    assert "does not mean the document is irrelevant" in r.reason


def test_multiple_categories_clear_winner(analysis):
    r = classify(analysis, "SD-PMS development scheme PC-I approved. Also some expenditure noted.")
    assert r.primary_category == "SDPMS_PROJECT"
    assert set(r.matched_categories) == {"SDPMS_PROJECT", "FINANCE_BUDGET"}
    assert not r.needs_review


def test_conflicting_matches_require_review(analysis):
    r = classify(analysis, "tender and expenditure are both mentioned once.")
    assert r.primary_category == "REVIEW_REQUIRED" and r.needs_review
    assert set(r.matched_categories) == {"PROCUREMENT", "FINANCE_BUDGET"}
    assert "Ambiguous" in r.reason


def test_conflict_can_be_resolved_automatically_when_configured(tmp_path):
    rules = json.loads(json.dumps(TEST_RULES))
    rules["require_manual_review_for_ambiguous_matches"] = False
    cfg = load_analysis_config(write_rules(tmp_path / "r.json", rules))
    r = classify(cfg, "tender and expenditure are both mentioned once.")
    assert r.primary_category in {"PROCUREMENT", "FINANCE_BUDGET"} and not r.needs_review


def test_dynamic_keyword_change_without_code_change(tmp_path):
    rules = json.loads(json.dumps(TEST_RULES))
    path = write_rules(tmp_path / "r.json", rules)
    assert classify(load_analysis_config(path), "an auction was held").primary_category == "REVIEW_REQUIRED"
    rules["categories"]["PROCUREMENT"]["keywords"].append("auction")
    write_rules(path, rules)
    assert classify(load_analysis_config(path), "an auction was held").primary_category == "PROCUREMENT"


def test_new_category_can_be_added_in_json(tmp_path):
    rules = json.loads(json.dumps(TEST_RULES))
    rules["categories"]["LEGAL"] = {"keywords": ["court order"]}
    cfg = load_analysis_config(write_rules(tmp_path / "r.json", rules))
    assert classify(cfg, "The court order was served.").primary_category == "LEGAL"


def test_minimum_keyword_matches_enforced(tmp_path):
    rules = json.loads(json.dumps(TEST_RULES))
    rules["minimum_keyword_matches"] = 2
    cfg = load_analysis_config(write_rules(tmp_path / "r.json", rules))
    weak = classify(cfg, "one tender only")
    assert weak.primary_category == "REVIEW_REQUIRED" and "Weak evidence" in weak.reason
    assert classify(cfg, "tender and procurement together").primary_category == "PROCUREMENT"


def test_exclusion_phrase_suppresses_category(tmp_path):
    rules = json.loads(json.dumps(TEST_RULES))
    rules["categories"]["PROCUREMENT"]["exclusions"] = ["tender offer for shares"]
    cfg = load_analysis_config(write_rules(tmp_path / "r.json", rules))
    r = classify(cfg, "A tender offer for shares was announced.")
    assert r.primary_category == "REVIEW_REQUIRED" and "Excluded PROCUREMENT" in r.reason


def test_keyword_weights_affect_score(tmp_path):
    rules = json.loads(json.dumps(TEST_RULES))
    rules["categories"]["PROCUREMENT"]["keywords"] = [{"term": "tender", "weight": 5}, "procurement"]
    cfg = load_analysis_config(write_rules(tmp_path / "r.json", rules))
    r = classify(cfg, "tender and expenditure once each")
    assert r.primary_category == "PROCUREMENT"


def test_snippets_are_short(analysis):
    long_text = "x " * 3000 + "tender" + " y" * 3000
    r = classify(analysis, long_text)
    assert len(r.evidence[0]["snippet"]) < 260


def test_empty_pages_are_ignored(analysis):
    r = classify(analysis, "", "   ", "tender")
    assert r.evidence_pages == [3]


def test_normalize_text_collapses_whitespace():
    assert normalize_text("a \n\t b\u00a0 c") == "a b c"
