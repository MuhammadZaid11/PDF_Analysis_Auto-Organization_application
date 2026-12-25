"""Safe, read-only access to source PDFs for the Document Explorer.

Rules enforced here (and tested):

* Callers pass a **document id**, never a path. The path is read from the database, so the UI has no
  text box through which an arbitrary filesystem location could be requested.
* The resolved path (symlinks followed) must be inside the configured source folder, end in ``.pdf`` and
  be an existing regular file.
* PDFs are opened read-only. Highlights are drawn on an in-memory copy of one page and rendered to PNG
  bytes; the document is never saved, so the source file is never modified.
"""
from __future__ import annotations

import logging
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

import pymupdf

from .config import AnalysisConfig, is_inside

logger = logging.getLogger("pdf_analyzer.preview")

MAX_TERMS = 15
MAX_RECTS_PER_TERM = 200
MAX_PIXELS_SIDE = 3200


class UnsafePathError(ValueError):
    """The requested document cannot be opened safely. The message is safe to show to the user."""


def resolve_document_path(db, doc_id: int, source_dir: Path | str | None) -> Path:
    """Return the validated path of a document, or raise :class:`UnsafePathError`."""
    try:
        doc_id = int(doc_id)
    except (TypeError, ValueError):
        raise UnsafePathError("Invalid document id.") from None
    doc = db.get_document(doc_id)
    if doc is None:
        raise UnsafePathError("Unknown document.")
    if not source_dir or not str(source_dir).strip():
        raise UnsafePathError("No source folder is configured.")
    path = Path(doc["source_path"])
    if path.suffix.lower() != ".pdf":
        raise UnsafePathError("Only .pdf files can be opened.")
    try:
        resolved = path.resolve(strict=True)
    except (OSError, RuntimeError):
        raise UnsafePathError("The file no longer exists at its recorded location.") from None
    if not is_inside(resolved, Path(source_dir)):
        raise UnsafePathError("The file is outside the configured source folder, so it will not be opened.")
    if not resolved.is_file():
        raise UnsafePathError("The recorded location is not a file.")
    return resolved


def open_in_default_viewer(path: Path) -> tuple[bool, str]:
    """Open an already validated path with the operating system's PDF viewer (no shell involved)."""
    try:
        if os.name == "nt":
            os.startfile(str(path))  # type: ignore[attr-defined]  # noqa: S606
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(path)])  # noqa: S603, S607
        else:
            subprocess.Popen(["xdg-open", str(path)])  # noqa: S603, S607
        return True, "Opened in your default PDF viewer."
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not open a PDF viewer: %s", type(exc).__name__)
        return False, f"Could not open a viewer ({type(exc).__name__}). Open the file manually from its folder."


@dataclass
class PagePreview:
    png: bytes | None = None
    page_no: int = 0
    page_count: int = 0
    highlighted_terms: list[str] = field(default_factory=list)
    highlight_count: int = 0
    error: str | None = None
    note: str = ""


def _clean_terms(terms: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for term in sorted((t.strip() for t in terms if t and t.strip()), key=len, reverse=True):
        key = " ".join(term.lower().split())
        if len(key) < 2 or key in seen:
            continue
        seen.add(key)
        out.append(term)
        if len(out) >= MAX_TERMS:
            break
    return out


def render_page(path: Path, page_no: int, terms: list[str] | None = None, *, zoom: float = 1.5) -> PagePreview:
    """Render one page (1-based) to PNG with every occurrence of ``terms`` highlighted."""
    preview = PagePreview(page_no=page_no)
    doc = None
    try:
        doc = pymupdf.open(str(path))
        if doc.needs_pass:
            preview.error = "This PDF is password protected and cannot be previewed."
            return preview
        preview.page_count = doc.page_count
        if not 1 <= page_no <= doc.page_count:
            preview.error = f"Page {page_no} does not exist (the document has {doc.page_count} pages)."
            return preview
        page = doc[page_no - 1]
        total = 0
        for term in _clean_terms(terms or []):
            try:
                rects = page.search_for(term)[:MAX_RECTS_PER_TERM]
            except Exception:  # noqa: BLE001 - a bad term must not break the preview
                continue
            if not rects:
                continue
            preview.highlighted_terms.append(term)
            for rect in rects:
                page.draw_rect(rect, color=None, fill=(1.0, 0.85, 0.0), fill_opacity=0.4, overlay=True)
            total += len(rects)
        preview.highlight_count = total
        width, height = page.rect.width, page.rect.height
        scale = min(zoom, MAX_PIXELS_SIDE / max(width, height, 1))
        pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
        preview.png = pix.tobytes("png")
        if terms and total == 0:
            preview.note = ("No highlight was drawn on this page: the text may only be present as an image "
                            "(scanned page), or the PDF stores it in a way that cannot be searched.")
    except Exception as exc:  # noqa: BLE001
        logger.warning("Preview failed: %s", type(exc).__name__)
        preview.error = f"The page could not be rendered ({type(exc).__name__})."
        preview.png = None
    finally:
        if doc is not None:
            doc.close()  # never saved: highlights existed only in memory
    return preview


_QUERY_WORD = re.compile(r"[^\W_]+", re.UNICODE)


def highlight_terms(evidence: list[dict] | None, config: AnalysisConfig | None, extra: list[str] | None = None) -> list[str]:
    """Terms to highlight: matched text and keyword forms from the evidence plus the user's search words."""
    terms: list[str] = list(extra or [])
    for item in evidence or []:
        if item.get("matched_text"):
            terms.append(item["matched_text"])
        keyword = item.get("keyword")
        if keyword:
            terms.append(keyword)
            cat = config.categories.get(item.get("category", "")) if config else None
            if cat:
                for rule in cat.keywords:
                    if rule.term == keyword:
                        terms.extend(rule.forms)
    return _clean_terms(terms)


def query_words(text: str, exact: bool) -> list[str]:
    """What to highlight for a free-text search: the phrase itself when exact, otherwise each word."""
    text = " ".join((text or "").split())
    if not text:
        return []
    return [text] if exact else _QUERY_WORD.findall(text)
