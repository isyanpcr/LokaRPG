"""Deterministic non-LLM EN->ID linguistic QA checks on translated MV units."""

from __future__ import annotations

import bisect
import re
import unicodedata
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from itertools import pairwise
from pathlib import Path
from typing import Any, Literal

import yaml

from lokarpg._paths import EN_ID_DATA_DIR
from lokarpg.core.models import (
    POLYSEMOUS_STAT_TERMS,
    STAT_GLOSSARY_CATEGORIES,
    EscapeToken,
    GameStyleProfile,
    GlossaryTerm,
    ParsedProject,
    QAFlagCode,
    QAIssue,
    QAReport,
    QASeverity,
    TextUnit,
    UnitBucket,
    is_active_keep_glossary_term,
    is_exempt_keep_category,
)
from lokarpg.core.script_detect import (
    CJK_PUNCT_RE,
    CJK_SCRIPT_RE,
    detect_project_source_lang,
    has_translatable_script,
    is_han_codepoint,
    is_hiragana_codepoint,
    is_katakana_codepoint,
)
from lokarpg.core.shield import (
    _ACTOR_KANJI_SUFFIXES,
    is_common_english_term,
    is_expressive_vocalization,
    match_choice_directive_at,
    normalize_for_translation,
    strip_asterisk_sfx,
    strip_inline_speaker_for_check,
    strip_ruby_tags,
    tokenize_mv_escapes,
)
from lokarpg.core.validator import find_tag_leak_issues
from lokarpg.engines.rm_json.external_l10n import has_csv_formula_prefix
from lokarpg.l10n.en_id.postedit import (
    _JP_FORMAL_SPEAKERS,  # noqa: F401
    _JP_FORMAL_SUFFIXES,  # noqa: F401
    DEFAULT_AMBIGUOUS_DEITY_NYA_STEMS,
    DEFAULT_DEITY_NYA_WHITELIST,
    KAOMOJI_BARE_RE,
    KAOMOJI_BRACKET_RE,
    RegisterKind,
    has_deity_context_in_text,
    is_non_latin_script_char,
    resolve_effective_register,
)

DEFAULT_FORBIDDEN_WORDS_PATH = EN_ID_DATA_DIR / "forbidden_words_id.yaml"

QA_FLAG_SEVERITY: dict[QAFlagCode, QASeverity] = {
    "qa_empty_translation": "high",
    "qa_tag_leak": "high",
    "qa_choice_condition_leak": "high",
    "qa_lost_number": "high",
    "qa_midword_truncation": "high",
    "qa_glued_escape_clitic": "high",
    "qa_script_leak": "high",
    "qa_polarity_inversion": "high",
    "qa_untranslated_exact": "high",
    "qa_still_english": "high",
    "qa_forbidden_format": "medium",
    "qa_cjk_punct_residual": "medium",
    "qa_csv_formula_prefix": "medium",
    "qa_high_english_overlap": "medium",
    "qa_glossary_mismatch": "medium",
    "qa_pronoun_mix": "medium",
    "qa_forbidden_word": "medium",
    "qa_repetition": "medium",
    "qa_glued_entity": "medium",
    "qa_length_ratio": "medium",
    "qa_punctuation_drift": "medium",
    "qa_end_punctuation_mismatch": "medium",
    "qa_hapax_consonant_anomaly": "medium",
    "qa_lowercase_pronoun_boundary": "low",
    "qa_adjacent_duplicate_word": "low",
    "qa_emoji_parity": "low",
    "qa_adj_sekali_warning": "low",
    "qa_stiff_dialogue_formal_words_warning": "low",
    "qa_cek_kata_warning": "low",
    "qa_narrator_slang_warning": "low",
    "qa_voice_archetype_drift_warning": "low",
    "qa_hapax_typo_warning": "low",
}

_NON_CORE_FLAG_SEVERITY: dict[str, QASeverity] = {
    "editor_line_overflow": "medium",
    "editor_unbalanced_brackets": "medium",
    "editor_double_space": "low",
    "qa_warning": "low",
    "internal_tag_leak": "high",
    "unexpected_angle_tag": "high",
    "layer1_token_mismatch": "high",
    "choice_condition_mismatch": "high",
    "layer2_style_mismatch": "high",
    "midword_closing_tag": "high",
    "dangling_color_tag": "high",
    "caret_count_mismatch": "high",
    "caret_not_at_end": "high",
    "raw_newline_forbidden": "high",
    "wait_pair_count_mismatch": "high",
    "wait_pair_unbalanced": "high",
    "pause_shifted_to_start": "high",
    "pause_mid_word": "high",
    "empty_translation_body": "high",
    "continuation_indent_mismatch": "high",
    "malformed_continuation_line": "high",
    "malformed_402_parameters": "high",
    "choice_402_label_desync": "high",
    "command_skeleton_mismatch": "high",
    "fallback_per_segment": "medium",
    "fallback_free_plain": "medium",
    "short_phrase_dict": "low",
    "nonverbal_onomatopoeia": "low",
    "expressive_vocalization": "low",
}


def get_qa_flag_severity(flag: str) -> QASeverity:
    """Return severity for one QA flag; unknown codes default fail-safe to 'high'."""
    if flag in QA_FLAG_SEVERITY:
        return QA_FLAG_SEVERITY[flag]  # type: ignore[index]
    return _NON_CORE_FLAG_SEVERITY.get(flag, "high")


def classify_qa_flags_severity(flags: Sequence[str]) -> QASeverity:
    """Return highest severity present (high > medium > low); empty defaults to 'high'."""
    if not flags:
        return "high"
    has_medium = False
    for flag in flags:
        sev = get_qa_flag_severity(flag)
        if sev == "high":
            return "high"
        if sev == "medium":
            has_medium = True
    return "medium" if has_medium else "low"


def count_qa_severities(unit_flags: Mapping[str, Sequence[str]]) -> tuple[int, int, int]:
    """Return (high_count, medium_count, low_count) partitioned across flagged units."""
    high = 0
    medium = 0
    low = 0
    for flags in unit_flags.values():
        sev = classify_qa_flags_severity(flags)
        if sev == "high":
            high += 1
        elif sev == "medium":
            medium += 1
        else:
            low += 1
    return high, medium, low


_ALPHA_RE = re.compile(r"[A-Za-z]")
_ALNUM_RE = re.compile(r"[A-Za-z0-9]")
_QA_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?…])\s+")
_WORD_RE = re.compile(r"[A-Za-z]+(?:-[A-Za-z]+)*")
_POSSESSIVE_S_RE = re.compile(r"['’]s(?![A-Za-z])", re.IGNORECASE)
_PLAIN_WORD_ALPHA_RE = re.compile(r"[A-Za-z]+")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_WHITESPACE_RE = re.compile(r"\s+")
_WORD_TOKEN_RE = re.compile(r"\w+")
_ASCII_WORD_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+")
_SEP_PUNCT_RE = re.compile(r"[.,]")
_THOUSANDS_MULTI_COMMA_RE = re.compile(r"\d{1,3}(?:,\d{3}){2,}")
_THOUSANDS_MULTI_DOT_RE = re.compile(r"\d{1,3}(?:\.\d{3}){2,}")
_THOUSANDS_SINGLE_RE = re.compile(r"(\d{1,3})[.,](\d{3})")
_NUM_RE = re.compile(r"\d+(?:[.,]\d+)*")
_MULTI_Q_RE = re.compile(r"\?{2,}")
_BANG_RE = re.compile(r"!+")
_ELLIPSIS_RE = re.compile(r"(?:\.\.\.|…)")
_END_PUNCT_RE = re.compile(r"(?:[.!?]+|(?<!-)-{1,2}|\u2014|\u2015|~|\uff5e|\u301c)$")
_JP_LEAK_RE = CJK_SCRIPT_RE
_JP_KATAKANA_BOUNDARY = r"[\u30A1-\u30FA\u30FC-\u30FF\u31F0-\u31FF\uFF66-\uFF9F]"
_JP_KANJI_BOUNDARY = r"[\u3005\u3400-\u4DBF\u4E00-\u9FFF\uF900-\uFAFF]"
_JP_KATAKANA_BOUNDARY_RE = re.compile(_JP_KATAKANA_BOUNDARY)
_JP_KANJI_BOUNDARY_RE = re.compile(_JP_KANJI_BOUNDARY)
_CANONICAL_EN_UI_LABELS_CF: frozenset[str] = frozenset(
    {
        "new game",
        "game over",
        "save game",
        "load game",
        "key item",
        "attack",
        "options",
        "continue",
        "equip",
        "formation",
        "skill",
        "item",
        "quit",
    }
)
_ACTOR_KANJI_SUFFIX_CLASS = "".join(_ACTOR_KANJI_SUFFIXES)
_JP_KATA_SHORT_RIGHT_BOUND = (
    rf"(?!{_JP_KATAKANA_BOUNDARY})(?!(?![{_ACTOR_KANJI_SUFFIX_CLASS}]){_JP_KANJI_BOUNDARY})"
)
_JP_THREE_DOT_RE = re.compile(r"(?:\u30fb{3,}|。{3,}|\u2026{2,}|\.{4,})")
_FULLWIDTH_LATIN_SRC = "".join(chr(0xFF21 + i) for i in range(26)) + "".join(
    chr(0xFF41 + i) for i in range(26)
)
_FULLWIDTH_LATIN_DST = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
_FULLWIDTH_NUM_TRANS = str.maketrans(
    "０１２３４５６７８９％．，" + _FULLWIDTH_LATIN_SRC,
    "0123456789%.," + _FULLWIDTH_LATIN_DST,
)
_JP_PUNCT_NORM_TRANS = str.maketrans(
    {
        "！": "!",
        "？": "?",
        "。": ".",
        "、": ",",
        "「": '"',
        "」": '"',
        "『": "'",
        "』": "'",
    }
)
_REPEAT_SPAM_RE = re.compile(r"(.{2,30}?)\1{3,}", re.IGNORECASE)
_LAUGH_REPEAT_UNITS: frozenset[str] = frozenset(
    {"ha", "he", "hi", "ho", "hu", "wk", "ah", "eh", "oh", "uh"}
)
_DUP_WORD_EXEMPT: frozenset[str] = _LAUGH_REPEAT_UNITS | frozenset({"ya", "no", "hm", "mm"})
_DUP_WORD_PAIR_EXEMPT: frozenset[tuple[str, str]] = frozenset(
    {
        ("mau", "maunya"),
        ("tahu", "tahunya"),
        ("apa", "apanya"),
        ("mana", "mananya"),
        ("lama", "lamanya"),
        ("jauh", "jauhnya"),
    }
)
_ADJACENT_DUP_WORD_RE = re.compile(
    r"(?<![A-Za-z0-9'-])([A-Za-z]{2,})[ \t]+(\1(?:nya|ku|mu|lah|kah|pun)?)(?![A-Za-z0-9'-])",
    re.IGNORECASE,
)
_STUTTER_PREFIX_DUP_RE = re.compile(r"(?<!\w)([A-Za-z])-\1$", re.IGNORECASE)
_SCROLL_CREDIT_SPELLED_MAP: dict[str, tuple[str, ...]] = {
    "1": ("one", "satu"),
    "2": ("two", "dua"),
    "3": ("three", "tiga"),
    "4": ("four", "empat"),
    "5": ("five", "lima"),
    "6": ("six", "enam"),
    "7": ("seven", "tujuh"),
    "8": ("eight", "delapan"),
    "9": ("nine", "sembilan"),
    "10": ("ten", "sepuluh"),
    "11": ("eleven", "sebelas"),
    "12": ("twelve", "dua belas"),
    "13": ("thirteen", "tiga belas"),
    "14": ("fourteen", "empat belas"),
    "15": ("fifteen", "lima belas"),
    "16": ("sixteen", "enam belas"),
    "17": ("seventeen", "tujuh belas"),
    "18": ("eighteen", "delapan belas"),
    "19": ("nineteen", "sembilan belas"),
    "20": ("twenty", "dua puluh"),
}
_SCROLL_SPELLED_WORD_TO_NUM: dict[str, str] = {
    word.lower(): num_key for num_key, words in _SCROLL_CREDIT_SPELLED_MAP.items() for word in words
}
_SCROLL_SPELLED_WORD_RE = re.compile(
    r"\b(?:"
    + "|".join(re.escape(w) for w in sorted(_SCROLL_SPELLED_WORD_TO_NUM, key=len, reverse=True))
    + r")\b",
    re.IGNORECASE,
)
_SCROLL_NON_NUM_ONE_RE = re.compile(r"\b(?:no|some|any|every)\s+one\b", re.IGNORECASE)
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
_KAOMOJI_BRACKET_RE = KAOMOJI_BRACKET_RE
_KAOMOJI_BARE_RE = KAOMOJI_BARE_RE
_DIGIT_2_EXEMPT_TERMS: frozenset[str] = frozenset(
    {
        "ps2",
        "mk2",
        "mp2",
        "co2",
        "stage2",
        "boss2",
        "area2",
        "room2",
        "chapter2",
        "act2",
        "part2",
        "level2",
        "floor2",
        "tier2",
        "phase2",
        "slot2",
        "vol2",
        "ver2",
        "lv2",
        "ep2",
        "ch2",
        "hp2",
        "atk2",
    }
)
_TEXT_PRINTING_ESCAPE_KINDS: frozenset[str] = frozenset(
    {"ESCAPE_CORE", "ESCAPE_NESTED", "ESCAPE_PRINTF", "ESCAPE_LITERAL"}
)
_GLUED_PRINTING_ESCAPE_KINDS: frozenset[str] = frozenset(
    {"ESCAPE_CORE", "ESCAPE_NESTED", "ESCAPE_PRINTF"}
)
_GLUED_CLITIC_PREFIX_RE = re.compile(r"^-?(?:ku|mu|nya)\b", re.IGNORECASE)
_STR_GLUED_CLITIC_RE = re.compile(
    r"(?<!\\)\\str\[[^\]\r\n]*(?:\[[^\]\r\n]*\][^\]\r\n]*)?\]"
    r"(?:\\(?:c\[[^\]]*\]|c|fr|fi|fb))*-?(?:ku|mu|nya)\b",
    re.IGNORECASE,
)
_CASUAL_ADJ_SEKALI_STEMS: tuple[str, ...] = (
    "besar",
    "luas",
    "tinggi",
    "rendah",
    "panjang",
    "pendek",
    "jauh",
    "dekat",
    "berat",
    "ringan",
    "kuat",
    "lemah",
    "keras",
    "lembut",
    "panas",
    "dingin",
    "hangat",
    "sejuk",
    "terang",
    "gelap",
    "bersih",
    "kotor",
    "rapi",
    "indah",
    "cantik",
    "tampan",
    "bagus",
    "baik",
    "buruk",
    "jelek",
    "hebat",
    "keren",
    "lucu",
    "imut",
    "manis",
    "pahit",
    "asam",
    "asin",
    "pedas",
    "enak",
    "lezat",
    "mahal",
    "murah",
    "kaya",
    "miskin",
    "ramai",
    "sepi",
    "sunyi",
    "tenang",
    "ribut",
    "berisik",
    "sibuk",
    "penting",
    "bahaya",
    "berbahaya",
    "sulit",
    "susah",
    "mudah",
    "gampang",
    "rumit",
    "aneh",
    "ganjil",
    "ajaib",
    "seram",
    "ngeri",
    "mengerikan",
    "menakutkan",
    "menyedihkan",
    "menyenangkan",
    "membosankan",
    "melelahkan",
    "pintar",
    "cerdas",
    "pandai",
    "bijak",
    "berani",
    "takut",
    "malu",
    "marah",
    "kesal",
    "sedih",
    "senang",
    "gembira",
    "bahagia",
    "kecewa",
    "kaget",
    "terkejut",
    "lelah",
    "capek",
    "lapar",
    "haus",
    "sakit",
    "sehat",
    "segar",
    "baru",
    "tua",
    "muda",
    "awal",
    "telat",
    "terlambat",
    "miring",
    "tajam",
    "tumpul",
    "tebal",
    "tipis",
    "dalam",
    "dangkal",
    "lebar",
    "sempit",
    "penuh",
    "kosong",
    "mirip",
    "berbeda",
    "cocok",
    "pas",
    "tepat",
    "benar",
    "salah",
    "nyata",
    "jelas",
    "samar",
    "halus",
    "kasar",
    "licin",
    "lengket",
    "basah",
    "kering",
    "bodoh",
    "kecil",
    "lama",
    "cepat",
    "seksi",
)
_ADJ_SEKALI_RE = re.compile(
    r"\b(?:" + "|".join(_CASUAL_ADJ_SEKALI_STEMS) + r")\s+sekali\b"
    r"(?!\s+(?:lagi|pakai|jalan|tebas|pukul|serang|tembak|sentuh|klik|coba)\b)",
    re.IGNORECASE,
)
_STIFF_DIALOGUE_FORMAL_WORDS_RE = re.compile(
    r"(?:\b(?:namun|tersebut|yakni|bahwa|hendak|sungguh)\b"
    r"|(?<!bodo\s)(?<!bodoh\s)(?<!tidak\s)(?<!tak\s)(?<!kurang\s)(?<!belum\s)"
    r"(?<!sangat\s)(?<!peduli\s)\b(?-i:amat|AMAT)\b)",
    re.IGNORECASE,
)
_NARRATOR_SLANG_RE = re.compile(
    r"\b(?:nggak|gak|enggak|gue|gua|lu|lo|nih|tuh|banget|bodo\s+amat)\b",
    re.IGNORECASE,
)
_QUOTED_SPAN_RE = re.compile(r'"[^"\r\n]*"|“[^”\r\n]*”')
_DOUBLE_QUOTE_PAIRS: tuple[tuple[str, str], ...] = (('"', '"'), ("\u201c", "\u201d"))
_JP_QUOTE_PAIRS: tuple[tuple[str, str], ...] = (("\u300c", "\u300d"), ("\u300e", "\u300f"))


def _mask_quote_pairs_linear(text: str, pairs: tuple[tuple[str, str], ...]) -> str:
    """Mask same-line paired quote spans in strict O(n) time without unclosed backtracking."""
    if not text:
        return text
    openers = dict(pairs)
    if not any(op in text for op in openers):
        return text
    n = len(text)
    dead_eol: dict[str, int] = dict.fromkeys(openers, -1)
    out: list[str] = []
    i = 0
    while i < n:
        ch = text[i]
        closer = openers.get(ch)
        if closer is not None:
            if dead_eol[ch] > i:
                out.append(ch)
                i += 1
                continue
            j = i + 1
            found = -1
            while j < n:
                cj = text[j]
                if cj in ("\r", "\n"):
                    break
                if cj == closer:
                    found = j
                    break
                j += 1
            if found != -1:
                out.append(" ")
                i = found + 1
                continue
            dead_eol[ch] = j
        out.append(ch)
        i += 1
    return "".join(out)


class _SortedSpanSet:
    """Sorted non-overlapping half-open span set with O(log k) coverage checks."""

    __slots__ = ("_ends", "_starts")

    def __init__(self) -> None:
        self._starts: list[int] = []
        self._ends: list[int] = []

    def is_covered(self, start: int, end: int) -> bool:
        idx = bisect.bisect_right(self._starts, start) - 1
        return idx >= 0 and self._ends[idx] >= end

    def add(self, start: int, end: int) -> None:
        if end <= start:
            return
        starts = self._starts
        ends = self._ends
        idx = bisect.bisect_right(starts, start)
        if idx > 0 and ends[idx - 1] >= start:
            idx -= 1
            if ends[idx] >= end:
                return
            starts[idx] = min(starts[idx], start)
            ends[idx] = max(ends[idx], end)
        else:
            starts.insert(idx, start)
            ends.insert(idx, end)
        nxt = idx + 1
        while nxt < len(starts) and starts[nxt] <= ends[idx]:
            ends[idx] = max(ends[idx], ends[nxt])
            del starts[nxt]
            del ends[nxt]


def mask_single_quoted_spans(text: str) -> str:
    """Single-pass strict O(n) masker for single-quoted spans preserving contractions & unclosed."""
    if not text or ("'" not in text and "\u2018" not in text):
        return text
    n = len(text)
    out: list[str] = []
    # Track line end beyond which no closing quote exists for each opener kind.
    dead_eol: dict[str, int] = {"'": -1, "\u2018": -1}
    i = 0
    while i < n:
        ch = text[i]
        if ch in ("'", "\u2018"):
            prev_is_alpha = i > 0 and text[i - 1].isascii() and text[i - 1].isalpha()
            closer = "'" if ch == "'" else "\u2019"
            if prev_is_alpha or dead_eol[ch] > i:
                out.append(ch)
                i += 1
                continue
            # Preserve standalone `'n'` / `‘n’` contraction idioms outside outer quotes.
            if (
                i + 3 < n
                and text[i + 1] in ("n", "N")
                and text[i + 2] == closer
                and text[i + 3].isspace()
            ):
                out.append(text[i : i + 4])
                i += 4
                continue
            j = i + 1
            found_end = -1
            while j < n:
                cj = text[j]
                if cj in ("\r", "\n"):
                    break
                if cj == closer or (ch == "\u2018" and cj == "\u2018"):
                    # Keep contractions like O'Brien / Jum'at inside outer quotes.
                    if (
                        cj in ("'", "\u2019")
                        and j > i + 1
                        and text[j - 1].isascii()
                        and text[j - 1].isalpha()
                        and j + 1 < n
                        and text[j + 1].isascii()
                        and text[j + 1].isalpha()
                    ):
                        j += 1
                        continue
                    # Skip `'n'` / `‘n’` / `’n’` inside an enclosing quote span.
                    if (
                        j > i + 1
                        and text[j - 1].isspace()
                        and j + 3 < n
                        and text[j + 1] in ("n", "N")
                        and text[j + 2] == closer
                        and text[j + 3].isspace()
                    ):
                        j += 4
                        continue
                    if cj == closer and (
                        j + 1 >= n or not (text[j + 1].isascii() and text[j + 1].isalpha())
                    ):
                        found_end = j
                        break
                j += 1
            if found_end != -1:
                out.append(" ")
                i = found_end + 1
                continue
            dead_eol[ch] = j
            out.append(ch)
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


_JP_QUOTED_SPAN_RE = re.compile(r"「[^」\r\n]*」|『[^』\r\n]*』")
_CAVE_GUA_PREV_WORDS: frozenset[str] = frozenset(
    {
        "di",
        "dalam",
        "ke",
        "dari",
        "pintu",
        "mulut",
        "lorong",
        "memasuki",
        "masuk",
        "keluar",
        "menjelajahi",
        "menuju",
        "dasar",
        "ujung",
        "dinding",
        "atap",
        "lantai",
        "gelap",
        "bawah",
        "terowongan",
        "sebuah",
        "sisi",
        "dekat",
        "luar",
        "tengah",
        "sudut",
        "lubang",
        "celah",
        "gua",
    }
)
_CAVE_GUA_NEXT_WORDS: frozenset[str] = frozenset(
    {
        "gelap",
        "dalam",
        "bawah",
        "batu",
        "es",
        "naga",
        "itu",
        "ini",
        "tersebut",
        "kuno",
        "tua",
        "rahasia",
        "sunyi",
        "dingin",
        "besar",
        "kecil",
        "sempit",
        "luas",
        "tersembunyi",
        "angker",
        "lembap",
        "berbahaya",
        "kristal",
        "lava",
        "terdalam",
    }
)
_GUA_WORD_RE = re.compile(r"\bgua\b", re.IGNORECASE)
_GUA_PREV_WORD_RE = re.compile(r"([A-Za-z]+)[ \t]+$")
_GUA_NEXT_WORD_RE = re.compile(r"^[ \t]+([A-Za-z]+)(?:[ \t]+([A-Za-z]+))?")


def _mask_cave_gua_nouns(text: str) -> str:
    """Mask Indonesian noun 'gua' (cave) so pronoun and slang regexes ignore it."""
    if "gua" not in text.lower():
        return text

    def _repl(match: re.Match[str]) -> str:
        pm = _GUA_PREV_WORD_RE.search(text[: match.start()])
        if pm is not None and pm.group(1).lower() in _CAVE_GUA_PREV_WORDS:
            return "goa"
        nm = _GUA_NEXT_WORD_RE.match(text[match.end() :])
        if nm is not None:
            w1 = nm.group(1).lower()
            w2 = (nm.group(2) or "").lower()
            if w1 in _CAVE_GUA_NEXT_WORDS or (w1 == "yang" and w2 in _CAVE_GUA_NEXT_WORDS):
                return "goa"
        return match.group(0)

    return _GUA_WORD_RE.sub(_repl, text)


_INTERNAL_SENT_END_RE = re.compile(r"[.!?]")
_ID_FRAME_WORDS: frozenset[str] = frozenset(
    {
        "mainkan",
        "lihat",
        "buka",
        "baca",
        "pilih",
        "dengar",
        "dengarkan",
        "mulai",
        "nyalakan",
        "judul",
        "lagu",
        "buku",
        "film",
        "surat",
        "kaset",
        "acara",
        "permainan",
    }
)
_SENTENCE_LEADING_OPENER_STRIP = " \t\"'([{“‘—–-~♪«"
_COMMA_QUOTE_OPENER_RE = re.compile(r",\s*[\"'\u201c\u2018]\s*$")


def _is_polysemous_stat_entry(term: str, entry: GlossaryTerm) -> bool:
    cleaned = term.strip()
    return (
        not entry.buckets
        and " " not in cleaned
        and (
            cleaned.lower() in POLYSEMOUS_STAT_TERMS
            or entry.category.strip().lower() in STAT_GLOSSARY_CATEGORIES
        )
    )


_PRONOUN_AKU_RE = re.compile(r"\baku\b", re.IGNORECASE)
_PRONOUN_SAYA_RE = re.compile(r"\bsaya\b", re.IGNORECASE)
_PRONOUN_GUE_RE = re.compile(r"\b(?:gue|gua)\b", re.IGNORECASE)
_PRONOUN_LU_RE = re.compile(r"\b(?:lu|lo)\b", re.IGNORECASE)
_PRONOUN_ANDA_RE = re.compile(r"\banda\b", re.IGNORECASE)
_PRONOUN_KAMU_OR_MU_RE = re.compile(
    r"\b(?:kamu|(?:hp|mp|ep|sp)[\s-]+mu|[a-z]{2,}-?mu)\b",
    re.IGNORECASE,
)
_VOICE_DRIFT_STREET_SLANG_RE = re.compile(
    r"\b(?:gue|gua|lu|lo|mager|gabut|bro|anjir|anjay)\b",
    re.IGNORECASE,
)
_DEFAULT_SLANG_ALLOWLIST: frozenset[str] = frozenset({"ngechat", "vibesnya", "lho"})
_MU_NON_CLITIC_ENDINGS: tuple[str, ...] = (
    "ilmu",
    "tamu",
    "jamu",
    "temu",
    "nemu",
    "semu",
    "ramu",
    "jemu",
)


def _foreign_script_of_char(ch: str) -> str | None:
    """Return foreign non-Latin script name for a letter char, or None for Latin/symbols."""
    cp = ord(ch)
    if cp < 0x0370:
        return None
    if 0x0370 <= cp <= 0x03FF or 0x1F00 <= cp <= 0x1FFF:
        return "Greek" if unicodedata.category(ch).startswith("L") else None
    if 0x0400 <= cp <= 0x052F or 0x2DE0 <= cp <= 0x2DFF or 0xA640 <= cp <= 0xA69F:
        return "Cyrillic" if unicodedata.category(ch).startswith("L") else None
    if 0x0600 <= cp <= 0x06FF or 0x0750 <= cp <= 0x077F or 0x08A0 <= cp <= 0x08FF:
        return "Arabic" if unicodedata.category(ch).startswith("L") else None
    if 0x0900 <= cp <= 0x097F or 0xA8E0 <= cp <= 0xA8FF:
        return "Devanagari" if unicodedata.category(ch)[0] in ("L", "M") else None
    if 0x0E00 <= cp <= 0x0E7F:
        return "Thai" if unicodedata.category(ch)[0] in ("L", "M") else None
    if is_hiragana_codepoint(cp):
        return "Hiragana"
    if is_katakana_codepoint(cp):
        return "Katakana"
    if is_han_codepoint(cp):
        return "Han"
    if 0xAC00 <= cp <= 0xD7AF or 0x1100 <= cp <= 0x11FF or 0x3130 <= cp <= 0x318F:
        return "Hangul" if unicodedata.category(ch).startswith("L") else None
    return "Non-Latin" if is_non_latin_script_char(ch) else None


def _is_latin_letter(ch: str) -> bool:
    cp = ord(ch)
    if (0x0041 <= cp <= 0x005A) or (0x0061 <= cp <= 0x007A):
        return True
    if 0x00C0 <= cp <= 0x024F or 0x1E00 <= cp <= 0x1EFF:
        return unicodedata.category(ch).startswith("L")
    return False


def _is_pure_katakana(text: str) -> bool:
    return bool(text) and all(
        ("\u30a1" <= ch <= "\u30fa")
        or ("\u30fc" <= ch <= "\u30ff")
        or ("\u31f0" <= ch <= "\u31ff")
        or ("\uff66" <= ch <= "\uff9f")
        for ch in text
    )


def _is_short_kanji_term(text: str) -> bool:
    return 1 <= len(text) <= 2 and all("\u4e00" <= ch <= "\u9fff" for ch in text)


def _jp_term_pattern_str(cleaned: str) -> str:
    escaped = re.escape(cleaned)
    if _is_pure_katakana(cleaned):
        right_bound = (
            _JP_KATA_SHORT_RIGHT_BOUND if len(cleaned) <= 3 else f"(?!{_JP_KATAKANA_BOUNDARY})"
        )
        return f"(?<!{_JP_KATAKANA_BOUNDARY}){escaped}{right_bound}"
    if _is_short_kanji_term(cleaned):
        return f"(?<!{_JP_KANJI_BOUNDARY}){escaped}(?!{_JP_KANJI_BOUNDARY})"
    return escaped


def _detect_script_leak(
    plain_src_eval: str,
    plain_dst_eval: str,
    source_lang: str = "en",
) -> str | None:
    """Detect non-Latin script leaks and UTS #39 mixed-script words absent from source."""
    if not plain_dst_eval or plain_dst_eval.isascii():
        return None
    jp_leak_msg: str | None = None
    if source_lang in ("ja", "zh"):
        jp_hits = _JP_LEAK_RE.findall(plain_dst_eval)
        if jp_hits:
            sample_str = "".join(list(dict.fromkeys(jp_hits))[:6])
            label = "Chinese" if source_lang == "zh" else "Japanese"
            jp_leak_msg = f"Unexpected {label} script leak detected: {sample_str!r}"
    src_foreign_chars = {ch for ch in plain_src_eval if _foreign_script_of_char(ch) is not None}
    # Avoid duplicating JP script findings already reported above.
    jp_scripts: frozenset[str] = (
        frozenset({"Hiragana", "Katakana", "Han"}) if jp_leak_msg is not None else frozenset()
    )
    mixed_tokens: list[str] = []
    leaked_scripts: list[str] = []
    leaked_samples: list[str] = []

    for tok in _WORD_TOKEN_RE.findall(plain_dst_eval):
        if tok.isascii():
            continue
        has_latin = False
        tok_foreign_scripts: set[str] = set()
        for ch in tok:
            if _is_latin_letter(ch):
                has_latin = True
                continue
            script = _foreign_script_of_char(ch)
            if script is not None and script not in jp_scripts and ch not in src_foreign_chars:
                tok_foreign_scripts.add(script)
        if has_latin and tok_foreign_scripts:
            mixed_tokens.append(tok)
            leaked_scripts.extend(sorted(tok_foreign_scripts))

    foreign_msg: str | None = None
    if mixed_tokens:
        scripts_str = ", ".join(dict.fromkeys(leaked_scripts))
        samples_str = ", ".join(dict.fromkeys(mixed_tokens[:3]))
        foreign_msg = f"Mixed-script token ({scripts_str}) detected: {samples_str}"
    else:
        for ch in plain_dst_eval:
            if ord(ch) < 0x0370:
                continue
            script = _foreign_script_of_char(ch)
            if script is not None and script not in jp_scripts and ch not in src_foreign_chars:
                leaked_scripts.append(script)
                if len(leaked_samples) < 6:
                    leaked_samples.append(ch)
        if leaked_scripts:
            scripts_str = ", ".join(dict.fromkeys(leaked_scripts))
            sample_str = "".join(dict.fromkeys(leaked_samples))
            foreign_msg = f"Unexpected non-Latin script ({scripts_str}) detected: {sample_str!r}"
    if jp_leak_msg is not None and foreign_msg is not None:
        return f"{jp_leak_msg}; {foreign_msg}"
    return jp_leak_msg or foreign_msg


def _effective_slang_allowlist(style_profile: GameStyleProfile | None) -> frozenset[str]:
    if style_profile is None or not style_profile.slang_allowlist:
        return _DEFAULT_SLANG_ALLOWLIST
    extra = {w.strip().lower() for w in style_profile.slang_allowlist if w and w.strip()}
    return _DEFAULT_SLANG_ALLOWLIST | extra


def split_match_jp(text: str, glossary_terms: Sequence[str]) -> list[str]:
    """Match JP glossary terms without spaces using NFKC, longest-match-first, and boundaries."""
    if not text or not glossary_terms:
        return []
    norm_text = unicodedata.normalize("NFKC", text)
    candidates: list[tuple[str, str]] = []
    seen_orig: set[str] = set()
    for term in glossary_terms:
        cleaned = term.strip()
        if not cleaned or term in seen_orig:
            continue
        seen_orig.add(term)
        norm_term = unicodedata.normalize("NFKC", cleaned)
        if norm_term:
            candidates.append((norm_term, term))
    candidates.sort(key=lambda pair: (-len(pair[0]), pair[0]))
    consumed = _SortedSpanSet()
    matched: list[str] = []
    n = len(norm_text)
    for norm_term, orig_term in candidates:
        t_len = len(norm_term)
        pure_kata = _is_pure_katakana(norm_term)
        short_kanji = _is_short_kanji_term(norm_term)
        start = 0
        found_unconsumed = False
        while True:
            pos = norm_text.find(norm_term, start)
            if pos == -1:
                break
            end = pos + t_len
            start = pos + 1
            if consumed.is_covered(pos, end):
                continue
            if pure_kata:
                if pos > 0 and _JP_KATAKANA_BOUNDARY_RE.match(norm_text[pos - 1]) is not None:
                    continue
                if end < n and _JP_KATAKANA_BOUNDARY_RE.match(norm_text[end]) is not None:
                    continue
            elif short_kanji:
                if pos > 0 and _JP_KANJI_BOUNDARY_RE.match(norm_text[pos - 1]) is not None:
                    continue
                if end < n and _JP_KANJI_BOUNDARY_RE.match(norm_text[end]) is not None:
                    continue
            consumed.add(pos, end)
            found_unconsumed = True
        if found_unconsumed:
            matched.append(orig_term)
    return matched


def _detect_pronoun_mix(
    dst_body_clean: str,
    *,
    register: RegisterKind | None = None,
) -> str | None:
    """Detect 2-tier pronoun collisions outside quoted speech (suppress aku+Anda on netral)."""
    if not dst_body_clean:
        return None
    unquoted = _mask_quote_pairs_linear(dst_body_clean, _DOUBLE_QUOTE_PAIRS)
    unquoted = _mask_quote_pairs_linear(unquoted, _JP_QUOTE_PAIRS)
    unquoted = mask_single_quoted_spans(unquoted)
    unquoted_no_cave = _mask_cave_gua_nouns(unquoted)

    # Hard Error Tier: contrasting register pairs within a single utterance.
    gue_hit = _PRONOUN_GUE_RE.search(unquoted_no_cave)
    if gue_hit is not None:
        if _PRONOUN_AKU_RE.search(unquoted) is not None:
            return f"Hard pronoun collision: 'aku' mixed with {gue_hit.group(0)!r}"
        if _PRONOUN_SAYA_RE.search(unquoted) is not None:
            return f"Hard pronoun collision: 'saya' mixed with {gue_hit.group(0)!r}"

    if (
        _PRONOUN_SAYA_RE.search(unquoted) is not None
        and _PRONOUN_AKU_RE.search(unquoted) is not None
    ):
        return "Hard pronoun collision: 'saya' mixed with 'aku'"

    lu_hit = _PRONOUN_LU_RE.search(unquoted)
    if lu_hit is not None:
        if _PRONOUN_ANDA_RE.search(unquoted) is not None:
            return f"Hard pronoun collision: 'Anda' mixed with {lu_hit.group(0)!r}"
        for match in _PRONOUN_KAMU_OR_MU_RE.finditer(unquoted):
            word = match.group(0).lower().replace("-", "")
            if word == "kamu" or not word.endswith(_MU_NON_CLITIC_ENDINGS):
                return f"Hard pronoun collision: {match.group(0)!r} mixed with {lu_hit.group(0)!r}"

    if _PRONOUN_ANDA_RE.search(unquoted) is None:
        return None
    # Suppressed Tier: 'aku' + 'Anda' is permitted on neutral register.
    if register != "netral" and _PRONOUN_AKU_RE.search(unquoted) is not None:
        return "Hard pronoun collision: 'aku' mixed with 'Anda'"
    for match in _PRONOUN_KAMU_OR_MU_RE.finditer(unquoted):
        word = match.group(0).lower().replace("-", "")
        if word == "kamu" or not word.endswith(_MU_NON_CLITIC_ENDINGS):
            return f"Hard pronoun collision: 'Anda' mixed with {match.group(0)!r}"
    return None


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
        "gkl",
        "gkh",
        "ggr",
        "ggl",
        "mbl",
        "nsy",
        "nsp",
        "mst",
        "ksk",
        "skl",
        "nsk",
        "nkr",
        "nfr",
        "nfl",
        "bst",
        "rsp",
        "rst",
        "rpr",
        "rkl",
        "rkr",
        "syr",
        "syh",
        "gst",
        "ngm",
        "nch",
        "nsh",
    }
)
_CONSONANT_RUN_RE = re.compile(r"[bcdfghjklmnpqrstvwxz]{3,}")
_REPEATED_CONSONANT_RE = re.compile(r"([bcdfghjklmnpqrstvwxz])\1{2,}")
_CLOCK_AMPM_RE = re.compile(r"\b(1[0-2]|0?[1-9])(?::([0-5]\d))?\s*(AM|PM)\b", re.IGNORECASE)
_SINGULAR_ARTICLE_RE = re.compile(r"\b(?:a|an|one|single)\b", re.IGNORECASE)
_SPELLED_UNITS: dict[str, int] = {
    "zero": 0,
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "thirteen": 13,
    "fourteen": 14,
    "fifteen": 15,
    "sixteen": 16,
    "seventeen": 17,
    "eighteen": 18,
    "nineteen": 19,
}
_SPELLED_TENS: dict[str, int] = {
    "twenty": 20,
    "thirty": 30,
    "forty": 40,
    "fifty": 50,
    "sixty": 60,
    "seventy": 70,
    "eighty": 80,
    "ninety": 90,
}
_SPELLED_NUMBER_RE = re.compile(
    r"\b(?:"
    r"(twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)"
    r"(?:-| +)"
    r"(one|two|three|four|five|six|seven|eight|nine)"
    r"|(zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|"
    r"thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|"
    r"twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)"
    r")\b",
    re.IGNORECASE,
)
_NO_ONE_PREFIX_RE = re.compile(r"\bno\s+$", re.IGNORECASE)
_CLITIC_SUFFIX_RE = re.compile(r"(?:ku|mu|nya|lah|kah|pun)$")
_VALID_ID_CLITICS: frozenset[str] = frozenset({"ku", "mu", "nya", "lah", "kah", "pun"})
_TRAILING_ALPHA_RE = re.compile(r"[A-Za-z]+$")
_CAMEL_GLUE_RE = re.compile(r"\b[a-z]{2,}[A-Z][a-z]{2,}[A-Za-z]*\b")
_DUP_ENTITY_GLUE_RE = re.compile(r"\b([A-Z][a-z]{2,})\1\b")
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
_ALL_CAPS_ACRONYM_WHITELIST: frozenset[str] = frozenset(
    {
        "hp",
        "mp",
        "sp",
        "tp",
        "ep",
        "ap",
        "xp",
        "exp",
        "lv",
        "lvl",
        "atk",
        "def",
        "mat",
        "mdf",
        "agi",
        "luk",
        "spd",
        "int",
        "dex",
        "vit",
        "wis",
        "cha",
        "cri",
        "crt",
        "hit",
        "eva",
        "mhp",
        "mmp",
        "pdr",
        "mdr",
        "hrg",
        "mrg",
        "trg",
        "tgr",
        "grd",
        "rec",
        "pha",
        "mcr",
        "tcr",
        "exr",
        "cnt",
        "mrf",
        "fdr",
        "ui",
        "ux",
        "id",
        "ok",
        "ko",
        "vs",
        "ai",
        "pc",
        "tv",
        "vr",
        "ar",
        "vip",
        "bgm",
        "bgs",
        "sfx",
        "rpg",
        "npc",
        "dps",
        "dmg",
        "fps",
        "rng",
        "dlc",
        "mvp",
        "str",
        "cpu",
        "gpu",
        "usb",
        "lcd",
        "gps",
        "html",
        "css",
        "xml",
        "sql",
        "pdf",
        "txt",
        "ctrl",
        "esc",
        "alt",
        "del",
        "tab",
    }
)
_JP_KANJI_DIGITS: dict[str, int] = {
    "〇": 0,
    "零": 0,
    "一": 1,
    "二": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}
_JP_KANJI_SMALL_UNITS: dict[str, int] = {"十": 10, "百": 100, "千": 1000}
_JP_KANJI_LARGE_UNITS: dict[str, int] = {
    "万": 10_000,
    "億": 100_000_000,
    "兆": 1_000_000_000_000,
}
_JP_KANJI_NUM_RE = re.compile(r"[0-9〇零一二三四五六七八九十百千万億兆]+")
_JP_TIME_RE = re.compile(
    r"(午前|午後)?\s*(\d{1,2}|[〇零一二三四五六七八九十]{1,3})\s*時"
    r"(?:\s*(半)|(?:\s*(\d{1,2}|[〇零一二三四五六七八九十]{1,3})\s*分))?"
)
_ID_SCALE_WORDS: dict[str, int] = {
    "ribu": 1_000,
    "juta": 1_000_000,
    "miliar": 1_000_000_000,
    "milyar": 1_000_000_000,
    "triliun": 1_000_000_000_000,
}
_JP_SCALED_NUM_RE = re.compile(
    r"(?<![.\d])(\d+(?:\.\d+)?|[〇零一二三四五六七八九十百千]+)\s*([万億兆])"
    r"(?:\s*(\d+(?:\.\d+)?|[〇零一二三四五六七八九十百千]+)\s*([万億]))?"
)
_ID_SCALED_NUM_RE = re.compile(
    r"(?<!\w)(\d+(?:[.,]\d+)?)\s*(ribu|juta|miliar|milyar|triliun)\b",
    re.IGNORECASE,
)
_JP_ITEM_COUNTER_RE = re.compile(r"(?<!\d)(10|[1-9])[つ個]")
_JP_ITEM_COUNTER_ID_RE: dict[str, re.Pattern[str]] = {
    "1": re.compile(r"\b(?:satu|sebuah|sebiji|sebutir)\b", re.IGNORECASE),
    "2": re.compile(r"\bdua\b", re.IGNORECASE),
    "3": re.compile(r"\btiga\b", re.IGNORECASE),
    "4": re.compile(r"\bempat\b", re.IGNORECASE),
    "5": re.compile(r"\blima\b", re.IGNORECASE),
    "6": re.compile(r"\benam\b", re.IGNORECASE),
    "7": re.compile(r"\btujuh\b", re.IGNORECASE),
    "8": re.compile(r"\bdelapan\b", re.IGNORECASE),
    "9": re.compile(r"\bsembilan\b", re.IGNORECASE),
    "10": re.compile(r"\bsepuluh\b", re.IGNORECASE),
}
_MULTI_Q_RE = re.compile(r"\?{2,}")
_JP_PEOPLE_COUNTER_RE = re.compile(r"(?<!\d)(10|[1-9])人")
_JP_PEOPLE_COLLECTIVE_ID_RE: dict[str, re.Pattern[str]] = {
    "1": re.compile(r"\b(?:sendiri(?:an)?|seorang|satu\s+orang)\b", re.IGNORECASE),
    "2": re.compile(r"\b(?:berdua|dua\s+orang)\b", re.IGNORECASE),
    "3": re.compile(r"\b(?:bertiga|tiga\s+orang)\b", re.IGNORECASE),
    "4": re.compile(r"\b(?:berempat|empat\s+orang)\b", re.IGNORECASE),
    "5": re.compile(r"\b(?:berlima|lima\s+orang)\b", re.IGNORECASE),
    "6": re.compile(r"\b(?:berenam|enam\s+orang)\b", re.IGNORECASE),
    "7": re.compile(r"\b(?:bertujuh|tujuh\s+orang)\b", re.IGNORECASE),
    "8": re.compile(r"\b(?:berdelapan|delapan\s+orang)\b", re.IGNORECASE),
    "9": re.compile(r"\b(?:bersembilan|sembilan\s+orang)\b", re.IGNORECASE),
    "10": re.compile(r"\b(?:bersepuluh|sepuluh\s+orang)\b", re.IGNORECASE),
}
_JP_QUESTION_CUE_RE = re.compile(
    r"(?:(?:かしら|かな|のか|だろう?|でしょう?|っけ|か)(?=[！？!?。．…、,\s\"'”’」』）)\]]|$)"
    r"|なんで|なぜ|なに|何|誰|どこ|いつ|どう)"
)
_KANJI_CHAR_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")


def _is_all_caps_acronym_only(words: Sequence[str]) -> bool:
    if not words:
        return False
    for w in words:
        if not (w.isascii() and w.isalpha() and w.isupper() and 2 <= len(w) <= 5):
            return False
        low = w.lower()
        if low in _EN_STOPWORDS:
            return False
        if (
            low not in _ALL_CAPS_ACRONYM_WHITELIST
            and low not in _NON_INTERJECTION_ACRONYMS
            and _VOWEL_OR_Y_RE.search(low) is not None
        ):
            return False
    return True


def _safe_compile_extra_pattern(pattern: str, flags: int) -> re.Pattern[str]:
    try:
        return re.compile(pattern, flags)
    except re.error as exc:
        raise ValueError(f"Invalid regex in extra_forbidden_words ({pattern!r}): {exc}") from exc


@lru_cache(maxsize=32)
def _compile_extra_forbidden_patterns(
    key: tuple[tuple[Any, ...], ...],
) -> tuple[tuple[re.Pattern[str], frozenset[str], frozenset[str]], ...]:
    compiled: list[tuple[re.Pattern[str], frozenset[str], frozenset[str]]] = []
    for entry in key:
        if entry[0] == "s":
            compiled.append(
                (_safe_compile_extra_pattern(entry[1], re.IGNORECASE), frozenset(), frozenset())
            )
        else:
            flags = 0 if entry[2] == "1" else re.IGNORECASE
            compiled.append(
                (
                    _safe_compile_extra_pattern(entry[1], flags),
                    frozenset(entry[3]),
                    frozenset(entry[4]),
                )
            )
    return tuple(compiled)


def _canonical_extra_forbidden_key(
    entries: Sequence[str | Mapping[str, Any]],
) -> tuple[tuple[Any, ...], ...]:
    items: list[tuple[Any, ...]] = []
    for item in entries:
        if isinstance(item, str):
            pat = item.strip()
            if pat:
                items.append(("s", pat))
        elif isinstance(item, Mapping):
            pat = str(item.get("regex") or item.get("pattern") or "").strip()
            if pat:
                raw_buckets = item.get("buckets")
                buckets = (
                    tuple(
                        sorted(
                            {
                                str(b).strip().upper()
                                for b in raw_buckets
                                if isinstance(b, str) and b.strip()
                            }
                        )
                    )
                    if isinstance(raw_buckets, (list, tuple))
                    else ()
                )
                raw_registers = item.get("registers")
                registers = (
                    tuple(
                        sorted(
                            {
                                str(r).strip().lower()
                                for r in raw_registers
                                if isinstance(r, str) and r.strip()
                            }
                        )
                    )
                    if isinstance(raw_registers, (list, tuple))
                    else ()
                )
                items.append(
                    ("m", pat, "1" if item.get("case_sensitive") else "0", buckets, registers)
                )
    return tuple(items)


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


@dataclass(frozen=True)
class _ContextualWarningRule:
    name: str
    pattern: re.Pattern[str]
    exclude_if_any: tuple[re.Pattern[str], ...] = ()
    require_no_deity_context: bool = False
    skip_if_in_source: bool = False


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


@lru_cache(maxsize=4)
def _load_contextual_warnings(path_str: str) -> tuple[_ContextualWarningRule, ...]:
    path = Path(path_str)
    if not path.exists():
        return ()
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, Mapping):
        return ()
    entries = raw.get("qa_contextual_warnings")
    if not isinstance(entries, list):
        return ()
    rules: list[_ContextualWarningRule] = []
    for item in entries:
        if not isinstance(item, Mapping):
            continue
        pat = str(item.get("pattern") or item.get("regex") or "").strip()
        if not pat:
            continue
        name = str(item.get("name") or pat)
        flags = 0 if item.get("case_sensitive") else re.IGNORECASE
        excludes = tuple(
            re.compile(str(ex), re.IGNORECASE)
            for ex in (item.get("exclude_if_any") or ())
            if str(ex).strip()
        )
        rules.append(
            _ContextualWarningRule(
                name=name,
                pattern=re.compile(pat, flags),
                exclude_if_any=excludes,
                require_no_deity_context=bool(item.get("require_no_deity_context", False)),
                skip_if_in_source=bool(item.get("skip_if_in_source", False)),
            )
        )
    return tuple(rules)


@lru_cache(maxsize=1)
def _load_postedit_qa_meta() -> tuple[
    frozenset[str],
    frozenset[str],
    frozenset[str],
    frozenset[str],
]:
    path = EN_ID_DATA_DIR / "postedit_rules_id.yaml"
    if not path.exists():
        return (
            frozenset(),
            frozenset(),
            DEFAULT_DEITY_NYA_WHITELIST,
            DEFAULT_AMBIGUOUS_DEITY_NYA_STEMS,
        )
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, Mapping):
        return (
            frozenset(),
            frozenset(),
            DEFAULT_DEITY_NYA_WHITELIST,
            DEFAULT_AMBIGUOUS_DEITY_NYA_STEMS,
        )
    formal_speakers = frozenset(
        str(s).strip().lower() for s in raw.get("formal_speakers", []) or []
    )
    formal_faces = frozenset(str(f).strip().lower() for f in raw.get("formal_face_names", []) or [])
    raw_deity = raw.get("deity_nya_whitelist")
    raw_ambiguous = raw.get("ambiguous_deity_nya_stems")
    if raw_deity is not None:
        deity_wl = frozenset(str(w).strip().lower() for w in raw_deity if str(w).strip())
        ambiguous = (
            frozenset(str(w).strip().lower() for w in raw_ambiguous if str(w).strip())
            if raw_ambiguous is not None
            else frozenset()
        )
    else:
        deity_wl = DEFAULT_DEITY_NYA_WHITELIST
        ambiguous = (
            frozenset(str(w).strip().lower() for w in raw_ambiguous if str(w).strip())
            if raw_ambiguous is not None
            else DEFAULT_AMBIGUOUS_DEITY_NYA_STEMS
        )
    return formal_speakers, formal_faces, deity_wl, ambiguous


def _resolve_qa_register(
    speaker: str,
    register: RegisterKind | None,
    *,
    bucket: UnitBucket = "DIALOGUE",
    style_profile: GameStyleProfile | None = None,
) -> RegisterKind:
    if register in ("santai", "netral", "formal"):
        return register
    default_reg: RegisterKind = (
        "netral"
        if style_profile is not None
        and style_profile.default_casualness_tier == "tier_1_sopan_santai"
        else "santai"
    )
    bucket_key = bucket.strip().upper()
    speaker_lower = speaker.strip().lower()
    if speaker_lower == "narrator":
        narrator_rule = (
            style_profile.resolve_speaker_rule("NARRATOR") if style_profile is not None else None
        )
        narrator_tier = narrator_rule.casualness_tier if narrator_rule is not None else None
        if bucket_key in ("SCROLL", "UI_MENU", "BATTLE_LOG"):
            if narrator_tier == "tier_3_sangat_gaul":
                return default_reg
            return "netral"
        if narrator_tier == "tier_1_sopan_santai":
            return "netral"
        return default_reg
    formal, formal_faces, _, _ = _load_postedit_qa_meta()
    resolved = resolve_effective_register(
        speaker=speaker,
        bucket=bucket_key,
        style_profile=style_profile,
        default_register=default_reg,
        formal_speakers=formal,
        formal_face_names=formal_faces,
    )
    return resolved if resolved is not None else default_reg


def _extract_end_punctuation_from_tokens(
    tokens_seq: Sequence[Any],
    *,
    normalize_jp: bool = False,
) -> str:
    tokens = list(tokens_seq)
    strip_empty_chars = " \t\r\n\"'\u201d\u2019\ufeff" + ("「」『』（）()»" if normalize_jp else "")
    strip_quote_chars = "\"'”’ \t" + ("「」『』（）()»" if normalize_jp else "")
    while tokens:
        last = tokens[-1]
        if last.kind == "TEXT" and not last.raw.strip(strip_empty_chars):
            tokens.pop()
            continue
        if last.kind in _TRAILING_CONTROL_TOKEN_KINDS:
            tokens.pop()
            continue
        break
    if not tokens or tokens[-1].kind != "TEXT":
        return "bare"
    cleaned = tokens[-1].raw.replace("\ufeff", "").rstrip()
    if normalize_jp:
        cleaned = _JP_THREE_DOT_RE.sub("...", cleaned.replace("\u2026", "...")).translate(
            _JP_PUNCT_NORM_TRANS
        )
    else:
        cleaned = cleaned.replace("\u2026", "...")
    while cleaned:
        unicode_matches = list(_UNICODE_EMOJI_RE.finditer(cleaned))
        if unicode_matches and unicode_matches[-1].end() == len(cleaned):
            cleaned = cleaned[: unicode_matches[-1].start()].rstrip()
            continue
        ascii_matches = list(_ASCII_EMOTICON_RE.finditer(cleaned))
        if ascii_matches and ascii_matches[-1].end() == len(cleaned):
            cleaned = cleaned[: ascii_matches[-1].start()].rstrip()
            continue
        kaomoji_bracket = list(_KAOMOJI_BRACKET_RE.finditer(cleaned))
        if kaomoji_bracket and kaomoji_bracket[-1].end() == len(cleaned):
            cleaned = cleaned[: kaomoji_bracket[-1].start()].rstrip()
            continue
        kaomoji_bare = list(_KAOMOJI_BARE_RE.finditer(cleaned))
        if kaomoji_bare and kaomoji_bare[-1].end() == len(cleaned):
            cleaned = cleaned[: kaomoji_bare[-1].start()].rstrip()
            continue
        stripped_q = cleaned.rstrip(strip_quote_chars)
        if len(stripped_q) < len(cleaned):
            cleaned = stripped_q
            continue
        break
    match = _END_PUNCT_RE.search(cleaned)
    return match.group(0) if match is not None else "bare"


def _extract_end_punctuation(text: str) -> str:
    return _extract_end_punctuation_from_tokens(tokenize_mv_escapes(text))


_DASH_END_PUNCTS: frozenset[str] = frozenset(
    {"\u2014", "\u2013", "\u2015", "--", "-", "~", "\uff5e", "\u301c"}
)


def _is_compatible_end_punctuation(
    src_punct: str,
    dst_punct: str,
    *,
    source_lang: str = "en",
    source_text: str = "",
) -> bool:
    if src_punct == dst_punct:
        return True
    if src_punct in _DASH_END_PUNCTS and dst_punct in _DASH_END_PUNCTS:
        return True
    if source_lang == "ja":
        if (src_punct, dst_punct) in {
            ("bare", "."),
            ("bare", "?"),
            ("bare", "!"),
            ("bare", "..."),
            ("bare", "?!"),
            ("bare", "!?"),
        }:
            return True
        if (src_punct, dst_punct) in {("!", "?!"), ("!", "!?")}:
            return bool(source_text and _JP_QUESTION_CUE_RE.search(source_text))
        if (
            src_punct == "bare"
            and _MULTI_Q_RE.fullmatch(dst_punct) is not None
            and source_text
            and _MULTI_Q_RE.search(source_text.translate(_JP_PUNCT_NORM_TRANS)) is not None
        ):
            return True
    return (src_punct, dst_punct) in {
        ("..?", "...?"),
        ("..!", "...!"),
        ("!?", "?!"),
        ("?!", "!?"),
    }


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
        "puzzle",
        "quiz",
        "bonus",
        "pause",
        "skip",
        "rank",
        "stretching",
        "korsleting",
        "korslet",
        "konslet",
        "konsleting",
        "smartphone",
        "partner",
        "throttling",
        "matcha",
        "pvp",
        "pve",
        "castle",
        "flame",
        "witch",
        "match",
        "catch",
        "watch",
        "sketch",
        "scratch",
        "switch",
        "patch",
        "glitch",
        "kitchen",
        "whistle",
        "wrestle",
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


@lru_cache(maxsize=4)
def _load_forbidden_word_prefilter(path_str: str) -> re.Pattern[str] | None:
    word_patterns, _, _ = _load_forbidden_rules(path_str)
    if not word_patterns:
        return None
    if any(
        p.flags & re.IGNORECASE != word_patterns[0].flags & re.IGNORECASE for p in word_patterns
    ):
        return None
    combined = "|".join(f"(?:{p.pattern})" for p in word_patterns)
    try:
        return re.compile(combined, word_patterns[0].flags)
    except re.error:
        return None


def _mask_kaomoji(text: str) -> str:
    if not text:
        return text
    if (
        "(" not in text
        and "\uff08" not in text
        and "_" not in text
        and not any(ch in text for ch in (">", "<", "^", ";", "Q", "U", "O", "T"))
    ):
        if "  " not in text and "\t" not in text and "\n" not in text and "\r" not in text:
            return text.strip()
        return _WHITESPACE_RE.sub(" ", text).strip()
    masked = _KAOMOJI_BRACKET_RE.sub(" ", text)
    masked = _KAOMOJI_BARE_RE.sub(" ", masked)
    return _WHITESPACE_RE.sub(" ", masked).strip()


def _is_text_breaking_escape(tok: Any) -> bool:
    if tok.kind in _TEXT_PRINTING_ESCAPE_KINDS:
        return True
    return tok.kind == "ESCAPE_YANFLY" and tok.code_key == "<br>"


def _find_glued_escape_clitic(tokens: Sequence[Any]) -> str | None:
    last_printing_tok: Any | None = None
    for tok in tokens:
        if tok.kind == "TEXT":
            if last_printing_tok is not None and tok.raw:
                match = _GLUED_CLITIC_PREFIX_RE.match(tok.raw)
                if match is not None:
                    return f"{last_printing_tok.raw}{match.group(0)}"
            last_printing_tok = None
            continue
        if tok.kind in _GLUED_PRINTING_ESCAPE_KINDS:
            last_printing_tok = tok
        elif tok.kind == "ESCAPE_LITERAL" or (
            tok.kind == "ESCAPE_YANFLY"
            and (
                tok.code_key == "<br>"
                or tok.code_key.startswith(("\\n<", "\\nd", "\\nc", "\\nr", "\\nt"))
            )
        ):
            last_printing_tok = None
    return None


def _strip_escapes_from_tokens(tokens: Sequence[Any]) -> str:
    pieces: list[str] = []
    saw_text_printing = False
    for tok in tokens:
        if tok.kind != "TEXT":
            if pieces and _is_text_breaking_escape(tok):
                saw_text_printing = True
            continue
        if not tok.raw:
            continue
        if saw_text_printing and pieces and pieces[-1][-1].isalnum() and tok.raw[0].isalnum():
            pieces.append(" ")
        pieces.append(tok.raw)
        saw_text_printing = False
    return _WHITESPACE_RE.sub(" ", "".join(pieces)).strip()


def strip_escapes_to_plain(text: str, *, custom_tags: Sequence[str] = ()) -> str:
    """Extract only visible prose TEXT spans without MV escape sequences."""
    return _strip_escapes_from_tokens(tokenize_mv_escapes(text, custom_tags=custom_tags))


def _normalize_number_token(raw: str) -> str:
    raw = raw.translate(_FULLWIDTH_NUM_TRANS)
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
    *,
    plain_dst: str = "",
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
        colon_hours = [str(hour), f"{hour:02d}"]
        if ampm == "PM" and 1 <= hour <= 11:
            candidates.append(f"{hour + 12}.{suffix}")
            colon_hours.append(str(hour + 12))
        elif ampm == "AM" and hour == 12:
            candidates.extend((f"00.{suffix}", f"0.{suffix}"))
            colon_hours.extend(("00", "0"))
        matched_dst = next((cand for cand in candidates if rem_dst[cand] > 0), None)
        if matched_dst is not None:
            for tok in src_tokens:
                rem_src[tok] -= 1
                if rem_src[tok] <= 0:
                    del rem_src[tok]
            rem_dst[matched_dst] -= 1
            if rem_dst[matched_dst] <= 0:
                del rem_dst[matched_dst]
            continue

        matched_colon = next(
            (
                h_cand
                for h_cand in colon_hours
                if re.search(rf"(?<!\d){re.escape(h_cand)}:{re.escape(suffix)}(?!\d)", plain_dst)
                and rem_dst[h_cand] > 0
                and rem_dst[suffix] > 0
            ),
            None,
        )
        if matched_colon is not None:
            for tok in src_tokens:
                rem_src[tok] -= 1
                if rem_src[tok] <= 0:
                    del rem_src[tok]
            for d_tok in (matched_colon, suffix):
                rem_dst[d_tok] -= 1
                if rem_dst[d_tok] <= 0:
                    del rem_dst[d_tok]
    return rem_src, rem_dst


def _reconcile_spelled_numbers(
    plain_src: str,
    src_nums: Counter[str],
    dst_nums: Counter[str],
) -> tuple[Counter[str], Counter[str]]:
    """Consume target digits matching standalone English spelled numbers in source."""
    rem_src = Counter(src_nums)
    rem_dst = Counter(dst_nums)
    if not rem_dst:
        return rem_src, rem_dst
    for match in _SPELLED_NUMBER_RE.finditer(plain_src):
        tens_word, unit_word, single_word = match.groups()
        if tens_word is not None and unit_word is not None:
            num_val = _SPELLED_TENS[tens_word.lower()] + _SPELLED_UNITS[unit_word.lower()]
        else:
            assert single_word is not None
            low = single_word.lower()
            if low == "one" and _NO_ONE_PREFIX_RE.search(plain_src[: match.start()]):
                continue
            num_val = _SPELLED_TENS[low] if low in _SPELLED_TENS else _SPELLED_UNITS[low]
        key = str(num_val)
        if rem_dst.get(key, 0) > 0:
            rem_dst[key] -= 1
            if rem_dst[key] <= 0:
                del rem_dst[key]
    return rem_src, rem_dst


def _consume_counter(counter: Counter[str], key: str) -> None:
    counter[key] -= 1
    if counter[key] <= 0:
        del counter[key]


def _parse_jp_kanji_number(token: str) -> int | None:
    if not token or token in _JP_KANJI_LARGE_UNITS:
        return None
    total = 0
    section = 0
    current = 0
    prev_large_unit = 10**18
    for ch in token:
        if "0" <= ch <= "9":
            current = current * 10 + int(ch)
        elif ch in _JP_KANJI_DIGITS:
            current = current * 10 + _JP_KANJI_DIGITS[ch]
        elif ch in _JP_KANJI_SMALL_UNITS:
            unit = _JP_KANJI_SMALL_UNITS[ch]
            section += (current if current else 1) * unit
            current = 0
        elif ch in _JP_KANJI_LARGE_UNITS:
            large_unit = _JP_KANJI_LARGE_UNITS[ch]
            if large_unit >= prev_large_unit:
                return None
            section += current
            if section == 0:
                return None
            total += section * large_unit
            prev_large_unit = large_unit
            section = 0
            current = 0
        else:
            return None
    return total + section + current


def _parse_jp_scaled_part(raw: str, unit_ch: str) -> int | None:
    scale = _JP_KANJI_LARGE_UNITS.get(unit_ch)
    if scale is None:
        return None
    if raw and (raw[0].isdigit() or "." in raw):
        try:
            val = Decimal(raw) * Decimal(scale)
        except InvalidOperation:
            return None
        if val != int(val):
            return None
        return int(val)
    parsed = _parse_jp_kanji_number(raw)
    return parsed * scale if parsed is not None else None


def _parse_id_scaled_value(raw_num: str, unit_word: str) -> int | None:
    scale = _ID_SCALE_WORDS.get(unit_word.lower())
    if scale is None:
        return None
    sep_match = re.search(r"[.,](\d+)$", raw_num)
    if sep_match is not None and len(sep_match.group(1)) == 3:
        norm = raw_num.replace(".", "").replace(",", "")
    else:
        norm = raw_num.replace(",", ".")
    try:
        val = Decimal(norm) * Decimal(scale)
    except InvalidOperation:
        return None
    if val != int(val):
        return None
    return int(val)


_JP_MONTH_TO_ID: dict[str, re.Pattern[str]] = {
    "1": re.compile(r"\bjanuari\b", re.IGNORECASE),
    "2": re.compile(r"\bfebruari\b", re.IGNORECASE),
    "3": re.compile(r"\bmaret\b", re.IGNORECASE),
    "4": re.compile(r"\bapril\b", re.IGNORECASE),
    "5": re.compile(r"\bmei\b", re.IGNORECASE),
    "6": re.compile(r"\bjuni\b", re.IGNORECASE),
    "7": re.compile(r"\bjuli\b", re.IGNORECASE),
    "8": re.compile(r"\bagustus\b", re.IGNORECASE),
    "9": re.compile(r"\bseptember\b", re.IGNORECASE),
    "10": re.compile(r"\boktober\b", re.IGNORECASE),
    "11": re.compile(r"\bnovember\b", re.IGNORECASE),
    "12": re.compile(r"\bdesember\b", re.IGNORECASE),
}
_JP_MONTH_SRC_RE = re.compile(r"(?<!\d)(1[0-2]|[1-9])月")
_ID_COMPOUND_NUM_LA = r"(?!\s+(?:belas|puluh|ratus|ribu|juta|miliar|triliun)\b)"
_JP_SMALL_NUM_ID_WORDS_RE: dict[str, re.Pattern[str]] = {
    "1": re.compile(r"\b(?:pertama|satu)\b", re.IGNORECASE),
    "2": re.compile(rf"\b(?:kedua|dua)\b{_ID_COMPOUND_NUM_LA}", re.IGNORECASE),
    "3": re.compile(rf"\b(?:ketiga|tiga)\b{_ID_COMPOUND_NUM_LA}", re.IGNORECASE),
    "4": re.compile(rf"\b(?:keempat|empat)\b{_ID_COMPOUND_NUM_LA}", re.IGNORECASE),
    "5": re.compile(rf"\b(?:kelima|lima)\b{_ID_COMPOUND_NUM_LA}", re.IGNORECASE),
    "6": re.compile(rf"\b(?:keenam|enam)\b{_ID_COMPOUND_NUM_LA}", re.IGNORECASE),
    "7": re.compile(rf"\b(?:ketujuh|tujuh)\b{_ID_COMPOUND_NUM_LA}", re.IGNORECASE),
    "8": re.compile(rf"\b(?:kedelapan|delapan)\b{_ID_COMPOUND_NUM_LA}", re.IGNORECASE),
    "9": re.compile(rf"\b(?:kesembilan|sembilan)\b{_ID_COMPOUND_NUM_LA}", re.IGNORECASE),
    "10": re.compile(r"\b(?:kesepuluh|sepuluh)\b", re.IGNORECASE),
}


def _reconcile_jp_numbers(
    plain_src: str,
    src_nums: Counter[str],
    dst_nums: Counter[str],
    *,
    plain_dst: str = "",
) -> tuple[Counter[str], Counter[str]]:
    """Reconcile JP time expressions, scaled units (万/億/兆), kanji numerals, and counters."""
    rem_src = Counter(src_nums)
    rem_dst = Counter(dst_nums)
    norm_src = plain_src.translate(_FULLWIDTH_NUM_TRANS)
    time_spans: list[tuple[int, int]] = []
    scaled_spans: list[tuple[int, int]] = []

    for match in _JP_TIME_RE.finditer(norm_src):
        meridiem, raw_h, half, raw_m = match.groups()
        hour = int(raw_h) if raw_h.isdigit() else _parse_jp_kanji_number(raw_h)
        if hour is None or not (0 <= hour <= 24):
            continue
        src_tokens: list[str] = []
        if raw_h.isdigit():
            src_tokens.append(_normalize_number_token(raw_h))
        if half is not None:
            suffix = "30"
        elif raw_m is not None:
            minute = int(raw_m) if raw_m.isdigit() else _parse_jp_kanji_number(raw_m)
            if minute is None or not (0 <= minute <= 59):
                continue
            suffix = f"{minute:02d}"
            if raw_m.isdigit():
                src_tokens.append(_normalize_number_token(raw_m))
        else:
            suffix = "00"
        if not all(rem_src[tok] > 0 for tok in src_tokens):
            continue

        candidates = [f"{hour}.{suffix}", f"{hour:02d}.{suffix}"]
        colon_hours = [str(hour), f"{hour:02d}"]
        if meridiem == "午後" and 1 <= hour <= 11:
            candidates.append(f"{hour + 12}.{suffix}")
            colon_hours.append(str(hour + 12))
        elif meridiem == "午前" and hour == 12:
            candidates.extend((f"00.{suffix}", f"0.{suffix}"))
            colon_hours.extend(("00", "0"))

        matched_dst = next((cand for cand in candidates if rem_dst[cand] > 0), None)
        if matched_dst is not None:
            for tok in src_tokens:
                _consume_counter(rem_src, tok)
            _consume_counter(rem_dst, matched_dst)
            time_spans.append(match.span())
            continue

        matched_colon = next(
            (
                h_cand
                for h_cand in colon_hours
                if re.search(rf"(?<!\d){re.escape(h_cand)}:{re.escape(suffix)}(?!\d)", plain_dst)
                and rem_dst[h_cand] > 0
                and rem_dst[suffix] > 0
            ),
            None,
        )
        if matched_colon is not None:
            for tok in src_tokens:
                _consume_counter(rem_src, tok)
            _consume_counter(rem_dst, matched_colon)
            _consume_counter(rem_dst, suffix)
            time_spans.append(match.span())
            continue

        if meridiem is not None and half is None and raw_m is None:
            alt_hours = [str(hour + 12)] if meridiem == "午後" and 1 <= hour <= 11 else []
            if meridiem == "午前" and hour == 12:
                alt_hours = ["00", "0"]
            matched_alt = next((h for h in alt_hours if rem_dst[h] > 0), None)
            if matched_alt is not None:
                for tok in src_tokens:
                    _consume_counter(rem_src, tok)
                _consume_counter(rem_dst, matched_alt)
                time_spans.append(match.span())

    if plain_dst and rem_dst:
        dst_scaled_entries: list[tuple[int, str]] = []
        for dm in _ID_SCALED_NUM_RE.finditer(plain_dst):
            d_val = _parse_id_scaled_value(dm.group(1), dm.group(2))
            if d_val is not None:
                dst_scaled_entries.append((d_val, _normalize_number_token(dm.group(1))))
        for sm in _JP_SCALED_NUM_RE.finditer(norm_src):
            s_start, s_end = sm.span()
            if any(s_start < te and s_end > ts for ts, te in time_spans):
                continue
            hi_raw, hi_unit, lo_raw, lo_unit = sm.groups()
            hi_val = _parse_jp_scaled_part(hi_raw, hi_unit)
            if hi_val is None:
                continue
            total_val = hi_val
            if lo_raw and lo_unit:
                lo_val = _parse_jp_scaled_part(lo_raw, lo_unit)
                if lo_val is None or lo_val >= _JP_KANJI_LARGE_UNITS[hi_unit]:
                    continue
                total_val += lo_val
            matched_dst_tok: str | None = None
            match_idx = -1
            for d_idx, (d_val, d_tok) in enumerate(dst_scaled_entries):
                if d_val == total_val and rem_dst.get(d_tok, 0) > 0:
                    matched_dst_tok = d_tok
                    match_idx = d_idx
                    break
            if matched_dst_tok is None:
                exact_key = str(total_val)
                if rem_dst.get(exact_key, 0) <= 0:
                    continue
                matched_dst_tok = exact_key
            else:
                dst_scaled_entries.pop(match_idx)
            embedded_src = Counter(
                _normalize_number_token(m.group(0)) for m in _NUM_RE.finditer(sm.group(0))
            )
            if embedded_src and any(rem_src.get(tok, 0) < cnt for tok, cnt in embedded_src.items()):
                continue
            for tok, cnt in embedded_src.items():
                for _ in range(cnt):
                    _consume_counter(rem_src, tok)
            _consume_counter(rem_dst, matched_dst_tok)
            scaled_spans.append((s_start, s_end))

    if rem_dst:
        for match in _JP_KANJI_NUM_RE.finditer(norm_src):
            start, end = match.span()
            if any(start < te and end > ts for ts, te in time_spans):
                continue
            if any(start < se and end > ss for ss, se in scaled_spans):
                continue
            token = match.group(0)
            if token.isascii():
                continue
            num_val = _parse_jp_kanji_number(token)
            if num_val is None:
                continue
            key = str(num_val)
            if rem_dst.get(key, 0) <= 0:
                continue
            embedded_src = Counter(
                _normalize_number_token(m.group(0)) for m in _NUM_RE.finditer(token)
            )
            if embedded_src and any(rem_src.get(tok, 0) < cnt for tok, cnt in embedded_src.items()):
                continue
            for tok, cnt in embedded_src.items():
                for _ in range(cnt):
                    _consume_counter(rem_src, tok)
            _consume_counter(rem_dst, key)

    if plain_dst and rem_src:
        matched_dst_counts: dict[str, int] = {}
        for match in _JP_PEOPLE_COUNTER_RE.finditer(norm_src):
            key = match.group(1)
            if rem_src.get(key, 0) <= rem_dst.get(key, 0):
                continue
            if key not in matched_dst_counts:
                matched_dst_counts[key] = len(_JP_PEOPLE_COLLECTIVE_ID_RE[key].findall(plain_dst))
            if matched_dst_counts[key] > 0:
                matched_dst_counts[key] -= 1
                _consume_counter(rem_src, key)
        matched_item_counts: dict[str, int] = {}
        for match in _JP_ITEM_COUNTER_RE.finditer(norm_src):
            key = match.group(1)
            if rem_src.get(key, 0) <= rem_dst.get(key, 0):
                continue
            if key not in matched_item_counts:
                matched_item_counts[key] = len(_JP_ITEM_COUNTER_ID_RE[key].findall(plain_dst))
            if matched_item_counts[key] > 0:
                matched_item_counts[key] -= 1
                _consume_counter(rem_src, key)
        matched_month_counts: dict[str, int] = {}
        for match in _JP_MONTH_SRC_RE.finditer(norm_src):
            m_key = match.group(1)
            if rem_src.get(m_key, 0) <= rem_dst.get(m_key, 0):
                continue
            if m_key not in matched_month_counts:
                matched_month_counts[m_key] = len(_JP_MONTH_TO_ID[m_key].findall(plain_dst))
            if matched_month_counts[m_key] > 0:
                matched_month_counts[m_key] -= 1
                _consume_counter(rem_src, m_key)
        for num_key, word_re in _JP_SMALL_NUM_ID_WORDS_RE.items():
            surplus = rem_src.get(num_key, 0) - rem_dst.get(num_key, 0)
            if surplus <= 0:
                continue
            word_hits = len(word_re.findall(plain_dst))
            for _ in range(min(surplus, word_hits)):
                _consume_counter(rem_src, num_key)

    return rem_src, rem_dst


def _extract_prose_numbers(text: str) -> list[str]:
    """Extract prose numeric tokens while ignoring leetspeak digits embedded inside ASCII words."""
    normalized = text.translate(_FULLWIDTH_NUM_TRANS)
    numbers: list[str] = []
    length = len(normalized)
    for match in _NUM_RE.finditer(normalized):
        start, end = match.start(), match.end()
        if (
            start > 0
            and end < length
            and normalized[start - 1].isascii()
            and normalized[start - 1].isalpha()
            and normalized[end].isascii()
            and normalized[end].isalpha()
        ):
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


def _is_whitelisted_deity_nya(matched: str, *, has_deity_context: bool = False) -> bool:
    if matched.endswith("-Nya"):
        stem = matched[:-4].lower()
    elif matched.endswith(("-Ku", "-Mu")):
        stem = matched[:-3].lower()
    else:
        return False
    _, _, deity_wl, ambiguous_stems = _load_postedit_qa_meta()
    if stem in deity_wl:
        return True
    return has_deity_context and stem in ambiguous_stems


def _check_choice_condition_leak(
    unit: TextUnit,
    translated_text: str,
    *,
    source_text: str | None = None,
) -> str | None:
    """Detect translated/leaked or missing/altered MPP_ChoiceEX choice conditions."""
    leak_hit = _TRANSLATED_CHOICE_COND_RE.search(translated_text)
    if leak_hit is not None:
        return f"Translated choice condition leaked: {leak_hit.group(0)!r}"
    if unit.bucket == "CHOICE":
        src_text = unit.source_text if source_text is None else source_text
        src_conds = _extract_choice_conditions(src_text)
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


def _compile_phrase_patterns(
    phrase: str,
    *,
    source_lang: str = "en",
) -> tuple[re.Pattern[str], ...]:
    if _JP_LEAK_RE.search(phrase):
        return (re.compile(_jp_term_pattern_str(phrase)),)
    boundary_l = r"(?<![A-Za-z0-9_])" if source_lang == "ja" else r"(?<!\w)"
    boundary_r = r"(?![A-Za-z0-9_])" if source_lang == "ja" else r"(?!\w)"
    left = boundary_l if phrase[0].isalnum() or phrase[0] == "_" else ""
    right = boundary_r if phrase[-1].isalnum() or phrase[-1] == "_" else ""
    ignore_case = (" " in phrase) or (phrase == phrase.lower())
    flags = re.IGNORECASE if ignore_case else 0
    pats = [re.compile(f"{left}{re.escape(phrase)}{right}", flags)]
    if not ignore_case:
        upper_phrase = phrase.upper()
        if upper_phrase != phrase:
            pats.append(re.compile(f"{left}{re.escape(upper_phrase)}{right}"))
    return tuple(pats)


def _compile_word_boundary_re(
    pattern: str,
    *,
    ignore_case: bool = True,
    source_lang: str = "en",
) -> re.Pattern[str] | None:
    cleaned = pattern.strip()
    if not cleaned:
        return None
    if _JP_LEAK_RE.search(cleaned):
        return re.compile(_jp_term_pattern_str(cleaned), re.IGNORECASE if ignore_case else 0)
    boundary_l = r"(?<![A-Za-z0-9_])" if source_lang == "ja" else r"(?<!\w)"
    boundary_r = r"(?![A-Za-z0-9_])" if source_lang == "ja" else r"(?!\w)"
    left = boundary_l if cleaned[0].isalnum() or cleaned[0] == "_" else ""
    right = boundary_r if cleaned[-1].isalnum() or cleaned[-1] == "_" else ""
    flags = re.IGNORECASE if ignore_case else 0
    return re.compile(f"{left}{re.escape(cleaned)}{right}", flags)


def _is_ascii_word_char(ch: str) -> bool:
    return ch.isascii() and (ch.isalnum() or ch == "_")


def _has_ascii_bounded_ci(needle_lower: str, haystack_lower: str) -> bool:
    """Fast-path True when ASCII needle occurs with exact ASCII \\w word boundaries."""
    n_len = len(needle_lower)
    h_len = len(haystack_lower)
    if n_len == 0 or n_len > h_len:
        return False
    check_left = _is_ascii_word_char(needle_lower[0])
    check_right = _is_ascii_word_char(needle_lower[-1])
    start = 0
    while True:
        pos = haystack_lower.find(needle_lower, start)
        if pos == -1:
            return False
        end = pos + n_len
        left_ok = (
            not check_left
            or pos == 0
            or (
                haystack_lower[pos - 1].isascii()
                and not _is_ascii_word_char(haystack_lower[pos - 1])
            )
        )
        right_ok = (
            not check_right
            or end == h_len
            or (haystack_lower[end].isascii() and not _is_ascii_word_char(haystack_lower[end]))
        )
        if left_ok and right_ok:
            return True
        start = pos + 1


def _sub_ascii_bounded(
    text: str,
    needle: str,
    *,
    ignore_case: bool,
    ascii_boundary_only: bool,
) -> str | None:
    """Replace ASCII needle with ' ' on word boundaries; return None on non-ASCII neighbors."""
    n_len = len(needle)
    if n_len == 0:
        return text
    hay = text.lower() if ignore_case else text
    if len(hay) != len(text):
        return None
    target = needle.lower() if ignore_case else needle
    first_pos = hay.find(target)
    if first_pos == -1:
        return text
    check_left = _is_ascii_word_char(needle[0])
    check_right = _is_ascii_word_char(needle[-1])
    h_len = len(text)
    out: list[str] = []
    cursor = 0
    pos = first_pos
    while pos != -1:
        end = pos + n_len
        left_ok = True
        if check_left and pos > 0:
            ch = text[pos - 1]
            if not ch.isascii():
                if not ascii_boundary_only:
                    return None
            elif _is_ascii_word_char(ch):
                left_ok = False
        right_ok = True
        if check_right and end < h_len:
            ch = text[end]
            if not ch.isascii():
                if not ascii_boundary_only:
                    return None
            elif _is_ascii_word_char(ch):
                right_ok = False
        if left_ok and right_ok:
            out.append(text[cursor:pos])
            out.append(" ")
            cursor = end
            pos = hay.find(target, end)
        else:
            pos = hay.find(target, pos + 1)
    if cursor == 0:
        return text
    out.append(text[cursor:])
    return "".join(out)


class _ProtectedPhraseIndex:
    """Rarest-word-indexed lazy matcher avoiding eager regex compilation."""

    def __init__(self, phrases: Sequence[str], *, source_lang: str = "en") -> None:
        self._phrase_set: set[str] = set()
        self._source_lang = source_lang
        self._token_re = _ASCII_WORD_TOKEN_RE if source_lang == "ja" else _WORD_TOKEN_RE
        self._by_word: dict[str, list[tuple[int, int, str, str]]] = {}
        self._fallback_rules: list[tuple[int, int, str, str]] = []
        self._pattern_cache: dict[str, tuple[re.Pattern[str], ...]] = {}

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
            neg_len = -len(phrase)
            if safe_toks:
                key = min(safe_toks, key=lambda t: (token_freq[t], -len(t)))
                self._by_word.setdefault(key, []).append((neg_len, idx, phrase.lower(), phrase))
            else:
                cf_phrase = (
                    unicodedata.normalize("NFKC", phrase).casefold()
                    if self._source_lang == "ja"
                    else phrase.casefold()
                )
                self._fallback_rules.append((neg_len, idx, cf_phrase, phrase))

    def _get_patterns(self, phrase: str) -> tuple[re.Pattern[str], ...]:
        pats = self._pattern_cache.get(phrase)
        if pats is None:
            compile_phrase = (
                unicodedata.normalize("NFKC", phrase) if self._source_lang == "ja" else phrase
            )
            pats = _compile_phrase_patterns(compile_phrase, source_lang=self._source_lang)
            self._pattern_cache[phrase] = pats
        return pats

    def _apply_phrase_mask(self, text: str, phrase: str) -> str:
        eff_phrase = unicodedata.normalize("NFKC", phrase) if self._source_lang == "ja" else phrase
        if eff_phrase.isascii():
            ascii_only = self._source_lang == "ja"
            ignore_case = (" " in eff_phrase) or (eff_phrase == eff_phrase.lower())
            if ignore_case:
                fast = _sub_ascii_bounded(
                    text,
                    eff_phrase,
                    ignore_case=True,
                    ascii_boundary_only=ascii_only,
                )
                if fast is not None:
                    return fast
            else:
                fast = _sub_ascii_bounded(
                    text,
                    eff_phrase,
                    ignore_case=False,
                    ascii_boundary_only=ascii_only,
                )
                if fast is not None:
                    upper_phrase = eff_phrase.upper()
                    if upper_phrase != eff_phrase:
                        fast = _sub_ascii_bounded(
                            fast,
                            upper_phrase,
                            ignore_case=False,
                            ascii_boundary_only=ascii_only,
                        )
                    if fast is not None:
                        return fast
        masked = text
        for pat in self._get_patterns(phrase):
            masked = pat.sub(" ", masked)
        return masked

    def mask(
        self,
        text: str,
        *,
        extra_phrase: str | None = None,
        extra_patterns: tuple[re.Pattern[str], ...] = (),
    ) -> str:
        if not text:
            return ""
        work_text = unicodedata.normalize("NFKC", text) if self._source_lang == "ja" else text
        candidates: list[tuple[int, int, str | None, tuple[re.Pattern[str], ...] | None]] = []
        text_lower = work_text.lower()
        if self._by_word:
            words = set(self._token_re.findall(text_lower))
            for word in words:
                bucket = self._by_word.get(word)
                if bucket is not None:
                    for neg_len, idx, phrase_lower, phrase in bucket:
                        if phrase_lower in text_lower:
                            candidates.append((neg_len, idx, phrase, None))
        folded = work_text.casefold()
        if self._fallback_rules:
            for neg_len, idx, cf_phrase, phrase in self._fallback_rules:
                if cf_phrase in folded:
                    candidates.append((neg_len, idx, phrase, None))
        eff_extra = (
            unicodedata.normalize("NFKC", extra_phrase)
            if (extra_phrase and self._source_lang == "ja")
            else extra_phrase
        )
        if (
            eff_extra
            and extra_patterns
            and extra_phrase not in self._phrase_set
            and eff_extra.casefold() in folded
        ):
            candidates.append((-len(eff_extra), -1, None, extra_patterns))

        if not candidates:
            return _WHITESPACE_RE.sub(" ", work_text).strip()

        if len(candidates) > 1:
            candidates.sort(key=lambda item: (item[0], item[1]))
        masked = work_text
        for _, _, phrase, patterns in candidates:
            if phrase is not None:
                masked = self._apply_phrase_mask(masked, phrase)
            elif patterns is not None:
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


def build_script_leak_exempt_terms(
    terms_by_table: Mapping[str, Sequence[str]],
    style_profile: GameStyleProfile | None,
    source_lang: str,
) -> tuple[str, ...] | None:
    """Return JA actor names exempt from qa_script_leak (excluding translated glossary targets)."""
    if source_lang != "ja":
        return None
    translated_actor_terms_cf = _collect_translated_glossary_terms_cf(style_profile)
    return tuple(
        actor
        for actor in terms_by_table.get("Actors", ())
        if unicodedata.normalize("NFKC", actor.strip()).casefold() not in translated_actor_terms_cf
    )


def _collect_translated_glossary_terms_cf(
    style_profile: GameStyleProfile | None,
) -> frozenset[str]:
    if style_profile is None:
        return frozenset()
    terms_cf: set[str] = set()
    for term, entry in style_profile.glossary.items():
        cleaned_term = term.strip()
        cleaned_target = entry.target.strip()
        if (
            entry.mode == "translate"
            and cleaned_term
            and cleaned_target
            and cleaned_target != cleaned_term
        ):
            terms_cf.add(unicodedata.normalize("NFKC", cleaned_term).casefold())
    return frozenset(terms_cf)


class _QAContext:
    """Precompiled per-project QA lookup tables shared across all units in run_qa()."""

    def __init__(
        self,
        protected_terms: Sequence[str],
        style_profile: GameStyleProfile | None,
        *,
        source_lang: str = "en",
        script_leak_exempt_terms: Sequence[str] | None = None,
    ) -> None:
        self.source_lang = source_lang
        self._token_re = _ASCII_WORD_TOKEN_RE if source_lang == "ja" else _WORD_TOKEN_RE
        base_phrases: dict[str, str] = {}
        for term in protected_terms:
            cleaned = term.strip()
            if cleaned:
                base_phrases.setdefault(cleaned, cleaned)
        if style_profile is not None:
            for term, entry in style_profile.glossary.items():
                if is_active_keep_glossary_term(entry, source_lang):
                    cleaned = term.strip()
                    if cleaned and (
                        is_exempt_keep_category(entry.category)
                        or source_lang == "ja"
                        or not is_common_english_term(cleaned)
                    ):
                        base_phrases.setdefault(cleaned, cleaned)
        ordered = sorted(base_phrases.values(), key=len, reverse=True)
        self._ordered_phrases: tuple[str, ...] = tuple(ordered)
        self._script_leak_ordered_phrases: tuple[str, ...] | None = None
        self.translated_actor_terms_cf: frozenset[str] = (
            _collect_translated_glossary_terms_cf(style_profile)
            if source_lang == "ja"
            else frozenset()
        )
        if source_lang == "ja":
            sl_phrases: dict[str, str] = {}
            seed_phrases = (
                script_leak_exempt_terms
                if script_leak_exempt_terms is not None
                else protected_terms
            )
            for term in seed_phrases:
                cleaned = term.strip()
                if cleaned:
                    sl_phrases.setdefault(cleaned, cleaned)
            if style_profile is not None:
                for term, entry in style_profile.glossary.items():
                    if (
                        entry.mode == "keep"
                        and entry.category.strip().casefold() == "custom"
                        and is_active_keep_glossary_term(entry, source_lang)
                    ):
                        cleaned = term.strip()
                        if cleaned:
                            sl_phrases.setdefault(cleaned, cleaned)
            self._script_leak_ordered_phrases = tuple(
                sorted(sl_phrases.values(), key=len, reverse=True)
            )
        self._phrase_index: _ProtectedPhraseIndex | None = None
        self._script_leak_phrase_index: _ProtectedPhraseIndex | None = None
        self._glued_entity_index: _GluedEntityIndex | None = None
        self._speaker_patterns: dict[str, tuple[re.Pattern[str], ...]] = {}
        self._speaker_glued_indices: dict[str, _GluedEntityIndex] = {}
        self._keep_terms: dict[str, str] = {}
        self._keep_buckets: dict[str, tuple[UnitBucket, ...]] = {}
        self._keep_by_word: dict[str, list[str]] = {}
        self._keep_fallback: list[tuple[str, str]] = []
        self._keep_dst_cache: dict[str, re.Pattern[str] | None] = {}
        self._keep_rule_cache: dict[str, _GlossaryKeepRule | None] = {}
        self._tr_targets: dict[str, str] = {}
        self._tr_buckets: dict[str, tuple[UnitBucket, ...]] = {}
        self._tr_polysemous: set[str] = set()
        self._tr_by_word: dict[str, list[str]] = {}
        self._tr_fallback: list[tuple[str, str]] = []
        self._tr_src_cache: dict[str, re.Pattern[str] | None] = {}
        self._tr_dst_main_cache: dict[str, re.Pattern[str] | None] = {}
        self._tr_rule_cache: dict[str, _GlossaryTranslateRule | None] = {}

        if style_profile is not None:
            term_words: list[tuple[str, Any, list[str]]] = []
            word_freq: dict[str, int] = {}
            for term, entry in style_profile.glossary.items():
                words = _WORD_TOKEN_RE.findall(term.lower()) if term.isascii() else []
                term_words.append((term, entry, words))
                for w in set(words):
                    word_freq[w] = word_freq.get(w, 0) + 1
            for term, entry, words in term_words:
                anchor = min(words, key=lambda w: (word_freq[w], -len(w))) if words else None
                if entry.mode == "keep":
                    if not is_active_keep_glossary_term(entry, source_lang):
                        continue
                    if (
                        not is_exempt_keep_category(entry.category)
                        and source_lang != "ja"
                        and is_common_english_term(term)
                    ):
                        continue
                    self._keep_terms[term] = term
                    self._keep_buckets[term] = entry.buckets
                    if anchor is not None:
                        self._keep_by_word.setdefault(anchor, []).append(term)
                    else:
                        term_cf = (
                            unicodedata.normalize("NFKC", term.strip()).casefold()
                            if source_lang == "ja"
                            else term.strip().casefold()
                        )
                        self._keep_fallback.append((term, term_cf))
                else:
                    self._tr_targets[term] = entry.target
                    self._tr_buckets[term] = entry.buckets
                    if _is_polysemous_stat_entry(term, entry):
                        self._tr_polysemous.add(term)
                    if anchor is not None:
                        self._tr_by_word.setdefault(anchor, []).append(term)
                    else:
                        term_cf = (
                            unicodedata.normalize("NFKC", term.strip()).casefold()
                            if source_lang == "ja"
                            else term.strip().casefold()
                        )
                        self._tr_fallback.append((term, term_cf))

    @property
    def phrase_index(self) -> _ProtectedPhraseIndex:
        if self._phrase_index is None:
            self._phrase_index = _ProtectedPhraseIndex(
                self._ordered_phrases,
                source_lang=self.source_lang,
            )
        return self._phrase_index

    @property
    def script_leak_phrase_index(self) -> _ProtectedPhraseIndex:
        if self._script_leak_ordered_phrases is None:
            return self.phrase_index
        if self._script_leak_phrase_index is None:
            self._script_leak_phrase_index = _ProtectedPhraseIndex(
                self._script_leak_ordered_phrases,
                source_lang=self.source_lang,
            )
        return self._script_leak_phrase_index

    @property
    def glued_entity_index(self) -> _GluedEntityIndex:
        if self._glued_entity_index is None:
            self._glued_entity_index = _GluedEntityIndex(self._ordered_phrases)
        return self._glued_entity_index

    def _norm_term(self, raw: str) -> str:
        return unicodedata.normalize("NFKC", raw) if self.source_lang == "ja" else raw

    def _compile_keep_dst(self, term: str) -> re.Pattern[str] | None:
        if term in self._keep_dst_cache:
            return self._keep_dst_cache[term]
        cleaned_t = self._norm_term(term).strip()
        dst_re: re.Pattern[str] | None = None
        if cleaned_t:
            if _JP_LEAK_RE.search(cleaned_t):
                dst_re = re.compile(_jp_term_pattern_str(cleaned_t), re.IGNORECASE)
            else:
                left = r"(?<!\w)" if cleaned_t[0].isalnum() or cleaned_t[0] == "_" else ""
                right = (
                    r"(?:-(?:ku|mu|nya|lah|kah|pun)|ku|mu|nya)?(?!\w)"
                    if cleaned_t[-1].isalnum() or cleaned_t[-1] == "_"
                    else ""
                )
                dst_re = re.compile(f"{left}{re.escape(cleaned_t)}{right}", re.IGNORECASE)
        self._keep_dst_cache[term] = dst_re
        return dst_re

    def _compile_keep_rule(self, term: str) -> _GlossaryKeepRule | None:
        if term in self._keep_rule_cache:
            return self._keep_rule_cache[term]
        compile_term = self._norm_term(term)
        # Avoid redundant case-sensitive compile for uncased scripts (e.g. Japanese).
        is_uncased = (
            compile_term.casefold() == compile_term and compile_term.upper() == compile_term
        )
        src_ci = _compile_word_boundary_re(
            compile_term,
            ignore_case=not is_uncased,
            source_lang=self.source_lang,
        )
        src_cs = (
            src_ci
            if is_uncased
            else _compile_word_boundary_re(
                compile_term, ignore_case=False, source_lang=self.source_lang
            )
        )
        if src_ci is None or src_cs is None:
            self._keep_rule_cache[term] = None
            return None
        upper_term = compile_term.upper()
        src_upper = (
            _compile_word_boundary_re(upper_term, ignore_case=False, source_lang=self.source_lang)
            if upper_term != compile_term
            else None
        )
        rule = _GlossaryKeepRule(
            term=term,
            always_ci=is_uncased or (compile_term == compile_term.lower()),
            src_ci_re=src_ci,
            src_cs_re=src_cs,
            src_upper_re=src_upper,
            dst_re=None,
        )
        self._keep_rule_cache[term] = rule
        return rule

    def _compile_translate_src(self, term: str) -> re.Pattern[str] | None:
        if term in self._tr_src_cache:
            return self._tr_src_cache[term]
        compile_term = self._norm_term(term)
        is_uncased = (
            compile_term.casefold() == compile_term and compile_term.upper() == compile_term
        )
        src_ci = _compile_word_boundary_re(
            compile_term,
            ignore_case=not is_uncased,
            source_lang=self.source_lang,
        )
        self._tr_src_cache[term] = src_ci
        return src_ci

    def _compile_translate_dst_main(self, term: str) -> re.Pattern[str] | None:
        if term in self._tr_dst_main_cache:
            return self._tr_dst_main_cache[term]
        cleaned_tgt = self._norm_term(self._tr_targets[term]).strip()
        dst_main: re.Pattern[str] | None = None
        if cleaned_tgt:
            if _JP_LEAK_RE.search(cleaned_tgt):
                dst_main = re.compile(_jp_term_pattern_str(cleaned_tgt), re.IGNORECASE)
            else:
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
        self._tr_dst_main_cache[term] = dst_main
        return dst_main

    def _compile_translate_rule(self, term: str) -> _GlossaryTranslateRule | None:
        if term in self._tr_rule_cache:
            return self._tr_rule_cache[term]
        src_ci = self._compile_translate_src(term)
        if src_ci is None:
            self._tr_rule_cache[term] = None
            return None
        target = self._tr_targets[term]
        cleaned_tgt = self._norm_term(target).strip()
        dst_main = self._compile_translate_dst_main(term)
        dst_nasal: re.Pattern[str] | None = None
        if cleaned_tgt:
            right = (
                r"(?:kan|i|an)?(?:ku|mu|nya|lah|kah|pun)?(?!\w)"
                if cleaned_tgt[-1].isalnum()
                else ""
            )
            nasal = _KTSP_NASAL.get(cleaned_tgt[0].lower())
            if nasal and len(cleaned_tgt) > 1:
                stem = re.escape(cleaned_tgt[1:])
                dst_nasal = re.compile(
                    rf"(?<!\w)(?:me|pe){nasal}{stem}{right}",
                    re.IGNORECASE,
                )
        rule = _GlossaryTranslateRule(
            term=term,
            target=target,
            src_ci_re=src_ci,
            dst_main_re=dst_main,
            dst_nasal_re=dst_nasal,
        )
        self._tr_rule_cache[term] = rule
        return rule

    def candidate_keep_terms(self, text: str) -> list[str]:
        if not self._keep_terms or not text:
            return []
        text_lower = text.lower()
        terms: list[str] = []
        if self._keep_by_word:
            seen: set[str] = set()
            for word in set(self._token_re.findall(text_lower)):
                bucket = self._keep_by_word.get(word)
                if bucket is not None:
                    for term in bucket:
                        if term not in seen and term.lower() in text_lower:
                            seen.add(term)
                            terms.append(term)
        if self._keep_fallback:
            text_cf = (
                unicodedata.normalize("NFKC", text).casefold()
                if self.source_lang == "ja"
                else text.casefold()
            )
            for term, term_cf in self._keep_fallback:
                if term_cf and term_cf in text_cf:
                    terms.append(term)
        return terms

    def candidate_translate_terms(self, text: str) -> list[str]:
        if not self._tr_targets or not text:
            return []
        text_lower = text.lower()
        terms: list[str] = []
        if self._tr_by_word:
            seen: set[str] = set()
            for word in set(self._token_re.findall(text_lower)):
                bucket = self._tr_by_word.get(word)
                if bucket is not None:
                    for term in bucket:
                        if term not in seen and term.lower() in text_lower:
                            seen.add(term)
                            terms.append(term)
        if self._tr_fallback:
            text_cf = (
                unicodedata.normalize("NFKC", text).casefold()
                if self.source_lang == "ja"
                else text.casefold()
            )
            for term, term_cf in self._tr_fallback:
                if term_cf and term_cf in text_cf:
                    terms.append(term)
        return terms

    def speaker_patterns(self, speaker: str) -> tuple[re.Pattern[str], ...]:
        pats = self._speaker_patterns.get(speaker)
        if pats is None:
            compile_speaker = (
                unicodedata.normalize("NFKC", speaker) if self.source_lang == "ja" else speaker
            )
            pats = _compile_phrase_patterns(compile_speaker, source_lang=self.source_lang)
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

    for match in _DUP_ENTITY_GLUE_RE.finditer(plain_dst):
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
    *,
    source_lang: str = "en",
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
            if is_active_keep_glossary_term(entry, source_lang):
                cleaned = term.strip()
                if cleaned and (
                    is_exempt_keep_category(entry.category)
                    or source_lang == "ja"
                    or not is_common_english_term(cleaned)
                ):
                    phrases.setdefault(cleaned, cleaned)
    return tuple(sorted(phrases.values(), key=len, reverse=True))


def _mask_protected_phrases(
    text: str,
    phrases: Sequence[str],
    *,
    source_lang: str = "en",
) -> str:
    if not text or not phrases:
        return _WHITESPACE_RE.sub(" ", text).strip()
    return _ProtectedPhraseIndex(phrases, source_lang=source_lang).mask(text)


def _filter_lingua_words(words: Sequence[str], plain_src: str) -> list[str]:
    non_loan = [w for w in words if w.lower() not in _LOANWORDS]
    filtered = [
        w
        for w in non_loan
        if not (
            len(w) >= 2
            and w[0].isupper()
            and w.lower() not in _EN_STOPWORDS
            and w.lower() not in _ID_STOPWORDS
            and re.search(rf"\b{re.escape(w)}\b", plain_src) is not None
        )
    ]
    if len(non_loan) >= 3 and len(filtered) < 2:
        return non_loan
    return filtered


def _strip_loanwords(words: Sequence[str]) -> list[str]:
    return [w for w in (tok.lower() for tok in words) if w not in _LOANWORDS]


def _word_boundary_search(
    pattern: str,
    text: str,
    *,
    ignore_case: bool = True,
    source_lang: str = "en",
) -> bool:
    cleaned = pattern.strip()
    if not cleaned:
        return False
    flags = re.IGNORECASE if ignore_case else 0
    if _JP_LEAK_RE.search(cleaned):
        return re.search(_jp_term_pattern_str(cleaned), text, flags) is not None
    boundary_l = r"(?<![A-Za-z0-9_])" if source_lang == "ja" else r"(?<!\w)"
    boundary_r = r"(?![A-Za-z0-9_])" if source_lang == "ja" else r"(?!\w)"
    left = boundary_l if cleaned[0].isalnum() or cleaned[0] == "_" else ""
    right = boundary_r if cleaned[-1].isalnum() or cleaned[-1] == "_" else ""
    return re.search(f"{left}{re.escape(cleaned)}{right}", text, flags) is not None


def _keep_term_in_source(term: str, plain_src: str, *, source_lang: str = "en") -> bool:
    eff_term = unicodedata.normalize("NFKC", term) if source_lang == "ja" else term
    eff_src = unicodedata.normalize("NFKC", plain_src) if source_lang == "ja" else plain_src
    if eff_src.isupper() or eff_term == eff_term.lower():
        return _word_boundary_search(eff_term, eff_src, ignore_case=True, source_lang=source_lang)
    return _word_boundary_search(
        eff_term,
        eff_src,
        ignore_case=False,
        source_lang=source_lang,
    ) or _word_boundary_search(
        eff_term.upper(),
        eff_src,
        ignore_case=False,
        source_lang=source_lang,
    )


def _keep_term_in_target(term: str, plain_dst: str, *, source_lang: str = "en") -> bool:
    eff_term = unicodedata.normalize("NFKC", term) if source_lang == "ja" else term
    eff_dst = unicodedata.normalize("NFKC", plain_dst) if source_lang == "ja" else plain_dst
    cleaned = eff_term.strip()
    if not cleaned:
        return True
    if _JP_LEAK_RE.search(cleaned):
        return re.search(_jp_term_pattern_str(cleaned), eff_dst, re.IGNORECASE) is not None
    left = r"(?<!\w)" if cleaned[0].isalnum() or cleaned[0] == "_" else ""
    right = (
        r"(?:-(?:ku|mu|nya|lah|kah|pun)|ku|mu|nya)?(?!\w)"
        if cleaned[-1].isalnum() or cleaned[-1] == "_"
        else ""
    )
    return re.search(f"{left}{re.escape(cleaned)}{right}", eff_dst, re.IGNORECASE) is not None


_KTSP_NASAL: dict[str, str] = {"k": "ng", "t": "n", "s": "ny", "p": "m"}


def _glossary_target_present(target: str, plain_dst: str) -> bool:
    cleaned = target.strip()
    if not cleaned:
        return True
    if _JP_LEAK_RE.search(cleaned):
        return re.search(_jp_term_pattern_str(cleaned), plain_dst, re.IGNORECASE) is not None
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


@lru_cache(maxsize=512)
def _compile_stat_context_re(term: str) -> re.Pattern[str] | None:
    cleaned = term.strip()
    if not cleaned:
        return None
    left = r"(?<!\w)" if cleaned[0].isalnum() or cleaned[0] == "_" else ""
    right = r"(?!\w)" if cleaned[-1].isalnum() or cleaned[-1] == "_" else ""
    core = re.escape(cleaned)
    return re.compile(
        rf"(?:[+-]\s*\d+\s+{core}{right}|(?<!\w)\d+\s+{core}{right}|{left}{core}\s*(?:[+-]\s*\d+|[:+-]))",
        re.IGNORECASE,
    )


def _is_stat_mechanic_context(
    term: str,
    src_body: str,
    src_tokens: Sequence[EscapeToken],
    src_ci_re: re.Pattern[str] | None = None,
    source_lang: str = "en",
) -> bool:
    """Return True when a 1-word common English term appears in stat/mechanic context."""
    if len(_WORD_RE.findall(src_body)) <= 2:
        return True
    stat_re = _compile_stat_context_re(term)
    if stat_re is not None and stat_re.search(src_body) is not None:
        return True
    ci_re = src_ci_re or _compile_word_boundary_re(term, ignore_case=True, source_lang=source_lang)
    if ci_re is not None:
        for match in ci_re.finditer(src_body):
            matched = match.group(0)
            if not matched or not (matched[0].isupper() or matched.isupper()):
                continue
            raw_before = src_body[: match.start()]
            before = raw_before.rstrip(_SENTENCE_LEADING_OPENER_STRIP)
            at_sentence_start = (
                (not before)
                or bool(_END_PUNCT_RE.search(before) or before.endswith((":", "\n", "…")))
                or bool(_COMMA_QUOTE_OPENER_RE.search(raw_before))
            )
            if not at_sentence_start:
                return True
        in_color = False
        for tok in src_tokens:
            if tok.kind == "ESCAPE_COLOR":
                in_color = tok.code_key not in ("\\c[0]", "\\c")
            elif tok.kind == "TEXT" and in_color and ci_re.search(tok.raw) is not None:
                return True
    return False


def _is_valid_title_shape(words: Sequence[str]) -> bool:
    content_words = [w for w in words if len(w) >= 3]
    if content_words:
        titled = sum(1 for w in content_words if w[0].isupper() or w.isupper())
        return titled * 2 >= len(content_words)
    return any(w[0].isupper() or w.isupper() for w in words)


def _extract_color_wrapped_spans(tokens: Sequence[EscapeToken]) -> list[str]:
    spans: list[str] = []
    in_color = False
    buf: list[str] = []
    for tok in tokens:
        if tok.kind == "ESCAPE_COLOR":
            if tok.code_key in ("\\c[0]", "\\c"):
                if in_color and buf:
                    seg = "".join(buf).strip()
                    if seg:
                        spans.append(seg)
                in_color = False
                buf = []
            else:
                if in_color and buf:
                    seg = "".join(buf).strip()
                    if seg:
                        spans.append(seg)
                in_color = True
                buf = []
        elif in_color and tok.kind == "TEXT":
            buf.append(tok.raw)
    if in_color and buf:
        seg = "".join(buf).strip()
        if seg:
            spans.append(seg)
    return spans


def _mask_embedded_en_titles(
    dst_tokens: Sequence[EscapeToken],
    plain_src: str,
    dst_check_eval: str,
    *,
    force_no_lingua: bool = False,
) -> str:
    """Mask embedded EN titles in Indonesian outer frames for qa_still_english/overlap."""
    if not dst_check_eval or not plain_src:
        return dst_check_eval
    plain_src_lower = plain_src.lower()
    quoted_spans: list[tuple[str, str]] = []
    for match in _QUOTED_SPAN_RE.finditer(dst_check_eval):
        full = match.group(0)
        inner = full[1:-1].strip()
        words = _WORD_RE.findall(inner)
        if (
            1 <= len(words) <= 6
            and inner.lower() in plain_src_lower
            and _is_valid_title_shape(words)
        ):
            quoted_spans.append((full, inner))

    color_spans: list[str] = []
    for seg in _extract_color_wrapped_spans(dst_tokens):
        words = _WORD_RE.findall(seg)
        if (
            1 <= len(words) <= 5
            and _INTERNAL_SENT_END_RE.search(seg) is None
            and seg.lower() in plain_src_lower
            and seg in dst_check_eval
        ):
            color_spans.append(seg)

    if not quoted_spans and not color_spans:
        return dst_check_eval

    frame_text = dst_check_eval
    src_frame_text = plain_src
    for full, inner in quoted_spans:
        frame_text = frame_text.replace(full, " ")
        inner_pat = _compile_word_boundary_re(inner, ignore_case=True)
        if inner_pat is not None:
            src_frame_text = inner_pat.sub(" ", src_frame_text)
    for seg in color_spans:
        seg_pat = _compile_word_boundary_re(seg, ignore_case=False)
        if seg_pat is not None:
            frame_text = seg_pat.sub(" ", frame_text, count=1)
        else:
            frame_text = frame_text.replace(seg, " ", 1)
        seg_ci = _compile_word_boundary_re(seg, ignore_case=True)
        if seg_ci is not None:
            src_frame_text = seg_ci.sub(" ", src_frame_text)

    frame_words = [w.lower() for w in _WORD_RE.findall(frame_text)]
    non_loan = [w for w in frame_words if w not in _LOANWORDS]
    if not non_loan:
        return dst_check_eval
    if any(w in _EN_STOPWORDS for w in frame_words):
        return dst_check_eval

    if any(w in _ID_STOPWORDS or w in _ID_FRAME_WORDS for w in frame_words):
        return frame_text

    frame_set = set(frame_words)
    src_frame_words = {w.lower() for w in _WORD_RE.findall(src_frame_text)}
    union = frame_set | src_frame_words
    jaccard = (len(frame_set & src_frame_words) / len(union)) if union else 1.0
    if jaccard > 0.35:
        return dst_check_eval

    detector = None if force_no_lingua else _get_lingua_detector()
    if detector is not None:
        from lingua import Language

        confs = {
            cv.language: cv.value for cv in detector.compute_language_confidence_values(frame_text)
        }
        if confs.get(Language.ENGLISH, 0.0) >= 0.70:
            return dst_check_eval
    return frame_text


def _has_spam_repetition(plain_dst: str) -> bool:
    for match in _REPEAT_SPAM_RE.finditer(plain_dst):
        unit = match.group(1).strip().lower()
        if not unit or len(set(unit)) <= 1 or unit in _LAUGH_REPEAT_UNITS:
            continue
        return True
    return False


_MIDWORD_TRUNC_TAIL_RE = re.compile(r"[A-Za-z]-$")
_MIDWORD_TRUNC_CLOSERS = " \t\r\n\"'\u201d\u2019)].\u2026"
_MIDWORD_TRUNC_SRC_ALLOW_TAILS: tuple[str, ...] = (
    "-",
    "\u2014",
    "\u2013",
    "\u2015",
    "--",
    "\u2014\u2014",
    "\u2015\u2015",
    "\uff5e",
    "\u301c",
)


def _strip_trailing_escapes_and_closers(tokens: Sequence[EscapeToken]) -> str:
    end = len(tokens)
    while end > 0:
        tok = tokens[end - 1]
        if tok.kind != "TEXT":
            end -= 1
            continue
        if not tok.raw.rstrip(_MIDWORD_TRUNC_CLOSERS):
            end -= 1
            continue
        break
    joined = "".join(t.raw for t in tokens[:end] if t.kind == "TEXT")
    return joined.rstrip(_MIDWORD_TRUNC_CLOSERS)


_TRUNC_COMPLETE_SRC_PUNCTS: frozenset[str] = frozenset({".", "!", "?", "...", "\u2026"})


_EXPLICIT_URL_RE = re.compile(r"\b(?:https?://|www\.)[^\s<>\]\"']+", re.IGNORECASE)
_URL_ONLY_STRIP_CHARS = " \t\r\n.,;:!?()[]<>\"'"


def _is_url_only_text(text: str) -> bool:
    """Return True when text contains only explicit URLs or URL-to-URL markdown links."""
    if not text or _EXPLICIT_URL_RE.search(text) is None:
        return False
    return not _EXPLICIT_URL_RE.sub("", text).strip(_URL_ONLY_STRIP_CHARS)


def _matches_strict_en_passthrough(
    src_eval: str,
    dst_eval: str,
    raw_src_words: Sequence[str],
) -> bool:
    if _is_url_only_text(src_eval):
        return False
    raw_src_lower = [w.lower() for w in raw_src_words]
    allow_exact = (
        len(raw_src_lower) >= 3
        or (len(raw_src_lower) >= 2 and any(w in _EN_STOPWORDS for w in raw_src_lower))
    ) and not _is_all_caps_acronym_only(raw_src_words)
    if not allow_exact:
        return False
    src_norm = _NON_ALNUM_RE.sub(" ", src_eval.lower()).strip()
    dst_norm = _NON_ALNUM_RE.sub(" ", dst_eval.lower()).strip()
    return bool(src_norm) and src_norm == dst_norm


def is_strict_en_passthrough(
    source_text: str,
    target_text: str,
    *,
    protected_terms: Sequence[str] = (),
) -> bool:
    """Return True when non-JP English prose is echoed back verbatim."""
    src_plain = _mask_kaomoji(strip_escapes_to_plain(source_text)).strip()
    if not src_plain or _JP_LEAK_RE.search(src_plain) is not None:
        return False
    if _is_url_only_text(src_plain):
        return False
    dst_plain = _mask_kaomoji(strip_escapes_to_plain(target_text)).strip()
    if protected_terms:
        src_plain = _mask_protected_phrases(src_plain, protected_terms, source_lang="ja")
        dst_plain = _mask_protected_phrases(dst_plain, protected_terms, source_lang="ja")
    src_no_sfx, _ = strip_asterisk_sfx(src_plain)
    if not src_no_sfx or (
        _is_nonverbal_interjection(src_no_sfx) or is_expressive_vocalization(src_no_sfx)
    ):
        return False
    raw_src_words = _WORD_RE.findall(_POSSESSIVE_S_RE.sub("", src_no_sfx))
    return _matches_strict_en_passthrough(src_plain, dst_plain, raw_src_words)


def is_truncated_translation(
    source_text: str,
    target_text: str,
    *,
    source_lang: str = "en",
    bucket: str | None = None,
    location: str | None = None,
) -> bool:
    """Detect mid-word hyphen cutoffs or severely shortened bare-ending outputs."""
    src_eval = source_text.replace("\ufeff", "")
    if source_lang == "ja":
        src_eval = strip_ruby_tags(src_eval)
    src_tokens = tokenize_mv_escapes(src_eval)
    dst_tokens = tokenize_mv_escapes(target_text)
    if _detect_midword_truncation(src_tokens, dst_tokens) is not None:
        return True
    bucket_key = (bucket or "DIALOGUE").strip().upper()
    loc_low = (location or "").strip().lower()
    src_plain = _mask_kaomoji(_strip_escapes_from_tokens(src_tokens)).strip()
    dst_plain = _mask_kaomoji(_strip_escapes_from_tokens(dst_tokens)).strip()
    src_clean = _strip_trailing_escapes_and_closers(src_tokens)
    norm_jp = source_lang == "ja"
    src_punct = _extract_end_punctuation_from_tokens(src_tokens, normalize_jp=norm_jp)
    dst_punct = _extract_end_punctuation_from_tokens(dst_tokens, normalize_jp=norm_jp)
    is_complete_src = src_punct in _TRUNC_COMPLETE_SRC_PUNCTS or src_clean.endswith(
        (".", "!", "?", "\u3002", "\uff01", "\uff1f")
    )
    if bucket_key == "CHOICE":
        min_src_len = 35
        min_ratio = 0.65 if (len(src_plain) >= 60 and is_complete_src) else 0.50
    elif bucket_key == "UI_MENU":
        if "desc" in loc_low:
            min_src_len, min_ratio = 30, 0.55
        else:
            min_src_len, min_ratio = 40, 0.45
    else:
        min_src_len, min_ratio = 25, 0.65
    if len(src_plain) < min_src_len or (len(dst_plain) / len(src_plain)) >= min_ratio:
        return False
    if src_clean.endswith(_MIDWORD_TRUNC_SRC_ALLOW_TAILS):
        return False
    return is_complete_src and dst_punct == "bare"


def _detect_midword_truncation(
    src_tokens: Sequence[EscapeToken],
    dst_tokens: Sequence[EscapeToken],
) -> str | None:
    dst_clean = _strip_trailing_escapes_and_closers(dst_tokens)
    if not _MIDWORD_TRUNC_TAIL_RE.search(dst_clean):
        return None
    src_clean = _strip_trailing_escapes_and_closers(src_tokens)
    if src_clean.endswith(_MIDWORD_TRUNC_SRC_ALLOW_TAILS):
        return None
    return f"Mid-word hyphen truncation detected at end of target: {dst_clean[-24:]!r}"


def check_unit_qa(
    unit: TextUnit,
    translated_text: str,
    *,
    style_profile: GameStyleProfile | None = None,
    protected_terms: Sequence[str] = (),
    force_no_lingua: bool = False,
    register: RegisterKind | None = None,
    _qa_context: _QAContext | None = None,
    _plain_dst_out: dict[str, str] | None = None,
    only_codes: frozenset[str] | None = None,
    extra_forbidden_words: Sequence[str | Mapping[str, Any]] = (),
    source_lang: str = "en",
    custom_tags: Sequence[str] = (),
    enable_mz_slug_macros: bool = True,
    keep_exact: Collection[str] | None = None,
) -> list[QAIssue]:
    """Run deterministic EN->ID QA checks on one unit and return any issues."""
    if source_lang == "auto":
        source_lang, _ = detect_project_source_lang((unit.source_text,))

    def _want(code: str) -> bool:
        return only_codes is None or code in only_codes

    source_text_eval = (
        unit.source_text.replace("\ufeff", "") if "\ufeff" in unit.source_text else unit.source_text
    )
    src_tokens = tokenize_mv_escapes(
        strip_ruby_tags(source_text_eval) if source_lang == "ja" else source_text_eval,
        custom_tags=custom_tags,
        enable_mz_slug_macros=enable_mz_slug_macros,
    )
    dst_tokens = tokenize_mv_escapes(
        translated_text,
        custom_tags=custom_tags,
        enable_mz_slug_macros=enable_mz_slug_macros,
    )
    plain_src = _strip_escapes_from_tokens(src_tokens)
    choice_cond_issue = (
        _check_choice_condition_leak(unit, translated_text, source_text=source_text_eval)
        if _want("qa_choice_condition_leak")
        else None
    )
    tag_leak_issues = (
        find_tag_leak_issues(
            source_text_eval,
            translated_text,
            src_tokens=src_tokens,
            dst_tokens=dst_tokens,
        )
        if _want("qa_tag_leak")
        else ()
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

    if not plain_src or not has_translatable_script(_mask_kaomoji(plain_src), source_lang):
        return early_issues

    src_sp_prefix, src_body_raw = (
        strip_inline_speaker_for_check(plain_src) if unit.bucket == "DIALOGUE" else ("", plain_src)
    )
    src_body = src_body_raw.strip() if src_sp_prefix else plain_src
    if src_sp_prefix and (
        not src_body or not has_translatable_script(_mask_kaomoji(src_body), source_lang)
    ):
        return early_issues

    plain_dst = _strip_escapes_from_tokens(dst_tokens)
    if _plain_dst_out is not None and plain_dst:
        _plain_dst_out[unit.unit_id] = plain_dst
    issues: list[QAIssue] = []

    def add(
        code: QAFlagCode,
        detail: str,
        *,
        severity: Literal["error", "warning"] = "error",
    ) -> None:
        if only_codes is not None and code not in only_codes:
            return
        issues.append(QAIssue(unit_id=unit.unit_id, code=code, detail=detail, severity=severity))

    if src_sp_prefix:
        _, dst_body_raw = strip_inline_speaker_for_check(plain_dst, expected_prefix=src_sp_prefix)
        dst_body = dst_body_raw.strip()
    else:
        dst_body = plain_dst

    dst_body_clean = _mask_kaomoji(dst_body)
    is_dst_empty = not plain_dst or (
        not _ALNUM_RE.search(dst_body_clean)
        and not (
            source_lang in ("ja", "zh") and has_translatable_script(dst_body_clean, source_lang)
        )
    )
    if is_dst_empty:
        add("qa_empty_translation", "Translated plain text is empty")
        issues.extend(early_issues)
        return issues

    protected_phrases: tuple[str, ...] = ()
    extra_sp: str | None = None
    extra_pats: tuple[re.Pattern[str], ...] = ()
    need_src_mask = only_codes is None or bool(
        only_codes
        & {
            "qa_untranslated_exact",
            "qa_high_english_overlap",
            "qa_still_english",
            "qa_length_ratio",
            "qa_repetition",
        }
    )
    need_dst_mask = (
        only_codes is None
        or bool(
            only_codes
            & {
                "qa_untranslated_exact",
                "qa_high_english_overlap",
                "qa_still_english",
                "qa_forbidden_word",
                "qa_cek_kata_warning",
                "qa_adj_sekali_warning",
                "qa_stiff_dialogue_formal_words_warning",
                "qa_forbidden_format",
                "qa_glued_entity",
                "qa_pronoun_mix",
            }
        )
        or (source_lang == "ja" and "qa_script_leak" in only_codes)
    )
    src_masked = plain_src
    dst_masked = plain_dst
    src_check_masked = src_body
    dst_check_masked = dst_body
    if need_src_mask or need_dst_mask:
        if _qa_context is not None:
            extra_pats: tuple[re.Pattern[str], ...] = ()
            if unit.speaker and unit.speaker != "NARRATOR":
                cleaned_sp = unit.speaker.strip()
                if cleaned_sp:
                    extra_sp = cleaned_sp
                    extra_pats = _qa_context.speaker_patterns(cleaned_sp)
            if need_src_mask:
                src_masked = _qa_context.phrase_index.mask(
                    plain_src,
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
            if need_dst_mask:
                dst_masked = _qa_context.phrase_index.mask(
                    plain_dst,
                    extra_phrase=extra_sp,
                    extra_patterns=extra_pats,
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
            protected_phrases = _collect_protected_phrases(
                unit, protected_terms, style_profile, source_lang=source_lang
            )
            if need_src_mask:
                src_masked = _mask_protected_phrases(
                    plain_src, protected_phrases, source_lang=source_lang
                )
                src_check_masked = (
                    _mask_protected_phrases(src_body, protected_phrases, source_lang=source_lang)
                    if src_sp_prefix
                    else src_masked
                )
            if need_dst_mask:
                dst_masked = _mask_protected_phrases(
                    plain_dst, protected_phrases, source_lang=source_lang
                )
                dst_check_masked = (
                    _mask_protected_phrases(dst_body, protected_phrases, source_lang=source_lang)
                    if src_sp_prefix
                    else dst_masked
                )

    need_nonverbal = only_codes is None or bool(
        only_codes
        & {
            "qa_untranslated_exact",
            "qa_high_english_overlap",
            "qa_still_english",
            "qa_length_ratio",
            "qa_repetition",
        }
    )
    is_nonverbal = (
        (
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
        if need_nonverbal
        else False
    )

    src_body_eval = _mask_kaomoji(src_body)
    plain_src_eval = _mask_kaomoji(plain_src)
    plain_dst_eval = _mask_kaomoji(plain_dst)
    src_check_eval = _mask_kaomoji(src_check_masked) if need_src_mask else src_body_eval
    dst_check_eval = _mask_kaomoji(dst_check_masked) if need_dst_mask else dst_body_clean

    # 1. Untranslated / still English detection.
    want_lang = (
        _want("qa_untranslated_exact")
        or _want("qa_high_english_overlap")
        or _want("qa_still_english")
    )
    dst_words_raw = (
        _WORD_RE.findall(plain_dst_eval) if (want_lang or _want("qa_repetition")) else []
    )
    if want_lang:
        src_no_sfx, _ = strip_asterisk_sfx(src_check_eval)
        raw_src_words = _WORD_RE.findall(_POSSESSIVE_S_RE.sub("", src_no_sfx))
        src_words = _strip_loanwords(raw_src_words)
        if source_lang == "en":
            dst_check_eval_titles = _mask_embedded_en_titles(
                dst_tokens,
                plain_src,
                dst_check_eval,
                force_no_lingua=force_no_lingua,
            )
            dst_masked_words = _WORD_RE.findall(_POSSESSIVE_S_RE.sub("", dst_check_eval_titles))
            dst_words = _strip_loanwords(dst_masked_words)
        else:
            dst_check_eval_titles = dst_check_eval
            dst_masked_words = []
            dst_words = []
    else:
        dst_check_eval_titles = dst_check_eval
        raw_src_words = []
        src_words = []
        dst_masked_words = []
        dst_words = []

    is_skipped_ja_scroll_credit = (
        source_lang == "ja"
        and unit.bucket == "SCROLL"
        and normalize_for_translation(
            unit.source_text, bucket="SCROLL", source_lang="ja"
        ).skip_translation
    )
    if source_lang == "ja":
        if _want("qa_untranslated_exact") and not is_nonverbal and not is_skipped_ja_scroll_credit:
            src_ja_norm = _WHITESPACE_RE.sub(" ", src_check_eval).strip().casefold()
            dst_ja_norm = _WHITESPACE_RE.sub(" ", dst_check_eval).strip().casefold()
            if src_ja_norm:
                if _JP_LEAK_RE.search(src_ja_norm) is not None:
                    if src_ja_norm == dst_ja_norm:
                        add("qa_untranslated_exact", "Translation matches Japanese source verbatim")
                elif _matches_strict_en_passthrough(src_check_eval, dst_check_eval, raw_src_words):
                    # Keep qa_still_english/overlap off in ja mode so short acronyms stay clean.
                    add("qa_untranslated_exact", "Translation matches English source verbatim")
    elif source_lang == "zh":
        if _want("qa_untranslated_exact") and not is_nonverbal:
            src_zh_norm = _WHITESPACE_RE.sub(" ", src_check_eval).strip().casefold()
            dst_zh_norm = _WHITESPACE_RE.sub(" ", dst_check_eval).strip().casefold()
            if src_zh_norm:
                if _JP_LEAK_RE.search(src_zh_norm) is not None:
                    if src_zh_norm == dst_zh_norm:
                        add("qa_untranslated_exact", "Translation matches Chinese source verbatim")
                elif _matches_strict_en_passthrough(src_check_eval, dst_check_eval, raw_src_words):
                    add("qa_untranslated_exact", "Translation matches English source verbatim")
    elif want_lang and not is_nonverbal:
        src_ui_cf = _WHITESPACE_RE.sub(" ", src_body_eval).strip().casefold()
        dst_ui_cf = _WHITESPACE_RE.sub(" ", dst_body_clean).strip().casefold()
        keep_exact_cf = {
            s.strip().casefold() for s in (keep_exact or ()) if isinstance(s, str) and s.strip()
        }
        glossary_keep_cf = (
            {
                t.strip().casefold()
                for t, entry in style_profile.glossary.items()
                if entry.mode == "keep"
                and t.strip()
                and (not entry.buckets or unit.bucket in entry.buckets)
            }
            if style_profile is not None
            else set()
        )
        protected_cf = {t.strip().casefold() for t in protected_terms if t and t.strip()}
        if (
            src_ui_cf in _CANONICAL_EN_UI_LABELS_CF
            and src_ui_cf == dst_ui_cf
            and src_ui_cf not in keep_exact_cf
            and src_ui_cf not in glossary_keep_cf
            and src_ui_cf not in protected_cf
        ):
            add(
                "qa_untranslated_exact",
                f"UI label {src_body_eval.strip()!r} left untranslated verbatim",
            )
        elif _matches_strict_en_passthrough(src_body_eval, dst_body_clean, raw_src_words):
            add("qa_untranslated_exact", "Translation matches English source verbatim")
        elif len(src_words) >= 3:
            src_set = set(src_words)
            dst_set = set(dst_words)
            union = src_set | dst_set
            if union and (len(src_set & dst_set) / len(union)) > 0.6:
                add("qa_high_english_overlap", "Word overlap with English source exceeds 0.6")

            en_stops = sum(1 for w in dst_words if w in _EN_STOPWORDS)
            id_stops = sum(1 for w in dst_words if w in _ID_STOPWORDS)
            lingua_words = _filter_lingua_words(dst_masked_words, plain_src)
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
                    s.strip() for s in _QA_SENTENCE_SPLIT_RE.split(src_check_eval) if s.strip()
                ]
                dst_sents = [
                    s.strip()
                    for s in _QA_SENTENCE_SPLIT_RE.split(dst_check_eval_titles)
                    if s.strip()
                ]
                if len(dst_sents) >= 2 or len(src_sents) >= 2:
                    src_sent_norms = {
                        _NON_ALNUM_RE.sub(" ", s.lower()).strip() for s in src_sents if s.strip()
                    }
                    for dst_sent in dst_sents:
                        sent_non_loan = _filter_lingua_words(
                            _WORD_RE.findall(_POSSESSIVE_S_RE.sub("", dst_sent)),
                            plain_src,
                        )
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

    # 2. Abnormal source->ID length ratio bounds.
    if _want("qa_length_ratio") and not is_nonverbal and src_body_eval:
        src_len = len(src_body_eval)
        ratio = len(dst_body_clean) / src_len
        if source_lang in ("ja", "zh"):
            kanji_ratio = len(_KANJI_CHAR_RE.findall(src_body_eval)) / src_len
            if src_len >= 25:
                ja_min, ja_max = 0.80, min(4.80, 3.80 + 1.50 * kanji_ratio)
                if ratio < ja_min or ratio > ja_max:
                    add(
                        "qa_length_ratio",
                        f"Abnormal JP->ID length ratio {ratio:.2f} "
                        f"(expected {ja_min:.2f}-{ja_max:.2f})",
                    )
            elif src_len >= 12:
                ja_min, ja_max = 0.75, min(5.25, 4.00 + 2.00 * kanji_ratio)
                if ratio < ja_min or ratio > ja_max:
                    add(
                        "qa_length_ratio",
                        f"Abnormal JP->ID length ratio {ratio:.2f} "
                        f"(expected {ja_min:.2f}-{ja_max:.2f})",
                    )
            elif src_len >= 8 and (ratio < 0.50 or ratio > 5.00):
                add(
                    "qa_length_ratio",
                    f"Abnormal short JP->ID length ratio {ratio:.2f} (expected 0.50-5.00)",
                )
        elif src_len >= 25:
            if ratio < 0.65 or ratio > 2.2:
                add(
                    "qa_length_ratio",
                    f"Abnormal EN->ID length ratio {ratio:.2f} (expected 0.65-2.2)",
                )
        elif ratio < 0.25 or ratio > 3.5:
            add("qa_length_ratio", f"Abnormal short-string length ratio {ratio:.2f} (max 3.5)")

    # 3. Lost prose numbers or emotional punctuation.
    if _want("qa_lost_number"):
        src_nums = Counter(_normalize_number_token(n) for n in _extract_prose_numbers(plain_src))
        dst_nums = Counter(_normalize_number_token(n) for n in _extract_prose_numbers(plain_dst))
        rem_src_nums, rem_dst_nums = _reconcile_clock_numbers(
            plain_src,
            src_nums,
            dst_nums,
            plain_dst=plain_dst,
        )
        if source_lang != "ja":
            rem_src_nums, rem_dst_nums = _reconcile_spelled_numbers(
                plain_src,
                rem_src_nums,
                rem_dst_nums,
            )
        else:
            rem_src_nums, rem_dst_nums = _reconcile_jp_numbers(
                plain_src,
                rem_src_nums,
                rem_dst_nums,
                plain_dst=plain_dst,
            )
            if unit.bucket == "SCROLL" and rem_src_nums:
                scrubbed_dst = _SCROLL_NON_NUM_ONE_RE.sub(" ", plain_dst.lower())
                for m in _SCROLL_SPELLED_WORD_RE.finditer(scrubbed_dst):
                    num_key = _SCROLL_SPELLED_WORD_TO_NUM.get(m.group(0))
                    if num_key and num_key in rem_src_nums:
                        _consume_counter(rem_src_nums, num_key)
        if rem_src_nums != rem_dst_nums:
            missing_nums = rem_src_nums - rem_dst_nums
            extra_nums = rem_dst_nums - rem_src_nums
            is_singular_article_one = (
                source_lang != "ja"
                and not missing_nums
                and extra_nums == Counter({"1": 1})
                and _SINGULAR_ARTICLE_RE.search(plain_src) is not None
            )
            if not is_singular_article_one:
                add(
                    "qa_lost_number",
                    f"Numeric token mismatch: expected {dict(src_nums)}, got {dict(dst_nums)}",
                )

    if _want("qa_punctuation_drift"):
        p_src_cmp = (
            _JP_THREE_DOT_RE.sub("...", plain_src_eval).translate(_JP_PUNCT_NORM_TRANS)
            if source_lang == "ja"
            else plain_src_eval
        )
        p_dst_cmp = (
            _JP_THREE_DOT_RE.sub("...", plain_dst_eval).translate(_JP_PUNCT_NORM_TRANS)
            if source_lang == "ja"
            else plain_dst_eval
        )
        if (
            (_MULTI_Q_RE.search(p_src_cmp) and not _MULTI_Q_RE.search(p_dst_cmp))
            or (_BANG_RE.search(p_src_cmp) and not _BANG_RE.search(p_dst_cmp))
            or (_ELLIPSIS_RE.search(p_src_cmp) and not _ELLIPSIS_RE.search(p_dst_cmp))
        ):
            add("qa_punctuation_drift", "Lost emotional punctuation (!, ??, or ...)")

    # 4. Indonesian affix-aware glossary compliance (body-only so locked Speaker: prefixes pass).
    if not _want("qa_glossary_mismatch"):
        pass
    elif _qa_context is not None:
        src_is_upper = src_body.isupper()
        src_match_body = (
            unicodedata.normalize("NFKC", src_body) if source_lang == "ja" else src_body
        )
        dst_match_body = (
            unicodedata.normalize("NFKC", dst_body) if source_lang == "ja" else dst_body
        )
        dst_body_lower = dst_match_body.lower()
        for keep_term in _qa_context.candidate_keep_terms(src_match_body):
            keep_buckets = _qa_context._keep_buckets.get(keep_term, ())
            if keep_buckets and unit.bucket not in keep_buckets:
                continue
            cleaned_keep = _qa_context._norm_term(keep_term).strip()
            if (
                cleaned_keep
                and cleaned_keep.isascii()
                and _has_ascii_bounded_ci(cleaned_keep.lower(), dst_body_lower)
            ):
                continue
            keep_rule = _qa_context._compile_keep_rule(keep_term)
            if keep_rule is None:
                continue
            if src_is_upper or keep_rule.always_ci:
                in_src = keep_rule.src_ci_re.search(src_match_body) is not None
            else:
                in_src = keep_rule.src_cs_re.search(src_match_body) is not None or (
                    keep_rule.src_upper_re is not None
                    and keep_rule.src_upper_re.search(src_match_body) is not None
                )
            if not in_src:
                continue
            dst_re = _qa_context._compile_keep_dst(keep_term)
            if dst_re is None or dst_re.search(dst_match_body) is not None:
                continue
            add(
                "qa_glossary_mismatch",
                f"Keep-term {keep_rule.term!r} missing from translation",
            )
        tr_candidates = _qa_context.candidate_translate_terms(src_match_body)
        if tr_candidates:
            lazy_src_masked: str | None = (
                (
                    unicodedata.normalize("NFKC", src_check_masked)
                    if source_lang == "ja"
                    else src_check_masked
                )
                if need_src_mask
                else None
            )
            # Span-consuming longest-match-first (by NFKC length on JA) so compound terms
            # suppress shadowed sub-terms even when halfwidth katakana has more raw code points.
            ordered_tr_candidates = sorted(
                tr_candidates,
                key=lambda t: (-len(_qa_context._norm_term(t).strip()), -len(t.strip()), t),
            )
            consumed_tr_spans = _SortedSpanSet()
            for tr_term in ordered_tr_candidates:
                tr_buckets = _qa_context._tr_buckets.get(tr_term, ())
                if tr_buckets and unit.bucket not in tr_buckets:
                    continue
                src_re = _qa_context._compile_translate_src(tr_term)
                if src_re is None:
                    continue
                if lazy_src_masked is None:
                    extra_pats_lazy: tuple[re.Pattern[str], ...] = ()
                    extra_sp_lazy: str | None = None
                    if unit.speaker and unit.speaker != "NARRATOR":
                        cleaned_sp = unit.speaker.strip()
                        if cleaned_sp:
                            extra_sp_lazy = cleaned_sp
                            extra_pats_lazy = _qa_context.speaker_patterns(cleaned_sp)
                    lazy_src_masked = _qa_context.phrase_index.mask(
                        src_match_body,
                        extra_phrase=extra_sp_lazy,
                        extra_patterns=extra_pats_lazy,
                    )
                unconsumed_match = False
                for m in src_re.finditer(lazy_src_masked):
                    s, e = m.start(), m.end()
                    if consumed_tr_spans.is_covered(s, e):
                        continue
                    consumed_tr_spans.add(s, e)
                    unconsumed_match = True
                if not unconsumed_match:
                    continue
                cleaned_tgt = _qa_context._norm_term(_qa_context._tr_targets[tr_term]).strip()
                if (
                    cleaned_tgt
                    and cleaned_tgt.isascii()
                    and _has_ascii_bounded_ci(cleaned_tgt.lower(), dst_body_lower)
                ):
                    continue
                if (
                    tr_term in _qa_context._tr_polysemous
                    and unit.bucket in ("DIALOGUE", "CHOICE", "SCROLL")
                    and not _is_stat_mechanic_context(
                        tr_term,
                        src_match_body,
                        src_tokens,
                        src_re,
                        source_lang=source_lang,
                    )
                ):
                    continue
                dst_main = _qa_context._compile_translate_dst_main(tr_term)
                if dst_main is None or dst_main.search(dst_match_body) is not None:
                    continue
                tr_rule = _qa_context._compile_translate_rule(tr_term)
                if tr_rule is None:
                    continue
                if tr_rule.dst_nasal_re is not None and tr_rule.dst_nasal_re.search(dst_match_body):
                    continue
                add(
                    "qa_glossary_mismatch",
                    f"Glossary target {tr_rule.target!r} for {tr_rule.term!r} not found",
                )
    elif style_profile is not None:
        ordered_glossary = sorted(
            style_profile.glossary.items(),
            key=lambda kv: (-len(kv[0].strip()), kv[0]),
        )
        jp_matched_terms: set[str] | None = None
        if source_lang == "ja":
            jp_tr_terms = [
                term
                for term, entry in ordered_glossary
                if entry.mode != "keep"
                and (not entry.buckets or unit.bucket in entry.buckets)
                and term.strip()
            ]
            jp_matched_terms = (
                set(split_match_jp(src_check_masked, jp_tr_terms)) if jp_tr_terms else set()
            )
        consumed_tr_spans_single = _SortedSpanSet()
        dst_match_body_single = (
            unicodedata.normalize("NFKC", dst_body) if source_lang == "ja" else dst_body
        )
        for term, entry in ordered_glossary:
            if entry.buckets and unit.bucket not in entry.buckets:
                continue
            if entry.mode == "keep":
                if (
                    not is_exempt_keep_category(entry.category)
                    and source_lang != "ja"
                    and is_common_english_term(term)
                ):
                    continue
                if not _keep_term_in_source(term, src_body, source_lang=source_lang):
                    continue
                if not _keep_term_in_target(term, dst_body, source_lang=source_lang):
                    add("qa_glossary_mismatch", f"Keep-term {term!r} missing from translation")
            else:
                cleaned_term = term.strip()
                if not cleaned_term:
                    continue
                if source_lang == "ja":
                    if jp_matched_terms is None or term not in jp_matched_terms:
                        continue
                else:
                    term_pat = re.compile(rf"(?<!\w){re.escape(cleaned_term)}(?!\w)", re.IGNORECASE)
                    matched_spans: list[tuple[int, int]] = []
                    unconsumed_match = False
                    for m in term_pat.finditer(src_check_masked):
                        s, e = m.start(), m.end()
                        if consumed_tr_spans_single.is_covered(s, e):
                            continue
                        matched_spans.append((s, e))
                        unconsumed_match = True
                    if not unconsumed_match:
                        continue
                    for s, e in matched_spans:
                        consumed_tr_spans_single.add(s, e)
                eff_target = (
                    unicodedata.normalize("NFKC", entry.target)
                    if source_lang == "ja"
                    else entry.target
                )
                if _glossary_target_present(eff_target, dst_match_body_single):
                    continue
                if (
                    _is_polysemous_stat_entry(term, entry)
                    and unit.bucket in ("DIALOGUE", "CHOICE", "SCROLL")
                    and not _is_stat_mechanic_context(
                        cleaned_term, src_body, src_tokens, source_lang=source_lang
                    )
                ):
                    continue
                add(
                    "qa_glossary_mismatch",
                    f"Glossary target {entry.target!r} for {term!r} not found",
                )

    # 5. Hallucination repetition check (exempting reduplication and source vocalizations).
    if _want("qa_repetition"):
        skip_nonverbal_rep = is_nonverbal and (
            len(_WORD_RE.findall(dst_body_clean)) <= len(_WORD_RE.findall(src_body_eval)) + 2
        )
        if not skip_nonverbal_rep:
            if _has_spam_repetition(plain_dst_eval):
                add("qa_repetition", "Repeated substring hallucination detected")
            elif len(dst_words_raw) > 10:
                unique_ratio = len({w.lower() for w in dst_words_raw}) / len(dst_words_raw)
                if unique_ratio < 0.35:
                    add(
                        "qa_repetition",
                        f"Unique token ratio too low ({unique_ratio:.2f} < 0.35)",
                    )

    if _want("qa_adjacent_duplicate_word") and not is_nonverbal:
        for match in _ADJACENT_DUP_WORD_RE.finditer(plain_dst_eval):
            word_low = match.group(1).lower()
            if word_low in _DUP_WORD_EXEMPT:
                continue
            if (word_low, match.group(2).lower()) in _DUP_WORD_PAIR_EXEMPT:
                continue
            prefix_tail = plain_dst_eval[: match.start()].rstrip(" \t,")
            if _STUTTER_PREFIX_DUP_RE.search(prefix_tail):
                continue
            add(
                "qa_adjacent_duplicate_word",
                f"Adjacent duplicate word: {match.group(0)!r}",
            )
            break

    # 6. Zero-tolerance forbidden words / calques (run on protected-term-masked plain text).
    need_forbidden_rules = (
        _want("qa_forbidden_word")
        or _want("qa_forbidden_format")
        or _want("qa_glued_escape_clitic")
    )
    if need_forbidden_rules:
        word_patterns, plain_formats, raw_formats = _load_forbidden_rules(
            str(DEFAULT_FORBIDDEN_WORDS_PATH)
        )
        extra_forbidden_rules = (
            _compile_extra_forbidden_patterns(_canonical_extra_forbidden_key(extra_forbidden_words))
            if extra_forbidden_words and _want("qa_forbidden_word")
            else ()
        )
    else:
        word_patterns, plain_formats, raw_formats = (), (), ()
        extra_forbidden_rules = ()
    slang_allow = _effective_slang_allowlist(style_profile)
    if _want("qa_forbidden_word"):
        matched_forbidden: list[str] = []
        prefilter = _load_forbidden_word_prefilter(str(DEFAULT_FORBIDDEN_WORDS_PATH))
        if prefilter is None or prefilter.search(dst_masked) is not None:
            for pat in word_patterns:
                hit = pat.search(dst_masked)
                if hit is not None and hit.group(0).strip().lower() not in slang_allow:
                    matched_forbidden.append(hit.group(0))
        if extra_forbidden_rules:
            resolved_extra_reg = (
                _resolve_qa_register(
                    unit.speaker,
                    register,
                    bucket=unit.bucket,
                    style_profile=style_profile,
                )
                if any(regs for _, _, regs in extra_forbidden_rules)
                else None
            )
            for pat, buckets, registers in extra_forbidden_rules:
                if buckets and unit.bucket not in buckets:
                    continue
                if registers and resolved_extra_reg not in registers:
                    continue
                hit = pat.search(dst_masked)
                if hit is not None and hit.group(0).strip().lower() not in slang_allow:
                    matched_forbidden.append(hit.group(0))
        if matched_forbidden:
            joined = ", ".join(dict.fromkeys(matched_forbidden))
            add("qa_forbidden_word", f"Forbidden word/calque matched: {joined}")

    need_deity_ctx = _want("qa_cek_kata_warning") or _want("qa_forbidden_format")
    has_deity_ctx = has_deity_context_in_text(dst_body) if need_deity_ctx else False
    if _want("qa_cek_kata_warning"):
        for ctx_rule in _load_contextual_warnings(str(DEFAULT_FORBIDDEN_WORDS_PATH)):
            if ctx_rule.require_no_deity_context and has_deity_ctx:
                continue
            if ctx_rule.skip_if_in_source and ctx_rule.pattern.search(plain_src) is not None:
                continue
            if any(ex.search(plain_dst) is not None for ex in ctx_rule.exclude_if_any):
                continue
            ctx_hit = ctx_rule.pattern.search(dst_masked)
            if ctx_hit is not None:
                add(
                    "qa_cek_kata_warning",
                    f"Contextual check [{ctx_rule.name}]: {ctx_hit.group(0)!r}",
                    severity="warning",
                )

    is_narrator = unit.speaker.strip().lower() == "narrator"
    want_stiff_warnings = _want("qa_adj_sekali_warning") or _want(
        "qa_stiff_dialogue_formal_words_warning"
    )
    want_narrator_slang = _want("qa_narrator_slang_warning") and is_narrator
    narrator_rule = (
        style_profile.resolve_speaker_rule("NARRATOR")
        if (
            is_narrator
            and style_profile is not None
            and (want_stiff_warnings or want_narrator_slang)
        )
        else None
    )
    is_standard_narrator = is_narrator and (
        narrator_rule is None or narrator_rule.casualness_tier != "tier_3_sangat_gaul"
    )

    if want_stiff_warnings and not is_standard_narrator:
        resolved_register = _resolve_qa_register(
            unit.speaker,
            register,
            bucket=unit.bucket,
            style_profile=style_profile,
        )
        if unit.bucket in ("DIALOGUE", "CHOICE") and resolved_register != "formal":
            if _want("qa_adj_sekali_warning"):
                adj_hit = _ADJ_SEKALI_RE.search(dst_check_eval)
                if adj_hit is not None:
                    add(
                        "qa_adj_sekali_warning",
                        f"Stiff adjective + 'sekali' in casual dialogue: {adj_hit.group(0)!r}",
                        severity="warning",
                    )
            if _want("qa_stiff_dialogue_formal_words_warning"):
                stiff_hit = _STIFF_DIALOGUE_FORMAL_WORDS_RE.search(dst_check_eval)
                if stiff_hit is not None:
                    add(
                        "qa_stiff_dialogue_formal_words_warning",
                        f"Stiff formal connector in casual dialogue: {stiff_hit.group(0)!r}",
                        severity="warning",
                    )

    if want_narrator_slang and is_standard_narrator:
        unquoted_narr = _QUOTED_SPAN_RE.sub(" ", dst_body_clean)
        unquoted_narr = _JP_QUOTED_SPAN_RE.sub(" ", unquoted_narr)
        unquoted_narr = mask_single_quoted_spans(unquoted_narr)
        narr_hit = _NARRATOR_SLANG_RE.search(_mask_cave_gua_nouns(unquoted_narr))
        if narr_hit is not None and narr_hit.group(0).strip().lower() not in slang_allow:
            add(
                "qa_narrator_slang_warning",
                f"Casual slang/particle in NARRATOR line: {narr_hit.group(0)!r}",
                severity="warning",
            )

    if (
        style_profile is not None
        and unit.speaker
        and unit.speaker.strip().upper() != "NARRATOR"
        and _want("qa_voice_archetype_drift_warning")
    ):
        sp_rule = style_profile.resolve_speaker_rule(unit.speaker)
        if sp_rule is not None and sp_rule.voice_archetype in (
            "noble_formal",
            "elder_archaic",
            "shy_polite",
        ):
            unquoted_arch = _QUOTED_SPAN_RE.sub(" ", dst_body_clean)
            unquoted_arch = _JP_QUOTED_SPAN_RE.sub(" ", unquoted_arch)
            unquoted_arch = mask_single_quoted_spans(unquoted_arch)
            drift_hit = _VOICE_DRIFT_STREET_SLANG_RE.search(_mask_cave_gua_nouns(unquoted_arch))
            if drift_hit is not None:
                add(
                    "qa_voice_archetype_drift_warning",
                    (
                        f"Voice archetype {sp_rule.voice_archetype!r} drifted to casual slang "
                        f"{drift_hit.group(0)!r}"
                    ),
                    severity="warning",
                )

    # 7. Forbidden formats: structural glued escape clitics (high) vs spelling lints (medium).
    if _want("qa_glued_escape_clitic"):
        for rule_name, pat in raw_formats:
            if rule_name == "glued_escape_clitic":
                glued_hit = _find_glued_escape_clitic(dst_tokens)
                if glued_hit is None:
                    str_match = _STR_GLUED_CLITIC_RE.search(translated_text)
                    if str_match is not None:
                        glued_hit = str_match.group(0)
                if glued_hit is not None:
                    add(
                        "qa_glued_escape_clitic",
                        f"Forbidden raw format {rule_name!r}: {glued_hit!r}",
                    )
                continue
            hit = pat.search(translated_text)
            if hit is not None:
                add(
                    "qa_glued_escape_clitic",
                    f"Forbidden raw format {rule_name!r}: {hit.group(0)!r}",
                )
    if _want("qa_forbidden_format"):
        for rule_name, pat in plain_formats:
            if rule_name == "hyphen_suffixed_loanword":
                for hit in pat.finditer(dst_masked):
                    matched = hit.group(0)
                    if _is_whitelisted_deity_nya(matched, has_deity_context=has_deity_ctx):
                        continue
                    add("qa_forbidden_format", f"Forbidden format {rule_name!r}: {matched!r}")
                    break
                continue
            if rule_name == "digit_2_reduplication":
                src_digit2_terms = {
                    m.group(0).lower()
                    for m in pat.finditer(plain_src.translate(_FULLWIDTH_NUM_TRANS))
                }
                for hit in pat.finditer(dst_masked):
                    matched = hit.group(0)
                    lowered = matched.lower()
                    if lowered in _DIGIT_2_EXEMPT_TERMS or lowered in src_digit2_terms:
                        continue
                    add("qa_forbidden_format", f"Forbidden format {rule_name!r}: {matched!r}")
                    break
                continue
            hit = pat.search(dst_masked)
            if hit is not None:
                add("qa_forbidden_format", f"Forbidden format {rule_name!r}: {hit.group(0)!r}")

    # 8. Strict ending punctuation parity.
    if _want("qa_end_punctuation_mismatch"):
        norm_jp = source_lang == "ja"
        src_punct = _extract_end_punctuation_from_tokens(src_tokens, normalize_jp=norm_jp)
        dst_punct = _extract_end_punctuation_from_tokens(dst_tokens, normalize_jp=norm_jp)
        if not _is_compatible_end_punctuation(
            src_punct,
            dst_punct,
            source_lang=source_lang,
            source_text=plain_src,
        ):
            add(
                "qa_end_punctuation_mismatch",
                f"Ending punctuation mismatch: source {src_punct!r} vs target {dst_punct!r}",
            )

    # 9. Unicode emoji & ASCII emoticon parity.
    if _want("qa_emoji_parity"):
        src_emojis = _extract_emoji_tokens(plain_src)
        dst_emojis = _extract_emoji_tokens(plain_dst)
        if src_emojis != dst_emojis:
            add(
                "qa_emoji_parity",
                f"Emoji parity mismatch: source {dict(src_emojis)} vs target {dict(dst_emojis)}",
            )

    # 10. MPP_ChoiceEX choice condition leaks and leaked placeholder/angle tags.
    if only_codes is None:
        issues.extend(early_issues)
    else:
        issues.extend(ei for ei in early_issues if ei.code in only_codes)

    # 11. Glued protected entity or broken CamelCase merge.
    if _want("qa_glued_entity"):
        glued_extra: Sequence[str] = (
            ((extra_sp,) if extra_sp else ()) if _qa_context is not None else protected_phrases
        )
        glued_hits = _find_glued_entities(plain_src, plain_dst, glued_extra, _qa_context)
        if glued_hits:
            joined = ", ".join(glued_hits)
            add("qa_glued_entity", f"Glued entity or broken CamelCase merge: {joined}")

    # 12. Lowercase aku/kamu after sentence boundary or speaker prefix.
    if _want("qa_lowercase_pronoun_boundary"):
        pronoun_hits = _find_lowercase_pronoun_boundary(plain_dst)
        if pronoun_hits:
            joined = ", ".join(pronoun_hits)
            add(
                "qa_lowercase_pronoun_boundary",
                f"Lowercase pronoun after sentence/speaker boundary: {joined}",
            )

    need_script_eval = (
        _want("qa_script_leak") or _want("qa_cjk_punct_residual")
    ) and not is_skipped_ja_scroll_credit
    if need_script_eval:
        if source_lang in ("ja", "zh"):
            raw_sp = (
                unit.speaker.strip()
                if (unit.speaker and unit.speaker != "NARRATOR" and unit.speaker.strip())
                else None
            )
            translated_cf = (
                _qa_context.translated_actor_terms_cf
                if _qa_context is not None
                else (
                    _collect_translated_glossary_terms_cf(style_profile)
                    if source_lang == "ja"
                    else frozenset()
                )
            )
            raw_sp_cf = (
                (
                    unicodedata.normalize("NFKC", raw_sp).casefold()
                    if source_lang == "ja"
                    else raw_sp.casefold()
                )
                if raw_sp is not None
                else None
            )
            sl_extra_sp = None if (raw_sp is None or raw_sp_cf in translated_cf) else raw_sp
            if sl_extra_sp:
                if _qa_context is not None:
                    sl_extra_pats = (
                        extra_pats
                        if (extra_sp == sl_extra_sp and extra_pats)
                        else _qa_context.speaker_patterns(sl_extra_sp)
                    )
                else:
                    compile_sp = (
                        unicodedata.normalize("NFKC", sl_extra_sp)
                        if source_lang == "ja"
                        else sl_extra_sp
                    )
                    sl_extra_pats = _compile_phrase_patterns(compile_sp, source_lang=source_lang)
            else:
                sl_extra_pats = ()
            if _qa_context is not None and _qa_context._script_leak_ordered_phrases is not None:
                dst_sl_masked = _qa_context.script_leak_phrase_index.mask(
                    plain_dst,
                    extra_phrase=sl_extra_sp,
                    extra_patterns=sl_extra_pats,
                )
            else:
                sl_fallback_terms = [t.strip() for t in protected_terms if t.strip()]
                if style_profile is not None:
                    sl_fallback_terms.extend(
                        term.strip()
                        for term, entry in style_profile.glossary.items()
                        if (
                            entry.mode == "keep"
                            and entry.category.strip().casefold() == "custom"
                            and is_active_keep_glossary_term(entry, source_lang)
                            and term.strip()
                        )
                    )
                dst_sl_masked = _ProtectedPhraseIndex(
                    tuple(sorted(set(sl_fallback_terms), key=len, reverse=True)),
                    source_lang=source_lang,
                ).mask(
                    plain_dst,
                    extra_phrase=sl_extra_sp,
                    extra_patterns=sl_extra_pats,
                )
            dst_script_eval = _mask_kaomoji(dst_sl_masked)
        else:
            dst_script_eval = plain_dst_eval
        if _want("qa_script_leak"):
            script_leak_detail = _detect_script_leak(
                plain_src_eval,
                dst_script_eval,
                source_lang=source_lang,
            )
            if script_leak_detail is not None:
                add("qa_script_leak", script_leak_detail)
        if _want("qa_cjk_punct_residual") and source_lang in ("ja", "zh"):
            cjk_punct_hits = CJK_PUNCT_RE.findall(dst_script_eval)
            if cjk_punct_hits:
                sample_punct = "".join(list(dict.fromkeys(cjk_punct_hits))[:6])
                add(
                    "qa_cjk_punct_residual",
                    f"Residual CJK/fullwidth punctuation detected: {sample_punct!r}",
                )

    if (
        _want("qa_csv_formula_prefix")
        and unit.unit_id.startswith("ext_csv:")
        and has_csv_formula_prefix(translated_text)
    ):
        src_lead = unit.source_text.lstrip(" \t\r\n")
        dst_lead = translated_text.lstrip(" \t\r\n")
        if not (src_lead and dst_lead and src_lead[0] == dst_lead[0] and src_lead[0] in ("+", "-")):
            add(
                "qa_csv_formula_prefix",
                f"CSV cell starts with spreadsheet formula trigger: {dst_lead[:12]!r}",
            )

    if _want("qa_polarity_inversion") and source_lang == "ja":
        polarity_detail = _detect_polarity_inversion(plain_src, plain_dst)
        if polarity_detail is not None:
            add("qa_polarity_inversion", polarity_detail)

    if _want("qa_pronoun_mix"):
        pm_register = _resolve_qa_register(
            unit.speaker,
            register,
            bucket=unit.bucket,
            style_profile=style_profile,
        )
        pronoun_mix_detail = _detect_pronoun_mix(dst_check_eval, register=pm_register)
        if pronoun_mix_detail is not None:
            add("qa_pronoun_mix", pronoun_mix_detail)

    if _want("qa_midword_truncation"):
        trunc_detail = _detect_midword_truncation(src_tokens, dst_tokens)
        if trunc_detail is not None:
            add("qa_midword_truncation", trunc_detail)

    return issues


_JA_VICTORY_SRC_RE = re.compile(r"(?:勝利|優勝)")
_JA_VICTORY_NEGATED_RE = re.compile(
    r"(?:勝利|優勝)(?:できな(?:い|かった|く|けれ|ず)|しな(?:い|かった)|しません(?:でした)?"
    r"|せず|ならず|を(?:逃|失|譲|奪われ|阻まれ|許し|献上|諦め)"
    r"|(?:は|なんて|など)?(?:無理|不可能|遠い|程遠い|届かな))|勝てな(?:い|かった)"
)
_JA_ENEMY_VICTORY_RE = re.compile(
    r"(?:敵|相手|魔王|ボス|奴|ヤツ|あいつ|彼ら|君|きみ|お前|おまえ|あんた|あなた)[のが](?:勝利|優勝)"
)
_JA_DEFEAT_OR_NON_OUTCOME_RE = re.compile(
    r"(?:敗北|敗退|敗れ|負け|倒され|やられ"
    r"|勝利(?:条件|報酬|ポーズ|BGM|画面|演出|数)"
    r"|優勝(?:賞品|候補|決定戦|回数|賞金))"
)
_ID_DEFEAT_WORD_RE = re.compile(r"\b(?:dikalahkan|kekalahan|kalah)\b", re.IGNORECASE)
_ID_NEGATED_DEFEAT_RE = re.compile(
    r"\b(?:tidak|tak|gak|nggak|bukan|belum|tanpa|jangan)\s+"
    r"(?:(?:pernah|sampai|akan|bisa)\s+)?(?:kalah|dikalahkan|terkalahkan|kekalahan)\b",
    re.IGNORECASE,
)
_ID_VICTORY_WORD_RE = re.compile(
    r"\b(?:menang|memenangkan|dimenangkan|pemenang|kemenangan|juara|menjuarai|berjaya|kejayaan|tak\s+terkalahkan)\b",
    re.IGNORECASE,
)


def _detect_polarity_inversion(plain_src: str, plain_dst: str) -> str | None:
    """Detect JA victory source translated as ID defeat without negation or victory terms."""
    if not plain_src or not plain_dst or _JA_VICTORY_SRC_RE.search(plain_src) is None:
        return None
    if (
        _JA_VICTORY_NEGATED_RE.search(plain_src) is not None
        or _JA_ENEMY_VICTORY_RE.search(plain_src) is not None
        or _JA_DEFEAT_OR_NON_OUTCOME_RE.search(plain_src) is not None
    ):
        return None
    if (
        _ID_VICTORY_WORD_RE.search(plain_dst) is not None
        or _ID_NEGATED_DEFEAT_RE.search(plain_dst) is not None
    ):
        return None
    hit = _ID_DEFEAT_WORD_RE.search(plain_dst)
    if hit is None:
        return None
    return (
        f"Victory/defeat polarity inverted: source states victory but translation uses "
        f"{hit.group(0)!r}"
    )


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


def _is_single_three_consonant_run(word: str) -> bool:
    if _REPEATED_CONSONANT_RE.search(word) is not None:
        return False
    runs = list(_CONSONANT_RUN_RE.finditer(word))
    return len(runs) == 1 and len(runs[0].group(0)) == 3


_ID_DIGRAPH_MAP: tuple[tuple[str, str], ...] = (
    ("ng", "\ue000"),
    ("ny", "\ue001"),
    ("sy", "\ue002"),
    ("kh", "\ue003"),
)


def _fold_indonesian_digraphs(word: str) -> str:
    """Fold Indonesian digraphs (ng, ny, sy, kh) into single sentinel units."""
    out = word.lower()
    for dg, sentinel in _ID_DIGRAPH_MAP:
        out = out.replace(dg, sentinel)
    return out


def _digraph_edit_distance(a: str, b: str) -> int:
    """Compute optimal string alignment distance on digraph-folded Indonesian words."""
    fa = _fold_indonesian_digraphs(a)
    fb = _fold_indonesian_digraphs(b)
    if fa == fb:
        return 0
    la, lb = len(fa), len(fb)
    if abs(la - lb) > 2:
        return abs(la - lb)
    d = [[0] * (lb + 1) for _ in range(la + 1)]
    for i in range(la + 1):
        d[i][0] = i
    for j in range(lb + 1):
        d[0][j] = j
    for i in range(1, la + 1):
        ca = fa[i - 1]
        for j in range(1, lb + 1):
            cb = fb[j - 1]
            cost = 0 if ca == cb else 1
            best = min(d[i - 1][j] + 1, d[i][j - 1] + 1, d[i - 1][j - 1] + cost)
            if i > 1 and j > 1 and ca == fb[j - 2] and fa[i - 2] == cb:
                best = min(best, d[i - 2][j - 2] + cost)
            d[i][j] = best
    return d[la][lb]


def audit_hapax_legomena(
    units: Sequence[TextUnit],
    translations: Mapping[str, str],
    *,
    style_profile: GameStyleProfile | None = None,
    protected_terms: Sequence[str] = (),
    _precomputed_plain_dst: Mapping[str, str] | None = None,
    source_lang: str = "en",
    custom_tags: Sequence[str] = (),
) -> list[QAIssue]:
    """Flag hapax 3+ consonant anomalies and digraph-aware edit-distance-1 typos."""
    global_protected_words: set[str] = set(_LOANWORDS) | set(
        _effective_slang_allowlist(style_profile)
    )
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
    unique_pair_counts: Counter[str] = Counter()
    pair_groups: dict[
        tuple[str, str],
        tuple[list[str], frozenset[str], frozenset[str], list[tuple[str, frozenset[str]]]],
    ] = {}

    for unit in units:
        if unit.protected_logic or unit.unsupported or unit.unit_id not in translations:
            continue
        translated_text = translations[unit.unit_id]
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

        pair_key = (unit.source_text, translated_text)
        existing_group = pair_groups.get(pair_key)
        if existing_group is not None:
            corpus_counts.update(existing_group[0])
            existing_group[3].append((unit.unit_id, speaker_protected))
            continue

        if _precomputed_plain_dst is not None and unit.unit_id in _precomputed_plain_dst:
            plain_dst = _precomputed_plain_dst[unit.unit_id]
        else:
            plain_dst = strip_escapes_to_plain(translated_text, custom_tags=custom_tags)
        if not plain_dst:
            continue
        masked_dst = _mask_kaomoji(plain_dst)
        tokens: list[str] = []
        non_initial_titles: set[str] = set()
        for match in _PLAIN_WORD_ALPHA_RE.finditer(masked_dst):
            raw_tok = match.group(0)
            norm_tok = _normalize_hapax_token(raw_tok)
            tokens.append(norm_tok)
            if len(raw_tok) >= 2 and raw_tok[0].isupper() and raw_tok[1:].islower():
                # Exempt mid-sentence proper nouns (EN & JA) from hapax false positives.
                prefix = masked_dst[: match.start()].rstrip(_SENTENCE_LEADING_OPENER_STRIP)
                if prefix and prefix[-1] not in ".!?…\n\r":
                    non_initial_titles.add(norm_tok)
        if not tokens:
            continue
        src_words_set: set[str] = set()
        for tok in _PLAIN_WORD_ALPHA_RE.findall(strip_escapes_to_plain(unit.source_text)):
            low = tok.lower()
            src_words_set.add(low)
            if len(low) > 3 and low.endswith("s") and not low.endswith("ss"):
                src_words_set.add(low[:-1])
        src_words_lower = frozenset(src_words_set)
        corpus_counts.update(tokens)
        unique_pair_counts.update(tokens)
        pair_groups[pair_key] = (
            tokens,
            src_words_lower,
            frozenset(non_initial_titles),
            [(unit.unit_id, speaker_protected)],
        )

    # Pre-index frequent corpus words (count >= 3, len >= 5) for digraph-aware typo warnings.
    freq_by_len: dict[int, list[str]] = {}
    for w, cnt in corpus_counts.items():
        if cnt >= 3 and len(w) >= 5:
            freq_by_len.setdefault(len(_fold_indonesian_digraphs(w)), []).append(w)

    issues: list[QAIssue] = []
    seen_per_unit: set[tuple[str, str]] = set()
    for tokens, src_words_lower, non_initial_titles, members in pair_groups.values():
        for word in tokens:
            if unique_pair_counts[word] != 1:
                continue
            if _is_protected_hapax_word(word, global_protected_frozen) or (
                bool(src_words_lower) and _is_protected_hapax_word(word, src_words_lower)
            ):
                continue
            if _is_nonverbal_interjection(word) or is_expressive_vocalization(word):
                continue
            bad_run = _find_unwhitelisted_consonant_run(word)
            skip_cons_anomaly = (
                source_lang == "ja"
                and word in non_initial_titles
                and _is_single_three_consonant_run(word)
            )
            if bad_run is not None and not skip_cons_anomaly:
                for unit_id, speaker_protected in members:
                    if bool(speaker_protected) and _is_protected_hapax_word(
                        word, speaker_protected
                    ):
                        continue
                    if (unit_id, word) in seen_per_unit:
                        continue
                    seen_per_unit.add((unit_id, word))
                    issues.append(
                        QAIssue(
                            unit_id=unit_id,
                            code="qa_hapax_consonant_anomaly",
                            detail=(
                                f"Hapax word {word!r} has unusual consonant cluster {bad_run!r}"
                            ),
                        )
                    )
                continue
            if corpus_counts[word] != 1:
                continue
            if len(word) >= 5 and word not in non_initial_titles and freq_by_len:
                folded_len = len(_fold_indonesian_digraphs(word))
                near_hit: str | None = None
                for cand_len in (folded_len - 1, folded_len, folded_len + 1):
                    for cand in freq_by_len.get(cand_len, ()):
                        if cand[0] != word[0]:
                            continue
                        if _digraph_edit_distance(word, cand) == 1:
                            near_hit = cand
                            break
                    if near_hit is not None:
                        break
                if near_hit is not None:
                    for unit_id, speaker_protected in members:
                        if bool(speaker_protected) and _is_protected_hapax_word(
                            word, speaker_protected
                        ):
                            continue
                        if (unit_id, word) in seen_per_unit:
                            continue
                        seen_per_unit.add((unit_id, word))
                        issues.append(
                            QAIssue(
                                unit_id=unit_id,
                                code="qa_hapax_typo_warning",
                                detail=f"Possible typo {word!r} (similar to {near_hit!r})",
                                severity="warning",
                            )
                        )
    return issues


def run_qa(
    parsed: ParsedProject,
    translations: Mapping[str, str],
    *,
    style_profile: GameStyleProfile | None = None,
    force_no_lingua: bool = False,
    register: RegisterKind | None = None,
    extra_forbidden_words: Sequence[str | Mapping[str, Any]] = (),
    source_lang: str = "en",
    custom_tags: Sequence[str] | None = None,
) -> QAReport:
    """Evaluate all translated eligible units and summarize unit/global QA flags."""
    eff_custom_tags: Sequence[str] = (
        parsed.profile.plugins.custom_text_macros if custom_tags is None else tuple(custom_tags)
    )
    enable_mz_slug = getattr(parsed.profile, "engine", "mv") != "mv"
    if source_lang == "auto":
        source_lang, _ = detect_project_source_lang(
            u.source_text for u in parsed.units if not u.protected_logic and not u.unsupported
        )
    unit_flags: dict[str, tuple[QAFlagCode, ...]] = {}
    all_issues: list[QAIssue] = []
    flag_counts: dict[str, int] = {}
    checked = 0
    protected_db = tuple(parsed.profile.database.protected_terms)
    terms_by_table = parsed.profile.database.terms_by_table
    script_leak_exempt = build_script_leak_exempt_terms(terms_by_table, style_profile, source_lang)
    qa_context = _QAContext(
        protected_db,
        style_profile,
        source_lang=source_lang,
        script_leak_exempt_terms=script_leak_exempt,
    )
    eligible_units: list[TextUnit] = []
    plain_dst_cache: dict[str, str] = {}
    qa_unit_cache: dict[
        tuple[str, str, RegisterKind | None, str, str],
        tuple[list[QAIssue], str],
    ] = {}
    unit_group_keys: dict[str, tuple[str, str, RegisterKind | None, str, str]] = {}
    group_codes: dict[tuple[str, str, RegisterKind | None, str, str], set[QAFlagCode]] = {}

    for unit in parsed.units:
        if unit.protected_logic or unit.unsupported or unit.unit_id not in translations:
            continue
        checked += 1
        eligible_units.append(unit)
        translated_text = translations[unit.unit_id]
        cache_key = (unit.bucket, unit.speaker, register, unit.source_text, translated_text)
        unit_group_keys[unit.unit_id] = cache_key
        cached = qa_unit_cache.get(cache_key)
        if cached is not None:
            cached_issues, cached_plain_dst = cached
            unit_issues = [
                iss.model_copy(update={"unit_id": unit.unit_id}) for iss in cached_issues
            ]
            if cached_plain_dst:
                plain_dst_cache[unit.unit_id] = cached_plain_dst
        else:
            unit_issues = check_unit_qa(
                unit,
                translated_text,
                style_profile=style_profile,
                protected_terms=protected_db,
                force_no_lingua=force_no_lingua,
                register=register,
                _qa_context=qa_context,
                _plain_dst_out=plain_dst_cache,
                extra_forbidden_words=extra_forbidden_words,
                source_lang=source_lang,
                custom_tags=eff_custom_tags,
                enable_mz_slug_macros=enable_mz_slug,
            )
            qa_unit_cache[cache_key] = (
                list(unit_issues),
                plain_dst_cache.get(unit.unit_id, ""),
            )
        if unit_issues:
            codes = tuple(dict.fromkeys(issue.code for issue in unit_issues))
            unit_flags[unit.unit_id] = codes
            all_issues.extend(unit_issues)
            group_codes.setdefault(cache_key, set()).update(codes)
            for code in codes:
                flag_counts[code] = flag_counts.get(code, 0) + 1

    hapax_issues = audit_hapax_legomena(
        eligible_units,
        translations,
        style_profile=style_profile,
        protected_terms=protected_db,
        _precomputed_plain_dst=plain_dst_cache,
        source_lang=source_lang,
        custom_tags=eff_custom_tags,
    )
    for issue in hapax_issues:
        all_issues.append(issue)
        existing = unit_flags.get(issue.unit_id, ())
        if issue.code not in existing:
            unit_flags[issue.unit_id] = (*existing, issue.code)
            flag_counts[issue.code] = flag_counts.get(issue.code, 0) + 1
        grp_key = unit_group_keys.get(issue.unit_id)
        if grp_key is not None:
            group_codes.setdefault(grp_key, set()).add(issue.code)

    unique_flag_counts: dict[str, int] = {}
    for codes_set in group_codes.values():
        for code in codes_set:
            unique_flag_counts[code] = unique_flag_counts.get(code, 0) + 1

    return QAReport(
        unit_flags=unit_flags,
        issues=tuple(all_issues),
        total_checked=checked,
        total_flagged=len(unit_flags),
        flag_counts=flag_counts,
        unique_flag_counts=unique_flag_counts,
    )
