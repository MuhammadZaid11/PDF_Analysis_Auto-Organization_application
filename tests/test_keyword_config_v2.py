"""Draft editing for the advanced rule fields: variants, case sensitivity, negative keywords, per-category minimum,
normalization options. Everything must survive save -> reload and show up in the change preview."""
import json

import pytest

from src import keyword_config as kc
from src.classifier import Classifier
from src.config import load_analysis_config
from tests.conftest import TEST_RULES, write_rules


@pytest.fixture
def rules_path(tmp_path):
    return write_rules(tmp_path / "word_analysis.json")


@pytest.fixture
def draft(rules_path):
    return kc.draft_from_config(load_analysis_config(rules_path))


def saved(draft, path, tmp_path):
    kc.save_draft(draft, path, backup_dir=tmp_path / "bak")
    return json.loads(path.read_text(encoding="utf-8")), load_analysis_config(path)


def test_variants_case_and_negative_keywords_survive_save_and_reload(draft, rules_path, tmp_path):
    errors = kc.set_keywords(draft, "PROCUREMENT", [
        {"term": "tender", "weight": 1, "aliases": "bid", "variants": "tendr, tendur", "case_sensitive": False},
        {"term": "RFP", "weight": 2, "aliases": "", "variants": "", "case_sensitive": True}])
    assert errors == []
    assert kc.set_negative_keywords(draft, "PROCUREMENT", [{"term": "stock exchange", "weight": 0.5}]) == []
    kc.update_category(draft, "PROCUREMENT", description="p", weight=1.0, exclusions=[], minimum_keyword_matches=2)
    data, config = saved(draft, rules_path, tmp_path)
    cat = data["categories"]["PROCUREMENT"]
    assert cat["keywords"][0] == {"term": "tender", "aliases": ["bid"], "variants": ["tendr", "tendur"]}
    assert cat["keywords"][1] == {"term": "RFP", "weight": 2.0, "case_sensitive": True}
    assert cat["negative_keywords"] == [{"term": "stock exchange", "weight": 0.5}] and cat["minimum_keyword_matches"] == 2
    parsed = config.categories["PROCUREMENT"]
    assert parsed.keywords[0].variants == ("tendr", "tendur") and parsed.keywords[1].case_sensitive
    assert parsed.negative_keywords[0].weight == 0.5 and parsed.minimum_keyword_matches == 2
    result = Classifier(config).classify([(1, "the RFP and a tendur")])
    assert result.matched_keywords == ["tender", "RFP"] and result.strength == "strong"


def test_default_options_keep_the_file_compact_and_unchanged_style(draft, rules_path, tmp_path):
    data, _ = saved(draft, rules_path, tmp_path)
    assert "normalization" not in data
    assert "negative_keywords" not in data["categories"]["PROCUREMENT"]
    assert "minimum_keyword_matches" not in data["categories"]["PROCUREMENT"]


def test_editor_rows_without_the_new_columns_keep_existing_variants(draft):
    kc.set_keywords(draft, "PROCUREMENT", [{"term": "tender", "weight": 1, "aliases": "", "variants": "tendr", "case_sensitive": True}])
    assert kc.set_keywords(draft, "PROCUREMENT", [{"term": "tender", "weight": 1.5, "aliases": "bid"}]) == []   # an older caller
    kw = draft["categories"]["PROCUREMENT"]["keywords"][0]
    assert kw["variants"] == ["tendr"] and kw["case_sensitive"] is True and kw["weight"] == 1.5


def test_duplicates_across_terms_aliases_and_variants_are_rejected_and_draft_unchanged(draft):
    before = [dict(k) for k in draft["categories"]["PROCUREMENT"]["keywords"]]
    errors = kc.set_keywords(draft, "PROCUREMENT", [
        {"term": "tender", "aliases": "", "variants": "Bid-Notice"},
        {"term": "bid notice", "aliases": "", "variants": ""}])
    assert any("Duplicate" in e for e in errors)
    assert draft["categories"]["PROCUREMENT"]["keywords"] == before


def test_invalid_rows_give_clear_errors(draft):
    errors = kc.set_keywords(draft, "PROCUREMENT", [{"term": "--"}, {"term": "ok", "weight": 0},
                                                      {"term": "fine", "variants": "//"}])
    assert len(errors) == 3 and "letter or digit" in errors[0] and "greater than 0" in errors[1]


def test_negative_keyword_cannot_clash_with_a_positive_keyword_and_system_categories_refuse(draft):
    errors = kc.set_negative_keywords(draft, "PROCUREMENT", [{"term": "Tender"}])
    assert errors and "cannot also be negative" in errors[0]
    assert draft["categories"]["PROCUREMENT"]["negative_keywords"] == []
    kc.set_negative_keywords(draft, "PROCUREMENT", [{"term": "stock exchange"}])
    errors = kc.set_keywords(draft, "PROCUREMENT", [{"term": "stock exchange"}])
    assert errors and "also a negative keyword" in errors[0]
    with pytest.raises(ValueError):
        kc.set_negative_keywords(draft, "REVIEW_REQUIRED", [{"term": "x"}])


def test_category_minimum_is_validated_and_can_be_reset(draft):
    kc.update_category(draft, "FINANCE_BUDGET", description="f", weight=1.0, exclusions=[], minimum_keyword_matches=3)
    assert draft["categories"]["FINANCE_BUDGET"]["minimum_keyword_matches"] == 3
    kc.update_category(draft, "FINANCE_BUDGET", description="f", weight=1.0, exclusions=[], minimum_keyword_matches=None)
    assert draft["categories"]["FINANCE_BUDGET"]["minimum_keyword_matches"] is None
    kc.update_category(draft, "FINANCE_BUDGET", description="f2", weight=1.0, exclusions=[])      # not passed -> untouched
    with pytest.raises(ValueError):
        kc.update_category(draft, "FINANCE_BUDGET", description="f", weight=1.0, exclusions=[], minimum_keyword_matches=-1)


def test_normalization_options_are_saved_only_when_changed_and_reach_the_classifier(draft, rules_path, tmp_path):
    kc.update_settings(draft, join_hyphenated_line_breaks=False)
    data, config = saved(draft, rules_path, tmp_path)
    assert data["normalization"]["join_hyphenated_line_breaks"] is False
    assert config.normalization.join_hyphenated_line_breaks is False and config.normalization.normalize_arabic_script


def test_change_preview_lists_the_new_kinds_of_changes(draft):
    old = json.loads(json.dumps(draft))
    kc.set_keywords(draft, "PROCUREMENT", [{"term": "tender", "variants": "tendr"}, {"term": "procurement"}])
    kc.set_negative_keywords(draft, "PROCUREMENT", [{"term": "stock exchange"}])
    kc.update_category(draft, "PROCUREMENT", description="procurement", weight=1.0, exclusions=[], minimum_keyword_matches=2)
    kc.update_settings(draft, ignore_latin_diacritics=False)
    lines = "\n".join(kc.diff_drafts(old, draft))
    assert "keyword 'tender' changed" in lines and "+ negative keyword 'stock exchange'" in lines
    assert "minimum distinct keywords global -> 2" in lines and "normalization" in lines
    assert kc.diff_drafts(draft, json.loads(json.dumps(draft))) == []


def test_import_of_a_v2_file_roundtrips_and_a_bad_one_changes_nothing(draft, rules_path, tmp_path):
    kc.set_negative_keywords(draft, "PROCUREMENT", [{"term": "stock exchange", "weight": 2}])
    exported = kc.export_text(draft).encode("utf-8")
    assert kc.import_draft(exported)["categories"]["PROCUREMENT"]["negative_keywords"][0]["weight"] == 2
    before = rules_path.read_bytes()
    bad = json.loads(exported)
    bad["categories"]["PROCUREMENT"]["negative_keywords"] = ["tender"]           # clashes with a keyword
    with pytest.raises(Exception):
        kc.import_draft(json.dumps(bad).encode("utf-8"))
    assert rules_path.read_bytes() == before
    assert TEST_RULES["categories"]["PROCUREMENT"]["keywords"] == ["tender", "procurement"]
