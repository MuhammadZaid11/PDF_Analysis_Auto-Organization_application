"""Document search for the Explorer: filtered, sorted, paginated, with page numbers and snippets.

Text search scopes
------------------
``pages``     Whole-word search over stored page text (SQLite FTS5; a case-insensitive substring scan is used
              if this SQLite build has no FTS5). Only available for documents whose text was stored, which is
              opt-in (Application Settings -> "Store page text for search").
``evidence``  Substring search over the matched keywords and evidence snippets saved by the classifier.
              Always available; it only covers text the classifier chose to show.
``live``      A bounded, on-demand scan of the PDFs themselves (read-only), for small filtered sets.

Only one page of results is ever materialised; all filtering, sorting and paging happens in SQLite.
User input is never interpolated into SQL: values are bound parameters and sort keys come from a whitelist.
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Callable

from .database import EFFECTIVE_CATEGORY_SQL, Database
from .pdf_preview import UnsafePathError, resolve_document_path

logger = logging.getLogger("pdf_analyzer.search")

SCOPE_PAGES, SCOPE_EVIDENCE = "pages", "evidence"
HIT_CAP = 50_000          # maximum (document, page) hits considered for one search
SNIPPETS_PER_DOC = 3
HIT_PAGES_LISTED = 40
MARK_OPEN, MARK_CLOSE = "[[", "]]"
MAX_TOKENS = 12
PAGE_SIZES = (25, 50, 100)

SORT_KEYS = {
    "relevance": "hit_pages DESC, d.file_name COLLATE NOCASE",
    "file_name": "d.file_name COLLATE NOCASE",
    "path": "d.relative_path COLLATE NOCASE",
    "department": "d.department COLLATE NOCASE",
    "category": "final_category",
    "match_strength": "d.match_strength",
    "score": "d.classification_score",
    "review_status": "d.review_status",
    "processing_status": "d.processing_status",
    "pages": "d.page_count",
    "modified": "d.modified_time",
    "pdf_created": "d.pdf_created",
    "processed": "d.processed_at",
}
FILTERABLE = {
    "department": "d.department",
    "processing_status": "d.processing_status",
    "review_status": "d.review_status",
    "extraction_status": "d.extraction_status",
    "ocr_status": "d.ocr_status",
    "duplicate_status": "d.duplicate_status",
    "match_strength": "d.match_strength",
    "final_category": f"({EFFECTIVE_CATEGORY_SQL})",
}

_WORD = re.compile(r"[^\W_]+", re.UNICODE)


def fold(text: str | None) -> str:
    """Case-fold and collapse whitespace; registered in SQLite so substring tests are Unicode aware."""
    return " ".join((text or "").lower().split())


@dataclass
class SearchQuery:
    name_text: str = ""                       # filename / path / PDF title words (all must appear)
    text: str = ""                            # content search
    text_scope: str = SCOPE_EVIDENCE
    exact_phrase: bool = False
    categories: list[str] = field(default_factory=list)       # final (effective) category
    strengths: list[str] = field(default_factory=list)
    departments: list[str] = field(default_factory=list)
    processing_status: str | None = None
    review_status: str | None = None
    review_statuses: list[str] = field(default_factory=list)  # any of these (used by the review queue)
    extraction_status: str | None = None
    extraction_statuses: list[str] = field(default_factory=list)  # any of these
    ocr_status: str | None = None
    ocr_statuses: list[str] = field(default_factory=list)         # any of these
    duplicate_status: str | None = None
    modified_from: date | None = None
    modified_to: date | None = None
    created_from: date | None = None          # PDF creation date (only for PDFs that have one)
    created_to: date | None = None
    sort_by: str = "relevance"
    descending: bool = False
    page: int = 1
    page_size: int = 50

    @property
    def has_text(self) -> bool:
        return bool(_WORD.search(self.text or ""))


@dataclass
class SearchPage:
    rows: list[dict]
    total: int
    page: int
    page_size: int
    text_mode: str | None = None              # scope used, None when there was no text query
    notes: list[str] = field(default_factory=list)

    @property
    def pages(self) -> int:
        return max(1, -(-self.total // self.page_size))

    @property
    def first(self) -> int:
        return 0 if not self.total else (self.page - 1) * self.page_size + 1

    @property
    def last(self) -> int:
        return min(self.total, self.page * self.page_size)


# ---------------------------------------------------------------------------------------------- helpers
def fts_expression(text: str, exact: bool) -> str | None:
    """A safe FTS5 MATCH expression built only from the letters/digits of the user's input."""
    words = _WORD.findall(text or "")[:MAX_TOKENS]
    if not words:
        return None
    if exact:
        return '"' + " ".join(words) + '"'
    return " AND ".join(f'"{w}"' for w in words)


def _needles(text: str, exact: bool) -> list[str]:
    folded = fold(text)
    if not folded:
        return []
    return [folded] if exact else folded.split()[:MAX_TOKENS]


def _matches(haystack: str, needles: list[str]) -> bool:
    h = fold(haystack)
    return bool(needles) and all(n in h for n in needles)


def make_snippet(text: str, text_query: str, exact: bool, width: int = 180) -> str:
    """A short single-line excerpt around the first hit with the hit wrapped in [[ ]] markers."""
    flat = " ".join((text or "").split())
    parts = [re.escape(p) for p in ([" ".join(text_query.split())] if exact else _needles(text_query, False)) if p]
    if not parts or not flat:
        return flat[:width]
    m = re.search("|".join(sorted(parts, key=len, reverse=True)), flat, re.IGNORECASE | re.UNICODE)
    if not m:
        return flat[:width]
    start = max(0, m.start() - width // 2)
    end = min(len(flat), m.end() + width // 2)
    excerpt = flat[start:end]
    hit_start, hit_end = m.start() - start, m.end() - start
    excerpt = excerpt[:hit_start] + MARK_OPEN + excerpt[hit_start:hit_end] + MARK_CLOSE + excerpt[hit_end:]
    return ("… " if start else "") + excerpt + (" …" if end < len(flat) else "")


def _day_start(d: date) -> float:
    return datetime.combine(d, time.min).timestamp()


def _filters(q: SearchQuery) -> tuple[list[str], list]:
    where: list[str] = []
    params: list = []
    if not q.processing_status:
        where.append("d.processing_status != 'missing'")
    for key, values in (("final_category", q.categories), ("match_strength", q.strengths), ("department", q.departments)):
        if values:
            where.append(f"{FILTERABLE[key]} IN ({','.join('?' * len(values))})")
            params += list(values)
    if q.review_statuses:
        where.append(f"d.review_status IN ({','.join('?' * len(q.review_statuses))})")
        params += list(q.review_statuses)
    for key, values in (("extraction_status", q.extraction_statuses), ("ocr_status", q.ocr_statuses)):
        if values:
            where.append(f"{FILTERABLE[key]} IN ({','.join('?' * len(values))})")
            params += list(values)
    for key in ("processing_status", "review_status", "extraction_status", "ocr_status", "duplicate_status"):
        value = getattr(q, key)
        if value:
            where.append(f"{FILTERABLE[key]} = ?")
            params.append(value)
    for needle in _needles(q.name_text, False):
        where.append("instr(fold(d.file_name || ' ' || d.relative_path || ' ' || coalesce(d.pdf_title, '')), ?) > 0")
        params.append(needle)
    if q.modified_from:
        where.append("d.modified_time >= ?")
        params.append(_day_start(q.modified_from))
    if q.modified_to:
        where.append("d.modified_time < ?")
        params.append(_day_start(q.modified_to + timedelta(days=1)))
    if q.created_from:
        where.append("d.pdf_created >= ?")
        params.append(q.created_from.isoformat())
    if q.created_to:
        where.append("d.pdf_created <= ?")
        params.append(q.created_to.isoformat())
    return where, params


def _connect_functions(conn: sqlite3.Connection) -> None:
    conn.create_function("fold", 1, fold, deterministic=True)


_ROW_COLUMNS = (
    "d.id, d.file_name, d.relative_path, d.department, d.page_count, d.file_size, d.modified_time, d.pdf_created, "
    "d.pdf_title, d.processing_status, d.extraction_status, d.ocr_status, d.match_strength, d.primary_category, "
    "d.classification_score, d.review_status, d.reviewed_category, d.duplicate_status, d.copy_status, "
    "d.processed_at, d.config_hash, d.text_indexed"
)


def distinct_values(db: Database, key: str) -> list[str]:
    """Values present in the database for one filterable field (used to fill the filter drop-downs)."""
    if key not in FILTERABLE:
        raise ValueError(f"Not a filterable field: {key}")
    expr = FILTERABLE[key]
    rows = db.query(f"SELECT DISTINCT {expr} AS v FROM documents d WHERE d.processing_status != 'missing' "
                    f"AND {expr} IS NOT NULL ORDER BY 1")
    return [r["v"] for r in rows]


# ---------------------------------------------------------------------------------------------- hits
def _load_hits(conn: sqlite3.Connection, q: SearchQuery, where: list[str], params: list,
               live_hits: dict[int, list[tuple[int, str]]] | None, notes: list[str], fts: bool) -> str | None:
    """Fill temp.hits(doc_id, page_no) for the text query and return the mode that was used."""
    conn.execute("DROP TABLE IF EXISTS temp.hits")
    conn.execute("CREATE TEMP TABLE hits (doc_id INTEGER NOT NULL, page_no INTEGER NOT NULL)")
    wsql = (" AND " + " AND ".join(where)) if where else ""
    if live_hits is not None:
        conn.executemany("INSERT INTO hits VALUES (?, ?)",
                         [(d, p) for d, entries in live_hits.items() for p, _ in entries])
        return "live"
    needles = _needles(q.text, q.exact_phrase)
    if q.text_scope == SCOPE_PAGES:
        if fts:
            expr = fts_expression(q.text, q.exact_phrase)
            conn.execute(
                "INSERT INTO hits SELECT p.document_id, p.page_no FROM page_fts "
                "JOIN page_text p ON p.rowid = page_fts.rowid JOIN documents d ON d.id = p.document_id "
                f"WHERE page_fts MATCH ?{wsql} LIMIT {HIT_CAP}", [expr, *params])
        else:
            cond = " AND ".join("instr(fold(p.text), ?) > 0" for _ in needles)
            conn.execute(
                "INSERT INTO hits SELECT p.document_id, p.page_no FROM page_text p "
                f"JOIN documents d ON d.id = p.document_id WHERE {cond}{wsql} LIMIT {HIT_CAP}", [*needles, *params])
        mode = "pages"
    else:
        cond = " AND ".join(
            "instr(fold(coalesce(json_extract(e.value, '$.snippet'), '') || ' ' || "
            "coalesce(json_extract(e.value, '$.keyword'), '')), ?) > 0" for _ in needles)
        conn.execute(
            "INSERT INTO hits SELECT d.id, coalesce(json_extract(e.value, '$.page'), 0) "
            "FROM documents d, json_each(d.evidence) e "
            f"WHERE d.evidence IS NOT NULL AND json_valid(d.evidence) AND {cond}{wsql} LIMIT {HIT_CAP}",
            [*needles, *params])
        mode = "evidence"
    if conn.execute("SELECT COUNT(*) FROM hits").fetchone()[0] >= HIT_CAP:
        notes.append(f"Only the first {HIT_CAP:,} matching pages were considered. Narrow the search or add filters.")
    return mode


def _hit_details(conn: sqlite3.Connection, q: SearchQuery, mode: str, doc_ids: list[int], fts: bool,
                 live_hits: dict[int, list[tuple[int, str]]] | None) -> dict[int, dict]:
    """Page numbers and a few snippets for the documents on the current page of results only."""
    out: dict[int, dict] = {i: {"pages": [], "snippets": []} for i in doc_ids}
    if not doc_ids:
        return out
    marks = ",".join("?" * len(doc_ids))
    for r in conn.execute(f"SELECT doc_id, page_no FROM hits WHERE doc_id IN ({marks}) GROUP BY doc_id, page_no "
                          "ORDER BY doc_id, page_no", doc_ids):
        if len(out[r["doc_id"]]["pages"]) < HIT_PAGES_LISTED:
            out[r["doc_id"]]["pages"].append(r["page_no"])
    if mode == "live" and live_hits is not None:
        for d in doc_ids:
            out[d]["snippets"] = [{"page": p, "snippet": s} for p, s in live_hits.get(d, [])[:SNIPPETS_PER_DOC]]
    elif mode == "pages":
        wanted = [(d, p) for d in doc_ids for p in out[d]["pages"][:SNIPPETS_PER_DOC]]
        wanted_set = set(wanted)
        if fts:
            expr = fts_expression(q.text, q.exact_phrase)
            rows = conn.execute(
                "SELECT p.document_id AS d, p.page_no AS pg, "
                f"snippet(page_fts, 0, '{MARK_OPEN}', '{MARK_CLOSE}', ' … ', 28) AS s FROM page_fts "
                f"JOIN page_text p ON p.rowid = page_fts.rowid WHERE page_fts MATCH ? AND p.document_id IN ({marks}) "
                "ORDER BY p.document_id, p.page_no", [expr, *doc_ids])
            for r in rows:
                if (r["d"], r["pg"]) in wanted_set and len(out[r["d"]]["snippets"]) < SNIPPETS_PER_DOC:
                    out[r["d"]]["snippets"].append({"page": r["pg"], "snippet": r["s"]})
        else:
            for d, p in wanted:
                row = conn.execute("SELECT text FROM page_text WHERE document_id = ? AND page_no = ?", (d, p)).fetchone()
                if row:
                    out[d]["snippets"].append({"page": p, "snippet": make_snippet(row["text"], q.text, q.exact_phrase)})
    elif mode == "evidence":
        needles = _needles(q.text, q.exact_phrase)
        for row in conn.execute(f"SELECT id, evidence FROM documents WHERE id IN ({marks})", doc_ids):
            try:
                items = json.loads(row["evidence"] or "[]")
            except json.JSONDecodeError:
                continue
            for item in items:
                if _matches(f"{item.get('snippet', '')} {item.get('keyword', '')}", needles) and \
                        len(out[row["id"]]["snippets"]) < SNIPPETS_PER_DOC:
                    out[row["id"]]["snippets"].append(
                        {"page": item.get("page"),
                         "snippet": make_snippet(item.get("snippet", ""), q.text, q.exact_phrase)})
    return out


# ---------------------------------------------------------------------------------------------- search
def search_documents(db: Database, q: SearchQuery, *, live_hits: dict[int, list[tuple[int, str]]] | None = None) -> SearchPage:
    """Run a search and return exactly one page of results (never the whole result set)."""
    page_size = q.page_size if q.page_size in PAGE_SIZES else 50
    page = max(1, int(q.page))
    notes: list[str] = []
    sort_key = q.sort_by if q.sort_by in SORT_KEYS else "relevance"
    has_text = live_hits is not None or q.has_text
    if sort_key == "relevance" and not has_text:
        sort_key = "file_name"
    order = SORT_KEYS[sort_key]
    if sort_key != "relevance":
        order += " DESC" if q.descending else ""
    elif q.descending:
        order = "hit_pages ASC, d.file_name COLLATE NOCASE"
    order += ", d.id"

    where, params = _filters(q)
    fts = db.fts_available
    with db._tx() as conn:
        _connect_functions(conn)
        mode = None
        join = ""
        if live_hits is None and (q.text or "").strip() and not q.has_text:
            return SearchPage([], 0, 1, page_size, None, ["Enter at least one letter or number to search for."])
        if has_text:
            try:
                mode = _load_hits(conn, q, where, params, live_hits, notes, fts)
            except sqlite3.OperationalError as exc:
                logger.warning("Search failed: %s", exc)
                return SearchPage([], 0, 1, page_size, None, ["The search could not be run. Try simpler words."])
            join = ("JOIN (SELECT doc_id, COUNT(DISTINCT page_no) AS hit_pages, MIN(page_no) AS first_hit_page "
                    "FROM hits GROUP BY doc_id) h ON h.doc_id = d.id")
        wsql = (" WHERE " + " AND ".join(where)) if where else ""
        total = conn.execute(f"SELECT COUNT(*) FROM documents d {join}{wsql}", params).fetchone()[0]
        pages = max(1, -(-total // page_size))
        page = min(page, pages)
        extra = ", h.hit_pages, h.first_hit_page" if join else ""
        rows = [dict(r) for r in conn.execute(
            f"SELECT {_ROW_COLUMNS}, ({EFFECTIVE_CATEGORY_SQL}) AS final_category{extra} FROM documents d {join}{wsql} "
            f"ORDER BY {order} LIMIT ? OFFSET ?", [*params, page_size, (page - 1) * page_size])]
        if mode:
            details = _hit_details(conn, q, mode, [r["id"] for r in rows], fts, live_hits)
            for r in rows:
                r["hit_pages_list"] = details[r["id"]]["pages"]
                r["snippets"] = details[r["id"]]["snippets"]
        if mode == "pages" and not fts:
            notes.append("Full-text index (FTS5) is not available in this SQLite build; a slower substring search was used.")
        if mode == "pages" and total == 0 and db.count_indexed_documents() == 0:
            notes.append("No page text has been stored yet. Enable 'Store page text for search' in Application Settings "
                         "and re-process documents, or use the evidence or live search.")
        conn.execute("DROP TABLE IF EXISTS temp.hits")
    return SearchPage(rows, total, page, page_size, mode, notes)


def matching_ids(db: Database, q: SearchQuery, limit: int = 1000) -> tuple[list[int], int]:
    """(ids of the first `limit` matching documents in id order, total matches). Metadata filters only."""
    where, params = _filters(q)
    wsql = (" WHERE " + " AND ".join(where)) if where else ""
    with db._tx() as conn:
        _connect_functions(conn)
        total = conn.execute(f"SELECT COUNT(*) FROM documents d{wsql}", params).fetchone()[0]
        ids = [r[0] for r in conn.execute(f"SELECT d.id FROM documents d{wsql} ORDER BY d.id LIMIT ?", [*params, int(limit)])]
    return ids, total


# ---------------------------------------------------------------------------------------------- live scan
@dataclass
class LiveScanResult:
    hits: dict[int, list[tuple[int, str]]] = field(default_factory=dict)   # doc id -> [(page, snippet)]
    scanned: int = 0
    unreadable: int = 0
    skipped: int = 0
    truncated: bool = False          # more candidates existed than max_docs
    stopped: bool = False


def live_scan(db: Database, q: SearchQuery, source_dir: Path | str, *, max_docs: int = 200, max_pages: int = 500,
              progress: Callable[[int, int], None] | None = None,
              should_stop: Callable[[], bool] | None = None) -> LiveScanResult:
    """Read the PDFs of the filtered candidate set (page by page, read-only) and look for the text.

    Meant for small filtered sets. Nothing is stored; the caller keeps the result for the current view only.
    """
    import pymupdf  # local import: keeps the module importable where PyMuPDF is unavailable

    result = LiveScanResult()
    needles = _needles(q.text, q.exact_phrase)
    if not needles:
        return result
    where, params = _filters(q)
    wsql = (" WHERE " + " AND ".join(where)) if where else ""
    with db._tx() as conn:
        _connect_functions(conn)
        ids = [r[0] for r in conn.execute(f"SELECT d.id FROM documents d{wsql} ORDER BY d.id LIMIT ?",
                                          [*params, max_docs + 1])]
    if len(ids) > max_docs:
        result.truncated, ids = True, ids[:max_docs]
    for n, doc_id in enumerate(ids, 1):
        if should_stop and should_stop():
            result.stopped = True
            break
        try:
            path = resolve_document_path(db, doc_id, source_dir)
        except UnsafePathError:
            result.skipped += 1
            continue
        doc = None
        try:
            doc = pymupdf.open(str(path))
            if doc.needs_pass:
                result.unreadable += 1
                continue
            found: list[tuple[int, str]] = []
            for index in range(min(doc.page_count, max_pages)):
                text = doc[index].get_text("text")
                if text and _matches(text, needles):
                    found.append((index + 1, make_snippet(text, q.text, q.exact_phrase)))
            if found:
                result.hits[doc_id] = found
            result.scanned += 1
        except Exception as exc:  # noqa: BLE001
            logger.warning("Live scan could not read a document: %s", type(exc).__name__)
            result.unreadable += 1
        finally:
            if doc is not None:
                doc.close()
        if progress:
            progress(n, len(ids))
    return result
