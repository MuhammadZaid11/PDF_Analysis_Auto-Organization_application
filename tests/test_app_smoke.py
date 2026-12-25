"""Drives the real dashboard headlessly (Streamlit AppTest) against synthetic PDFs in temp folders."""
import json
import time

import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest

from src.config import PROJECT_DIR
from src.database import Database
from tests.conftest import make_pdf, write_rules

TENDER = "This notice invites a tender for road construction works under the program."
PAGES = ["Overview", "Keyword Management", "Folder Configuration", "Document Inventory", "Processing Jobs",
         "Document Explorer", "Classification Review", "Copy Management", "Reports", "Application Settings"]


class Env:
    def __init__(self, tmp_path, monkeypatch):
        self.root = tmp_path
        self.source = tmp_path / "source"
        for i in range(3):
            make_pdf(self.source / f"d{i}.pdf", [TENDER + f" number {i}"])
        self.rules = write_rules(tmp_path / "rules.json")
        self.settings_file = tmp_path / "data" / "app_settings.json"
        self.db_path = tmp_path / "db" / "t.db"
        env = tmp_path / ".env"
        env.write_text(
            f"PDF_SOURCE_DIR={self.source.as_posix()}\nPDF_OUTPUT_DIR={(tmp_path / 'out').as_posix()}\n"
            f"WORD_ANALYSIS_FILE={self.rules.as_posix()}\nDATABASE_PATH={self.db_path.as_posix()}\n"
            f"REPORT_DIR={(tmp_path / 'reports').as_posix()}\nLOG_DIR={(tmp_path / 'logs').as_posix()}\n", encoding="utf-8")
        monkeypatch.setenv("SDPMS_ENV_FILE", str(env))
        monkeypatch.setenv("SDPMS_SETTINGS_FILE", str(self.settings_file))
        self.restart()

    def restart(self):
        """Fresh process-like state: caches cleared, new app session."""
        st.cache_resource.clear()
        st.cache_data.clear()
        self.at = AppTest.from_file(str(PROJECT_DIR / "app.py"), default_timeout=30)
        self.at.run()
        return self.at

    def goto(self, page):
        self.at.sidebar.radio[0].set_value(page).run()
        assert not self.at.exception, [e.value for e in self.at.exception]
        return self.at

    def db(self):
        return Database(self.db_path)

    def wait_for(self, cond, label):
        for _ in range(150):
            if cond():
                return
            time.sleep(0.2)
        db = self.db()
        failed = [(d["file_name"], d["error_details"]) for d in db.list_documents(processing_status="failed")]
        jobs = [(j["status"], j["processed"], j["failed"], j["message"]) for j in db.list_jobs(3)]
        raise AssertionError(f"timeout waiting for {label}: stats={db.stats()} failed_docs={failed} jobs={jobs}")


def find(elements, label):
    matches = [e for e in elements if e.label.startswith(label)]
    assert matches, f"no element starting with {label!r}; have {[e.label for e in elements]}"
    return matches[0]


@pytest.fixture
def env(tmp_path, monkeypatch):
    return Env(tmp_path, monkeypatch)


def test_every_page_renders_and_nothing_runs_on_startup(env):
    assert not env.at.exception, [e.value for e in env.at.exception]
    assert [r for r in env.at.sidebar.radio[0].options] == PAGES
    for page in PAGES:
        env.goto(page)
    assert not (env.root / "out").exists() and not (env.root / "reports").exists()   # nothing created on its own
    assert env.db().stats()["total"] == 0 and env.db().stats()["processed"] == 0       # nothing scanned or processed


def test_inventory_refresh_only_counts_then_custom_number_job(env):
    env.goto("Document Inventory")
    find(env.at.button, "🔄 Refresh Inventory").click().run()
    assert not env.at.exception, [e.value for e in env.at.exception]
    stats = env.db().stats()
    assert (stats["total"], stats["processed"]) == (3, 0)          # counted, but no PDF was processed

    env.goto("Processing Jobs")
    find(env.at.selectbox, "Documents to process").select("Custom number of PDFs").run()
    find(env.at.number_input, "How many PDFs?").set_value(2).run()
    assert find(env.at.metric, "Will be processed").value == "2"
    assert env.db().stats()["processed"] == 0                     # the plan alone never starts a job
    find(env.at.button, "▶ Start job").click().run()
    env.wait_for(lambda: env.db().stats()["processed"] == 2, "custom job")
    time.sleep(0.5)
    env.goto("Processing Jobs")
    assert env.db().stats()["processed"] == 2
    job = env.db().list_jobs()[0]
    assert job["status"] == "completed" and job["planned"] == 2 and job["config_hash"]


def test_copy_needs_explicit_confirmation_and_preserves_sources(env):
    from src.pdf_inventory import sha256_file
    before = {p.name: sha256_file(p) for p in env.source.glob("*.pdf")}
    env.goto("Document Inventory")
    find(env.at.button, "🔄 Refresh Inventory").click().run()
    env.goto("Processing Jobs")
    find(env.at.button, "▶ Start job").click().run()                # default choice: first 20 PDFs
    env.wait_for(lambda: env.db().stats()["processed"] == 3, "job")
    time.sleep(0.5)

    env.goto("Copy Management")
    assert not (env.root / "out").exists()
    find(env.at.button, "1️⃣ Generate dry-run preview").click().run()
    assert not (env.root / "out").exists()                           # dry run creates nothing
    assert find(env.at.button, "3️⃣ Start copying").disabled          # locked by default
    env.at.toggle[0].set_value(True).run()
    assert find(env.at.button, "3️⃣ Start copying").disabled          # still needs the typed confirmation
    find(env.at.text_input, "Type COPY to confirm").set_value("copy please").run()
    assert find(env.at.button, "3️⃣ Start copying").disabled
    find(env.at.text_input, "Type COPY to confirm").set_value("COPY").run()
    assert not find(env.at.button, "3️⃣ Start copying").disabled
    find(env.at.button, "3️⃣ Start copying").click().run()
    env.wait_for(lambda: env.db().stats()["copied"] == 3, "copy")
    assert sorted(p.name for p in (env.root / "out" / "PROCUREMENT").glob("*.pdf")) == ["d0.pdf", "d1.pdf", "d2.pdf"]
    assert {p.name: sha256_file(p) for p in env.source.glob("*.pdf")} == before

    # reconciliation panel: clean first, then reports a copy that vanished (read-only, nothing is repaired)
    env.goto("Copy Management")
    assert any("No reconciliation" in i.value for i in env.at.info)
    find(env.at.button, "Run quick reconciliation").click().run()
    assert any("No inconsistencies" in s.value for s in env.at.success), (
        [m.value for m in env.at.markdown], [e.value for e in env.at.exception], [w.value for w in env.at.warning],
        [d.value.to_dict("records") for d in env.at.dataframe][-1:], env.db().list_jobs(2))
    (env.root / "out" / "PROCUREMENT" / "d0.pdf").unlink()
    find(env.at.button, "Run quick reconciliation").click().run()
    assert any("destination_missing" in m.value for m in env.at.markdown)
    assert not (env.root / "out" / "PROCUREMENT" / "d0.pdf").exists()
    assert {p.name: sha256_file(p) for p in env.source.glob("*.pdf")} == before


def test_folder_configuration_persists_across_restart_and_warns_on_source_switch(env):
    new_source = env.root / "other_source"
    make_pdf(new_source / "x.pdf", [TENDER])
    env.goto("Document Inventory")
    find(env.at.button, "🔄 Refresh Inventory").click().run()       # 3 known documents in the old source

    env.goto("Folder Configuration")
    assert any("3 PDF file(s)" in s.value for s in env.at.success)    # discoverable count shown
    find(env.at.text_input, "Source PDF folder").set_value(str(new_source)).run()
    assert any("Switching the source folder" in w.value for w in env.at.warning)
    assert find(env.at.button, "💾 Save folder configuration").disabled   # needs explicit acknowledgement
    find(env.at.checkbox, "I understand and want to switch the source folder").check().run()
    find(env.at.button, "💾 Save folder configuration").click().run()
    assert not env.at.exception, [e.value for e in env.at.exception]
    assert json.loads(env.settings_file.read_text(encoding="utf-8"))["paths"]["source_dir"] == str(new_source.resolve())

    env.restart()                                                      # application restart
    env.goto("Folder Configuration")
    assert find(env.at.text_input, "Source PDF folder").value == str(new_source.resolve())
    env.goto("Document Inventory")
    find(env.at.button, "🔄 Refresh Inventory").click().run()
    stats = env.db().stats()
    assert stats["total"] == 1 and stats["missing"] == 3              # old results kept but no longer counted


def test_folder_configuration_rejects_unsafe_output_and_missing_source(env):
    env.goto("Folder Configuration")
    find(env.at.text_input, "Output folder").set_value(str(env.source / "copies")).run()
    assert any("must not be the source folder or inside it" in e.value for e in env.at.error)
    assert find(env.at.button, "💾 Save folder configuration").disabled
    find(env.at.text_input, "Source PDF folder").set_value(str(env.root / "does_not_exist")).run()
    assert any("Source folder does not exist" in e.value for e in env.at.error)
    assert not env.settings_file.exists()                              # nothing saved


def test_keyword_management_add_category_and_keywords_and_save(env):
    env.goto("Keyword Management")
    find(env.at.text_input, "Name (letters").set_value("LEGAL")   # no rerun before submitting a form
    find(env.at.button, "Add category").click().run()
    assert any("LEGAL" in i.value for i in env.at.info)
    find(env.at.text_area, "Add several keywords").set_value("court order\nlegal notice\ncourt order").run()
    find(env.at.button, "Add these keywords").click().run()
    assert any("Skipped 1 duplicate" in w.value for w in env.at.warning)
    assert env.rules.read_text(encoding="utf-8").count("LEGAL") == 0       # draft only, not saved yet
    find(env.at.button, "💾 Save changes").click().run()
    assert not env.at.exception, [e.value for e in env.at.exception]
    saved = json.loads(env.rules.read_text(encoding="utf-8"))
    assert saved["categories"]["LEGAL"]["keywords"] == ["court order", "legal notice"]
    assert list(saved["categories"])[-2:] == ["REVIEW_REQUIRED", "PROCESSING_ERROR"]
    assert any("Saved rules version" in s.value for s in env.at.success)

    env.restart()                                                           # persists across restart
    env.goto("Keyword Management")
    assert "LEGAL" in find(env.at.selectbox, "Category").options


def test_new_rules_apply_to_next_job_and_report_stale_documents(env):
    env.goto("Document Inventory")
    find(env.at.button, "🔄 Refresh Inventory").click().run()
    env.goto("Processing Jobs")
    find(env.at.button, "▶ Start job").click().run()
    env.wait_for(lambda: env.db().stats()["processed"] == 3, "job")
    time.sleep(0.5)
    old_hash = env.db().list_jobs()[0]["config_hash"]
    env.goto("Keyword Management")
    find(env.at.text_area, "Add several keywords").set_value("auction").run()
    find(env.at.button, "Add these keywords").click().run()
    find(env.at.button, "💾 Save changes").click().run()
    assert any("analyzed with older rules" in w.value for w in env.at.warning)
    assert env.db().stats()["processed"] == 3                               # nothing deleted or reset by saving
    env.goto("Processing Jobs")
    find(env.at.button, "Re-analyze 3 document(s)").click().run()
    env.wait_for(lambda: len(env.db().list_jobs()) == 2 and env.db().list_jobs()[0]["status"] == "completed", "re-analysis")
    assert env.db().list_jobs()[0]["config_hash"] != old_hash


def test_broken_rules_file_shows_recovery_and_is_not_overwritten(env):
    env.rules.write_text("{ broken", encoding="utf-8")
    env.restart()
    env.goto("Keyword Management")
    assert any("cannot be used" in e.value for e in env.at.error)
    assert any("Recovery options" in s.value for s in env.at.subheader)
    env.goto("Processing Jobs")
    assert any("needs valid keyword rules" in e.value for e in env.at.error)
    env.goto("Folder Configuration")                                        # folder setup still reachable
    assert not env.at.exception
    assert env.rules.read_text(encoding="utf-8") == "{ broken"              # never silently replaced


def test_malformed_saved_settings_show_recovery_and_are_not_overwritten(env):
    env.settings_file.parent.mkdir(parents=True, exist_ok=True)
    env.settings_file.write_text("{ nope", encoding="utf-8")
    env.restart()
    assert any("will not guess" in e.value for e in env.at.error)
    assert env.settings_file.read_text(encoding="utf-8") == "{ nope"


# ------------------------------------------------------------------ Document Explorer
def _analyze_all(env):
    env.goto("Document Inventory")
    find(env.at.button, "🔄 Refresh Inventory").click().run()
    env.goto("Processing Jobs")
    find(env.at.button, "▶ Start job").click().run()
    env.wait_for(lambda: env.db().stats()["processed"] == 3, "job")
    time.sleep(0.5)


def _search(env, **values):
    """Fill the Explorer filter form and submit (no .run() between setting values and clicking)."""
    for label, value in values.items():
        element = {"name": ("text_input", "File name, path"), "text": ("text_input", "Text to find"),
                   "scope": ("radio", "Search the text in"), "exact": ("checkbox", "Exact phrase")}[label]
        find(getattr(env.at, element[0]), element[1]).set_value(value)
    find(env.at.button, "🔎 Search").click().run()
    assert not env.at.exception, [e.value for e in env.at.exception]


def test_explorer_empty_state_before_inventory(env):
    env.goto("Document Explorer")
    assert any("no documents yet" in i.value for i in env.at.info)


def test_explorer_filters_inspect_and_preview_without_touching_sources(env):
    from src.pdf_inventory import sha256_file
    before = {p.name: sha256_file(p) for p in env.source.glob("*.pdf")}
    _analyze_all(env)
    env.goto("Document Explorer")
    _search(env, name="d1")
    assert any("**1**" in m.value and "document(s)" in m.value for m in env.at.markdown)
    pick = find(env.at.selectbox, "Inspect a document")
    assert len(pick.options) == 2                                    # placeholder + 1 result
    pick.select(pick.options[1]).run()
    assert not env.at.exception, [e.value for e in env.at.exception]
    assert any(h.value == "d1.pdf" for h in env.at.subheader)        # detail panel
    assert any("highlight(s)" in c.value for c in env.at.caption)    # preview rendered with highlights
    assert {p.name: sha256_file(p) for p in env.source.glob("*.pdf")} == before


def test_explorer_text_search_in_evidence_and_no_result_message(env):
    _analyze_all(env)
    env.goto("Document Explorer")
    _search(env, text="road construction")
    assert any("**3**" in m.value for m in env.at.markdown)
    pick = find(env.at.selectbox, "Inspect a document")
    pick.select(pick.options[1]).run()
    tab_labels = [t.label for t in env.at.tabs]
    assert "Search matches" in tab_labels and "Classification" in tab_labels and "Review history" in tab_labels
    _search(env, text="no such words anywhere")
    assert any("No documents match" in w.value for w in env.at.warning)
    _search(env, text="---")
    assert any("at least one letter or number" in i.value for i in env.at.info)


def test_explorer_stored_text_search_explains_when_text_is_not_stored(env):
    _analyze_all(env)
    env.goto("Document Explorer")
    _search(env, text="tender", scope="Stored page text")
    shown = {"info": [i.value for i in env.at.info], "warning": [w.value for w in env.at.warning],
             "markdown": [m.value for m in env.at.markdown][:8], "stats": env.db().stats()["processed"]}
    assert any("No page text has been stored" in i.value for i in env.at.info), shown


def test_explorer_live_pdf_search_reads_pdfs_for_this_search_only(env):
    _analyze_all(env)
    env.goto("Document Explorer")
    _search(env, text="notice invites", scope="Inside the PDFs now (slow)", exact=True)
    assert any("**3**" in m.value for m in env.at.markdown)
    assert any("Read 3 PDF" in c.value for c in env.at.caption)
    assert env.db().count_indexed_documents() == 0                   # nothing was stored


def test_explorer_rejects_inverted_date_range(env):
    import datetime
    _analyze_all(env)
    env.goto("Document Explorer")
    find(env.at.date_input, "File modified from").set_value(datetime.date(2025, 5, 2))
    find(env.at.date_input, "File modified to").set_value(datetime.date(2025, 5, 1))
    find(env.at.button, "🔎 Search").click().run()
    assert any("start date is after the end date" in e.value for e in env.at.error)


def test_snippet_rendering_escapes_markdown_from_documents():
    from ui.common import md_snippet, plain_snippet
    out = md_snippet("a *bold* [[hit_1]] :red[x] <b>")
    assert ":orange-background[hit\\_1]" in out and "\\*bold\\*" in out and "\\:red" in out and "\\<b\\>" in out
    assert plain_snippet("a [[hit]] b") == "a hit b"
    assert md_snippet("") == ""


# ------------------------------------------------------------------ Classification Review
def _analyze_with_unclear_document(env):
    make_pdf(env.source / "unclear.pdf", ["Minutes of a meeting about nothing in particular. " * 3])
    env.goto("Document Inventory")
    find(env.at.button, "🔄 Refresh Inventory").click().run()
    env.goto("Processing Jobs")
    find(env.at.button, "▶ Start job").click().run()
    env.wait_for(lambda: env.db().stats()["processed"] == 4, "job")
    time.sleep(0.5)


def _open_unclear_in_queue(env):
    env.goto("Classification Review")
    pick = find(env.at.selectbox, "Document to review")
    pick.select(next(o for o in pick.options if "unclear.pdf" in o)).run()
    assert not env.at.exception, [e.value for e in env.at.exception]


def test_review_queue_requires_a_name_then_records_decision_and_keeps_automated_result(env):
    _analyze_with_unclear_document(env)
    env.goto("Classification Review")
    assert any("**1**" in m.value and "waiting for a human decision" in m.value for m in env.at.markdown)
    _open_unclear_in_queue(env)
    assert find(env.at.button, "Save decision").disabled                       # nobody identified yet
    find(env.at.text_input, "Your name").set_value("Ana").run()
    _open_unclear_in_queue(env)
    find(env.at.button, "Save decision").click().run()                         # no decision chosen
    assert any("Choose a decision first" in e.value for e in env.at.error)
    find(env.at.radio, "Decision").set_value("not_relevant")
    find(env.at.button, "Save decision").click().run()
    assert not env.at.exception, [e.value for e in env.at.exception]
    doc = next(d for d in env.db().list_documents() if d["file_name"] == "unclear.pdf")
    assert doc["review_status"] == "not_relevant" and doc["primary_category"] == "REVIEW_REQUIRED"   # automated kept
    event = env.db().reviews_for(doc["id"])[0]
    assert event["reviewer"] == "Ana" and event["config_hash"] and event["action"] == "decision"
    assert any("Nothing to review" in s.value for s in env.at.success)


def test_authorized_reviewer_list_restricts_who_can_decide(env):
    _analyze_with_unclear_document(env)
    env.goto("Application Settings")
    find(env.at.text_area, "Authorized reviewers").set_value("Ana\nBilal")
    find(env.at.button, "💾 Save settings").click().run()
    assert not env.at.exception, [e.value for e in env.at.exception]
    assert json.loads(env.settings_file.read_text(encoding="utf-8"))["settings"]["authorized_reviewers"] == "Ana\nBilal"
    env.restart()
    env.goto("Classification Review")
    who = find(env.at.selectbox, "Reviewer")
    assert [o for o in who.options if "choose" not in o] == ["Ana", "Bilal"]
    _open_unclear_in_queue(env)
    assert find(env.at.button, "Save decision").disabled                       # must pick a listed name
    find(env.at.selectbox, "Reviewer").select("Bilal").run()
    _open_unclear_in_queue(env)
    find(env.at.radio, "Decision").set_value("uncertain")
    find(env.at.button, "Save decision").click().run()
    doc = next(d for d in env.db().list_documents() if d["file_name"] == "unclear.pdf")
    assert doc["review_status"] == "uncertain" and env.db().reviews_for(doc["id"])[0]["reviewer"] == "Bilal"


def test_history_shows_events_and_undo_needs_confirmation(env):
    _analyze_with_unclear_document(env)
    env.goto("Classification Review")
    find(env.at.text_input, "Your name").set_value("Ana").run()
    _open_unclear_in_queue(env)
    find(env.at.radio, "Decision").set_value("relevant")
    find(env.at.button, "Save decision").click().run()
    doc = next(d for d in env.db().list_documents() if d["file_name"] == "unclear.pdf")
    assert doc["review_status"] == "relevant"
    env.goto("Classification Review")
    find(env.at.text_input, "Your name").set_value("Ana").run()
    pick = find(env.at.selectbox, "Decision")
    pick.select(next(o for o in pick.options if "unclear.pdf" in o)).run()
    find(env.at.button, "↩ Undo decision").click().run()                       # box not ticked
    assert any("Tick the confirmation box" in e.value for e in env.at.error)
    assert env.db().get_document(doc["id"])["review_status"] == "relevant"
    find(env.at.checkbox, "Yes, undo this decision").check()
    find(env.at.button, "↩ Undo decision").click().run()
    assert not env.at.exception, [e.value for e in env.at.exception]
    back = env.db().get_document(doc["id"])
    assert back["review_status"] == "pending"
    assert [e["action"] for e in env.db().reviews_for(doc["id"])] == ["undo", "decision"]


def test_rule_insights_show_reviewed_sample_with_caveat(env):
    _analyze_with_unclear_document(env)
    env.goto("Classification Review")
    assert any("Insights appear after people have decided" in i.value for i in env.at.info)
    find(env.at.text_input, "Your name").set_value("Ana").run()
    _open_unclear_in_queue(env)
    find(env.at.radio, "Decision").set_value("not_relevant")
    find(env.at.button, "Save decision").click().run()
    env.goto("Classification Review")
    assert any("not the accuracy" in w.value for w in env.at.warning)
    assert find(env.at.metric, "Documents decided by people").value == "1"


def test_settings_page_can_delete_stored_page_text_only_after_confirmation(env):
    env.goto("Application Settings")
    find(env.at.checkbox, "Store page text for search").check()
    find(env.at.button, "💾 Save settings").click().run()
    _analyze_all(env)
    assert env.db().count_indexed_documents() == 3
    env.goto("Application Settings")
    assert find(env.at.button, "Delete stored page text").disabled
    find(env.at.checkbox, "Yes, delete all stored page text").check().run()
    find(env.at.button, "Delete stored page text").click().run()
    assert env.db().count_indexed_documents() == 0
    assert env.db().stats()["processed"] == 3                                   # results are untouched


# ------------------------------------------------------------------ OCR page (fake Tesseract; real Tesseract is not required)
def _enable_ocr(env, languages="eng"):
    env.settings_file.parent.mkdir(parents=True, exist_ok=True)
    env.settings_file.write_text(json.dumps({"settings": {"ocr_enabled": True, "ocr_languages": languages}}), encoding="utf-8")
    env.restart()


def _scanned_document(env):
    from tests.conftest import make_image_pdf
    make_image_pdf(env.source / "scan.pdf")
    env.goto("Document Inventory")
    find(env.at.button, "🔄 Refresh Inventory").click().run()
    env.goto("Processing Jobs")
    find(env.at.button, "▶ Start job").click().run()
    env.wait_for(lambda: env.db().stats()["processed"] == 4, "job")
    time.sleep(0.5)


def test_ocr_is_off_by_default_and_explained(env):
    env.goto("Processing Jobs")
    assert any("OCR is disabled" in i.value for i in env.at.info)
    assert not [b for b in env.at.button if b.label.startswith("Run OCR")]


def test_ocr_is_blocked_when_tesseract_is_missing(env, monkeypatch):
    from src import pdf_extractor as px
    monkeypatch.setattr(px, "find_tesseract", lambda cmd="": None)
    _enable_ocr(env)
    env.goto("Processing Jobs")
    assert any("Tesseract was not found" in e.value for e in env.at.error)
    assert find(env.at.button, "Run OCR on").disabled


def test_ocr_is_blocked_for_a_language_whose_data_is_not_installed(env, monkeypatch):
    from src import pdf_extractor as px
    from tests.test_pipeline_ocr import FakeTesseract
    monkeypatch.setattr(px, "find_tesseract", lambda cmd="": "C:/fake/tesseract.exe")
    monkeypatch.setattr(px, "_run_hidden", FakeTesseract(installed=("eng", "osd")))
    _enable_ocr(env, "eng+urd")
    env.goto("Processing Jobs")
    assert any("missing: urd" in e.value for e in env.at.error)
    assert find(env.at.button, "Run OCR on").disabled
    table = [t for t in env.at.table if "language data installed" in list(t.value.columns)][0]
    assert table.value.loc["urd", "language data installed"] == "NO" and table.value.loc["eng", "language data installed"] == "yes"


def test_ocr_runs_only_after_confirmation_then_is_not_offered_again(env, monkeypatch):
    from src import pdf_extractor as px
    from tests.test_pipeline_ocr import FakeTesseract
    tess = FakeTesseract(page_text=lambda page: TENDER + " scanned page")
    monkeypatch.setattr(px, "find_tesseract", lambda cmd="": "C:/fake/tesseract.exe")
    monkeypatch.setattr(px, "_run_hidden", tess)
    _enable_ocr(env)
    _scanned_document(env)
    scan = next(d for d in env.db().list_documents() if d["file_name"] == "scan.pdf")
    assert scan["ocr_status"] == "recommended" and tess.calls == 0           # analysis alone never OCRs
    env.goto("Processing Jobs")
    assert find(env.at.button, "Run OCR on 1").disabled                      # needs the confirmation tick
    find(env.at.checkbox, "I confirm I want to run OCR").check().run()
    find(env.at.button, "Run OCR on 1").click().run()
    env.wait_for(lambda: next(d for d in env.db().list_documents() if d["file_name"] == "scan.pdf")["ocr_status"] == "ok", "ocr")
    time.sleep(0.5)
    done = next(d for d in env.db().list_documents() if d["file_name"] == "scan.pdf")
    assert done["text_source"] == "ocr" and done["ocr_languages"] == "eng" and done["ocr_duration_ms"] is not None
    assert tess.calls >= 1
    env.goto("Processing Jobs")
    assert any("Recent OCR results" in m.value for m in env.at.markdown)
    assert find(env.at.button, "Run OCR on 0").disabled                      # already done: not offered again
    calls = tess.calls
    env.goto("Processing Jobs")
    assert tess.calls == calls


def test_a_second_start_click_does_not_start_a_second_job(env):
    from ui.common import get_jobs, start_job
    _analyze_all(env)
    jobs = get_jobs()
    release = __import__("threading").Event()

    class FakeCtx:
        pass
    ctx = FakeCtx()
    ctx.jobs = jobs
    jobs.start("first", lambda stop, progress: release.wait(5))
    try:
        env.goto("Processing Jobs")
        assert find(env.at.button, "▶ Start job").disabled                   # disabled while another task runs
        assert start_job(ctx, "second", lambda stop, progress: None) is False
    finally:
        release.set()
