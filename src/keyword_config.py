"""Editing, validating, importing, exporting and saving the keyword rules (word_analysis.json).

The dashboard edits a *draft* (a plain dict). Nothing touches the saved file until
`save_draft` succeeds, and a failed import or failed validation never changes the saved rules.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import unicodedata
from datetime import datetime
from pathlib import Path

from .config import (
    _CATEGORY_NAME_RE, SYSTEM_CATEGORIES, AnalysisConfig, ConfigError, atomic_write_text,
    parse_analysis_bytes,
)

_SEP = re.compile(r"[\s\-\u2010-\u2015\u2212_/]+")
_DEFAULTS = {
    "minimum_keyword_matches": 1,
    "require_manual_review_for_ambiguous_matches": True,
    "ambiguity_ratio": 0.8,
    "weak_score_threshold": 1.0,
    "evidence": {"snippet_chars": 160, "max_snippets_per_category": 3},
    "normalization": {"join_hyphenated_line_breaks": True, "normalize_arabic_script": True, "ignore_latin_diacritics": True},
}
SETTING_KEYS = tuple(_DEFAULTS)
_UNSET = object()


class ConfigConflict(ConfigError):
    """The saved file changed on disk after the draft was started."""


def term_key(term: str) -> str:
    """Duplicate-detection key: same rules the matcher uses (case, dashes, spaces, underscores)."""
    return _SEP.sub(" ", unicodedata.normalize("NFKC", term)).strip().casefold()


def file_version(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()[:12]


# ------------------------------------------------------------------ draft <-> file data
def _keyword(item) -> dict:
    if isinstance(item, str):
        return {"term": item.strip(), "weight": 1.0, "aliases": [], "variants": [], "case_sensitive": False}
    return {
        "term": str(item.get("term", "")).strip(),
        "weight": float(item.get("weight", 1.0)),
        "aliases": [str(a).strip() for a in item.get("aliases", [])],
        "variants": [str(a).strip() for a in item.get("variants", [])],
        "case_sensitive": bool(item.get("case_sensitive", False)),
    }


def _keyword_to_data(kw: dict):
    """Compact form: a plain string unless weight / aliases / variants / case sensitivity are used."""
    if kw["weight"] == 1.0 and not kw["aliases"] and not kw.get("variants") and not kw.get("case_sensitive"):
        return kw["term"]
    item: dict = {"term": kw["term"]}
    if kw["aliases"]:
        item["aliases"] = list(kw["aliases"])
    if kw.get("variants"):
        item["variants"] = list(kw["variants"])
    if kw["weight"] != 1.0:
        item["weight"] = kw["weight"]
    if kw.get("case_sensitive"):
        item["case_sensitive"] = True
    return item


def draft_from_data(data: dict) -> dict:
    """Normalize parsed (already validated) JSON into the editable draft form."""
    draft = {k: copy.deepcopy(v) for k, v in data.items() if k != "categories"}
    for key, default in _DEFAULTS.items():
        draft.setdefault(key, copy.deepcopy(default))
    draft["evidence"] = {**_DEFAULTS["evidence"], **draft.get("evidence", {})}
    draft["normalization"] = {**_DEFAULTS["normalization"], **draft.get("normalization", {})}
    draft["categories"] = {}
    for name, body in data["categories"].items():
        draft["categories"][name] = {
            "description": body.get("description", ""),
            "weight": float(body.get("weight", 1.0)),
            "keywords": [_keyword(k) for k in body.get("keywords", [])],
            "negative_keywords": [_keyword(k) for k in body.get("negative_keywords", [])],
            "exclusions": [str(e) for e in body.get("exclusions", [])],
            "minimum_keyword_matches": body.get("minimum_keyword_matches"),
        }
    return draft


def draft_to_data(draft: dict) -> dict:
    """Compact JSON-ready form: plain strings for simple keywords, objects when weight/aliases are used."""
    out = {k: copy.deepcopy(v) for k, v in draft.items() if k != "categories"}
    out["categories"] = {}
    for name, cat in draft["categories"].items():
        keywords = [_keyword_to_data(kw) for kw in cat["keywords"]]
        body: dict = {"description": cat["description"]}
        if name not in SYSTEM_CATEGORIES:
            body["weight"] = cat["weight"]
        body["keywords"] = keywords
        if name not in SYSTEM_CATEGORIES:
            if cat.get("negative_keywords"):
                body["negative_keywords"] = [_keyword_to_data(kw) for kw in cat["negative_keywords"]]
            body["exclusions"] = list(cat["exclusions"])
            if cat.get("minimum_keyword_matches"):
                body["minimum_keyword_matches"] = int(cat["minimum_keyword_matches"])
        out["categories"][name] = body
    if out.get("normalization") == _DEFAULTS["normalization"]:
        out.pop("normalization")  # default behaviour: keep the file compact
    return out


def draft_to_text(draft: dict) -> str:
    return json.dumps(draft_to_data(draft), indent=2, ensure_ascii=False) + "\n"


def draft_from_config(config: AnalysisConfig) -> dict:
    return draft_from_data(json.loads(config.raw_json))


# ------------------------------------------------------------------ edit operations (raise ValueError)
def _check_name(draft: dict, name: str, ignore: str | None = None) -> str:
    name = name.strip()
    if not _CATEGORY_NAME_RE.match(name):
        raise ValueError("Category names may only contain letters, digits, '_' and '-' (maximum 60 characters) "
                         "because they are used as folder names.")
    for existing in draft["categories"]:
        if existing != ignore and existing.casefold() == name.casefold():
            raise ValueError(f"A category named '{existing}' already exists (names are not case-sensitive).")
    return name


def add_category(draft: dict, name: str, description: str = "") -> str:
    name = _check_name(draft, name)
    items = list(draft["categories"].items())
    first_system = next((i for i, (n, _) in enumerate(items) if n in SYSTEM_CATEGORIES), len(items))
    items.insert(first_system, (name, {"description": description.strip(), "weight": 1.0,
                                       "keywords": [], "negative_keywords": [], "exclusions": [],
                                       "minimum_keyword_matches": None}))
    draft["categories"] = dict(items)
    return name


def rename_category(draft: dict, old: str, new: str) -> str:
    if old in SYSTEM_CATEGORIES:
        raise ValueError(f"{old} is a system category and cannot be renamed.")
    if old not in draft["categories"]:
        raise ValueError(f"Unknown category '{old}'.")
    new = _check_name(draft, new, ignore=old)
    draft["categories"] = {(new if n == old else n): c for n, c in draft["categories"].items()}
    return new


def delete_category(draft: dict, name: str) -> None:
    if name in SYSTEM_CATEGORIES:
        raise ValueError(f"{name} is a system category and cannot be deleted.")
    if name not in draft["categories"]:
        raise ValueError(f"Unknown category '{name}'.")
    del draft["categories"][name]


def update_category(draft: dict, name: str, *, description: str, weight: float, exclusions: list[str],
                    minimum_keyword_matches=_UNSET) -> None:
    cat = draft["categories"][name]
    cat["description"] = description.strip()
    if name not in SYSTEM_CATEGORIES:
        if minimum_keyword_matches is not _UNSET:
            if minimum_keyword_matches in (None, 0):
                cat["minimum_keyword_matches"] = None
            elif int(minimum_keyword_matches) < 1:
                raise ValueError("Minimum distinct keywords must be at least 1 (or empty to use the global value).")
            else:
                cat["minimum_keyword_matches"] = int(minimum_keyword_matches)
        if weight <= 0:
            raise ValueError("Category weight must be greater than 0.")
        cat["weight"] = float(weight)
        cleaned, seen = [], set()
        for phrase in exclusions:
            phrase = phrase.strip()
            if phrase and term_key(phrase) not in seen:
                seen.add(term_key(phrase))
                cleaned.append(phrase)
        cat["exclusions"] = cleaned


def _taken_keys(cat: dict, skip_index: int | None = None) -> set[str]:
    keys: set[str] = set()
    for i, kw in enumerate(cat["keywords"]):
        if i != skip_index:
            keys.add(term_key(kw["term"]))
            keys.update(term_key(a) for a in [*kw["aliases"], *kw.get("variants", [])])
    return keys


def add_keywords(draft: dict, category: str, text: str) -> tuple[list[str], list[str]]:
    """Add one keyword/phrase per line (a comma also separates them if there is only one line).
    Returns (added, skipped_duplicates). Empty lines are ignored."""
    if category in SYSTEM_CATEGORIES:
        raise ValueError(f"{category} is a system category and cannot have keywords.")
    cat = draft["categories"][category]
    lines = [ln.strip() for ln in text.splitlines()]
    if len([ln for ln in lines if ln]) == 1 and "," in lines[0]:
        lines = [p.strip() for p in lines[0].split(",")]
    added, skipped = [], []
    taken = _taken_keys(cat)
    for term in lines:
        if not term:
            continue
        key = term_key(term)
        if not key:
            continue
        if key in taken:
            skipped.append(term)
            continue
        taken.add(key)
        cat["keywords"].append(_keyword(term))
        added.append(term)
    return added, skipped


def add_alias(draft: dict, category: str, term: str, alias: str) -> bool:
    """Add `alias` as a spelling/synonym of the existing keyword `term` in the draft. False if it is already
    used in this category or the keyword does not exist."""
    cat = draft["categories"][category]
    alias = alias.strip()
    key = term_key(alias)
    if not key or key in _taken_keys(cat):
        return False
    for kw in cat["keywords"]:
        if kw["term"] == term:
            kw["aliases"].append(alias)
            return True
    return False


def remove_keyword(draft: dict, category: str, term: str) -> None:
    cat = draft["categories"][category]
    cat["keywords"] = [k for k in cat["keywords"] if k["term"] != term]


def _split_list(raw) -> list[str]:
    items = raw.split(",") if isinstance(raw, str) else (raw or [])
    return [str(a).strip() for a in items if str(a).strip()]


def _rows_to_keywords(rows: list[dict], existing: list[dict], forbidden: dict[str, str] | None = None
                      ) -> tuple[list[dict], list[str]]:
    """Editor rows -> keyword dicts. A row without 'variants'/'case_sensitive' keeps the existing value."""
    errors: list[str] = []
    cleaned: list[dict] = []
    taken: dict[str, str] = dict(forbidden or {})
    old_by_key = {term_key(k["term"]): k for k in existing}
    for number, row in enumerate(rows, start=1):
        term = str(row.get("term") or "").strip()
        if not term:
            if any(row.get(k) for k in ("aliases", "variants")):
                errors.append(f"Row {number}: keyword is empty.")
            continue
        if not re.search(r"[^\W_]", term):
            errors.append(f"'{term}': a keyword needs at least one letter or digit.")
            continue
        try:
            weight = float(row.get("weight") if row.get("weight") not in (None, "") else 1.0)
        except (TypeError, ValueError):
            errors.append(f"'{term}': weight must be a number.")
            continue
        if weight <= 0:
            errors.append(f"'{term}': weight must be greater than 0.")
            continue
        old = old_by_key.get(term_key(term), {})
        aliases = _split_list(row.get("aliases"))
        variants = _split_list(row["variants"]) if "variants" in row else list(old.get("variants", []))
        case_sensitive = bool(row["case_sensitive"]) if "case_sensitive" in row and row["case_sensitive"] is not None \
            else bool(old.get("case_sensitive", False))
        bad = [p for p in [*aliases, *variants] if not re.search(r"[^\W_]", p)]
        if bad:
            errors.append(f"'{term}': '{bad[0]}' needs at least one letter or digit.")
            continue
        for phrase in [term, *aliases, *variants]:
            key = term_key(phrase)
            if key in taken and taken[key] != term:
                errors.append(f"Duplicate keyword, alias or variant '{phrase}' (already used by '{taken[key]}').")
            taken[key] = term
        cleaned.append({"term": term, "weight": weight, "aliases": aliases, "variants": variants,
                        "case_sensitive": case_sensitive})
    return cleaned, errors


def set_keywords(draft: dict, category: str, rows: list[dict]) -> list[str]:
    """Replace a category's keywords from editor rows ({term, weight, aliases, variants, case_sensitive}).
    Returns error messages; the draft is only changed when there are none."""
    cat = draft["categories"][category]
    # a duplicate inside the table is an error; a keyword must not also be a negative keyword
    cleaned, errors = _rows_to_keywords(rows, cat["keywords"])
    negative_keys = {term_key(p): n["term"] for n in cat.get("negative_keywords", [])
                     for p in [n["term"], *n["aliases"], *n.get("variants", [])]}
    for kw in cleaned:
        for phrase in [kw["term"], *kw["aliases"], *kw["variants"]]:
            if term_key(phrase) in negative_keys:
                errors.append(f"'{phrase}' is also a negative keyword of this category.")
    if not errors:
        cat["keywords"] = cleaned
    return errors


def set_negative_keywords(draft: dict, category: str, rows: list[dict]) -> list[str]:
    """Replace a category's negative keywords (terms that LOWER its score; weight = penalty)."""
    if category in SYSTEM_CATEGORIES:
        raise ValueError(f"{category} is a system category and cannot have negative keywords.")
    cat = draft["categories"][category]
    positive = {}
    for kw in cat["keywords"]:
        for phrase in [kw["term"], *kw["aliases"], *kw.get("variants", [])]:
            positive[term_key(phrase)] = kw["term"]
    cleaned, errors = _rows_to_keywords(rows, cat.get("negative_keywords", []))
    for neg in cleaned:
        for phrase in [neg["term"], *neg["aliases"], *neg["variants"]]:
            if term_key(phrase) in positive:
                errors.append(f"'{phrase}' is already a keyword of this category; it cannot also be negative.")
    if not errors:
        cat["negative_keywords"] = cleaned
    return errors


def update_settings(draft: dict, **values) -> None:
    for key, value in values.items():
        if key in ("snippet_chars", "max_snippets_per_category"):
            draft["evidence"][key] = int(value)
        elif key in _DEFAULTS["normalization"]:
            draft["normalization"][key] = bool(value)
        elif key in SETTING_KEYS:
            draft[key] = value
        else:
            raise ValueError(f"Unknown setting '{key}'.")


# ------------------------------------------------------------------ validation, diff, warnings
def validate_draft(draft: dict, floor: int = 1, source_file: Path | str = "word_analysis.json"
                   ) -> tuple[AnalysisConfig | None, list[str]]:
    try:
        return parse_analysis_bytes(draft_to_text(draft).encode("utf-8"), Path(source_file), floor), []
    except ConfigError as exc:
        return None, exc.problems


def cross_category_warnings(draft: dict) -> list[str]:
    owners: dict[str, list[str]] = {}
    for name, cat in draft["categories"].items():
        for kw in cat["keywords"]:
            for phrase in [kw["term"], *kw["aliases"], *kw.get("variants", [])]:
                owners.setdefault(term_key(phrase), [])
                if name not in owners[term_key(phrase)]:
                    owners[term_key(phrase)].append(name)
    return [f"'{key}' is used in several categories ({', '.join(cats)}). That is allowed but can make documents ambiguous."
            for key, cats in owners.items() if len(cats) > 1]


def diff_drafts(old: dict, new: dict, renames: list[tuple[str, str]] | None = None) -> list[str]:
    """Human-readable list of differences between two drafts."""
    rename_map = dict(renames or [])
    lines: list[str] = []
    mapped: set[str] = set()
    for name, old_cat in old["categories"].items():
        target = rename_map.get(name, name)
        if target not in new["categories"]:
            lines.append(f"DELETED category {name} ({len(old_cat['keywords'])} keywords)")
            continue
        mapped.add(target)
        new_cat = new["categories"][target]
        label = f"{name} -> {target}" if target != name else name
        if target != name:
            lines.append(f"RENAMED category {name} -> {target}")
        if old_cat["description"] != new_cat["description"]:
            lines.append(f"[{label}] description changed")
        if old_cat["weight"] != new_cat["weight"]:
            lines.append(f"[{label}] weight {old_cat['weight']} -> {new_cat['weight']}")
        if old_cat["exclusions"] != new_cat["exclusions"]:
            lines.append(f"[{label}] exclusions changed")
        if old_cat.get("minimum_keyword_matches") != new_cat.get("minimum_keyword_matches"):
            lines.append(f"[{label}] minimum distinct keywords {old_cat.get('minimum_keyword_matches') or 'global'} -> "
                         f"{new_cat.get('minimum_keyword_matches') or 'global'}")
        old_neg = {term_key(k["term"]): k for k in old_cat.get("negative_keywords", [])}
        new_neg = {term_key(k["term"]): k for k in new_cat.get("negative_keywords", [])}
        for key, kw in new_neg.items():
            if key not in old_neg:
                lines.append(f"[{label}] + negative keyword '{kw['term']}'")
            elif kw != old_neg[key]:
                lines.append(f"[{label}] ~ negative keyword '{kw['term']}' changed")
        for key, kw in old_neg.items():
            if key not in new_neg:
                lines.append(f"[{label}] - negative keyword '{kw['term']}'")
        old_kw = {term_key(k["term"]): k for k in old_cat["keywords"]}
        new_kw = {term_key(k["term"]): k for k in new_cat["keywords"]}
        for key, kw in new_kw.items():
            if key not in old_kw:
                lines.append(f"[{label}] + keyword '{kw['term']}'")
            elif kw != old_kw[key]:
                lines.append(f"[{label}] ~ keyword '{kw['term']}' changed (weight/aliases/variants/case)")
        for key, kw in old_kw.items():
            if key not in new_kw:
                lines.append(f"[{label}] - keyword '{kw['term']}'")
    for name, cat in new["categories"].items():
        if name not in mapped:
            lines.append(f"ADDED category {name} ({len(cat['keywords'])} keywords)")
    for key in SETTING_KEYS:
        if old.get(key) != new.get(key):
            lines.append(f"Setting {key}: {old.get(key)} -> {new.get(key)}")
    return lines


def compose_renames(existing: list[tuple[str, str]], old: str, new: str) -> list[tuple[str, str]]:
    """Track a rename; chains (A->B then B->C) collapse to A->C."""
    result = []
    chained = False
    for a, b in existing:
        if b == old:
            result.append((a, new))
            chained = True
        else:
            result.append((a, b))
    if not chained:
        result.append((old, new))
    return [(a, b) for a, b in result if a != b]


# ------------------------------------------------------------------ import / export / save / recovery
def import_draft(raw: bytes, floor: int = 1) -> dict:
    """Validate an uploaded JSON file and return it as a draft. Raises ConfigError; changes nothing else."""
    config = parse_analysis_bytes(raw, Path("imported file"), floor)
    return draft_from_config(config)


def export_text(draft: dict) -> str:
    return draft_to_text(draft)


def save_draft(draft: dict, path: Path, *, floor: int = 1, base_version: str | None = None,
               backup_dir: Path | None = None, overwrite: bool = False) -> AnalysisConfig:
    """Validate then atomically write. Refuses if the file changed on disk since the draft began,
    unless overwrite=True. The previous file is backed up first."""
    path = Path(path)
    config, problems = validate_draft(draft, floor, path)
    if problems:
        raise ConfigError(problems)
    if base_version and path.exists() and not overwrite and file_version(path.read_bytes()) != base_version:
        raise ConfigConflict("word_analysis.json was changed outside the dashboard after you started editing. "
                             "Reload it, or tick 'overwrite' to replace it with your draft (a backup is kept).")
    atomic_write_text(path, draft_to_text(draft), backup_dir=backup_dir)
    return parse_analysis_bytes(path.read_bytes(), path, floor)


def list_backups(path: Path, backup_dir: Path) -> list[Path]:
    path = Path(path)
    backup_dir = Path(backup_dir)
    return sorted(backup_dir.glob(f"{path.stem}_*{path.suffix}"), reverse=True) if backup_dir.exists() else []


def valid_backups(path: Path, backup_dir: Path, floor: int = 1) -> list[Path]:
    good = []
    for backup in list_backups(path, backup_dir):
        try:
            parse_analysis_bytes(backup.read_bytes(), backup, floor)
        except (OSError, ConfigError):
            continue
        good.append(backup)
    return good


def restore_backup(path: Path, backup: Path, *, floor: int = 1) -> AnalysisConfig:
    """Explicit recovery: replace the rules file with a *valid* backup (a broken file is kept as *.broken_*)."""
    path, backup = Path(path), Path(backup)
    raw = backup.read_bytes()
    parse_analysis_bytes(raw, backup, floor)  # raises ConfigError if the backup itself is invalid
    if path.exists():
        os.replace(path, path.with_name(f"{path.name}.broken_{datetime.now().strftime('%Y%m%d_%H%M%S')}"))
    atomic_write_text(path, raw.decode("utf-8-sig"))
    return parse_analysis_bytes(path.read_bytes(), path, floor)
