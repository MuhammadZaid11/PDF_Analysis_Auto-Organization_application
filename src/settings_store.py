"""Persistent dashboard settings (folders + processing options).

Layers
  1. `.env`                      -> initial defaults (src/config.py: load_settings)
  2. `data/app_settings.json`    -> values saved from the dashboard; override the defaults

The file is written atomically and the previous version is kept in `data/config_backups/`.
A missing file is normal (first run). A malformed file raises ConfigError - it is never
silently ignored or replaced; the dashboard offers explicit recovery actions instead.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from .config import PROJECT_DIR, ConfigError, Settings, atomic_write_text

STORE_PATH = PROJECT_DIR / "data" / "app_settings.json"
SCHEMA_VERSION = 1

PATH_FIELDS = ("source_dir", "output_dir", "report_dir", "database_path", "ocr_work_dir")
# name -> (type, minimum)
SETTING_FIELDS: dict[str, tuple[type, int | None]] = {
    "batch_size": (int, 1),
    "max_pages_per_pdf": (int, 1),
    "min_keyword_matches": (int, 1),
    "store_full_text": (bool, None),
    "auto_copy_enabled": (bool, None),
    "copy_review_required": (bool, None),
    "ocr_enabled": (bool, None),
    "ocr_languages": (str, None),
    "tesseract_cmd": (str, None),
    "authorized_reviewers": (str, None),
}
_LANG_RE = re.compile(r"[A-Za-z0-9_]+(\+[A-Za-z0-9_]+)*")


def backup_dir(store_path: Path) -> Path:
    return Path(store_path).parent / "config_backups"


def settings_to_dict(settings: Settings) -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "saved_at": datetime.now().isoformat(timespec="seconds"),
        "paths": {name: (str(getattr(settings, name)) if getattr(settings, name) else "") for name in PATH_FIELDS},
        "settings": {name: getattr(settings, name) for name in SETTING_FIELDS},
    }


def read_store(store_path: Path = STORE_PATH) -> dict | None:
    """Return the saved data, or None when nothing was saved yet. Raises ConfigError if malformed."""
    store_path = Path(store_path)
    if not store_path.exists():
        return None
    try:
        data = json.loads(store_path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"Saved settings file cannot be read: {store_path} ({exc}).") from exc
    except json.JSONDecodeError as exc:
        raise ConfigError(
            f"Saved settings file is not valid JSON: {store_path} - {exc.msg} (line {exc.lineno})."
        ) from exc
    if not isinstance(data, dict):
        raise ConfigError(f"Saved settings file {store_path} must contain a JSON object.")
    return data


def merge_settings(base: Settings, data: dict, base_dir: Path = PROJECT_DIR) -> Settings:
    """Apply saved values on top of `base`, validating every value."""
    problems: list[str] = []
    changes: dict = {}

    paths = data.get("paths", {})
    if not isinstance(paths, dict):
        problems.append("'paths' must be an object.")
        paths = {}
    for name in PATH_FIELDS:
        if name not in paths:
            continue
        raw = paths[name]
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            if name == "ocr_work_dir":
                changes[name] = None
            else:
                problems.append(f"Saved path '{name}' is empty.")
            continue
        if not isinstance(raw, str):
            problems.append(f"Saved path '{name}' must be text.")
            continue
        path = Path(raw.strip().strip('"'))
        changes[name] = (path if path.is_absolute() else base_dir / path).resolve()

    values = data.get("settings", {})
    if not isinstance(values, dict):
        problems.append("'settings' must be an object.")
        values = {}
    for name, (kind, minimum) in SETTING_FIELDS.items():
        if name not in values:
            continue
        raw = values[name]
        if kind is bool:
            if not isinstance(raw, bool):
                problems.append(f"Saved setting '{name}' must be true or false.")
                continue
        elif kind is int:
            if isinstance(raw, bool) or not isinstance(raw, int) or (minimum is not None and raw < minimum):
                problems.append(f"Saved setting '{name}' must be a whole number of at least {minimum}.")
                continue
        else:
            if not isinstance(raw, str):
                problems.append(f"Saved setting '{name}' must be text.")
                continue
            raw = raw.strip()
            if name == "ocr_languages" and not _LANG_RE.fullmatch(raw):
                problems.append("Saved OCR languages must look like 'eng' or 'eng+urd'.")
                continue
        changes[name] = raw
    if problems:
        raise ConfigError(problems)
    return replace(base, **changes)


def load_effective_settings(base: Settings, store_path: Path = STORE_PATH) -> Settings:
    data = read_store(store_path)
    return base if data is None else merge_settings(base, data)


def save_settings(settings: Settings, store_path: Path = STORE_PATH) -> Path | None:
    """Validate and atomically save. Returns the backup path of the replaced file, if any."""
    payload = settings_to_dict(settings)
    merge_settings(settings, payload)  # round-trip validation; raises ConfigError
    return atomic_write_text(Path(store_path), json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
                             backup_dir=backup_dir(store_path))


# ------------------------------------------------------------------ recovery (explicit user actions)
def _move_aside(store_path: Path) -> Path | None:
    store_path = Path(store_path)
    if not store_path.exists():
        return None
    target = store_path.with_name(f"{store_path.name}.broken_{datetime.now().strftime('%Y%m%d_%H%M%S')}")
    os.replace(store_path, target)
    return target


def list_backups(store_path: Path = STORE_PATH) -> list[Path]:
    folder = backup_dir(store_path)
    stem, suffix = Path(store_path).stem, Path(store_path).suffix
    return sorted(folder.glob(f"{stem}_*{suffix}"), reverse=True) if folder.exists() else []


def restore_latest_backup(base: Settings, store_path: Path = STORE_PATH) -> Path:
    """Replace the saved settings with the newest valid backup. The current file is kept as *.broken_*."""
    for candidate in list_backups(store_path):
        try:
            data = json.loads(candidate.read_text(encoding="utf-8-sig"))
            merge_settings(base, data)
        except (OSError, ValueError, ConfigError):
            continue
        _move_aside(store_path)
        atomic_write_text(Path(store_path), candidate.read_text(encoding="utf-8"))
        return candidate
    raise ConfigError("No valid backup of the saved settings was found.")


def reset_to_env_defaults(store_path: Path = STORE_PATH) -> Path | None:
    """Move the saved settings aside (kept as *.broken_*) so the `.env` defaults apply again."""
    return _move_aside(store_path)
