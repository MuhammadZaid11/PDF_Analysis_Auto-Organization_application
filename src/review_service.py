"""Rules for recording human review decisions.

* Reviewers are *identified* by name. If an authorized-reviewers list is configured only those names are
  accepted (matching ignores case and returns the listed spelling). This is an allowlist for accountability
  in the audit trail; it is not a login and cannot stop someone who can open the dashboard from typing a
  listed name.
* The automated result is never modified: decisions are appended to the audit trail (`reviews`) and the
  document's *review state* is derived from them. Re-reviewing a document records a correction that keeps the
  earlier decision visible in the history.
"""
from __future__ import annotations

from .config import REVIEW_REQUIRED
from .database import Database

SYSTEM_CATEGORIES = frozenset({REVIEW_REQUIRED, "PROCESSING_ERROR", "NOT_RELEVANT"})
CHOICES = ("approve", "relevant", "not_relevant", "uncertain")
CHOICE_LABELS = {
    "approve": "Approve the automated category",
    "relevant": "Relevant - choose the category",
    "not_relevant": "Not relevant to any category",
    "uncertain": "Uncertain - keep in the queue",
}
MAX_NOTES = 2000


class ReviewNotAllowed(PermissionError):
    """The reviewer is missing or not on the authorized list. The message is safe to show."""


def check_reviewer(name: str, allowed: list[str]) -> str:
    cleaned = " ".join((name or "").split())[:60]
    if not cleaned:
        raise ReviewNotAllowed("Enter your name first: every decision is recorded with the reviewer's name.")
    if allowed:
        for candidate in allowed:
            if candidate.casefold() == cleaned.casefold():
                return candidate
        raise ReviewNotAllowed(f"“{cleaned}” is not on the authorized reviewers list (Application Settings).")
    return cleaned


def submit_decision(db: Database, *, doc_id: int, reviewer: str, allowed: list[str], choice: str,
                    category: str | None, valid_categories: list[str], notes: str = "") -> int:
    """Record one decision (or a correction of the active one). Returns the review id."""
    name = check_reviewer(reviewer, allowed)
    if choice not in CHOICES:
        raise ValueError("Unknown decision.")
    doc = db.get_document(doc_id)
    if doc is None:
        raise ValueError("Unknown document.")
    notes = (notes or "").strip()[:MAX_NOTES]
    active = db.active_review(doc_id)
    corrects = active["id"] if active else None
    if choice == "approve":
        automated = doc["primary_category"]
        if not automated or automated in SYSTEM_CATEGORIES or automated not in valid_categories:
            raise ValueError("There is no automated category to approve; choose a category instead.")
        return db.add_review(doc_id, name, "relevant", automated, notes, action="approve", corrects_review_id=corrects)
    if choice == "relevant":
        if not category or category not in valid_categories:
            raise ValueError("Choose one of the configured categories.")
        return db.add_review(doc_id, name, "relevant", category, notes,
                             action="correction" if active else "decision", corrects_review_id=corrects)
    return db.add_review(doc_id, name, choice, None, notes,
                         action="correction" if active else "decision", corrects_review_id=corrects)


def list_events(db: Database, *, reviewer: str = "", actions: list[str] | None = None, include_voided: bool = True,
                limit: int = 50, offset: int = 0) -> tuple[list[dict], int]:
    """Review audit events (newest first) with the document name, plus the total count. Parameterised SQL only."""
    where, params = ["1 = 1"], []
    if reviewer:
        where.append("r.reviewer = ?")
        params.append(reviewer)
    if actions:
        where.append(f"COALESCE(r.action, 'decision') IN ({','.join('?' * len(actions))})")
        params += list(actions)
    if not include_voided:
        where.append("r.voided_at IS NULL")
    cond = " AND ".join(where)
    total = db.query(f"SELECT COUNT(*) AS n FROM reviews r WHERE {cond}", params)[0]["n"]
    rows = db.query(
        "SELECT r.id, r.created_at, r.document_id, d.file_name, r.reviewer, COALESCE(r.action, 'decision') AS action, "
        "r.decision, r.chosen_category, r.previous_category, r.new_category, r.automated_category, "
        "r.automated_strength, r.config_hash, r.notes, r.voided_at, r.voided_by, r.void_reason "
        f"FROM reviews r JOIN documents d ON d.id = r.document_id WHERE {cond} ORDER BY r.id DESC LIMIT ? OFFSET ?",
        [*params, int(limit), int(offset)])
    return rows, total


def undo_decision(db: Database, *, review_id: int, reviewer: str, allowed: list[str], reason: str = "") -> None:
    name = check_reviewer(reviewer, allowed)
    db.undo_review(review_id, name, (reason or "").strip()[:MAX_NOTES])
