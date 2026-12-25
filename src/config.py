"""Configuration: `.env` settings, `word_analysis.json` rules, path validation, logging.

Nothing about keywords or categories is hardcoded here except the two *system*
category names that the application itself relies on.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from logging.handlers import RotatingFileHandler
from pathlib import Path

from dotenv import dotenv_values

PROJECT_DIR = Path(__file__).resolve().parent.parent

REVIEW_REQUIRED = "REVIEW_REQUIRED"
PROCESSING_ERROR = "PROCESSING_ERROR"
SYSTEM_CATEGORIES = (REVIEW_REQUIRED, PROCESSING_ERROR)

_CATEGORY_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,60}$")  # safe as a folder name


class ConfigError(Exception):
    """Raised with one or more human-readable problems."""

    def __init__(self, problems: list[str] | str):
        self.problems = [problems] if isinstance(problems, str) else list(problems)
        super().__init__("\n".join(self.problems))


# ----------------------------------------------------------------------------
# .env settings
# ----------------------------------------------------------------------------
@dataclass(frozen=True)
class Settings:
    source_dir: Path
    output_dir: Path
    word_analysis_file: Path
    database_path: Path
    report_dir: Path
    log_dir: Path
    batch_size: int = 50
    min_keyword_matches: int = 1
    max_pages_per_pdf: int = 1000
    store_full_text: bool = False
    auto_copy_enabled: bool = False
    copy_review_required: bool = False
    ocr_enabled: bool = False
    ocr_languages: str = "eng"
    tesseract_cmd: str = ""
    ocr_work_dir: Path | None = None  # optional scratch folder for OCR page images
    authorized_reviewers: str = ""    # names allowed to record review decisions; empty = any named person


MAX_REVIEWERS, MAX_REVIEWER_NAME = 100, 60


def reviewer_names(raw: str | None) -> list[str]:
    """Parse the authorized-reviewers setting (separated by new lines, commas or semicolons)."""
    names: list[str] = []
    seen: set[str] = set()
    for part in re.split(r"[\n,;]+", raw or ""):
        name = re.sub(r"[\x00-\x1f]", "", " ".join(part.split()))[:MAX_REVIEWER_NAME]
        if name and name.casefold() not in seen:
            seen.add(name.casefold())
            names.append(name)
    return names[:MAX_REVIEWERS]


def _parse_bool(name: str, raw: str, problems: list[str]) -> bool:
    value = raw.strip().lower()
    if value in ("true", "1", "yes", "on"):
        return True
    if value in ("false", "0", "no", "off", ""):
        return False
    problems.append(f"{name} must be true or false (got '{raw}').")
    return False


def _parse_int(name: str, raw: str, minimum: int, problems: list[str], default: int) -> int:
    try:
        value = int(raw.strip())
    except ValueError:
        problems.append(f"{name} must be a whole number (got '{raw}').")
        return default
    if value < minimum:
        problems.append(f"{name} must be at least {minimum} (got {value}).")
        return default
    return value


def _resolve(raw: str, base_dir: Path) -> Path:
    path = Path(raw.strip().strip('"'))
    if not path.is_absolute():
        path = base_dir / path
    return path.resolve()


def load_settings(
    env_file: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
    base_dir: Path = PROJECT_DIR,
) -> Settings:
    """Load and validate settings. Raises ConfigError listing every problem.

    If `environ` is given it is used instead of `.env` / the real environment
    (this is what the tests do).
    """
    problems: list[str] = []
    if environ is None:
        env_path = Path(env_file) if env_file else base_dir / ".env"
        if not env_path.is_file():
            raise ConfigError(
                f"Settings file not found: {env_path}. "
                "Copy '.env.example' to '.env' and edit it (see README, step 4)."
            )
        values: dict[str, str] = {k: v for k, v in dotenv_values(env_path).items() if v is not None}
    else:
        values = dict(environ)

    for key in ("PDF_SOURCE_DIR", "PDF_OUTPUT_DIR"):
        if not values.get(key, "").strip():
            problems.append(f"{key} is missing in .env (see .env.example).")

    def get(key: str, default: str) -> str:
        raw = values.get(key)
        return default if raw is None or raw.strip() == "" and key != "TESSERACT_CMD" else raw

    batch_size = _parse_int("BATCH_SIZE", get("BATCH_SIZE", "50"), 1, problems, 50)
    min_matches = _parse_int("MIN_KEYWORD_MATCHES", get("MIN_KEYWORD_MATCHES", "1"), 1, problems, 1)
    max_pages = _parse_int("MAX_PAGES_PER_PDF", get("MAX_PAGES_PER_PDF", "1000"), 1, problems, 1000)
    store_text = _parse_bool("STORE_FULL_TEXT", get("STORE_FULL_TEXT", "false"), problems)
    auto_copy = _parse_bool("AUTO_COPY_ENABLED", get("AUTO_COPY_ENABLED", "false"), problems)
    copy_review = _parse_bool("COPY_REVIEW_REQUIRED", get("COPY_REVIEW_REQUIRED", "false"), problems)
    ocr_enabled = _parse_bool("OCR_ENABLED", get("OCR_ENABLED", "false"), problems)
    ocr_languages = get("OCR_LANGUAGES", "eng").strip()
    if not re.fullmatch(r"[A-Za-z0-9_]+(\+[A-Za-z0-9_]+)*", ocr_languages):
        problems.append(f"OCR_LANGUAGES must look like 'eng' or 'eng+urd' (got '{ocr_languages}').")
        ocr_languages = "eng"

    if problems:
        raise ConfigError(problems)

    return Settings(
        source_dir=_resolve(values["PDF_SOURCE_DIR"], base_dir),
        output_dir=_resolve(values["PDF_OUTPUT_DIR"], base_dir),
        word_analysis_file=_resolve(get("WORD_ANALYSIS_FILE", "word_analysis.json"), base_dir),
        database_path=_resolve(get("DATABASE_PATH", "data/pdf_analysis.db"), base_dir),
        report_dir=_resolve(get("REPORT_DIR", "reports"), base_dir),
        log_dir=_resolve(get("LOG_DIR", "logs"), base_dir),
        batch_size=batch_size,
        min_keyword_matches=min_matches,
        max_pages_per_pdf=max_pages,
        store_full_text=store_text,
        auto_copy_enabled=auto_copy,
        copy_review_required=copy_review,
        ocr_enabled=ocr_enabled,
        ocr_languages=ocr_languages,
        tesseract_cmd=get("TESSERACT_CMD", "").strip().strip('"'),
        ocr_work_dir=_resolve(values["OCR_WORK_DIR"], base_dir) if values.get("OCR_WORK_DIR", "").strip() else None,
        authorized_reviewers=values.get("AUTHORIZED_REVIEWERS", "").strip(),
    )


# ----------------------------------------------------------------------------
# Path safety
# ----------------------------------------------------------------------------
def _is_inside(child: Path, parent: Path) -> bool:
    """True if `child` equals `parent` or lives under it (case-insensitive on Windows)."""
    try:
        return Path(child).resolve().is_relative_to(Path(parent).resolve())
    except (OSError, ValueError):
        return False


def is_inside(child: Path, parent: Path) -> bool:
    return _is_inside(child, parent)


def validate_paths(
    source_dir: Path,
    output_dir: Path,
    *,
    require_source_exists: bool = True,
    project_dir: Path = PROJECT_DIR,
) -> list[str]:
    """Return a list of problems (empty list = paths are safe to use)."""
    problems: list[str] = []
    source_dir, output_dir = Path(source_dir), Path(output_dir)
    if require_source_exists:
        if not source_dir.exists():
            problems.append(f"Source folder does not exist: {source_dir}")
        elif not source_dir.is_dir():
            problems.append(f"Source path is not a folder: {source_dir}")
    if output_dir.exists() and not output_dir.is_dir():
        problems.append(f"Destination path is not a folder: {output_dir}")
    if _is_inside(output_dir, source_dir):
        problems.append(
            "The destination folder must not be the source folder or inside it "
            f"(destination: {output_dir}, source: {source_dir})."
        )
    if _is_inside(source_dir, output_dir):
        problems.append(
            "The source folder must not be inside the destination folder "
            f"(destination: {output_dir}, source: {source_dir})."
        )
    if _is_inside(project_dir, output_dir) or _is_inside(output_dir, project_dir):
        problems.append("The destination folder must be separate from the application's project folder.")
    if output_dir.resolve().parent == output_dir.resolve():
        problems.append("The destination folder must not be a drive root.")
    return problems


def _nearest_existing_dir(path: Path) -> Path | None:
    current = Path(path)
    while True:
        if current.exists():
            return current if current.is_dir() else None
        if current.parent == current:
            return None
        current = current.parent


def validate_runtime_paths(
    source_dir: Path,
    output_dir: Path,
    report_dir: Path,
    database_path: Path,
    ocr_work_dir: Path | None = None,
    *,
    require_source_exists: bool = True,
    project_dir: Path = PROJECT_DIR,
) -> tuple[list[str], list[str]]:
    """Validate every configurable location. Returns (errors, warnings). Creates nothing."""
    errors = validate_paths(source_dir, output_dir, require_source_exists=require_source_exists, project_dir=project_dir)
    warnings: list[str] = []
    report_dir, database_path = Path(report_dir), Path(database_path)

    if report_dir.exists() and not report_dir.is_dir():
        errors.append(f"Report path is not a folder: {report_dir}")
    elif _nearest_existing_dir(report_dir) is None:
        errors.append(f"Report folder cannot be created (no existing parent folder): {report_dir}")
    if _is_inside(report_dir, source_dir):
        warnings.append("The report folder is inside the source folder. It is excluded from scanning, but a separate folder is cleaner.")

    if database_path.is_dir():
        errors.append(f"The database path must be a file, not a folder: {database_path}")
    elif database_path.suffix.lower() not in (".db", ".sqlite", ".sqlite3"):
        errors.append("The database file name must end with .db, .sqlite or .sqlite3.")
    if _nearest_existing_dir(database_path.parent) is None:
        errors.append(f"The database folder cannot be created (no existing parent folder): {database_path.parent}")
    if _is_inside(database_path, source_dir):
        warnings.append("The database is inside the source folder. It is excluded from scanning, but a separate folder is cleaner.")
    if _is_inside(database_path, output_dir):
        warnings.append("The database is inside the output folder; keep it elsewhere so output can be cleared safely.")

    if ocr_work_dir:
        ocr_work_dir = Path(ocr_work_dir)
        if ocr_work_dir.exists() and not ocr_work_dir.is_dir():
            errors.append(f"OCR working path is not a folder: {ocr_work_dir}")
        elif _nearest_existing_dir(ocr_work_dir) is None:
            errors.append(f"OCR working folder cannot be created (no existing parent folder): {ocr_work_dir}")
        if _is_inside(ocr_work_dir, source_dir):
            errors.append("The OCR working folder must not be inside the source folder.")
    return errors, warnings


def atomic_write_text(path: Path, text: str, backup_dir: Path | None = None, keep: int = 20) -> Path | None:
    """Write `text` to `path` atomically (temp file + replace). An existing file is first copied
    to `backup_dir` (timestamped). Returns the backup path, if one was made."""
    import os
    import shutil
    from datetime import datetime

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    backup: Path | None = None
    if backup_dir is not None and path.exists():
        backup_dir = Path(backup_dir)
        backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        backup = backup_dir / f"{path.stem}_{stamp}{path.suffix}"
        shutil.copy2(path, backup)
        old = sorted(backup_dir.glob(f"{path.stem}_*{path.suffix}"))
        for stale in old[:-keep]:
            stale.unlink(missing_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)
    return backup


# ----------------------------------------------------------------------------
# word_analysis.json
# ----------------------------------------------------------------------------
@dataclass(frozen=True)
class KeywordRule:
    """A keyword. `aliases` are synonyms, `variants` are spelling variations; every form counts as `term`.
    For a negative keyword `weight` is the penalty applied to the category score."""
    term: str
    weight: float = 1.0
    aliases: tuple[str, ...] = ()
    variants: tuple[str, ...] = ()
    case_sensitive: bool = False  # e.g. an acronym that must be written in capitals to count

    @property
    def forms(self) -> tuple[str, ...]:
        return (self.term, *self.aliases, *self.variants)


@dataclass(frozen=True)
class CategoryConfig:
    name: str
    description: str
    keywords: tuple[KeywordRule, ...]
    exclusions: tuple[str, ...] = ()
    weight: float = 1.0
    system: bool = False
    negative_keywords: tuple[KeywordRule, ...] = ()   # lower the score of this category when present
    minimum_keyword_matches: int | None = None        # overrides the global value for this category


@dataclass(frozen=True)
class NormalizationOptions:
    """How page text and keywords are normalized before matching (applied identically to both)."""
    join_hyphenated_line_breaks: bool = True   # "devel-\nopment" -> "development"
    normalize_arabic_script: bool = True       # Arabic/Urdu letter variants, tatweel, diacritics, digits
    ignore_latin_diacritics: bool = True       # "cafe" matches "café"


@dataclass(frozen=True)
class AnalysisConfig:
    categories: dict[str, CategoryConfig]
    minimum_keyword_matches: int
    require_manual_review_for_ambiguous_matches: bool
    ambiguity_ratio: float
    weak_score_threshold: float
    snippet_chars: int
    max_snippets_per_category: int
    source_file: Path
    content_hash: str
    raw_json: str = ""  # exact text this configuration was parsed from (used for job snapshots)
    normalization: NormalizationOptions = NormalizationOptions()

    @property
    def content_categories(self) -> list[str]:
        """Categories that contain keyword rules (everything except system categories)."""
        return [name for name, cat in self.categories.items() if not cat.system]


def _num(value: object, default: float, label: str, problems: list[str], minimum: float = 0.0) -> float:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        problems.append(f"{label} must be a number.")
        return default
    if value < minimum:
        problems.append(f"{label} must be at least {minimum}.")
        return default
    return float(value)


def _has_word_char(text: str) -> bool:
    """A phrase must contain at least one letter or digit, otherwise it would match everywhere."""
    return bool(re.search(r"[^\W_]", text))


def _text_list(raw: object, label: str, what: str, problems: list[str]) -> tuple[str, ...] | None:
    if raw is None:
        return ()
    if not isinstance(raw, list) or not all(isinstance(a, str) and a.strip() for a in raw):
        problems.append(f"{label}: '{what}' must be a list of non-empty strings.")
        return None
    bad = [a for a in raw if not _has_word_char(a)]
    if bad:
        problems.append(f"{label}: '{what}' entry {bad[0]!r} has no letters or digits.")
        return None
    return tuple(a.strip() for a in raw)


def _parse_keyword(raw: object, label: str, problems: list[str]) -> KeywordRule | None:
    if isinstance(raw, str):
        if not raw.strip():
            problems.append(f"{label}: empty keyword.")
            return None
        if not _has_word_char(raw):
            problems.append(f"{label}: keyword {raw!r} has no letters or digits.")
            return None
        return KeywordRule(term=raw.strip())
    if isinstance(raw, dict):
        term = raw.get("term")
        if not isinstance(term, str) or not term.strip():
            problems.append(f"{label}: keyword object needs a non-empty 'term'.")
            return None
        if not _has_word_char(term):
            problems.append(f"{label}: keyword {term!r} has no letters or digits.")
            return None
        aliases = _text_list(raw.get("aliases"), f"{label} ('{term}')", "aliases", problems)
        variants = _text_list(raw.get("variants"), f"{label} ('{term}')", "variants", problems)
        cs = raw.get("case_sensitive", False)
        if not isinstance(cs, bool):
            problems.append(f"{label} ('{term}'): 'case_sensitive' must be true or false.")
            return None
        if aliases is None or variants is None:
            return None
        weight = _num(raw.get("weight"), 1.0, f"{label} ('{term}') weight", problems, minimum=0.01)
        return KeywordRule(term=term.strip(), weight=weight, aliases=aliases, variants=variants, case_sensitive=cs)
    problems.append(f"{label}: keywords must be strings or objects with a 'term'.")
    return None


def _parse_keyword_list(raw: list, label: str, problems: list[str], taken: set[str] | None = None) -> list[KeywordRule]:
    rules: list[KeywordRule] = []
    seen: set[str] = set() if taken is None else taken
    for item in raw:
        rule = _parse_keyword(item, label, problems)
        if rule is None:
            continue
        key = rule.term.casefold()
        if key in seen:
            problems.append(f"{label}: duplicate keyword '{rule.term}'.")
            continue
        seen.add(key)
        rules.append(rule)
    return rules


def load_analysis_config(path: Path | str, min_matches_floor: int = 1) -> AnalysisConfig:
    """Load and validate word_analysis.json. Raises ConfigError (never falls back to defaults)."""
    path = Path(path)
    if not path.is_file():
        raise ConfigError(f"Analysis configuration file not found: {path}")
    return parse_analysis_bytes(path.read_bytes(), path, min_matches_floor)


def parse_analysis_bytes(raw_bytes: bytes, path: Path | str, min_matches_floor: int = 1) -> AnalysisConfig:
    """Parse and validate analysis rules from raw bytes (file content or an uploaded import)."""
    path = Path(path)
    try:
        data = json.loads(raw_bytes.decode("utf-8-sig"))
    except UnicodeDecodeError as exc:
        raise ConfigError(f"{path.name} must be saved as UTF-8 ({exc}).") from exc
    except json.JSONDecodeError as exc:
        raise ConfigError(
            f"{path.name} is not valid JSON: {exc.msg} (line {exc.lineno}, column {exc.colno})."
        ) from exc
    return parse_analysis_data(data, raw_bytes, path, min_matches_floor)


def parse_analysis_data(data: object, raw_bytes: bytes, path: Path | str, min_matches_floor: int = 1) -> AnalysisConfig:
    path = Path(path)
    problems: list[str] = []
    if not isinstance(data, dict):
        raise ConfigError(f"{path.name}: the top level must be a JSON object.")
    cats_raw = data.get("categories")
    if not isinstance(cats_raw, dict) or not cats_raw:
        raise ConfigError(f"{path.name}: 'categories' must be a non-empty object.")

    categories: dict[str, CategoryConfig] = {}
    for name, body in cats_raw.items():
        if not _CATEGORY_NAME_RE.match(name):
            problems.append(
                f"Category name '{name}' is invalid: use only letters, digits, '_' or '-' "
                "(it is also used as a folder name)."
            )
            continue
        if not isinstance(body, dict):
            problems.append(f"Category '{name}' must be an object.")
            continue
        system = name in SYSTEM_CATEGORIES
        kw_raw = body.get("keywords", [])
        if not isinstance(kw_raw, list):
            problems.append(f"Category '{name}': 'keywords' must be a list.")
            continue
        if system and kw_raw:
            problems.append(f"System category '{name}' must not have keywords.")
            continue
        if not system and not kw_raw:
            problems.append(f"Category '{name}' has no keywords.")
            continue
        seen: set[str] = set()
        keywords = _parse_keyword_list(kw_raw, f"Category '{name}'", problems, seen)
        neg_raw = body.get("negative_keywords", [])
        if not isinstance(neg_raw, list):
            problems.append(f"Category '{name}': 'negative_keywords' must be a list.")
            neg_raw = []
        if system and neg_raw:
            problems.append(f"System category '{name}' must not have negative keywords.")
            neg_raw = []
        positive_terms = set(seen)
        negatives = _parse_keyword_list(neg_raw, f"Category '{name}' negative keywords", problems, set())
        for neg in negatives:
            if neg.term.casefold() in positive_terms:
                problems.append(f"Category '{name}': '{neg.term}' is both a keyword and a negative keyword.")
        excl_raw = body.get("exclusions", [])
        if not isinstance(excl_raw, list) or not all(isinstance(e, str) and e.strip() for e in excl_raw):
            problems.append(f"Category '{name}': 'exclusions' must be a list of non-empty strings.")
            excl_raw = []
        elif any(not _has_word_char(e) for e in excl_raw):
            problems.append(f"Category '{name}': every exclusion phrase needs letters or digits.")
            excl_raw = []
        cat_min = body.get("minimum_keyword_matches")
        if cat_min is not None:
            cat_min = int(_num(cat_min, 1, f"Category '{name}' minimum_keyword_matches", problems, minimum=1))
        description = body.get("description", "")
        if not isinstance(description, str):
            problems.append(f"Category '{name}': 'description' must be text.")
            description = ""
        weight = _num(body.get("weight"), 1.0, f"Category '{name}' weight", problems, minimum=0.01)
        categories[name] = CategoryConfig(
            name=name,
            description=description,
            keywords=tuple(keywords),
            exclusions=tuple(e.strip() for e in excl_raw),
            weight=weight,
            system=system,
            negative_keywords=tuple(negatives),
            minimum_keyword_matches=cat_min,
        )

    for required in SYSTEM_CATEGORIES:
        if required not in cats_raw:
            problems.append(f"Required system category '{required}' is missing from 'categories'.")
    if not any(not c.system for c in categories.values()):
        problems.append("At least one category with keywords is required.")

    min_matches = _num(data.get("minimum_keyword_matches"), 1, "minimum_keyword_matches", problems, minimum=1)
    ambiguous_flag = data.get("require_manual_review_for_ambiguous_matches", True)
    if not isinstance(ambiguous_flag, bool):
        problems.append("require_manual_review_for_ambiguous_matches must be true or false.")
        ambiguous_flag = True
    ratio = _num(data.get("ambiguity_ratio"), 0.8, "ambiguity_ratio", problems, minimum=0.0)
    if ratio > 1.0:
        problems.append("ambiguity_ratio must be between 0 and 1.")
    weak = _num(data.get("weak_score_threshold"), 1.0, "weak_score_threshold", problems, minimum=0.0)
    norm_raw = data.get("normalization", {})
    norm_values: dict[str, bool] = {}
    if not isinstance(norm_raw, dict):
        problems.append("'normalization' must be an object.")
        norm_raw = {}
    for key in ("join_hyphenated_line_breaks", "normalize_arabic_script", "ignore_latin_diacritics"):
        value = norm_raw.get(key, True)
        if not isinstance(value, bool):
            problems.append(f"normalization.{key} must be true or false.")
            value = True
        norm_values[key] = value
    unknown_norm = sorted(set(norm_raw) - set(norm_values))
    if unknown_norm:
        problems.append(f"Unknown normalization option(s): {', '.join(unknown_norm)}.")
    evidence = data.get("evidence", {})
    if not isinstance(evidence, dict):
        problems.append("'evidence' must be an object.")
        evidence = {}
    snippet_chars = int(_num(evidence.get("snippet_chars"), 160, "evidence.snippet_chars", problems, minimum=40))
    max_snips = int(_num(evidence.get("max_snippets_per_category"), 3, "evidence.max_snippets_per_category", problems, minimum=1))

    if problems:
        raise ConfigError([f"{path.name}: {p}" for p in problems])

    return AnalysisConfig(
        categories=categories,
        minimum_keyword_matches=max(int(min_matches), int(min_matches_floor)),
        require_manual_review_for_ambiguous_matches=ambiguous_flag,
        ambiguity_ratio=ratio,
        weak_score_threshold=weak,
        snippet_chars=snippet_chars,
        max_snippets_per_category=max_snips,
        source_file=path.resolve(),
        content_hash=hashlib.sha256(raw_bytes).hexdigest()[:12],
        raw_json=raw_bytes.decode("utf-8-sig"),
        normalization=NormalizationOptions(**norm_values),
    )


# ----------------------------------------------------------------------------
# Logging (never log document contents)
# ----------------------------------------------------------------------------
_NEVER_LOG = {"text", "snippet", "content", "full_text", "evidence", "body", "page_text"}


class JsonFormatter(logging.Formatter):
    """One JSON object per line: ts, level, logger, event + any structured fields.
    Fields that could carry document content are dropped and long values are truncated."""

    def format(self, record: logging.LogRecord) -> str:
        from datetime import datetime, timezone

        payload: dict = {"ts": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds"),
                         "level": record.levelname, "logger": record.name, "event": record.getMessage()}
        for key, value in (getattr(record, "fields", None) or {}).items():
            if key in _NEVER_LOG:
                continue
            payload[key] = value if isinstance(value, (int, float, bool, type(None))) else str(value)[:200]
        if record.exc_info and record.exc_info[0] is not None:
            payload["error_type"] = record.exc_info[0].__name__
        return json.dumps(payload, ensure_ascii=False)


def log_event(logger: logging.Logger, event: str, level: int = logging.INFO, **fields: object) -> None:
    """Structured log entry, e.g. log_event(log, "job_finished", job_id=3, processed=50, docs_per_min=41.2)."""
    logger.log(level, event, extra={"fields": fields})


def setup_logging(log_dir: Path) -> logging.Logger:
    """JSON-lines log in <log_dir>/app.jsonl (rotating). Never receives document text."""
    logger = logging.getLogger("sdpms")
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    try:
        Path(log_dir).mkdir(parents=True, exist_ok=True)
        handler: logging.Handler = RotatingFileHandler(
            Path(log_dir) / "app.jsonl", maxBytes=5_000_000, backupCount=3, encoding="utf-8"
        )
    except OSError:
        handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    logger.addHandler(handler)
    return logger
