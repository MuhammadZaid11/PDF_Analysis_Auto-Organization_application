import json
from dataclasses import replace

import pytest

from src import settings_store as store
from src.config import ConfigError, Settings, atomic_write_text, load_settings, validate_runtime_paths
from tests.conftest import make_pdf


@pytest.fixture
def base(tmp_path):
    return load_settings(environ={"PDF_SOURCE_DIR": str(tmp_path / "src"), "PDF_OUTPUT_DIR": str(tmp_path / "out"),
                                  "DATABASE_PATH": str(tmp_path / "db" / "x.db"), "REPORT_DIR": str(tmp_path / "rep")},
                         base_dir=tmp_path)


@pytest.fixture
def store_path(tmp_path):
    return tmp_path / "data" / "app_settings.json"


def test_env_provides_defaults_when_nothing_is_saved(base, store_path):
    assert store.load_effective_settings(base, store_path) == base
    assert not store_path.exists()           # loading never creates files


def test_folder_locations_persist_across_restart(base, store_path, tmp_path):
    new = replace(base, source_dir=tmp_path / "other_pdfs", output_dir=tmp_path / "other_out",
                  report_dir=tmp_path / "other_rep", database_path=tmp_path / "other.db",
                  ocr_work_dir=tmp_path / "ocr_tmp", batch_size=10, ocr_enabled=True, ocr_languages="eng+urd")
    store.save_settings(new, store_path)
    # "restart": fresh objects, only the .env defaults and the saved file exist
    restored = store.load_effective_settings(base, store_path)
    assert restored.source_dir == (tmp_path / "other_pdfs").resolve()
    assert restored.output_dir == (tmp_path / "other_out").resolve()
    assert restored.report_dir == (tmp_path / "other_rep").resolve()
    assert restored.database_path == (tmp_path / "other.db").resolve()
    assert restored.ocr_work_dir == (tmp_path / "ocr_tmp").resolve()
    assert (restored.batch_size, restored.ocr_enabled, restored.ocr_languages) == (10, True, "eng+urd")
    assert restored.word_analysis_file == base.word_analysis_file       # not stored -> still from .env


def test_saving_keeps_previous_version_as_backup(base, store_path, tmp_path):
    store.save_settings(base, store_path)
    store.save_settings(replace(base, batch_size=7), store_path)
    assert len(store.list_backups(store_path)) == 1
    assert json.loads(store.list_backups(store_path)[0].read_text())["settings"]["batch_size"] == base.batch_size


def test_optional_ocr_dir_can_be_cleared(base, store_path, tmp_path):
    store.save_settings(replace(base, ocr_work_dir=tmp_path / "ocr"), store_path)
    store.save_settings(replace(base, ocr_work_dir=None), store_path)
    assert store.load_effective_settings(base, store_path).ocr_work_dir is None


@pytest.mark.parametrize("content", ["{ broken", "[]", json.dumps({"paths": {"source_dir": ""}}),
                                     json.dumps({"settings": {"batch_size": 0}}),
                                     json.dumps({"settings": {"ocr_enabled": "yes"}}),
                                     json.dumps({"settings": {"ocr_languages": "eng urd"}})])
def test_malformed_saved_settings_raise_clear_errors_and_are_not_touched(base, store_path, content):
    store_path.parent.mkdir(parents=True)
    store_path.write_text(content, encoding="utf-8")
    with pytest.raises(ConfigError):
        store.load_effective_settings(base, store_path)
    assert store_path.read_text(encoding="utf-8") == content     # never silently rewritten


def test_explicit_recovery_options(base, store_path):
    store.save_settings(base, store_path)
    store.save_settings(replace(base, batch_size=9), store_path)
    store_path.write_text("{ broken", encoding="utf-8")
    with pytest.raises(ConfigError):
        store.load_effective_settings(base, store_path)
    store.restore_latest_backup(base, store_path)
    assert store.load_effective_settings(base, store_path).batch_size == base.batch_size
    assert list(store_path.parent.glob("app_settings.json.broken_*"))      # broken copy kept for inspection
    store.reset_to_env_defaults(store_path)
    assert not store_path.exists() and store.load_effective_settings(base, store_path) == base


def test_atomic_write_leaves_no_temp_file_and_survives_failure(tmp_path, monkeypatch):
    target = tmp_path / "cfg.json"
    atomic_write_text(target, "one")
    import os as _os
    monkeypatch.setattr(_os, "replace", lambda *a, **k: (_ for _ in ()).throw(OSError("disk error")))
    with pytest.raises(OSError):
        atomic_write_text(target, "two")
    monkeypatch.undo()
    assert target.read_text() == "one"                  # previous content intact


# ------------------------------------------------------------------ path validation
def paths(tmp_path, **over):
    args = dict(source_dir=tmp_path / "src", output_dir=tmp_path / "out", report_dir=tmp_path / "rep",
                database_path=tmp_path / "db" / "a.db", ocr_work_dir=None)
    args.update(over)
    return args


def test_valid_paths_pass_and_nothing_is_created(tmp_path):
    (tmp_path / "src").mkdir()
    errors, warnings = validate_runtime_paths(**paths(tmp_path))
    assert errors == [] and warnings == []
    assert not (tmp_path / "out").exists() and not (tmp_path / "rep").exists() and not (tmp_path / "db").exists()


def test_source_must_exist(tmp_path):
    errors, _ = validate_runtime_paths(**paths(tmp_path))
    assert any("Source folder does not exist" in e for e in errors)


def test_output_cannot_be_inside_or_equal_to_source_and_vice_versa(tmp_path):
    (tmp_path / "src").mkdir()
    for out in (tmp_path / "src", tmp_path / "src" / "copies", tmp_path):
        errors, _ = validate_runtime_paths(**paths(tmp_path, output_dir=out))
        assert errors, out


def test_reports_database_and_ocr_inside_source(tmp_path):
    (tmp_path / "src").mkdir()
    errors, warnings = validate_runtime_paths(**paths(
        tmp_path, report_dir=tmp_path / "src" / "r", database_path=tmp_path / "src" / "a.db",
        ocr_work_dir=tmp_path / "src" / "ocr"))
    assert any("OCR working folder must not be inside the source" in e for e in errors)
    assert len(warnings) == 2


def test_database_path_must_be_a_file_with_db_extension(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "folder").mkdir()
    errors, _ = validate_runtime_paths(**paths(tmp_path, database_path=tmp_path / "folder"))
    assert any("must be a file" in e for e in errors)
    errors, _ = validate_runtime_paths(**paths(tmp_path, database_path=tmp_path / "data.txt"))
    assert any(".db" in e for e in errors)


def test_report_path_that_is_a_file_is_rejected(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "rep").write_text("x")
    errors, _ = validate_runtime_paths(**paths(tmp_path))
    assert any("Report path is not a folder" in e for e in errors)


def test_unreachable_drive_is_rejected(tmp_path):
    (tmp_path / "src").mkdir()
    errors, _ = validate_runtime_paths(**paths(tmp_path, report_dir=type(tmp_path)("Q:/definitely/missing/reports")))
    if not type(tmp_path)("Q:/").exists():
        assert any("cannot be created" in e for e in errors)


def test_settings_dataclass_accepts_missing_ocr_dir(tmp_path):
    s = Settings(source_dir=tmp_path, output_dir=tmp_path, word_analysis_file=tmp_path, database_path=tmp_path,
                 report_dir=tmp_path, log_dir=tmp_path)
    assert s.ocr_work_dir is None
