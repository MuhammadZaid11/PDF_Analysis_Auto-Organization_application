"""Rule-based document classifier driven entirely by the rules file (word_analysis.json).

IMPORTANT: scores here are *rule-based scores*, not statistically calibrated probabilities or
AI confidence. They only rank categories against each other for the same document.

Matching rules
* case-insensitive (unless a keyword is marked case_sensitive), whole-word/phrase matching
  ("SOP" does not match "sophisticated")
* inside a phrase, spaces, hyphens/dashes, underscores and slashes are equivalent
  ("PC-I" matches "PC I", "pc-i", "PC\u2011I"; it does not match "PC-II")
* aliases (synonyms) and variants (spelling variations) count as the keyword itself
* text and keywords are normalized the same way (NFKC, zero-width characters, optional Arabic/Urdu letter
  variants, optional Latin accents, hyphenated line breaks) so that PDF extraction quirks do not hide matches
* negative keywords lower a category's score; exclusion phrases switch a category off completely

How the primary category is chosen (the only rules, all configurable in the dashboard)
1. A category qualifies if it has at least `minimum_keyword_matches` DISTINCT keywords (per-category value wins).
2. Its score is  sum(keyword weight x repeat factor) - sum(negative keyword penalties), never below 0, times the
   category weight.  Repeat factor = 1 + 0.25 per extra occurrence, at most +1.
3. The qualified category with the highest score is the primary candidate (equal scores: the category listed
   first in the rules file).
4. If the candidate's score is below `weak_score_threshold`, the match is WEAK -> REVIEW_REQUIRED.
5. If the runner-up scores at least `ambiguity_ratio` x the candidate, the match is AMBIGUOUS -> REVIEW_REQUIRED
   (or the candidate is kept when manual review of ambiguous matches is switched off).
6. No keyword at all -> UNMATCHED -> REVIEW_REQUIRED. This never means "irrelevant".
Every category that matched is preserved in `matched_categories` / `category_scores`, not only the primary one.
"""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, field

from .config import (PROCESSING_ERROR, REVIEW_REQUIRED, AnalysisConfig, KeywordRule, NormalizationOptions)

_SEPARATORS = r"[\s\-\u2010-\u2015\u2212_/]+"
_TOKEN_SPLIT = re.compile(_SEPARATORS)
_WHITESPACE = re.compile(r"\s+")

SCORE_TYPE = "rule_based"

# match strength labels
STRONG, WEAK, AMBIGUOUS, UNMATCHED, ERROR = "strong", "weak", "ambiguous", "unmatched", "error"
STRENGTH_HELP = {
    STRONG: "Enough distinct keywords, a score above the threshold and no close competitor.",
    WEAK: "Some keywords were found but not enough evidence (too few distinct keywords or a low score).",
    AMBIGUOUS: "Two or more categories scored almost equally.",
    UNMATCHED: "No configured keyword was found (or there was no readable text). Not the same as irrelevant.",
    ERROR: "The document could not be processed.",
}

# decision rule codes (stored with every result so a decision can always be explained)
R_NO_MATCH, R_NO_TEXT = "no_keyword_found", "no_readable_text"
R_MIN_KEYWORDS, R_WEAK_SCORE = "too_few_distinct_keywords", "score_below_threshold"
R_AMBIGUOUS, R_AMBIGUOUS_KEPT, R_PRIMARY, R_ERROR = "ambiguous_categories", "ambiguous_top_kept", "primary_category", "processing_error"

_ZERO_WIDTH = {ord(c): None for c in "\u200b\u200c\u200d\u2060\ufeff\u00ad"}
_ARABIC_VARIANTS = {
    0x064A: 0x06CC, 0x0649: 0x06CC,   # Arabic yeh / alef maksura  -> Farsi/Urdu yeh
    0x0643: 0x06A9,                   # Arabic kaf                 -> Urdu kaf
    0x0647: 0x06C1,                   # Arabic heh                 -> Urdu heh goal
    0x0640: None,                     # tatweel (elongation)
    0x0670: None,                     # superscript alef
    **{c: None for c in range(0x064B, 0x0660)},                       # harakat / tanween
    **{0x0660 + i: ord("0") + i for i in range(10)},                  # Arabic-Indic digits
    **{0x06F0 + i: ord("0") + i for i in range(10)},                  # Persian/Urdu digits
}
_HYPHEN_BREAK = re.compile(r"(?<=[A-Za-z\u00C0-\u024F])[-\u2010\u2011]\s*\n\s*(?=[a-z\u00DF-\u00FF])")
_LATIN_ACCENTED = re.compile(r"[\u00C0-\u024F\u1E00-\u1EFF]")


def _strip_accent(match: re.Match[str]) -> str:
    decomposed = unicodedata.normalize("NFD", match.group(0))
    return "".join(c for c in decomposed if not unicodedata.combining(c))


class TextNormalizer:
    """Normalizes page text AND keywords identically, so both sides always compare like with like."""

    def __init__(self, options: NormalizationOptions | None = None):
        self.options = options or NormalizationOptions()
        self._table = dict(_ZERO_WIDTH)
        if self.options.normalize_arabic_script:
            self._table.update(_ARABIC_VARIANTS)

    def __call__(self, text: str) -> str:
        if not text:
            return ""
        text = unicodedata.normalize("NFKC", text)
        if not text.isascii():
            text = text.translate(self._table)
            if self.options.ignore_latin_diacritics:
                text = _LATIN_ACCENTED.sub(_strip_accent, text)
        if self.options.join_hyphenated_line_breaks and "\n" in text:
            text = _HYPHEN_BREAK.sub("", text)
        return _WHITESPACE.sub(" ", text).strip()


_DEFAULT_NORMALIZER = TextNormalizer()


def normalize_text(text: str) -> str:
    """Unicode-normalize and collapse all whitespace with the default options. Case is left alone."""
    return _DEFAULT_NORMALIZER(text)


def _phrase_pattern(phrase: str) -> str:
    tokens = [t for t in _TOKEN_SPLIT.split(phrase.strip()) if t]
    return _SEPARATORS.join(re.escape(t) for t in tokens)


def _compile(phrases: list[str], ignore_case: bool) -> re.Pattern[str]:
    ordered = sorted(set(phrases), key=len, reverse=True)
    body = "|".join(_phrase_pattern(p) for p in ordered)
    return re.compile(rf"(?<!\w)(?:{body})(?!\w)", re.IGNORECASE if ignore_case else 0)


@dataclass
class _Matcher:
    """One keyword (all its forms) compiled for fast matching.

    `needles` are the longest word of every form. A page that contains none of them cannot match, so the
    regex is only run on promising pages (measured: ~40x faster than running every regex on every page)."""
    rule: KeywordRule
    pattern: re.Pattern[str]
    needles: tuple[str, ...]
    case_sensitive: bool

    def candidate(self, text: str, lower: str) -> bool:
        haystack = text if self.case_sensitive else lower
        return any(n in haystack for n in self.needles)


def _build_matcher(rule: KeywordRule, norm: TextNormalizer) -> _Matcher:
    forms = [f for f in dict.fromkeys(norm(form) for form in rule.forms) if f]
    needles = []
    for form in forms:
        tokens = [t for t in _TOKEN_SPLIT.split(form) if t]
        longest = max(tokens, key=len)
        needles.append(longest if rule.case_sensitive else longest.lower())
    return _Matcher(rule, _compile(forms, not rule.case_sensitive), tuple(needles), rule.case_sensitive)


@dataclass
class _CategoryMatchers:
    keywords: list[_Matcher]
    negatives: list[_Matcher]
    exclusions: list[_Matcher]


@dataclass
class ClassificationResult:
    primary_category: str
    score: float
    category_scores: dict[str, float] = field(default_factory=dict)
    matched_categories: list[str] = field(default_factory=list)
    matched_keywords: list[str] = field(default_factory=list)  # canonical terms, de-duplicated
    keyword_hits: dict[str, dict[str, dict]] = field(default_factory=dict)  # cat -> term -> {count, pages}
    evidence: list[dict] = field(default_factory=list)  # {category, keyword, page, snippet, matched_text}
    evidence_pages: list[int] = field(default_factory=list)
    reason: str = ""
    needs_review: bool = False
    score_type: str = SCORE_TYPE
    strength: str = UNMATCHED
    decision_rule: str = R_NO_MATCH
    explanation: list[str] = field(default_factory=list)
    details: dict = field(default_factory=dict)  # machine-readable breakdown (stored with the result)


def _factor(count: int) -> float:
    return 1 + 0.25 * min(count - 1, 4)


class Classifier:
    def __init__(self, config: AnalysisConfig):
        self.config = config
        self.normalize = TextNormalizer(config.normalization)
        self._compiled: dict[str, _CategoryMatchers] = {}
        for name, cat in config.categories.items():
            if cat.system:
                continue
            self._compiled[name] = _CategoryMatchers(
                keywords=[_build_matcher(rule, self.normalize) for rule in cat.keywords],
                negatives=[_build_matcher(rule, self.normalize) for rule in cat.negative_keywords],
                exclusions=[_build_matcher(KeywordRule(term=e), self.normalize) for e in cat.exclusions],
            )

    def snippet(self, text: str, start: int, end: int) -> str:
        half = max(self.config.snippet_chars - (end - start), 0) // 2
        left, right = max(0, start - half), min(len(text), end + half)
        return ("..." if left > 0 else "") + text[left:right].strip() + ("..." if right < len(text) else "")

    def start(self) -> "ClassificationRun":
        """Begin an incremental classification (feed pages one at a time, then call `finish`)."""
        return ClassificationRun(self)

    def classify(self, pages: Iterable[tuple[int, str]]) -> ClassificationResult:
        run = self.start()
        for page_no, raw in pages:
            run.add_page(page_no, raw)
        return run.finish()


class ClassificationRun:
    """Single pass over the pages of one document. Only counters and a few snippets are kept in memory,
    never the page texts, so very long PDFs do not need much memory."""

    def __init__(self, clf: Classifier):
        self.clf = clf
        self.hits: dict[str, dict[str, dict]] = {}
        self.neg_hits: dict[str, dict[str, dict]] = {}
        self.excluded_by: dict[str, str] = {}
        self.pages_with_text = 0

    def _scan(self, bucket: dict, cat: str, matcher: _Matcher, text: str, lower: str, page_no: int) -> None:
        if not matcher.candidate(text, lower):
            return
        for m in matcher.pattern.finditer(text):
            entry = bucket.setdefault(cat, {}).setdefault(matcher.rule.term, {"count": 0, "pages": [], "first": None})
            entry["count"] += 1
            if page_no not in entry["pages"] and len(entry["pages"]) < 50:
                entry["pages"].append(page_no)
            if entry["first"] is None:
                entry["first"] = (page_no, self.clf.snippet(text, m.start(), m.end()), m.group(0))

    def add_page(self, page_no: int, raw: str) -> None:
        text = self.clf.normalize(raw)
        if not text:
            return
        self.pages_with_text += 1
        lower = text.lower()
        for cat, cm in self.clf._compiled.items():
            if cat in self.excluded_by:
                continue
            for ex in cm.exclusions:
                if ex.candidate(text, lower):
                    m = ex.pattern.search(text)
                    if m:
                        self.excluded_by[cat] = m.group(0).lower()
                        break
            if cat in self.excluded_by:
                continue
            for matcher in cm.keywords:
                self._scan(self.hits, cat, matcher, text, lower, page_no)
            for matcher in cm.negatives:
                self._scan(self.neg_hits, cat, matcher, text, lower, page_no)

    # ------------------------------------------------------------------ decision
    def finish(self) -> ClassificationResult:
        cfg = self.clf.config
        hits = {c: h for c, h in self.hits.items() if c not in self.excluded_by}
        notes = [f"Excluded {c} because the exclusion phrase '{p}' was found." for c, p in self.excluded_by.items()]

        scores: dict[str, float] = {}
        breakdown: dict[str, dict] = {}
        for cat_name in cfg.content_categories:
            cat = cfg.categories[cat_name]
            required = cat.minimum_keyword_matches or cfg.minimum_keyword_matches
            info: dict = {"distinct_keywords": 0, "required_keywords": required, "score": 0.0, "qualified": False,
                          "excluded_by": self.excluded_by.get(cat_name), "penalties": []}
            kw_hits = hits.get(cat_name)
            if kw_hits:
                positive = sum(r.weight * _factor(kw_hits[r.term]["count"]) for r in cat.keywords if r.term in kw_hits)
                penalty = 0.0
                for rule in cat.negative_keywords:
                    entry = self.neg_hits.get(cat_name, {}).get(rule.term)
                    if entry:
                        amount = rule.weight * _factor(entry["count"])
                        penalty += amount
                        info["penalties"].append({"term": rule.term, "count": entry["count"], "penalty": round(amount, 3)})
                scores[cat_name] = round(max(positive - penalty, 0.0) * cat.weight, 3)
                info.update(distinct_keywords=len(kw_hits), score=scores[cat_name],
                            positive_score=round(positive, 3), penalty=round(penalty, 3),
                            keywords={t: {"count": e["count"], "pages": e["pages"][:20]} for t, e in kw_hits.items()},
                            qualified=len(kw_hits) >= required and scores[cat_name] > 0)
            breakdown[cat_name] = info

        result = ClassificationResult(primary_category=REVIEW_REQUIRED, score=0.0)
        result.category_scores = dict(scores)
        result.matched_categories = [c for c in cfg.categories if c in hits]
        keywords: list[str] = []
        for cat_name in result.matched_categories:
            for rule in cfg.categories[cat_name].keywords:
                if rule.term in hits[cat_name] and rule.term not in keywords:
                    keywords.append(rule.term)
        result.matched_keywords = keywords
        result.keyword_hits = {c: {t: {"count": e["count"], "pages": e["pages"]} for t, e in kws.items()}
                               for c, kws in hits.items()}
        pages: set[int] = set()
        for kws in hits.values():
            for e in kws.values():
                pages.update(e["pages"])
        result.evidence_pages = sorted(pages)[:100]
        for cat_name in result.matched_categories:  # strongest keywords first, first occurrence of each
            ranked = sorted(hits[cat_name].items(), key=lambda kv: -kv[1]["count"])
            for term, entry in ranked[: cfg.max_snippets_per_category]:
                page_no, snippet, matched = entry["first"]
                result.evidence.append({"category": cat_name, "keyword": term, "page": page_no,
                                        "snippet": snippet, "matched_text": matched})

        thresholds = {"minimum_keyword_matches": cfg.minimum_keyword_matches, "weak_score_threshold": cfg.weak_score_threshold,
                      "ambiguity_ratio": cfg.ambiguity_ratio,
                      "manual_review_for_ambiguous": cfg.require_manual_review_for_ambiguous_matches}

        def done(strength: str, rule: str, sentences: list[str], *, review: bool, primary: str = REVIEW_REQUIRED,
                 score: float = 0.0) -> ClassificationResult:
            result.strength, result.decision_rule, result.needs_review = strength, rule, review
            result.primary_category, result.score = primary, score
            result.explanation = notes + sentences
            result.reason = " ".join(result.explanation)
            result.details = {"rule": rule, "strength": strength, "primary": primary, "thresholds": thresholds,
                              "pages_with_text": self.pages_with_text, "categories": breakdown}
            return result

        if not hits:
            return done(UNMATCHED, R_NO_MATCH, ["No configured keywords were found. This does not mean the document "
                                                "is irrelevant - manual review required."], review=True)

        qualified = {c: scores[c] for c in hits if breakdown[c]["qualified"]}
        if not qualified:
            best = max(hits, key=lambda c: (scores.get(c, 0.0), len(hits[c])))
            info = breakdown[best]
            if info["distinct_keywords"] < info["required_keywords"]:
                why = (f"only {info['distinct_keywords']} distinct keyword(s) found for {best}, "
                       f"but {info['required_keywords']} are required")
            else:
                why = f"negative keywords cancelled the evidence for {best} (score {info['score']})"
            return done(WEAK, R_MIN_KEYWORDS, [f"Weak evidence: {why}. Manual review required."], review=True,
                        score=scores.get(best, 0.0))

        order = {name: i for i, name in enumerate(cfg.categories)}
        ranking = sorted(qualified.items(), key=lambda kv: (-kv[1], order[kv[0]]))
        top_name, top_score = ranking[0]
        if top_score < cfg.weak_score_threshold:
            return done(WEAK, R_WEAK_SCORE, [f"Weak evidence: best score {top_score} for {top_name} is below the "
                                             f"threshold {cfg.weak_score_threshold}. Manual review required."],
                        review=True, score=top_score)

        ambiguous = False
        if len(ranking) > 1:
            second_name, second_score = ranking[1]
            if top_score > 0 and second_score / top_score >= cfg.ambiguity_ratio:
                ambiguous = True
                conflict = ", ".join(f"{n} ({s})" for n, s in ranking)
                if cfg.require_manual_review_for_ambiguous_matches:
                    return done(AMBIGUOUS, R_AMBIGUOUS, [f"Ambiguous: conflicting category matches {conflict}. "
                                                         "Manual review required."], review=True, score=top_score)
                notes.append(f"Close scores between {conflict}; first by score/config order was chosen.")

        others = [n for n, _ in ranking[1:]]
        penalties = breakdown[top_name]["penalties"]
        sentences = [f"Primary category {top_name} (rule-based score {top_score}) from {len(hits[top_name])} distinct "
                     f"keyword(s): {', '.join(sorted(hits[top_name]))}."
                     + (f" Also matched: {', '.join(others)}." if others else "")]
        if penalties:
            sentences.append("Score reduced by negative keywords: "
                             + ", ".join(f"{p['term']} (-{p['penalty']})" for p in penalties) + ".")
        return done(AMBIGUOUS if ambiguous else STRONG, R_AMBIGUOUS_KEPT if ambiguous else R_PRIMARY, sentences,
                    review=False, primary=top_name, score=top_score)


def no_text_classification(message: str) -> ClassificationResult:
    """A document with nothing readable (scanned / empty): it is routed to a person, never declared irrelevant."""
    result = ClassificationResult(primary_category=REVIEW_REQUIRED, score=0.0, needs_review=True, strength=UNMATCHED,
                                  decision_rule=R_NO_TEXT, reason=message, explanation=[message])
    result.details = {"rule": R_NO_TEXT, "strength": UNMATCHED, "primary": REVIEW_REQUIRED, "categories": {}}
    return result


def error_classification(message: str) -> ClassificationResult:
    """Classification for a document that could not be processed."""
    text = f"Document could not be processed: {message}"
    result = ClassificationResult(primary_category=PROCESSING_ERROR, score=0.0, reason=text, needs_review=False,
                                  strength=ERROR, decision_rule=R_ERROR, explanation=[text])
    result.details = {"rule": R_ERROR, "strength": ERROR, "primary": PROCESSING_ERROR, "categories": {}}
    return result
