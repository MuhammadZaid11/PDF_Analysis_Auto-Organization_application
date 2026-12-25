"""PDF text extraction with PyMuPDF (page by page) plus optional Tesseract OCR.

Extracted text is returned to the caller in memory only; it is never logged.
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

import pymupdf  # PyMuPDF

from .pdf_inventory import extended_path

log = logging.getLogger("sdpms.extractor")

# extraction_status values
OK, EMPTY, SCANNED = "ok", "empty", "scanned"
PASSWORD, CORRUPTED, UNSUPPORTED, ERROR = "password", "corrupted", "unsupported", "error"
FAILED_STATUSES = {PASSWORD, CORRUPTED, UNSUPPORTED, ERROR}

MIN_CHARS_PER_PAGE = 20  # a page with fewer characters (and an image) counts as image-only
MIN_DOCUMENT_CHARS = 50  # a document with fewer characters in total has no usable text

_DEFAULT_TESSERACT_PATHS = (
    r"C:\Program Files\Tesseract-OCR\tesseract.exe",
    r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
)


@dataclass
class ExtractionResult:
    status: str
    page_count: int = 0
    pages: list[tuple[int, str]] = field(default_factory=list)  # (1-based page number, text)
    text_length: int = 0
    error: str | None = None
    warnings: list[str] = field(default_factory=list)
    image_only_pages: int = 0
    metadata: dict = field(default_factory=dict)  # {'title': str, 'created': 'YYYY-MM-DD'} where the PDF has them

    @property
    def failed(self) -> bool:
        return self.status in FAILED_STATUSES


_PDF_DATE = re.compile(r"D:(\d{4})(\d{2})?(\d{2})?")


def parse_pdf_date(value: str | None) -> str | None:
    """PDF dates look like D:20240115103000+05'00'. Returns 'YYYY-MM-DD' (or None if absent/invalid)."""
    m = _PDF_DATE.match(value or "")
    if not m:
        return None
    year, month, day = int(m.group(1)), int(m.group(2) or 1), int(m.group(3) or 1)
    if not (1900 <= year <= 2100 and 1 <= month <= 12 and 1 <= day <= 31):
        return None
    return f"{year:04d}-{month:02d}-{day:02d}"


def _read_metadata(doc) -> dict:
    try:
        meta = doc.metadata or {}
    except Exception:  # noqa: BLE001 - metadata is optional
        return {}
    out: dict = {}
    title = re.sub(r"[\x00-\x1f]", " ", str(meta.get("title") or "")).strip()[:200]
    if title:
        out["title"] = title
    created = parse_pdf_date(meta.get("creationDate"))
    if created:
        out["created"] = created
    return out


def iter_pdf_pages(
    path: Path | str,
    result: ExtractionResult,
    *,
    max_pages: int = 1000,
    min_chars_per_page: int = MIN_CHARS_PER_PAGE,
) -> Iterator[tuple[int, str]]:
    """Yield (page number, text) one page at a time, so a long PDF never has to sit in memory.

    `result` is filled in as the pages are read (status, page_count, warnings, text_length, image_only_pages);
    it never holds page text. Read `result.status` only AFTER the generator is exhausted. Never raises:
    problems are reported in `result` and the generator simply ends."""
    real = extended_path(path)
    try:
        with open(real, "rb") as handle:
            head = handle.read(1024)
    except OSError as exc:
        result.status, result.error = ERROR, f"Cannot read file: {exc.strerror or exc}"
        return
    if not head:
        result.status = EMPTY
        result.warnings.append("File is empty (0 bytes).")
        return
    if b"%PDF-" not in head:
        result.status, result.error = UNSUPPORTED, "File does not look like a PDF (missing %PDF header)."
        return

    try:
        doc = pymupdf.open(real)
    except (pymupdf.FileDataError, RuntimeError) as exc:
        result.status, result.error = CORRUPTED, f"PDF could not be opened: {exc}"
        return
    except Exception as exc:  # noqa: BLE001 - one bad file must never stop the batch
        result.status, result.error = ERROR, f"{type(exc).__name__}: {exc}"
        return

    try:
        with doc:
            if doc.needs_pass:
                result.status, result.error = PASSWORD, "PDF is password-protected."
                return
            try:
                total_pages = doc.page_count
            except Exception as exc:  # noqa: BLE001
                result.status, result.error = CORRUPTED, f"Cannot read page count: {exc}"
                return
            if total_pages == 0:
                result.status = EMPTY
                result.warnings.append("PDF has no pages.")
                return

            result.status, result.page_count = OK, total_pages
            result.metadata = _read_metadata(doc)
            pages_to_read = min(total_pages, max_pages)
            if total_pages > max_pages:
                result.warnings.append(
                    f"Only the first {max_pages} of {total_pages} pages were analyzed (MAX_PAGES_PER_PDF)."
                )
            unreadable = 0
            chars = 0
            for index in range(pages_to_read):
                try:
                    page = doc.load_page(index)
                    text = page.get_text("text") or ""
                    if len(text.strip()) < min_chars_per_page and page.get_images():
                        result.image_only_pages += 1
                except Exception as exc:  # noqa: BLE001
                    unreadable += 1
                    text = ""
                    result.warnings.append(f"Page {index + 1} could not be read ({type(exc).__name__}).")
                chars += len(text.strip())
                result.text_length = chars
                yield index + 1, text
            if unreadable == pages_to_read:
                result.status, result.error = CORRUPTED, "No page could be read."
                result.warnings = result.warnings[:5]
                return
            if chars < MIN_DOCUMENT_CHARS:
                if result.image_only_pages > 0:
                    result.status = SCANNED
                    result.warnings.append("PDF appears to be scanned (image-only); OCR is needed to read it.")
                else:
                    result.status = EMPTY
                    result.warnings.append("PDF contains no extractable text.")
            elif result.image_only_pages * 2 >= pages_to_read:
                result.warnings.append(f"{result.image_only_pages} page(s) are image-only; OCR may add text.")
            result.warnings = result.warnings[:10]
    except Exception as exc:  # noqa: BLE001
        result.status, result.error = ERROR, f"{type(exc).__name__}: {exc}"


def extract_pdf(
    path: Path | str,
    *,
    max_pages: int = 1000,
    min_chars_per_page: int = MIN_CHARS_PER_PAGE,
) -> ExtractionResult:
    """Extract all text (page by page) into one result. Never raises; problems are reported in the result.
    The processing pipeline streams with `iter_pdf_pages` instead, to keep memory low."""
    result = ExtractionResult(OK)
    for page in iter_pdf_pages(path, result, max_pages=max_pages, min_chars_per_page=min_chars_per_page):
        result.pages.append(page)
    if result.failed:
        result.pages = []
    return result


# ----------------------------------------------------------------------------
# Optional OCR (Tesseract command line; no extra Python package needed)
# ----------------------------------------------------------------------------
def find_tesseract(tesseract_cmd: str = "") -> str | None:
    if tesseract_cmd:
        return tesseract_cmd if Path(tesseract_cmd).is_file() else None
    found = shutil.which("tesseract")
    if found:
        return found
    for candidate in _DEFAULT_TESSERACT_PATHS:
        if Path(candidate).is_file():
            return candidate
    return None


def _run_hidden(args: list[str], timeout: int) -> subprocess.CompletedProcess:
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(args, capture_output=True, timeout=timeout, creationflags=flags, check=False)


OCR_INSTALL_HELP = (
    "Install Tesseract OCR for Windows (https://github.com/UB-Mannheim/tesseract/wiki), "
    "tick the extra languages you need (e.g. Urdu) during setup, then set TESSERACT_CMD in .env "
    "if it is not found automatically. See README section 'Optional OCR'."
)


@dataclass(frozen=True)
class OcrEnvironment:
    """What OCR can really do on this computer right now (nothing is assumed)."""
    tesseract_path: str | None
    version: str | None
    installed: tuple[str, ...]      # every language Tesseract reports
    requested: tuple[str, ...]      # the languages the user configured, e.g. ("eng", "urd")
    missing: tuple[str, ...]        # requested but not installed
    ready: bool                     # True only if Tesseract runs AND every requested language is installed
    message: str

    @property
    def usable_languages(self) -> tuple[str, ...]:
        return tuple(lang for lang in self.requested if lang in self.installed)


def ocr_environment(languages: str = "eng", tesseract_cmd: str = "") -> OcrEnvironment:
    """Check Tesseract and the requested language data. Runs `tesseract --version` and `--list-langs`."""
    requested = tuple(lang for lang in languages.split("+") if lang)
    exe = find_tesseract(tesseract_cmd)
    if not exe:
        return OcrEnvironment(None, None, (), requested, requested, False, "Tesseract was not found. " + OCR_INSTALL_HELP)
    try:
        proc = _run_hidden([exe, "--list-langs"], timeout=30)
        ver = _run_hidden([exe, "--version"], timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return OcrEnvironment(exe, None, (), requested, requested, False,
                              f"Tesseract could not be started ({type(exc).__name__}). " + OCR_INSTALL_HELP)
    if proc.returncode != 0:
        return OcrEnvironment(exe, None, (), requested, requested, False, "Tesseract returned an error when listing languages.")
    first_line = (ver.stdout + ver.stderr).decode("utf-8", "replace").strip().splitlines()[:1]
    version = first_line[0].strip() if first_line else None
    installed = tuple(sorted({line.strip() for line in proc.stdout.decode("utf-8", "replace").splitlines()[1:] if line.strip()}))
    missing = tuple(lang for lang in requested if lang not in installed)
    if missing:
        message = (f"Tesseract language data missing: {', '.join(missing)}. Installed: {', '.join(installed) or 'none'}. "
                   "Re-run the Tesseract installer and select the extra languages.")
        return OcrEnvironment(exe, version, installed, requested, missing, False, message)
    return OcrEnvironment(exe, version, installed, requested, (), True, f"Tesseract ready: {exe} (languages: {languages})")


def check_ocr_available(languages: str = "eng", tesseract_cmd: str = "") -> tuple[bool, str]:
    """Check that Tesseract and the requested language data are installed."""
    env = ocr_environment(languages, tesseract_cmd)
    return env.ready, env.message


def iter_ocr_pages(
    path: Path | str,
    result: ExtractionResult,
    *,
    languages: str = "eng",
    tesseract_cmd: str = "",
    max_pages: int = 200,
    dpi: int = 200,
    work_dir: Path | str | None = None,
    page_timeout: int = 180,
) -> Iterator[tuple[int, str]]:
    """OCR a PDF one page at a time (yielding text as it is produced). Never raises; failures go to `result`.
    `work_dir` (optional) is where temporary page images are written; it is created only now."""
    exe = find_tesseract(tesseract_cmd)
    if not exe:
        result.status, result.error = ERROR, "Tesseract was not found."
        return
    try:
        doc = pymupdf.open(extended_path(path))
    except Exception as exc:  # noqa: BLE001
        result.status, result.error = ERROR, f"PDF could not be opened for OCR: {exc}"
        return
    result.status = OK
    try:
        if work_dir:
            Path(work_dir).mkdir(parents=True, exist_ok=True)
        with doc, tempfile.TemporaryDirectory(prefix="sdpms_ocr_", dir=str(work_dir) if work_dir else None) as tmp:
            if doc.needs_pass:
                result.status, result.error = PASSWORD, "PDF is password-protected."
                return
            result.page_count = doc.page_count
            pages_to_read = min(doc.page_count, max_pages)
            if doc.page_count > max_pages:
                result.warnings.append(f"OCR limited to the first {max_pages} of {doc.page_count} pages.")
            failures = chars = 0
            for index in range(pages_to_read):
                image_path = os.path.join(tmp, f"page_{index + 1}.png")
                try:
                    doc.load_page(index).get_pixmap(dpi=dpi).save(image_path)
                    proc = _run_hidden([exe, image_path, "stdout", "-l", languages], timeout=page_timeout)
                    if proc.returncode != 0:
                        raise RuntimeError(f"tesseract exit code {proc.returncode}")
                    text = proc.stdout.decode("utf-8", "replace")
                except Exception as exc:  # noqa: BLE001
                    failures += 1
                    text = ""
                    result.warnings.append(f"OCR failed on page {index + 1} ({type(exc).__name__}).")
                finally:
                    if os.path.exists(image_path):
                        os.remove(image_path)
                chars += len(text.strip())
                result.text_length = chars
                yield index + 1, text
            if pages_to_read and failures == pages_to_read:
                result.status, result.error = ERROR, "OCR failed on every page."
                result.warnings = result.warnings[:5]
                return
    except Exception as exc:  # noqa: BLE001
        result.status, result.error = ERROR, f"{type(exc).__name__}: {exc}"
        return
    if result.text_length < MIN_DOCUMENT_CHARS:
        result.status = EMPTY
        result.warnings.append("OCR produced no usable text.")
    result.warnings = result.warnings[:10]


def ocr_pdf(
    path: Path | str,
    *,
    languages: str = "eng",
    tesseract_cmd: str = "",
    max_pages: int = 200,
    dpi: int = 200,
    work_dir: Path | str | None = None,
) -> ExtractionResult:
    """OCR a PDF page by page into one result. Never raises; failures are reported in the result."""
    result = ExtractionResult(OK)
    for page in iter_ocr_pages(path, result, languages=languages, tesseract_cmd=tesseract_cmd, max_pages=max_pages,
                               dpi=dpi, work_dir=work_dir):
        result.pages.append(page)
    if result.failed:
        result.pages = []
    return result
