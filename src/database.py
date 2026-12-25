"""SQLite storage: inventory, results, human reviews, copy manifest and checkpoints.

Every call opens its own short-lived connection (WAL mode), so the dashboard and a
background processing thread can use the same Database object safely. Each document is
committed separately, which is the processing checkpoint: after a crash only documents
left in the 'processing' state are retried.

Full extracted text is NOT stored unless the user enables STORE_FULL_TEXT.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .pdf_inventory import DiscoveredPdf

SCHEMA_VERSION = 2
# A job owned by ANOTHER live process whose last heartbeat is newer than this blocks a second job.
JOB_STALE_SECONDS = 15 * 60


# Jobs running in THIS process (database file, job id). Opening another Database object on the same file (a cache
# reset, a second page, a test) must never "recover" documents that one of these jobs is processing right now.
_LOCAL_JOBS: set[tuple[str, int]] = set()
_LOCAL_JOBS_LOCK = threading.Lock()


class JobBusyError(RuntimeError):
    """Another application process is already running a job on this database."""


def _pid_alive(pid: int | None) -> bool:
    """Is a process with this id running right now? (No third-party packages needed.)"""
    if not pid or pid < 0:
        return False
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            return bool(kernel32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True

# processing_status: pending -> processing -> done | failed ; 'missing' = not found in last scan
PENDING, PROCESSING, DONE, FAILED, MISSING = "pending", "processing", "done", "failed", "missing"
# review_status
NOT_REQUIRED, REVIEW_PENDING = "not_required", "pending"
HUMAN_REVIEW_STATUSES = ("relevant", "not_relevant", "uncertain")
COPIED_STATUSES = ("copied", "skipped_existing")

# The category used for reports/copying: a human 'relevant' decision wins, a human
# 'not_relevant' decision removes the document from every category, otherwise the
# automated classification is used. The automated result is never overwritten.
EFFECTIVE_CATEGORY_SQL = (
    "CASE WHEN review_status = 'relevant' AND reviewed_category IS NOT NULL THEN reviewed_category "
    "WHEN review_status = 'not_relevant' THEN 'NOT_RELEVANT' "
    "ELSE primary_category END"
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_key TEXT NOT NULL UNIQUE,
    file_name TEXT NOT NULL,
    source_path TEXT NOT NULL,
    relative_path TEXT NOT NULL,
    file_size INTEGER,
    modified_time REAL,
    page_count INTEGER,
    sha256 TEXT,
    text_length INTEGER,
    extraction_status TEXT,
    ocr_status TEXT NOT NULL DEFAULT 'not_run',
    text_source TEXT,
    warnings TEXT,
    matched_keywords TEXT,
    matched_categories TEXT,
    evidence TEXT,
    evidence_pages TEXT,
    category_scores TEXT,
    primary_category TEXT,
    classification_score REAL,
    classification_reason TEXT,
    duplicate_status TEXT NOT NULL DEFAULT 'unique',
    duplicate_of INTEGER,
    review_status TEXT NOT NULL DEFAULT 'not_required',
    reviewed_category TEXT,
    error_details TEXT,
    processing_status TEXT NOT NULL DEFAULT 'pending',
    processed_at TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    config_hash TEXT,
    destination_path TEXT,
    copy_status TEXT NOT NULL DEFAULT 'not_copied',
    copy_verified_hash TEXT,
    first_seen TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_documents_status ON documents(processing_status);
CREATE INDEX IF NOT EXISTS idx_documents_sha ON documents(sha256);

CREATE TABLE IF NOT EXISTS document_text (
    document_id INTEGER PRIMARY KEY REFERENCES documents(id),
    full_text TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS status_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    document_id INTEGER NOT NULL,
    ts TEXT NOT NULL,
    old_status TEXT,
    new_status TEXT,
    detail TEXT
);

CREATE TABLE IF NOT EXISTS reviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    document_id INTEGER NOT NULL REFERENCES documents(id),
    reviewer TEXT NOT NULL,
    decision TEXT NOT NULL,
    chosen_category TEXT,
    notes TEXT,
    automated_category TEXT,
    automated_score REAL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS config_versions (
    config_hash TEXT PRIMARY KEY,
    content TEXT NOT NULL,
    first_used_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    mode TEXT,
    params TEXT,
    config_hash TEXT,
    source_dir TEXT,
    status TEXT NOT NULL,
    planned INTEGER NOT NULL DEFAULT 0,
    processed INTEGER NOT NULL DEFAULT 0,
    failed INTEGER NOT NULL DEFAULT 0,
    message TEXT,
    started_at TEXT NOT NULL,
    finished_at TEXT
);

CREATE TABLE IF NOT EXISTS inventory_scans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    source_dir TEXT,
    discovered INTEGER NOT NULL,
    new_count INTEGER NOT NULL,
    changed_count INTEGER NOT NULL,
    removed_count INTEGER NOT NULL,
    restored_count INTEGER NOT NULL,
    details TEXT
);

CREATE TABLE IF NOT EXISTS copy_manifest (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    document_id INTEGER NOT NULL REFERENCES documents(id),
    source_path TEXT NOT NULL,
    destination_path TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL,
    sha256 TEXT,
    copy_status TEXT NOT NULL,
    verified INTEGER NOT NULL DEFAULT 0,
    verified_hash TEXT,
    error TEXT,
    run_id TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE (document_id, category, destination_path)
);
"""

# ---- schema version 2 (added by migration so existing databases keep all their data) -------------------
_NEW_DOC_COLUMNS = {
    "match_strength": "TEXT",            # strong | weak | ambiguous | unmatched | error
    "classification_details": "TEXT",    # JSON: decision rule, per-category breakdown, thresholds
    "processing_ms": "INTEGER",          # wall-clock time spent on this document
    "ocr_attempted_at": "TEXT",
    "ocr_languages": "TEXT",
    "ocr_duration_ms": "INTEGER",
    "ocr_error": "TEXT",
    "ocr_sha256": "TEXT",                # content hash OCR was run on (avoids repeating identical OCR)
    "text_indexed": "INTEGER NOT NULL DEFAULT 0",
    "department": "TEXT",                # first sub-folder under the source folder
    "pdf_title": "TEXT",                 # PDF metadata (only where the file has it)
    "pdf_created": "TEXT",               # PDF creation date, YYYY-MM-DD
}
_NEW_REVIEW_COLUMNS = {
    "config_hash": "TEXT",               # rules version that produced the automated result
    "action": "TEXT",                    # decision | approve | correction | undo
    "previous_status": "TEXT",
    "previous_category": "TEXT",         # effective category before this event
    "new_category": "TEXT",              # effective category after this event
    "automated_strength": "TEXT",
    "voided_at": "TEXT",
    "voided_by": "TEXT",
    "void_reason": "TEXT",
    "corrects_review_id": "INTEGER",
}
_NEW_JOB_COLUMNS = {"heartbeat_at": "TEXT", "owner_pid": "INTEGER"}

_SCHEMA_V2 = """
CREATE TABLE IF NOT EXISTS page_text (
    document_id INTEGER NOT NULL REFERENCES documents(id),
    page_no INTEGER NOT NULL,
    source TEXT NOT NULL DEFAULT 'text',
    text TEXT NOT NULL,
    PRIMARY KEY (document_id, page_no)
);
CREATE INDEX IF NOT EXISTS idx_documents_name ON documents(file_name);
CREATE INDEX IF NOT EXISTS idx_documents_category ON documents(primary_category);
CREATE INDEX IF NOT EXISTS idx_documents_review ON documents(review_status);
CREATE INDEX IF NOT EXISTS idx_documents_copy ON documents(copy_status);
CREATE INDEX IF NOT EXISTS idx_documents_duplicate ON documents(duplicate_status);
CREATE INDEX IF NOT EXISTS idx_documents_extraction ON documents(extraction_status);
CREATE INDEX IF NOT EXISTS idx_documents_config ON documents(config_hash);
CREATE INDEX IF NOT EXISTS idx_documents_strength ON documents(match_strength);
CREATE INDEX IF NOT EXISTS idx_documents_modified ON documents(modified_time);
CREATE INDEX IF NOT EXISTS idx_documents_department ON documents(department);
CREATE INDEX IF NOT EXISTS idx_documents_pdf_created ON documents(pdf_created);
CREATE INDEX IF NOT EXISTS idx_documents_proc_review ON documents(processing_status, review_status);
CREATE INDEX IF NOT EXISTS idx_reviews_doc ON reviews(document_id);
CREATE INDEX IF NOT EXISTS idx_reviews_created ON reviews(created_at);
CREATE INDEX IF NOT EXISTS idx_manifest_doc ON copy_manifest(document_id);
CREATE INDEX IF NOT EXISTS idx_status_log_doc ON status_log(document_id);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
"""

# Full-text index over page text (SQLite FTS5). Created only if this SQLite build has FTS5.
_FTS_SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS page_fts USING fts5(
    text, content='page_text', content_rowid='rowid', tokenize='unicode61 remove_diacritics 2');
CREATE TRIGGER IF NOT EXISTS page_text_ai AFTER INSERT ON page_text BEGIN
    INSERT INTO page_fts(rowid, text) VALUES (new.rowid, new.text);
END;
CREATE TRIGGER IF NOT EXISTS page_text_ad AFTER DELETE ON page_text BEGIN
    INSERT INTO page_fts(page_fts, rowid, text) VALUES ('delete', old.rowid, old.text);
END;
CREATE TRIGGER IF NOT EXISTS page_text_au AFTER UPDATE ON page_text BEGIN
    INSERT INTO page_fts(page_fts, rowid, text) VALUES ('delete', old.rowid, old.text);
    INSERT INTO page_fts(rowid, text) VALUES (new.rowid, new.text);
END;
"""

_DOC_COLUMNS = {
    "file_name", "source_path", "relative_path", "file_size", "modified_time", "page_count", "sha256",
    "text_length", "extraction_status", "ocr_status", "text_source", "warnings", "matched_keywords",
    "matched_categories", "evidence", "evidence_pages", "category_scores", "primary_category",
    "classification_score", "classification_reason", "duplicate_status", "duplicate_of", "review_status",
    "reviewed_category", "error_details", "processing_status", "processed_at", "attempts", "config_hash",
    "destination_path", "copy_status", "copy_verified_hash", *_NEW_DOC_COLUMNS,
}
_JSON_COLUMNS = {"matched_keywords", "matched_categories", "evidence", "evidence_pages", "category_scores", "warnings",
                 "classification_details"}


def department_of(relative_path: str) -> str:
    """The first sub-folder of the source folder is treated as the department ('(root)' for top-level files)."""
    parts = [p for p in relative_path.replace("\\", "/").split("/") if p]
    return parts[0] if len(parts) > 1 else "(root)"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def file_key(path: Path | str) -> str:
    """Stable identity of a file: absolute path, case-folded on Windows."""
    return os.path.normcase(os.path.abspath(str(path)))


class Database:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fts_available = False
        with self._tx() as conn:
            conn.execute("PRAGMA journal_mode=WAL")  # persistent setting of the database file
            conn.executescript(_SCHEMA)
            self._migrate(conn)
        self.recover_interrupted()

    # ------------------------------------------------------------------ plumbing
    def _migrate(self, conn: sqlite3.Connection) -> None:
        """Bring any older database up to SCHEMA_VERSION without losing data (additive changes only)."""
        for table, wanted in (("documents", _NEW_DOC_COLUMNS), ("reviews", _NEW_REVIEW_COLUMNS), ("jobs", _NEW_JOB_COLUMNS)):
            have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
            for name, ddl in wanted.items():
                if name not in have:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")
        conn.executescript(_SCHEMA_V2)
        for row in conn.execute("SELECT id, relative_path FROM documents WHERE department IS NULL").fetchall():
            conn.execute("UPDATE documents SET department = ? WHERE id = ?", (department_of(row["relative_path"]), row["id"]))
        try:
            conn.executescript(_FTS_SCHEMA)
            self.fts_available = True
        except sqlite3.OperationalError:
            self.fts_available = False  # this SQLite build has no FTS5: searches use the LIKE fallback
        if conn.execute("PRAGMA user_version").fetchone()[0] < SCHEMA_VERSION:
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def schema_version(self) -> int:
        with self._tx() as conn:
            return conn.execute("PRAGMA user_version").fetchone()[0]

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA synchronous=NORMAL")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def _log(conn: sqlite3.Connection, doc_id: int, old: str | None, new: str | None, detail: str = "") -> None:
        conn.execute(
            "INSERT INTO status_log (document_id, ts, old_status, new_status, detail) VALUES (?,?,?,?,?)",
            (doc_id, utc_now(), old, new, detail),
        )

    @staticmethod
    def _encode(fields: dict[str, Any]) -> dict[str, Any]:
        unknown = set(fields) - _DOC_COLUMNS
        if unknown:
            raise ValueError(f"Unknown document columns: {sorted(unknown)}")
        out = {}
        for key, value in fields.items():
            out[key] = json.dumps(value, ensure_ascii=False) if key in _JSON_COLUMNS and not isinstance(value, str) and value is not None else value
        return out

    def _update(self, conn: sqlite3.Connection, doc_id: int, fields: dict[str, Any]) -> None:
        fields = self._encode(fields)
        fields["updated_at"] = utc_now()
        assignments = ", ".join(f"{k} = ?" for k in fields)
        conn.execute(f"UPDATE documents SET {assignments} WHERE id = ?", (*fields.values(), doc_id))

    # ------------------------------------------------------------------ inventory
    def upsert_inventory(self, files: Iterable[DiscoveredPdf], source_dir: Path | str | None = None) -> dict[str, Any]:
        """Record discovered files without opening them. New -> pending, changed -> pending again,
        unchanged -> untouched, not found -> 'missing' (results are kept). Returns counts plus
        `details` (lists of relative paths). If `source_dir` is given the scan is also logged."""
        counts: dict[str, Any] = {"new": 0, "changed": 0, "unchanged": 0, "missing": 0, "restored": 0}
        details: dict[str, list[str]] = {"new": [], "changed": [], "missing": [], "restored": []}
        now = utc_now()
        discovered = 0
        with self._tx() as conn:
            existing = {r["file_key"]: r for r in conn.execute(   # only the columns needed (no JSON blobs)
                "SELECT id, file_key, file_size, modified_time, processing_status, primary_category, relative_path "
                "FROM documents")}
            seen: set[str] = set()
            for f in files:
                discovered += 1
                key = file_key(f.path)
                seen.add(key)
                row = existing.get(key)
                if row is None:
                    cur = conn.execute(
                        "INSERT INTO documents (file_key, file_name, source_path, relative_path, department, file_size, "
                        "modified_time, first_seen, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                        (key, f.file_name, str(f.path), f.relative_path, department_of(f.relative_path), f.size, f.mtime,
                         now, now),
                    )
                    self._log(conn, cur.lastrowid, None, PENDING, "discovered")
                    counts["new"] += 1
                    details["new"].append(f.relative_path)
                    continue
                changed = row["file_size"] != f.size or abs((row["modified_time"] or 0) - f.mtime) > 1e-3
                base = {"file_name": f.file_name, "source_path": str(f.path), "relative_path": f.relative_path,
                        "department": department_of(f.relative_path)}
                if changed:
                    self._update(conn, row["id"], {**base, "file_size": f.size, "modified_time": f.mtime,
                                                   "processing_status": PENDING})
                    self._log(conn, row["id"], row["processing_status"], PENDING, "file changed on disk")
                    counts["changed"] += 1
                    details["changed"].append(f.relative_path)
                elif row["processing_status"] == MISSING:
                    if row["primary_category"] is None:
                        restored = PENDING
                    else:
                        restored = FAILED if row["primary_category"] == "PROCESSING_ERROR" else DONE
                    self._update(conn, row["id"], {**base, "processing_status": restored})
                    self._log(conn, row["id"], MISSING, restored, "file reappeared")
                    counts["restored"] += 1
                    details["restored"].append(f.relative_path)
                else:
                    counts["unchanged"] += 1
            for key, row in existing.items():
                if key not in seen and row["processing_status"] != MISSING:
                    self._update(conn, row["id"], {"processing_status": MISSING})
                    self._log(conn, row["id"], row["processing_status"], MISSING, "not found in latest scan")
                    counts["missing"] += 1
                    details["missing"].append(row["relative_path"])
            counts["discovered"] = discovered
            counts["details"] = {k: v[:1000] for k, v in details.items()}
            if source_dir is not None:
                conn.execute(
                    "INSERT INTO inventory_scans (ts, source_dir, discovered, new_count, changed_count, removed_count, "
                    "restored_count, details) VALUES (?,?,?,?,?,?,?,?)",
                    (now, str(source_dir), discovered, counts["new"], counts["changed"], counts["missing"],
                     counts["restored"], json.dumps(counts["details"], ensure_ascii=False)),
                )
        return counts

    def list_scans(self, limit: int = 10) -> list[dict]:
        return self.query("SELECT * FROM inventory_scans ORDER BY id DESC LIMIT ?", (limit,))

    # ------------------------------------------------------------------ processing state
    @staticmethod
    def _live_foreign_jobs(conn: sqlite3.Connection) -> list[sqlite3.Row]:
        """Running jobs that belong to ANOTHER process that is still alive and recently active."""
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=JOB_STALE_SECONDS)).isoformat(timespec="seconds")
        live = []
        for job in conn.execute("SELECT * FROM jobs WHERE status = 'running'"):
            owner = job["owner_pid"]
            if owner and owner != os.getpid() and _pid_alive(owner) and (job["heartbeat_at"] or job["started_at"]) >= cutoff:
                live.append(job)
        return live

    def recover_interrupted(self) -> int:
        """Documents left in 'processing' by a crash or forced shutdown go back to 'pending'.

        If ANOTHER running copy of the application owns a live job on this database, nothing is touched
        (otherwise opening a second window would reset documents that are being processed right now)."""
        with self._tx() as conn:
            conn.execute("BEGIN IMMEDIATE")  # the read and the write below must not be separated by another commit
            if self._live_foreign_jobs(conn) or self._local_job_running():
                return 0
            rows = conn.execute("SELECT id FROM documents WHERE processing_status = ?", (PROCESSING,)).fetchall()
            for r in rows:
                self._update(conn, r["id"], {"processing_status": PENDING})
                self._log(conn, r["id"], PROCESSING, PENDING, "recovered after interruption")
            conn.execute("UPDATE jobs SET status = 'interrupted', finished_at = ? WHERE status = 'running'", (utc_now(),))
        return len(rows)

    def _local_job_running(self) -> bool:
        key = str(self.path.resolve())
        with _LOCAL_JOBS_LOCK:
            return any(path == key for path, _ in _LOCAL_JOBS)

    def ensure_no_other_job(self) -> None:
        """Raise JobBusyError if another live application process is running a job (checked before any change)."""
        with self._tx() as conn:
            live = self._live_foreign_jobs(conn)
            if live:
                raise JobBusyError(f"Another application window (process {live[0]['owner_pid']}) is already running a "
                                   f"'{live[0]['kind']}' job on this database. Wait for it to finish.")

    def touch_job(self, job_id: int) -> None:
        """Heartbeat: tells other application windows that this job is alive."""
        with self._tx() as conn:
            conn.execute("UPDATE jobs SET heartbeat_at = ? WHERE id = ?", (utc_now(), job_id))

    def active_job(self) -> dict | None:
        """The job currently marked running by this or another live process, if any."""
        rows = self.query("SELECT * FROM jobs WHERE status = 'running' ORDER BY id DESC LIMIT 1")
        return rows[0] if rows else None

    def get_pending(self, limit: int | None = None) -> list[dict]:
        sql = "SELECT * FROM documents WHERE processing_status = ? ORDER BY id"
        params: list[Any] = [PENDING]
        if limit:
            sql += " LIMIT ?"
            params.append(limit)
        with self._tx() as conn:
            return [dict(r) for r in conn.execute(sql, params)]

    def get_document(self, doc_id: int) -> dict | None:
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
        return dict(row) if row else None

    def mark_processing(self, doc_id: int) -> None:
        with self._tx() as conn:
            self._update(conn, doc_id, {"processing_status": PROCESSING})
            self._log(conn, doc_id, PENDING, PROCESSING)

    def save_result(self, doc_id: int, fields: dict[str, Any], full_text: str | None = None,
                    pages: list[tuple[int, str]] | None = None, text_source: str = "text") -> None:
        """Atomically store one document's result (this commit is the checkpoint).

        `pages` (optional, only when the user enabled text storage) replaces the stored page text.
        `full_text` is the legacy single-string form and is kept for compatibility."""
        fields = dict(fields)
        with self._tx() as conn:
            old = conn.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
            new_sha = fields.get("sha256")
            same_content = old["sha256"] is not None and old["sha256"] == new_sha
            if same_content and old["review_status"] in HUMAN_REVIEW_STATUSES:
                fields.pop("review_status", None)  # keep the human decision
            else:
                fields["reviewed_category"] = None
                if old["sha256"] is not None and not same_content and new_sha is not None:
                    # the document itself changed: earlier human decisions no longer describe it (history is kept)
                    conn.execute(
                        "UPDATE reviews SET voided_at = ?, voided_by = 'system', void_reason = ? "
                        "WHERE document_id = ? AND voided_at IS NULL AND COALESCE(action, '') != 'undo'",
                        (utc_now(), "document content changed (SHA-256 differs)", doc_id))
            if old["sha256"] is not None and not same_content and new_sha is not None:
                fields.update(destination_path=None, copy_status="not_copied", copy_verified_hash=None)
                self._clear_pages(conn, doc_id)
                fields["text_indexed"] = 0
            fields["attempts"] = (old["attempts"] or 0) + 1
            fields["processed_at"] = utc_now()
            if pages is not None:
                self._clear_pages(conn, doc_id)
                self._insert_pages(conn, doc_id, pages, text_source)
                fields["text_indexed"] = 1 if pages else 0
            self._update(conn, doc_id, fields)
            if full_text is not None:
                conn.execute(
                    "INSERT INTO document_text (document_id, full_text) VALUES (?, ?) "
                    "ON CONFLICT(document_id) DO UPDATE SET full_text = excluded.full_text",
                    (doc_id, full_text),
                )
            self._log(conn, doc_id, old["processing_status"], fields.get("processing_status"),
                      f"category={fields.get('primary_category')}")

    # ------------------------------------------------------------------ stored page text (optional, for search)
    @staticmethod
    def _clear_pages(conn: sqlite3.Connection, doc_id: int) -> None:
        conn.execute("DELETE FROM page_text WHERE document_id = ?", (doc_id,))

    @staticmethod
    def _insert_pages(conn: sqlite3.Connection, doc_id: int, pages: list[tuple[int, str]], source: str) -> None:
        conn.executemany("INSERT INTO page_text (document_id, page_no, source, text) VALUES (?,?,?,?)",
                         [(doc_id, n, source, t) for n, t in pages if t and t.strip()])

    def get_page_texts(self, doc_id: int, pages: list[int] | None = None) -> list[dict]:
        sql, params = "SELECT page_no, source, text FROM page_text WHERE document_id = ?", [doc_id]
        if pages:
            sql += f" AND page_no IN ({','.join('?' for _ in pages)})"
            params += list(pages)
        return self.query(sql + " ORDER BY page_no", params)

    def count_indexed_documents(self) -> int:
        return self.query("SELECT COUNT(DISTINCT document_id) AS n FROM page_text")[0]["n"]

    def clear_all_page_text(self) -> int:
        """Remove every stored page text (user request: 'delete the text index')."""
        with self._tx() as conn:
            n = conn.execute("SELECT COUNT(*) FROM page_text").fetchone()[0]
            conn.execute("DELETE FROM page_text")
            conn.execute("UPDATE documents SET text_indexed = 0")
            if self.fts_available:
                conn.execute("INSERT INTO page_fts(page_fts) VALUES ('rebuild')")
        return n

    def reset_failed(self) -> int:
        with self._tx() as conn:
            rows = conn.execute("SELECT id FROM documents WHERE processing_status = ?", (FAILED,)).fetchall()
            for r in rows:
                self._update(conn, r["id"], {"processing_status": PENDING})
                self._log(conn, r["id"], FAILED, PENDING, "retry requested")
        return len(rows)

    def reset_stale(self, config_hash: str) -> int:
        """Queue finished documents that were analyzed with different rules for re-analysis."""
        with self._tx() as conn:
            rows = conn.execute(
                "SELECT id, processing_status FROM documents WHERE processing_status = ? "
                "AND (config_hash IS NULL OR config_hash != ?)", (DONE, config_hash)
            ).fetchall()
            for r in rows:
                self._update(conn, r["id"], {"processing_status": PENDING})
                self._log(conn, r["id"], DONE, PENDING, "analysis rules changed")
        return len(rows)

    def count_stale(self, config_hash: str) -> int:
        with self._tx() as conn:
            return conn.execute(
                "SELECT COUNT(*) FROM documents WHERE processing_status = ? AND (config_hash IS NULL OR config_hash != ?)",
                (DONE, config_hash),
            ).fetchone()[0]

    def refresh_duplicates(self) -> int:
        """Documents with identical SHA-256: the lowest id is the original, the others are duplicates."""
        with self._tx() as conn:
            rows = conn.execute(
                "SELECT id, sha256, duplicate_status, duplicate_of FROM documents "
                "WHERE sha256 IS NOT NULL AND processing_status != ? ORDER BY id", (MISSING,)
            ).fetchall()
            groups: dict[str, list[sqlite3.Row]] = {}
            for r in rows:
                groups.setdefault(r["sha256"], []).append(r)
            changed = 0
            for members in groups.values():
                original = members[0]["id"]
                for pos, r in enumerate(members):
                    if len(members) == 1:
                        status, of = "unique", None
                    elif pos == 0:
                        status, of = "original", None
                    else:
                        status, of = "duplicate", original
                    if r["duplicate_status"] != status or r["duplicate_of"] != of:
                        conn.execute("UPDATE documents SET duplicate_status = ?, duplicate_of = ? WHERE id = ?",
                                     (status, of, r["id"]))
                        changed += 1
        return changed

    # ------------------------------------------------------------------ reviews
    # Human decisions are append-only events. The automated result is never touched; the document's review
    # state is always derived from the newest review that has not been voided (undone / superseded).
    @staticmethod
    def _effective_category(conn: sqlite3.Connection, doc_id: int) -> str | None:
        return conn.execute(f"SELECT ({EFFECTIVE_CATEGORY_SQL}) FROM documents WHERE id = ?", (doc_id,)).fetchone()[0]

    def _recompute_review_state(self, conn: sqlite3.Connection, doc_id: int) -> None:
        """Set review_status / reviewed_category from the newest active review (or back to the automated state)."""
        active = conn.execute(
            "SELECT decision, chosen_category FROM reviews WHERE document_id = ? AND voided_at IS NULL "
            "AND COALESCE(action, '') != 'undo' ORDER BY id DESC LIMIT 1", (doc_id,)).fetchone()
        if active is not None:
            self._update(conn, doc_id, {"review_status": active["decision"],
                                        "reviewed_category": active["chosen_category"] if active["decision"] == "relevant" else None})
            return
        primary = conn.execute("SELECT primary_category FROM documents WHERE id = ?", (doc_id,)).fetchone()[0]
        self._update(conn, doc_id, {"review_status": REVIEW_PENDING if primary == "REVIEW_REQUIRED" else NOT_REQUIRED,
                                    "reviewed_category": None})

    def add_review(self, doc_id: int, reviewer: str, decision: str, category: str | None, notes: str = "",
                   *, action: str = "decision", corrects_review_id: int | None = None) -> int:
        """Record a human decision. Returns the review id.

        action: 'decision' (normal), 'approve' (accept the automated category) or 'correction' (replaces the
        earlier review `corrects_review_id`, which is kept but marked superseded)."""
        if decision not in HUMAN_REVIEW_STATUSES:
            raise ValueError(f"decision must be one of {HUMAN_REVIEW_STATUSES}")
        if decision == "relevant" and not category:
            raise ValueError("Choose the correct category when marking a document relevant.")
        if action not in ("decision", "approve", "correction"):
            raise ValueError("Unknown review action.")
        reviewer = reviewer.strip() or "unknown"
        with self._tx() as conn:
            doc = conn.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
            if doc is None:
                raise ValueError(f"Unknown document id {doc_id}")
            before = self._effective_category(conn, doc_id)
            now = utc_now()
            if corrects_review_id is not None:
                target = conn.execute("SELECT * FROM reviews WHERE id = ? AND document_id = ?",
                                      (corrects_review_id, doc_id)).fetchone()
                if target is None or target["voided_at"] is not None or target["action"] == "undo":
                    raise ValueError("That review cannot be corrected (not found, already undone or superseded).")
                conn.execute("UPDATE reviews SET voided_at = ?, voided_by = ?, void_reason = ? WHERE id = ?",
                             (now, reviewer, f"superseded by a correction: {notes}".strip(": "), corrects_review_id))
            cur = conn.execute(
                "INSERT INTO reviews (document_id, reviewer, decision, chosen_category, notes, automated_category, "
                "automated_score, created_at, config_hash, action, previous_status, previous_category, "
                "automated_strength, corrects_review_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (doc_id, reviewer, decision, category, notes, doc["primary_category"], doc["classification_score"], now,
                 doc["config_hash"], action, doc["review_status"], before, doc["match_strength"], corrects_review_id))
            review_id = cur.lastrowid
            self._recompute_review_state(conn, doc_id)
            after = self._effective_category(conn, doc_id)
            conn.execute("UPDATE reviews SET new_category = ? WHERE id = ?", (after, review_id))
            self._log(conn, doc_id, doc["review_status"], decision, f"reviewer={reviewer} category={category} action={action}")
            return review_id

    def undo_review(self, review_id: int, reviewer: str, reason: str = "") -> None:
        """Undo one human decision. It stays in the history (marked undone) and an 'undo' event is added;
        the document returns to the previous active decision, or to its automated state."""
        reviewer = reviewer.strip() or "unknown"
        with self._tx() as conn:
            target = conn.execute("SELECT * FROM reviews WHERE id = ?", (review_id,)).fetchone()
            if target is None or target["voided_at"] is not None or target["action"] == "undo":
                raise ValueError("That review cannot be undone (not found, or already undone).")
            doc_id = target["document_id"]
            doc = conn.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
            before = self._effective_category(conn, doc_id)
            now = utc_now()
            conn.execute("UPDATE reviews SET voided_at = ?, voided_by = ?, void_reason = ? WHERE id = ?",
                         (now, reviewer, reason or "undone by reviewer", review_id))
            cur = conn.execute(
                "INSERT INTO reviews (document_id, reviewer, decision, chosen_category, notes, automated_category, "
                "automated_score, created_at, config_hash, action, previous_status, previous_category, "
                "automated_strength, corrects_review_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (doc_id, reviewer, "undo", None, reason, doc["primary_category"], doc["classification_score"], now,
                 doc["config_hash"], "undo", doc["review_status"], before, doc["match_strength"], review_id))
            self._recompute_review_state(conn, doc_id)
            conn.execute("UPDATE reviews SET new_category = ? WHERE id = ?",
                         (self._effective_category(conn, doc_id), cur.lastrowid))
            self._log(conn, doc_id, doc["review_status"], None, f"review {review_id} undone by {reviewer}")

    def reviews_for(self, doc_id: int) -> list[dict]:
        with self._tx() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM reviews WHERE document_id = ? ORDER BY id DESC", (doc_id,))]

    def active_review(self, doc_id: int) -> dict | None:
        rows = self.query("SELECT * FROM reviews WHERE document_id = ? AND voided_at IS NULL "
                          "AND COALESCE(action, '') != 'undo' ORDER BY id DESC LIMIT 1", (doc_id,))
        return rows[0] if rows else None

    # ------------------------------------------------------------------ queries
    def query(self, sql: str, params: Iterable[Any] = ()) -> list[dict]:
        with self._tx() as conn:
            return [dict(r) for r in conn.execute(sql, tuple(params))]

    def list_documents(
        self,
        *,
        search: str = "",
        category: str | None = None,
        extraction_status: str | None = None,
        review_status: str | None = None,
        duplicate_status: str | None = None,
        processing_status: str | None = None,
        include_missing: bool = False,
        limit: int | None = None,
    ) -> list[dict]:
        where, params = [], []
        if not include_missing:
            where.append("processing_status != 'missing'")
        if search.strip():
            where.append("(instr(lower(file_name), lower(?)) > 0 OR instr(lower(source_path), lower(?)) > 0)")
            params += [search.strip(), search.strip()]
        if category:
            where.append(f"({EFFECTIVE_CATEGORY_SQL}) = ?")
            params.append(category)
        for column, value in (("extraction_status", extraction_status), ("review_status", review_status),
                              ("duplicate_status", duplicate_status), ("processing_status", processing_status)):
            if value:
                where.append(f"{column} = ?")
                params.append(value)
        sql = f"SELECT *, ({EFFECTIVE_CATEGORY_SQL}) AS final_category FROM documents"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY id"
        if limit:
            sql += f" LIMIT {int(limit)}"
        return self.query(sql, params)

    def stats(self) -> dict[str, Any]:
        with self._tx() as conn:
            def scalar(sql: str, *params: Any) -> int:
                return conn.execute(sql, params).fetchone()[0]

            live = "processing_status != 'missing'"
            categories = {
                r["cat"]: r["n"]
                for r in conn.execute(
                    f"SELECT ({EFFECTIVE_CATEGORY_SQL}) AS cat, COUNT(*) AS n FROM documents "
                    f"WHERE {live} AND processing_status IN ('done','failed') GROUP BY cat"
                )
            }
            return {
                "total": scalar(f"SELECT COUNT(*) FROM documents WHERE {live}"),
                "processed": scalar("SELECT COUNT(*) FROM documents WHERE processing_status IN ('done','failed')"),
                "remaining": scalar("SELECT COUNT(*) FROM documents WHERE processing_status IN ('pending','processing')"),
                "errors": scalar("SELECT COUNT(*) FROM documents WHERE processing_status = 'failed'"),
                "review_queue": scalar(
                    "SELECT COUNT(*) FROM documents WHERE processing_status = 'done' AND review_status IN ('pending','uncertain')"),
                "duplicates": scalar("SELECT COUNT(*) FROM documents WHERE duplicate_status = 'duplicate' AND processing_status != 'missing'"),
                "scanned": scalar("SELECT COUNT(*) FROM documents WHERE extraction_status = 'scanned' AND processing_status != 'missing'"),
                "copied": scalar("SELECT COUNT(*) FROM documents WHERE copy_status IN ('copied','skipped_existing')"),
                "copy_failed": scalar("SELECT COUNT(*) FROM documents WHERE copy_status = 'failed'"),
                "missing": scalar("SELECT COUNT(*) FROM documents WHERE processing_status = 'missing'"),
                "extracted_ok": scalar("SELECT COUNT(*) FROM documents WHERE extraction_status = 'ok' AND processing_status != 'missing'"),
                "no_text": scalar("SELECT COUNT(*) FROM documents WHERE extraction_status IN ('empty','scanned') AND processing_status != 'missing'"),
                "matched_any": scalar("SELECT COUNT(*) FROM documents WHERE processing_status = 'done' AND matched_categories IS NOT NULL AND matched_categories != '[]'"),
                "duplicate_groups": scalar("SELECT COUNT(*) FROM (SELECT sha256 FROM documents WHERE sha256 IS NOT NULL AND processing_status != 'missing' GROUP BY sha256 HAVING COUNT(*) > 1)"),
                "categories": categories,
            }

    # ------------------------------------------------------------------ jobs and configuration snapshots
    def record_config_version(self, config_hash: str, content: str) -> None:
        """Keep the exact rules text for each configuration version that was used."""
        with self._tx() as conn:
            conn.execute("INSERT OR IGNORE INTO config_versions (config_hash, content, first_used_at) VALUES (?,?,?)",
                         (config_hash, content, utc_now()))

    def get_config_version(self, config_hash: str) -> str | None:
        rows = self.query("SELECT content FROM config_versions WHERE config_hash = ?", (config_hash,))
        return rows[0]["content"] if rows else None

    def create_job(self, *, kind: str, mode: str, params: dict, config_hash: str, source_dir: str, planned: int) -> int:
        """Register a running job. Refuses if another live copy of the application is already running one
        (prevents two windows/processes processing the same documents twice)."""
        with self._tx() as conn:
            conn.execute("BEGIN IMMEDIATE")  # serialize concurrent starters
            live = self._live_foreign_jobs(conn)
            if live:
                raise JobBusyError(f"Another application window (process {live[0]['owner_pid']}) is already running a "
                                   f"'{live[0]['kind']}' job on this database. Wait for it to finish.")
            now = utc_now()
            cur = conn.execute(
                "INSERT INTO jobs (kind, mode, params, config_hash, source_dir, status, planned, started_at, "
                "heartbeat_at, owner_pid) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (kind, mode, json.dumps(params), config_hash, source_dir, "running", planned, now, now, os.getpid()))
            with _LOCAL_JOBS_LOCK:
                _LOCAL_JOBS.add((str(self.path.resolve()), cur.lastrowid))
            return cur.lastrowid

    def finish_job(self, job_id: int, status: str, processed: int, failed: int, message: str = "") -> None:
        try:
            with self._tx() as conn:
                conn.execute("UPDATE jobs SET status = ?, processed = ?, failed = ?, message = ?, finished_at = ? WHERE id = ?",
                             (status, processed, failed, message, utc_now(), job_id))
        finally:
            with _LOCAL_JOBS_LOCK:
                _LOCAL_JOBS.discard((str(self.path.resolve()), job_id))

    def list_jobs(self, limit: int = 20) -> list[dict]:
        return self.query("SELECT * FROM jobs ORDER BY id DESC LIMIT ?", (limit,))

    # ------------------------------------------------------------------ selection helpers
    def live_documents(self) -> list[dict]:
        """(id, processing_status) of every document that is currently in the source folder, in inventory order."""
        return self.query("SELECT id, processing_status FROM documents WHERE processing_status != 'missing' ORDER BY id")

    def get_documents(self, ids: list[int]) -> list[dict]:
        rows: list[dict] = []
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            marks = ",".join("?" for _ in chunk)
            rows += self.query(f"SELECT * FROM documents WHERE id IN ({marks})", chunk)
        order = {doc_id: i for i, doc_id in enumerate(ids)}
        return sorted(rows, key=lambda r: order[r["id"]])

    def reset_documents(self, ids: list[int], reason: str) -> int:
        """Queue finished documents for another analysis (explicit user request)."""
        count = 0
        with self._tx() as conn:
            for doc_id in ids:
                row = conn.execute("SELECT processing_status FROM documents WHERE id = ?", (doc_id,)).fetchone()
                if row and row["processing_status"] in (DONE, FAILED):
                    self._update(conn, doc_id, {"processing_status": PENDING})
                    self._log(conn, doc_id, row["processing_status"], PENDING, reason)
                    count += 1
        return count

    def set_hash(self, doc_id: int, sha256: str) -> None:
        with self._tx() as conn:
            self._update(conn, doc_id, {"sha256": sha256})

    def count_in_category(self, category: str) -> int:
        rows = self.query(f"SELECT COUNT(*) AS n FROM documents WHERE processing_status != 'missing' "
                          f"AND ({EFFECTIVE_CATEGORY_SQL}) = ?", (category,))
        return rows[0]["n"]

    def rename_category(self, old: str, new: str) -> int:
        """After a category rename in the rules: keep existing records pointing at the renamed category.
        (Evidence details are refreshed the next time a document is re-analyzed.)"""
        with self._tx() as conn:
            total = 0
            for column in ("primary_category", "reviewed_category"):
                total += conn.execute(f"UPDATE documents SET {column} = ? WHERE {column} = ?", (new, old)).rowcount
            conn.execute("UPDATE reviews SET chosen_category = ? WHERE chosen_category = ?", (new, old))
        return total

    # ------------------------------------------------------------------ copy manifest
    def candidates_for_copy(self, categories: list[str]) -> list[dict]:
        if not categories:
            return []
        marks = ",".join("?" for _ in categories)
        return self.query(
            f"SELECT *, ({EFFECTIVE_CATEGORY_SQL}) AS final_category FROM documents "
            f"WHERE processing_status = 'done' AND sha256 IS NOT NULL AND ({EFFECTIVE_CATEGORY_SQL}) IN ({marks}) "
            "ORDER BY id", categories)

    def record_copy(self, doc_id: int, *, source_path: str, destination_path: str | None, category: str,
                    sha256: str | None, copy_status: str, verified_hash: str | None, error: str | None,
                    run_id: str) -> None:
        """Upsert one manifest row and mirror the result on the document record."""
        dest = destination_path or ""
        verified = 1 if verified_hash and verified_hash == sha256 else 0
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO copy_manifest (document_id, source_path, destination_path, category, sha256, copy_status, "
                "verified, verified_hash, error, run_id, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(document_id, category, destination_path) DO UPDATE SET copy_status = excluded.copy_status, "
                "verified = excluded.verified, verified_hash = excluded.verified_hash, error = excluded.error, "
                "run_id = excluded.run_id, updated_at = excluded.updated_at, sha256 = excluded.sha256, "
                "source_path = excluded.source_path",
                (doc_id, source_path, dest, category, sha256, copy_status, verified, verified_hash, error, run_id, utc_now()),
            )
            self._update(conn, doc_id, {"destination_path": destination_path, "copy_status": copy_status,
                                        "copy_verified_hash": verified_hash if verified else None})
            self._log(conn, doc_id, None, f"copy:{copy_status}", error or "")

    def manifest(self) -> list[dict]:
        return self.query("SELECT * FROM copy_manifest ORDER BY id")

    def get_full_text(self, doc_id: int) -> str | None:
        """Stored text with '[page n]' markers, or None if text storage was never enabled for this document."""
        pages = self.get_page_texts(doc_id)
        if pages:
            return "\n\n".join(f"[page {p['page_no']}]\n{p['text']}" for p in pages)
        rows = self.query("SELECT full_text FROM document_text WHERE document_id = ?", (doc_id,))  # legacy rows
        return rows[0]["full_text"] if rows else None
