"""PDF discovery and hashing. Read-only with respect to the source folder."""
from __future__ import annotations

import hashlib
import logging
import os
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from .config import is_inside

log = logging.getLogger("sdpms.inventory")

_SKIP_DIR_NAMES = {"$recycle.bin", "system volume information"}


@dataclass(frozen=True)
class DiscoveredPdf:
    path: Path
    relative_path: str
    file_name: str
    size: int
    mtime: float


def extended_path(path: Path | str) -> str:
    """Return a path string that works beyond Windows' 260-character limit."""
    text = os.path.abspath(str(path))
    if os.name == "nt" and len(text) >= 240 and not text.startswith("\\\\?\\"):
        if text.startswith("\\\\"):
            return "\\\\?\\UNC\\" + text[2:]
        return "\\\\?\\" + text
    return text


def sha256_file(path: Path | str, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with open(extended_path(path), "rb") as handle:
        for chunk in iter(lambda: handle.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


def discover_pdfs(source_dir: Path | str, exclude_dirs: Iterable[Path | str] = ()) -> list[DiscoveredPdf]:
    """Recursively find *.pdf files (case-insensitive) under `source_dir`.

    Any folder in `exclude_dirs` (reports, database, logs, output copies, the
    project itself...) is skipped entirely, so the application never analyzes
    its own output.
    """
    root = Path(source_dir).resolve()
    # An exclusion that contains the source root itself would hide everything; ignore it.
    excluded = [ex for ex in (Path(p).resolve() for p in exclude_dirs) if not is_inside(root, ex)]
    found: list[DiscoveredPdf] = []

    def on_error(err: OSError) -> None:
        log.warning("Could not read folder %s: %s", getattr(err, "filename", "?"), err.strerror)

    for current, dirnames, filenames in os.walk(root, onerror=on_error, followlinks=False):
        current_path = Path(current)
        # prune excluded / system folders in place
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d.lower() not in _SKIP_DIR_NAMES
            and not any(is_inside(current_path / d, ex) for ex in excluded)
        )
        for name in sorted(filenames):
            if not name.lower().endswith(".pdf"):
                continue
            full = current_path / name
            try:
                stat = os.stat(extended_path(full))
            except OSError as exc:
                log.warning("Could not stat %s: %s", name, exc.strerror)
                continue
            found.append(
                DiscoveredPdf(
                    path=full,
                    relative_path=str(full.relative_to(root)),
                    file_name=name,
                    size=stat.st_size,
                    mtime=stat.st_mtime,
                )
            )
    return found
