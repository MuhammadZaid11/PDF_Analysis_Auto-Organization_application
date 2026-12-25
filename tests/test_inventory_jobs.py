import json
import threading
import time

import pytest

from src import keyword_config as kc
from src.config import load_analysis_config
from src.pdf_inventory import sha256_file
from src.processor import Processor
from tests.conftest import make_pdf

TENDER = "This notice invites a tender for road construction works under the program."
AUCTION = "The auction of surplus equipment will be held with no other known keywords."


def add_pdfs(ws, n, prefix="d"):
    for i in range(n):
        make_pdf(ws.source / f"{prefix}{i:02d}.pdf", [TENDER + f" number {i} {prefix}"])


def source_hashes(ws):
    return {p.name: (sha256_file(p), p.stat().st_mtime_ns) for p in ws.source.rglob("*.pdf")}


# ------------------------------------------------------------------ inventory refresh
def test_refresh_counts_documents_without_reading_them(workspace, monkeypatch):
    add_pdfs(workspace, 4)
    import src.pdf_extractor as px
    monkeypatch.setattr(px, "extract_pdf", lambda *a, **k: pytest.fail("refresh must not extract text"))
    monkeypatch.setattr("src.processor.sha256_file", lambda *a, **k: pytest.fail("refresh must not hash"))
    counts = workspace.processor.scan()
    assert counts["new"] == 4 and counts["discovered"] == 4
    stats = workspace.db.stats()
    assert (stats["total"], stats["processed"], stats["remaining"]) == (4, 0, 4)


def test_refresh_detects_new_removed_and_changed_files(workspace):
    add_pdfs(workspace, 3)
    workspace.processor.scan()
    workspace.processor.run()
    time.sleep(0.02)
    make_pdf(workspace.source / "d00.pdf", [TENDER + " edited content now"])      # changed
    (workspace.source / "d01.pdf").unlink()                                          # removed
    make_pdf(workspace.source / "brand_new.pdf", [TENDER + " brand new"])            # new
    counts = workspace.processor.scan()
    assert (counts["new"], counts["changed"], counts["missing"], counts["unchanged"]) == (1, 1, 1, 1)
    details = counts["details"]
    assert details["new"] == ["brand_new.pdf"] and details["changed"] == ["d00.pdf"] and details["missing"] == ["d01.pdf"]
    # the differences are stored so the dashboard can show them again after a restart
    last = workspace.db.list_scans()[0]
    assert (last["new_count"], last["changed_count"], last["removed_count"]) == (1, 1, 1)
    assert json.loads(last["details"])["new"] == ["brand_new.pdf"]


def test_refresh_does_not_reset_results_or_duplicate_records(workspace):
    add_pdfs(workspace, 3)
    workspace.processor.scan()
    workspace.processor.run()
    before = {d["file_name"]: (d["primary_category"], d["sha256"], d["processed_at"]) for d in workspace.db.list_documents()}
    for _ in range(3):
        counts = workspace.processor.scan()
        assert counts["new"] == counts["changed"] == counts["missing"] == 0
    after = {d["file_name"]: (d["primary_category"], d["sha256"], d["processed_at"]) for d in workspace.db.list_documents()}
    assert before == after and workspace.db.stats()["total"] == 3


def test_refresh_keeps_reviews_when_a_file_disappears_and_returns(workspace):
    pdf = make_pdf(workspace.source / "n.pdf", ["A cheerful letter about gardening and flowers in spring season."])
    workspace.processor.scan()
    workspace.processor.run()
    doc = workspace.db.list_documents()[0]
    workspace.db.add_review(doc["id"], "sara", "relevant", "PROCUREMENT", "ok")
    data = pdf.read_bytes()
    pdf.unlink()
    workspace.processor.scan()
    assert workspace.db.stats()["total"] == 0 and workspace.db.stats()["missing"] == 1
    pdf.write_bytes(data)
    import os
    os.utime(pdf, (doc["modified_time"], doc["modified_time"]))   # same timestamp as before
    workspace.processor.scan()
    row = workspace.db.get_document(doc["id"])
    assert row["review_status"] == "relevant" and row["processing_status"] == "done"
    assert len(workspace.db.reviews_for(doc["id"])) == 1


def test_inventory_counts_cover_every_dashboard_metric(workspace):
    from tests.conftest import make_image_pdf, make_locked_pdf
    make_pdf(workspace.source / "ok.pdf", [TENDER])
    make_pdf(workspace.source / "ok2.pdf", [TENDER + " second"])
    make_pdf(workspace.source / "none.pdf", ["A cheerful letter about gardening and flowers in spring season."])
    make_image_pdf(workspace.source / "scan.pdf")
    make_locked_pdf(workspace.source / "locked.pdf")
    (workspace.source / "dup.pdf").write_bytes((workspace.source / "ok.pdf").read_bytes())
    workspace.processor.scan()
    workspace.processor.run(limit=4)
    s = workspace.db.stats()
    assert (s["total"], s["processed"], s["remaining"]) == (6, 4, 2)
    workspace.processor.run()
    s = workspace.db.stats()
    assert s["total"] == 6 and s["processed"] == 6 and s["remaining"] == 0
    assert s["extracted_ok"] == 4 and s["no_text"] == 1 and s["errors"] == 1
    assert s["duplicates"] == 1 and s["duplicate_groups"] == 1
    assert s["matched_any"] == 3 and s["review_queue"] == 2
    assert s["categories"]["PROCUREMENT"] == 3


def test_hash_verification_finds_duplicates_without_text_extraction(workspace, monkeypatch):
    first = make_pdf(workspace.source / "a.pdf", [TENDER])
    (workspace.source / "b.pdf").write_bytes(first.read_bytes())
    workspace.processor.scan()
    import src.pdf_extractor as px
    monkeypatch.setattr(px, "extract_pdf", lambda *a, **k: pytest.fail("hashing must not extract text"))
    summary = workspace.processor.verify_hashes()
    assert summary.processed == 2
    assert {d["duplicate_status"] for d in workspace.db.list_documents()} == {"original", "duplicate"}
    assert workspace.db.stats()["remaining"] == 2          # still pending analysis; nothing else changed


def test_hash_verification_requeues_content_that_changed_silently(workspace):
    pdf = make_pdf(workspace.source / "a.pdf", [TENDER])
    workspace.processor.scan()
    workspace.processor.run()
    stat = pdf.stat()
    pdf.write_bytes(make_pdf(workspace.root / "tmp.pdf", [TENDER + " altered"]).read_bytes())
    import os
    os.utime(pdf, ns=(stat.st_atime_ns, stat.st_mtime_ns))     # same size-ish/time: refresh alone cannot see it
    summary = workspace.processor.verify_hashes(only_missing=False)
    assert summary.failed == 1
    assert workspace.db.stats()["remaining"] == 1


# ------------------------------------------------------------------ job selection
def test_plan_shows_numbers_before_the_job_starts(workspace):
    add_pdfs(workspace, 8)
    workspace.processor.scan()
    plan = workspace.processor.plan_job("first_n", 5)
    assert (plan.planned, plan.in_scope, plan.already_processed) == (5, 5, 0)
    assert workspace.db.stats()["processed"] == 0           # planning changes nothing


@pytest.mark.parametrize("count", [1, 3, 7])
def test_custom_number_of_pdfs(workspace, count):
    add_pdfs(workspace, 10)
    workspace.processor.scan()
    plan = workspace.processor.plan_job("first_n", count)
    summary = workspace.processor.run(doc_ids=plan.doc_ids, mode="first_n")
    assert summary.processed == count and workspace.db.stats()["processed"] == count


def test_first_n_skips_already_processed_and_all_means_everything_pending(workspace):
    add_pdfs(workspace, 6)
    workspace.processor.scan()
    workspace.processor.run(doc_ids=workspace.processor.plan_job("first_n", 2).doc_ids)
    plan = workspace.processor.plan_job("first_n", 4)
    assert (plan.in_scope, plan.already_processed, plan.planned) == (4, 2, 2)
    plan_all = workspace.processor.plan_job("all")
    assert (plan_all.in_scope, plan_all.planned) == (6, 4)
    plan_pending = workspace.processor.plan_job("pending", 3)
    assert plan_pending.planned == 3
    assert workspace.processor.plan_job("pending").planned == 4


def test_force_reanalysis_is_explicit_only(workspace):
    add_pdfs(workspace, 3)
    workspace.processor.scan()
    workspace.processor.run()
    assert workspace.processor.plan_job("all").planned == 0              # unchanged files are not redone
    forced = workspace.processor.plan_job("all", force=True)
    assert forced.planned == 3
    assert workspace.processor.run(doc_ids=forced.doc_ids).processed == 3
    assert workspace.db.stats()["total"] == 3                             # still no duplicate records


def test_retry_failed_mode_and_validation(workspace):
    (workspace.source / "bad.pdf").write_bytes(b"junk")
    add_pdfs(workspace, 1)
    workspace.processor.scan()
    workspace.processor.run()
    plan = workspace.processor.plan_job("retry_failed")
    assert plan.planned == 1
    with pytest.raises(ValueError):
        workspace.processor.plan_job("first_n", None)
    with pytest.raises(ValueError):
        workspace.processor.plan_job("first_n", 0)
    with pytest.raises(ValueError):
        workspace.processor.plan_job("bogus")


def test_planning_ignores_missing_files(workspace):
    add_pdfs(workspace, 3)
    workspace.processor.scan()
    (workspace.source / "d00.pdf").unlink()
    workspace.processor.scan()
    assert workspace.processor.plan_job("all").planned == 2


# ------------------------------------------------------------------ resume and checkpoints
def test_resume_after_interruption_has_no_duplicates_or_rework(workspace):
    add_pdfs(workspace, 7)
    workspace.processor.scan()
    stop = threading.Event()
    first = workspace.processor.run(stop_event=stop, progress=lambda d, t, n: stop.set() if d == 3 else None)
    assert first.stopped and first.processed == 3
    stamps = {d["id"]: d["processed_at"] for d in workspace.db.list_documents() if d["processing_status"] == "done"}
    workspace.processor.scan()                                   # restart-like refresh in between
    second = workspace.processor.run()
    assert second.processed == 4
    rows = workspace.db.list_documents()
    assert len(rows) == 7 and all(r["processing_status"] == "done" for r in rows)
    assert all(rows_by_id["processed_at"] == stamps[i] for i, rows_by_id in
               ((r["id"], r) for r in rows) if i in stamps)       # first three were not processed again
    assert all(r["attempts"] == 1 for r in rows)


def test_crash_mid_document_is_recovered_on_next_start(workspace):
    add_pdfs(workspace, 2)
    workspace.processor.scan()
    doc = workspace.db.get_pending()[0]
    workspace.db.mark_processing(doc["id"])
    job = workspace.processor._start_job("analysis", "pending", {}, 2)    # job row left 'running' by the crash
    from tests.conftest import simulate_process_death
    simulate_process_death()
    from src.database import Database
    reopened = Database(workspace.db.path)
    assert reopened.stats()["remaining"] == 2
    assert [j["status"] for j in reopened.list_jobs() if j["id"] == job] == ["interrupted"]


# ------------------------------------------------------------------ rule changes and jobs
def test_jobs_record_the_rule_version_and_snapshot(workspace):
    add_pdfs(workspace, 2)
    workspace.processor.scan()
    summary = workspace.processor.run()
    job = workspace.db.list_jobs()[0]
    assert job["id"] == summary.job_id and job["status"] == "completed"
    assert job["config_hash"] == workspace.processor.analysis.content_hash
    assert (job["planned"], job["processed"], job["failed"]) == (2, 2, 0)
    snapshot = workspace.db.get_config_version(job["config_hash"])
    assert json.loads(snapshot)["categories"]["PROCUREMENT"]["keywords"] == ["tender", "procurement"]


def test_changing_rules_does_not_alter_a_running_job(workspace, analysis_file):
    for i in range(4):
        make_pdf(workspace.source / f"a{i}.pdf", [AUCTION + f" number {i}"])
    workspace.processor.scan()
    old_hash = workspace.processor.analysis.content_hash
    saved = {}

    def progress(done, total, name):
        if done == 1:                                 # the user saves new rules while the job is running
            draft = kc.draft_from_config(load_analysis_config(analysis_file))
            kc.add_keywords(draft, "PROCUREMENT", "auction")
            saved["config"] = kc.save_draft(draft, analysis_file)

    summary = workspace.processor.run(progress=progress)
    assert saved["config"].content_hash != old_hash
    rows = workspace.db.list_documents()
    assert {r["config_hash"] for r in rows} == {old_hash}                       # whole job used the starting rules
    assert {r["primary_category"] for r in rows} == {"REVIEW_REQUIRED"}
    assert workspace.db.list_jobs()[0]["config_hash"] == old_hash
    assert summary.config_hash == old_hash

    # the NEXT job uses the saved rules (documents are queued for re-analysis explicitly)
    new_proc = Processor(workspace.settings, load_analysis_config(analysis_file), workspace.db)
    assert workspace.db.count_stale(new_proc.analysis.content_hash) == 4
    workspace.db.reset_stale(new_proc.analysis.content_hash)
    new_summary = new_proc.run()
    assert new_summary.config_hash == saved["config"].content_hash
    assert {r["primary_category"] for r in workspace.db.list_documents()} == {"PROCUREMENT"}
    assert len(workspace.db.list_jobs()) == 2


def test_rule_changes_never_delete_records_reviews_or_reports(workspace):
    from src.reporting import generate_reports
    make_pdf(workspace.source / "t.pdf", [TENDER])
    make_pdf(workspace.source / "n.pdf", ["A cheerful letter about gardening and flowers in spring season."])
    workspace.processor.scan()
    workspace.processor.run()
    letter = [d for d in workspace.db.list_documents() if d["file_name"] == "n.pdf"][0]
    workspace.db.add_review(letter["id"], "sara", "relevant", "PROCUREMENT")
    xlsx, _ = generate_reports(workspace.db, workspace.settings.report_dir)

    draft = kc.draft_from_config(workspace.processor.analysis)
    kc.delete_category(draft, "FINANCE_BUDGET")
    kc.rename_category(draft, "PROCUREMENT", "TENDERING")
    new_cfg = kc.save_draft(draft, workspace.settings.word_analysis_file)
    workspace.db.rename_category("PROCUREMENT", "TENDERING")

    rows = {d["file_name"]: d for d in workspace.db.list_documents()}
    assert set(rows) == {"t.pdf", "n.pdf"}                                          # records kept
    assert rows["n.pdf"]["review_status"] == "relevant" and rows["n.pdf"]["final_category"] == "TENDERING"
    assert len(workspace.db.reviews_for(letter["id"])) == 1                         # audit trail kept
    assert rows["t.pdf"]["primary_category"] == "TENDERING"
    assert xlsx.exists()                                                            # old report untouched
    Processor(workspace.settings, new_cfg, workspace.db).run(doc_ids=[r["id"] for r in rows.values()])
    after = {d["file_name"]: d for d in workspace.db.list_documents()}
    assert after["n.pdf"]["review_status"] == "relevant"                           # human decision survives re-analysis
    assert after["n.pdf"]["primary_category"] == "REVIEW_REQUIRED"                 # unmatched stays REVIEW_REQUIRED


def test_sources_are_untouched_by_every_job_type(workspace):
    add_pdfs(workspace, 4)
    before = source_hashes(workspace)
    workspace.processor.scan()
    workspace.processor.verify_hashes()
    workspace.processor.run(doc_ids=workspace.processor.plan_job("first_n", 2).doc_ids)
    workspace.processor.run()
    workspace.processor.run(doc_ids=workspace.processor.plan_job("all", force=True).doc_ids)
    assert source_hashes(workspace) == before
