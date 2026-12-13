"""Deterministic non-LLM EN->ID linguistic QA checks on translated MV units."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping, Sequence
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from lokarpg._paths import EN_ID_DATA_DIR
from lokarpg.core.models import (
    GameStyleProfile,
    ParsedProject,
    QAFlagCode,
    QAIssue,
    QAReport,
    TextUnit,
)
from lokarpg.core.shield import is_common_english_term, tokenize_mv_escapes

DEFAULT_FORBIDDEN_WORDS_PATH = EN_ID_DATA_DIR / "forbidden_words_id.yaml"

_ALPHA_RE = re.compile(r"[A-Za-z]")
_WORD_RE = re.compile(r"[A-Za-z]+(?:-[A-Za-z]+)*")
_PLAIN_WORD_ALPHA_RE = re.compile(r"[A-Za-z]+")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_NUM_RE = re.compile(r"\d+(?:[.,]\d+)*")
_MULTI_Q_RE = re.compile(r"\?{2,}")
_BANG_RE = re.compile(r"!+")
_ELLIPSIS_RE = re.compile(r"(?:\.\.\.|…)")
_END_PUNCT_RE = re.compile(r"[.!?]+$")
_REPEAT_SPAM_RE = re.compile(r"(.{2,30}?)\1{3,}", re.IGNORECASE)
_LAUGH_REPEAT_UNITS: frozenset[str] = frozenset({"ha", "he", "hi", "ho", "hu", "wk"})
_TRAILING_CONTROL_TOKEN_KINDS: frozenset[str] = frozenset(
    {
        "ESCAPE_COLOR",
        "ESCAPE_YANFLY",
        "ESCAPE_WAIT_PAIR",
        "ESCAPE_CARET",
        "ESCAPE_SIZE",
    }
)
_UNICODE_EMOJI_UNIT = (
    r"[\U0001F300-\U0001FAFF\u2600-\u27BF]"
    r"(?:[\uFE0E\uFE0F\U0001F3FB-\U0001F3FF])?"
)
_UNICODE_EMOJI_RE = re.compile(rf"{_UNICODE_EMOJI_UNIT}(?:\u200D{_UNICODE_EMOJI_UNIT})*")
_ASCII_EMOTICON_RE = re.compile(r"(?:(?<=^)|(?<=\s))(?::\)|:D|:3|xD)(?=$|\s|[.,!?])")
_HAPAX_CONSONANT_CLUSTER_WHITELIST: frozenset[str] = frozenset(
    {
        "ngg",
        "ngk",
        "ngs",
        "ngr",
        "nst",
        "nks",
        "str",
        "ntr",
        "mbr",
        "mpr",
        "mpl",
        "skr",
        "spl",
        "spr",
        "ktr",
        "kst",
        "ksp",
        "ndr",
        "ndl",
        "ngl",
        "nkl",
        "ngh",
        "rny",
        "khl",
        "kht",
        "rkh",
        "gkr",
        "ffl",
    }
)
_CONSONANT_RUN_RE = re.compile(r"[bcdfghjklmnpqrstvwxz]{3,}")
_CLITIC_SUFFIX_RE = re.compile(r"(?:ku|mu|nya|lah|kah|pun)$")


def _compile_pattern_entries(
    entries: Any,
    *,
    require_name: bool,
) -> tuple[tuple[str, re.Pattern[str]], ...]:
    if not isinstance(entries, list):
        return ()
    compiled: list[tuple[str, re.Pattern[str]]] = []
    for item in entries:
        if isinstance(item, str):
            pat = item.strip()
            if pat:
                compiled.append((pat, re.compile(pat, re.IGNORECASE)))
        elif isinstance(item, Mapping):
            pat = str(item.get("regex") or item.get("pattern") or "").strip()
            if not pat:
                continue
            name = str(item.get("name") or pat)
            flags = 0 if item.get("case_sensitive") else re.IGNORECASE
            compiled.append((name if require_name else pat, re.compile(pat, flags)))
    return tuple(compiled)


@lru_cache(maxsize=4)
def _load_forbidden_rules(
    path_str: str,
) -> tuple[
    tuple[re.Pattern[str], ...],
    tuple[tuple[str, re.Pattern[str]], ...],
    tuple[tuple[str, re.Pattern[str]], ...],
]:
    path = Path(path_str)
    if not path.exists():
        return (), (), ()
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, Mapping):
        return (), (), ()
    word_entries = _compile_pattern_entries(raw.get("qa_forbidden_words"), require_name=False)
    word_patterns = tuple(pat for _, pat in word_entries)
    fmt_map = raw.get("qa_forbidden_formats")
    if not isinstance(fmt_map, Mapping):
        return word_patterns, (), ()
    plain_formats = _compile_pattern_entries(fmt_map.get("plain"), require_name=True)
    raw_formats = _compile_pattern_entries(fmt_map.get("raw"), require_name=True)
    return word_patterns, plain_formats, raw_formats


def _extract_end_punctuation(text: str) -> str:
    tokens = list(tokenize_mv_escapes(text))
    while tokens:
        last = tokens[-1]
        if last.kind == "TEXT" and not last.raw.strip():
            tokens.pop()
            continue
        if last.kind in _TRAILING_CONTROL_TOKEN_KINDS:
            tokens.pop()
            continue
        break
    if not tokens or tokens[-1].kind != "TEXT":
        return "bare"
    cleaned = tokens[-1].raw.rstrip().replace("\u2026", "...")
    while cleaned:
        unicode_matches = list(_UNICODE_EMOJI_RE.finditer(cleaned))
        if unicode_matches and unicode_matches[-1].end() == len(cleaned):
            cleaned = cleaned[: unicode_matches[-1].start()].rstrip()
            continue
        ascii_matches = list(_ASCII_EMOTICON_RE.finditer(cleaned))
        if ascii_matches and ascii_matches[-1].end() == len(cleaned):
            cleaned = cleaned[: ascii_matches[-1].start()].rstrip()
            continue
        break
    match = _END_PUNCT_RE.search(cleaned)
    return match.group(0) if match is not None else "bare"


def _extract_emoji_tokens(text: str) -> Counter[str]:
    counts: Counter[str] = Counter()
    for match in _UNICODE_EMOJI_RE.finditer(text):
        counts[match.group(0)] += 1
    for match in _ASCII_EMOTICON_RE.finditer(text):
        counts[match.group(0)] += 1
    return counts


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
    if re.fullmatch(r"\d{1,3}(?:,\d{3}){2,}", raw) or re.fullmatch(r"\d{1,3}(?:\.\d{3}){2,}", raw):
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
                if cleaned and (entry.category == "Actors" or not is_common_english_term(cleaned)):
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
    right = r"(?:kan|i|an)?(?:ku|mu|nya|lah|kah|pun)?(?!\w)" if cleaned[-1].isalnum() else ""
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
                if entry.category != "Actors" and is_common_english_term(term):
                    continue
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

    # 6. Zero-tolerance forbidden words / calques (run on protected-term-masked plain text).
    word_patterns, plain_formats, raw_formats = _load_forbidden_rules(
        str(DEFAULT_FORBIDDEN_WORDS_PATH)
    )
    matched_forbidden: list[str] = []
    for pat in word_patterns:
        hit = pat.search(dst_masked)
        if hit is not None:
            matched_forbidden.append(hit.group(0))
    if matched_forbidden:
        joined = ", ".join(dict.fromkeys(matched_forbidden))
        add("qa_forbidden_word", f"Forbidden word/calque matched: {joined}")

    # 7. Zero-tolerance forbidden formats (raw escapes vs plain masked text).
    for rule_name, pat in raw_formats:
        hit = pat.search(translated_text)
        if hit is not None:
            add("qa_forbidden_format", f"Forbidden raw format {rule_name!r}: {hit.group(0)!r}")
    for rule_name, pat in plain_formats:
        hit = pat.search(dst_masked)
        if hit is not None:
            add("qa_forbidden_format", f"Forbidden format {rule_name!r}: {hit.group(0)!r}")

    # 8. Strict ending punctuation parity.
    src_punct = _extract_end_punctuation(unit.source_text)
    dst_punct = _extract_end_punctuation(translated_text)
    if src_punct != dst_punct:
        add(
            "qa_end_punctuation_mismatch",
            f"Ending punctuation mismatch: source {src_punct!r} vs target {dst_punct!r}",
        )

    # 9. Unicode emoji & ASCII emoticon parity.
    src_emojis = _extract_emoji_tokens(plain_src)
    dst_emojis = _extract_emoji_tokens(plain_dst)
    if src_emojis != dst_emojis:
        add(
            "qa_emoji_parity",
            f"Emoji parity mismatch: source {dict(src_emojis)} vs target {dict(dst_emojis)}",
        )

    return issues


def _normalize_hapax_token(raw_token: str) -> str:
    lowered = raw_token.lower()
    if lowered.endswith("nya") and len(lowered) > 6:
        return lowered[:-3]
    return lowered


def _is_protected_hapax_word(word: str, protected_words: frozenset[str]) -> bool:
    if word in protected_words:
        return True
    stripped = _CLITIC_SUFFIX_RE.sub("", word)
    return bool(stripped and stripped != word and stripped in protected_words)


def _find_unwhitelisted_consonant_run(word: str) -> str | None:
    for match in _CONSONANT_RUN_RE.finditer(word):
        run = match.group(0)
        for idx in range(len(run) - 2):
            if run[idx : idx + 3] not in _HAPAX_CONSONANT_CLUSTER_WHITELIST:
                return run
    return None


def audit_hapax_legomena(
    units: Sequence[TextUnit],
    translations: Mapping[str, str],
    *,
    style_profile: GameStyleProfile | None = None,
    protected_terms: Sequence[str] = (),
) -> list[QAIssue]:
    """Flag corpus-wide hapax words that contain non-Indonesian 3+ consonant clusters."""
    global_protected_words: set[str] = set()
    for term in protected_terms:
        for tok in _PLAIN_WORD_ALPHA_RE.findall(term):
            global_protected_words.add(tok.lower())
    if style_profile is not None:
        for src_term, entry in style_profile.glossary.items():
            for phrase in (src_term, entry.target):
                for tok in _PLAIN_WORD_ALPHA_RE.findall(phrase):
                    global_protected_words.add(tok.lower())

    corpus_counts: Counter[str] = Counter()
    unit_records: list[tuple[str, list[str], frozenset[str]]] = []

    for unit in units:
        if unit.protected_logic or unit.unsupported or unit.unit_id not in translations:
            continue
        plain_dst = strip_escapes_to_plain(translations[unit.unit_id])
        if not plain_dst:
            continue
        unit_protected: set[str] = set(global_protected_words)
        for phrase in _collect_protected_phrases(unit, protected_terms, style_profile):
            for tok in _PLAIN_WORD_ALPHA_RE.findall(phrase):
                unit_protected.add(tok.lower())
        tokens = [_normalize_hapax_token(tok) for tok in _PLAIN_WORD_ALPHA_RE.findall(plain_dst)]
        if not tokens:
            continue
        corpus_counts.update(tokens)
        unit_records.append((unit.unit_id, tokens, frozenset(unit_protected)))

    issues: list[QAIssue] = []
    seen_per_unit: set[tuple[str, str]] = set()
    for unit_id, tokens, unit_protected in unit_records:
        for word in tokens:
            if corpus_counts[word] != 1:
                continue
            if _is_protected_hapax_word(word, unit_protected):
                continue
            bad_run = _find_unwhitelisted_consonant_run(word)
            if bad_run is None:
                continue
            if (unit_id, word) in seen_per_unit:
                continue
            seen_per_unit.add((unit_id, word))
            issues.append(
                QAIssue(
                    unit_id=unit_id,
                    code="qa_hapax_consonant_anomaly",
                    detail=(f"Hapax word {word!r} has unusual consonant cluster {bad_run!r}"),
                )
            )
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
    eligible_units: list[TextUnit] = []

    for unit in parsed.units:
        if unit.protected_logic or unit.unsupported or unit.unit_id not in translations:
            continue
        checked += 1
        eligible_units.append(unit)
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

    hapax_issues = audit_hapax_legomena(
        eligible_units,
        translations,
        style_profile=style_profile,
        protected_terms=protected_db,
    )
    for issue in hapax_issues:
        all_issues.append(issue)
        existing = unit_flags.get(issue.unit_id, ())
        if issue.code not in existing:
            unit_flags[issue.unit_id] = (*existing, issue.code)
            flag_counts[issue.code] = flag_counts.get(issue.code, 0) + 1

    return QAReport(
        unit_flags=unit_flags,
        issues=tuple(all_issues),
        total_checked=checked,
        total_flagged=len(unit_flags),
        flag_counts=flag_counts,
    )
