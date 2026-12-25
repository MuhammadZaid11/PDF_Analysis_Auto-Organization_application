"""Excel and CSV reports built from the SQLite database.

Reports contain metadata and short evidence snippets only - never full document text.

Quality figures appear only in "Review Feedback" and are computed from documents a person has decided, with the
sample size and a caveat next to them. No sheet claims an accuracy for the rules.
"""
from __future__ import annotations

import json
import re
import statistics
from datetime import datetime
from pathlib import Path

import pandas as pd
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from .config import PROCESSING_ERROR, REVIEW_REQUIRED
from .database import COPIED_STATUSES, EFFECTIVE_CATEGORY_SQL, Database
from .organizer import copy_hold_reason
from .review_insights import CAVEAT, quality_summary

SHEETS = ["Summary", "Category Summary", "Operational Metrics", "All Documents", "Matched Documents",
          "Review Required", "Duplicates", "Processing Errors", "Review Feedback", "Review Audit",
          "Keyword Summary", "Copy Manifest"]

_ILLEGAL_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_MAX_CELL = 32000

DOCUMENT_COLUMNS = {
    "file_name": "File Name",
    "source_path": "Source Path",
    "relative_path": "Relative Path",
    "file_size": "File Size (bytes)",
    "modified_time": "Last Modified",
    "page_count": "Pages",
    "department": "Department",
    "pdf_created": "PDF Created",
    "sha256": "SHA-256",
    "text_length": "Extracted Text Length",
    "extraction_status": "Extraction Status",
    "ocr_status": "OCR Status",
    "matched_keywords": "Matched Keywords",
    "matched_categories": "Matched Categories",
    "evidence_snippets": "Evidence Snippets",
    "evidence_pages": "Evidence Pages",
    "config_hash": "Rules Version",
    "primary_category": "Automated Category",
    "match_strength": "Match Strength",
    "decision_rule": "Decision Rule",
    "classification_score": "Rule-Based Score",
    "classification_reason": "Classification Reason",
    "human_decision": "Human Decision",
    "automated_vs_human": "Automated vs Human",
    "final_category": "Final Category",
    "duplicate_status": "Duplicate Status",
    "duplicate_of_path": "Duplicate Of",
    "review_status": "Review Status",
    "review_notes": "Latest Review Notes",
    "reviewed_by": "Reviewed By",
    "destination_path": "Destination Path",
    "copy_status": "Copy Status",
    "copy_verification": "Copy Verification",
    "copy_hold_reason": "Copy Held Back Because",
    "copy_verified_hash": "Copy Verification Hash",
    "processed_at": "Processing Timestamp",
    "processing_ms": "Processing Time (ms)",
    "ocr_duration_ms": "OCR Time (ms)",
    "error_details": "Error Details",
}


def _json_list(value: str | None) -> list:
    if not value:
        return []
    try:
        data = json.loads(value)
    except (TypeError, ValueError):
        return []
    return data if isinstance(data, list) else []


def _evidence_text(value: str | None) -> str:
    parts = [f"[p.{e.get('page')}] {e.get('category')}/{e.get('keyword')}: {e.get('snippet')}"
             for e in _json_list(value) if isinstance(e, dict)]
    return " | ".join(parts)


def _decision_rule(value: str | None) -> str:
    try:
        data = json.loads(value) if value else {}
    except (TypeError, ValueError):
        return ""
    return str(data.get("rule", "")) if isinstance(data, dict) else ""


def _agreement(row: dict) -> str:
    status = row.get("review_status")
    if status not in ("relevant", "not_relevant"):
        return "not reviewed"
    if status == "not_relevant":
        return "changed by reviewer (not relevant)"
    auto = row.get("primary_category")
    return "agreed" if row.get("reviewed_category") == auto else f"changed by reviewer (to {row.get('reviewed_category')})"


def _copy_verification(row: dict) -> str:
    status = row.get("copy_status")
    if status in COPIED_STATUSES:
        return "verified" if row.get("copy_verified_hash") and row.get("copy_verified_hash") == row.get("sha256") \
            else "copied, not verified"
    return {"failed": "failed", "skipped_duplicate": "skipped duplicate"}.get(status, "not copied")


def documents_frame(db: Database) -> pd.DataFrame:
    """One row per (non-missing) document, with human-readable columns."""
    rows = db.query(
        f"SELECT d.*, ({EFFECTIVE_CATEGORY_SQL}) AS final_category, "
        "(SELECT r.notes FROM reviews r WHERE r.document_id = d.id ORDER BY r.id DESC LIMIT 1) AS review_notes, "
        "(SELECT r.reviewer FROM reviews r WHERE r.document_id = d.id ORDER BY r.id DESC LIMIT 1) AS reviewed_by, "
        "(SELECT o.source_path FROM documents o WHERE o.id = d.duplicate_of) AS duplicate_of_path "
        "FROM documents d WHERE d.processing_status != 'missing' ORDER BY d.id"
    )
    frame = pd.DataFrame(rows)
    if frame.empty:
        return pd.DataFrame(columns=list(DOCUMENT_COLUMNS.values()))
    frame["matched_keywords"] = frame["matched_keywords"].map(lambda v: "; ".join(map(str, _json_list(v))))
    frame["matched_categories"] = frame["matched_categories"].map(lambda v: "; ".join(map(str, _json_list(v))))
    frame["evidence_pages"] = frame["evidence_pages"].map(lambda v: ", ".join(map(str, _json_list(v))))
    frame["evidence_snippets"] = frame["evidence"].map(_evidence_text)
    frame["decision_rule"] = frame["classification_details"].map(_decision_rule)
    frame["human_decision"] = frame["review_status"].map(
        lambda s: {"relevant": "relevant", "not_relevant": "not relevant", "uncertain": "uncertain"}.get(s, ""))
    frame["automated_vs_human"] = [_agreement(r) for r in frame.to_dict("records")]
    frame["copy_verification"] = [_copy_verification(r) for r in frame.to_dict("records")]
    frame["copy_hold_reason"] = [copy_hold_reason(r) or "" for r in frame.to_dict("records")]
    frame["modified_time"] = frame["modified_time"].map(
        lambda t: datetime.fromtimestamp(t).isoformat(timespec="seconds") if pd.notna(t) else "")
    frame["review_status"] = frame["review_status"].replace({"pending": "needs review", "not_required": "not required"})
    return frame[list(DOCUMENT_COLUMNS)].rename(columns=DOCUMENT_COLUMNS)


def build_frames(db: Database) -> dict[str, pd.DataFrame]:
    docs = documents_frame(db)
    final, review = DOCUMENT_COLUMNS["final_category"], DOCUMENT_COLUMNS["review_status"]
    errors = docs[docs[final] == PROCESSING_ERROR]
    matched = docs[~docs[final].isin([REVIEW_REQUIRED, PROCESSING_ERROR, "NOT_RELEVANT"])]
    needs_review = docs[docs[review].isin(["needs review", "uncertain"]) & (docs[final] != PROCESSING_ERROR)]
    dup_col = DOCUMENT_COLUMNS["duplicate_status"]
    duplicates = docs[docs[dup_col].isin(["original", "duplicate"])].sort_values(DOCUMENT_COLUMNS["sha256"])
    manifest = pd.DataFrame(db.manifest())
    if manifest.empty:
        manifest = pd.DataFrame(columns=["document_id", "source_path", "destination_path", "category", "sha256",
                                         "copy_status", "verified", "verified_hash", "error", "run_id", "updated_at"])
    manifest = manifest.drop(columns=["id"], errors="ignore")
    return {
        "Summary": summary_frame(db, docs),
        "Category Summary": category_summary_frame(docs),
        "Operational Metrics": operational_frame(db),
        "All Documents": docs,
        "Matched Documents": matched,
        "Review Required": needs_review,
        "Duplicates": duplicates,
        "Processing Errors": errors,
        "Review Feedback": review_feedback_frame(db),
        "Review Audit": review_audit_frame(db),
        "Keyword Summary": keyword_summary_frame(db),
        "Copy Manifest": manifest,
    }


def summary_frame(db: Database, docs: pd.DataFrame) -> pd.DataFrame:
    stats = db.stats()
    rows: list[tuple[str, object]] = [
        ("Report generated", datetime.now().isoformat(timespec="seconds")),
        ("Total PDFs discovered", stats["total"]),
        ("Processed", stats["processed"]),
        ("Remaining", stats["remaining"]),
        ("Needs human review", stats["review_queue"]),
        ("Processing errors", stats["errors"]),
        ("Duplicate documents (extra copies)", stats["duplicates"]),
        ("Scanned / image-only", stats["scanned"]),
        ("Files copied or verified in destination", stats["copied"]),
        ("Copy failures", stats["copy_failed"]),
        ("Note", "Scores are rule-based, not calibrated probabilities. Unmatched documents need review; they are not 'irrelevant'."),
    ]
    for category, count in sorted(stats["categories"].items()):
        rows.append((f"Category: {category}", count))
    return pd.DataFrame(rows, columns=["Metric", "Value"])


def _clean(value):
    if isinstance(value, str):
        value = _ILLEGAL_XML.sub("", value)[:_MAX_CELL]
        if value[:1] in ("=", "+", "@"):  # never let a cell be interpreted as a formula
            value = "'" + value
    return value


def _sanitize(frame: pd.DataFrame) -> pd.DataFrame:
    frame = frame.copy()
    for column in frame.columns:
        if not pd.api.types.is_numeric_dtype(frame[column]):
            frame[column] = frame[column].map(_clean)
    return frame


def write_excel(frames: dict[str, pd.DataFrame], path: Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with pd.ExcelWriter(path, engine="openpyxl") as writer:
        for name in SHEETS:
            frame = _sanitize(frames[name])
            frame.to_excel(writer, sheet_name=name, index=False)
            sheet = writer.sheets[name]
            sheet.freeze_panes = "A2"
            if frame.shape[1]:
                sheet.auto_filter.ref = f"A1:{get_column_letter(frame.shape[1])}{max(frame.shape[0], 1) + 1}"
            header_fill = PatternFill("solid", fgColor="1F4E78")
            for cell in sheet[1]:
                cell.font = Font(bold=True, color="FFFFFF")
                cell.fill = header_fill
                cell.alignment = Alignment(vertical="center", wrap_text=True)
            for idx, column in enumerate(frame.columns, start=1):
                longest = max([len(str(column))] + [len(str(v)) for v in frame[column].head(300)])
                sheet.column_dimensions[get_column_letter(idx)].width = min(max(longest + 2, 10), 60)
    return path


def write_csvs(frames: dict[str, pd.DataFrame], folder: Path) -> list[Path]:
    """UTF-8 CSV files (with BOM so Excel shows Urdu/Unicode correctly)."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    paths = []
    for name in SHEETS:
        target = folder / (name.lower().replace(" ", "_") + ".csv")
        _sanitize(frames[name]).to_csv(target, index=False, encoding="utf-8-sig")
        paths.append(target)
    return paths


def generate_reports(db: Database, report_dir: Path) -> tuple[Path, list[Path]]:
    """Create `<report_dir>/sdpms_report_<timestamp>.xlsx` plus a matching CSV folder."""
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    frames = build_frames(db)
    xlsx = write_excel(frames, Path(report_dir) / f"sdpms_report_{stamp}.xlsx")
    csvs = write_csvs(frames, Path(report_dir) / f"sdpms_report_{stamp}_csv")
    return xlsx, csvs


# ---------------------------------------------------------------------------------------------- new sheets
def category_summary_frame(docs: pd.DataFrame) -> pd.DataFrame:
    """One row per final category: counts only. Automated and human results are shown side by side."""
    columns = ["Category", "Documents", "Share of Processed (%)", "Automated Result", "Changed by Reviewer",
               "Strong", "Weak", "Ambiguous", "Needs Human Review", "Reviewed: Relevant", "Duplicates (extra copies)",
               "Copied and Verified", "Held Back From Copying", "Pages (total)", "Processing Errors"]
    if docs.empty:
        return pd.DataFrame(columns=columns)
    d = DOCUMENT_COLUMNS
    final, auto, strength = d["final_category"], d["primary_category"], d["match_strength"]
    total = max(int(docs[final].notna().sum()), 1)      # documents that have a result (not pending)
    rows = []
    for category in sorted(set(docs[final].dropna())):
        sel = docs[docs[final] == category]
        rows.append({
            "Category": category,
            "Documents": len(sel),
            "Share of Processed (%)": round(100 * len(sel) / total, 1),
            "Automated Result": int((docs[auto] == category).sum()),
            "Changed by Reviewer": int(sel[d["automated_vs_human"]].str.startswith("changed").sum()),
            "Strong": int((sel[strength] == "strong").sum()),
            "Weak": int((sel[strength] == "weak").sum()),
            "Ambiguous": int((sel[strength] == "ambiguous").sum()),
            "Needs Human Review": int(sel[d["review_status"]].isin(["needs review", "uncertain"]).sum()),
            "Reviewed: Relevant": int((sel[d["human_decision"]] == "relevant").sum()),
            "Duplicates (extra copies)": int((sel[d["duplicate_status"]] == "duplicate").sum()),
            "Copied and Verified": int((sel[d["copy_verification"]] == "verified").sum()),
            "Held Back From Copying": int((sel[d["copy_hold_reason"]] != "").sum()),
            "Pages (total)": int(pd.to_numeric(sel[d["page_count"]], errors="coerce").fillna(0).sum()),
            "Processing Errors": int((sel[final] == PROCESSING_ERROR).sum()),
        })
    return pd.DataFrame(rows, columns=columns)


def _parse_utc(value: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None
    except ValueError:
        return None


def operational_frame(db: Database) -> pd.DataFrame:
    """Speed and workload figures taken from job records and per-document timings. Nothing here is a quality claim."""
    rows: list[tuple[str, object, str]] = []
    stats = db.stats()
    done = stats["processed"]
    jobs = db.query("SELECT kind, status, processed, failed, started_at, finished_at FROM jobs "
                    "WHERE status != 'running' ORDER BY id")
    analysis = [j for j in jobs if j["kind"] == "analysis" and j["processed"]]
    seconds = docs_timed = 0
    for job in analysis:
        start, end = _parse_utc(job["started_at"]), _parse_utc(job["finished_at"])
        if start and end and (end - start).total_seconds() >= 1:
            seconds += (end - start).total_seconds()
            docs_timed += job["processed"]
    rows.append(("Analysis jobs finished", len(analysis), "stopped and failed jobs are included"))
    rows.append(("Documents per minute (analysis jobs)", round(docs_timed * 60 / seconds, 1) if seconds else "not enough data",
                 "documents / wall-clock time of finished analysis jobs lasting at least one second"))
    times = [r["processing_ms"] for r in db.query(
        "SELECT processing_ms FROM documents WHERE processing_ms IS NOT NULL AND processing_status != 'missing'")]
    rows.append(("Documents with a recorded processing time", len(times), ""))
    if times:
        rows.append(("Average processing time per document (ms)", round(statistics.mean(times), 1), ""))
        rows.append(("Median processing time per document (ms)", round(statistics.median(times), 1), ""))
        rows.append(("Slowest document (ms)", max(times), "scanned or very large files take longest"))
    rows.append(("Documents processed (done or failed)", done, ""))
    rows.append(("Failure rate (%)", round(100 * stats["errors"] / done, 1) if done else "no data",
                 "processing errors / processed documents"))
    rows.append(("Documents requiring human review", stats["review_queue"], "pending or uncertain"))
    rows.append(("Requiring review (% of processed)", round(100 * stats["review_queue"] / done, 1) if done else "no data", ""))
    ocr = db.query("SELECT COUNT(*) AS n, AVG(ocr_duration_ms) AS avg_ms, "
                   "SUM(CASE WHEN ocr_status = 'failed' THEN 1 ELSE 0 END) AS failed FROM documents "
                   "WHERE ocr_attempted_at IS NOT NULL")[0]
    rows.append(("Documents OCR was attempted on", ocr["n"], "OCR is off unless someone starts it"))
    rows.append(("OCR failures", ocr["failed"] or 0, ""))
    if ocr["n"] and ocr["avg_ms"] is not None:
        rows.append(("Average OCR time per document (ms)", round(ocr["avg_ms"], 1), ""))
    rows.append(("Image-only documents without OCR text", stats["no_text"], "empty or scanned extraction"))
    for strength in db.query("SELECT COALESCE(match_strength, 'unknown') AS s, COUNT(*) AS n FROM documents "
                             "WHERE processing_status = 'done' GROUP BY s ORDER BY s"):
        rows.append((f"Match strength: {strength['s']}", strength["n"], ""))
    for category, count in sorted(stats["categories"].items()):
        rows.append((f"Category distribution: {category}", count,
                     f"{round(100 * count / done, 1)}% of processed" if done else ""))
    rows.append(("Duplicate documents (extra copies)", stats["duplicates"], ""))
    rows.append(("Copy failures", stats["copy_failed"], ""))
    return pd.DataFrame(rows, columns=["Metric", "Value", "Note"])


def review_feedback_frame(db: Database) -> pd.DataFrame:
    """How often the rules and the reviewers agree - on the reviewed sample only. Deliberately not called accuracy."""
    q = quality_summary(db)
    columns = ["Category", "Assigned by Rules (reviewed)", "Confirmed", "Rejected", "Share Confirmed",
               "Reviewers Put Here", "Of Which Rules Sent to Review", "Of Which Rules Chose Another",
               "Share Found by Rules", "Reviewed Documents in Sample", "Caveat"]
    rows = [{
        "Category": b["category"], "Assigned by Rules (reviewed)": b["assigned by rules (reviewed)"],
        "Confirmed": b["confirmed"], "Rejected": b["rejected"], "Share Confirmed": b["share confirmed"],
        "Reviewers Put Here": b["reviewers put here"],
        "Of Which Rules Sent to Review": b["of which rules had sent to review"],
        "Of Which Rules Chose Another": b["of which rules chose another category"],
        "Share Found by Rules": b["share found by rules"], "Reviewed Documents in Sample": q["reviewed"],
        "Caveat": CAVEAT,
    } for b in q["by_category"]]
    if not rows:
        rows = [{"Category": "(no reviewed documents yet)", "Reviewed Documents in Sample": q["reviewed"], "Caveat": CAVEAT}]
    return pd.DataFrame(rows, columns=columns)


def review_audit_frame(db: Database) -> pd.DataFrame:
    """Every review event, including corrected and undone ones. Automated results stay in their own columns."""
    rows = db.query(
        "SELECT r.id AS event_id, r.created_at, d.file_name, d.relative_path, r.reviewer, r.action, r.decision, "
        "r.chosen_category, r.previous_status, r.previous_category, r.new_category, r.automated_category, "
        "r.automated_strength, r.config_hash, r.notes, r.voided_at, r.voided_by, r.void_reason, r.corrects_review_id "
        "FROM reviews r JOIN documents d ON d.id = r.document_id ORDER BY r.id")
    names = {"event_id": "Event", "created_at": "Time (UTC)", "file_name": "File Name", "relative_path": "Relative Path",
             "reviewer": "Reviewer", "action": "Action", "decision": "Decision", "chosen_category": "Chosen Category",
             "previous_status": "Previous Status", "previous_category": "Previous Category",
             "new_category": "New Category", "automated_category": "Automated Category",
             "automated_strength": "Automated Strength", "config_hash": "Rules Version", "notes": "Notes",
             "voided_at": "Superseded At", "voided_by": "Superseded By", "void_reason": "Superseded Reason",
             "corrects_review_id": "Corrects Event"}
    if not rows:
        return pd.DataFrame(columns=list(names.values()))
    return pd.DataFrame(rows)[list(names)].rename(columns=names)


def keyword_summary_frame(db: Database) -> pd.DataFrame:
    """In how many documents each keyword was found. Counts only; no text."""
    counts: dict[str, int] = {}
    in_primary: dict[tuple[str, str], int] = {}
    for row in db.query("SELECT primary_category, matched_keywords FROM documents "
                        "WHERE processing_status = 'done' AND matched_keywords IS NOT NULL AND matched_keywords != '[]'"):
        for keyword in {str(k) for k in _json_list(row["matched_keywords"])}:
            counts[keyword] = counts.get(keyword, 0) + 1
            key = (keyword, row["primary_category"] or "")
            in_primary[key] = in_primary.get(key, 0) + 1
    out = []
    for keyword, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])):
        top = max(((c, v) for (k, c), v in in_primary.items() if k == keyword), key=lambda cv: cv[1])
        out.append({"Keyword": keyword, "Documents With It": n, "Most Common Final Automated Category": top[0],
                    "Documents in That Category": top[1]})
    return pd.DataFrame(out, columns=["Keyword", "Documents With It", "Most Common Final Automated Category",
                                      "Documents in That Category"])
