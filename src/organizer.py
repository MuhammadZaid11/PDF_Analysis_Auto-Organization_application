"""Safe, resumable, idempotent copying of classified PDFs into category folders.

Guarantees
* originals are only ever READ (never moved, renamed, deleted or modified)
* nothing is copied unless the caller passes enabled=True after a dry-run plan
* existing destination files are never overwritten; collisions get a deterministic hash suffix
* every copy is verified by SHA-256 against the source hash recorded at analysis time
* a failure on one file is recorded and the run continues
* ambiguous documents, and documents still waiting for a human decision, are held back (never copied automatically);
  failed (PROCESSING_ERROR) documents are never copied
* reconcile_copies() compares classification results with what is on disk and only reports; it never deletes
"""
from __future__ import annotations

import csv
import logging
import os
import re
import shutil
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .config import PROCESSING_ERROR, REVIEW_REQUIRED, AnalysisConfig, ConfigError, is_inside, validate_paths
from .database import COPIED_STATUSES as COPIED_OK
from .database import Database
from .pdf_inventory import extended_path, sha256_file

log = logging.getLogger("sdpms.organizer")

MAX_DEST_PATH = 240
_ILLEGAL = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}

# plan actions
COPY, SKIP_VERIFIED, SKIP_DUPLICATE, BLOCKED, HELD = "copy", "skip_verified", "skip_duplicate", "blocked", "held_back"
SOURCE_TIME_TOLERANCE = 2.0  # seconds; file systems round modification times differently


def copy_hold_reason(doc: dict) -> str | None:
    """Why a document must NOT be copied automatically, or None if it may be.

    * a person's 'relevant' decision always allows copying (into the category the person chose)
    * an ambiguous automated result needs a human decision first
    * a document with a category that a person still has to confirm is held back
    * REVIEW_REQUIRED documents (weak / unmatched / no text) are only copied when the user opts in to that folder
    """
    if doc.get("review_status") == "relevant":
        return None
    if doc.get("match_strength") == "ambiguous":
        return "ambiguous result - decide it in Classification Review first"
    if doc.get("review_status") in ("pending", "uncertain") and doc.get("final_category") != REVIEW_REQUIRED:
        return "waiting for a human review decision"
    return None


def source_changed_reason(doc: dict) -> str | None:
    """Cheap check (size and date only) that the source still looks like it did when it was analyzed."""
    try:
        stat = os.stat(extended_path(doc["source_path"]))
    except OSError:
        return "source file not found"
    if doc.get("file_size") is not None and stat.st_size != doc["file_size"]:
        return "source file size changed since it was analyzed - refresh the inventory and re-analyze"
    if doc.get("modified_time") is not None and abs(stat.st_mtime - doc["modified_time"]) > SOURCE_TIME_TOLERANCE:
        return "source file date changed since it was analyzed - refresh the inventory and re-analyze"
    return None


def sanitize_filename(name: str) -> str:
    """Make a file name safe for Windows (illegal characters, reserved names, trailing dots/spaces)."""
    cleaned = _ILLEGAL.sub("_", name).rstrip(" .")
    if not cleaned:
        cleaned = "document.pdf"
    if cleaned.split(".")[0].lower() in _RESERVED:
        cleaned = "_" + cleaned
    return cleaned


def _fit_length(directory: Path, stem: str, extra: str, suffix: str) -> str:
    """Shorten the stem (never the hash suffix `extra`) so the path stays under MAX_DEST_PATH."""
    room = MAX_DEST_PATH - len(str(directory)) - 1 - len(extra) - len(suffix) - len(".part")
    if room < 20:
        raise ValueError("Destination folder path is too long; choose a shorter output folder.")
    return stem[:room] + extra + suffix


def resolve_destination(
    category_dir: Path, file_name: str, sha256: str, reserved: dict[Path, str] | None = None
) -> tuple[Path, str]:
    """Pick a destination path. Deterministic: depends only on the name, the hash and what exists.

    Returns (path, action) where action is COPY (path is free) or SKIP_VERIFIED (an identical
    file is already there). `reserved` maps paths already claimed earlier in the same plan.
    """
    reserved = reserved if reserved is not None else {}
    safe = sanitize_filename(file_name)
    stem, suffix = os.path.splitext(safe)
    suffix = suffix or ".pdf"
    candidates = [_fit_length(category_dir, stem, "", suffix)]
    for length in (8, 16, 64):
        candidates.append(_fit_length(category_dir, stem, f"__{sha256[:length]}", suffix))
    for name in candidates:
        path = category_dir / name
        if path in reserved:
            if reserved[path] == sha256:
                return path, SKIP_VERIFIED
            continue
        real = extended_path(path)
        if not os.path.exists(real):
            return path, COPY
        if sha256_file(path) == sha256:
            return path, SKIP_VERIFIED
    raise FileExistsError(f"Could not find a free destination name for {file_name}")


@dataclass
class CopyItem:
    doc_id: int
    source_path: str
    category: str
    sha256: str
    dest_path: str | None
    action: str
    note: str = ""


@dataclass
class CopyPlan:
    items: list[CopyItem] = field(default_factory=list)
    output_dir: Path | None = None

    def counts(self) -> dict[str, dict[str, int]]:
        """Per category: how many files would be copied / are already present / skipped."""
        table: dict[str, dict[str, int]] = {}
        for item in self.items:
            row = table.setdefault(item.category, {COPY: 0, SKIP_VERIFIED: 0, SKIP_DUPLICATE: 0, BLOCKED: 0, HELD: 0})
            row[item.action] += 1
        return table

    @property
    def to_copy(self) -> int:
        return sum(1 for i in self.items if i.action == COPY)


def categories_to_copy(analysis: AnalysisConfig, include_review_required: bool) -> list[str]:
    cats = list(analysis.content_categories)
    if include_review_required:
        cats.append(REVIEW_REQUIRED)
    return [c for c in cats if c != PROCESSING_ERROR]  # failed documents are never copied


def count_awaiting_copy(db: Database, analysis: AnalysisConfig, include_review_required: bool = False) -> int:
    """Documents that belong in a category folder but have no verified copy yet."""
    docs = db.candidates_for_copy(categories_to_copy(analysis, include_review_required))
    return sum(1 for d in docs if d["copy_status"] not in ("copied", "skipped_existing") and copy_hold_reason(d) is None)


def count_held_back(db: Database, analysis: AnalysisConfig, include_review_required: bool = False) -> int:
    """Documents that would otherwise be copied but need a human decision first."""
    docs = db.candidates_for_copy(categories_to_copy(analysis, include_review_required))
    return sum(1 for d in docs if copy_hold_reason(d) is not None)


def plan_copy(
    db: Database,
    analysis: AnalysisConfig,
    source_dir: Path,
    output_dir: Path,
    *,
    include_review_required: bool = False,
    skip_duplicates: bool = False,
) -> CopyPlan:
    """Dry run: decide what would happen, touching nothing on disk."""
    problems = validate_paths(source_dir, output_dir, require_source_exists=False)
    if problems:
        raise ConfigError(problems)
    plan = CopyPlan(output_dir=Path(output_dir))
    reserved: dict[Path, str] = {}
    for doc in db.candidates_for_copy(categories_to_copy(analysis, include_review_required)):
        category = doc["final_category"]
        item = CopyItem(doc["id"], doc["source_path"], category, doc["sha256"], None, COPY)
        hold = copy_hold_reason(doc)
        changed = None if hold else source_changed_reason(doc)
        if hold:
            item.action, item.note = HELD, hold
        elif skip_duplicates and doc["duplicate_status"] == "duplicate":
            item.action, item.note = SKIP_DUPLICATE, "identical content already handled (duplicate)"
        elif changed:
            item.action, item.note = BLOCKED, changed
        else:
            try:
                dest, action = resolve_destination(Path(output_dir) / category, Path(doc["source_path"]).name,
                                                   doc["sha256"], reserved)
            except (OSError, ValueError) as exc:
                item.action, item.note = BLOCKED, str(exc)
            else:
                if is_inside(dest, source_dir):
                    item.action, item.note = BLOCKED, "destination would be inside the source folder"
                else:
                    item.dest_path, item.action = str(dest), action
                    reserved[dest] = doc["sha256"]
        plan.items.append(item)
    return plan


@dataclass
class CopySummary:
    copied: int = 0
    skipped: int = 0
    failed: int = 0
    verified: int = 0
    held: int = 0
    stopped: bool = False
    errors: list[str] = field(default_factory=list)
    manifest_csv: str | None = None


ProgressCallback = Callable[[int, int, str], None]


def _copy_verified(src: Path, dest: Path, expected_hash: str) -> str:
    """Copy via a temporary '.part' file, verify SHA-256, then publish without overwriting."""
    tmp = Path(str(dest) + ".part")
    real_tmp, real_dest = extended_path(tmp), extended_path(dest)
    if os.path.exists(real_tmp):
        os.remove(real_tmp)  # leftover from an interrupted run of this tool
    try:
        with open(extended_path(src), "rb") as fin, open(real_tmp, "xb") as fout:
            shutil.copyfileobj(fin, fout, 1024 * 1024)
            fout.flush()
            os.fsync(fout.fileno())
        digest = sha256_file(tmp)
        if digest != expected_hash:
            raise OSError(f"hash mismatch after copy (expected {expected_hash[:12]}..., got {digest[:12]}...)")
        shutil.copystat(extended_path(src), real_tmp)
        if os.path.exists(real_dest):
            raise FileExistsError("destination appeared during copy; refusing to overwrite")
        os.rename(real_tmp, real_dest)  # also fails on Windows if dest exists -> never overwrites
        return digest
    finally:
        if os.path.exists(real_tmp):
            os.remove(real_tmp)


def run_copy(
    db: Database,
    plan: CopyPlan,
    source_dir: Path,
    output_dir: Path,
    *,
    enabled: bool,
    stop_event: threading.Event | None = None,
    progress: ProgressCallback | None = None,
) -> CopySummary:
    """Execute a plan. Requires enabled=True (the explicit user confirmation)."""
    if not enabled:
        raise PermissionError("Copying is disabled. Enable and confirm it explicitly first.")
    problems = validate_paths(source_dir, output_dir, require_source_exists=False)
    if problems:
        raise ConfigError(problems)
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)  # created only now, when copying is confirmed
    run_id = datetime.now().strftime("%Y%m%d-%H%M%S")
    summary = CopySummary()
    total = len(plan.items)
    done = 0

    for item in plan.items:
        if stop_event is not None and stop_event.is_set():
            summary.stopped = True
            break
        done += 1
        src = Path(item.source_path)
        base = dict(source_path=item.source_path, category=item.category, sha256=item.sha256, run_id=run_id)
        try:
            if item.action == HELD:
                summary.held += 1          # nothing is recorded: a held-back document was never a copy attempt
                if progress:
                    progress(done, total, src.name)
                continue
            if item.action == SKIP_DUPLICATE:
                db.record_copy(item.doc_id, destination_path=None, copy_status="skipped_duplicate",
                               verified_hash=None, error=item.note, **base)
                summary.skipped += 1
            elif item.action == BLOCKED:
                db.record_copy(item.doc_id, destination_path=None, copy_status="failed",
                               verified_hash=None, error=f"blocked: {item.note}", **base)
                summary.failed += 1
                summary.errors.append(f"{src.name}: {item.note}")
            else:
                _execute_item(db, item, src, source_dir, output_dir, base, summary)
        except Exception as exc:  # noqa: BLE001 - record and continue with the next file
            log.warning("Copy failed for doc %s: %s", item.doc_id, exc)
            db.record_copy(item.doc_id, destination_path=item.dest_path, copy_status="failed",
                           verified_hash=None, error=f"{type(exc).__name__}: {exc}", **base)
            summary.failed += 1
            summary.errors.append(f"{src.name}: {exc}")
        if progress:
            progress(done, total, src.name)

    summary.manifest_csv = str(export_manifest_csv(db, output_dir / "manifest" / "copy_manifest.csv"))
    return summary


def _execute_item(db, item, src, source_dir, output_dir, base, summary) -> None:
    current_hash = sha256_file(src)
    if current_hash != item.sha256:
        raise OSError("source file changed since it was analyzed; re-run analysis before copying")
    category_dir = output_dir / item.category
    if is_inside(category_dir, source_dir):
        raise OSError("destination would be inside the source folder")
    category_dir.mkdir(parents=True, exist_ok=True)
    # Re-resolve now: disk state may differ from the dry-run plan.
    dest, action = resolve_destination(category_dir, src.name, item.sha256)
    if action == SKIP_VERIFIED:
        db.record_copy(item.doc_id, destination_path=str(dest), copy_status="skipped_existing",
                       verified_hash=item.sha256, error=None, **base)
        summary.skipped += 1
        summary.verified += 1
        return
    digest = _copy_verified(src, dest, item.sha256)
    db.record_copy(item.doc_id, destination_path=str(dest), copy_status="copied",
                   verified_hash=digest, error=None, **base)
    summary.copied += 1
    summary.verified += 1


MANIFEST_COLUMNS = ["document_id", "source_path", "destination_path", "category", "sha256", "copy_status",
                    "verified", "verified_hash", "error", "run_id", "updated_at"]


def export_manifest_csv(db: Database, path: Path) -> Path:
    """Write the copy manifest as UTF-8 CSV."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=MANIFEST_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(db.manifest())
    return path


# ----------------------------------------------------------------------------------------------- reconciliation
ISSUE_HELP = {
    "destination_missing": "A copy the manifest lists as done is no longer on disk.",
    "destination_size_differs": "The copy's size differs from the source size recorded at analysis.",
    "destination_changed": "The copy's SHA-256 no longer matches the verified hash.",
    "source_missing": "The original is no longer in the source folder (the copy, if any, is kept).",
    "source_changed_since_analysis": "The original changed on disk after it was analyzed; refresh the inventory and re-analyze.",
    "source_changed_since_copy": "The document was re-analyzed with different content after it was copied.",
    "category_changed": "The document's category changed after copying, so the copy sits in an old category folder.",
    "copy_failed": "The last copy attempt failed (see the error).",
    "untracked_file": "A PDF in the output folder is not listed in the manifest (it was not created by a verified copy).",
    "incomplete_leftover": "A '.part' file was left by an interrupted copy; it is safe to delete manually.",
}
MAX_SCAN_ENTRIES = 50_000


@dataclass
class Issue:
    kind: str
    doc_id: int | None
    file: str
    category: str
    path: str
    detail: str = ""


@dataclass
class Reconciliation:
    mode: str = "quick"
    manifest_rows: int = 0            # successful copies checked
    consistent: int = 0               # checked copies with no issue
    awaiting: int = 0                 # classified, eligible, not copied yet
    held_back: int = 0                # need a human decision first
    issues: list[Issue] = field(default_factory=list)
    per_category: list[dict] = field(default_factory=list)
    truncated: bool = False

    def counts_by_kind(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for issue in self.issues:
            out[issue.kind] = out.get(issue.kind, 0) + 1
        return out

    @property
    def clean(self) -> bool:
        return not self.issues


def reconcile_copies(db: Database, analysis: AnalysisConfig, output_dir: Path, source_dir: Path, *,
                     full: bool = False, include_review_required: bool = False,
                     stop_event: threading.Event | None = None, progress: ProgressCallback | None = None) -> Reconciliation:
    """Compare classification results, the copy manifest and the files on disk. READ-ONLY: nothing is moved,
    deleted or repaired. `full=True` also re-computes SHA-256 of every copy and of every source (slow)."""
    from .database import EFFECTIVE_CATEGORY_SQL  # local import keeps the module header small

    result = Reconciliation(mode="full (SHA-256)" if full else "quick (existence and size)")
    rows = db.query(
        "SELECT m.document_id, m.source_path, m.destination_path, m.category, m.sha256 AS manifest_sha, m.copy_status, "
        "m.verified_hash, m.error, d.file_name, d.file_size, d.sha256 AS doc_sha, d.processing_status, "
        f"({EFFECTIVE_CATEGORY_SQL}) AS final_category "
        "FROM copy_manifest m JOIN documents d ON d.id = m.document_id ORDER BY m.document_id, m.rowid")
    succeeded = {r["document_id"] for r in rows if r["copy_status"] in COPIED_OK}
    tracked: set[str] = set()
    per_cat: dict[str, dict[str, int]] = {}

    def bucket(category: str) -> dict[str, int]:
        return per_cat.setdefault(category, {"eligible": 0, "copied (verified)": 0, "awaiting": 0, "held back": 0, "problems": 0})

    total = len(rows)
    for n, row in enumerate(rows, 1):
        if stop_event is not None and stop_event.is_set():
            break
        category, name = row["category"], row["file_name"]
        if row["copy_status"] == "failed":
            if row["document_id"] not in succeeded:       # a later successful copy supersedes the failure
                result.issues.append(Issue("copy_failed", row["document_id"], name, category, row["source_path"], row["error"] or ""))
                bucket(category)["problems"] += 1
            continue
        if row["copy_status"] not in COPIED_OK or not row["destination_path"]:
            continue
        tracked.add(os.path.normcase(os.path.abspath(row["destination_path"])))
        result.manifest_rows += 1
        found = []
        dest = Path(row["destination_path"])
        real_dest = extended_path(dest)
        if not os.path.isfile(real_dest):
            found.append(("destination_missing", "the file is not at " + str(dest)))
        else:
            if row["file_size"] is not None and os.path.getsize(real_dest) != row["file_size"]:
                found.append(("destination_size_differs", f"copy is {os.path.getsize(real_dest):,} bytes, source was {row['file_size']:,}"))
            if full and sha256_file(dest) != (row["verified_hash"] or row["manifest_sha"]):
                found.append(("destination_changed", "SHA-256 differs from the verified hash"))
        source = Path(row["source_path"])
        if row["processing_status"] == "missing" or not os.path.isfile(extended_path(source)):
            found.append(("source_missing", "the original was not found"))
        else:
            if row["doc_sha"] and row["doc_sha"] != row["manifest_sha"]:
                found.append(("source_changed_since_copy", "the document's current SHA-256 differs from the copied one"))
            elif row["file_size"] is not None and os.path.getsize(extended_path(source)) != row["file_size"]:
                found.append(("source_changed_since_analysis", "the original's size differs from the analyzed size"))
            elif full and sha256_file(source) != row["manifest_sha"]:
                found.append(("source_changed_since_analysis", "the original's SHA-256 differs from the copied one"))
        if row["final_category"] != category:
            found.append(("category_changed", f"now classified as {row['final_category']}, copy is in {category}"))
        for kind, detail in found:
            result.issues.append(Issue(kind, row["document_id"], name, category, str(dest), detail))
        if found:
            bucket(category)["problems"] += 1
        else:
            result.consistent += 1
            bucket(category)["copied (verified)"] += 1
        if progress:
            progress(n, total, name)

    for doc in db.candidates_for_copy(categories_to_copy(analysis, include_review_required)):
        entry = bucket(doc["final_category"])
        entry["eligible"] += 1
        if copy_hold_reason(doc) is not None:
            entry["held back"] += 1
            result.held_back += 1
        elif doc["copy_status"] not in COPIED_OK:
            entry["awaiting"] += 1
            result.awaiting += 1

    output_dir = Path(output_dir)
    seen = 0
    if output_dir.is_dir():
        for folder, dirs, files in os.walk(output_dir):
            dirs[:] = [d for d in dirs if d != "manifest"]
            for fname in files:
                seen += 1
                if seen > MAX_SCAN_ENTRIES:
                    result.truncated = True
                    break
                full_path = os.path.join(folder, fname)
                category = os.path.basename(folder)
                if fname.lower().endswith(".part"):
                    result.issues.append(Issue("incomplete_leftover", None, fname, category, full_path, "interrupted copy"))
                elif fname.lower().endswith(".pdf") and os.path.normcase(os.path.abspath(full_path)) not in tracked:
                    result.issues.append(Issue("untracked_file", None, fname, category, full_path, "not in the manifest"))
            if result.truncated:
                break
    result.per_category = [{"category": c, **v} for c, v in sorted(per_cat.items())]
    return result


def export_reconciliation_csv(result: Reconciliation, path: Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.writer(handle)
        writer.writerow(["issue", "document_id", "file", "category", "path", "detail"])
        for i in result.issues:
            writer.writerow([i.kind, i.doc_id, i.file, i.category, i.path, i.detail])
    return path


def failure_report(db: Database) -> list[dict]:
    """Copy attempts that failed and have not been fixed by a later successful copy of the same document."""
    return db.query(
        "SELECT m.document_id, d.file_name, m.category, m.copy_status, m.error, m.updated_at, m.run_id "
        "FROM copy_manifest m JOIN documents d ON d.id = m.document_id WHERE m.copy_status = 'failed' "
        "AND NOT EXISTS (SELECT 1 FROM copy_manifest ok WHERE ok.document_id = m.document_id "
        "AND ok.copy_status IN ('copied', 'skipped_existing')) ORDER BY m.updated_at DESC")
