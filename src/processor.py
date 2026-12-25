"""Batch processing: scan -> hash -> extract (page by page) -> classify -> checkpoint in SQLite.

One failing document never stops the batch. Every document is committed on its own,
so an interrupted run resumes where it stopped. Optional OCR is a separate, explicit step.
Pages are streamed from the PDF straight into the classifier: only the (optional) stored page text is ever
collected in memory, and only when the user turned text storage on.
"""
from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import pdf_extractor as px
from .classifier import (R_NO_TEXT, UNMATCHED, ClassificationResult, Classifier, error_classification)
from .config import REVIEW_REQUIRED, AnalysisConfig, ConfigError, Settings, is_inside, log_event, validate_paths
from .database import DONE, FAILED, MISSING, NOT_REQUIRED, PENDING, REVIEW_PENDING, Database, JobBusyError
from .pdf_inventory import discover_pdfs, sha256_file

log = logging.getLogger("sdpms.processor")

ProgressCallback = Callable[[int, int, str], None]  # (done, total, current relative path)

HEARTBEAT_SECONDS = 10.0


@dataclass
class RunSummary:
    selected: int = 0
    processed: int = 0
    failed: int = 0
    stopped: bool = False
    job_id: int | None = None
    config_hash: str = ""
    skipped: int = 0          # selected but not needed (e.g. OCR already done)
    elapsed_s: float = 0.0

    @property
    def docs_per_minute(self) -> float:
        return round(self.processed / self.elapsed_s * 60, 1) if self.elapsed_s > 0 else 0.0

    def __str__(self) -> str:
        parts = [f"selected {self.selected}", f"processed {self.processed}", f"failed {self.failed}"]
        if self.skipped:
            parts.append(f"skipped {self.skipped}")
        if self.stopped:
            parts.append("stopped early")
        if self.elapsed_s:
            parts.append(f"{self.elapsed_s:.0f}s ({self.docs_per_minute}/min)")
        return ", ".join(parts)


JOB_MODES = {
    "first_n": "first N discovered PDFs",
    "all": "all discovered PDFs",
    "pending": "only pending PDFs",
    "retry_failed": "retry failed PDFs",
}


@dataclass
class JobPlan:
    """What a job would do, computed before it starts so the user can see the numbers."""
    mode: str
    count: int | None
    force: bool
    doc_ids: list[int]
    in_scope: int          # documents the selection covers
    already_processed: int  # in scope but skipped because they are done and unchanged

    @property
    def planned(self) -> int:
        return len(self.doc_ids)


def exclusion_dirs(s: Settings) -> list[Path]:
    """Output copies, reports, logs, the database, OCR scratch space and this project are never source documents."""
    dirs = [s.output_dir, s.report_dir, s.log_dir, s.database_path.parent, Path(__file__).resolve().parent.parent]
    if s.ocr_work_dir:
        dirs.append(s.ocr_work_dir)
    return dirs


class _Heartbeat:
    """Tells other application windows that this job is alive (at most one database write per 10 seconds)."""

    def __init__(self, db: Database, job_id: int):
        self.db, self.job_id, self.last = db, job_id, time.monotonic()

    def beat(self) -> None:
        now = time.monotonic()
        if now - self.last >= HEARTBEAT_SECONDS:
            self.last = now
            self.db.touch_job(self.job_id)


class Processor:
    def __init__(self, settings: Settings, analysis: AnalysisConfig, db: Database):
        self.settings = settings
        self.analysis = analysis
        self.db = db
        self.classifier = Classifier(analysis)

    # ------------------------------------------------------------------ scanning
    def exclusion_dirs(self) -> list[Path]:
        """Folders that must never be analyzed as source documents."""
        return exclusion_dirs(self.settings)

    def scan(self) -> dict:
        """Refresh the inventory: discover PDFs in the source folder and record new / changed / removed
        files. No PDF is opened or hashed, and existing results are never reset (except for files that
        changed on disk, which are queued for re-analysis)."""
        problems = validate_paths(self.settings.source_dir, self.settings.output_dir)
        if problems:
            raise ConfigError(problems)
        started = time.perf_counter()
        files = discover_pdfs(self.settings.source_dir, self.exclusion_dirs())
        # Extra guard: a database/report file inside the source tree is never a source PDF.
        files = [f for f in files if not is_inside(f.path, self.settings.output_dir)]
        counts = self.db.upsert_inventory(files, source_dir=self.settings.source_dir)
        log_event(log, "inventory_refreshed", discovered=counts["discovered"], new=counts["new"],
                  changed=counts["changed"], missing=counts["missing"], restored=counts["restored"],
                  duration_ms=int((time.perf_counter() - started) * 1000))
        return counts

    # ------------------------------------------------------------------ per-document work
    def _build_fields(self, row: dict) -> tuple[dict, list[tuple[int, str]] | None]:
        """Analyze one document. Returns (database fields, page texts to store or None). Never raises."""
        started = time.perf_counter()
        path = Path(row["source_path"])
        fields: dict = {"config_hash": self.analysis.content_hash, "ocr_status": "not_run", "text_source": "text"}
        try:
            fields["sha256"] = sha256_file(path)
        except OSError as exc:
            fields["processing_ms"] = int((time.perf_counter() - started) * 1000)
            return self._failed_fields(fields, f"Cannot read file: {exc.strerror or exc}", "error"), None
        try:
            stat = path.stat()
            fields["file_size"], fields["modified_time"] = stat.st_size, stat.st_mtime
        except OSError:
            pass

        ext = px.ExtractionResult(px.OK)
        run = self.classifier.start()
        keep: list[tuple[int, str]] | None = [] if self.settings.store_full_text else None
        for page_no, text in px.iter_pdf_pages(path, ext, max_pages=self.settings.max_pages_per_pdf):
            run.add_page(page_no, text)          # streamed: the page text is not kept unless storage is enabled
            if keep is not None:
                keep.append((page_no, text))
        fields.update(page_count=ext.page_count, text_length=ext.text_length,
                      extraction_status=ext.status, warnings=ext.warnings,
                      pdf_title=ext.metadata.get("title"), pdf_created=ext.metadata.get("created"))
        if ext.failed:
            fields["processing_ms"] = int((time.perf_counter() - started) * 1000)
            return self._failed_fields(fields, ext.error or ext.status, ext.status), None

        result = run.finish()
        if ext.status in (px.EMPTY, px.SCANNED):
            self._mark_no_text(result, "The PDF is scanned/image-only (little or no readable text); OCR is needed."
                               if ext.status == px.SCANNED else "The PDF has very little extractable text.",
                               partly_unreadable=ext.status == px.SCANNED)
            if ext.status == px.SCANNED:
                fields["ocr_status"] = "recommended"
        self._apply_classification(fields, result)
        fields["processing_status"] = DONE
        fields["error_details"] = None
        fields["processing_ms"] = int((time.perf_counter() - started) * 1000)
        return fields, keep

    @staticmethod
    def _mark_no_text(result: ClassificationResult, prefix: str, *, partly_unreadable: bool = False) -> None:
        """A document without readable text is never 'irrelevant': it goes to a person.

        Evidence that WAS found is not thrown away: a very short but readable document that matched a category
        keeps that match (with a note). If part of the document is image-only, the match is kept but a person
        must confirm it, because most of the document could not be read.
        """
        if result.primary_category != REVIEW_REQUIRED and result.matched_keywords:
            note = (f"{prefix} Only a small amount of text could be read, but keyword evidence was found "
                    f"so the automated match is kept" + ("; a person must confirm it." if partly_unreadable else "."))
            result.explanation = [note, *result.explanation]
            result.reason = f"{note} {result.reason}"
            if partly_unreadable:
                result.needs_review = True
            return
        result.explanation = [prefix, *result.explanation]
        result.reason = f"{prefix} {result.reason}"
        result.needs_review = True
        result.primary_category = REVIEW_REQUIRED
        result.strength, result.decision_rule = UNMATCHED, R_NO_TEXT
        result.details = {**result.details, "rule": R_NO_TEXT, "strength": UNMATCHED, "primary": REVIEW_REQUIRED}

    @staticmethod
    def _apply_classification(fields: dict, result: ClassificationResult) -> None:
        fields.update(
            matched_keywords=result.matched_keywords,
            matched_categories=result.matched_categories,
            evidence=result.evidence,
            evidence_pages=result.evidence_pages,
            category_scores=result.category_scores,
            primary_category=result.primary_category,
            classification_score=result.score,
            classification_reason=result.reason,
            match_strength=result.strength,
            classification_details=result.details,
            review_status=REVIEW_PENDING if result.needs_review else NOT_REQUIRED,
        )

    def _failed_fields(self, fields: dict, message: str, extraction_status: str) -> dict:
        fields["extraction_status"] = extraction_status
        self._apply_classification(fields, error_classification(message))
        fields.update(processing_status=FAILED, error_details=message, ocr_status="not_run")
        return fields

    def process_one(self, row: dict) -> bool:
        """Process and checkpoint one document. Returns True if it was analyzed successfully."""
        doc_id = row["id"]
        self.db.mark_processing(doc_id)
        try:
            fields, pages = self._build_fields(row)
        except Exception as exc:  # noqa: BLE001 - last-resort guard; the batch must continue
            log.exception("Unexpected failure for document id %s", doc_id)
            fields = self._failed_fields({"config_hash": self.analysis.content_hash},
                                         f"{type(exc).__name__}: {exc}", "error")
            pages = None
        self.db.save_result(doc_id, fields, pages=pages)
        if fields["processing_status"] != DONE:
            log_event(log, "document_failed", logging.WARNING, doc_id=doc_id, status=fields.get("extraction_status"))
        return fields["processing_status"] == DONE

    # ------------------------------------------------------------------ job planning
    def plan_job(self, mode: str, count: int | None = None, force: bool = False) -> JobPlan:
        """Decide which documents a job would process. Nothing is changed.

        first_n      the first `count` documents of the inventory; ones already processed are skipped
        all          every discovered document; ones already processed are skipped
        pending      documents not processed yet (at most `count` of them if given)
        retry_failed documents whose last attempt failed (at most `count` if given)
        `force=True` (first_n / all only) also re-analyzes documents that are already processed.
        """
        if mode not in JOB_MODES:
            raise ValueError(f"Unknown job mode '{mode}'.")
        if mode == "first_n" and (count is None or count < 1):
            raise ValueError("Enter how many PDFs to process (at least 1).")
        live = self.db.live_documents()
        if mode in ("first_n", "all"):
            scope = live[:count] if mode == "first_n" else live
            todo = [d["id"] for d in scope if force or d["processing_status"] == PENDING]
        elif mode == "pending":
            scope = [d for d in live if d["processing_status"] == PENDING]
            todo = [d["id"] for d in (scope[:count] if count else scope)]
            scope = scope[:count] if count else scope
        else:
            scope = [d for d in live if d["processing_status"] == FAILED]
            scope = scope[:count] if count else scope
            todo = [d["id"] for d in scope]
        return JobPlan(mode=mode, count=count, force=force, doc_ids=todo, in_scope=len(scope),
                       already_processed=len(scope) - len(todo))

    # ------------------------------------------------------------------ batch run
    def _start_job(self, kind: str, mode: str, params: dict, planned: int) -> int:
        """Record the job together with a snapshot of the rules it will use (rules are fixed per job).
        Raises JobBusyError if another running copy of the application owns a job on this database."""
        self.db.record_config_version(self.analysis.content_hash, self.analysis.raw_json)
        job_id = self.db.create_job(kind=kind, mode=mode, params=params, config_hash=self.analysis.content_hash,
                                    source_dir=str(self.settings.source_dir), planned=planned)
        log_event(log, "job_started", job_id=job_id, kind=kind, mode=mode, planned=planned,
                  rules_version=self.analysis.content_hash)
        return job_id

    def _finish_job(self, summary: RunSummary, kind: str, status: str, message: str = "") -> None:
        self.db.finish_job(summary.job_id, status, summary.processed, summary.failed, message)
        log_event(log, "job_finished", job_id=summary.job_id, kind=kind, status=status, processed=summary.processed,
                  failed=summary.failed, skipped=summary.skipped, duration_s=round(summary.elapsed_s, 1),
                  docs_per_min=summary.docs_per_minute)

    def run(
        self,
        *,
        limit: int | None = None,
        retry_failed: bool = False,
        doc_ids: list[int] | None = None,
        mode: str = "pending",
        stop_event: threading.Event | None = None,
        progress: ProgressCallback | None = None,
    ) -> RunSummary:
        """Process documents. This Processor keeps the rules it was created with for the whole run, so
        saving new keywords while a job runs only affects the *next* job.

        * `doc_ids` given: process exactly those (done/failed ones are queued again first)
        * otherwise: process pending documents (at most `limit`); `retry_failed` re-queues failed ones first
        """
        self.db.ensure_no_other_job()  # refuse BEFORE touching any document
        if doc_ids is not None:
            self.db.reset_documents(doc_ids, "re-analysis requested in job")
            rows = [r for r in self.db.get_documents(doc_ids) if r["processing_status"] == PENDING]
        else:
            if retry_failed:
                self.db.reset_failed()
            rows = self.db.get_pending(limit)
        summary = RunSummary(selected=len(rows), config_hash=self.analysis.content_hash)
        summary.job_id = self._start_job("analysis", mode, {"limit": limit, "retry_failed": retry_failed,
                                                             "explicit_ids": doc_ids is not None}, len(rows))
        beat = _Heartbeat(self.db, summary.job_id)
        started = time.perf_counter()
        status = "completed"
        batch = self.settings.batch_size
        try:
            for start in range(0, len(rows), batch):
                for row in rows[start:start + batch]:
                    if stop_event is not None and stop_event.is_set():
                        summary.stopped = True
                        status = "stopped"
                        return summary
                    ok = self.process_one(row)
                    summary.processed += 1
                    summary.failed += 0 if ok else 1
                    summary.elapsed_s = time.perf_counter() - started
                    beat.beat()
                    if progress:
                        progress(summary.processed, summary.selected, row["relative_path"])
                self.db.refresh_duplicates()
        except BaseException as exc:
            status = "failed"
            summary.elapsed_s = time.perf_counter() - started
            self._finish_job(summary, "analysis", status, f"{type(exc).__name__}: {exc}")
            raise
        finally:
            self.db.refresh_duplicates()
            summary.elapsed_s = time.perf_counter() - started
            if status != "failed":
                self._finish_job(summary, "analysis", status)
        return summary

    # ------------------------------------------------------------------ hash verification
    def verify_hashes(
        self,
        *,
        only_missing: bool = True,
        stop_event: threading.Event | None = None,
        progress: ProgressCallback | None = None,
    ) -> RunSummary:
        """Compute SHA-256 for documents (for exact-duplicate detection) without extracting text.

        only_missing=True hashes documents that have no hash yet; False re-hashes everything and
        queues any document whose content no longer matches its stored hash for re-analysis."""
        self.db.ensure_no_other_job()
        rows = [r for r in self.db.query(
            "SELECT id, source_path, relative_path, sha256, processing_status FROM documents "
            "WHERE processing_status != ? ORDER BY id", (MISSING,)) if not (only_missing and r["sha256"])]
        summary = RunSummary(selected=len(rows), config_hash=self.analysis.content_hash)
        summary.job_id = self._start_job("hash", "only_missing" if only_missing else "verify_all", {}, len(rows))
        beat = _Heartbeat(self.db, summary.job_id)
        started = time.perf_counter()
        status = "completed"
        try:
            for row in rows:
                if stop_event is not None and stop_event.is_set():
                    summary.stopped, status = True, "stopped"
                    break
                try:
                    digest = sha256_file(row["source_path"])
                except OSError as exc:
                    summary.failed += 1
                    log.warning("Could not hash document %s: %s", row["id"], exc.strerror)
                else:
                    if not row["sha256"]:
                        self.db.set_hash(row["id"], digest)
                    elif digest != row["sha256"]:
                        self.db.reset_documents([row["id"]], "content differs from stored SHA-256")
                        summary.failed += 1  # counted as 'mismatch'
                summary.processed += 1
                beat.beat()
                if progress:
                    progress(summary.processed, summary.selected, row["relative_path"])
        except BaseException as exc:
            status = "failed"
            summary.elapsed_s = time.perf_counter() - started
            self._finish_job(summary, "hash", status, f"{type(exc).__name__}: {exc}")
            raise
        finally:
            self.db.refresh_duplicates()
            summary.elapsed_s = time.perf_counter() - started
            if status != "failed":
                self._finish_job(summary, "hash", status)
        return summary

    # ------------------------------------------------------------------ optional OCR
    def ocr_candidates(self) -> list[dict]:
        """Documents OCR could help with: no readable text and OCR not yet completed (resumable: failed ones return)."""
        return self.db.query(
            "SELECT * FROM documents WHERE processing_status = 'done' AND extraction_status IN ('scanned', 'empty') "
            "AND ocr_status IN ('recommended', 'failed', 'not_run') ORDER BY id")

    def _ocr_already_done(self, row: dict) -> bool:
        """OCR with the same languages on identical content has already succeeded (or found nothing)."""
        return (row["ocr_status"] in ("ok", "no_text") and bool(row["sha256"]) and row["ocr_sha256"] == row["sha256"]
                and (row["ocr_languages"] or "") == self.settings.ocr_languages)

    def run_ocr(
        self,
        doc_ids: list[int],
        *,
        force: bool = False,
        stop_event: threading.Event | None = None,
        progress: ProgressCallback | None = None,
    ) -> RunSummary:
        """OCR the chosen documents. Only call after explicit user confirmation.

        * refuses unless OCR is enabled in the settings AND Tesseract plus every configured language are installed
        * documents already OCR'd with the same languages (same content) are skipped unless `force`
        * each document is committed on its own, so an interrupted or failed run can simply be started again"""
        if not self.settings.ocr_enabled:
            raise ConfigError("OCR is turned off. Enable it in Application Settings first.")
        env = px.ocr_environment(self.settings.ocr_languages, self.settings.tesseract_cmd)
        if not env.ready:
            raise ConfigError(env.message)
        self.db.ensure_no_other_job()
        rows = []
        skipped = 0
        for row in self.db.get_documents(list(dict.fromkeys(doc_ids))):
            if row["processing_status"] == MISSING:
                continue
            if not force and self._ocr_already_done(row):
                skipped += 1
                continue
            rows.append(row)
        summary = RunSummary(selected=len(rows), skipped=skipped, config_hash=self.analysis.content_hash)
        summary.job_id = self._start_job("ocr", "selected", {"documents": len(doc_ids), "languages": self.settings.ocr_languages,
                                                             "force": force}, len(rows))
        beat = _Heartbeat(self.db, summary.job_id)
        started = time.perf_counter()
        status = "completed"
        try:
            for row in rows:
                if stop_event is not None and stop_event.is_set():
                    summary.stopped, status = True, "stopped"
                    break
                if not self._ocr_one(row):
                    summary.failed += 1
                summary.processed += 1
                summary.elapsed_s = time.perf_counter() - started
                beat.beat()
                if progress:
                    progress(summary.processed, summary.selected, row["relative_path"])
        except BaseException as exc:
            status = "failed"
            summary.elapsed_s = time.perf_counter() - started
            self._finish_job(summary, "ocr", status, f"{type(exc).__name__}: {exc}")
            raise
        finally:
            self.db.refresh_duplicates()
            summary.elapsed_s = time.perf_counter() - started
            if status != "failed":
                self._finish_job(summary, "ocr", status)
        return summary

    def _ocr_one(self, row: dict) -> bool:
        """OCR one document and checkpoint. On failure the earlier automated result is kept unchanged."""
        s = self.settings
        started = time.perf_counter()
        ext = px.ExtractionResult(px.OK)
        run = self.classifier.start()
        keep: list[tuple[int, str]] | None = [] if s.store_full_text else None
        for page_no, text in px.iter_ocr_pages(row["source_path"], ext, languages=s.ocr_languages,
                                               tesseract_cmd=s.tesseract_cmd, max_pages=s.max_pages_per_pdf,
                                               work_dir=s.ocr_work_dir):
            run.add_page(page_no, text)
            if keep is not None:
                keep.append((page_no, text))
        took = int((time.perf_counter() - started) * 1000)
        bookkeeping = {"ocr_attempted_at": _now(), "ocr_languages": s.ocr_languages, "ocr_duration_ms": took,
                       "config_hash": self.analysis.content_hash, "sha256": row["sha256"]}
        if ext.failed:
            message = ext.error or ext.status
            fields = {**bookkeeping, "ocr_status": "failed", "ocr_error": message, "config_hash": row["config_hash"],
                      "error_details": row["error_details"]}
            self.db.save_result(row["id"], fields)
            log_event(log, "ocr_failed", logging.WARNING, doc_id=row["id"], duration_ms=took, status=ext.status)
            return False
        result = run.finish()
        fields = {**bookkeeping, "ocr_sha256": row["sha256"], "ocr_error": None, "text_source": "ocr",
                  "text_length": ext.text_length, "processing_status": DONE, "error_details": None,
                  "warnings": ext.warnings, "extraction_status": row["extraction_status"]}
        if ext.status == px.EMPTY:
            self._mark_no_text(result, "OCR produced very little text.", partly_unreadable=True)
            fields["ocr_status"] = "no_text"
        else:
            fields["ocr_status"] = "ok"
        self._apply_classification(fields, result)
        self.db.save_result(row["id"], fields, pages=keep, text_source="ocr")
        log_event(log, "ocr_done", doc_id=row["id"], duration_ms=took, pages=ext.page_count,
                  status=fields["ocr_status"], languages=s.ocr_languages)
        return True


def _now() -> str:
    from .database import utc_now
    return utc_now()
