"""Document Explorer back end: search, filters, paging, safe open, highlighted preview."""
from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

import pymupdf
import pytest

from src import search as S
from src.config import load_analysis_config
from src.database import Database, department_of
from src.pdf_extractor import parse_pdf_date
from src.pdf_preview import UnsafePathError, highlight_terms, query_words, render_page, resolve_document_path
from tests.conftest import make_pdf


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def corpus(workspace):
    """Six synthetic PDFs in two departments; page text stored so FTS can be used."""
    ws = workspace
    make_pdf(ws.source / "Planning" / "scheme_alpha.pdf",
             ["Cover page of the report", "The SD-PMS scheme needs a PC-I approval.", "Closing remarks only"])
    make_pdf(ws.source / "Planning" / "scheme_beta.pdf", ["SD-PMS and PC-II revisions for the development scheme."])
    make_pdf(ws.source / "Finance" / "budget_2024.pdf", ["Annual budget allocation and expenditure summary."])
    make_pdf(ws.source / "Finance" / "tender_notice.pdf", ["Open tender for procurement of vehicles."])
    make_pdf(ws.source / "Finance" / "vague.pdf", ["Nothing of interest appears in this note."])
    make_pdf(ws.source / "top_level.pdf", ["A stray memo about the budget allocation, nothing else."])
    ws.processor.settings = replace(ws.settings, store_full_text=True)
    ws.processor.scan()
    ws.processor.run()
    return ws


def names(page: S.SearchPage) -> list[str]:
    return [r["file_name"] for r in page.rows]


# ------------------------------------------------------------------------------------------ metadata
def test_department_is_first_subfolder_and_backfilled(corpus):
    assert department_of("Finance/a.pdf") == "Finance"
    assert department_of("Planning\\x\\y.pdf") == "Planning"
    assert department_of("loose.pdf") == "(root)"
    assert set(S.distinct_values(corpus.db, "department")) == {"Finance", "Planning", "(root)"}
    # a database created before the column existed is backfilled on migration
    with sqlite3.connect(corpus.db.path) as c:
        c.execute("UPDATE documents SET department = NULL")
    Database(corpus.db.path)
    assert set(S.distinct_values(corpus.db, "department")) == {"Finance", "Planning", "(root)"}


def test_pdf_metadata_date_parsing():
    assert parse_pdf_date("D:20240115103000+05'00'") == "2024-01-15"
    assert parse_pdf_date("D:2023") == "2023-01-01"
    assert parse_pdf_date("D:20241301") is None
    assert parse_pdf_date("garbage") is None and parse_pdf_date(None) is None


def test_pdf_creation_date_and_title_are_stored(workspace):
    path = make_pdf(workspace.source / "meta.pdf", ["SD-PMS scheme"])
    doc = pymupdf.open(str(path))
    doc.set_metadata({"title": "Annual Plan", "creationDate": "D:20230704120000"})
    doc.saveIncr()
    doc.close()
    workspace.processor.scan()
    workspace.processor.run()
    row = workspace.db.list_documents()[0]
    assert row["pdf_title"] == "Annual Plan" and row["pdf_created"] == "2023-07-04"
    page = S.search_documents(workspace.db, S.SearchQuery(created_from=date(2023, 7, 1), created_to=date(2023, 7, 31)))
    assert names(page) == ["meta.pdf"]
    assert S.search_documents(workspace.db, S.SearchQuery(name_text="annual plan")).total == 1
    assert S.search_documents(workspace.db, S.SearchQuery(created_from=date(2024, 1, 1))).total == 0


# ------------------------------------------------------------------------------------------ filters
def test_no_query_lists_everything_sorted_and_counts(corpus):
    page = S.search_documents(corpus.db, S.SearchQuery(sort_by="file_name"))
    assert page.total == 6 and names(page) == sorted(names(page), key=str.lower)
    desc = S.search_documents(corpus.db, S.SearchQuery(sort_by="file_name", descending=True))
    assert names(desc) == list(reversed(names(page)))
    assert page.text_mode is None and (page.first, page.last) == (1, 6)


def test_filename_and_path_search_is_case_insensitive_and_and_combined(corpus):
    assert names(S.search_documents(corpus.db, S.SearchQuery(name_text="SCHEME"))) == ["scheme_alpha.pdf", "scheme_beta.pdf"]
    assert names(S.search_documents(corpus.db, S.SearchQuery(name_text="finance tender"))) == ["tender_notice.pdf"]
    assert S.search_documents(corpus.db, S.SearchQuery(name_text="zzz")).total == 0


def test_category_department_status_filters(corpus):
    q = S.SearchQuery(categories=["SDPMS_PROJECT"])
    assert names(S.search_documents(corpus.db, q)) == ["scheme_alpha.pdf", "scheme_beta.pdf"]
    assert S.search_documents(corpus.db, S.SearchQuery(departments=["Finance"])).total == 3
    assert names(S.search_documents(corpus.db, S.SearchQuery(categories=["REVIEW_REQUIRED"]))) == ["vague.pdf"]
    assert S.search_documents(corpus.db, S.SearchQuery(review_status="pending")).total == 1
    assert S.search_documents(corpus.db, S.SearchQuery(processing_status="done")).total == 6
    assert S.search_documents(corpus.db, S.SearchQuery(processing_status="failed")).total == 0
    strengths = set(S.distinct_values(corpus.db, "match_strength"))
    assert S.search_documents(corpus.db, S.SearchQuery(strengths=list(strengths))).total == 6


def test_filter_uses_effective_category_after_human_review(corpus):
    vague = next(d for d in corpus.db.list_documents() if d["file_name"] == "vague.pdf")
    corpus.db.add_review(vague["id"], "ana", "relevant", "PROCUREMENT")
    assert names(S.search_documents(corpus.db, S.SearchQuery(categories=["PROCUREMENT"]))) == ["tender_notice.pdf", "vague.pdf"]
    assert S.search_documents(corpus.db, S.SearchQuery(categories=["REVIEW_REQUIRED"])).total == 0


def test_modified_date_filter(corpus):
    today = date.today()
    assert S.search_documents(corpus.db, S.SearchQuery(modified_from=today, modified_to=today)).total == 6
    assert S.search_documents(corpus.db, S.SearchQuery(modified_to=today - timedelta(days=2))).total == 0
    assert S.search_documents(corpus.db, S.SearchQuery(modified_from=today + timedelta(days=2))).total == 0


def test_missing_documents_hidden_unless_status_requested(corpus):
    doc = corpus.db.list_documents()[0]
    corpus.db.query("SELECT 1")
    with sqlite3.connect(corpus.db.path) as c:
        c.execute("UPDATE documents SET processing_status = 'missing' WHERE id = ?", (doc["id"],))
    assert S.search_documents(corpus.db, S.SearchQuery()).total == 5
    assert S.search_documents(corpus.db, S.SearchQuery(processing_status="missing")).total == 1


# ------------------------------------------------------------------------------------------ text search
def test_fts_page_search_returns_pages_and_snippets(corpus):
    assert corpus.db.fts_available
    page = S.search_documents(corpus.db, S.SearchQuery(text="PC-I", text_scope=S.SCOPE_PAGES))
    # "PC-I" tokenises to pc + i, so PC-II (pc + ii) must not match
    assert names(page) == ["scheme_alpha.pdf"] and page.text_mode == "pages"
    row = page.rows[0]
    assert row["hit_pages_list"] == [2] and row["snippets"][0]["page"] == 2
    assert S.MARK_OPEN in row["snippets"][0]["snippet"]


def test_exact_phrase_versus_all_words(corpus):
    words = S.search_documents(corpus.db, S.SearchQuery(text="allocation budget", text_scope=S.SCOPE_PAGES))
    phrase = S.search_documents(corpus.db, S.SearchQuery(text="allocation budget", text_scope=S.SCOPE_PAGES, exact_phrase=True))
    exact = S.search_documents(corpus.db, S.SearchQuery(text="budget allocation", text_scope=S.SCOPE_PAGES, exact_phrase=True))
    assert words.total == 2 and phrase.total == 0 and exact.total == 2


def test_search_is_case_insensitive_and_multi_page_hits_listed(corpus):
    page = S.search_documents(corpus.db, S.SearchQuery(text="REPORT remarks", text_scope=S.SCOPE_PAGES))
    assert page.total == 0     # both words must be on the SAME page
    page = S.search_documents(corpus.db, S.SearchQuery(text="COVER PAGE", text_scope=S.SCOPE_PAGES, exact_phrase=True))
    assert names(page) == ["scheme_alpha.pdf"] and page.rows[0]["hit_pages_list"] == [1]


def test_fts_syntax_in_user_input_cannot_break_or_inject(corpus):
    for evil in ['"', 'budget OR', 'budget" OR "x', "NEAR(a b)", "*", "col:budget", "a' OR '1'='1", ")("]:
        page = S.search_documents(corpus.db, S.SearchQuery(text=evil, text_scope=S.SCOPE_PAGES))
        assert isinstance(page.total, int)          # no exception
    assert S.search_documents(corpus.db, S.SearchQuery(text="---", text_scope=S.SCOPE_PAGES)).rows == []
    assert S.fts_expression("a\" OR b", False) == '"a" AND "OR" AND "b"'
    assert S.fts_expression("!!!", False) is None


def test_fallback_search_when_fts_unavailable(corpus):
    corpus.db.fts_available = False
    page = S.search_documents(corpus.db, S.SearchQuery(text="budget allocation", text_scope=S.SCOPE_PAGES, exact_phrase=True))
    assert names(page) == ["budget_2024.pdf", "top_level.pdf"]
    assert any("FTS5" in n for n in page.notes)
    assert page.rows[0]["snippets"] and S.MARK_OPEN in page.rows[0]["snippets"][0]["snippet"]


def test_search_filters_combine_with_text(corpus):
    q = S.SearchQuery(text="budget allocation", text_scope=S.SCOPE_PAGES, exact_phrase=True, departments=["Finance"])
    assert names(S.search_documents(corpus.db, q)) == ["budget_2024.pdf"]


def test_evidence_scope_works_without_stored_text(workspace):
    ws = workspace            # store_full_text is off by default
    make_pdf(ws.source / "a.pdf", ["Page one", "The development scheme was approved by the committee."])
    ws.processor.scan()
    ws.processor.run()
    assert ws.db.count_indexed_documents() == 0
    page = S.search_documents(ws.db, S.SearchQuery(text="development scheme"))
    assert names(page) == ["a.pdf"] and page.text_mode == "evidence"
    assert page.rows[0]["snippets"][0]["page"] == 2
    none = S.search_documents(ws.db, S.SearchQuery(text="development scheme", text_scope=S.SCOPE_PAGES))
    assert none.total == 0 and any("No page text has been stored" in n for n in none.notes)


def test_evidence_search_does_not_match_json_field_names(workspace):
    make_pdf(workspace.source / "a.pdf", ["The SD-PMS scheme"])
    workspace.processor.scan()
    workspace.processor.run()
    assert S.search_documents(workspace.db, S.SearchQuery(text="snippet")).total == 0
    assert S.search_documents(workspace.db, S.SearchQuery(text="matched_text")).total == 0


# ------------------------------------------------------------------------------------------ paging, sorting
def test_pagination_is_stable_and_bounded(workspace):
    ws = workspace
    for i in range(30):
        make_pdf(ws.source / f"doc_{i:02d}.pdf", [f"SD-PMS note number {i}"])
    ws.processor.scan()
    ws.processor.run()
    first = S.search_documents(ws.db, S.SearchQuery(sort_by="file_name", page=1, page_size=25))
    second = S.search_documents(ws.db, S.SearchQuery(sort_by="file_name", page=2, page_size=25))
    assert len(first.rows) == 25 and len(second.rows) == 5 and first.total == 30 and first.pages == 2
    assert not set(names(first)) & set(names(second))
    clamped = S.search_documents(ws.db, S.SearchQuery(sort_by="file_name", page=99, page_size=25))
    assert clamped.page == 2 and len(clamped.rows) == 5
    odd = S.search_documents(ws.db, S.SearchQuery(page_size=100000))
    assert odd.page_size == 50 and len(odd.rows) == 30


def test_unknown_sort_key_falls_back_safely(corpus):
    page = S.search_documents(corpus.db, S.SearchQuery(sort_by="file_name; DROP TABLE documents"))
    assert page.total == 6
    assert corpus.db.query("SELECT COUNT(*) AS n FROM documents")[0]["n"] == 6


def test_relevance_orders_by_number_of_matching_pages(workspace):
    ws = workspace
    make_pdf(ws.source / "one.pdf", ["budget here", "nothing", "nothing"])
    make_pdf(ws.source / "three.pdf", ["budget a", "budget b", "budget c"])
    ws.processor.settings = replace(ws.settings, store_full_text=True)
    ws.processor.scan()
    ws.processor.run()
    page = S.search_documents(ws.db, S.SearchQuery(text="budget", text_scope=S.SCOPE_PAGES))
    assert names(page) == ["three.pdf", "one.pdf"] and [r["hit_pages"] for r in page.rows] == [3, 1]


def test_result_rows_do_not_carry_document_text(corpus):
    page = S.search_documents(corpus.db, S.SearchQuery(text="budget", text_scope=S.SCOPE_PAGES))
    for row in page.rows:
        assert "evidence" not in row and "text" not in row and "full_text" not in row


# ------------------------------------------------------------------------------------------ live scan
def test_live_scan_finds_text_without_storing_it(workspace):
    ws = workspace
    make_pdf(ws.source / "a.pdf", ["cover", "the quarterly review meeting minutes"])
    make_pdf(ws.source / "b.pdf", ["unrelated"])
    ws.processor.scan()
    ws.processor.run()
    q = S.SearchQuery(text="quarterly review", exact_phrase=True)
    result = S.live_scan(ws.db, q, ws.source)
    assert result.scanned == 2 and list(result.hits.values())[0][0][0] == 2 and not result.truncated
    page = S.search_documents(ws.db, q, live_hits=result.hits)
    assert names(page) == ["a.pdf"] and page.text_mode == "live" and page.rows[0]["hit_pages_list"] == [2]
    assert ws.db.count_indexed_documents() == 0


def test_live_scan_is_bounded_and_stoppable(workspace):
    ws = workspace
    for i in range(5):
        make_pdf(ws.source / f"d{i}.pdf", ["hello world"])
    ws.processor.scan()
    ws.processor.run()
    q = S.SearchQuery(text="hello")
    assert S.live_scan(ws.db, q, ws.source, max_docs=3).truncated
    assert S.live_scan(ws.db, q, ws.source, max_docs=3).scanned == 3
    stopped = S.live_scan(ws.db, q, ws.source, should_stop=lambda: True)
    assert stopped.stopped and stopped.scanned == 0


def test_live_scan_refuses_files_outside_source(workspace, tmp_path):
    ws = workspace
    make_pdf(ws.source / "a.pdf", ["hello"])
    ws.processor.scan()
    ws.processor.run()
    other = tmp_path / "elsewhere"
    other.mkdir()
    result = S.live_scan(ws.db, S.SearchQuery(text="hello"), other)
    assert result.skipped == 1 and result.scanned == 0 and not result.hits


# ------------------------------------------------------------------------------------------ safe path
def test_resolve_document_path_accepts_only_known_pdfs_inside_source(corpus):
    doc = corpus.db.list_documents()[0]
    path = resolve_document_path(corpus.db, doc["id"], corpus.source)
    assert path.suffix == ".pdf" and path.is_file()
    with pytest.raises(UnsafePathError, match="Unknown"):
        resolve_document_path(corpus.db, 99999, corpus.source)
    with pytest.raises(UnsafePathError, match="Invalid"):
        resolve_document_path(corpus.db, "1 OR 1=1", corpus.source)
    with pytest.raises(UnsafePathError, match="outside"):
        resolve_document_path(corpus.db, doc["id"], corpus.root / "other")
    with pytest.raises(UnsafePathError, match="No source"):
        resolve_document_path(corpus.db, doc["id"], "")


def test_resolve_rejects_tampered_database_paths(corpus, tmp_path):
    doc = corpus.db.list_documents()[0]
    secret = tmp_path / "outside_secret.pdf"
    make_pdf(secret, ["private"])
    notpdf = corpus.source / "notes.txt"
    notpdf.write_text("hi")
    for bad, message in ((secret, "outside"), (notpdf, "Only .pdf"), (corpus.source / ".." / "outside_secret.pdf", "outside"),
                         (corpus.source / "gone.pdf", "no longer exists")):
        with sqlite3.connect(corpus.db.path) as c:
            c.execute("UPDATE documents SET source_path = ? WHERE id = ?", (str(bad), doc["id"]))
        with pytest.raises(UnsafePathError, match=message):
            resolve_document_path(corpus.db, doc["id"], corpus.source)


@pytest.mark.skipif(not hasattr(Path, "symlink_to"), reason="no symlink support")
def test_resolve_rejects_symlink_escaping_the_source(corpus, tmp_path):
    secret = make_pdf(tmp_path / "private" / "secret.pdf", ["private"])
    link = corpus.source / "link.pdf"
    try:
        link.symlink_to(secret)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks need extra privileges on this machine")
    doc = corpus.db.list_documents()[0]
    with sqlite3.connect(corpus.db.path) as c:
        c.execute("UPDATE documents SET source_path = ? WHERE id = ?", (str(link), doc["id"]))
    with pytest.raises(UnsafePathError, match="outside"):
        resolve_document_path(corpus.db, doc["id"], corpus.source)


# ------------------------------------------------------------------------------------------ preview
def test_preview_highlights_terms_and_never_modifies_the_source(corpus):
    doc = next(d for d in corpus.db.list_documents() if d["file_name"] == "scheme_alpha.pdf")
    path = resolve_document_path(corpus.db, doc["id"], corpus.source)
    before, mtime = _sha(path), path.stat().st_mtime_ns
    plain = render_page(path, 2, [])
    marked = render_page(path, 2, ["PC-I", "scheme"])
    assert plain.png and marked.png and plain.png != marked.png      # highlights changed the image
    assert marked.highlight_count >= 2 and set(marked.highlighted_terms) == {"PC-I", "scheme"}
    assert marked.png[:8] == b"\x89PNG\r\n\x1a\n" and marked.page_count == 3
    assert _sha(path) == before and path.stat().st_mtime_ns == mtime  # source untouched
    assert not list(path.parent.glob("*.tmp")) and not list(path.parent.glob("*~"))


def test_preview_reports_bad_pages_missing_terms_and_locked_files(corpus, tmp_path):
    doc = corpus.db.list_documents()[0]
    path = resolve_document_path(corpus.db, doc["id"], corpus.source)
    assert render_page(path, 0, []).error and render_page(path, 99, []).error
    nohit = render_page(path, 1, ["zzzzqqq"])
    assert nohit.png and nohit.highlight_count == 0 and nohit.note
    from tests.conftest import make_locked_pdf
    locked = make_locked_pdf(tmp_path / "locked.pdf")
    result = render_page(locked, 1, ["secret"])
    assert result.png is None and "password" in result.error
    broken = tmp_path / "broken.pdf"
    broken.write_bytes(b"not a pdf at all")
    assert render_page(broken, 1, []).error


def test_highlight_terms_use_evidence_and_rule_forms(corpus):
    config = load_analysis_config(corpus.settings.word_analysis_file)
    evidence = [{"category": "SDPMS_PROJECT", "keyword": "SD-PMS", "page": 2, "snippet": "x", "matched_text": "SD PMS"}]
    terms = highlight_terms(evidence, config, extra=["scheme"])
    assert {"SD PMS", "SD-PMS", "scheme"} <= set(terms)
    assert highlight_terms(None, None) == []
    assert query_words("budget  allocation", False) == ["budget", "allocation"]
    assert query_words("budget  allocation", True) == ["budget allocation"]
    assert query_words("  ", True) == []
