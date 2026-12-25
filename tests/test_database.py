import pytest

from src.database import Database
from src.pdf_inventory import DiscoveredPdf


def pdf(path, size=10, mtime=1000.0):
    return DiscoveredPdf(path=path, relative_path=path.name, file_name=path.name, size=size, mtime=mtime)


def result(category="PROCUREMENT", sha="a" * 64, status="done", review="not_required"):
    return {"sha256": sha, "primary_category": category, "classification_score": 1.0,
            "processing_status": status, "review_status": review, "extraction_status": "ok",
            "matched_keywords": ["tender"], "config_hash": "h1"}


@pytest.fixture
def db(tmp_path):
    return Database(tmp_path / "t.db")


def test_inventory_inserts_once(db, tmp_path):
    files = [pdf(tmp_path / "a.pdf"), pdf(tmp_path / "b.pdf")]
    assert db.upsert_inventory(files)["new"] == 2
    again = db.upsert_inventory(files)
    assert again["new"] == 0 and again["unchanged"] == 2
    assert db.stats()["total"] == 2  # no duplicate records


def test_checkpoint_survives_reopen(db, tmp_path):
    db.upsert_inventory([pdf(tmp_path / "a.pdf"), pdf(tmp_path / "b.pdf")])
    first = db.get_pending()[0]
    db.mark_processing(first["id"])
    db.save_result(first["id"], result())
    reopened = Database(db.path)
    stats = reopened.stats()
    assert stats["processed"] == 1 and stats["remaining"] == 1


def test_interrupted_document_is_recovered(db, tmp_path):
    db.upsert_inventory([pdf(tmp_path / "a.pdf")])
    doc = db.get_pending()[0]
    db.mark_processing(doc["id"])          # simulate crash while processing
    assert db.get_pending() == []
    reopened = Database(db.path)            # restart recovers it
    assert [d["id"] for d in reopened.get_pending()] == [doc["id"]]


def test_changed_file_is_queued_again(db, tmp_path):
    a = tmp_path / "a.pdf"
    db.upsert_inventory([pdf(a)])
    doc = db.get_pending()[0]
    db.save_result(doc["id"], result())
    assert db.upsert_inventory([pdf(a)])["unchanged"] == 1
    assert db.upsert_inventory([pdf(a, size=99)])["changed"] == 1
    assert len(db.get_pending()) == 1


def test_missing_file_is_flagged_and_restored(db, tmp_path):
    a = tmp_path / "a.pdf"
    db.upsert_inventory([pdf(a)])
    doc = db.get_pending()[0]
    db.save_result(doc["id"], result())
    assert db.upsert_inventory([])["missing"] == 1
    assert db.stats()["total"] == 0
    assert db.upsert_inventory([pdf(a)])["restored"] == 1
    assert db.get_document(doc["id"])["processing_status"] == "done"  # results kept, not re-processed


def test_reset_failed_and_stale(db, tmp_path):
    db.upsert_inventory([pdf(tmp_path / "a.pdf"), pdf(tmp_path / "b.pdf")])
    a, b = db.get_pending()
    db.save_result(a["id"], result("PROCESSING_ERROR", status="failed"))
    db.save_result(b["id"], result())
    assert db.reset_failed() == 1
    assert db.count_stale("h1") == 0 and db.count_stale("h2") == 1
    assert db.reset_stale("h2") == 1


def test_duplicate_detection_by_hash(db, tmp_path):
    db.upsert_inventory([pdf(tmp_path / n) for n in ("a.pdf", "b.pdf", "c.pdf")])
    a, b, c = db.get_pending()
    db.save_result(a["id"], result(sha="1" * 64))
    db.save_result(b["id"], result(sha="1" * 64))
    db.save_result(c["id"], result(sha="2" * 64))
    db.refresh_duplicates()
    statuses = {d["file_name"]: d["duplicate_status"] for d in db.list_documents()}
    assert statuses == {"a.pdf": "original", "b.pdf": "duplicate", "c.pdf": "unique"}
    assert db.stats()["duplicates"] == 1


def test_review_preserves_automated_result_and_is_audited(db, tmp_path):
    db.upsert_inventory([pdf(tmp_path / "a.pdf")])
    doc = db.get_pending()[0]
    db.save_result(doc["id"], result("REVIEW_REQUIRED", review="pending"))
    with pytest.raises(ValueError):
        db.add_review(doc["id"], "sara", "relevant", None)
    db.add_review(doc["id"], "sara", "relevant", "FINANCE_BUDGET", "checked page 2")
    row = db.list_documents()[0]
    assert row["primary_category"] == "REVIEW_REQUIRED"      # automated result untouched
    assert row["final_category"] == "FINANCE_BUDGET" and row["review_status"] == "relevant"
    history = db.reviews_for(doc["id"])
    assert history[0]["reviewer"] == "sara" and history[0]["automated_category"] == "REVIEW_REQUIRED"
    assert history[0]["created_at"]
    db.add_review(doc["id"], "sara", "not_relevant", None)
    assert db.list_documents()[0]["final_category"] == "NOT_RELEVANT"
    assert len(db.reviews_for(doc["id"])) == 2


def test_human_decision_survives_reanalysis_of_same_content(db, tmp_path):
    db.upsert_inventory([pdf(tmp_path / "a.pdf")])
    doc = db.get_pending()[0]
    db.save_result(doc["id"], result("REVIEW_REQUIRED", review="pending"))
    db.add_review(doc["id"], "sara", "relevant", "PROCUREMENT")
    db.save_result(doc["id"], result("REVIEW_REQUIRED", review="pending"))  # same sha
    assert db.get_document(doc["id"])["review_status"] == "relevant"
    db.save_result(doc["id"], result("REVIEW_REQUIRED", sha="9" * 64, review="pending"))  # new content
    assert db.get_document(doc["id"])["review_status"] == "pending"


def test_list_documents_filters(db, tmp_path):
    db.upsert_inventory([pdf(tmp_path / "road tender.pdf"), pdf(tmp_path / "budget.pdf")])
    a, b = db.get_pending()
    db.save_result(a["id"], result("PROCUREMENT"))
    db.save_result(b["id"], result("FINANCE_BUDGET"))
    assert [d["file_name"] for d in db.list_documents(search="TENDER")] == ["road tender.pdf"]
    assert [d["file_name"] for d in db.list_documents(category="FINANCE_BUDGET")] == ["budget.pdf"]


def test_unknown_column_is_rejected(db, tmp_path):
    db.upsert_inventory([pdf(tmp_path / "a.pdf")])
    with pytest.raises(ValueError):
        db.save_result(db.get_pending()[0]["id"], {"drop_table": 1})


def test_full_text_not_stored_by_default(db, tmp_path):
    db.upsert_inventory([pdf(tmp_path / "a.pdf")])
    doc = db.get_pending()[0]
    db.save_result(doc["id"], result())
    assert db.get_full_text(doc["id"]) is None
