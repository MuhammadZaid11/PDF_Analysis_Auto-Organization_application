"""Background job manager: no duplicate starts, honest final state, safe shutdown."""
from __future__ import annotations

import threading
import time

import pytest
from streamlit.testing.v1 import AppTest

from src.config import ConfigError
from src.database import Database
from tests.conftest import make_pdf
from ui.common import JobBusy, JobManager


def wait_until(cond, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


def test_a_second_start_is_refused_while_a_task_runs():
    jm = JobManager()
    release, started = threading.Event(), threading.Event()
    runs = []

    def slow(stop, progress):
        runs.append(1)
        started.set()
        release.wait(5)
        return "done"

    jm.start("first", slow)
    assert started.wait(5)
    with pytest.raises(JobBusy, match="first"):
        jm.start("second", slow)
    release.set()
    assert wait_until(lambda: not jm.running)
    assert runs == [1] and jm.state["result"] == "done" and jm.state["error"] is None and jm.state["finished_at"]
    jm.start("third", lambda stop, progress: "again")            # free again afterwards
    assert wait_until(lambda: jm.state["result"] == "again")


def test_simultaneous_starts_from_many_threads_run_exactly_one_task():
    jm = JobManager()
    release = threading.Event()
    runs, busy = [], []
    barrier = threading.Barrier(8)

    def target(stop, progress):
        runs.append(1)
        release.wait(5)

    def click():
        barrier.wait()
        try:
            jm.start("analysis", target)
        except JobBusy:
            busy.append(1)

    threads = [threading.Thread(target=click) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert wait_until(lambda: len(runs) >= 1)
    release.set()
    assert wait_until(lambda: not jm.running)
    assert len(runs) == 1 and len(busy) == 7


def test_errors_are_captured_and_the_manager_is_reusable():
    jm = JobManager()
    jm.start("x", lambda stop, progress: (_ for _ in ()).throw(ConfigError("rules are broken")))
    assert wait_until(lambda: not jm.state["running"])
    assert "rules are broken" in jm.state["error"] and jm.state["result"] is None
    jm.start("y", lambda stop, progress: (_ for _ in ()).throw(ValueError("boom")))
    assert wait_until(lambda: not jm.state["running"])
    assert jm.state["error"] == "ValueError: boom"


def test_progress_and_job_id_are_recorded(workspace):
    ws = workspace
    for i in range(3):
        make_pdf(ws.source / f"d{i}.pdf", [f"SD-PMS note {i}"])
    ws.processor.scan()
    jm = JobManager()
    jm.start("analysis", lambda stop, progress: ws.processor.run(stop_event=stop, progress=progress))
    assert wait_until(lambda: not jm.state["running"])
    state = jm.state
    assert state["done"] == 3 and state["total"] == 3 and state["job_id"] == ws.db.list_jobs()[0]["id"]
    assert state["started_at"] <= state["finished_at"] and "processed 3" in state["result"]


def test_shutdown_asks_a_running_task_to_stop_and_waits():
    jm = JobManager()
    seen = []

    def loop(stop, progress):
        while not stop.is_set():
            time.sleep(0.01)
        seen.append("stopped cleanly")

    jm.start("long", loop)
    jm.shutdown(timeout=5)
    assert seen == ["stopped cleanly"] and not jm.running


def test_stop_request_ends_a_real_job_as_stopped_not_completed(workspace):
    ws = workspace
    for i in range(6):
        make_pdf(ws.source / f"d{i}.pdf", [f"SD-PMS note {i}"])
    ws.processor.scan()
    jm = JobManager()

    def target(stop, progress):
        def stop_after_two(done, total, current):
            progress(done, total, current)
            if done == 2:
                stop.set()
        return ws.processor.run(stop_event=stop, progress=stop_after_two)

    jm.start("analysis", target)
    assert wait_until(lambda: not jm.state["running"])
    job = ws.db.list_jobs()[0]
    assert job["status"] == "stopped" and job["processed"] == 2
    assert ws.db.stats()["remaining"] == 4


# ------------------------------------------------------------------ the sidebar reports the recorded final state
def _final_state_script(db_path: str, job_id: int | None, kind: str = "analysis"):
    import streamlit as st  # noqa: F401
    from src.database import Database
    from ui.common import _show_final_state
    _show_final_state({"kind": kind, "result": "selected 3, processed 3", "job_id": job_id}, Database(db_path))


@pytest.mark.parametrize("status,processed,failed,expected_kind,needle", [
    ("completed", 3, 0, "success", "completed: 3 processed, 0 failed"),
    ("completed", 3, 1, "warning", "completed: 3 processed, 1 failed"),
    ("stopped", 2, 0, "warning", "stopped early after 2"),
    ("failed", 1, 0, "error", "ended with status 'failed'"),
    ("running", 0, 0, "info", "final state has not been recorded"),
])
def test_final_state_is_read_from_the_job_record(tmp_path, status, processed, failed, expected_kind, needle):
    db = Database(tmp_path / "t.db")
    job = db.create_job(kind="analysis", mode="all", params={}, config_hash="h", source_dir="x", planned=3)
    if status != "running":
        db.finish_job(job, status, processed, failed)
    at = AppTest.from_function(_final_state_script, args=(str(db.path), job)).run()
    assert not at.exception
    shown = getattr(at, expected_kind)
    assert any(needle in e.value for e in shown), [e.value for e in shown]
    from src import database
    database._LOCAL_JOBS.clear()


def test_without_a_job_record_the_panel_does_not_claim_completion(tmp_path):
    db = Database(tmp_path / "t.db")
    for job_id in (None, 999):
        at = AppTest.from_function(_final_state_script, args=(str(db.path), job_id, "copy")).run()
        assert not at.exception and not at.success
        assert any("ended" in i.value for i in at.info)
