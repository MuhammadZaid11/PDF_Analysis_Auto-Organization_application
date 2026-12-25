"""Streaming pipeline, stored explanations, timing, structured logging, job guard and OCR v2 (fake Tesseract)."""
import io
import json
import logging
import re
import subprocess
from dataclasses import replace

import pymupdf
import pytest

from src import pdf_extractor as px
from src.config import ConfigError, JsonFormatter, log_event
from src.database import JobBusyError
from src.processor import RunSummary, _Heartbeat
from tests.conftest import make_image_pdf, make_pdf

TENDER = "This notice invites a tender for road construction works under the program."


def done_rows(ws):
    return {d["file_name"]: d for d in ws.db.list_documents()}


# ------------------------------------------------------------------ pipeline
def test_result_stores_strength_rule_explanation_timing_and_rules_version(workspace):
    make_pdf(workspace.source / "t.pdf", [TENDER + " Also a tender again."])
    make_pdf(workspace.source / "none.pdf", ["Gardening and flowers are lovely this spring season weather."])
    workspace.processor.scan()
    workspace.processor.run()
    rows = done_rows(workspace)
    strong = rows["t.pdf"]
    details = json.loads(strong["classification_details"])
    assert strong["match_strength"] == "strong" and details["rule"] == "primary_category"
    assert details["categories"]["PROCUREMENT"]["qualified"] and details["thresholds"]["ambiguity_ratio"] == 0.8
    assert strong["processing_ms"] is not None and strong["processing_ms"] >= 0
    assert strong["config_hash"] == workspace.processor.analysis.content_hash
    assert rows["none.pdf"]["match_strength"] == "unmatched" and rows["none.pdf"]["primary_category"] == "REVIEW_REQUIRED"


def test_scanned_documents_are_unmatched_and_recommended_for_ocr_never_irrelevant(workspace):
    make_image_pdf(workspace.source / "scan.pdf")
    workspace.processor.scan()
    workspace.processor.run()
    row = done_rows(workspace)["scan.pdf"]
    assert (row["match_strength"], row["primary_category"], row["ocr_status"]) == ("unmatched", "REVIEW_REQUIRED", "recommended")
    assert json.loads(row["classification_details"])["rule"] == "no_readable_text"
    assert "OCR is needed" in row["classification_reason"] and row["review_status"] == "pending"


def test_pages_are_streamed_lazily_and_equal_the_one_shot_extraction(tmp_path):
    path = make_pdf(tmp_path / "multi.pdf", [f"page number {i} of the synthetic file" for i in range(1, 6)])
    result = px.ExtractionResult(px.OK)
    stream = px.iter_pdf_pages(path, result)
    first = next(stream)
    assert first[0] == 1 and result.page_count == 5 and result.status == px.OK     # nothing else was read yet
    assert result.text_length == len(first[1].strip())
    rest = list(stream)
    assert len(rest) == 4 and result.text_length > len(first[1].strip())
    assert [first, *rest] == px.extract_pdf(path).pages
    assert result.pages == []                                                      # the stream result holds no page text


def test_stream_reports_failures_without_raising(tmp_path):
    bad = tmp_path / "bad.pdf"
    bad.write_bytes(b"%PDF-1.4 this is not really a pdf")
    result = px.ExtractionResult(px.OK)
    assert list(px.iter_pdf_pages(bad, result)) == [] and result.failed and result.error


def test_page_text_is_stored_only_when_enabled_and_is_searchable(workspace):
    make_pdf(workspace.source / "t.pdf", ["intro page", TENDER])
    workspace.processor.scan()
    workspace.processor.run()
    doc = workspace.db.list_documents()[0]
    assert workspace.db.get_page_texts(doc["id"]) == [] and doc["text_indexed"] == 0          # confidential by default
    workspace.processor.settings = replace(workspace.settings, store_full_text=True)
    workspace.db.reset_documents([doc["id"]], "test")
    workspace.processor.run()
    pages = {p["page_no"]: p["text"] for p in workspace.db.get_page_texts(doc["id"])}
    assert set(pages) == {1, 2} and "tender" in pages[2]
    if workspace.db.fts_available:
        assert len(workspace.db.query("SELECT rowid FROM page_fts WHERE page_fts MATCH 'construction'")) == 1


def test_busy_database_refuses_before_any_document_is_touched(workspace, monkeypatch):
    make_pdf(workspace.source / "a.pdf", [TENDER])
    workspace.processor.scan()
    workspace.processor.run()
    doc = workspace.db.list_documents()[0]

    def busy():
        raise JobBusyError("another window is running a job")

    monkeypatch.setattr(workspace.db, "ensure_no_other_job", busy)
    with pytest.raises(JobBusyError):
        workspace.processor.run(doc_ids=[doc["id"]], mode="reanalysis")
    assert workspace.db.get_document(doc["id"])["processing_status"] == "done"          # not reset to pending
    assert len(workspace.db.list_jobs()) == 1                                           # no second job row


def test_heartbeat_writes_at_most_once_per_interval():
    calls = []

    class Stub:
        def touch_job(self, job_id):
            calls.append(job_id)

    beat = _Heartbeat(Stub(), 7)
    beat.beat()
    beat.beat()
    assert calls == []                                    # too soon
    beat.last -= 60
    beat.beat()
    beat.beat()
    assert calls == [7]


def test_run_summary_reports_throughput():
    s = RunSummary(selected=30, processed=30, failed=3, elapsed_s=60.0)
    assert s.docs_per_minute == 30.0 and "30.0/min" in str(s) and "failed 3" in str(s)
    assert RunSummary().docs_per_minute == 0.0


def test_a_real_run_logs_structured_events_without_document_text(workspace):
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    logger = logging.getLogger("sdpms")
    old_level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    try:
        make_pdf(workspace.source / "t.pdf", ["Confidential zebra sentence about a tender for roads."])
        workspace.processor.scan()
        workspace.processor.run()
        log_event(logger, "probe", text="SECRET BODY", snippet="SECRET SNIPPET", doc_id=5, note="x" * 500)
    finally:
        logger.removeHandler(handler)
        logger.setLevel(old_level)
    lines = [json.loads(line) for line in stream.getvalue().splitlines()]
    events = {e["event"]: e for e in lines}
    assert {"inventory_refreshed", "job_started", "job_finished"} <= set(events)
    assert events["job_finished"]["processed"] == 1 and "docs_per_min" in events["job_finished"]
    assert events["job_started"]["rules_version"] == workspace.processor.analysis.content_hash
    probe = events["probe"]
    assert "text" not in probe and "snippet" not in probe and probe["doc_id"] == 5 and len(probe["note"]) == 200
    assert "zebra" not in stream.getvalue().lower()


# ------------------------------------------------------------------ OCR v2 with a fake Tesseract
class FakeTesseract:
    def __init__(self, installed=("eng", "osd"), page_text=lambda page: f"{TENDER} (page {page})", returncode=0):
        self.installed, self.page_text, self.returncode, self.calls = installed, page_text, returncode, 0

    def __call__(self, args, timeout):
        if "--list-langs" in args:
            return subprocess.CompletedProcess(args, 0, f"List of available languages ({len(self.installed)}):\n"
                                               .encode() + "\n".join(self.installed).encode(), b"")
        if "--version" in args:
            return subprocess.CompletedProcess(args, 0, b"tesseract 5.3.0\n leptonica", b"")
        self.calls += 1
        if self.returncode:
            return subprocess.CompletedProcess(args, self.returncode, b"", b"boom")
        page = int(re.search(r"page_(\d+)\.png", args[1]).group(1))
        return subprocess.CompletedProcess(args, 0, self.page_text(page).encode(), b"")


@pytest.fixture
def fake(monkeypatch):
    tess = FakeTesseract()
    monkeypatch.setattr(px, "find_tesseract", lambda cmd="": "C:/fake/tesseract.exe")
    monkeypatch.setattr(px, "_run_hidden", tess)
    return tess


def two_page_scan(path):
    doc = pymupdf.open()
    for _ in range(2):
        page = doc.new_page()
        pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 60, 60))
        pix.clear_with(200)
        page.insert_image(pymupdf.Rect(50, 50, 300, 300), pixmap=pix)
    doc.save(str(path))
    doc.close()
    return path


def enable_ocr(ws, languages="eng"):
    ws.processor.settings = replace(ws.settings, ocr_enabled=True, ocr_languages=languages)


def scanned_workspace(ws, name="scan.pdf"):
    make_image_pdf(ws.source / name)
    ws.processor.scan()
    ws.processor.run()
    return done_rows(ws)[name]


def test_environment_reports_missing_tesseract_and_missing_languages_honestly(monkeypatch):
    monkeypatch.setattr(px, "find_tesseract", lambda cmd="": None)
    env = px.ocr_environment("eng+urd")
    assert not env.ready and env.tesseract_path is None and env.missing == ("eng", "urd") and env.usable_languages == ()
    tess = FakeTesseract(installed=("eng", "osd"))
    monkeypatch.setattr(px, "find_tesseract", lambda cmd="": "C:/fake/tesseract.exe")
    monkeypatch.setattr(px, "_run_hidden", tess)
    env = px.ocr_environment("eng+urd")
    assert not env.ready and env.missing == ("urd",) and env.usable_languages == ("eng",)
    assert "urd" in env.message and env.version.startswith("tesseract 5.3.0")
    tess.installed = ("eng", "urd", "osd")
    both = px.ocr_environment("eng+urd")
    assert both.ready and both.usable_languages == ("eng", "urd") and px.check_ocr_available("eng+urd") == (True, both.message)


def test_ocr_is_refused_when_disabled_and_changes_nothing(workspace, fake):
    row = scanned_workspace(workspace)
    jobs_before = len(workspace.db.list_jobs())
    with pytest.raises(ConfigError, match="turned off"):
        workspace.processor.run_ocr([row["id"]])
    assert fake.calls == 0 and len(workspace.db.list_jobs()) == jobs_before
    assert workspace.db.get_document(row["id"])["ocr_status"] == "recommended"


def test_urdu_is_refused_unless_its_language_data_is_installed(workspace, fake):
    row = scanned_workspace(workspace)
    enable_ocr(workspace, "eng+urd")
    with pytest.raises(ConfigError, match="urd"):
        workspace.processor.run_ocr([row["id"]])
    assert fake.calls == 0
    fake.installed = ("eng", "urd", "osd")
    assert workspace.processor.run_ocr([row["id"]]).processed == 1


def test_ocr_success_reclassifies_with_page_level_evidence_and_records_everything(workspace, fake):
    fake.page_text = lambda page: TENDER if page == 2 else "nothing useful here at all"
    make_pdf(workspace.source / "plain.pdf", [TENDER])
    two_page_scan(workspace.source / "scan.pdf")
    workspace.processor.scan()
    workspace.processor.run()
    row = done_rows(workspace)["scan.pdf"]
    assert row["primary_category"] == "REVIEW_REQUIRED" and row["ocr_status"] == "recommended"
    enable_ocr(workspace)
    summary = workspace.processor.run_ocr([row["id"]])
    assert (summary.processed, summary.failed, summary.skipped) == (1, 0, 0)
    after = workspace.db.get_document(row["id"])
    assert after["primary_category"] == "PROCUREMENT" and after["ocr_status"] == "ok" and after["text_source"] == "ocr"
    assert json.loads(after["evidence_pages"]) == [2] and json.loads(after["evidence"])[0]["page"] == 2
    assert after["ocr_languages"] == "eng" and after["ocr_duration_ms"] >= 0 and after["ocr_sha256"] == after["sha256"]
    assert after["ocr_attempted_at"] and after["ocr_error"] is None and after["processing_status"] == "done"
    job = workspace.db.list_jobs()[0]
    assert job["kind"] == "ocr" and job["status"] == "completed" and workspace.db.get_config_version(job["config_hash"])


def test_ocr_is_not_repeated_for_the_same_content_and_languages(workspace, fake):
    row = scanned_workspace(workspace)
    enable_ocr(workspace)
    workspace.processor.run_ocr([row["id"]])
    calls = fake.calls
    again = workspace.processor.run_ocr([row["id"]])
    assert (again.selected, again.skipped, again.processed) == (0, 1, 0) and fake.calls == calls
    forced = workspace.processor.run_ocr([row["id"]], force=True)
    assert forced.processed == 1 and fake.calls > calls
    fake.installed = ("eng", "urd", "osd")                                   # other languages: worth running again
    enable_ocr(workspace, "eng+urd")
    assert workspace.processor.run_ocr([row["id"]]).processed == 1


def test_failed_ocr_keeps_the_earlier_result_and_can_be_resumed(workspace, fake):
    row = scanned_workspace(workspace)
    enable_ocr(workspace)
    fake.returncode = 1
    summary = workspace.processor.run_ocr([row["id"]])
    assert summary.failed == 1 and summary.processed == 1
    failed = workspace.db.get_document(row["id"])
    assert failed["ocr_status"] == "failed" and failed["ocr_error"] and failed["primary_category"] == "REVIEW_REQUIRED"
    assert failed["review_status"] == "pending" and failed["processing_status"] == "done"
    assert [d["id"] for d in workspace.processor.ocr_candidates()] == [row["id"]]          # still a candidate
    fake.returncode = 0
    assert workspace.processor.run_ocr([d["id"] for d in workspace.processor.ocr_candidates()]).failed == 0
    assert workspace.db.get_document(row["id"])["ocr_status"] == "ok" and workspace.processor.ocr_candidates() == []


def test_ocr_that_finds_no_text_is_recorded_and_the_document_stays_in_review(workspace, fake):
    fake.page_text = lambda page: ""
    row = scanned_workspace(workspace)
    enable_ocr(workspace)
    workspace.processor.run_ocr([row["id"]])
    after = workspace.db.get_document(row["id"])
    assert after["ocr_status"] == "no_text" and after["primary_category"] == "REVIEW_REQUIRED" and after["review_status"] == "pending"
    assert fake.calls == 1 and workspace.processor.run_ocr([row["id"]]).skipped == 1


def test_stopping_ocr_leaves_the_remaining_documents_for_the_next_run(workspace, fake):
    for name in ("a.pdf", "b.pdf"):
        make_image_pdf(workspace.source / name)
    workspace.processor.scan()
    workspace.processor.run()
    enable_ocr(workspace)
    import threading
    stop = threading.Event()
    ids = [d["id"] for d in workspace.processor.ocr_candidates()]
    summary = workspace.processor.run_ocr(ids, stop_event=stop, progress=lambda done, total, cur: stop.set())
    assert summary.stopped and summary.processed == 1
    assert workspace.db.list_jobs()[0]["status"] == "stopped"
    assert len(workspace.processor.ocr_candidates()) == 1
    assert workspace.processor.run_ocr([d["id"] for d in workspace.processor.ocr_candidates()]).processed == 1


def test_ocr_work_folder_is_used_only_when_ocr_runs(workspace, fake):
    row = scanned_workspace(workspace)
    work = workspace.root / "ocr_scratch"
    workspace.processor.settings = replace(workspace.settings, ocr_enabled=True, ocr_work_dir=work)
    assert not work.exists()
    workspace.processor.run_ocr([row["id"]])
    assert work.exists() and list(work.iterdir()) == []                      # created, and cleaned up afterwards


# ---- short / partly unreadable documents keep real keyword evidence ------------------------------------
def _run_one(ws):
    ws.processor.scan()
    ws.processor.run()
    return ws.db.list_documents()[0]


def test_short_but_readable_document_keeps_its_keyword_match(workspace):
    make_pdf(workspace.source / "memo.pdf", ["SD-PMS PC-I"])          # far below the minimum text length
    row = _run_one(workspace)
    assert row["primary_category"] == "SDPMS_PROJECT" and row["match_strength"] == "strong"
    assert row["review_status"] == "not_required"
    assert "small amount of text" in row["classification_reason"]


def test_short_document_without_any_keyword_still_goes_to_review(workspace):
    make_pdf(workspace.source / "memo.pdf", ["hello"])
    row = _run_one(workspace)
    assert row["primary_category"] == "REVIEW_REQUIRED" and row["review_status"] == "pending"
    assert row["match_strength"] == "unmatched"


def test_scanned_document_with_a_match_is_kept_but_needs_a_person(workspace):
    path = workspace.source / "scan.pdf"
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), "SD-PMS PC-I")
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 60, 60))
    pix.clear_with(180)
    page.insert_image(pymupdf.Rect(50, 100, 300, 350), pixmap=pix)
    doc.save(str(path))
    doc.close()
    row = _run_one(workspace)
    assert row["extraction_status"] == "scanned" and row["ocr_status"] == "recommended"
    assert row["primary_category"] == "SDPMS_PROJECT"
    assert row["review_status"] == "pending"
    assert "person must confirm" in row["classification_reason"]
