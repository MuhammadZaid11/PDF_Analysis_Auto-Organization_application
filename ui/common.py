"""Shared dashboard pieces: context, background job manager, small widgets."""
from __future__ import annotations

import atexit
import json
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import pandas as pd
import streamlit as st

from src.config import AnalysisConfig, ConfigError, Settings, load_settings
from src.database import Database
from src.pdf_inventory import discover_pdfs
from src.pdf_preview import UnsafePathError, open_in_default_viewer, resolve_document_path
from src.processor import Processor


@dataclass
class Ctx:
    base_settings: Settings          # defaults from .env
    settings: Settings               # .env defaults + values saved from the dashboard
    analysis: AnalysisConfig | None  # None when word_analysis.json is missing/invalid
    analysis_problems: list[str]
    db: Database
    jobs: "JobManager"
    store_path: Path


class JobBusy(RuntimeError):
    """A task is already running in this application."""


class JobManager:
    """Runs one long task (analysis, hashing, OCR or copying) in a background thread.

    * Starting is serialised by a lock, so a double click or two browser tabs cannot start two tasks.
    * The manager lives for the whole server process (not per page), so refreshing the page never restarts a task.
    * On interpreter exit a running task is asked to stop after the current file so its progress is saved.
    """

    def __init__(self) -> None:
        self.thread: threading.Thread | None = None
        self.stop_event = threading.Event()
        self._lock = threading.Lock()
        self.state: dict = self._idle_state()
        atexit.register(self.shutdown)

    @staticmethod
    def _idle_state() -> dict:
        return {"kind": "", "running": False, "done": 0, "total": 0, "current": "", "result": None, "error": None,
                "job_id": None, "started_at": None, "finished_at": None}

    @property
    def running(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    def shutdown(self, timeout: float = 20.0) -> None:
        """Ask a running task to stop after its current file and wait briefly (progress is saved per document)."""
        if self.running:
            self.stop_event.set()
            self.thread.join(timeout)

    def start(self, kind: str, target) -> None:
        """`target(stop_event, progress_callback)` runs in the background. It must not use st.* calls.
        Raises JobBusy if a task is already running."""
        with self._lock:
            if self.running:
                raise JobBusy(f"Another task is already running ({self.state['kind']}).")
            self.stop_event.clear()
            self.state = {**self._idle_state(), "kind": kind, "running": True, "started_at": time.time()}

            def progress(done: int, total: int, current: str) -> None:
                self.state.update(done=done, total=total, current=current)

            def runner() -> None:
                try:
                    result = target(self.stop_event, progress)
                    self.state["job_id"] = getattr(result, "job_id", None)
                    self.state["result"] = str(result)
                except ConfigError as exc:
                    self.state["error"] = str(exc)
                except Exception as exc:  # noqa: BLE001
                    self.state["error"] = f"{type(exc).__name__}: {exc}"
                finally:
                    self.state["finished_at"] = time.time()
                    self.state["running"] = False

            self.thread = threading.Thread(target=runner, daemon=True)
            self.thread.start()


def start_job(ctx: "Ctx", kind: str, target) -> bool:
    """Start a background task from the UI. Returns False (with a warning) instead of raising if one is running."""
    try:
        ctx.jobs.start(kind, target)
    except JobBusy as exc:
        st.warning(f"{exc} Wait for it to finish or stop it first.")
        return False
    return True


@st.cache_resource
def get_jobs() -> JobManager:
    return JobManager()


@st.cache_resource
def get_db(path: str) -> Database:
    return Database(path)


@st.cache_resource
def get_base_settings(env_file: str) -> Settings:
    return load_settings(env_file=env_file or None)


# ------------------------------------------------------------------ messages
def flash(level: str, message: str) -> None:
    """Queue a message that survives the next rerun (success / info / warning / error)."""
    st.session_state.setdefault("_flash", []).append((level, message))


def show_flash() -> None:
    for level, message in st.session_state.pop("_flash", []):
        getattr(st, level)(message)


def block_if_running(ctx: Ctx, action: str) -> bool:
    """True (and a warning) if a job is running, so settings are not changed under it."""
    if ctx.jobs.running:
        st.warning(f"A task is running ({ctx.jobs.state['kind']}). Wait for it to finish or stop it before {action}.")
        return True
    return False


def make_processor(ctx: Ctx) -> Processor:
    """Build the processor in the main thread; it keeps this rules version for the whole job."""
    if ctx.analysis is None:
        raise ConfigError(ctx.analysis_problems)
    return Processor(ctx.settings, ctx.analysis, ctx.db)


def loads(value: str | None) -> list | dict:
    try:
        return json.loads(value) if value else []
    except ValueError:
        return []


# ------------------------------------------------------------------ discoverable PDF count
@st.cache_data(ttl=300, show_spinner=False)
def count_discoverable(source: str, excludes: tuple[str, ...]) -> int:
    return len(discover_pdfs(source, excludes))


# ------------------------------------------------------------------ job status (shown in the sidebar)
def _duration(seconds: float) -> str:
    seconds = int(max(seconds, 0))
    return f"{seconds // 60}m {seconds % 60:02d}s" if seconds >= 60 else f"{seconds}s"


@st.fragment(run_every=2)
def job_status_panel(jobs: JobManager, db: Database) -> None:
    state = jobs.state
    was_running = st.session_state.get("_job_was_running", False)
    if state["running"]:
        st.session_state["_job_was_running"] = True
        total = state["total"] or 1
        st.progress(min(state["done"] / total, 1.0), text=f"{state['kind']}: {state['done']}/{state['total']}")
        elapsed = time.time() - (state["started_at"] or time.time())
        rate = state["done"] / elapsed * 60 if elapsed > 0 and state["done"] else 0
        line = f"elapsed {_duration(elapsed)}"
        if rate:
            line += f" · {rate:.0f} documents/min"
            if state["done"] >= 3 and state["total"] > state["done"]:
                line += f" · about {_duration((state['total'] - state['done']) / rate * 60)} left (estimate)"
        st.caption(line)
        st.caption(str(state["current"])[:60])
        if st.button("⏹ Stop after current file", key="stop_job"):
            jobs.stop_event.set()
            st.info("Stopping after the current file - progress is saved.")
    elif was_running:
        st.session_state["_job_was_running"] = False
        st.rerun()  # refresh all pages with the final numbers
    elif state["error"]:
        st.error(f"{state['kind']} failed: {state['error']}")
        st.caption("Documents finished before the failure were saved. Fix the cause and start again to resume.")
    elif state["result"] is not None:
        _show_final_state(state, db)
    else:
        st.caption("No task running.")


def _show_final_state(state: dict, db: Database) -> None:
    """Report how the last task ended using the job record in the database, not an assumption."""
    kind, result = state["kind"], str(state["result"])[:300]
    rows = db.query("SELECT status, processed, failed FROM jobs WHERE id = ?", (state["job_id"],)) if state["job_id"] else []
    if not rows:
        st.info(f"Last task ({kind}) ended.")
        st.caption(result)
        return
    status = rows[0]["status"]
    if status == "completed":
        (st.success if not rows[0]["failed"] else st.warning)(
            f"Last task ({kind}) completed: {rows[0]['processed']} processed, {rows[0]['failed']} failed.")
    elif status == "stopped":
        st.warning(f"Last task ({kind}) was stopped early after {rows[0]['processed']} document(s). Start it again to resume.")
    elif status == "running":
        st.info(f"Last task ({kind}): the final state has not been recorded yet.")
    else:
        st.error(f"Last task ({kind}) ended with status '{status}'.")
    st.caption(result)


# ------------------------------------------------------------------ documents
def document_table(rows: list[dict], key: str, multi: bool = False):
    """Show documents and return the selected row(s)."""
    if not rows:
        st.info("No documents match.")
        return [] if multi else None
    frame = pd.DataFrame(rows)
    view = frame[["id", "file_name", "final_category", "primary_category", "classification_score",
                  "extraction_status", "ocr_status", "review_status", "duplicate_status", "copy_status",
                  "relative_path"]].rename(columns={"primary_category": "automated_category"})
    event = st.dataframe(view, hide_index=True, width="stretch", key=key, on_select="rerun",
                         selection_mode="multi-row" if multi else "single-row", height=360)
    picked = [rows[i] for i in event.selection.rows]
    return picked if multi else (picked[0] if picked else None)


def open_pdf_button(ctx: Ctx, doc_id: int, key: str) -> None:
    """Open a document in the system PDF viewer. Takes a document id: the path comes from the database and is
    checked to be a .pdf inside the configured source folder, so no user-supplied path is ever opened."""
    if not st.button("Open PDF in default viewer", key=key):
        return
    try:
        path = resolve_document_path(ctx.db, doc_id, ctx.settings.source_dir)
    except UnsafePathError as exc:
        st.error(str(exc))
        return
    ok, message = open_in_default_viewer(path)
    (st.success if ok else st.error)(message)


_MD_SPECIAL = re.compile(r"([\\`*_{}\[\]()#+!|<>~$:\-.])")


def md_escape(text: str) -> str:
    """Neutralise Markdown (and Streamlit colour directives) in text that comes from a document."""
    return _MD_SPECIAL.sub(r"\\\1", text or "")


def md_snippet(snippet: str) -> str:
    """Render a search snippet: the [[hit]] markers become a highlight, everything else is plain text."""
    out: list[str] = []
    for i, part in enumerate(re.split(r"\[\[(.*?)\]\]", snippet or "", flags=re.DOTALL)):
        if not part:
            continue
        out.append(f":orange-background[{md_escape(part)}]" if i % 2 else md_escape(part))
    return "".join(out)


def plain_snippet(snippet: str) -> str:
    return (snippet or "").replace("[[", "").replace("]]", "")


def format_mtime(value: float | None) -> str:
    return datetime.fromtimestamp(value).strftime("%Y-%m-%d %H:%M") if value else ""


def show_document_detail(ctx: Ctx, doc: dict) -> None:
    st.subheader(doc["file_name"])
    c1, c2, c3 = st.columns(3)
    c1.metric("Final category", doc.get("final_category") or doc["primary_category"] or "-")
    c2.metric("Automated category", doc["primary_category"] or "-")
    c3.metric("Rule-based score", doc["classification_score"] if doc["classification_score"] is not None else "-")
    st.caption("Scores are rule-based rankings, not calibrated probabilities.")
    st.write(f"**Reason:** {doc['classification_reason'] or '-'}")
    if doc["error_details"]:
        st.error(doc["error_details"])
    st.write(f"**Matched keywords:** {', '.join(loads(doc['matched_keywords'])) or 'none'}")
    st.write(f"**Matched categories:** {', '.join(loads(doc['matched_categories'])) or 'none'}")
    scores = loads(doc["category_scores"])
    if scores:
        st.write("**Category scores:** " + ", ".join(f"{k}: {v}" for k, v in scores.items()))
    st.write(f"**Evidence pages:** {', '.join(map(str, loads(doc['evidence_pages']))) or '-'}")
    for ev in loads(doc["evidence"]):
        st.info(f"Page {ev['page']} · {ev['category']} · “{ev['keyword']}”\n\n{ev['snippet']}")
    for warning in loads(doc["warnings"]):
        st.warning(warning)
    st.write(f"**Source:** `{doc['source_path']}`")
    st.write(f"**Destination:** `{doc['destination_path'] or 'not copied'}` · copy status: {doc['copy_status']} "
             f"· verified hash: {'yes' if doc['copy_verified_hash'] else 'no'}")
    st.write(f"**SHA-256:** `{doc['sha256'] or 'not computed yet'}` · pages: {doc['page_count']} · extraction: "
             f"{doc['extraction_status']} · OCR: {doc['ocr_status']} · duplicate: {doc['duplicate_status']} · "
             f"rules version used: `{doc['config_hash'] or '-'}`")
    history = ctx.db.reviews_for(doc["id"])
    if history:
        st.write("**Review history (audit trail)**")
        st.dataframe(pd.DataFrame(history).drop(columns=["id", "document_id"]), hide_index=True, width="stretch")


# ------------------------------------------------------------------ classification explanation
STRENGTH_COLOR = {"strong": "green", "weak": "orange", "ambiguous": "orange", "unmatched": "gray", "error": "red"}


def show_decision(strength, rule, primary, score, explanation, details, evidence) -> None:
    """Explain one automated decision: strength, the rule that applied, the evidence and every category's numbers."""
    st.markdown(f"**Result:** `{primary}` · match strength :{STRENGTH_COLOR.get(strength, 'gray')}[**{strength or '-'}**] · "
                f"rule `{rule or '-'}` · rule-based score {score if score is not None else '-'}")
    st.caption("Scores rank categories for one document; they are not probabilities or AI confidence.")
    for sentence in explanation or []:
        st.write(f"- {sentence}")
    cats = (details or {}).get("categories") or {}
    if cats:
        table = pd.DataFrame([{
            "category": name, "score": info.get("score"), "distinct keywords": info.get("distinct_keywords"),
            "required": info.get("required_keywords"), "qualified": info.get("qualified"),
            "penalty": info.get("penalty", 0), "excluded by": info.get("excluded_by") or "",
        } for name, info in cats.items() if info.get("distinct_keywords") or info.get("excluded_by")])
        if not table.empty:
            st.dataframe(table, hide_index=True, width="stretch")
    for ev in evidence or []:
        shown = f" (found as “{ev['matched_text']}”)" if ev.get("matched_text") and ev["matched_text"].lower() != ev["keyword"].lower() else ""
        st.info(f"Page {ev['page']} · {ev['category']} · “{ev['keyword']}”{shown}\n\n{ev['snippet']}")
