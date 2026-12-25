import threading
import time

from src.pdf_inventory import sha256_file
from tests.conftest import make_image_pdf, make_locked_pdf, make_pdf

TENDER = "This notice invites a tender for road construction works under the program."
BUDGET = "The annual expenditure statement is attached with budget allocation details."
PROJECT = "SD-PMS development scheme PC-I has been prepared for approval by the committee."
NOTHING = "A cheerful letter about gardening, flowers and the weather in spring season."


def snapshot(folder):
    return {p.name: (sha256_file(p), p.stat().st_mtime_ns) for p in folder.rglob("*.pdf")}


def test_full_pipeline_classifies_everything(workspace):
    make_pdf(workspace.source / "tender.pdf", [TENDER])
    make_pdf(workspace.source / "sub" / "project.pdf", [PROJECT])
    make_pdf(workspace.source / "other.pdf", [NOTHING])
    make_image_pdf(workspace.source / "scan.pdf")
    make_locked_pdf(workspace.source / "locked.pdf")
    (workspace.source / "broken.pdf").write_bytes(b"not a pdf at all")
    make_pdf(workspace.source / "blank.pdf", [""])
    before = snapshot(workspace.source)

    assert workspace.processor.scan()["new"] == 7
    summary = workspace.processor.run()
    assert (summary.selected, summary.processed, summary.failed) == (7, 7, 2)

    rows = {d["file_name"]: d for d in workspace.db.list_documents()}
    assert rows["tender.pdf"]["primary_category"] == "PROCUREMENT"
    assert rows["project.pdf"]["primary_category"] == "SDPMS_PROJECT"
    assert rows["other.pdf"]["primary_category"] == "REVIEW_REQUIRED"
    assert rows["other.pdf"]["review_status"] == "pending"
    assert rows["scan.pdf"]["extraction_status"] == "scanned" and rows["scan.pdf"]["ocr_status"] == "recommended"
    assert rows["scan.pdf"]["primary_category"] == "REVIEW_REQUIRED"
    assert rows["blank.pdf"]["extraction_status"] == "empty"
    assert rows["locked.pdf"]["primary_category"] == "PROCESSING_ERROR"
    assert rows["locked.pdf"]["extraction_status"] == "password" and rows["locked.pdf"]["error_details"]
    assert rows["broken.pdf"]["processing_status"] == "failed"
    assert workspace.db.stats()["remaining"] == 0
    assert snapshot(workspace.source) == before  # sources untouched


def test_inventory_fields_are_recorded(workspace):
    make_pdf(workspace.source / "sub" / "tender.pdf", [TENDER, BUDGET])
    workspace.processor.scan()
    workspace.processor.run()
    row = workspace.db.list_documents()[0]
    assert row["relative_path"].endswith("tender.pdf") and "sub" in row["relative_path"]
    assert row["page_count"] == 2 and len(row["sha256"]) == 64 and row["text_length"] > 50
    assert row["processed_at"] and row["file_size"] > 0
    assert row["evidence"] and '"page"' in row["evidence"]


def test_pilot_limit_and_resume(workspace):
    for i in range(5):
        make_pdf(workspace.source / f"d{i}.pdf", [TENDER + f" number {i}"])
    workspace.processor.scan()
    assert workspace.processor.run(limit=2).processed == 2
    assert workspace.db.stats()["remaining"] == 3
    assert workspace.processor.run().processed == 3  # resumes with the rest only
    assert workspace.processor.run().processed == 0  # nothing left


def test_stop_event_checkpoints_safely(workspace):
    for i in range(5):
        make_pdf(workspace.source / f"d{i}.pdf", [TENDER + f" number {i}"])
    workspace.processor.scan()
    stop = threading.Event()

    def progress(done, total, name):
        if done == 2:
            stop.set()

    summary = workspace.processor.run(stop_event=stop, progress=progress)
    assert summary.stopped and summary.processed == 2
    stats = workspace.db.stats()
    assert stats["processed"] == 2 and stats["remaining"] == 3


def test_rescan_skips_unchanged_and_reprocesses_changed(workspace):
    pdf = make_pdf(workspace.source / "a.pdf", [TENDER])
    make_pdf(workspace.source / "b.pdf", [BUDGET])
    workspace.processor.scan()
    workspace.processor.run()
    assert workspace.processor.scan()["unchanged"] == 2
    assert workspace.processor.run().processed == 0

    time.sleep(0.02)
    make_pdf(pdf, [PROJECT])  # file content changes
    counts = workspace.processor.scan()
    assert counts["changed"] == 1
    assert workspace.processor.run().processed == 1
    rows = {d["file_name"]: d for d in workspace.db.list_documents()}
    assert rows["a.pdf"]["primary_category"] == "SDPMS_PROJECT"
    assert len(rows) == 2  # no duplicate record


def test_retry_failed_documents(workspace):
    bad = workspace.source / "fixme.pdf"
    bad.write_bytes(b"garbage")
    workspace.processor.scan()
    assert workspace.processor.run().failed == 1
    assert workspace.processor.run().processed == 0                    # failures are not retried automatically
    make_pdf(bad, [TENDER])                                            # user repairs the file
    workspace.processor.scan()
    assert workspace.processor.run(retry_failed=True).failed == 0
    assert workspace.db.list_documents()[0]["primary_category"] == "PROCUREMENT"


def test_exception_in_one_document_does_not_stop_batch(workspace, monkeypatch):
    make_pdf(workspace.source / "a.pdf", [TENDER])
    make_pdf(workspace.source / "b.pdf", [BUDGET + " " + BUDGET])
    workspace.processor.scan()
    import src.pdf_extractor as px
    real = px.iter_pdf_pages

    def flaky(path, result, **kw):
        if path.name == "a.pdf":
            raise RuntimeError("boom")
        yield from real(path, result, **kw)

    monkeypatch.setattr(px, "iter_pdf_pages", flaky)
    summary = workspace.processor.run()
    assert summary.processed == 2 and summary.failed == 1
    rows = {d["file_name"]: d for d in workspace.db.list_documents()}
    assert rows["a.pdf"]["processing_status"] == "failed" and "boom" in rows["a.pdf"]["error_details"]
    assert rows["b.pdf"]["processing_status"] == "done"


def test_duplicates_are_detected(workspace):
    first = make_pdf(workspace.source / "a.pdf", [TENDER])
    (workspace.source / "copy.pdf").write_bytes(first.read_bytes())
    workspace.processor.scan()
    workspace.processor.run()
    assert {d["duplicate_status"] for d in workspace.db.list_documents()} == {"original", "duplicate"}


def test_own_output_and_reports_are_not_analyzed(workspace):
    make_pdf(workspace.source / "a.pdf", [TENDER])
    # a misconfigured layout where reports/logs live inside the source tree
    reports = workspace.source / "reports"
    make_pdf(reports / "generated.pdf", [TENDER])
    from dataclasses import replace
    workspace.processor.settings = replace(workspace.settings, report_dir=reports)
    workspace.processor.scan()
    assert [d["file_name"] for d in workspace.db.list_documents()] == ["a.pdf"]


def test_rule_change_requeues_documents(workspace, analysis_file):
    import json
    from src.config import load_analysis_config
    from src.processor import Processor
    make_pdf(workspace.source / "a.pdf", ["The auction of equipment will take place with no other keywords."])
    workspace.processor.scan()
    workspace.processor.run()
    assert workspace.db.list_documents()[0]["primary_category"] == "REVIEW_REQUIRED"

    rules = json.loads(analysis_file.read_text())
    rules["categories"]["PROCUREMENT"]["keywords"].append("auction")
    analysis_file.write_text(json.dumps(rules))
    new = load_analysis_config(analysis_file)
    proc = Processor(workspace.settings, new, workspace.db)
    assert workspace.db.reset_stale(new.content_hash) == 1
    proc.run()
    assert workspace.db.list_documents()[0]["primary_category"] == "PROCUREMENT"


def test_full_text_is_stored_only_when_enabled(workspace):
    from dataclasses import replace
    make_pdf(workspace.source / "a.pdf", [TENDER])
    workspace.processor.scan()
    workspace.processor.run()
    doc = workspace.db.list_documents()[0]
    assert workspace.db.get_full_text(doc["id"]) is None

    workspace.processor.settings = replace(workspace.settings, store_full_text=True)
    workspace.db.reset_stale("different")
    workspace.processor.run()
    assert "tender" in workspace.db.get_full_text(doc["id"])


def test_invalid_paths_block_scanning(workspace):
    from dataclasses import replace
    import pytest
    from src.config import ConfigError
    workspace.processor.settings = replace(workspace.settings, output_dir=workspace.source / "out")
    with pytest.raises(ConfigError):
        workspace.processor.scan()
