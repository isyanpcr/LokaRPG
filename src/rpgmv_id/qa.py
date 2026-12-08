"""Deterministic non-LLM EN->ID linguistic QA checks on translated MV units."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping, Sequence
from functools import lru_cache
from typing import Any

from rpgmv_id.models import (
    GameStyleProfile,
    ParsedProject,
    QAFlagCode,
    QAIssue,
    QAReport,
    TextUnit,
)
from rpgmv_id.shield import tokenize_mv_escapes

_ALPHA_RE = re.compile(r"[A-Za-z]")
_WORD_RE = re.compile(r"[A-Za-z]+(?:-[A-Za-z]+)*")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_NUM_RE = re.compile(r"\d+(?:[.,]\d+)*")
_MULTI_Q_RE = re.compile(r"\?{2,}")
_BANG_RE = re.compile(r"!+")
_ELLIPSIS_RE = re.compile(r"(?:\.\.\.|…)")
_REPEAT_SPAM_RE = re.compile(r"(.{2,30}?)\1{3,}", re.IGNORECASE)
_LAUGH_REPEAT_UNITS: frozenset[str] = frozenset({"ha", "he", "hi", "ho", "hu", "wk"})

_LOANWORDS: frozenset[str] = frozenset(
    {
        "hp",
        "mp",
        "tp",
        "exp",
        "atk",
        "def",
        "mat",
        "mdf",
        "agi",
        "luk",
        "ok",
        "okay",
        "save",
        "load",
        "item",
        "skill",
        "status",
        "level",
        "game",
        "start",
        "boss",
        "npc",
        "quest",
        "menu",
        "reset",
    }
)

_EN_STOPWORDS: frozenset[str] = frozenset(
    {
        "the",
        "is",
        "are",
        "was",
        "were",
        "am",
        "be",
        "been",
        "and",
        "or",
        "not",
        "but",
        "you",
        "your",
        "my",
        "his",
        "her",
        "their",
        "our",
        "he",
        "she",
        "they",
        "them",
        "we",
        "it",
        "its",
        "this",
        "that",
        "these",
        "those",
        "with",
        "from",
        "into",
        "for",
        "to",
        "of",
        "if",
        "have",
        "has",
        "had",
        "will",
        "would",
        "could",
        "should",
        "must",
        "can",
        "do",
        "does",
        "did",
        "what",
        "where",
        "when",
        "why",
        "how",
        "please",
        "about",
        "before",
        "after",
        "through",
        "because",
        "there",
        "here",
        "now",
        "then",
        "just",
        "very",
    }
)

_ID_STOPWORDS: frozenset[str] = frozenset(
    {
        "aku",
        "kamu",
        "kau",
        "saya",
        "anda",
        "dia",
        "kalian",
        "yang",
        "dan",
        "atau",
        "tetapi",
        "tapi",
        "namun",
        "di",
        "ke",
        "dari",
        "ini",
        "itu",
        "untuk",
        "dengan",
        "tidak",
        "jangan",
        "sudah",
        "belum",
        "sedang",
        "masih",
        "akan",
        "bisa",
        "dapat",
        "harus",
        "ada",
        "kita",
        "kami",
        "mereka",
        "telah",
        "pada",
        "dalam",
        "hanya",
        "saja",
        "juga",
        "sekarang",
        "nanti",
        "kalau",
        "jika",
        "karena",
        "agar",
        "supaya",
        "tolong",
        "silakan",
    }
)


@lru_cache(maxsize=1)
def _get_lingua_detector() -> Any | None:
    try:
        from lingua import Language, LanguageDetectorBuilder

        return LanguageDetectorBuilder.from_languages(
            Language.ENGLISH,
            Language.INDONESIAN,
        ).build()
    except ImportError:
        return None


def strip_escapes_to_plain(text: str) -> str:
    """Extract only visible prose TEXT spans without MV escape sequences."""
    pieces: list[str] = []
    for tok in tokenize_mv_escapes(text):
        if tok.kind != "TEXT" or not tok.raw:
            continue
        if pieces and pieces[-1][-1].isalnum() and tok.raw[0].isalnum():
            pieces.append(" ")
        pieces.append(tok.raw)
    return re.sub(r"\s+", " ", "".join(pieces)).strip()


def _normalize_number_token(raw: str) -> str:
    if "." in raw and "," in raw:
        last_sep = max(raw.rfind("."), raw.rfind(","))
        int_part = re.sub(r"[.,]", "", raw[:last_sep])
        frac_part = raw[last_sep + 1 :]
        return f"{int_part}.{frac_part}"
    if re.fullmatch(r"\d{1,3}(?:,\d{3}){2,}", raw) or re.fullmatch(
        r"\d{1,3}(?:\.\d{3}){2,}", raw
    ):
        return re.sub(r"[.,]", "", raw)
    match_single = re.fullmatch(r"(\d{1,3})[.,](\d{3})", raw)
    if match_single is not None and match_single.group(1) != "0":
        return match_single.group(1) + match_single.group(2)
    return raw.replace(",", ".")


def _collect_protected_phrases(
    unit: TextUnit,
    protected_terms: Sequence[str],
    style_profile: GameStyleProfile | None,
) -> tuple[str, ...]:
    phrases: dict[str, str] = {}
    for term in protected_terms:
        cleaned = term.strip()
        if cleaned:
            phrases.setdefault(cleaned, cleaned)
    if unit.speaker and unit.speaker != "NARRATOR":
        cleaned_sp = unit.speaker.strip()
        if cleaned_sp:
            phrases.setdefault(cleaned_sp, cleaned_sp)
    if style_profile is not None:
        for term, entry in style_profile.glossary.items():
            if entry.mode == "keep":
                cleaned = term.strip()
                if cleaned:
                    phrases.setdefault(cleaned, cleaned)
    return tuple(sorted(phrases.values(), key=len, reverse=True))


def _mask_protected_phrases(text: str, phrases: Sequence[str]) -> str:
    masked = text
    for phrase in phrases:
        left = r"(?<!\w)" if phrase[0].isalnum() or phrase[0] == "_" else ""
        right = r"(?!\w)" if phrase[-1].isalnum() or phrase[-1] == "_" else ""
        ignore_case = (" " in phrase) or (phrase == phrase.lower())
        flags = re.IGNORECASE if ignore_case else 0
        masked = re.sub(f"{left}{re.escape(phrase)}{right}", " ", masked, flags=flags)
        if not ignore_case:
            upper_phrase = phrase.upper()
            if upper_phrase != phrase:
                masked = re.sub(f"{left}{re.escape(upper_phrase)}{right}", " ", masked)
    return re.sub(r"\s+", " ", masked).strip()


def _strip_loanwords(words: Sequence[str]) -> list[str]:
    return [w for w in (tok.lower() for tok in words) if w not in _LOANWORDS]


def _word_boundary_search(pattern: str, text: str, *, ignore_case: bool = True) -> bool:
    cleaned = pattern.strip()
    if not cleaned:
        return False
    left = r"(?<!\w)" if cleaned[0].isalnum() or cleaned[0] == "_" else ""
    right = r"(?!\w)" if cleaned[-1].isalnum() or cleaned[-1] == "_" else ""
    flags = re.IGNORECASE if ignore_case else 0
    return re.search(f"{left}{re.escape(cleaned)}{right}", text, flags) is not None


def _keep_term_in_source(term: str, plain_src: str) -> bool:
    if plain_src.isupper() or term == term.lower():
        return _word_boundary_search(term, plain_src, ignore_case=True)
    return _word_boundary_search(term, plain_src, ignore_case=False) or _word_boundary_search(
        term.upper(),
        plain_src,
        ignore_case=False,
    )


def _keep_term_in_target(term: str, plain_dst: str) -> bool:
    cleaned = term.strip()
    if not cleaned:
        return True
    left = r"(?<!\w)" if cleaned[0].isalnum() or cleaned[0] == "_" else ""
    right = (
        r"(?:-(?:ku|mu|nya|lah|kah|pun)|ku|mu|nya)?(?!\w)"
        if cleaned[-1].isalnum() or cleaned[-1] == "_"
        else ""
    )
    return re.search(f"{left}{re.escape(cleaned)}{right}", plain_dst, re.IGNORECASE) is not None


_KTSP_NASAL: dict[str, str] = {"k": "ng", "t": "n", "s": "ny", "p": "m"}


def _glossary_target_present(target: str, plain_dst: str) -> bool:
    cleaned = target.strip()
    if not cleaned:
        return True
    left = (
        r"(?<!\w)(?:di(?:per)?|me(?:m(?:per)?|n|ng|ny)?|ber|be|ter|ke|se|pe(?:m|n|ng|ny|r)?)?"
        if cleaned[0].isalnum()
        else ""
    )
    right = (
        r"(?:kan|i|an)?(?:ku|mu|nya|lah|kah|pun)?(?!\w)"
        if cleaned[-1].isalnum()
        else ""
    )
    if re.search(f"{left}{re.escape(cleaned)}{right}", plain_dst, re.IGNORECASE) is not None:
        return True

    # Handle Indonesian meN-/peN- k-t-s-p consonant drops (e.g. serang -> menyerang).
    nasal = _KTSP_NASAL.get(cleaned[0].lower())
    if nasal and len(cleaned) > 1:
        stem = re.escape(cleaned[1:])
        return (
            re.search(
                rf"(?<!\w)(?:me|pe){nasal}{stem}{right}",
                plain_dst,
                re.IGNORECASE,
            )
            is not None
        )
    return False


def _has_spam_repetition(plain_dst: str) -> bool:
    for match in _REPEAT_SPAM_RE.finditer(plain_dst):
        unit = match.group(1).strip().lower()
        if not unit or len(set(unit)) <= 1 or unit in _LAUGH_REPEAT_UNITS:
            continue
        return True
    return False


def check_unit_qa(
    unit: TextUnit,
    translated_text: str,
    *,
    style_profile: GameStyleProfile | None = None,
    protected_terms: Sequence[str] = (),
    force_no_lingua: bool = False,
) -> list[QAIssue]:
    """Run all 5 deterministic EN->ID QA checks on one unit and return any issues."""
    plain_src = strip_escapes_to_plain(unit.source_text)
    if not plain_src or not _ALPHA_RE.search(plain_src):
        return []

    plain_dst = strip_escapes_to_plain(translated_text)
    issues: list[QAIssue] = []

    def add(code: QAFlagCode, detail: str) -> None:
        issues.append(QAIssue(unit_id=unit.unit_id, code=code, detail=detail))

    if not plain_dst:
        add("qa_empty_translation", "Translated plain text is empty")
        return issues

    protected_phrases = _collect_protected_phrases(unit, protected_terms, style_profile)
    src_masked = _mask_protected_phrases(plain_src, protected_phrases)
    dst_masked = _mask_protected_phrases(plain_dst, protected_phrases)

    # 1. Untranslated / still English detection.
    src_words = _strip_loanwords(_WORD_RE.findall(src_masked))
    dst_words_raw = _WORD_RE.findall(plain_dst)
    dst_masked_words = _WORD_RE.findall(dst_masked)
    dst_words = _strip_loanwords(dst_masked_words)

    if len(src_words) >= 3:
        src_norm = _NON_ALNUM_RE.sub(" ", plain_src.lower()).strip()
        dst_norm = _NON_ALNUM_RE.sub(" ", plain_dst.lower()).strip()
        if src_norm == dst_norm:
            add("qa_untranslated_exact", "Translation matches English source verbatim")
        else:
            src_set = set(src_words)
            dst_set = set(dst_words)
            union = src_set | dst_set
            if union and (len(src_set & dst_set) / len(union)) > 0.6:
                add("qa_high_english_overlap", "Word overlap with English source exceeds 0.6")

            en_stops = sum(1 for w in dst_words if w in _EN_STOPWORDS)
            id_stops = sum(1 for w in dst_words if w in _ID_STOPWORDS)
            lingua_words = [w for w in dst_masked_words if w.lower() not in _LOANWORDS]
            detector = None if force_no_lingua else _get_lingua_detector()
            if detector is not None and len(lingua_words) >= 2:
                from lingua import Language

                conf_values = detector.compute_language_confidence_values(" ".join(lingua_words))
                if conf_values:
                    top_lang = conf_values[0].language
                    confs = {cv.language: cv.value for cv in conf_values}
                    en_conf = confs.get(Language.ENGLISH, 0.0)
                    if top_lang == Language.ENGLISH and (
                        en_conf >= 0.75
                        or (en_conf >= 0.65 and (en_stops > 0 or id_stops == 0))
                        or en_stops > id_stops
                    ):
                        add("qa_still_english", "Language detector classified output as English")
            elif en_stops >= 2 and en_stops > id_stops:
                add("qa_still_english", "English stopwords dominate over Indonesian stopwords")

    # 2. Abnormal EN->ID length ratio bounds.
    ratio = len(plain_dst) / len(plain_src)
    if len(plain_src) >= 25:
        if ratio < 0.65 or ratio > 2.2:
            add("qa_length_ratio", f"Abnormal EN->ID length ratio {ratio:.2f} (expected 0.65-2.2)")
    elif ratio < 0.25 or ratio > 3.5:
        add("qa_length_ratio", f"Abnormal short-string length ratio {ratio:.2f} (max 3.5)")

    # 3. Lost prose numbers or emotional punctuation.
    src_nums = Counter(_normalize_number_token(n) for n in _NUM_RE.findall(plain_src))
    dst_nums = Counter(_normalize_number_token(n) for n in _NUM_RE.findall(plain_dst))
    if src_nums != dst_nums:
        add(
            "qa_lost_number",
            f"Numeric token mismatch: expected {dict(src_nums)}, got {dict(dst_nums)}",
        )

    if (
        (_MULTI_Q_RE.search(plain_src) and not _MULTI_Q_RE.search(plain_dst))
        or (_BANG_RE.search(plain_src) and not _BANG_RE.search(plain_dst))
        or (_ELLIPSIS_RE.search(plain_src) and not _ELLIPSIS_RE.search(plain_dst))
    ):
        add("qa_punctuation_drift", "Lost emotional punctuation (!, ??, or ...)")

    # 4. Indonesian affix-aware glossary compliance.
    if style_profile is not None:
        for term, entry in style_profile.glossary.items():
            if entry.mode == "keep":
                if not _keep_term_in_source(term, plain_src):
                    continue
                if not _keep_term_in_target(term, plain_dst):
                    add("qa_glossary_mismatch", f"Keep-term {term!r} missing from translation")
            elif _word_boundary_search(
                term, src_masked, ignore_case=True
            ) and not _glossary_target_present(entry.target, plain_dst):
                add(
                    "qa_glossary_mismatch",
                    f"Glossary target {entry.target!r} for {term!r} not found",
                )

    # 5. Hallucination repetition check (exempting 2x hyphenated Indonesian reduplication).
    if _has_spam_repetition(plain_dst):
        add("qa_repetition", "Repeated substring hallucination detected")
    elif len(dst_words_raw) > 10:
        unique_ratio = len({w.lower() for w in dst_words_raw}) / len(dst_words_raw)
        if unique_ratio < 0.35:
            add("qa_repetition", f"Unique token ratio too low ({unique_ratio:.2f} < 0.35)")

    return issues


def run_qa(
    parsed: ParsedProject,
    translations: Mapping[str, str],
    *,
    style_profile: GameStyleProfile | None = None,
    force_no_lingua: bool = False,
) -> QAReport:
    """Evaluate all translated eligible units and summarize unit/global QA flags."""
    unit_flags: dict[str, tuple[QAFlagCode, ...]] = {}
    all_issues: list[QAIssue] = []
    flag_counts: dict[str, int] = {}
    checked = 0
    protected_db = tuple(parsed.profile.database.protected_terms)

    for unit in parsed.units:
        if unit.protected_logic or unit.unsupported or unit.unit_id not in translations:
            continue
        checked += 1
        unit_issues = check_unit_qa(
            unit,
            translations[unit.unit_id],
            style_profile=style_profile,
            protected_terms=protected_db,
            force_no_lingua=force_no_lingua,
        )
        if unit_issues:
            codes = tuple(dict.fromkeys(issue.code for issue in unit_issues))
            unit_flags[unit.unit_id] = codes
            all_issues.extend(unit_issues)
            for code in codes:
                flag_counts[code] = flag_counts.get(code, 0) + 1

    return QAReport(
        unit_flags=unit_flags,
        issues=tuple(all_issues),
        total_checked=checked,
        total_flagged=len(unit_flags),
        flag_counts=flag_counts,
    )
