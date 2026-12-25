from src import pdf_extractor as px
from src.pdf_inventory import discover_pdfs, sha256_file
from tests.conftest import make_image_pdf, make_locked_pdf, make_pdf

LONG = "This document discusses the tender process in considerable detail for testing."


def test_extracts_text_page_by_page(tmp_path):
    pdf = make_pdf(tmp_path / "a.pdf", [LONG, "Second page: expenditure is described here in detail for test."])
    r = px.extract_pdf(pdf)
    assert r.status == px.OK and r.page_count == 2
    assert [n for n, _ in r.pages] == [1, 2]
    assert "tender" in r.pages[0][1] and r.text_length > 100


def test_unicode_filename(tmp_path):
    pdf = make_pdf(tmp_path / "رپورٹ منصوبہ.pdf", [LONG])
    assert px.extract_pdf(pdf).status == px.OK


def test_blank_pdf_is_empty(tmp_path):
    assert px.extract_pdf(make_pdf(tmp_path / "blank.pdf", [""])).status == px.EMPTY


def test_zero_byte_file_is_empty(tmp_path):
    path = tmp_path / "zero.pdf"
    path.write_bytes(b"")
    assert px.extract_pdf(path).status == px.EMPTY


def test_image_only_pdf_is_scanned(tmp_path):
    r = px.extract_pdf(make_image_pdf(tmp_path / "scan.pdf"))
    assert r.status == px.SCANNED and r.image_only_pages == 1


def test_password_protected(tmp_path):
    r = px.extract_pdf(make_locked_pdf(tmp_path / "locked.pdf"))
    assert r.status == px.PASSWORD and "password" in r.error.lower()


def test_not_a_pdf_is_unsupported(tmp_path):
    path = tmp_path / "fake.pdf"
    path.write_text("this is plain text, not a pdf", encoding="utf-8")
    assert px.extract_pdf(path).status == px.UNSUPPORTED


def test_corrupted_pdf_does_not_raise(tmp_path):
    path = tmp_path / "broken.pdf"
    path.write_bytes(b"%PDF-1.4\n1 0 obj\n<< /Broken true >>\ngarbage garbage")
    r = px.extract_pdf(path)
    assert r.status in px.FAILED_STATUSES | {px.EMPTY}


def test_truncated_real_pdf_does_not_raise(tmp_path):
    good = make_pdf(tmp_path / "good.pdf", [LONG])
    cut = tmp_path / "cut.pdf"
    cut.write_bytes(good.read_bytes()[:200])
    assert px.extract_pdf(cut).status in px.FAILED_STATUSES | {px.EMPTY}


def test_missing_file_reports_error(tmp_path):
    r = px.extract_pdf(tmp_path / "gone.pdf")
    assert r.status == px.ERROR


def test_max_pages_limit_adds_warning(tmp_path):
    pdf = make_pdf(tmp_path / "long.pdf", [LONG] * 5)
    r = px.extract_pdf(pdf, max_pages=2)
    assert r.status == px.OK and len(r.pages) == 2 and r.page_count == 5
    assert any("first 2 of 5" in w for w in r.warnings)


def test_ocr_check_reports_missing_tesseract(monkeypatch):
    monkeypatch.setattr(px, "find_tesseract", lambda cmd="": None)
    ok, message = px.check_ocr_available("eng")
    assert not ok and "Tesseract was not found" in message


def test_discover_pdfs_recurses_and_excludes(tmp_path):
    make_pdf(tmp_path / "a.pdf", [LONG])
    make_pdf(tmp_path / "sub" / "deep" / "B.PDF", [LONG])
    make_pdf(tmp_path / "output" / "copy.pdf", [LONG])
    (tmp_path / "notes.txt").write_text("x")
    found = discover_pdfs(tmp_path, exclude_dirs=[tmp_path / "output"])
    assert sorted(f.file_name for f in found) == ["B.PDF", "a.pdf"]


def test_exclusion_containing_source_is_ignored(tmp_path):
    src = tmp_path / "proj" / "docs"
    make_pdf(src / "a.pdf", [LONG])
    assert len(discover_pdfs(src, exclude_dirs=[tmp_path / "proj"])) == 1


def test_sha256_is_stable_and_content_based(tmp_path):
    a = make_pdf(tmp_path / "a.pdf", [LONG])
    b = tmp_path / "b.pdf"
    b.write_bytes(a.read_bytes())
    assert sha256_file(a) == sha256_file(b) and len(sha256_file(a)) == 64
