import json

import pytest

from src import keyword_config as kc
from src.config import ConfigError, load_analysis_config
from tests.conftest import TEST_RULES, write_rules


@pytest.fixture
def rules_path(tmp_path):
    return write_rules(tmp_path / "word_analysis.json")


@pytest.fixture
def draft(rules_path):
    return kc.draft_from_config(load_analysis_config(rules_path))


def save(draft, path, tmp_path, **kw):
    return kc.save_draft(draft, path, backup_dir=tmp_path / "backups", **kw)


def test_initial_categories_are_loaded_from_the_saved_file(draft):
    assert list(draft["categories"]) == ["SDPMS_PROJECT", "FINANCE_BUDGET", "PROCUREMENT", "REVIEW_REQUIRED", "PROCESSING_ERROR"]


def test_real_file_round_trips_with_all_six_categories():
    from src.config import PROJECT_DIR
    cfg = load_analysis_config(PROJECT_DIR / "word_analysis.json")
    d = kc.draft_from_config(cfg)
    assert list(d["categories"]) == list(cfg.categories) and len(d["categories"]) == 6
    assert kc.validate_draft(d)[1] == []


def test_saving_and_reloading_keyword_changes(draft, rules_path, tmp_path):
    kc.add_keywords(draft, "PROCUREMENT", "auction\nreverse auction")
    kc.set_keywords(draft, "FINANCE_BUDGET", [{"term": "expenditure", "weight": 2, "aliases": "spending, outlay"},
                                              {"term": "budget allocation", "weight": 1, "aliases": ""}])
    saved = save(draft, rules_path, tmp_path)
    assert saved.content_hash != load_analysis_config(write_rules(tmp_path / "other.json")).content_hash
    reloaded = load_analysis_config(rules_path)           # fresh read from disk = "after restart"
    assert [k.term for k in reloaded.categories["PROCUREMENT"].keywords] == ["tender", "procurement", "auction", "reverse auction"]
    expenditure = reloaded.categories["FINANCE_BUDGET"].keywords[0]
    assert expenditure.weight == 2 and expenditure.aliases == ("spending", "outlay")


def test_saved_rules_drive_classification_without_code_changes(draft, rules_path, tmp_path):
    from src.classifier import Classifier
    kc.add_keywords(draft, "PROCUREMENT", "auction")
    cfg = save(draft, rules_path, tmp_path)
    assert Classifier(cfg).classify([(1, "the auction was held")]).primary_category == "PROCUREMENT"


def test_add_and_delete_categories(draft, rules_path, tmp_path):
    assert kc.add_category(draft, "LEGAL", "court matters") == "LEGAL"
    order = list(draft["categories"])
    assert order.index("LEGAL") < order.index("REVIEW_REQUIRED")          # system categories stay last
    _, problems = kc.validate_draft(draft)
    assert any("no keywords" in p for p in problems)                        # clear error until keywords exist
    kc.add_keywords(draft, "LEGAL", "court order, legal notice")
    cfg = save(draft, rules_path, tmp_path)
    assert "LEGAL" in cfg.content_categories
    kc.delete_category(draft, "LEGAL")
    cfg = save(draft, rules_path, tmp_path)
    assert "LEGAL" not in load_analysis_config(rules_path).categories


def test_system_categories_are_protected(draft):
    for name in ("REVIEW_REQUIRED", "PROCESSING_ERROR"):
        with pytest.raises(ValueError):
            kc.delete_category(draft, name)
        with pytest.raises(ValueError):
            kc.rename_category(draft, name, "OTHER")
        with pytest.raises(ValueError):
            kc.add_keywords(draft, name, "something")


def test_duplicate_and_invalid_category_names_are_rejected(draft):
    for bad in ("procurement", "Procurement ", "review_required", "../evil", "has space", "", "x" * 61):
        with pytest.raises(ValueError):
            kc.add_category(draft, bad)
    with pytest.raises(ValueError):
        kc.rename_category(draft, "PROCUREMENT", "finance_budget")


def test_rename_category_keeps_keywords_and_order(draft):
    kc.rename_category(draft, "PROCUREMENT", "TENDERING")
    assert list(draft["categories"])[2] == "TENDERING"
    assert [k["term"] for k in draft["categories"]["TENDERING"]["keywords"]] == ["tender", "procurement"]


def test_duplicate_keywords_are_prevented(draft):
    added, skipped = kc.add_keywords(draft, "PROCUREMENT", "Tender\nTENDER \nnew term\nnew-term\n\n")
    assert added == ["new term"] and skipped == ["Tender", "TENDER", "new-term"]
    errors = kc.set_keywords(draft, "PROCUREMENT", [{"term": "a b", "weight": 1}, {"term": "A-B", "weight": 1}])
    assert errors and "Duplicate" in errors[0]
    assert [k["term"] for k in draft["categories"]["PROCUREMENT"]["keywords"]][:2] == ["tender", "procurement"]  # unchanged on error


def test_alias_cannot_duplicate_another_keyword(draft):
    errors = kc.set_keywords(draft, "PROCUREMENT", [{"term": "tender", "aliases": "bid"}, {"term": "bid", "aliases": ""}])
    assert errors


def test_edit_and_remove_individual_keywords(draft):
    kc.remove_keyword(draft, "PROCUREMENT", "tender")
    assert [k["term"] for k in draft["categories"]["PROCUREMENT"]["keywords"]] == ["procurement"]
    assert kc.set_keywords(draft, "PROCUREMENT", [{"term": "procurement plan", "weight": 3.0, "aliases": ""}]) == []
    assert draft["categories"]["PROCUREMENT"]["keywords"][0]["weight"] == 3.0
    assert kc.set_keywords(draft, "PROCUREMENT", [{"term": "x", "weight": "abc"}])
    assert kc.set_keywords(draft, "PROCUREMENT", [{"term": "x", "weight": -1}])


def test_validation_errors_are_clear(draft):
    draft["categories"]["PROCUREMENT"]["keywords"] = []
    draft["minimum_keyword_matches"] = 0
    cfg, problems = kc.validate_draft(draft)
    assert cfg is None
    text = " ".join(problems)
    assert "PROCUREMENT" in text and "minimum_keyword_matches" in text


def test_invalid_draft_is_never_saved(draft, rules_path, tmp_path):
    before = rules_path.read_bytes()
    draft["categories"]["PROCUREMENT"]["keywords"] = []
    with pytest.raises(ConfigError):
        save(draft, rules_path, tmp_path)
    assert rules_path.read_bytes() == before
    assert not list((tmp_path / "backups").glob("*")) if (tmp_path / "backups").exists() else True


def test_importing_invalid_json_keeps_previous_configuration(draft, rules_path, tmp_path):
    before = rules_path.read_bytes()
    for bad in (b"{ not json", b"[1, 2]", b'{"categories": {}}', b"\xff\xfe\x00",
                json.dumps({"categories": {"X": {"keywords": ["a", "a"]}}}).encode()):
        with pytest.raises(ConfigError):
            kc.import_draft(bad)
    assert rules_path.read_bytes() == before
    assert kc.validate_draft(draft)[1] == []     # the working draft is untouched too


def test_importing_valid_json_creates_a_draft_that_is_not_saved_yet(rules_path, tmp_path):
    imported = json.loads(json.dumps(TEST_RULES))
    imported["categories"]["LEGAL"] = {"keywords": ["court order"]}
    before = rules_path.read_bytes()
    new_draft = kc.import_draft(json.dumps(imported).encode("utf-8"))
    assert "LEGAL" in new_draft["categories"]
    assert rules_path.read_bytes() == before        # nothing saved until the user confirms
    save(new_draft, rules_path, tmp_path)
    assert "LEGAL" in load_analysis_config(rules_path).categories


def test_export_produces_importable_json(draft):
    text = kc.export_text(draft)
    again = kc.import_draft(text.encode("utf-8"))
    assert kc.diff_drafts(draft, again) == []


def test_diff_preview_lists_changes(draft):
    import copy
    new = copy.deepcopy(draft)
    kc.add_keywords(new, "PROCUREMENT", "auction")
    kc.remove_keyword(new, "FINANCE_BUDGET", "expenditure")
    kc.add_category(new, "LEGAL"); kc.add_keywords(new, "LEGAL", "court order")
    kc.delete_category(new, "SDPMS_PROJECT")
    new = kc.draft_from_data(kc.draft_to_data(new))
    kc.update_settings(new, minimum_keyword_matches=2)
    diff = "\n".join(kc.diff_drafts(draft, new))
    assert "+ keyword 'auction'" in diff and "- keyword 'expenditure'" in diff
    assert "ADDED category LEGAL" in diff and "DELETED category SDPMS_PROJECT" in diff
    assert "minimum_keyword_matches: 1 -> 2" in diff


def test_diff_understands_renames(draft):
    import copy
    new = copy.deepcopy(draft)
    kc.rename_category(new, "PROCUREMENT", "TENDERING")
    diff = kc.diff_drafts(draft, new, renames=[("PROCUREMENT", "TENDERING")])
    assert diff == ["RENAMED category PROCUREMENT -> TENDERING"]


def test_rename_chains_collapse():
    assert kc.compose_renames([("A", "B")], "B", "C") == [("A", "C")]
    assert kc.compose_renames([("A", "B")], "B", "A") == []


def test_cross_category_duplicates_only_warn(draft):
    kc.add_keywords(draft, "FINANCE_BUDGET", "tender")
    assert kc.validate_draft(draft)[1] == []
    assert any("tender" in w for w in kc.cross_category_warnings(draft))


def test_saving_keeps_a_backup_and_never_overwrites_external_edits_silently(draft, rules_path, tmp_path):
    base = kc.file_version(rules_path.read_bytes())
    kc.add_keywords(draft, "PROCUREMENT", "auction")
    save(draft, rules_path, tmp_path, base_version=base)
    assert len(list((tmp_path / "backups").glob("word_analysis_*.json"))) == 1   # previous version kept
    # someone edits the file outside the dashboard, then the stale draft tries to save
    edited = json.loads(rules_path.read_text(encoding="utf-8"))
    edited["categories"]["PROCUREMENT"]["keywords"].append("external edit")
    rules_path.write_text(json.dumps(edited), encoding="utf-8")
    kc.add_keywords(draft, "PROCUREMENT", "another")
    with pytest.raises(kc.ConfigConflict):
        save(draft, rules_path, tmp_path, base_version=base)
    assert "external edit" in rules_path.read_text(encoding="utf-8")
    save(draft, rules_path, tmp_path, base_version=base, overwrite=True)     # explicit override works
    assert "external edit" not in rules_path.read_text(encoding="utf-8")


def test_recovery_from_a_broken_rules_file(draft, rules_path, tmp_path):
    save(draft, rules_path, tmp_path)
    kc.add_keywords(draft, "PROCUREMENT", "auction")
    save(draft, rules_path, tmp_path)                 # two backups now exist
    rules_path.write_text("{ broken", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_analysis_config(rules_path)               # error is reported, not hidden
    backups = kc.valid_backups(rules_path, tmp_path / "backups")
    assert backups
    cfg = kc.restore_backup(rules_path, backups[0])
    assert cfg.categories and list(rules_path.parent.glob("word_analysis.json.broken_*"))  # broken file kept aside


def test_restore_refuses_an_invalid_backup(rules_path, tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("nope", encoding="utf-8")
    before = rules_path.read_bytes()
    with pytest.raises(ConfigError):
        kc.restore_backup(rules_path, bad)
    assert rules_path.read_bytes() == before


def test_unicode_keywords_survive_a_save(draft, rules_path, tmp_path):
    kc.add_keywords(draft, "PROCUREMENT", "ٹینڈر")
    save(draft, rules_path, tmp_path)
    assert "ٹینڈر" in rules_path.read_text(encoding="utf-8")
    assert load_analysis_config(rules_path).categories["PROCUREMENT"].keywords[-1].term == "ٹینڈر"
