"""Shared test helpers. All PDFs are synthetic and live in pytest temporary folders."""
from __future__ import annotations

import json
from pathlib import Path

import pymupdf
import pytest

from src.config import AnalysisConfig, Settings, load_analysis_config
from src.database import Database
from src.processor import Processor

TEST_RULES = {
    "categories": {
        "SDPMS_PROJECT": {"description": "projects", "keywords": [
            {"term": "SD-PMS", "aliases": ["SD PMS"]}, "PC-I", "PC-II", "development scheme"]},
        "FINANCE_BUDGET": {"description": "finance", "keywords": ["budget allocation", "expenditure"]},
        "PROCUREMENT": {"description": "procurement", "keywords": ["tender", "procurement"]},
        "REVIEW_REQUIRED": {"description": "review", "keywords": []},
        "PROCESSING_ERROR": {"description": "errors", "keywords": []},
    },
    "minimum_keyword_matches": 1,
    "require_manual_review_for_ambiguous_matches": True,
}


def write_rules(path: Path, rules: dict | None = None) -> Path:
    path.write_text(json.dumps(rules or TEST_RULES), encoding="utf-8")
    return path


def make_pdf(path: Path, pages: list[str]) -> Path:
    """Create a text PDF; each list item becomes one page."""
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = pymupdf.open()
    for text in pages:
        page = doc.new_page()
        page.insert_textbox(pymupdf.Rect(40, 40, 550, 800), text, fontsize=11)
    doc.save(str(path))
    doc.close()
    return path


def make_image_pdf(path: Path) -> Path:
    """Create a PDF whose only content is an image (looks scanned)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = pymupdf.open()
    page = doc.new_page()
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 60, 60))
    pix.clear_with(200)
    page.insert_image(pymupdf.Rect(50, 50, 300, 300), pixmap=pix)
    doc.save(str(path))
    doc.close()
    return path


def make_locked_pdf(path: Path) -> Path:
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), "secret document text that is locked away from readers")
    doc.save(str(path), encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw="user", owner_pw="owner")
    doc.close()
    return path


def simulate_process_death() -> None:
    """A crashed process takes its in-memory job registry with it; the database rows stay behind."""
    from src import database
    database._LOCAL_JOBS.clear()


@pytest.fixture
def analysis_file(tmp_path: Path) -> Path:
    return write_rules(tmp_path / "word_analysis.json")


@pytest.fixture
def analysis(analysis_file: Path) -> AnalysisConfig:
    return load_analysis_config(analysis_file)


@pytest.fixture
def workspace(tmp_path: Path, analysis_file: Path):
    """Source/output/db/settings in a temp folder, plus a Processor."""
    source = tmp_path / "source"
    source.mkdir()
    settings = Settings(
        source_dir=source,
        output_dir=tmp_path / "output",
        word_analysis_file=analysis_file,
        database_path=tmp_path / "data" / "test.db",
        report_dir=tmp_path / "reports",
        log_dir=tmp_path / "logs",
        batch_size=2,
    )
    db = Database(settings.database_path)
    proc = Processor(settings, load_analysis_config(analysis_file), db)

    class WS:  # simple namespace
        pass

    ws = WS()
    ws.root, ws.source, ws.settings, ws.db, ws.processor = tmp_path, source, settings, db, proc
    return ws
