"""Deterministic non-LLM EN->ID linguistic QA checks on translated MV units."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
from itertools import pairwise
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
from lokarpg.core.shield import (
    _ASTERISK_SFX_RE,
    is_common_english_term,
    is_expressive_vocalization,
    match_choice_directive_at,
    strip_inline_speaker_for_check,
    tokenize_mv_escapes,
)
from lokarpg.core.validator import find_tag_leak_issues
from lokarpg.l10n.en_id.postedit import DEFAULT_DEITY_NYA_WHITELIST

DEFAULT_FORBIDDEN_WORDS_PATH = EN_ID_DATA_DIR / "forbidden_words_id.yaml"

_ALPHA_RE = re.compile(r"[A-Za-z]")
_ALNUM_RE = re.compile(r"[A-Za-z0-9]")
_QA_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?…])\s+")
_WORD_RE = re.compile(r"[A-Za-z]+(?:-[A-Za-z]+)*")
_PLAIN_WORD_ALPHA_RE = re.compile(r"[A-Za-z]+")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_WHITESPACE_RE = re.compile(r"\s+")
_WORD_TOKEN_RE = re.compile(r"\w+")
_SEP_PUNCT_RE = re.compile(r"[.,]")
_THOUSANDS_MULTI_COMMA_RE = re.compile(r"\d{1,3}(?:,\d{3}){2,}")
_THOUSANDS_MULTI_DOT_RE = re.compile(r"\d{1,3}(?:\.\d{3}){2,}")
_THOUSANDS_SINGLE_RE = re.compile(r"(\d{1,3})[.,](\d{3})")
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
_REPEATED_CONSONANT_RE = re.compile(r"([bcdfghjklmnpqrstvwxz])\1{2,}")
_CLOCK_AMPM_RE = re.compile(r"\b(1[0-2]|0?[1-9])(?::([0-5]\d))?\s*(AM|PM)\b", re.IGNORECASE)
_SINGULAR_ARTICLE_RE = re.compile(r"\b(?:a|an|one|single)\b", re.IGNORECASE)
_CLITIC_SUFFIX_RE = re.compile(r"(?:ku|mu|nya|lah|kah|pun)$")
_VALID_ID_CLITICS: frozenset[str] = frozenset({"ku", "mu", "nya", "lah", "kah", "pun"})
_TRAILING_ALPHA_RE = re.compile(r"[A-Za-z]+$")
_CAMEL_GLUE_RE = re.compile(r"\b[A-Za-z]*[a-z]{2,}[A-Z][a-z]{2,}[A-Za-z]*\b")
_TRANSLATED_CHOICE_COND_RE = re.compile(
    r"(?:jika|apabila|kalau|bila|aktifkan|nyalakan)\s*\(\s*!?\s*(?:[svap]\s*\[|\$game|\$data)",
    re.IGNORECASE,
)
_CHOICE_COND_START_RE = re.compile(r"(?:if|en)\(")
_LOWERCASE_PRONOUN_AFTER_PUNCT_RE = re.compile(r'(?:(?<!\.)\.|[!?])\s+(?:["\'«“]\s*)?(aku|kamu)\b')
_LOWERCASE_PRONOUN_AFTER_SPEAKER_RE = re.compile(
    r"^(?:\?{2,}|[A-Z][A-Za-z0-9\'.-]*(?:\s+[A-Z0-9][A-Za-z0-9\'.-]*){0,2}):\s+"
    r'(?:["\'«“]\s*)?(aku|kamu)\b'
)
_VOWEL_OR_Y_RE = re.compile(r"[aeiouy]")
_VOCALIZATION_CONSONANTS: frozenset[str] = frozenset("bcfgkhmnprstz")
_SHORT_2_VOCALIZATIONS: frozenset[str] = frozenset({"hm", "hn", "mm", "nn", "sh", "zz"})
_EXACT_SHORT_VOCALIZATIONS: frozenset[str] = frozenset(
    {"tsk", "tch", "mph", "ngh", "rgh", "ghk", "mgh", "hgh", "ngk", "mnh", "hnh"}
)
_UPPER_ALLOWED_VOCALIZATIONS: frozenset[str] = frozenset(
    {"ngh", "nrgh", "hngh", "hmph", "tch", "tchk", "hrgh", "ghk", "rgh", "mgh", "hgh", "mph", "tsk"}
)
_NON_INTERJECTION_ACRONYMS: frozenset[str] = frozenset(
    {
        "npc",
        "rpg",
        "bgm",
        "bgs",
        "sfx",
        "dps",
        "str",
        "dmg",
        "fps",
        "rng",
        "crt",
        "mvp",
        "dlc",
        "pdf",
        "txt",
        "sql",
        "cpu",
        "gpu",
        "usb",
        "lcd",
        "gps",
        "brb",
        "wtf",
        "tbh",
        "tbd",
        "http",
        "https",
        "html",
        "php",
        "ssh",
        "ghz",
        "mhz",
        "khz",
        "chm",
        "fhd",
        "uhd",
        "rgb",
        "cmyk",
        "kph",
        "smp",
        "smk",
        "ktp",
        "pln",
        "pns",
        "tni",
        "mpr",
        "dpr",
        "kpk",
        "bnn",
        "bpjs",
        "rsvp",
        "css",
        "xml",
        "ctrl",
        "mgmt",
        "dept",
        "govt",
        "bldg",
        "blvd",
    }
)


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


def _extract_end_punctuation_from_tokens(tokens_seq: Sequence[Any]) -> str:
    tokens = list(tokens_seq)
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


def _extract_end_punctuation(text: str) -> str:
    return _extract_end_punctuation_from_tokens(tokenize_mv_escapes(text))


def _is_compatible_end_punctuation(src_punct: str, dst_punct: str) -> bool:
    if src_punct == dst_punct:
        return True
    return (src_punct, dst_punct) in {("..?", "...?"), ("..!", "...!")}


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
        "sp",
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


def _strip_escapes_from_tokens(tokens: Sequence[Any]) -> str:
    pieces: list[str] = []
    for tok in tokens:
        if tok.kind != "TEXT" or not tok.raw:
            continue
        if pieces and pieces[-1][-1].isalnum() and tok.raw[0].isalnum():
            pieces.append(" ")
        pieces.append(tok.raw)
    return _WHITESPACE_RE.sub(" ", "".join(pieces)).strip()


def strip_escapes_to_plain(text: str) -> str:
    """Extract only visible prose TEXT spans without MV escape sequences."""
    return _strip_escapes_from_tokens(tokenize_mv_escapes(text))


def _normalize_number_token(raw: str) -> str:
    if "." in raw and "," in raw:
        last_sep = max(raw.rfind("."), raw.rfind(","))
        int_part = _SEP_PUNCT_RE.sub("", raw[:last_sep])
        frac_part = raw[last_sep + 1 :]
        return f"{int_part}.{frac_part}"
    if _THOUSANDS_MULTI_COMMA_RE.fullmatch(raw) or _THOUSANDS_MULTI_DOT_RE.fullmatch(raw):
        return _SEP_PUNCT_RE.sub("", raw)
    match_single = _THOUSANDS_SINGLE_RE.fullmatch(raw)
    if match_single is not None and match_single.group(1) != "0":
        return match_single.group(1) + match_single.group(2)
    return raw.replace(",", ".")


def _reconcile_clock_numbers(
    plain_src: str,
    src_nums: Counter[str],
    dst_nums: Counter[str],
) -> tuple[Counter[str], Counter[str]]:
    rem_src = Counter(src_nums)
    rem_dst = Counter(dst_nums)
    for match in _CLOCK_AMPM_RE.finditer(plain_src):
        raw_h = match.group(1)
        mm = match.group(2)
        ampm = match.group(3).upper()
        hour = int(raw_h)
        src_tokens = [raw_h] if mm is None else [raw_h, mm]
        if not all(rem_src[tok] > 0 for tok in src_tokens):
            continue
        suffix = "00" if mm is None else mm
        candidates = [f"{hour}.{suffix}", f"{hour:02d}.{suffix}"]
        if ampm == "PM" and 1 <= hour <= 11:
            candidates.append(f"{hour + 12}.{suffix}")
        elif ampm == "AM" and hour == 12:
            candidates.extend((f"00.{suffix}", f"0.{suffix}"))
        matched_dst = next((cand for cand in candidates if rem_dst[cand] > 0), None)
        if matched_dst is not None:
            for tok in src_tokens:
                rem_src[tok] -= 1
                if rem_src[tok] <= 0:
                    del rem_src[tok]
            rem_dst[matched_dst] -= 1
            if rem_dst[matched_dst] <= 0:
                del rem_dst[matched_dst]
    return rem_src, rem_dst


def _extract_prose_numbers(text: str) -> list[str]:
    """Extract prose numeric tokens while ignoring leetspeak digits embedded inside letters."""
    numbers: list[str] = []
    length = len(text)
    for match in _NUM_RE.finditer(text):
        start, end = match.start(), match.end()
        if start > 0 and end < length and text[start - 1].isalpha() and text[end].isalpha():
            continue
        numbers.append(match.group(0))
    return numbers


def _extract_choice_conditions(text: str) -> list[str]:
    """Extract balanced MPP_ChoiceEX if(...)/en(...) directives via shield matcher."""
    conditions: list[str] = []
    pos = 0
    length = len(text)
    while pos < length:
        match = _CHOICE_COND_START_RE.search(text, pos)
        if match is None:
            break
        hit = match_choice_directive_at(text, match.start())
        if hit is not None:
            raw, end_pos = hit
            conditions.append(raw)
            pos = end_pos
        else:
            pos = match.end()
    return conditions


def _is_whitelisted_deity_nya(matched: str) -> bool:
    return matched.endswith("-Nya") and matched[:-4].lower() in DEFAULT_DEITY_NYA_WHITELIST


def _check_choice_condition_leak(unit: TextUnit, translated_text: str) -> str | None:
    """Detect translated/leaked or missing/altered MPP_ChoiceEX choice conditions."""
    leak_hit = _TRANSLATED_CHOICE_COND_RE.search(translated_text)
    if leak_hit is not None:
        return f"Translated choice condition leaked: {leak_hit.group(0)!r}"
    if unit.bucket == "CHOICE":
        src_conds = _extract_choice_conditions(unit.source_text)
        if src_conds:
            dst_conds = _extract_choice_conditions(translated_text)
            if Counter(src_conds) != Counter(dst_conds):
                return (
                    f"Choice condition directive mismatch: expected {src_conds!r}, "
                    f"got {dst_conds!r}"
                )
    return None


def _is_nonverbal_token(token: str) -> bool:
    """Return True if a single token is a pure vowel-less non-verbal vocalization."""
    compact = token.replace("-", "")
    if not compact or not compact.isascii() or not compact.isalpha():
        return False
    lower = compact.lower()
    if _VOWEL_OR_Y_RE.search(lower) is not None:
        return False
    if len(lower) < 2:
        return False
    if len(lower) == 2:
        return lower in _SHORT_2_VOCALIZATIONS and not compact.isupper()
    if lower in _NON_INTERJECTION_ACRONYMS:
        return False
    if not set(lower).issubset(_VOCALIZATION_CONSONANTS):
        return False
    if lower in _EXACT_SHORT_VOCALIZATIONS:
        return True
    distinct = len(set(lower))
    has_repeat = any(a == b for a, b in pairwise(lower))
    if has_repeat and distinct <= 3:
        return True
    if "h" in lower and distinct <= 4:
        if not compact.isupper():
            return True
        return has_repeat or lower in _UPPER_ALLOWED_VOCALIZATIONS
    return False


def _is_nonverbal_interjection(text: str) -> bool:
    """Recognize pure vowel-less non-verbal onomatopoeia / vocalization units."""
    cleaned = strip_escapes_to_plain(text) if any(ch in text for ch in ("\\", "<", "%")) else text
    if not cleaned or any(ch.isdigit() for ch in cleaned):
        return False
    tokens = _WORD_RE.findall(cleaned)
    if not tokens:
        return False
    return all(_is_nonverbal_token(tok) for tok in tokens)


def _find_lowercase_pronoun_boundary(plain_dst: str) -> list[str]:
    """Detect lowercase aku/kamu after sentence-ending .!? (not ellipsis) or speaker prefix."""
    if not plain_dst:
        return []
    hits: list[str] = []
    speaker_hit = _LOWERCASE_PRONOUN_AFTER_SPEAKER_RE.match(plain_dst)
    if speaker_hit is not None:
        hits.append(speaker_hit.group(0))
    for match in _LOWERCASE_PRONOUN_AFTER_PUNCT_RE.finditer(plain_dst):
        hits.append(match.group(0))
    return list(dict.fromkeys(hits))


def _compile_phrase_patterns(phrase: str) -> tuple[re.Pattern[str], ...]:
    left = r"(?<!\w)" if phrase[0].isalnum() or phrase[0] == "_" else ""
    right = r"(?!\w)" if phrase[-1].isalnum() or phrase[-1] == "_" else ""
    ignore_case = (" " in phrase) or (phrase == phrase.lower())
    flags = re.IGNORECASE if ignore_case else 0
    pats = [re.compile(f"{left}{re.escape(phrase)}{right}", flags)]
    if not ignore_case:
        upper_phrase = phrase.upper()
        if upper_phrase != phrase:
            pats.append(re.compile(f"{left}{re.escape(upper_phrase)}{right}"))
    return tuple(pats)


def _compile_word_boundary_re(pattern: str, *, ignore_case: bool = True) -> re.Pattern[str] | None:
    cleaned = pattern.strip()
    if not cleaned:
        return None
    left = r"(?<!\w)" if cleaned[0].isalnum() or cleaned[0] == "_" else ""
    right = r"(?!\w)" if cleaned[-1].isalnum() or cleaned[-1] == "_" else ""
    flags = re.IGNORECASE if ignore_case else 0
    return re.compile(f"{left}{re.escape(cleaned)}{right}", flags)


class _ProtectedPhraseIndex:
    """Rarest-word-indexed precompiled matcher avoiding O(N*M) regex compilation in run_qa()."""

    def __init__(self, phrases: Sequence[str]) -> None:
        self._phrase_set: set[str] = set()
        self._by_word: dict[str, list[tuple[int, int, str, tuple[re.Pattern[str], ...]]]] = {}
        self._fallback_rules: list[tuple[int, int, str, tuple[re.Pattern[str], ...]]] = []

        deduped: list[str] = []
        for phrase in phrases:
            if phrase and phrase not in self._phrase_set:
                self._phrase_set.add(phrase)
                deduped.append(phrase)

        safe_tokens_per_phrase: list[tuple[str, ...]] = []
        token_freq: Counter[str] = Counter()
        for phrase in deduped:
            if not phrase.isascii():
                safe_tokens_per_phrase.append(())
                continue
            toks = [tok.lower() for tok in _WORD_TOKEN_RE.findall(phrase)]
            if not toks:
                safe_tokens_per_phrase.append(())
                continue
            starts_word = phrase[0].isalnum() or phrase[0] == "_"
            ends_word = phrase[-1].isalnum() or phrase[-1] == "_"
            if len(toks) == 1:
                safe = (toks[0],) if (starts_word and ends_word) else ()
            else:
                candidates_tok: list[str] = []
                if starts_word:
                    candidates_tok.append(toks[0])
                candidates_tok.extend(toks[1:-1])
                if ends_word:
                    candidates_tok.append(toks[-1])
                safe = tuple(dict.fromkeys(candidates_tok))
            safe_tokens_per_phrase.append(safe)
            token_freq.update(safe)

        for idx, (phrase, safe_toks) in enumerate(
            zip(deduped, safe_tokens_per_phrase, strict=True)
        ):
            patterns = _compile_phrase_patterns(phrase)
            neg_len = -len(phrase)
            if safe_toks:
                key = min(safe_toks, key=lambda t: (token_freq[t], -len(t)))
                self._by_word.setdefault(key, []).append((neg_len, idx, phrase.lower(), patterns))
            else:
                self._fallback_rules.append((neg_len, idx, phrase.casefold(), patterns))

    def mask(
        self,
        text: str,
        *,
        extra_phrase: str | None = None,
        extra_patterns: tuple[re.Pattern[str], ...] = (),
    ) -> str:
        if not text:
            return ""
        candidates: list[tuple[int, int, tuple[re.Pattern[str], ...]]] = []
        text_lower = text.lower()
        if self._by_word:
            words = set(_WORD_TOKEN_RE.findall(text_lower))
            for word in words:
                bucket = self._by_word.get(word)
                if bucket is not None:
                    for neg_len, idx, phrase_lower, patterns in bucket:
                        if phrase_lower in text_lower:
                            candidates.append((neg_len, idx, patterns))
        if self._fallback_rules:
            folded = text.casefold()
            for neg_len, idx, cf_phrase, patterns in self._fallback_rules:
                if cf_phrase in folded:
                    candidates.append((neg_len, idx, patterns))
        if (
            extra_phrase
            and extra_patterns
            and extra_phrase not in self._phrase_set
            and extra_phrase.casefold() in text.casefold()
        ):
            candidates.append((-len(extra_phrase), -1, extra_patterns))

        if not candidates:
            return _WHITESPACE_RE.sub(" ", text).strip()

        if len(candidates) > 1:
            candidates.sort(key=lambda item: (item[0], item[1]))
        masked = text
        for _, _, patterns in candidates:
            for pat in patterns:
                masked = pat.sub(" ", masked)
        return _WHITESPACE_RE.sub(" ", masked).strip()


class _GluedEntityIndex:
    """Trie-indexed glued-entity detector running in O(len(plain_dst)) per unit."""

    def __init__(self, phrases: Sequence[str]) -> None:
        self.phrase_lower_set: set[str] = set()
        self.word_lower_set: set[str] = set()
        self._trie: dict[str, Any] = {}
        seen_entries: set[tuple[str, str, str]] = set()

        for phrase in phrases:
            cleaned = phrase.strip()
            if not cleaned:
                continue
            cleaned_lower = cleaned.lower()
            self.phrase_lower_set.add(cleaned_lower)
            for tok in _PLAIN_WORD_ALPHA_RE.findall(cleaned):
                self.word_lower_set.add(tok.lower())
            if len(cleaned) < 4:
                continue
            tail_match = _TRAILING_ALPHA_RE.search(cleaned)
            if tail_match is None:
                continue
            tail = tail_match.group(0)
            prefix = cleaned[: tail_match.start()]
            key = (cleaned, prefix, tail)
            if key in seen_entries:
                continue
            seen_entries.add(key)
            node = self._trie
            for ch in tail.lower():
                node = node.setdefault(ch, {})
            entries: list[tuple[str, str, str, bool]] = node.setdefault("", [])
            entries.append((cleaned, prefix, tail, any(c.isupper() for c in tail)))

    def find_glued(
        self,
        plain_src_lower: str,
        plain_dst: str,
        *,
        all_protected_lower: set[str] | frozenset[str] | None = None,
    ) -> list[str]:
        if not self._trie or not plain_dst:
            return []
        protected_lower = (
            all_protected_lower if all_protected_lower is not None else self.phrase_lower_set
        )
        hits: list[str] = []
        for match in _PLAIN_WORD_ALPHA_RE.finditer(plain_dst):
            tok = match.group(0)
            tok_len = len(tok)
            if tok_len < 5:
                continue
            tok_lower = tok.lower()
            node: dict[str, Any] | None = self._trie
            for idx in range(tok_len - 2):
                assert node is not None
                node = node.get(tok_lower[idx])
                if node is None:
                    break
                entries = node.get("")
                if not entries:
                    continue
                split_pos = idx + 1
                suffix = tok[split_pos:]
                if not suffix.islower() or suffix in _VALID_ID_CLITICS:
                    continue
                matched_tail = tok[:split_pos]
                for full_phrase, prefix, tail, has_upper in entries:
                    phrase_lower = full_phrase.lower()
                    if (
                        has_upper
                        and matched_tail != tail
                        and not (len(full_phrase) >= 5 and phrase_lower in plain_src_lower)
                    ):
                        continue
                    if prefix:
                        start = match.start()
                        p_start = start - len(prefix)
                        if p_start < 0:
                            continue
                        before = plain_dst[p_start:start]
                        if before.lower() != prefix.lower():
                            continue
                        if p_start > 0 and (
                            plain_dst[p_start - 1].isalnum() or plain_dst[p_start - 1] == "_"
                        ):
                            continue
                        candidate = before + tok
                    else:
                        candidate = tok
                    if (
                        len(full_phrase) == 4
                        and plain_src_lower
                        and (phrase_lower not in plain_src_lower)
                    ):
                        continue
                    cand_lower = candidate.lower()
                    if (
                        cand_lower in protected_lower
                        or cand_lower in _ID_STOPWORDS
                        or (plain_src_lower and cand_lower in plain_src_lower)
                    ):
                        continue
                    hits.append(candidate)
        return hits


@dataclass(frozen=True)
class _GlossaryKeepRule:
    term: str
    always_ci: bool
    src_ci_re: re.Pattern[str]
    src_cs_re: re.Pattern[str]
    src_upper_re: re.Pattern[str] | None
    dst_re: re.Pattern[str] | None


@dataclass(frozen=True)
class _GlossaryTranslateRule:
    term: str
    target: str
    src_ci_re: re.Pattern[str]
    dst_main_re: re.Pattern[str] | None
    dst_nasal_re: re.Pattern[str] | None


class _QAContext:
    """Precompiled per-project QA lookup tables shared across all units in run_qa()."""

    def __init__(
        self,
        protected_terms: Sequence[str],
        style_profile: GameStyleProfile | None,
    ) -> None:
        base_phrases: dict[str, str] = {}
        for term in protected_terms:
            cleaned = term.strip()
            if cleaned:
                base_phrases.setdefault(cleaned, cleaned)
        if style_profile is not None:
            for term, entry in style_profile.glossary.items():
                if entry.mode == "keep":
                    cleaned = term.strip()
                    if cleaned and (
                        entry.category == "Actors" or not is_common_english_term(cleaned)
                    ):
                        base_phrases.setdefault(cleaned, cleaned)
        ordered = sorted(base_phrases.values(), key=len, reverse=True)
        self.phrase_index = _ProtectedPhraseIndex(ordered)
        self.glued_entity_index = _GluedEntityIndex(ordered)
        self._speaker_patterns: dict[str, tuple[re.Pattern[str], ...]] = {}
        self._speaker_glued_indices: dict[str, _GluedEntityIndex] = {}
        self.keep_rules: list[_GlossaryKeepRule] = []
        self.translate_rules: list[_GlossaryTranslateRule] = []

        if style_profile is not None:
            for term, entry in style_profile.glossary.items():
                if entry.mode == "keep":
                    if entry.category != "Actors" and is_common_english_term(term):
                        continue
                    src_ci = _compile_word_boundary_re(term, ignore_case=True)
                    src_cs = _compile_word_boundary_re(term, ignore_case=False)
                    if src_ci is None or src_cs is None:
                        continue
                    upper_term = term.upper()
                    src_upper = (
                        _compile_word_boundary_re(upper_term, ignore_case=False)
                        if upper_term != term
                        else None
                    )
                    cleaned_t = term.strip()
                    dst_re: re.Pattern[str] | None = None
                    if cleaned_t:
                        left = r"(?<!\w)" if cleaned_t[0].isalnum() or cleaned_t[0] == "_" else ""
                        right = (
                            r"(?:-(?:ku|mu|nya|lah|kah|pun)|ku|mu|nya)?(?!\w)"
                            if cleaned_t[-1].isalnum() or cleaned_t[-1] == "_"
                            else ""
                        )
                        dst_re = re.compile(f"{left}{re.escape(cleaned_t)}{right}", re.IGNORECASE)
                    self.keep_rules.append(
                        _GlossaryKeepRule(
                            term=term,
                            always_ci=(term == term.lower()),
                            src_ci_re=src_ci,
                            src_cs_re=src_cs,
                            src_upper_re=src_upper,
                            dst_re=dst_re,
                        )
                    )
                else:
                    src_ci = _compile_word_boundary_re(term, ignore_case=True)
                    if src_ci is None:
                        continue
                    cleaned_tgt = entry.target.strip()
                    dst_main: re.Pattern[str] | None = None
                    dst_nasal: re.Pattern[str] | None = None
                    if cleaned_tgt:
                        left = (
                            r"(?<!\w)(?:di(?:per)?|me(?:m(?:per)?|n|ng|ny)?|"
                            r"ber|be|ter|ke|se|pe(?:m|n|ng|ny|r)?)?"
                            if cleaned_tgt[0].isalnum()
                            else ""
                        )
                        right = (
                            r"(?:kan|i|an)?(?:ku|mu|nya|lah|kah|pun)?(?!\w)"
                            if cleaned_tgt[-1].isalnum()
                            else ""
                        )
                        dst_main = re.compile(
                            f"{left}{re.escape(cleaned_tgt)}{right}",
                            re.IGNORECASE,
                        )
                        nasal = _KTSP_NASAL.get(cleaned_tgt[0].lower())
                        if nasal and len(cleaned_tgt) > 1:
                            stem = re.escape(cleaned_tgt[1:])
                            dst_nasal = re.compile(
                                rf"(?<!\w)(?:me|pe){nasal}{stem}{right}",
                                re.IGNORECASE,
                            )
                    self.translate_rules.append(
                        _GlossaryTranslateRule(
                            term=term,
                            target=entry.target,
                            src_ci_re=src_ci,
                            dst_main_re=dst_main,
                            dst_nasal_re=dst_nasal,
                        )
                    )

    def speaker_patterns(self, speaker: str) -> tuple[re.Pattern[str], ...]:
        pats = self._speaker_patterns.get(speaker)
        if pats is None:
            pats = _compile_phrase_patterns(speaker)
            self._speaker_patterns[speaker] = pats
        return pats

    def speaker_glued_index(self, speaker: str) -> _GluedEntityIndex:
        idx = self._speaker_glued_indices.get(speaker)
        if idx is None:
            idx = _GluedEntityIndex((speaker,))
            self._speaker_glued_indices[speaker] = idx
        return idx


def _find_glued_entities(
    plain_src: str,
    plain_dst: str,
    protected_phrases: Sequence[str],
    qa_context: _QAContext | None,
) -> list[str]:
    """Detect glued protected entities and broken CamelCase merges in translated text."""
    if not plain_dst:
        return []
    plain_src_lower = plain_src.lower()
    hits: list[str] = []
    protected_words_lower: set[str] | frozenset[str]

    if qa_context is not None:
        base_idx = qa_context.glued_entity_index
        extra_phrases = [
            p.strip()
            for p in protected_phrases
            if p and p.strip() and p.strip().lower() not in base_idx.phrase_lower_set
        ]
        if extra_phrases:
            combined_phrases = base_idx.phrase_lower_set | {p.lower() for p in extra_phrases}
            combined_words = set(base_idx.word_lower_set)
            for phrase in extra_phrases:
                for tok in _PLAIN_WORD_ALPHA_RE.findall(phrase):
                    combined_words.add(tok.lower())
            hits.extend(
                base_idx.find_glued(
                    plain_src_lower,
                    plain_dst,
                    all_protected_lower=combined_phrases,
                )
            )
            if len(extra_phrases) == 1:
                extra_idx = qa_context.speaker_glued_index(extra_phrases[0])
            else:
                extra_idx = _GluedEntityIndex(extra_phrases)
            hits.extend(
                extra_idx.find_glued(
                    plain_src_lower,
                    plain_dst,
                    all_protected_lower=combined_phrases,
                )
            )
            protected_words_lower = combined_words
        else:
            hits.extend(base_idx.find_glued(plain_src_lower, plain_dst))
            protected_words_lower = base_idx.word_lower_set
    else:
        local_idx = _GluedEntityIndex(protected_phrases)
        hits.extend(local_idx.find_glued(plain_src_lower, plain_dst))
        protected_words_lower = local_idx.word_lower_set

    for match in _CAMEL_GLUE_RE.finditer(plain_dst):
        tok = match.group(0)
        tok_lower = tok.lower()
        if (plain_src_lower and tok_lower in plain_src_lower) or (
            tok_lower in protected_words_lower
        ):
            continue
        hits.append(tok)

    return list(dict.fromkeys(hits))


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
    if not text or not phrases:
        return _WHITESPACE_RE.sub(" ", text).strip()
    return _ProtectedPhraseIndex(phrases).mask(text)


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
    _qa_context: _QAContext | None = None,
    _plain_dst_out: dict[str, str] | None = None,
) -> list[QAIssue]:
    """Run deterministic EN->ID QA checks on one unit and return any issues."""
    src_tokens = tokenize_mv_escapes(unit.source_text)
    dst_tokens = tokenize_mv_escapes(translated_text)
    plain_src = _strip_escapes_from_tokens(src_tokens)
    choice_cond_issue = _check_choice_condition_leak(unit, translated_text)
    tag_leak_issues = find_tag_leak_issues(
        unit.source_text,
        translated_text,
        src_tokens=src_tokens,
        dst_tokens=dst_tokens,
    )
    early_issues: list[QAIssue] = []
    if choice_cond_issue is not None:
        early_issues.append(
            QAIssue(
                unit_id=unit.unit_id,
                code="qa_choice_condition_leak",
                detail=choice_cond_issue,
            )
        )
    if tag_leak_issues:
        early_issues.append(
            QAIssue(
                unit_id=unit.unit_id,
                code="qa_tag_leak",
                detail="; ".join(iss.message for iss in tag_leak_issues),
            )
        )

    if not plain_src or not _ALPHA_RE.search(plain_src):
        return early_issues

    src_sp_prefix, src_body_raw = (
        strip_inline_speaker_for_check(plain_src) if unit.bucket == "DIALOGUE" else ("", plain_src)
    )
    src_body = src_body_raw.strip() if src_sp_prefix else plain_src
    if src_sp_prefix and (not src_body or not _ALPHA_RE.search(src_body)):
        return early_issues

    plain_dst = _strip_escapes_from_tokens(dst_tokens)
    if _plain_dst_out is not None and plain_dst:
        _plain_dst_out[unit.unit_id] = plain_dst
    issues: list[QAIssue] = []

    def add(code: QAFlagCode, detail: str) -> None:
        issues.append(QAIssue(unit_id=unit.unit_id, code=code, detail=detail))

    if src_sp_prefix:
        _, dst_body_raw = strip_inline_speaker_for_check(plain_dst, expected_prefix=src_sp_prefix)
        dst_body = dst_body_raw.strip()
    else:
        dst_body = plain_dst

    if not plain_dst or not _ALNUM_RE.search(dst_body):
        add("qa_empty_translation", "Translated plain text is empty")
        issues.extend(early_issues)
        return issues

    protected_phrases: tuple[str, ...] = ()
    extra_sp: str | None = None
    if _qa_context is not None:
        extra_pats: tuple[re.Pattern[str], ...] = ()
        if unit.speaker and unit.speaker != "NARRATOR":
            cleaned_sp = unit.speaker.strip()
            if cleaned_sp:
                extra_sp = cleaned_sp
                extra_pats = _qa_context.speaker_patterns(cleaned_sp)
        src_masked = _qa_context.phrase_index.mask(
            plain_src,
            extra_phrase=extra_sp,
            extra_patterns=extra_pats,
        )
        dst_masked = _qa_context.phrase_index.mask(
            plain_dst,
            extra_phrase=extra_sp,
            extra_patterns=extra_pats,
        )
        src_check_masked = (
            _qa_context.phrase_index.mask(
                src_body,
                extra_phrase=extra_sp,
                extra_patterns=extra_pats,
            )
            if src_sp_prefix
            else src_masked
        )
        dst_check_masked = (
            _qa_context.phrase_index.mask(
                dst_body,
                extra_phrase=extra_sp,
                extra_patterns=extra_pats,
            )
            if src_sp_prefix
            else dst_masked
        )
    else:
        protected_phrases = _collect_protected_phrases(unit, protected_terms, style_profile)
        src_masked = _mask_protected_phrases(plain_src, protected_phrases)
        dst_masked = _mask_protected_phrases(plain_dst, protected_phrases)
        src_check_masked = (
            _mask_protected_phrases(src_body, protected_phrases) if src_sp_prefix else src_masked
        )
        dst_check_masked = (
            _mask_protected_phrases(dst_body, protected_phrases) if src_sp_prefix else dst_masked
        )

    is_nonverbal = (
        _is_nonverbal_interjection(src_body)
        or is_expressive_vocalization(src_body)
        or (
            bool(src_check_masked)
            and (
                _is_nonverbal_interjection(src_check_masked)
                or is_expressive_vocalization(src_check_masked)
            )
        )
    )

    # 1. Untranslated / still English detection.
    src_words = _strip_loanwords(_WORD_RE.findall(_ASTERISK_SFX_RE.sub(" ", src_check_masked)))
    dst_words_raw = _WORD_RE.findall(plain_dst)
    dst_masked_words = _WORD_RE.findall(dst_check_masked)
    dst_words = _strip_loanwords(dst_masked_words)

    if not is_nonverbal and len(src_words) >= 3:
        src_norm = _NON_ALNUM_RE.sub(" ", src_body.lower()).strip()
        dst_norm = _NON_ALNUM_RE.sub(" ", dst_body.lower()).strip()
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
            still_english_flagged = False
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
                        still_english_flagged = True
            if not still_english_flagged and en_stops >= 2 and en_stops > id_stops:
                add("qa_still_english", "English stopwords dominate over Indonesian stopwords")
                still_english_flagged = True

            if not still_english_flagged:
                src_sents = [
                    s.strip() for s in _QA_SENTENCE_SPLIT_RE.split(src_check_masked) if s.strip()
                ]
                dst_sents = [
                    s.strip() for s in _QA_SENTENCE_SPLIT_RE.split(dst_check_masked) if s.strip()
                ]
                if len(dst_sents) >= 2 or len(src_sents) >= 2:
                    src_sent_norms = {
                        _NON_ALNUM_RE.sub(" ", s.lower()).strip() for s in src_sents if s.strip()
                    }
                    for dst_sent in dst_sents:
                        sent_non_loan = [
                            w for w in _WORD_RE.findall(dst_sent) if w.lower() not in _LOANWORDS
                        ]
                        if len(sent_non_loan) < 4:
                            continue
                        dst_sent_norm = _NON_ALNUM_RE.sub(" ", dst_sent.lower()).strip()
                        if dst_sent_norm in src_sent_norms:
                            add(
                                "qa_still_english",
                                "Sentence in multi-sentence output matches English source",
                            )
                            break
                        if detector is not None:
                            from lingua import Language

                            sent_confs = detector.compute_language_confidence_values(
                                " ".join(sent_non_loan)
                            )
                            sent_en_stops = sum(
                                1 for tok in sent_non_loan if tok.lower() in _EN_STOPWORDS
                            )
                            if sent_confs:
                                sent_top = sent_confs[0].language
                                sent_conf_map = {cv.language: cv.value for cv in sent_confs}
                                if (
                                    sent_top == Language.ENGLISH
                                    and sent_conf_map.get(Language.ENGLISH, 0.0) >= 0.85
                                    and sent_en_stops >= 1
                                ):
                                    add(
                                        "qa_still_english",
                                        "Sentence in multi-sentence output classified as English",
                                    )
                                    break

    # 2. Abnormal EN->ID length ratio bounds.
    if not is_nonverbal and src_body:
        ratio = len(dst_body) / len(src_body)
        if len(src_body) >= 25:
            if ratio < 0.65 or ratio > 2.2:
                add(
                    "qa_length_ratio",
                    f"Abnormal EN->ID length ratio {ratio:.2f} (expected 0.65-2.2)",
                )
        elif ratio < 0.25 or ratio > 3.5:
            add("qa_length_ratio", f"Abnormal short-string length ratio {ratio:.2f} (max 3.5)")

    # 3. Lost prose numbers or emotional punctuation.
    src_nums = Counter(_normalize_number_token(n) for n in _extract_prose_numbers(plain_src))
    dst_nums = Counter(_normalize_number_token(n) for n in _extract_prose_numbers(plain_dst))
    rem_src_nums, rem_dst_nums = _reconcile_clock_numbers(plain_src, src_nums, dst_nums)
    if rem_src_nums != rem_dst_nums:
        missing_nums = rem_src_nums - rem_dst_nums
        extra_nums = rem_dst_nums - rem_src_nums
        is_singular_article_one = (
            not missing_nums
            and extra_nums == Counter({"1": 1})
            and _SINGULAR_ARTICLE_RE.search(plain_src) is not None
        )
        if not is_singular_article_one:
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

    # 4. Indonesian affix-aware glossary compliance (body-only so locked Speaker: prefixes pass).
    if _qa_context is not None:
        src_is_upper = src_body.isupper()
        for keep_rule in _qa_context.keep_rules:
            if src_is_upper or keep_rule.always_ci:
                in_src = keep_rule.src_ci_re.search(src_body) is not None
            else:
                in_src = keep_rule.src_cs_re.search(src_body) is not None or (
                    keep_rule.src_upper_re is not None
                    and keep_rule.src_upper_re.search(src_body) is not None
                )
            if in_src and keep_rule.dst_re is not None and not keep_rule.dst_re.search(dst_body):
                add(
                    "qa_glossary_mismatch",
                    f"Keep-term {keep_rule.term!r} missing from translation",
                )
        for tr_rule in _qa_context.translate_rules:
            if tr_rule.src_ci_re.search(src_check_masked) is not None:
                found = tr_rule.dst_main_re is None or (
                    tr_rule.dst_main_re.search(dst_body) is not None
                    or (
                        tr_rule.dst_nasal_re is not None
                        and tr_rule.dst_nasal_re.search(dst_body) is not None
                    )
                )
                if not found:
                    add(
                        "qa_glossary_mismatch",
                        f"Glossary target {tr_rule.target!r} for {tr_rule.term!r} not found",
                    )
    elif style_profile is not None:
        for term, entry in style_profile.glossary.items():
            if entry.mode == "keep":
                if entry.category != "Actors" and is_common_english_term(term):
                    continue
                if not _keep_term_in_source(term, src_body):
                    continue
                if not _keep_term_in_target(term, dst_body):
                    add("qa_glossary_mismatch", f"Keep-term {term!r} missing from translation")
            elif _word_boundary_search(
                term, src_check_masked, ignore_case=True
            ) and not _glossary_target_present(entry.target, dst_body):
                add(
                    "qa_glossary_mismatch",
                    f"Glossary target {entry.target!r} for {term!r} not found",
                )

    # 5. Hallucination repetition check (exempting reduplication and source vocalizations).
    skip_nonverbal_rep = is_nonverbal and (
        len(_WORD_RE.findall(dst_body)) <= len(_WORD_RE.findall(src_body)) + 2
    )
    if not skip_nonverbal_rep:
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
        if rule_name == "hyphen_suffixed_loanword":
            for hit in pat.finditer(dst_masked):
                matched = hit.group(0)
                stem = matched.rsplit("-", 1)[0]
                if stem.isupper() or _is_whitelisted_deity_nya(matched):
                    continue
                add("qa_forbidden_format", f"Forbidden format {rule_name!r}: {matched!r}")
                break
            continue
        hit = pat.search(dst_masked)
        if hit is not None:
            add("qa_forbidden_format", f"Forbidden format {rule_name!r}: {hit.group(0)!r}")

    # 8. Strict ending punctuation parity.
    src_punct = _extract_end_punctuation_from_tokens(src_tokens)
    dst_punct = _extract_end_punctuation_from_tokens(dst_tokens)
    if not _is_compatible_end_punctuation(src_punct, dst_punct):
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

    # 10. MPP_ChoiceEX choice condition leaks and leaked placeholder/angle tags.
    issues.extend(early_issues)

    # 11. Glued protected entity or broken CamelCase merge.
    glued_extra: Sequence[str] = (
        ((extra_sp,) if extra_sp else ()) if _qa_context is not None else protected_phrases
    )
    glued_hits = _find_glued_entities(plain_src, plain_dst, glued_extra, _qa_context)
    if glued_hits:
        joined = ", ".join(glued_hits)
        add("qa_glued_entity", f"Glued entity or broken CamelCase merge: {joined}")

    # 12. Lowercase aku/kamu after sentence boundary or speaker prefix.
    pronoun_hits = _find_lowercase_pronoun_boundary(plain_dst)
    if pronoun_hits:
        joined = ", ".join(pronoun_hits)
        add(
            "qa_lowercase_pronoun_boundary",
            f"Lowercase pronoun after sentence/speaker boundary: {joined}",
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
    collapsed = _REPEATED_CONSONANT_RE.sub(r"\1", word)
    for match in _CONSONANT_RUN_RE.finditer(collapsed):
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
    _precomputed_plain_dst: Mapping[str, str] | None = None,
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

    global_protected_frozen = frozenset(global_protected_words)
    speaker_words_cache: dict[str, frozenset[str]] = {}
    corpus_counts: Counter[str] = Counter()
    unit_records: list[tuple[str, list[str], frozenset[str]]] = []

    for unit in units:
        if unit.protected_logic or unit.unsupported or unit.unit_id not in translations:
            continue
        if _precomputed_plain_dst is not None and unit.unit_id in _precomputed_plain_dst:
            plain_dst = _precomputed_plain_dst[unit.unit_id]
        else:
            plain_dst = strip_escapes_to_plain(translations[unit.unit_id])
        if not plain_dst:
            continue
        speaker_protected: frozenset[str] = frozenset()
        if unit.speaker and unit.speaker != "NARRATOR":
            cleaned_sp = unit.speaker.strip()
            if cleaned_sp:
                cached_sp = speaker_words_cache.get(cleaned_sp)
                if cached_sp is None:
                    cached_sp = frozenset(
                        tok.lower() for tok in _PLAIN_WORD_ALPHA_RE.findall(cleaned_sp)
                    )
                    speaker_words_cache[cleaned_sp] = cached_sp
                speaker_protected = cached_sp
        tokens = [_normalize_hapax_token(tok) for tok in _PLAIN_WORD_ALPHA_RE.findall(plain_dst)]
        if not tokens:
            continue
        corpus_counts.update(tokens)
        unit_records.append((unit.unit_id, tokens, speaker_protected))

    issues: list[QAIssue] = []
    seen_per_unit: set[tuple[str, str]] = set()
    for unit_id, tokens, speaker_protected in unit_records:
        for word in tokens:
            if corpus_counts[word] != 1:
                continue
            if _is_protected_hapax_word(word, global_protected_frozen) or (
                bool(speaker_protected) and _is_protected_hapax_word(word, speaker_protected)
            ):
                continue
            if _is_nonverbal_interjection(word) or is_expressive_vocalization(word):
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
    qa_context = _QAContext(protected_db, style_profile)
    eligible_units: list[TextUnit] = []
    plain_dst_cache: dict[str, str] = {}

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
            _qa_context=qa_context,
            _plain_dst_out=plain_dst_cache,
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
        _precomputed_plain_dst=plain_dst_cache,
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
