import threading

import pytest

from src import organizer
from src.config import ConfigError
from src.organizer import (
    BLOCKED, COPY, SKIP_DUPLICATE, SKIP_VERIFIED, plan_copy, resolve_destination, run_copy,
    sanitize_filename,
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
    p = p or plan(ws)
    return run_copy(ws.db, p, ws.source, ws.settings.output_dir, enabled=True, **kw)


def source_snapshot(ws):
    return {str(p): (sha256_file(p), p.stat().st_mtime_ns) for p in ws.source.rglob("*") if p.is_file()}


def test_dry_run_creates_nothing_and_counts_categories(workspace):
    make_pdf(workspace.source / "t.pdf", [TENDER])
    make_pdf(workspace.source / "b.pdf", [BUDGET])
    make_pdf(workspace.source / "n.pdf", [NOTHING])
    analyzed(workspace)
    p = plan(workspace)
    counts = p.counts()
    assert counts["PROCUREMENT"][COPY] == 1 and counts["FINANCE_BUDGET"][COPY] == 1
    assert "REVIEW_REQUIRED" not in counts          # not copied unless explicitly enabled
    assert not workspace.settings.output_dir.exists()  # output folder not created by a dry run
    assert "REVIEW_REQUIRED" in plan(workspace, include_review_required=True).counts()


def test_copy_requires_explicit_enable(workspace):
    make_pdf(workspace.source / "t.pdf", [TENDER])
    analyzed(workspace)
    with pytest.raises(PermissionError):
        run_copy(workspace.db, plan(workspace), workspace.source, workspace.settings.output_dir, enabled=False)
    assert not workspace.settings.output_dir.exists()


def test_successful_copy_is_verified_and_sources_untouched(workspace):
    src = make_pdf(workspace.source / "sub" / "t.pdf", [TENDER])
    make_pdf(workspace.source / "b.pdf", [BUDGET])
    analyzed(workspace)
    before = source_snapshot(workspace)
    summary = copy(workspace)
    out = workspace.settings.output_dir
    assert (summary.copied, summary.failed, summary.verified) == (2, 0, 2)
    assert sha256_file(out / "PROCUREMENT" / "t.pdf") == sha256_file(src)
    assert (out / "FINANCE_BUDGET" / "b.pdf").exists()
    assert not list(out.rglob("*.part"))
    assert source_snapshot(workspace) == before and src.exists()
    row = {d["file_name"]: d for d in workspace.db.list_documents()}["t.pdf"]
    assert row["copy_status"] == "copied" and row["copy_verified_hash"] == row["sha256"]
    assert row["destination_path"].endswith("t.pdf")
    manifest = workspace.db.manifest()
    assert len(manifest) == 2 and all(m["verified"] == 1 for m in manifest)
    assert (out / "manifest" / "copy_manifest.csv").exists()


def test_processing_errors_are_never_copied(workspace):
    (workspace.source / "bad.pdf").write_bytes(b"junk")
    make_pdf(workspace.source / "t.pdf", [TENDER])
    analyzed(workspace)
    copy(workspace, plan(workspace, include_review_required=True))
    assert not (workspace.settings.output_dir / "PROCESSING_ERROR").exists()
    names = [p.name for p in workspace.settings.output_dir.rglob("*.pdf")]
    assert names == ["t.pdf"]


def test_copy_is_idempotent_and_resumable(workspace):
    make_pdf(workspace.source / "t.pdf", [TENDER])
    analyzed(workspace)
    first = copy(workspace)
    second = copy(workspace)
    assert first.copied == 1 and second.copied == 0 and second.skipped == 1 and second.verified == 1
    assert len(list((workspace.settings.output_dir / "PROCUREMENT").glob("*.pdf"))) == 1
    assert workspace.db.list_documents()[0]["copy_status"] == "skipped_existing"
    assert plan(workspace).counts()["PROCUREMENT"][SKIP_VERIFIED] == 1
    assert len(workspace.db.manifest()) == 1  # same row updated, no duplicate manifest records


def test_filename_collision_uses_deterministic_hash_suffix(workspace):
    a = make_pdf(workspace.source / "x" / "report.pdf", [TENDER])
    b = make_pdf(workspace.source / "y" / "report.pdf", [TENDER + " a different second document body"])
    analyzed(workspace)
    summary = copy(workspace)
    files = sorted(p.name for p in (workspace.settings.output_dir / "PROCUREMENT").glob("*.pdf"))
    assert summary.copied == 2 and len(files) == 2 and "report.pdf" in files
    suffixed = [f for f in files if f != "report.pdf"][0]
    assert suffixed.startswith("report__") and suffixed.endswith(".pdf")
    assert sha256_file(a) != sha256_file(b)
    # re-running changes nothing and produces the same names
    again = copy(workspace)
    assert again.copied == 0 and sorted(p.name for p in (workspace.settings.output_dir / "PROCUREMENT").glob("*.pdf")) == files


def test_existing_different_file_is_never_overwritten(workspace):
    make_pdf(workspace.source / "t.pdf", [TENDER])
    analyzed(workspace)
    dest_dir = workspace.settings.output_dir / "PROCUREMENT"
    dest_dir.mkdir(parents=True)
    precious = dest_dir / "t.pdf"
    precious.write_bytes(b"someone elses file")
    summary = copy(workspace)
    assert precious.read_bytes() == b"someone elses file"
    assert summary.copied == 1
    assert len(list(dest_dir.glob("t__*.pdf"))) == 1


def test_identical_existing_file_is_skipped_not_duplicated(workspace):
    src = make_pdf(workspace.source / "t.pdf", [TENDER])
    analyzed(workspace)
    dest_dir = workspace.settings.output_dir / "PROCUREMENT"
    dest_dir.mkdir(parents=True)
    (dest_dir / "t.pdf").write_bytes(src.read_bytes())
    summary = copy(workspace)
    assert summary.copied == 0 and summary.skipped == 1
    assert len(list(dest_dir.iterdir())) == 1


def test_duplicate_documents_can_be_skipped(workspace):
    first = make_pdf(workspace.source / "a.pdf", [TENDER])
    (workspace.source / "b.pdf").write_bytes(first.read_bytes())
    analyzed(workspace)
    p = plan(workspace, skip_duplicates=True)
    assert [i.action for i in p.items] == [COPY, SKIP_DUPLICATE]
    summary = copy(workspace, p)
    assert (summary.copied, summary.skipped) == (1, 1)


def test_copy_failure_is_recorded_and_batch_continues(workspace, monkeypatch):
    make_pdf(workspace.source / "a.pdf", [TENDER])
    make_pdf(workspace.source / "b.pdf", [BUDGET])
    analyzed(workspace)
    real = organizer._copy_verified

    def flaky(src, dest, expected):
        if src.name == "a.pdf":
            raise OSError("disk full")
        return real(src, dest, expected)

    monkeypatch.setattr(organizer, "_copy_verified", flaky)
    summary = copy(workspace)
    assert (summary.copied, summary.failed) == (1, 1) and "disk full" in summary.errors[0]
    rows = {d["file_name"]: d for d in workspace.db.list_documents()}
    assert rows["a.pdf"]["copy_status"] == "failed" and rows["b.pdf"]["copy_status"] == "copied"
    # retry succeeds once the problem is gone
    monkeypatch.setattr(organizer, "_copy_verified", real)
    assert copy(workspace).copied == 1


def test_hash_mismatch_after_copy_is_detected(workspace, monkeypatch):
    make_pdf(workspace.source / "a.pdf", [TENDER])
    analyzed(workspace)
    monkeypatch.setattr(organizer, "sha256_file", lambda p, *a, **k: "0" * 64 if str(p).endswith(".part") else sha256_file(p))
    summary = copy(workspace)
    assert summary.failed == 1 and "hash mismatch" in summary.errors[0]
    assert not list(workspace.settings.output_dir.rglob("*.pdf"))
    assert not list(workspace.settings.output_dir.rglob("*.part"))


def test_source_changed_since_analysis_is_not_copied(workspace):
    src = make_pdf(workspace.source / "a.pdf", [TENDER])
    analyzed(workspace)
    p = plan(workspace)
    make_pdf(src, [TENDER + " now edited after analysis"])
    summary = copy(workspace, p)
    assert summary.failed == 1 and "changed" in summary.errors[0]
    assert not list(workspace.settings.output_dir.rglob("*.pdf"))


def test_unsafe_destinations_are_rejected(workspace):
    make_pdf(workspace.source / "a.pdf", [TENDER])
    analyzed(workspace)
    with pytest.raises(ConfigError):
        plan_copy(workspace.db, workspace.processor.analysis, workspace.source, workspace.source / "out")
    good_plan = plan(workspace)
    with pytest.raises(ConfigError):
        run_copy(workspace.db, good_plan, workspace.source, workspace.source, enabled=True)
    assert not (workspace.source / "PROCUREMENT").exists()


def test_stop_event_halts_copying(workspace):
    for i in range(3):
        make_pdf(workspace.source / f"d{i}.pdf", [TENDER + f" number {i}"])
    analyzed(workspace)
    stop = threading.Event()
    summary = copy(workspace, progress=lambda d, t, n: stop.set() if d == 1 else None, stop_event=stop)
    assert summary.stopped and summary.copied == 1
    assert copy(workspace).copied == 2  # resumes


def test_human_review_changes_destination(workspace):
    make_pdf(workspace.source / "n.pdf", [NOTHING])
    analyzed(workspace)
    doc = workspace.db.list_documents()[0]
    workspace.db.add_review(doc["id"], "sara", "relevant", "FINANCE_BUDGET")
    copy(workspace)
    assert (workspace.settings.output_dir / "FINANCE_BUDGET" / "n.pdf").exists()
    workspace.db.add_review(doc["id"], "sara", "not_relevant", None)
    assert plan(workspace, include_review_required=True).items == []


def test_unicode_filename_copy(workspace):
    make_pdf(workspace.source / "منصوبہ رپورٹ.pdf", [TENDER])
    analyzed(workspace)
    assert copy(workspace).copied == 1
    assert (workspace.settings.output_dir / "PROCUREMENT" / "منصوبہ رپورٹ.pdf").exists()


def test_missing_source_is_blocked_in_plan(workspace):
    src = make_pdf(workspace.source / "a.pdf", [TENDER])
    analyzed(workspace)
    src.unlink()
    assert plan(workspace).items[0].action == BLOCKED


def test_sanitize_and_resolve_helpers(tmp_path):
    assert sanitize_filename('a<b>:c?.pdf') == "a_b__c_.pdf"
    assert sanitize_filename("CON.pdf") == "_CON.pdf"
    assert sanitize_filename("name. ") == "name"
    long_name = "n" * 400 + ".pdf"
    dest, action = resolve_destination(tmp_path / "CAT", long_name, "ab" * 32)
    assert action == COPY and len(str(dest)) < 240 and dest.suffix == ".pdf"
