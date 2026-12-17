"""Deterministic non-LLM EN->ID linguistic QA checks on translated MV units."""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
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
    TextUnit,
    UnitBucket,
)
from lokarpg.core.shield import (
    is_common_english_term,
    is_expressive_vocalization,
    match_choice_directive_at,
    strip_asterisk_sfx,
    strip_inline_speaker_for_check,
    tokenize_mv_escapes,
)
from lokarpg.core.validator import find_tag_leak_issues
from lokarpg.l10n.en_id.postedit import (
    DEFAULT_AMBIGUOUS_DEITY_NYA_STEMS,
    DEFAULT_DEITY_NYA_WHITELIST,
    KAOMOJI_BARE_RE,
    KAOMOJI_BRACKET_RE,
    RegisterKind,
    has_deity_context_in_text,
    is_non_latin_script_char,
)

DEFAULT_FORBIDDEN_WORDS_PATH = EN_ID_DATA_DIR / "forbidden_words_id.yaml"

_ALPHA_RE = re.compile(r"[A-Za-z]")
_ALNUM_RE = re.compile(r"[A-Za-z0-9]")
_QA_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?…])\s+")
_WORD_RE = re.compile(r"[A-Za-z]+(?:-[A-Za-z]+)*")
_POSSESSIVE_S_RE = re.compile(r"['’]s(?![A-Za-z])", re.IGNORECASE)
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
_END_PUNCT_RE = re.compile(r"(?:[.!?]+|(?<!-)-{1,2}|\u2014)$")
_REPEAT_SPAM_RE = re.compile(r"(.{2,30}?)\1{3,}", re.IGNORECASE)
_LAUGH_REPEAT_UNITS: frozenset[str] = frozenset(
    {"ha", "he", "hi", "ho", "hu", "wk", "ah", "eh", "oh", "uh"}
)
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
)
_ADJ_SEKALI_RE = re.compile(
    r"\b(?:" + "|".join(_CASUAL_ADJ_SEKALI_STEMS) + r")\s+sekali\b"
    r"(?!\s+(?:lagi|pakai|jalan|tebas|pukul|serang|tembak|sentuh|klik|coba)\b)",
    re.IGNORECASE,
)
_STIFF_DIALOGUE_FORMAL_WORDS_RE = re.compile(
    r"(?:\b(?:namun|tersebut|yakni|bahwa|hendak|sungguh)\b|(?<!bodo\s)(?<!bodoh\s)\bamat\b)",
    re.IGNORECASE,
)
_NARRATOR_SLANG_RE = re.compile(
    r"\b(?:nggak|nih|tuh|banget|bodo\s+amat)\b",
    re.IGNORECASE,
)
_QUOTED_SPAN_RE = re.compile(r'"[^"\r\n]*"|“[^”\r\n]*”')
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
_PRONOUN_ANDA_RE = re.compile(r"\banda\b", re.IGNORECASE)
_PRONOUN_KAMU_OR_MU_RE = re.compile(r"\b(?:kamu|[a-z]{3,}mu)\b", re.IGNORECASE)
_MU_NON_CLITIC_ENDINGS: tuple[str, ...] = (
    "ilmu",
    "tamu",
    "jamu",
    "temu",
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
    if 0x3040 <= cp <= 0x309F:
        return "Hiragana" if unicodedata.category(ch).startswith("L") else None
    if 0x30A0 <= cp <= 0x30FF or 0x31F0 <= cp <= 0x31FF or 0xFF65 <= cp <= 0xFF9F:
        return "Katakana" if unicodedata.category(ch).startswith("L") else None
    if 0x4E00 <= cp <= 0x9FFF or 0x3400 <= cp <= 0x4DBF or 0xF900 <= cp <= 0xFAFF:
        return "Han"
    if 0x20000 <= cp <= 0x2A6DF:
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


def _detect_script_leak(plain_src_eval: str, plain_dst_eval: str) -> str | None:
    """Detect non-Latin script leaks and UTS #39 mixed-script words absent from source."""
    if not plain_dst_eval or plain_dst_eval.isascii():
        return None
    src_foreign_chars = {ch for ch in plain_src_eval if _foreign_script_of_char(ch) is not None}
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
            if script is not None and ch not in src_foreign_chars:
                tok_foreign_scripts.add(script)
        if has_latin and tok_foreign_scripts:
            mixed_tokens.append(tok)
            leaked_scripts.extend(sorted(tok_foreign_scripts))

    if mixed_tokens:
        scripts_str = ", ".join(dict.fromkeys(leaked_scripts))
        samples_str = ", ".join(dict.fromkeys(mixed_tokens[:3]))
        return f"Mixed-script token ({scripts_str}) detected: {samples_str}"

    for ch in plain_dst_eval:
        if ord(ch) < 0x0370:
            continue
        script = _foreign_script_of_char(ch)
        if script is not None and ch not in src_foreign_chars:
            leaked_scripts.append(script)
            if len(leaked_samples) < 6:
                leaked_samples.append(ch)
    if leaked_scripts:
        scripts_str = ", ".join(dict.fromkeys(leaked_scripts))
        sample_str = "".join(dict.fromkeys(leaked_samples))
        return f"Unexpected non-Latin script ({scripts_str}) detected: {sample_str!r}"
    return None


def _detect_pronoun_mix(dst_body_clean: str) -> str | None:
    """Detect hard pronoun collisions (aku+Anda or Anda+-mu/kamu) outside quoted speech."""
    if not dst_body_clean:
        return None
    unquoted = _QUOTED_SPAN_RE.sub(" ", dst_body_clean)
    if _PRONOUN_ANDA_RE.search(unquoted) is None:
        return None
    if _PRONOUN_AKU_RE.search(unquoted) is not None:
        return "Hard pronoun collision: 'aku' mixed with 'Anda'"
    for match in _PRONOUN_KAMU_OR_MU_RE.finditer(unquoted):
        word = match.group(0).lower()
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


def _load_formal_speakers() -> frozenset[str]:
    return _load_postedit_qa_meta()[0]


def _resolve_qa_register(
    speaker: str,
    register: RegisterKind | None,
    *,
    style_profile: GameStyleProfile | None = None,
) -> RegisterKind:
    if register in ("santai", "netral", "formal"):
        return register
    speaker_lower = speaker.strip().lower()
    if speaker_lower == "narrator":
        narrator_rule = (
            style_profile.resolve_speaker_rule("NARRATOR") if style_profile is not None else None
        )
        if narrator_rule is not None and narrator_rule.casualness_tier == "tier_1_sopan_santai":
            return "netral"
        return "santai"
    if speaker_lower:
        formal, formal_faces, _, _ = _load_postedit_qa_meta()
        if speaker_lower.startswith("face:"):
            raw_face = speaker_lower[5:]
            base_face = raw_face.rsplit("_", 1)[0]
            if raw_face in formal_faces or base_face in formal_faces:
                return "formal"
        speaker_words = set(re.findall(r"[a-z]+", speaker_lower))
        if speaker_lower in formal or bool(speaker_words & formal):
            return "formal"
    return "santai"


def _extract_end_punctuation_from_tokens(tokens_seq: Sequence[Any]) -> str:
    tokens = list(tokens_seq)
    while tokens:
        last = tokens[-1]
        if last.kind == "TEXT" and not last.raw.strip(" \t\r\n\"'\u201d\u2019\ufeff"):
            tokens.pop()
            continue
        if last.kind in _TRAILING_CONTROL_TOKEN_KINDS:
            tokens.pop()
            continue
        break
    if not tokens or tokens[-1].kind != "TEXT":
        return "bare"
    cleaned = tokens[-1].raw.replace("\ufeff", "").rstrip().replace("\u2026", "...")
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
        stripped_q = cleaned.rstrip("\"'”’ \t")
        if len(stripped_q) < len(cleaned):
            cleaned = stripped_q
            continue
        break
    match = _END_PUNCT_RE.search(cleaned)
    return match.group(0) if match is not None else "bare"


def _extract_end_punctuation(text: str) -> str:
    return _extract_end_punctuation_from_tokens(tokenize_mv_escapes(text))


_DASH_END_PUNCTS: frozenset[str] = frozenset({"\u2014", "\u2013", "--", "-"})


def _is_compatible_end_punctuation(src_punct: str, dst_punct: str) -> bool:
    if src_punct == dst_punct:
        return True
    if src_punct in _DASH_END_PUNCTS and dst_punct in _DASH_END_PUNCTS:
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


def _mask_kaomoji(text: str) -> str:
    if not text:
        return text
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


def _is_whitelisted_deity_nya(matched: str, *, has_deity_context: bool = False) -> bool:
    if not matched.endswith("-Nya"):
        return False
    stem = matched[:-4].lower()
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
        self._ordered_phrases: tuple[str, ...] = tuple(ordered)
        self._phrase_index: _ProtectedPhraseIndex | None = None
        self._glued_entity_index: _GluedEntityIndex | None = None
        self._speaker_patterns: dict[str, tuple[re.Pattern[str], ...]] = {}
        self._speaker_glued_indices: dict[str, _GluedEntityIndex] = {}
        self._keep_terms: dict[str, str] = {}
        self._keep_buckets: dict[str, tuple[UnitBucket, ...]] = {}
        self._keep_by_word: dict[str, list[str]] = {}
        self._keep_fallback: list[str] = []
        self._keep_dst_cache: dict[str, re.Pattern[str] | None] = {}
        self._keep_rule_cache: dict[str, _GlossaryKeepRule | None] = {}
        self._tr_targets: dict[str, str] = {}
        self._tr_buckets: dict[str, tuple[UnitBucket, ...]] = {}
        self._tr_polysemous: set[str] = set()
        self._tr_by_word: dict[str, list[str]] = {}
        self._tr_fallback: list[str] = []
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
                    if entry.category != "Actors" and is_common_english_term(term):
                        continue
                    self._keep_terms[term] = term
                    self._keep_buckets[term] = entry.buckets
                    if anchor is not None:
                        self._keep_by_word.setdefault(anchor, []).append(term)
                    else:
                        self._keep_fallback.append(term)
                else:
                    self._tr_targets[term] = entry.target
                    self._tr_buckets[term] = entry.buckets
                    if _is_polysemous_stat_entry(term, entry):
                        self._tr_polysemous.add(term)
                    if anchor is not None:
                        self._tr_by_word.setdefault(anchor, []).append(term)
                    else:
                        self._tr_fallback.append(term)

    @property
    def phrase_index(self) -> _ProtectedPhraseIndex:
        if self._phrase_index is None:
            self._phrase_index = _ProtectedPhraseIndex(self._ordered_phrases)
        return self._phrase_index

    @property
    def glued_entity_index(self) -> _GluedEntityIndex:
        if self._glued_entity_index is None:
            self._glued_entity_index = _GluedEntityIndex(self._ordered_phrases)
        return self._glued_entity_index

    def _compile_keep_dst(self, term: str) -> re.Pattern[str] | None:
        if term in self._keep_dst_cache:
            return self._keep_dst_cache[term]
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
        self._keep_dst_cache[term] = dst_re
        return dst_re

    def _compile_keep_rule(self, term: str) -> _GlossaryKeepRule | None:
        if term in self._keep_rule_cache:
            return self._keep_rule_cache[term]
        src_ci = _compile_word_boundary_re(term, ignore_case=True)
        src_cs = _compile_word_boundary_re(term, ignore_case=False)
        if src_ci is None or src_cs is None:
            self._keep_rule_cache[term] = None
            return None
        upper_term = term.upper()
        src_upper = (
            _compile_word_boundary_re(upper_term, ignore_case=False) if upper_term != term else None
        )
        dst_re = self._compile_keep_dst(term)
        rule = _GlossaryKeepRule(
            term=term,
            always_ci=(term == term.lower()),
            src_ci_re=src_ci,
            src_cs_re=src_cs,
            src_upper_re=src_upper,
            dst_re=dst_re,
        )
        self._keep_rule_cache[term] = rule
        return rule

    def _compile_translate_dst_main(self, term: str) -> re.Pattern[str] | None:
        if term in self._tr_dst_main_cache:
            return self._tr_dst_main_cache[term]
        cleaned_tgt = self._tr_targets[term].strip()
        dst_main: re.Pattern[str] | None = None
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
        self._tr_dst_main_cache[term] = dst_main
        return dst_main

    def _compile_translate_rule(self, term: str) -> _GlossaryTranslateRule | None:
        if term in self._tr_rule_cache:
            return self._tr_rule_cache[term]
        src_ci = _compile_word_boundary_re(term, ignore_case=True)
        if src_ci is None:
            self._tr_rule_cache[term] = None
            return None
        target = self._tr_targets[term]
        cleaned_tgt = target.strip()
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
            for word in set(_WORD_TOKEN_RE.findall(text_lower)):
                bucket = self._keep_by_word.get(word)
                if bucket is not None:
                    for term in bucket:
                        if term not in seen:
                            seen.add(term)
                            terms.append(term)
        if self._keep_fallback:
            terms.extend(self._keep_fallback)
        return [term for term in terms if not term.isascii() or term.lower() in text_lower]

    def candidate_translate_terms(self, text: str) -> list[str]:
        if not self._tr_targets or not text:
            return []
        text_lower = text.lower()
        terms: list[str] = []
        if self._tr_by_word:
            seen: set[str] = set()
            for word in set(_WORD_TOKEN_RE.findall(text_lower)):
                bucket = self._tr_by_word.get(word)
                if bucket is not None:
                    for term in bucket:
                        if term not in seen:
                            seen.add(term)
                            terms.append(term)
        if self._tr_fallback:
            terms.extend(self._tr_fallback)
        return [term for term in terms if not term.isascii() or term.lower() in text_lower]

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
) -> bool:
    """Return True when a 1-word common English term appears in stat/mechanic context."""
    if len(_WORD_RE.findall(src_body)) <= 2:
        return True
    stat_re = _compile_stat_context_re(term)
    if stat_re is not None and stat_re.search(src_body) is not None:
        return True
    ci_re = src_ci_re or _compile_word_boundary_re(term, ignore_case=True)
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
    "--",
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
) -> list[QAIssue]:
    """Run deterministic EN->ID QA checks on one unit and return any issues."""

    def _want(code: str) -> bool:
        return only_codes is None or code in only_codes

    source_text_eval = (
        unit.source_text.replace("\ufeff", "") if "\ufeff" in unit.source_text else unit.source_text
    )
    src_tokens = tokenize_mv_escapes(source_text_eval)
    dst_tokens = tokenize_mv_escapes(translated_text)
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

    if not plain_src or not _ALPHA_RE.search(_mask_kaomoji(plain_src)):
        return early_issues

    src_sp_prefix, src_body_raw = (
        strip_inline_speaker_for_check(plain_src) if unit.bucket == "DIALOGUE" else ("", plain_src)
    )
    src_body = src_body_raw.strip() if src_sp_prefix else plain_src
    if src_sp_prefix and (not src_body or not _ALPHA_RE.search(_mask_kaomoji(src_body))):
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
    if not plain_dst or not _ALNUM_RE.search(dst_body_clean):
        add("qa_empty_translation", "Translated plain text is empty")
        issues.extend(early_issues)
        return issues

    protected_phrases: tuple[str, ...] = ()
    extra_sp: str | None = None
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
    need_dst_mask = only_codes is None or bool(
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
            protected_phrases = _collect_protected_phrases(unit, protected_terms, style_profile)
            if need_src_mask:
                src_masked = _mask_protected_phrases(plain_src, protected_phrases)
                src_check_masked = (
                    _mask_protected_phrases(src_body, protected_phrases)
                    if src_sp_prefix
                    else src_masked
                )
            if need_dst_mask:
                dst_masked = _mask_protected_phrases(plain_dst, protected_phrases)
                dst_check_masked = (
                    _mask_protected_phrases(dst_body, protected_phrases)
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
        dst_check_eval_titles = _mask_embedded_en_titles(
            dst_tokens,
            plain_src,
            dst_check_eval,
            force_no_lingua=force_no_lingua,
        )
        src_no_sfx, _ = strip_asterisk_sfx(src_check_eval)
        src_words = _strip_loanwords(_WORD_RE.findall(_POSSESSIVE_S_RE.sub("", src_no_sfx)))
        dst_masked_words = _WORD_RE.findall(_POSSESSIVE_S_RE.sub("", dst_check_eval_titles))
        dst_words = _strip_loanwords(dst_masked_words)
    else:
        dst_check_eval_titles = dst_check_eval
        src_words = []
        dst_masked_words = []
        dst_words = []

    if want_lang and not is_nonverbal and len(src_words) >= 3:
        src_norm = _NON_ALNUM_RE.sub(" ", src_body_eval.lower()).strip()
        dst_norm = _NON_ALNUM_RE.sub(" ", dst_body_clean.lower()).strip()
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

    # 2. Abnormal EN->ID length ratio bounds.
    if _want("qa_length_ratio") and not is_nonverbal and src_body_eval:
        ratio = len(dst_body_clean) / len(src_body_eval)
        if len(src_body_eval) >= 25:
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
        rem_src_nums, rem_dst_nums = _reconcile_spelled_numbers(
            plain_src,
            rem_src_nums,
            rem_dst_nums,
        )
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

    if _want("qa_punctuation_drift") and (
        (_MULTI_Q_RE.search(plain_src_eval) and not _MULTI_Q_RE.search(plain_dst_eval))
        or (_BANG_RE.search(plain_src_eval) and not _BANG_RE.search(plain_dst_eval))
        or (_ELLIPSIS_RE.search(plain_src_eval) and not _ELLIPSIS_RE.search(plain_dst_eval))
    ):
        add("qa_punctuation_drift", "Lost emotional punctuation (!, ??, or ...)")

    # 4. Indonesian affix-aware glossary compliance (body-only so locked Speaker: prefixes pass).
    if not _want("qa_glossary_mismatch"):
        pass
    elif _qa_context is not None:
        src_is_upper = src_body.isupper()
        for keep_term in _qa_context.candidate_keep_terms(src_body):
            keep_buckets = _qa_context._keep_buckets.get(keep_term, ())
            if keep_buckets and unit.bucket not in keep_buckets:
                continue
            dst_re = _qa_context._compile_keep_dst(keep_term)
            if dst_re is None or dst_re.search(dst_body) is not None:
                continue
            keep_rule = _qa_context._compile_keep_rule(keep_term)
            if keep_rule is None:
                continue
            if src_is_upper or keep_rule.always_ci:
                in_src = keep_rule.src_ci_re.search(src_body) is not None
            else:
                in_src = keep_rule.src_cs_re.search(src_body) is not None or (
                    keep_rule.src_upper_re is not None
                    and keep_rule.src_upper_re.search(src_body) is not None
                )
            if in_src:
                add(
                    "qa_glossary_mismatch",
                    f"Keep-term {keep_rule.term!r} missing from translation",
                )
        tr_candidates = _qa_context.candidate_translate_terms(src_body)
        if tr_candidates:
            lazy_src_masked: str | None = src_check_masked if need_src_mask else None
            for tr_term in tr_candidates:
                tr_buckets = _qa_context._tr_buckets.get(tr_term, ())
                if tr_buckets and unit.bucket not in tr_buckets:
                    continue
                dst_main = _qa_context._compile_translate_dst_main(tr_term)
                if dst_main is None or dst_main.search(dst_body) is not None:
                    continue
                tr_rule = _qa_context._compile_translate_rule(tr_term)
                if tr_rule is None:
                    continue
                if tr_rule.dst_nasal_re is not None and tr_rule.dst_nasal_re.search(dst_body):
                    continue
                if (
                    tr_term in _qa_context._tr_polysemous
                    and unit.bucket in ("DIALOGUE", "CHOICE", "SCROLL")
                    and not _is_stat_mechanic_context(
                        tr_term,
                        src_body,
                        src_tokens,
                        tr_rule.src_ci_re,
                    )
                ):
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
                        src_body,
                        extra_phrase=extra_sp_lazy,
                        extra_patterns=extra_pats_lazy,
                    )
                if tr_rule.src_ci_re.search(lazy_src_masked) is not None:
                    add(
                        "qa_glossary_mismatch",
                        f"Glossary target {tr_rule.target!r} for {tr_rule.term!r} not found",
                    )
    elif style_profile is not None:
        for term, entry in style_profile.glossary.items():
            if entry.buckets and unit.bucket not in entry.buckets:
                continue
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
                cleaned_term = term.strip()
                if (
                    _is_polysemous_stat_entry(term, entry)
                    and unit.bucket in ("DIALOGUE", "CHOICE", "SCROLL")
                    and not _is_stat_mechanic_context(cleaned_term, src_body, src_tokens)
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

    # 6. Zero-tolerance forbidden words / calques (run on protected-term-masked plain text).
    need_forbidden_rules = _want("qa_forbidden_word") or _want("qa_forbidden_format")
    if need_forbidden_rules:
        word_patterns, plain_formats, raw_formats = _load_forbidden_rules(
            str(DEFAULT_FORBIDDEN_WORDS_PATH)
        )
        if extra_forbidden_words:
            extra_entries = _compile_pattern_entries(
                list(extra_forbidden_words), require_name=False
            )
            word_patterns = (*word_patterns, *(pat for _, pat in extra_entries))
    else:
        word_patterns, plain_formats, raw_formats = (), (), ()
    if _want("qa_forbidden_word"):
        matched_forbidden: list[str] = []
        for pat in word_patterns:
            hit = pat.search(dst_masked)
            if hit is not None:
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
        narr_hit = _NARRATOR_SLANG_RE.search(unquoted_narr)
        if narr_hit is not None:
            add(
                "qa_narrator_slang_warning",
                f"Casual slang/particle in NARRATOR line: {narr_hit.group(0)!r}",
                severity="warning",
            )

    # 7. Zero-tolerance forbidden formats (raw escapes vs plain masked text).
    if _want("qa_forbidden_format"):
        for rule_name, pat in raw_formats:
            if rule_name == "glued_escape_clitic":
                glued_hit = _find_glued_escape_clitic(dst_tokens)
                if glued_hit is None:
                    str_match = _STR_GLUED_CLITIC_RE.search(translated_text)
                    if str_match is not None:
                        glued_hit = str_match.group(0)
                if glued_hit is not None:
                    add("qa_forbidden_format", f"Forbidden raw format {rule_name!r}: {glued_hit!r}")
                continue
            hit = pat.search(translated_text)
            if hit is not None:
                add("qa_forbidden_format", f"Forbidden raw format {rule_name!r}: {hit.group(0)!r}")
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
                src_digit2_terms = {m.group(0).lower() for m in pat.finditer(plain_src)}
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
        src_punct = _extract_end_punctuation_from_tokens(src_tokens)
        dst_punct = _extract_end_punctuation_from_tokens(dst_tokens)
        if not _is_compatible_end_punctuation(src_punct, dst_punct):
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

    if _want("qa_script_leak"):
        script_leak_detail = _detect_script_leak(plain_src_eval, plain_dst_eval)
        if script_leak_detail is not None:
            add("qa_script_leak", script_leak_detail)

    if _want("qa_pronoun_mix"):
        pronoun_mix_detail = _detect_pronoun_mix(dst_check_eval)
        if pronoun_mix_detail is not None:
            add("qa_pronoun_mix", pronoun_mix_detail)

    if _want("qa_midword_truncation"):
        trunc_detail = _detect_midword_truncation(src_tokens, dst_tokens)
        if trunc_detail is not None:
            add("qa_midword_truncation", trunc_detail)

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
    pair_groups: dict[
        tuple[str, str],
        tuple[list[str], frozenset[str], list[tuple[str, frozenset[str]]]],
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
            existing_group[2].append((unit.unit_id, speaker_protected))
            continue

        if _precomputed_plain_dst is not None and unit.unit_id in _precomputed_plain_dst:
            plain_dst = _precomputed_plain_dst[unit.unit_id]
        else:
            plain_dst = strip_escapes_to_plain(translated_text)
        if not plain_dst:
            continue
        tokens = [
            _normalize_hapax_token(tok)
            for tok in _PLAIN_WORD_ALPHA_RE.findall(_mask_kaomoji(plain_dst))
        ]
        if not tokens:
            continue
        src_words_lower = frozenset(
            tok.lower()
            for tok in _PLAIN_WORD_ALPHA_RE.findall(strip_escapes_to_plain(unit.source_text))
        )
        corpus_counts.update(tokens)
        pair_groups[pair_key] = (tokens, src_words_lower, [(unit.unit_id, speaker_protected)])

    issues: list[QAIssue] = []
    seen_per_unit: set[tuple[str, str]] = set()
    for tokens, src_words_lower, members in pair_groups.values():
        for word in tokens:
            if corpus_counts[word] != 1:
                continue
            if _is_protected_hapax_word(word, global_protected_frozen) or (
                bool(src_words_lower) and _is_protected_hapax_word(word, src_words_lower)
            ):
                continue
            if _is_nonverbal_interjection(word) or is_expressive_vocalization(word):
                continue
            bad_run = _find_unwhitelisted_consonant_run(word)
            if bad_run is None:
                continue
            for unit_id, speaker_protected in members:
                if bool(speaker_protected) and _is_protected_hapax_word(word, speaker_protected):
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
    register: RegisterKind | None = None,
    extra_forbidden_words: Sequence[str | Mapping[str, Any]] = (),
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
