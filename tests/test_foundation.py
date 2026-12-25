"""Schema migration, indexes, page-text/FTS storage, review audit trail and the cross-process job guard."""
import sqlite3
import subprocess
import sys

import pytest

from src import database as dbmod
from src.database import Database, JobBusyError
from src.pdf_inventory import DiscoveredPdf
from tests.conftest import make_pdf, simulate_process_death  # noqa: F401


def pdf(path, size=10, mtime=1.0):
    path.write_bytes(b"%PDF-1.4")
    return DiscoveredPdf(path, path.name, path.name, size, mtime)


def result(category="PROCUREMENT", sha="a" * 64, **extra):
    base = dict(processing_status="done", primary_category=category, classification_score=2.0, sha256=sha,
                review_status="pending" if category == "REVIEW_REQUIRED" else "not_required",
                config_hash="rules1", match_strength="strong")
    base.update(extra)
    return base


@pytest.fixture
def db(tmp_path):
    return Database(tmp_path / "t.db")


def one_doc(db, tmp_path, **kw):
    db.upsert_inventory([pdf(tmp_path / "a.pdf")])
    doc = db.get_pending()[0]
    db.save_result(doc["id"], result(**kw))
    return doc["id"]


# ------------------------------------------------------------------ migration
def test_v1_database_is_migrated_without_losing_data(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript(dbmod._SCHEMA)                      # the original (version 1) schema only
    conn.execute("INSERT INTO documents (file_key, file_name, source_path, relative_path, first_seen, updated_at, "
                 "primary_category, processing_status) VALUES ('k','old.pdf','D:/old.pdf','old.pdf','t','t','FINANCE_BUDGET','done')")
    conn.execute("INSERT INTO reviews (document_id, reviewer, decision, chosen_category, created_at) "
                 "VALUES (1, 'sara', 'relevant', 'FINANCE_BUDGET', 't')")
    conn.execute("PRAGMA user_version = 1")
    conn.commit()
    conn.close()

    db = Database(path)
    assert db.schema_version() == dbmod.SCHEMA_VERSION
    doc = db.get_document(1)
    assert doc["file_name"] == "old.pdf" and doc["primary_category"] == "FINANCE_BUDGET"
    assert {"match_strength", "classification_details", "processing_ms", "ocr_duration_ms"} <= set(doc)
    history = db.reviews_for(1)
    assert len(history) == 1 and history[0]["reviewer"] == "sara" and history[0]["voided_at"] is None
    names = {r["name"] for r in db.query("SELECT name FROM sqlite_master WHERE type='index'")}
    assert {"idx_documents_category", "idx_documents_review", "idx_documents_name", "idx_reviews_doc"} <= names
    Database(path)                                          # opening again is idempotent
    assert Database(path).schema_version() == dbmod.SCHEMA_VERSION


def test_common_filters_use_indexes(db):
    plan = " ".join(r["detail"] for r in db.query(
        "EXPLAIN QUERY PLAN SELECT id FROM documents WHERE primary_category = 'X'"))
    assert "idx_documents_category" in plan


# ------------------------------------------------------------------ page text + FTS
def test_page_text_is_off_unless_given_and_fts_follows_replacements(db, tmp_path):
    doc_id = one_doc(db, tmp_path)
    assert db.get_page_texts(doc_id) == [] and db.get_full_text(doc_id) is None and db.count_indexed_documents() == 0
    db.save_result(doc_id, result(), pages=[(1, "tender for road construction"), (2, "budget allocation")])
    assert [p["page_no"] for p in db.get_page_texts(doc_id)] == [1, 2]
    assert db.get_document(doc_id)["text_indexed"] == 1
    assert "[page 2]\nbudget allocation" in db.get_full_text(doc_id)
    if db.fts_available:
        hit = db.query("SELECT rowid FROM page_fts WHERE page_fts MATCH ?", ('"road construction"',))
        assert len(hit) == 1
    db.save_result(doc_id, result(), pages=[(1, "completely different words")])     # replaced, not appended
    assert [p["page_no"] for p in db.get_page_texts(doc_id)] == [1]
    if db.fts_available:
        assert db.query("SELECT rowid FROM page_fts WHERE page_fts MATCH 'road'") == []
        assert len(db.query("SELECT rowid FROM page_fts WHERE page_fts MATCH 'different'")) == 1
    assert db.clear_all_page_text() == 1 and db.get_page_texts(doc_id) == []
    if db.fts_available:
        assert db.query("SELECT rowid FROM page_fts WHERE page_fts MATCH 'different'") == []


def test_changed_content_drops_old_page_text_and_voids_reviews(db, tmp_path):
    doc_id = one_doc(db, tmp_path, category="REVIEW_REQUIRED")
    db.save_result(doc_id, result("REVIEW_REQUIRED"), pages=[(1, "old words")])
    rid = db.add_review(doc_id, "sara", "relevant", "PROCUREMENT")
    db.save_result(doc_id, result("REVIEW_REQUIRED", sha="b" * 64))               # content changed
    assert db.get_page_texts(doc_id) == []
    assert db.active_review(doc_id) is None
    old = [r for r in db.reviews_for(doc_id) if r["id"] == rid][0]
    assert old["voided_by"] == "system" and "changed" in old["void_reason"]       # history kept, marked void


# ------------------------------------------------------------------ review audit trail
def test_review_records_original_result_updated_result_and_rule_version(db, tmp_path):
    doc_id = one_doc(db, tmp_path, category="REVIEW_REQUIRED")
    rid = db.add_review(doc_id, "sara", "relevant", "FINANCE_BUDGET", "page 2 is a budget note")
    row = [r for r in db.reviews_for(doc_id) if r["id"] == rid][0]
    assert row["automated_category"] == "REVIEW_REQUIRED" and row["previous_category"] == "REVIEW_REQUIRED"
    assert row["new_category"] == "FINANCE_BUDGET" and row["config_hash"] == "rules1"
    assert row["action"] == "decision" and row["automated_strength"] == "strong" and row["created_at"]
    doc = db.get_document(doc_id)
    assert doc["primary_category"] == "REVIEW_REQUIRED"                  # automated result untouched
    assert doc["reviewed_category"] == "FINANCE_BUDGET"


def test_undo_returns_to_previous_decision_then_to_automated_state(db, tmp_path):
    doc_id = one_doc(db, tmp_path, category="REVIEW_REQUIRED")
    first = db.add_review(doc_id, "sara", "uncertain", None, "not sure")
    second = db.add_review(doc_id, "omar", "relevant", "PROCUREMENT")
    assert db.get_document(doc_id)["review_status"] == "relevant"
    db.undo_review(second, "sara", "wrong document")
    doc = db.get_document(doc_id)
    assert doc["review_status"] == "uncertain" and doc["reviewed_category"] is None
    db.undo_review(first, "sara")
    doc = db.get_document(doc_id)
    assert doc["review_status"] == "pending" and doc["primary_category"] == "REVIEW_REQUIRED"   # automated state again
    history = db.reviews_for(doc_id)
    assert len(history) == 4 and {r["action"] for r in history} == {"decision", "undo"}        # nothing deleted
    assert db.active_review(doc_id) is None
    with pytest.raises(ValueError):
        db.undo_review(second, "sara")                                    # already undone


def test_correction_supersedes_but_keeps_the_original(db, tmp_path):
    doc_id = one_doc(db, tmp_path, category="REVIEW_REQUIRED")
    first = db.add_review(doc_id, "sara", "relevant", "FINANCE_BUDGET")
    fix = db.add_review(doc_id, "sara", "relevant", "PROCUREMENT", "wrong folder", action="correction",
                        corrects_review_id=first)
    doc = db.get_document(doc_id)
    assert doc["reviewed_category"] == "PROCUREMENT"
    rows = {r["id"]: r for r in db.reviews_for(doc_id)}
    assert rows[first]["voided_at"] and rows[fix]["corrects_review_id"] == first and rows[fix]["previous_category"] == "FINANCE_BUDGET"
    with pytest.raises(ValueError):
        db.add_review(doc_id, "sara", "relevant", "PROCUREMENT", action="correction", corrects_review_id=first)


# ------------------------------------------------------------------ cross-process job guard
@pytest.fixture
def other_process():
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    yield proc
    proc.kill()
    proc.wait()


def _job(db):
    return db.create_job(kind="analysis", mode="pending", params={}, config_hash="h", source_dir="s", planned=1)


def test_second_process_cannot_start_a_job_or_reset_running_documents(db, tmp_path, other_process):
    db.upsert_inventory([pdf(tmp_path / "a.pdf")])
    doc = db.get_pending()[0]
    db.mark_processing(doc["id"])
    job = _job(db)
    with db._tx() as conn:                      # pretend the job belongs to another live process
        conn.execute("UPDATE jobs SET owner_pid = ? WHERE id = ?", (other_process.pid, job))
    reopened = Database(db.path)                # a second window opens the same database
    assert reopened.get_document(doc["id"])["processing_status"] == "processing"       # NOT reset
    assert reopened.active_job()["id"] == job
    with pytest.raises(JobBusyError):
        _job(reopened)


def test_job_of_a_dead_process_is_recovered(db, tmp_path, other_process):
    db.upsert_inventory([pdf(tmp_path / "a.pdf")])
    doc = db.get_pending()[0]
    db.mark_processing(doc["id"])
    job = _job(db)
    with db._tx() as conn:
        conn.execute("UPDATE jobs SET owner_pid = ? WHERE id = ?", (other_process.pid, job))
    other_process.kill()
    other_process.wait()
    simulate_process_death()
    reopened = Database(db.path)
    assert reopened.get_document(doc["id"])["processing_status"] == "pending"
    assert [j["status"] for j in reopened.list_jobs() if j["id"] == job] == ["interrupted"]
    assert _job(reopened)                        # a new job may start now


def test_stale_heartbeat_of_a_live_process_does_not_block_forever(db, other_process):
    job = _job(db)
    with db._tx() as conn:
        conn.execute("UPDATE jobs SET owner_pid = ?, heartbeat_at = '2000-01-01T00:00:00+00:00', "
                     "started_at = '2000-01-01T00:00:00+00:00' WHERE id = ?", (other_process.pid, job))
    assert _job(db)                              # hung long ago: not treated as live



# ---- recovery must never touch a job that is running in this very process ----------------------------------
def test_opening_another_database_object_does_not_reset_a_running_jobs_documents(workspace):
    ws = workspace
    for i in range(3):
        make_pdf(ws.source / f"d{i}.pdf", [f"SD-PMS note {i}"])
    ws.processor.scan()
    job = ws.db.create_job(kind="analysis", mode="pending", params={}, config_hash="h", source_dir=str(ws.source), planned=3)
    doc = ws.db.get_pending()[0]
    ws.db.mark_processing(doc["id"])
    other = Database(ws.db.path)                       # e.g. a cache reset or a second page in the same process
    assert other.get_document(doc["id"])["processing_status"] == "processing"
    assert [j["status"] for j in other.list_jobs() if j["id"] == job] == ["running"]
    ws.db.finish_job(job, "completed", 0, 0)           # the job is over: a document still 'processing' is a leftover
    assert Database(ws.db.path).get_document(doc["id"])["processing_status"] == "pending"


def test_polling_with_new_database_objects_during_a_job_never_loses_a_result(workspace):
    """Regression: a recovery that read 'processing' rows and wrote them back blindly could overwrite a
    document the job had just finished, leaving it 'pending' although the job reported success."""
    import threading
    ws = workspace
    for i in range(25):
        make_pdf(ws.source / f"d{i:02d}.pdf", [f"SD-PMS note number {i}. " * 5])
    ws.processor.scan()
    worker = threading.Thread(target=ws.processor.run)
    worker.start()
    while worker.is_alive():
        Database(ws.db.path)                           # what the UI polling helpers and cache resets do
    worker.join()
    stats = ws.db.stats()
    assert (stats["processed"], stats["remaining"], stats["errors"]) == (25, 0, 0)
    assert ws.db.list_jobs()[0]["status"] == "completed"
