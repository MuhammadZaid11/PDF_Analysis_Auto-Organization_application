import json
from pathlib import Path

import pytest

from src.config import (
    PROJECT_DIR, ConfigError, load_analysis_config, load_settings, validate_paths,
)
from tests.conftest import TEST_RULES, write_rules

ENV = {"PDF_SOURCE_DIR": "D:/in", "PDF_OUTPUT_DIR": "D:/out"}


def test_load_settings_defaults_and_overrides(tmp_path):
    s = load_settings(environ={**ENV, "BATCH_SIZE": "20", "OCR_ENABLED": "TRUE"}, base_dir=tmp_path)
    assert s.batch_size == 20 and s.ocr_enabled is True
    assert s.auto_copy_enabled is False  # copying is off by default
    assert s.database_path == (tmp_path / "data" / "pdf_analysis.db").resolve()


def test_load_settings_reports_every_problem():
    with pytest.raises(ConfigError) as err:
        load_settings(environ={"BATCH_SIZE": "abc", "OCR_ENABLED": "maybe"})
    text = str(err.value)
    assert "PDF_SOURCE_DIR" in text and "PDF_OUTPUT_DIR" in text
    assert "BATCH_SIZE" in text and "OCR_ENABLED" in text


def test_missing_env_file_gives_clear_error(tmp_path):
    with pytest.raises(ConfigError, match=".env.example"):
        load_settings(base_dir=tmp_path)


def test_env_file_is_read(tmp_path):
    (tmp_path / ".env").write_text("PDF_SOURCE_DIR=D:/a\nPDF_OUTPUT_DIR=D:/b\nBATCH_SIZE=7\n", encoding="utf-8")
    assert load_settings(base_dir=tmp_path).batch_size == 7


def test_real_word_analysis_file_is_valid():
    cfg = load_analysis_config(PROJECT_DIR / "word_analysis.json")
    assert set(cfg.categories) == {
        "SDPMS_PROJECT", "FINANCE_BUDGET", "PROCUREMENT", "POLICY_GUIDELINES",
        "REVIEW_REQUIRED", "PROCESSING_ERROR",
    }
    assert cfg.content_categories == ["SDPMS_PROJECT", "FINANCE_BUDGET", "PROCUREMENT", "POLICY_GUIDELINES"]


def test_analysis_config_loads_aliases_and_defaults(analysis):
    rule = analysis.categories["SDPMS_PROJECT"].keywords[0]
    assert rule.term == "SD-PMS" and rule.aliases == ("SD PMS",)
    assert analysis.categories["SDPMS_PROJECT"].keywords[1].weight == 1.0
    assert analysis.categories["REVIEW_REQUIRED"].system


def test_missing_analysis_file_is_an_error(tmp_path):
    with pytest.raises(ConfigError, match="not found"):
        load_analysis_config(tmp_path / "nope.json")


def test_invalid_json_reports_line(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text('{\n "categories": {\n  oops\n}', encoding="utf-8")
    with pytest.raises(ConfigError, match="not valid JSON.*line 3"):
        load_analysis_config(bad)


@pytest.mark.parametrize("mutate, message", [
    (lambda r: r["categories"].pop("PROCESSING_ERROR"), "PROCESSING_ERROR"),
    (lambda r: r["categories"]["PROCUREMENT"].update(keywords=[]), "no keywords"),
    (lambda r: r["categories"]["PROCUREMENT"].update(keywords=["a", "A"]), "duplicate keyword"),
    (lambda r: r["categories"].update({"../evil": {"keywords": ["x"]}}), "invalid"),
    (lambda r: r["categories"]["REVIEW_REQUIRED"].update(keywords=["x"]), "must not have keywords"),
    (lambda r: r.update(minimum_keyword_matches="two"), "minimum_keyword_matches"),
    (lambda r: r["categories"]["PROCUREMENT"].update(keywords=[{"weight": 2}]), "term"),
])
def test_invalid_analysis_configs_are_rejected(tmp_path, mutate, message):
    rules = json.loads(json.dumps(TEST_RULES))
    mutate(rules)
    with pytest.raises(ConfigError, match=message):
        load_analysis_config(write_rules(tmp_path / "r.json", rules))


def test_env_min_matches_is_a_floor(analysis_file):
    assert load_analysis_config(analysis_file, min_matches_floor=3).minimum_keyword_matches == 3


def test_content_hash_changes_with_file(tmp_path):
    path = write_rules(tmp_path / "r.json")
    first = load_analysis_config(path).content_hash
    rules = json.loads(json.dumps(TEST_RULES))
    rules["categories"]["PROCUREMENT"]["keywords"].append("auction")
    write_rules(path, rules)
    assert load_analysis_config(path).content_hash != first


def test_validate_paths_accepts_separate_folders(tmp_path):
    (tmp_path / "src").mkdir()
    assert validate_paths(tmp_path / "src", tmp_path / "out") == []


def test_validate_paths_rejects_unsafe_combinations(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    assert validate_paths(src, src)                      # same folder
    assert validate_paths(src, src / "out")              # output inside source
    assert validate_paths(src, tmp_path)                 # source inside output
    assert validate_paths(tmp_path / "missing", tmp_path / "out")  # source missing
    assert validate_paths(src, Path(src.anchor))         # drive root
    assert validate_paths(src, PROJECT_DIR / "out")      # inside project folder
