"""Phase 7: held-back documents, source-change detection, reconciliation and the failure report."""
import os

from src import organizer
from src.organizer import (
    BLOCKED, COPY, HELD, count_awaiting_copy, count_held_back, export_reconciliation_csv, failure_report,
    plan_copy, reconcile_copies, run_copy,
)
from src.pdf_inventory import sha256_file
from tests.conftest import make_pdf

TENDER = "This notice invites a tender for road construction works under the program."
BUDGET = "The annual expenditure statement is attached with budget allocation details."
NOTHING = "A cheerful letter about gardening, flowers and the weather in spring season."


def analyzed(ws):
    ws.processor.scan()
    ws.processor.run()


def plan(ws, **kw):
    return plan_copy(ws.db, ws.processor.analysis, ws.source, ws.settings.output_dir, **kw)


def copy(ws, p=None, **kw):
    return run_copy(ws.db, p or plan(ws), ws.source, ws.settings.output_dir, enabled=True, **kw)


def recon(ws, **kw):
    return reconcile_copies(ws.db, ws.processor.analysis, ws.settings.output_dir, ws.source, **kw)


def kinds(result):
    return sorted(i.kind for i in result.issues)


def set_doc(ws, name, **columns):
    doc = {d["file_name"]: d for d in ws.db.list_documents()}[name]
    sets = ", ".join(f"{c} = ?" for c in columns)
    with ws.db._tx() as conn:
        conn.execute(f"UPDATE documents SET {sets} WHERE id = ?", (*columns.values(), doc["id"]))
    return doc["id"]


def snapshot(ws):
    return {str(p): (sha256_file(p), p.stat().st_mtime_ns) for p in ws.source.rglob("*") if p.is_file()}


# ------------------------------------------------------------------------------------------ hold rules
def test_ambiguous_documents_are_held_back_and_never_copied(workspace):
    make_pdf(workspace.source / "t.pdf", [TENDER])
    make_pdf(workspace.source / "b.pdf", [BUDGET])
    analyzed(workspace)
    set_doc(workspace, "t.pdf", match_strength="ambiguous")
    p = plan(workspace)
    held = [i for i in p.items if i.action == HELD]
    assert len(held) == 1 and held[0].source_path.endswith("t.pdf") and "ambiguous" in held[0].note
    assert p.counts()["PROCUREMENT"][HELD] == 1
    summary = copy(workspace, p)
    assert summary.copied == 1 and summary.held == 1
    assert not (workspace.settings.output_dir / "PROCUREMENT").exists()
    assert (workspace.settings.output_dir / "FINANCE_BUDGET" / "b.pdf").exists()
    # no manifest record is created for a held document
    assert [m["document_id"] for m in workspace.db.manifest()] == [
        {d["file_name"]: d["id"] for d in workspace.db.list_documents()}["b.pdf"]]
    categories = workspace.processor.analysis
    assert count_held_back(workspace.db, categories, False) == 1
    assert count_awaiting_copy(workspace.db, categories, False) == 0


def test_pending_or_uncertain_review_is_held_but_human_relevant_releases(workspace):
    make_pdf(workspace.source / "t.pdf", [TENDER])
    analyzed(workspace)
    doc_id = set_doc(workspace, "t.pdf", review_status="pending")
    assert plan(workspace).counts()["PROCUREMENT"][HELD] == 1
    workspace.db.add_review(doc_id, "sara", "uncertain", None)
    assert plan(workspace).counts()["PROCUREMENT"][HELD] == 1
    workspace.db.add_review(doc_id, "sara", "relevant", "PROCUREMENT")
    assert plan(workspace).counts()["PROCUREMENT"][COPY] == 1
    assert copy(workspace).copied == 1


def test_review_required_documents_stay_opt_in(workspace):
    make_pdf(workspace.source / "n.pdf", [NOTHING])
    analyzed(workspace)
    assert not plan(workspace).items
    p = plan(workspace, include_review_required=True)
    assert p.counts()["REVIEW_REQUIRED"][COPY] == 1


# --------------------------------------------------------------------------------------- source change
def test_source_changed_after_analysis_is_blocked_in_dry_run(workspace):
    src = make_pdf(workspace.source / "a.pdf", [TENDER])
    analyzed(workspace)
    make_pdf(src, [TENDER + " edited after analysis, so it is longer now"])
    p = plan(workspace)
    assert p.items[0].action == BLOCKED
    assert "changed" in p.items[0].note.lower()
    assert copy(workspace, p).copied == 0
    assert not list(workspace.settings.output_dir.rglob("*.pdf"))


# ------------------------------------------------------------------------------------- reconciliation
def test_clean_reconciliation_after_copy_and_per_category_table(workspace):
    make_pdf(workspace.source / "t.pdf", [TENDER])
    make_pdf(workspace.source / "b.pdf", [BUDGET])
    analyzed(workspace)
    copy(workspace)
    for full in (False, True):
        r = recon(workspace, full=full)
        assert r.clean and r.manifest_rows == 2 and r.consistent == 2
    rows = {row["category"]: row for row in r.per_category}
    assert rows["PROCUREMENT"]["copied (verified)"] == 1 and rows["PROCUREMENT"]["awaiting"] == 0
    assert rows["FINANCE_BUDGET"]["eligible"] == 1


def test_reconciliation_counts_awaiting_and_held(workspace):
    make_pdf(workspace.source / "t.pdf", [TENDER])
    make_pdf(workspace.source / "b.pdf", [BUDGET])
    analyzed(workspace)
    set_doc(workspace, "b.pdf", match_strength="ambiguous")
    r = recon(workspace)
    assert (r.awaiting, r.held_back) == (1, 1) and r.manifest_rows == 0 and r.clean


def test_missing_destination_is_reported_and_nothing_is_repaired(workspace):
    make_pdf(workspace.source / "t.pdf", [TENDER])
    analyzed(workspace)
    copy(workspace)
    dest = workspace.settings.output_dir / "PROCUREMENT" / "t.pdf"
    dest.unlink()
    r = recon(workspace)
    assert kinds(r) == ["destination_missing"]
    assert not dest.exists()                       # reconciliation is read-only


def test_changed_destination_detected_by_size_and_by_full_hash(workspace):
    make_pdf(workspace.source / "t.pdf", [TENDER])
    analyzed(workspace)
    copy(workspace)
    dest = workspace.settings.output_dir / "PROCUREMENT" / "t.pdf"
    data = bytearray(dest.read_bytes())
    data[len(data) // 2] ^= 0xFF                    # same size, different content
    dest.write_bytes(bytes(data))
    assert recon(workspace).clean                  # quick mode cannot see it ...
    assert kinds(recon(workspace, full=True)) == ["destination_changed"]   # ... full mode does
    dest.write_bytes(bytes(data) + b"extra")
    assert "destination_size_differs" in kinds(recon(workspace))


def test_source_missing_and_source_changed_are_reported(workspace):
    a = make_pdf(workspace.source / "a.pdf", [TENDER])
    b = make_pdf(workspace.source / "b.pdf", [BUDGET])
    analyzed(workspace)
    copy(workspace)
    a.unlink()
    make_pdf(b, [BUDGET + " modified later with more words so the size changes"])
    r = recon(workspace)
    found = {i.file: i.kind for i in r.issues}
    assert found["a.pdf"] == "source_missing"
    assert found["b.pdf"] == "source_changed_since_analysis"
    assert (workspace.settings.output_dir / "PROCUREMENT" / "a.pdf").exists()   # copies are never deleted


def test_category_change_after_copy_is_reported_and_copy_kept(workspace):
    make_pdf(workspace.source / "t.pdf", [TENDER])
    analyzed(workspace)
    copy(workspace)
    doc = workspace.db.list_documents()[0]
    workspace.db.add_review(doc["id"], "sara", "relevant", "FINANCE_BUDGET")
    r = recon(workspace)
    assert kinds(r) == ["category_changed"]
    assert (workspace.settings.output_dir / "PROCUREMENT" / "t.pdf").exists()


def test_untracked_and_incomplete_files_in_output_are_reported(workspace):
    make_pdf(workspace.source / "t.pdf", [TENDER])
    analyzed(workspace)
    copy(workspace)
    folder = workspace.settings.output_dir / "PROCUREMENT"
    (folder / "stranger.pdf").write_bytes(b"%PDF-not ours")
    (folder / "half.pdf.part").write_bytes(b"partial")
    r = recon(workspace)
    assert kinds(r) == ["incomplete_leftover", "untracked_file"]
    assert (folder / "stranger.pdf").exists() and (folder / "half.pdf.part").exists()
    assert os.path.isdir(workspace.settings.output_dir / "manifest")


def test_failed_copy_is_reported_until_a_retry_succeeds(workspace, monkeypatch):
    make_pdf(workspace.source / "a.pdf", [TENDER])
    analyzed(workspace)
    real = organizer._copy_verified

    def boom(src, dest, expected):
        raise OSError("disk full")

    monkeypatch.setattr(organizer, "_copy_verified", boom)
    copy(workspace)
    assert kinds(recon(workspace)) == ["copy_failed"]
    report = failure_report(workspace.db)
    assert len(report) == 1 and "disk full" in report[0]["error"] and report[0]["file_name"] == "a.pdf"
    monkeypatch.setattr(organizer, "_copy_verified", real)
    assert copy(workspace).copied == 1
    assert recon(workspace).clean and failure_report(workspace.db) == []


def test_reconciliation_csv_export_and_source_preservation(workspace):
    make_pdf(workspace.source / "t.pdf", [TENDER])
    make_pdf(workspace.source / "b.pdf", [BUDGET])
    analyzed(workspace)
    before = snapshot(workspace)
    copy(workspace)
    (workspace.settings.output_dir / "PROCUREMENT" / "t.pdf").unlink()
    r = recon(workspace, full=True)
    path = export_reconciliation_csv(r, workspace.settings.output_dir / "manifest" / "reconciliation.csv")
    text = path.read_text(encoding="utf-8-sig")
    assert text.splitlines()[0] == "issue,document_id,file,category,path,detail"
    assert "destination_missing" in text
    assert snapshot(workspace) == before
