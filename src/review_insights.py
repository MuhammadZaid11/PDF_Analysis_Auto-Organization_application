"""What the reviewed documents say about the rules.

Everything here is based ONLY on documents a person has decided. It measures how often the rules agree with
those people on that sample. It is not accuracy: reviewers mostly see documents the rules were unsure about, so
the sample is biased, and it says nothing about documents nobody reviewed. Counts are always shown with it.

Suggestions are candidates for a person to consider. Nothing here changes a rule; adding a suggestion to the
draft (and saving the draft) is a separate, explicit step in Keyword Management.
"""
from __future__ import annotations

import difflib
import json
import logging
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import pymupdf

from .config import AnalysisConfig
from .database import Database
from .pdf_preview import UnsafePathError, resolve_document_path
from .review_service import SYSTEM_CATEGORIES

logger = logging.getLogger("pdf_analyzer.insights")

CAVEAT = ("Agreement is measured only on documents a person has decided. Reviewers mostly see the documents the "
          "rules were unsure about, so this sample is not representative and the figures are not the accuracy of "
          "the rules on all documents.")
NOT_RELEVANT = "NOT_RELEVANT"


def human_label(row: dict) -> str:
    return row["reviewed_category"] if row["review_status"] == "relevant" and row["reviewed_category"] else NOT_RELEVANT


def reviewed_rows(db: Database) -> list[dict]:
    """Documents with an active relevant / not_relevant decision (uncertain ones are not counted as decided)."""
    rows = db.query(
        "SELECT d.id, d.file_name, d.relative_path, d.primary_category, d.match_strength, d.review_status, "
        "d.reviewed_category, d.config_hash, "
        "(SELECT r.reviewer FROM reviews r WHERE r.document_id = d.id AND r.voided_at IS NULL "
        " AND COALESCE(r.action, '') != 'undo' ORDER BY r.id DESC LIMIT 1) AS reviewer "
        "FROM documents d WHERE d.review_status IN ('relevant', 'not_relevant') AND d.processing_status != 'missing' "
        "ORDER BY d.id")
    for r in rows:
        r["human"] = human_label(r)
        r["auto"] = r["primary_category"] or "REVIEW_REQUIRED"
    return rows


def quality_summary(db: Database) -> dict:
    """Agreement between the rules and the reviewers, per category, on the reviewed sample only."""
    rows = reviewed_rows(db)
    uncertain = db.query("SELECT COUNT(*) AS n FROM documents WHERE review_status = 'uncertain'")[0]["n"]
    assigned = [r for r in rows if r["auto"] not in SYSTEM_CATEGORIES]
    agree = sum(1 for r in assigned if r["auto"] == r["human"])
    categories = sorted({r["auto"] for r in assigned} | {r["human"] for r in rows if r["human"] != NOT_RELEVANT})
    table = []
    for cat in categories:
        tp = sum(1 for r in rows if r["auto"] == cat and r["human"] == cat)
        fp = sum(1 for r in rows if r["auto"] == cat and r["human"] != cat)
        fn_unresolved = sum(1 for r in rows if r["human"] == cat and r["auto"] in SYSTEM_CATEGORIES)
        fn_other = sum(1 for r in rows if r["human"] == cat and r["auto"] not in SYSTEM_CATEGORIES and r["auto"] != cat)
        given = tp + fp
        found = tp + fn_unresolved + fn_other
        table.append({
            "category": cat, "assigned by rules (reviewed)": given, "confirmed": tp, "rejected": fp,
            "share confirmed": round(tp / given, 3) if given else None,
            "reviewers put here": found, "of which rules had sent to review": fn_unresolved,
            "of which rules chose another category": fn_other,
            "share found by rules": round(tp / found, 3) if found else None,
        })
    return {
        "reviewed": len(rows), "uncertain": uncertain, "assigned_by_rules": len(assigned), "agreed": agree,
        "agreement_share": round(agree / len(assigned), 3) if assigned else None,
        "resolved_from_review_required": sum(1 for r in rows if r["auto"] in SYSTEM_CATEGORIES),
        "by_category": table, "caveat": CAVEAT,
    }


def error_examples(db: Database, kind: str, category: str | None = None, limit: int = 300) -> list[dict]:
    """kind='false_positive': the rules assigned a category the reviewer did not confirm.
    kind='false_negative': the reviewer chose a category the rules did not assign."""
    out: list[dict] = []
    for r in reviewed_rows(db):
        auto, human = r["auto"], r["human"]
        if kind == "false_positive":
            if auto in SYSTEM_CATEGORIES or auto == human or (category and auto != category):
                continue
            problem = "reviewer: not relevant" if human == NOT_RELEVANT else f"reviewer chose {human}"
            focus = auto
        elif kind == "false_negative":
            if human == NOT_RELEVANT or auto == human or (category and human != category):
                continue
            problem = "rules had sent it to review" if auto in SYSTEM_CATEGORIES else f"rules chose {auto}"
            focus = human
        else:
            raise ValueError("kind must be false_positive or false_negative")
        out.append({"id": r["id"], "file": r["file_name"], "category": focus, "rules said": auto, "reviewer said": human,
                    "strength": r["match_strength"], "what happened": problem, "reviewer": r["reviewer"],
                    "rules version": r["config_hash"]})
        if len(out) >= limit:
            break
    return out


def keyword_stats(db: Database, min_documents: int = 1) -> list[dict]:
    """For each keyword: in how many reviewed documents it was found, and how many of those the reviewer confirmed."""
    counts: dict[tuple[str, str], list[int]] = {}
    ids = {r["id"]: r for r in reviewed_rows(db) if r["auto"] not in SYSTEM_CATEGORIES}
    for doc_id, row in ids.items():
        raw = db.query("SELECT classification_details AS d FROM documents WHERE id = ?", (doc_id,))[0]["d"]
        try:
            cats = (json.loads(raw) or {}).get("categories", {})
        except (TypeError, ValueError):
            continue
        for keyword in (cats.get(row["auto"], {}).get("keywords") or {}):
            entry = counts.setdefault((row["auto"], keyword), [0, 0])
            entry[0] += 1
            entry[1] += 1 if row["auto"] == row["human"] else 0
    table = []
    for (cat, keyword), (n, ok) in counts.items():
        if n < min_documents:
            continue
        share = ok / n
        table.append({"category": cat, "keyword": keyword, "reviewed documents with it": n, "confirmed": ok,
                      "rejected": n - ok, "share confirmed": round(share, 3),
                      "look at": "often in rejected documents" if n >= 3 and share <= 0.5 else ""})
    return sorted(table, key=lambda r: (-r["rejected"], r["category"], r["keyword"]))


# ------------------------------------------------------------------ candidate terms (reads reviewed PDFs on demand)
_STOP = frozenset("""a about above after again all also an and any are as at be been before being below between both but by
can could did do does doing down during each few for from further had has have having he her here hers him his how i if in
into is it its just me more most my no nor not now of off on once only or other our out over own same she should so some such
than that the their them then there these they this those through to too under until up very was we were what when where which
while who whom why will with would you your per via shall may must upon hereby thereof herein within without""".split())
_SEQUENCE = re.compile(r"[^\W\d_]{2,}(?:[ \t\-][^\W\d_]{2,})*", re.UNICODE)


@dataclass
class TermSuggestion:
    term: str
    category: str
    in_target: int
    target_total: int
    in_other: int
    other_total: int
    kind: str                       # "keyword" or "variant"
    similar_to: str | None = None

    @property
    def description(self) -> str:
        base = f"in {self.in_target} of {self.target_total} documents reviewers put in {self.category}"
        other = f"; in {self.in_other} of {self.other_total} other reviewed documents" if self.other_total else ""
        return base + other


@dataclass
class SuggestionResult:
    suggestions: list[TermSuggestion] = field(default_factory=list)
    target_read: int = 0
    other_read: int = 0
    unreadable: int = 0
    notes: list[str] = field(default_factory=list)


def _ngrams(text: str, longest: int = 3) -> set[str]:
    found: set[str] = set()
    for match in _SEQUENCE.finditer(text.lower()):
        words = re.split(r"[ \t\-]", match.group(0))
        for n in range(1, longest + 1):
            for i in range(len(words) - n + 1):
                gram = words[i:i + n]
                if gram[0] in _STOP or gram[-1] in _STOP:
                    continue
                if n == 1 and len(gram[0]) < 4:
                    continue
                found.add(" ".join(gram))
    return found


def _document_terms(path: Path, max_pages: int) -> set[str]:
    doc = pymupdf.open(str(path))
    try:
        if doc.needs_pass:
            raise ValueError("locked")
        terms: set[str] = set()
        for index in range(min(doc.page_count, max_pages)):
            terms |= _ngrams(doc[index].get_text("text") or "")
        return terms
    finally:
        doc.close()


def _known_forms(config: AnalysisConfig) -> dict[str, str]:
    """folded form -> the keyword it belongs to (all categories, including negative keywords)."""
    known: dict[str, str] = {}
    for cat in config.categories.values():
        for rule in (*cat.keywords, *cat.negative_keywords):
            for form in rule.forms:
                known[" ".join(form.lower().split())] = rule.term
    return known


def suggest_terms(db: Database, config: AnalysisConfig, source_dir: Path | str, category: str, *,
                  max_target: int = 40, max_other: int = 40, max_pages: int = 30, min_documents: int = 2, top: int = 40,
                  progress: Callable[[int, int], None] | None = None) -> SuggestionResult:
    """Words and phrases that appear in documents reviewers put in `category` that the rules did not assign,
    ranked by how much more often they appear there than in the other reviewed documents.

    Reads the PDFs of the reviewed documents (read-only, page by page); nothing is stored or logged.
    """
    result = SuggestionResult()
    rows = reviewed_rows(db)
    target = [r for r in rows if r["human"] == category and r["auto"] != category][:max_target]
    other = [r for r in rows if r["human"] != category][:max_other]
    if len(target) < min_documents:
        result.notes.append(f"Only {len(target)} reviewed document(s) were put in {category} by a person but not by the "
                            f"rules. At least {min_documents} are needed before suggesting terms.")
        return result
    target_df: Counter[str] = Counter()
    other_df: Counter[str] = Counter()
    total = len(target) + len(other)
    done = 0
    for group, counter, label in ((target, target_df, "target"), (other, other_df, "other")):
        for row in group:
            done += 1
            try:
                path = resolve_document_path(db, row["id"], source_dir)
                counter.update(_document_terms(path, max_pages))
            except (UnsafePathError, ValueError, RuntimeError, OSError) as exc:
                result.unreadable += 1
                logger.warning("Suggestion scan skipped a document: %s", type(exc).__name__)
                continue
            except Exception as exc:  # noqa: BLE001
                result.unreadable += 1
                logger.warning("Suggestion scan skipped a document: %s", type(exc).__name__)
                continue
            if label == "target":
                result.target_read += 1
            else:
                result.other_read += 1
            if progress:
                progress(done, total)
    if result.target_read < min_documents:
        result.notes.append("Too few of the reviewed PDFs could be read (moved, locked or unreadable).")
        return result

    known = _known_forms(config)
    own_terms = [" ".join(r.term.lower().split()) for r in config.categories[category].keywords] \
        if category in config.categories else []
    candidates: list[TermSuggestion] = []
    for term, n_target in target_df.items():
        if n_target < min_documents or term in known:
            continue
        if any(f in term for f in known if len(f) >= 4):
            continue                      # the rules already match this text through a longer or equal form
        n_other = other_df.get(term, 0)
        share_t = n_target / result.target_read
        share_o = n_other / result.other_read if result.other_read else 0.0
        if share_t <= share_o:
            continue
        similar = difflib.get_close_matches(term, own_terms, n=1, cutoff=0.82) if len(term) >= 5 else []
        candidates.append(TermSuggestion(term, category, n_target, result.target_read, n_other, result.other_read,
                                         "variant" if similar else "keyword", similar[0] if similar else None))
    candidates.sort(key=lambda s: (-(s.in_target / s.target_total - (s.in_other / s.other_total if s.other_total else 0)),
                                   -s.in_target, -len(s.term), s.term))
    kept: list[TermSuggestion] = []
    for cand in candidates:
        # drop a shorter phrase that is part of a longer kept phrase seen in exactly the same documents
        if any(cand.term in k.term and (k.in_target, k.in_other) == (cand.in_target, cand.in_other) for k in kept):
            continue
        kept.append(cand)
        if len(kept) >= top:
            break
    result.suggestions = kept
    if not kept:
        result.notes.append("No term appeared in enough of those documents (and more often than in the others).")
    return result
