"""Free Google Translate (clients5 POST + gtx fallback) EN->ID backend."""

from __future__ import annotations

import asyncio
import hashlib
import html
import json
import random
import re
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from itertools import pairwise
from pathlib import Path
from typing import Any, Literal, Self
from urllib.parse import urlencode

import httpx

from lokarpg._paths import EN_ID_DATA_DIR
from lokarpg.core.cache import TranslationCache, build_cache_key, hash_source_text
from lokarpg.core.models import (
    BatchTranslationResult,
    CacheEntry,
    EscapeToken,
    GameStyleProfile,
    NormalizationState,
    ShieldedPayload,
    ShieldMode,
    TranslatedItemResult,
    TranslationItem,
    UnitBucket,
    ValidationIssue,
)
from lokarpg.core.qa import _EN_STOPWORDS, _ID_STOPWORDS, _LOANWORDS
from lokarpg.core.shield import (
    STAT_ACRONYMS,
    is_common_english_term,
    is_expressive_vocalization,
    make_dedup_key,
    normalize_for_translation,
    protect_inline_entities,
    restore_normalization,
    shield_text,
    split_text_with_terms,
    tokenize_mv_escapes,
    unshield_text,
)
from lokarpg.core.validator import validate_translation
from lokarpg.l10n.en_id.postedit import (
    PostEditor,
    strip_unexpected_non_latin_chars,
    strip_unexpected_zero_width_chars,
)
from lokarpg.translators.base import (
    AsyncRateLimiter,
    BackendTelemetry,
    CircuitBreaker,
    CircuitBreakerOpenError,
    TranslationBackendError,
    gather_or_cancel,
)

DEFAULT_SHORT_PHRASES_PATH = EN_ID_DATA_DIR / "short_phrases_id.json"
CLIENTS5_URL = "https://clients5.google.com/translate_a/t"
GTX_URL = "https://translate.googleapis.com/translate_a/single"

_RATE_LIMIT_STATUSES = frozenset({302, 403, 429, 503})
_BISECT_STATUSES = frozenset({400, 414})
_WORD_RE = re.compile(r"[A-Za-z]")
_ALNUM_RE = re.compile(r"[A-Za-z0-9]")
_ALPHA_WORD_RE = re.compile(r"[A-Za-z]+")
_NON_ALNUM_CLAUSE_RE = re.compile(r"[^a-z0-9]+")
_WHITESPACE_RE = re.compile(r"\s+")
_PAUSE_CODE_KEYS: frozenset[str] = frozenset({r"\.", r"\|", r"\!"})
_SENTENCE_SPLIT_CROSS_RE = re.compile(
    r"(?<=[.!?…])"
    r"(?<!\bMr\.)(?<!\bMs\.)(?<!\bDr\.)(?<!\bJr\.)"
    r"(?<!\bSr\.)(?<!\bSt\.)(?<!\bMrs\.)(?<!\bProf\.)\s+",
    re.IGNORECASE,
)
_LEADING_BRACKET_TAG_RE = re.compile(r"^(?:\[[^\]]+\]\s*)+")
_VOWEL_OR_Y_RE = re.compile(r"[aeiouyAEIOUY]")
_VOCALIZATION_CONSONANTS: frozenset[str] = frozenset("bcfgkhmnprstz")
_SHORT_2_VOCALIZATIONS: frozenset[str] = frozenset({"hm", "hn", "nn", "sh", "zz"})
_EXACT_SHORT_VOCALIZATIONS: frozenset[str] = frozenset(
    {"tsk", "tch", "ngh", "rgh", "ghk", "mgh", "hgh", "ngk", "mnh", "hnh"}
)
_NONVERBAL_ACRONYM_BLOCKLIST: frozenset[str] = STAT_ACRONYMS | frozenset(
    {
        "AI",
        "AM",
        "BGM",
        "BGS",
        "BHP",
        "BLDG",
        "BLVD",
        "BRB",
        "BTW",
        "CD",
        "CF",
        "CG",
        "CH",
        "CHP",
        "CHR",
        "CM",
        "CMD",
        "CMDR",
        "CMYK",
        "CO",
        "CPL",
        "CPT",
        "CPU",
        "CRT",
        "CSS",
        "CSV",
        "CTRL",
        "CWM",
        "DEPT",
        "DLC",
        "DM",
        "DMG",
        "DPS",
        "DR",
        "DVD",
        "EXP",
        "FAQ",
        "FHD",
        "FPS",
        "FT",
        "FYI",
        "GHZ",
        "GOVT",
        "GPS",
        "GPU",
        "GTG",
        "HD",
        "HDD",
        "HR",
        "HTML",
        "HTTP",
        "HTTPS",
        "ID",
        "IMO",
        "INC",
        "JPG",
        "JR",
        "JSON",
        "KG",
        "KHZ",
        "KM",
        "KPH",
        "LB",
        "LBS",
        "LCD",
        "LED",
        "LN",
        "LT",
        "LTD",
        "LV",
        "LVL",
        "MGMT",
        "MHZ",
        "MM",
        "MPH",
        "MR",
        "MRS",
        "MS",
        "MSG",
        "MT",
        "MV",
        "MVP",
        "MZ",
        "NO",
        "NPC",
        "NTH",
        "NVM",
        "OK",
        "PC",
        "PDF",
        "PG",
        "PHP",
        "PKG",
        "PL",
        "PLS",
        "PLZ",
        "PM",
        "PNG",
        "PP",
        "PR",
        "PT",
        "PTS",
        "PVE",
        "PVP",
        "PVT",
        "RD",
        "RGB",
        "RNG",
        "RPG",
        "SD",
        "SFX",
        "SGT",
        "SHFT",
        "SMH",
        "SMS",
        "SNS",
        "SPD",
        "SQ",
        "SQL",
        "SR",
        "SSD",
        "SSH",
        "ST",
        "STR",
        "TBC",
        "TBD",
        "TBH",
        "THX",
        "TV",
        "TXT",
        "UHD",
        "UI",
        "URL",
        "USB",
        "VIP",
        "VR",
        "VS",
        "WTF",
        "XML",
        "XP",
        "XV",
        "XX",
        "XXX",
        "YD",
    }
)
_KNOWN_UPPER_ONOMATOPOEIA_RE = re.compile(
    r"^(?:"
    r"N+G+H+"
    r"|N+G{2,}H*"
    r"|N+N+H+"
    r"|N+N+G+H*"
    r"|N+R+G+H+"
    r"|H+N+G+H*"
    r"|M{2,}P*H+"
    r"|M{3,}P*H*"
    r"|M+G+H+"
    r"|H+M{2,}P*H*"
    r"|H+M+P+H+"
    r"|G+R{2,}"
    r"|B+R{2,}"
    r"|S+H{2,}"
    r"|Z{3,}"
    r"|P+F{2,}T*"
    r"|P+F+T+"
    r"|P+S{2,}T*"
    r"|T+S+K+"
    r"|T+C+H+"
    r"|K+H{2,}"
    r"|G+H{2,}"
    r")$"
)


def _all_dummy_names_preserved(raw_mt: str, name_map: Mapping[str, str]) -> bool:
    """Return True when every masked dummy name still appears at a word boundary in MT."""
    if not name_map:
        return True
    return all(
        re.search(rf"\b{re.escape(dummy)}\b", raw_mt, re.IGNORECASE) is not None
        for dummy in name_map
    )


def _is_nonverbal_token(tok: str) -> bool:
    """Return True if a single alphabetic token matches a vowel-less vocalization structure."""
    if len(tok) < 2 or _VOWEL_OR_Y_RE.search(tok) is not None:
        return False
    upper = tok.upper()
    if upper in _NONVERBAL_ACRONYM_BLOCKLIST:
        return False
    lower = tok.lower()
    if len(lower) == 2:
        return lower in _SHORT_2_VOCALIZATIONS and not tok.isupper()
    if tok.isupper() and _KNOWN_UPPER_ONOMATOPOEIA_RE.fullmatch(tok) is None:
        return False
    if not set(lower).issubset(_VOCALIZATION_CONSONANTS):
        return False
    if lower in _EXACT_SHORT_VOCALIZATIONS:
        return True
    distinct = len(set(lower))
    has_repeat = any(a == b for a, b in pairwise(lower))
    if has_repeat and distinct <= 3:
        return True
    return "h" in lower and distinct <= 4


def _is_nonverbal_onomatopoeia(text: str) -> bool:
    """Return True if text (minus MV escapes) is solely vowel-less non-verbal vocalizations."""
    plain = "".join(tok.raw for tok in tokenize_mv_escapes(text) if tok.kind == "TEXT")
    if any(ch.isdigit() or (ch.isalpha() and not ch.isascii()) for ch in plain):
        return False
    words = _ALPHA_WORD_RE.findall(plain)
    return bool(words) and all(_is_nonverbal_token(tok) for tok in words)


_is_expressive_vocalization = is_expressive_vocalization


def _sort_protected_terms(protected_terms: Sequence[str]) -> tuple[str, ...]:
    return tuple(
        sorted(
            {
                t.strip()
                for t in protected_terms
                if t.strip() and t.strip().upper() not in STAT_ACRONYMS
            },
            key=lambda t: (-len(t), t),
        )
    )


def _plain_text_of(text: str) -> str:
    return "".join(tok.raw for tok in tokenize_mv_escapes(text) if tok.kind == "TEXT")


def _has_alnum_translation_body(
    raw_mt: str | None,
    unshielded_body: str | None,
    state: NormalizationState,
) -> bool:
    """Return False when alphabetic source yielded an empty or punctuation-only MT body."""
    if state.skip_translation:
        return True
    if not _WORD_RE.search(_plain_text_of(state.normalized_body)):
        return True
    if raw_mt is None or _ALNUM_RE.search(raw_mt) is None:
        return False
    if unshielded_body is None:
        return False
    return _ALNUM_RE.search(_plain_text_of(unshielded_body)) is not None


def _strip_protected_terms_from_sentence(
    sentence: str,
    protected_terms: Sequence[str],
    *,
    ignore_case: bool,
) -> str:
    out = _LEADING_BRACKET_TAG_RE.sub("", sentence).strip()
    flags = re.IGNORECASE if ignore_case else 0
    for term in sorted({t.strip() for t in protected_terms if t.strip()}, key=len, reverse=True):
        left = r"(?<!\w)" if term[0].isalnum() or term[0] == "_" else ""
        right = r"(?!\w)" if term[-1].isalnum() or term[-1] == "_" else ""
        out = re.sub(f"{left}{re.escape(term)}{right}", " ", out, flags=flags)
    return out


def _split_pause_and_sentence_clauses(text: str) -> list[str]:
    """Split text at RPG Maker pause tokens (\\., \\|, \\!) and sentence boundaries."""
    chunks: list[str] = []
    buf: list[str] = []
    for tok in tokenize_mv_escapes(text):
        if tok.kind == "TEXT":
            buf.append(tok.raw)
        elif tok.kind == "ESCAPE_YANFLY" and tok.raw in _PAUSE_CODE_KEYS and buf:
            chunks.append("".join(buf))
            buf.clear()
    if buf:
        chunks.append("".join(buf))

    clauses: list[str] = []
    for chunk in chunks:
        norm_chunk = _WHITESPACE_RE.sub(" ", chunk).strip()
        if not norm_chunk:
            continue
        for sent in _SENTENCE_SPLIT_CROSS_RE.split(norm_chunk):
            cleaned = sent.strip()
            if cleaned:
                clauses.append(cleaned)
    return clauses


def _has_pause_escape(text: str) -> bool:
    return any(
        tok.kind == "ESCAPE_YANFLY" and tok.raw in _PAUSE_CODE_KEYS
        for tok in tokenize_mv_escapes(text)
    )


def _split_text_items_by_sentence(
    items: Sequence[tuple[bool, EscapeToken | str]],
) -> list[tuple[bool, EscapeToken | str]]:
    """Split multi-sentence TEXT tokens into per-sentence spans preserving separators."""
    out: list[tuple[bool, EscapeToken | str]] = []
    for is_term, payload in items:
        if is_term or not isinstance(payload, EscapeToken) or payload.kind != "TEXT":
            out.append((is_term, payload))
            continue
        raw = payload.raw
        matches = list(_SENTENCE_SPLIT_CROSS_RE.finditer(raw))
        if not matches:
            out.append((False, payload))
            continue
        pos = 0
        for m in matches:
            if m.start() > pos:
                out.append((False, EscapeToken(kind="TEXT", raw=raw[pos : m.start()])))
            out.append((False, EscapeToken(kind="TEXT", raw=m.group(0))))
            pos = m.end()
        if pos < len(raw):
            out.append((False, EscapeToken(kind="TEXT", raw=raw[pos:])))
    return out


def _has_partial_english_pause_clause(
    state: NormalizationState,
    candidate_body: str,
    protected_terms: Sequence[str],
) -> bool:
    """Detect untranslated English clauses or sentences in multi-clause/multi-sentence output."""
    if (
        state.skip_translation
        or len(state.normalized_body) < 25
        or _is_nonverbal_onomatopoeia(state.normalized_body)
        or _is_expressive_vocalization(state.normalized_body)
    ):
        return False
    has_pause = _has_pause_escape(state.normalized_body)
    src_clauses = _split_pause_and_sentence_clauses(state.normalized_body)
    dst_clauses = _split_pause_and_sentence_clauses(candidate_body)
    if len(src_clauses) < 2 or len(dst_clauses) < 2:
        return False

    src_norms: set[str] = set()
    src_word_sets: list[set[str]] = []
    for clause in src_clauses:
        stripped = _strip_protected_terms_from_sentence(
            clause,
            protected_terms,
            ignore_case=state.was_all_caps,
        )
        words = [
            w.lower()
            for w in _ALPHA_WORD_RE.findall(stripped)
            if w.lower() not in _LOANWORDS and w.upper() not in STAT_ACRONYMS
        ]
        if words:
            src_word_sets.append(set(words))
        norm = _NON_ALNUM_CLAUSE_RE.sub(" ", stripped.lower()).strip()
        if norm:
            src_norms.add(norm)

    any_english_clause = False
    any_translated_clause = False
    for clause in dst_clauses:
        stripped = _strip_protected_terms_from_sentence(
            clause,
            protected_terms,
            ignore_case=state.was_all_caps,
        )
        words = [
            w.lower()
            for w in _ALPHA_WORD_RE.findall(stripped)
            if w.lower() not in _LOANWORDS and w.upper() not in STAT_ACRONYMS
        ]
        if len(words) < 4:
            continue
        en_stops = sum(1 for w in words if w in _EN_STOPWORDS)
        id_stops = sum(1 for w in words if w in _ID_STOPWORDS)
        dst_norm = _NON_ALNUM_CLAUSE_RE.sub(" ", stripped.lower()).strip()
        is_en_exact = bool(dst_norm and dst_norm in src_norms and en_stops >= 1 and id_stops == 0)
        dst_set = set(words)
        max_overlap = max(
            ((len(dst_set & src_set) / len(dst_set)) for src_set in src_word_sets if src_set),
            default=0.0,
        )
        is_en_overlap = en_stops >= 2 and en_stops > id_stops and max_overlap >= 0.7
        if is_en_exact or is_en_overlap:
            if has_pause:
                return True
            any_english_clause = True
        elif id_stops > en_stops or max_overlap < 0.5:
            any_translated_clause = True

    return any_english_clause and any_translated_clause


def _has_partial_english_first_sentence(
    state: NormalizationState,
    candidate_body: str,
    protected_terms: Sequence[str],
) -> bool:
    """Detect cross-sentence partial MT where Sentence 1 stays identically English."""
    if (
        state.skip_translation
        or len(state.normalized_body) < 25
        or _is_nonverbal_onomatopoeia(state.normalized_body)
        or _is_expressive_vocalization(state.normalized_body)
    ):
        return False
    src_plain = _WHITESPACE_RE.sub(" ", _plain_text_of(state.normalized_body)).strip()
    dst_plain = _WHITESPACE_RE.sub(" ", _plain_text_of(candidate_body)).strip()
    src_sents = [s.strip() for s in _SENTENCE_SPLIT_CROSS_RE.split(src_plain) if s.strip()]
    dst_sents = [s.strip() for s in _SENTENCE_SPLIT_CROSS_RE.split(dst_plain) if s.strip()]
    if len(src_sents) < 2 or len(dst_sents) < 2:
        return False
    if src_sents[0] != dst_sents[0]:
        return False
    s1_probe = _strip_protected_terms_from_sentence(
        src_sents[0],
        protected_terms,
        ignore_case=state.was_all_caps,
    )
    return len(_ALPHA_WORD_RE.findall(s1_probe)) >= 4


_CASUAL_SHORT_PHRASE_RE = re.compile(r"\b(?:banget|nggak|gak|nih|tuh)\b", re.IGNORECASE)
_NEUTRAL_SHORT_PHRASE_BUCKETS: frozenset[str] = frozenset({"SCROLL", "UI_MENU", "BATTLE_LOG"})
_FREE_STRIP_DOT_BUCKETS: frozenset[str] = frozenset({"UI_MENU", "BATTLE_LOG", "CHOICE"})
_TERMINAL_PUNCT_TOKENS: tuple[str, ...] = ("...", "…", "?!", "!?", ".", "!", "?", ":")
_RESTORABLE_TERMINAL_PUNCTS: frozenset[str] = frozenset({".", "!", "?", "...", "…"})
_INTERNAL_SENTENCE_BREAK_RE = re.compile(r"[.!?…]\s+\S")
_TERMINAL_ABBR_OR_VER_RE = re.compile(
    r"(?:\b(?:lv|no|hp|mp|etc|dkk|dll)|\bv?\d+(?:\.\d+)+)\.$",
    re.IGNORECASE,
)


def _split_trailing_wrapper(text: str) -> tuple[str, str]:
    """Peel trailing spaces, closing quotes/brackets, and trailing MV escapes."""
    tokens = list(tokenize_mv_escapes(text))
    wrapper_parts: list[str] = []
    while tokens:
        last = tokens[-1]
        if last.kind != "TEXT":
            wrapper_parts.append(last.raw)
            tokens.pop()
            continue
        raw = last.raw
        idx = len(raw)
        while idx > 0 and (raw[idx - 1].isspace() or raw[idx - 1] in "\"'”’)]"):
            idx -= 1
        if idx < len(raw):
            wrapper_parts.append(raw[idx:])
            if idx == 0:
                tokens.pop()
                continue
            tokens[-1] = EscapeToken(kind="TEXT", raw=raw[:idx])
        break
    return "".join(t.raw for t in tokens), "".join(reversed(wrapper_parts))


def _extract_terminal_punct(core: str) -> str:
    for token in _TERMINAL_PUNCT_TOKENS:
        if core.endswith(token):
            return token
    return ""


def _recover_free_mt_terminal_punctuation(
    source_text: str,
    translated_text: str,
    *,
    bucket: UnitBucket,
) -> str:
    """Conservatively strip spurious MT period or restore missing source terminal punctuation."""
    if not source_text or not translated_text:
        return translated_text
    src_core, _ = _split_trailing_wrapper(source_text)
    dst_core, dst_wrapper = _split_trailing_wrapper(translated_text)
    if not src_core or not dst_core:
        return translated_text

    src_punct = _extract_terminal_punct(src_core)
    dst_punct = _extract_terminal_punct(dst_core)

    if (
        src_punct == ""
        and dst_punct == "."
        and bucket.strip().upper() in _FREE_STRIP_DOT_BUCKETS
        and not _TERMINAL_ABBR_OR_VER_RE.search(dst_core)
    ):
        body_no_dot = dst_core[:-1]
        if body_no_dot and not _INTERNAL_SENTENCE_BREAK_RE.search(body_no_dot):
            return f"{body_no_dot}{dst_wrapper}"

    if src_punct in _RESTORABLE_TERMINAL_PUNCTS and dst_punct == "" and dst_core[-1].isalnum():
        return f"{dst_core}{src_punct}{dst_wrapper}"

    return translated_text


_OPENING_DOUBLE_QUOTES = ('"', "\u201c")
_CLOSING_DOUBLE_QUOTES = ('"', "\u201d")


def _first_non_ws_text_idx(tokens: Sequence[EscapeToken]) -> int | None:
    for idx, tok in enumerate(tokens):
        if tok.kind == "TEXT" and tok.raw.strip():
            return idx
    return None


def _last_non_ws_text_idx(tokens: Sequence[EscapeToken]) -> int | None:
    for idx in range(len(tokens) - 1, -1, -1):
        tok = tokens[idx]
        if tok.kind == "TEXT" and tok.raw.strip():
            return idx
    return None


def _strip_spurious_subline_quotes(src_line: str, dst_line: str) -> str:
    """Strip spurious leading/trailing double quotes added on a split multiline subline."""
    if not src_line or not dst_line:
        return dst_line

    src_tokens = list(tokenize_mv_escapes(src_line))
    dst_tokens = list(tokenize_mv_escapes(dst_line))

    src_first = _first_non_ws_text_idx(src_tokens)
    dst_first = _first_non_ws_text_idx(dst_tokens)
    if dst_first is not None:
        src_has_open = src_first is not None and src_tokens[src_first].raw.lstrip().startswith(
            _OPENING_DOUBLE_QUOTES
        )
        dst_raw = dst_tokens[dst_first].raw
        dst_lstrip = dst_raw.lstrip()
        if not src_has_open and dst_lstrip.startswith(_OPENING_DOUBLE_QUOTES):
            lead_ws = dst_raw[: len(dst_raw) - len(dst_lstrip)]
            dst_tokens[dst_first] = EscapeToken(kind="TEXT", raw=f"{lead_ws}{dst_lstrip[1:]}")

    src_last = _last_non_ws_text_idx(src_tokens)
    dst_last = _last_non_ws_text_idx(dst_tokens)
    if dst_last is not None:
        after_caret = dst_last > 0 and dst_tokens[dst_last - 1].kind == "ESCAPE_CARET"
        if not after_caret:
            src_has_close = src_last is not None and src_tokens[src_last].raw.rstrip().endswith(
                _CLOSING_DOUBLE_QUOTES
            )
            dst_raw = dst_tokens[dst_last].raw
            dst_rstrip = dst_raw.rstrip()
            if not src_has_close and dst_rstrip.endswith(_CLOSING_DOUBLE_QUOTES):
                trail_ws = dst_raw[len(dst_rstrip) :]
                dst_tokens[dst_last] = EscapeToken(
                    kind="TEXT",
                    raw=f"{dst_rstrip[:-1]}{trail_ws}",
                )

    return "".join(tok.raw for tok in dst_tokens)


class _NeedsBisectionError(Exception):
    """Internal signal to split an oversized or misaligned batch."""


_OUTER_ANGLE_TAG_LEAD_RE = re.compile(r"^<(/?[A-Za-z][A-Za-z0-9_:\- ]{0,60})>([ \t]*)")
_OUTER_ANGLE_TAG_TRAIL_RE = re.compile(r"([ \t]*)<(/?[A-Za-z][A-Za-z0-9_:\- ]{0,60})>$")


class ShortPhraseDict:
    """Static EN->ID lookup table respecting context buckets with CI fallback."""

    def __init__(self, path: Path | None = None) -> None:
        dict_path = path or DEFAULT_SHORT_PHRASES_PATH
        raw_bytes = dict_path.read_bytes()
        self.phrases_hash: str = hashlib.sha256(raw_bytes).hexdigest()
        data = json.loads(raw_bytes.decode("utf-8"))
        self._by_bucket: dict[str, dict[str, str]] = {
            str(b): {str(k): str(v) for k, v in entries.items()}
            for b, entries in data.get("by_bucket", {}).items()
        }
        self._shared: dict[str, str] = {str(k): str(v) for k, v in data.get("shared", {}).items()}
        self._by_bucket_ci: dict[str, dict[str, str]] = {}
        for bucket_name, entries in self._by_bucket.items():
            ci_map: dict[str, str] = {}
            for key, val in entries.items():
                ci_map.setdefault(key.lower(), val)
            self._by_bucket_ci[bucket_name] = ci_map
        self._shared_ci: dict[str, str] = {}
        for key, val in self._shared.items():
            self._shared_ci.setdefault(key.lower(), val)

    def _lookup_plain(self, phrase: str, bucket: UnitBucket) -> str | None:
        bucket_hit = self._by_bucket.get(bucket, {}).get(phrase)
        if bucket_hit is not None:
            return bucket_hit
        lower_phrase = phrase.lower()
        bucket_ci_hit = self._by_bucket_ci.get(bucket, {}).get(lower_phrase)
        if bucket_ci_hit is not None:
            return bucket_ci_hit
        shared_hit = self._shared.get(phrase)
        if shared_hit is not None:
            return shared_hit
        shared_ci_hit = self._shared_ci.get(lower_phrase)
        if shared_ci_hit is not None:
            return shared_ci_hit
        if bucket == "CHOICE":
            ui_hit = self._by_bucket.get("UI_MENU", {}).get(phrase)
            if ui_hit is not None:
                return ui_hit
            return self._by_bucket_ci.get("UI_MENU", {}).get(lower_phrase)
        return None

    @staticmethod
    def _peel_outer_tags(
        text: str,
        *,
        custom_tags: Iterable[str] = (),
    ) -> tuple[str, str, str] | None:
        lead_parts: list[str] = []
        trail_parts: list[str] = []
        work = text

        while work:
            tokens = tokenize_mv_escapes(work, custom_tags=custom_tags)
            if tokens and tokens[0].kind != "TEXT":
                raw_tok = tokens[0].raw
                rest = work[len(raw_tok) :]
                ws_len = len(rest) - len(rest.lstrip(" \t"))
                lead_parts.append(raw_tok + rest[:ws_len])
                work = rest[ws_len:]
                continue
            lead_m = _OUTER_ANGLE_TAG_LEAD_RE.match(work)
            if lead_m is not None:
                lead_parts.append(lead_m.group(0))
                work = work[lead_m.end() :]
                continue
            break

        while work:
            tokens = tokenize_mv_escapes(work, custom_tags=custom_tags)
            if tokens and tokens[-1].kind != "TEXT":
                raw_tok = tokens[-1].raw
                rest = work[: -len(raw_tok)]
                ws_stripped = rest.rstrip(" \t")
                trail_parts.append(rest[len(ws_stripped) :] + raw_tok)
                work = ws_stripped
                continue
            trail_m = _OUTER_ANGLE_TAG_TRAIL_RE.search(work)
            if trail_m is not None:
                trail_parts.append(trail_m.group(0))
                work = work[: trail_m.start()]
                continue
            break

        if not (lead_parts or trail_parts) or not work:
            return None
        return "".join(lead_parts), work, "".join(reversed(trail_parts))

    def lookup(
        self,
        normalized_body: str,
        bucket: UnitBucket,
        *,
        custom_tags: Iterable[str] = (),
    ) -> str | None:
        """Return static Indonesian phrase (with outer-tag peeling) and CI fallback."""
        direct = self._lookup_plain(normalized_body, bucket)
        if direct is not None:
            return direct
        peeled = self._peel_outer_tags(normalized_body, custom_tags=custom_tags)
        if peeled is None:
            return None
        prefix, core, suffix = peeled
        core_hit = self._lookup_plain(core, bucket)
        if core_hit is None:
            return None
        return f"{prefix}{core_hit}{suffix}"


def _chunk_by_char_budget(
    items: Sequence[str],
    *,
    max_chars: int,
    max_items: int,
) -> list[list[str]]:
    chunks: list[list[str]] = []
    current: list[str] = []
    current_chars = 0

    for text in items:
        t_len = len(text)
        if current and (current_chars + t_len > max_chars or len(current) >= max_items):
            chunks.append(current)
            current = [text]
            current_chars = t_len
        else:
            current.append(text)
            current_chars += t_len

    if current:
        chunks.append(current)
    return chunks


def _decode_clients5_payload(
    data: Any,
    expected_count: int,
    *,
    unescape: bool,
) -> list[str] | None:
    if not isinstance(data, list) or len(data) != expected_count:
        return None
    outs: list[str] = []
    for entry in data:
        if isinstance(entry, str):
            outs.append(html.unescape(entry) if unescape else entry)
        elif isinstance(entry, list) and entry and isinstance(entry[0], str):
            outs.append(html.unescape(entry[0]) if unescape else entry[0])
        else:
            return None
    return outs


def _decode_gtx_payload(data: Any, *, unescape: bool) -> str | None:
    if not isinstance(data, list) or not data or not isinstance(data[0], list):
        return None
    segments = [
        seg[0] for seg in data[0] if isinstance(seg, list) and seg and isinstance(seg[0], str)
    ]
    if not segments:
        return None
    joined = "".join(segments)
    return html.unescape(joined) if unescape else joined


class BaseFreeTranslator:
    """Shared EN->ID free-draft pipeline (cache, ShortPhraseDict, shield, postedit, 3-tier)."""

    provider_name: str = "google_free"
    model_id: str = "clients5+gtx"
    _primary_shield_mode: ShieldMode = "free_html"
    _primary_translate_fmt: Literal["html", "text"] = "html"
    _enable_tier2_plain_fallback: bool = True

    def __init__(
        self,
        *,
        cache: TranslationCache | None = None,
        post_editor: PostEditor | None = None,
        short_phrases_path: Path | None = None,
        circuit_breaker: CircuitBreaker | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
        rng: Callable[[], float] = random.random,
        max_batch_chars: int = 2000,
        max_batch_items: int = 25,
        prompt_ver: str | None = None,
        glossary_hash: str = "none",
        glossary_keep_terms: Sequence[str] = (),
        pronoun_matrix_hash: str = "none",
        style_guide_hash: str = "none",
        style_profile: GameStyleProfile | None = None,
        telemetry: BackendTelemetry | None = None,
        custom_tags: Sequence[str] = (),
    ) -> None:
        self.cache = cache
        self.telemetry = telemetry or BackendTelemetry()
        self.post_editor = post_editor or PostEditor()
        self.short_phrases = ShortPhraseDict(short_phrases_path)
        self.circuit_breaker = circuit_breaker or CircuitBreaker(clock=clock, rng=rng)
        self._sleep_fn = sleep_fn
        self._clock = clock
        self._rng = rng
        self.max_batch_chars = max(1, max_batch_chars)
        self.max_batch_items = max(1, max_batch_items)
        if prompt_ver is None:
            rules_fp = hashlib.sha256(
                f"{self.post_editor.rules_hash}:{self.short_phrases.phrases_hash}".encode()
            ).hexdigest()[:16]
            self.prompt_ver = f"v1:{rules_fp}"
        else:
            self.prompt_ver = prompt_ver
        self.glossary_hash = glossary_hash
        self._glossary_keep_terms: tuple[str, ...] = tuple(
            dict.fromkeys(
                t.strip()
                for t in glossary_keep_terms
                if t and t.strip() and not is_common_english_term(t.strip())
            )
        )
        self.pronoun_matrix_hash = pronoun_matrix_hash
        self.style_guide_hash = style_guide_hash
        self.style_profile = style_profile
        self.custom_tags: tuple[str, ...] = tuple(
            dict.fromkeys(
                t.strip().lower() for t in custom_tags if isinstance(t, str) and t.strip()
            )
        )

    def _record_pacer_wait(self, seconds: float) -> None:
        self.telemetry.pacer_wait_seconds += seconds

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        return None

    def _effective_protected_terms(self, item: TranslationItem) -> tuple[str, ...]:
        if not self._glossary_keep_terms:
            return item.protected_terms
        return tuple(dict.fromkeys((*item.protected_terms, *self._glossary_keep_terms)))

    def _build_key(self, item: TranslationItem, mode: str) -> str:
        return build_cache_key(
            mode=mode,
            provider=self.provider_name,
            model_id=self.model_id,
            prompt_ver=self.prompt_ver,
            glossary_hash=self.glossary_hash,
            pronoun_matrix_hash=self.pronoun_matrix_hash,
            style_guide_hash=self.style_guide_hash,
            speaker_id=item.speaker,
            context_bucket=item.bucket,
            normalized_source=item.source_text,
        )

    async def _translate_texts(
        self,
        texts: Sequence[str],
        *,
        fmt: Literal["html", "text"],
        stats: dict[str, int],
    ) -> list[str | None]:
        raise NotImplementedError

    def _finalize_candidate(
        self,
        item: TranslationItem,
        raw_unshielded: str,
        *,
        state: NormalizationState | None = None,
    ) -> str:
        edited = self.post_editor.postedit(
            raw_unshielded,
            bucket=item.bucket,
            speaker=item.speaker,
            speaker_style=item.speaker_style,
            protected_terms=self._effective_protected_terms(item),
            source_text=item.source_text,
            style_profile=self.style_profile,
        )
        edited = strip_unexpected_zero_width_chars(edited, item.source_text)
        edited = strip_unexpected_non_latin_chars(edited, item.source_text)
        eff_state = (
            state
            if state is not None
            else normalize_for_translation(
                item.source_text, bucket=item.bucket, custom_tags=self.custom_tags
            )
        )
        punct_source = (
            eff_state.normalized_body if not eff_state.skip_translation else item.source_text
        )
        return _recover_free_mt_terminal_punctuation(
            punct_source,
            edited,
            bucket=item.bucket,
        )

    def _localize_expressive_vocalization(
        self,
        item: TranslationItem,
        state: NormalizationState,
    ) -> str | None:
        """Localize known interjections via ShortPhraseDict while preserving vocalizations."""
        sorted_terms = _sort_protected_terms(self._effective_protected_terms(item))
        items = split_text_with_terms(
            tokenize_mv_escapes(state.normalized_body),
            sorted_terms,
            ignore_case=state.was_all_caps,
        )

        def repl_word(match: re.Match[str]) -> str:
            word = match.group(0)
            hit = self.short_phrases.lookup(word, item.bucket)
            if hit is None or any(ch in ".!?…" for ch in hit):
                return word
            if word.isupper() and len(word) > 1:
                return hit.upper()
            if word[0].isupper():
                return hit[0].upper() + hit[1:]
            return hit.lower()

        parts: list[str] = []
        for is_term, payload in items:
            if is_term:
                assert isinstance(payload, str)
                parts.append(payload)
            else:
                assert isinstance(payload, EscapeToken)
                if payload.kind == "TEXT":
                    parts.append(_ALPHA_WORD_RE.sub(repl_word, payload.raw))
                else:
                    parts.append(payload.raw)

        candidate = restore_normalization(
            "".join(parts),
            state,
            postedit_fn=lambda body, cur=item, st=state: self._finalize_candidate(
                cur, body, state=st
            ),
        )
        if validate_translation(item.source_text, candidate, bucket=item.bucket).valid:
            return candidate
        return None

    async def _try_tier3_per_segment(
        self,
        item: TranslationItem,
        state: NormalizationState,
        stats: dict[str, int],
    ) -> tuple[TranslatedItemResult | None, tuple[ValidationIssue, ...]]:
        """Translate only unprotected alphabetic TEXT spans between escapes and DB terms."""
        effective_terms = self._effective_protected_terms(item)
        sorted_terms = _sort_protected_terms(effective_terms)
        tokens = tokenize_mv_escapes(state.normalized_body)
        expanded = split_text_with_terms(
            tokens,
            sorted_terms,
            ignore_case=state.was_all_caps,
        )
        expanded = protect_inline_entities(
            expanded,
            case_insensitive=state.was_all_caps,
            bucket=item.bucket,
        )
        expanded = _split_text_items_by_sentence(expanded)
        text_indices = [
            idx
            for idx, (is_term, payload) in enumerate(expanded)
            if not is_term
            and isinstance(payload, EscapeToken)
            and payload.kind == "TEXT"
            and _WORD_RE.search(payload.raw)
        ]
        if not text_indices:
            return None, ()

        seg_inputs: list[str] = []
        seg_spaces: list[tuple[str, str]] = []
        for idx in text_indices:
            tok_raw = expanded[idx][1].raw  # type: ignore[union-attr]
            lead = tok_raw[: len(tok_raw) - len(tok_raw.lstrip())]
            stripped = tok_raw[len(lead) :]
            trail = stripped[len(stripped.rstrip()) :]
            core = stripped[: len(stripped) - len(trail)] if trail else stripped
            seg_inputs.append(core)
            seg_spaces.append((lead, trail))

        translated_segs = await self._translate_texts(seg_inputs, fmt="text", stats=stats)
        if any(
            seg is None or (_WORD_RE.search(seg_in) and _ALNUM_RE.search(seg) is None)
            for seg_in, seg in zip(seg_inputs, translated_segs)
        ):
            return None, (
                ValidationIssue(
                    layer=1,
                    code="empty_translation_body",
                    message="Per-segment MT returned empty or non-alphanumeric output",
                ),
            )

        seg_lookup = {
            tok_idx: f"{seg_spaces[pos][0]}{translated_segs[pos]}{seg_spaces[pos][1]}"
            for pos, tok_idx in enumerate(text_indices)
        }
        reassembled_parts: list[str] = []
        for idx, (is_term, payload) in enumerate(expanded):
            if idx in seg_lookup:
                reassembled_parts.append(seg_lookup[idx])
            elif is_term:
                assert isinstance(payload, str)
                reassembled_parts.append(payload)
            else:
                reassembled_parts.append(payload.raw)  # type: ignore[union-attr]

        reassembled_body = "".join(reassembled_parts)
        if _has_partial_english_first_sentence(state, reassembled_body, effective_terms):
            return None, (
                ValidationIssue(
                    layer=1,
                    code="partial_english_first_sentence",
                    message="Tier 3 MT left first English sentence untranslated",
                ),
            )

        final_text = restore_normalization(
            reassembled_body,
            state,
            postedit_fn=lambda body, cur=item, st=state: self._finalize_candidate(
                cur, body, state=st
            ),
        )
        validation = validate_translation(item.source_text, final_text, bucket=item.bucket)
        if not validation.valid:
            return None, validation.issues

        stats["fallback_tier3"] = stats.get("fallback_tier3", 0) + 1
        return (
            TranslatedItemResult(
                unit_id=item.unit_id,
                source_text=item.source_text,
                translated_text=final_text,
                origin="draft_mt",
                qa_flags=("fallback_per_segment",),
            ),
            (),
        )

    async def _translate_multiline_groups(
        self,
        multiline_groups: dict[tuple[str, str, str, tuple[str, ...]], list[TranslationItem]],
        *,
        states_by_unit: dict[str, NormalizationState],
        results_by_unit: dict[str, TranslatedItemResult],
        stats: dict[str, int],
        emit_prog: Callable[[int, str], None],
    ) -> None:
        """Translate multiline units line-by-line so internal newlines are never collapsed."""
        group_keys = list(multiline_groups.keys())
        plan: list[list[tuple[str, NormalizationState | None, ShieldedPayload | None]]] = []
        tier1_slots: list[tuple[int, int, ShieldedPayload]] = []

        for g_idx, g_key in enumerate(group_keys):
            rep = multiline_groups[g_key][0]
            rep_state = states_by_unit[rep.unit_id]
            eff_terms = self._effective_protected_terms(rep)
            sub_entries: list[tuple[str, NormalizationState | None, ShieldedPayload | None]] = []
            for l_idx, raw_line in enumerate(rep_state.normalized_body.split("\n")):
                if not raw_line.strip():
                    sub_entries.append((raw_line, None, None))
                    continue
                sub_state = normalize_for_translation(
                    raw_line, bucket=rep.bucket, custom_tags=self.custom_tags
                )
                if sub_state.skip_translation:
                    sub_entries.append((raw_line, None, None))
                    continue
                sub_payload = shield_text(
                    sub_state.normalized_body,
                    mode=self._primary_shield_mode,
                    protected_terms=eff_terms,
                    normalize=False,
                    ignore_case=sub_state.was_all_caps,
                    bucket=rep.bucket,
                    custom_tags=self.custom_tags,
                )
                sub_entries.append((raw_line, sub_state, sub_payload))
                tier1_slots.append((g_idx, l_idx, sub_payload))
            plan.append(sub_entries)

        tier1_raw = await self._translate_texts(
            [p.masked_text for _, _, p in tier1_slots],
            fmt=self._primary_translate_fmt,
            stats=stats,
        )
        rebuilt_lines: dict[tuple[int, int], str] = {}
        tier2_slots: list[
            tuple[int, int, TranslationItem, str, NormalizationState, ShieldedPayload]
        ] = []
        tier3_slots: list[tuple[int, int, TranslationItem, str, NormalizationState]] = []

        for (g_idx, l_idx, payload), raw_mt in zip(tier1_slots, tier1_raw):
            rep = multiline_groups[group_keys[g_idx]][0]
            raw_line, sub_state, _ = plan[g_idx][l_idx]
            assert sub_state is not None
            if raw_mt is not None and _all_dummy_names_preserved(raw_mt, payload.name_map):
                unshielded = unshield_text(raw_mt, payload, restore_norm=False)
                if _has_alnum_translation_body(raw_mt, unshielded, sub_state):
                    sub_cand = restore_normalization(unshielded, sub_state)
                    if validate_translation(raw_line, sub_cand, bucket=rep.bucket).valid:
                        rebuilt_lines[(g_idx, l_idx)] = sub_cand
                        continue
            if self.circuit_breaker.state != "open":
                if self._enable_tier2_plain_fallback:
                    plain_payload = shield_text(
                        sub_state.normalized_body,
                        mode="free_plain",
                        protected_terms=self._effective_protected_terms(rep),
                        normalize=False,
                        ignore_case=sub_state.was_all_caps,
                        bucket=rep.bucket,
                        custom_tags=self.custom_tags,
                    )
                    tier2_slots.append((g_idx, l_idx, rep, raw_line, sub_state, plain_payload))
                else:
                    tier3_slots.append((g_idx, l_idx, rep, raw_line, sub_state))

        if tier2_slots:
            tier2_raw = await self._translate_texts(
                [p.masked_text for _, _, _, _, _, p in tier2_slots],
                fmt="text",
                stats=stats,
            )
            for (g_idx, l_idx, rep, raw_line, sub_state, plain_payload), raw_mt in zip(
                tier2_slots, tier2_raw
            ):
                if raw_mt is not None and _all_dummy_names_preserved(
                    raw_mt, plain_payload.name_map
                ):
                    unshielded = unshield_text(raw_mt, plain_payload, restore_norm=False)
                    if _has_alnum_translation_body(raw_mt, unshielded, sub_state):
                        sub_cand = restore_normalization(unshielded, sub_state)
                        if validate_translation(raw_line, sub_cand, bucket=rep.bucket).valid:
                            stats["fallback_tier2"] += 1
                            rebuilt_lines[(g_idx, l_idx)] = sub_cand
                            continue
                if self.circuit_breaker.state != "open":
                    tier3_slots.append((g_idx, l_idx, rep, raw_line, sub_state))

        for g_idx, l_idx, rep, raw_line, sub_state in tier3_slots:
            if self.circuit_breaker.state == "open":
                break
            sub_item = TranslationItem(
                unit_id=f"{rep.unit_id}#L{l_idx}",
                file_name=rep.file_name,
                bucket=rep.bucket,
                source_text=raw_line,
                speaker=rep.speaker,
                speaker_style=rep.speaker_style,
                protected_terms=rep.protected_terms,
            )
            tier3_res, _ = await self._try_tier3_per_segment(sub_item, sub_state, stats)
            if tier3_res is not None:
                rebuilt_lines[(g_idx, l_idx)] = tier3_res.translated_text

        for g_idx, g_key in enumerate(group_keys):
            sub_entries = plan[g_idx]
            all_ok = True
            joined_parts: list[str] = []
            for l_idx, (raw_line, sub_state, _) in enumerate(sub_entries):
                if sub_state is None:
                    joined_parts.append(raw_line)
                elif (g_idx, l_idx) in rebuilt_lines:
                    cleaned_line = _strip_spurious_subline_quotes(
                        raw_line,
                        rebuilt_lines[(g_idx, l_idx)],
                    )
                    joined_parts.append(cleaned_line)
                else:
                    all_ok = False
                    break

            for member in multiline_groups[g_key]:
                member_state = states_by_unit[member.unit_id]
                if all_ok:
                    joined_body = "\n".join(joined_parts)
                    candidate = restore_normalization(
                        joined_body,
                        member_state,
                        postedit_fn=lambda body, cur=member, st=member_state: (
                            self._finalize_candidate(cur, body, state=st)
                        ),
                    )
                    validation = validate_translation(
                        member.source_text,
                        candidate,
                        bucket=member.bucket,
                    )
                    if validation.valid:
                        results_by_unit[member.unit_id] = TranslatedItemResult(
                            unit_id=member.unit_id,
                            source_text=member.source_text,
                            translated_text=candidate,
                            origin="draft_mt",
                        )
                        emit_prog(1, member.file_name)
                        continue
                    issues = validation.issues
                else:
                    issues = (
                        ValidationIssue(
                            layer=1,
                            code="empty_translation_body",
                            message="Multiline sub-line translation failed",
                        ),
                    )
                results_by_unit[member.unit_id] = TranslatedItemResult(
                    unit_id=member.unit_id,
                    source_text=member.source_text,
                    translated_text=member.source_text,
                    origin="draft_mt",
                    qa_flags=("quarantined_fallback_en",),
                    quarantined=True,
                    issues=issues,
                )
                emit_prog(1, member.file_name)

    async def translate_batch(
        self,
        items: Sequence[TranslationItem],
        *,
        on_progress: Callable[[int, str], None] | None = None,
    ) -> BatchTranslationResult:
        """Translate items via cache, short-phrase bypass, upstream MT, and fallback tiers."""

        def _emit_prog(delta: int, fname: str) -> None:
            if on_progress is not None and delta > 0:
                on_progress(delta, fname)

        stats: dict[str, int] = {
            "short_phrase_hits": 0,
            "cache_hits": 0,
            "api_calls": 0,
            "fallback_tier2": 0,
            "fallback_tier3": 0,
            "rate_limit_retries": 0,
            "quarantined": 0,
        }
        results_by_unit: dict[str, TranslatedItemResult] = {}
        short_phrase_items: list[TranslationItem] = []
        nonverbal_items: list[TranslationItem] = []
        dedup_groups: dict[tuple[str, str, str, tuple[str, ...]], list[TranslationItem]] = {}
        multiline_groups: dict[tuple[str, str, str, tuple[str, ...]], list[TranslationItem]] = {}
        states_by_unit: dict[str, NormalizationState] = {}

        non_noise: list[tuple[TranslationItem, NormalizationState, str]] = []
        skip_count = 0
        last_skip_file = ""
        for item in items:
            state = normalize_for_translation(
                item.source_text, bucket=item.bucket, custom_tags=self.custom_tags
            )
            states_by_unit[item.unit_id] = state
            if state.skip_translation:
                results_by_unit[item.unit_id] = TranslatedItemResult(
                    unit_id=item.unit_id,
                    source_text=item.source_text,
                    translated_text=item.source_text,
                    origin="draft_mt",
                )
                skip_count += 1
                last_skip_file = item.file_name
            else:
                non_noise.append((item, state, self._build_key(item, self._primary_shield_mode)))
        _emit_prog(skip_count, last_skip_file)

        batch_cached: dict[str, CacheEntry] = {}
        if self.cache is not None and non_noise:
            batch_cached = self.cache.get_translations_batch([k for _, _, k in non_noise])

        tm_memo: dict[tuple[str, str], CacheEntry | None] = {}
        instant_count = 0
        last_instant_file = ""
        for item, state, cache_key in non_noise:
            if self.cache is not None:
                cached = batch_cached.get(cache_key)
                if cached is None:
                    tm_key = (hash_source_text(item.source_text), item.bucket)
                    if tm_key not in tm_memo:
                        tm_memo[tm_key] = self.cache.lookup_human_tm(*tm_key)
                    cached = tm_memo[tm_key]
                if cached is not None and cached.origin == "draft_mt":
                    cached_val = validate_translation(
                        item.source_text,
                        cached.translated_text,
                        bucket=item.bucket,
                    )
                    cached_body = normalize_for_translation(
                        cached.translated_text,
                        bucket=item.bucket,
                    ).normalized_body
                    if not cached_val.valid or _has_partial_english_first_sentence(
                        state,
                        cached_body,
                        self._effective_protected_terms(item),
                    ):
                        cached = None
                if cached is not None:
                    stats["cache_hits"] += 1
                    results_by_unit[item.unit_id] = TranslatedItemResult(
                        unit_id=item.unit_id,
                        source_text=item.source_text,
                        translated_text=cached.translated_text,
                        origin=cached.origin,
                        qa_flags=cached.qa_flags,
                        from_cache=True,
                    )
                    instant_count += 1
                    last_instant_file = item.file_name
                    continue

            static_hit = self.short_phrases.lookup(
                state.normalized_body,
                item.bucket,
                custom_tags=self.custom_tags,
            )
            if (
                static_hit is not None
                and (
                    item.speaker.strip().upper() == "NARRATOR"
                    or item.bucket.strip().upper() in _NEUTRAL_SHORT_PHRASE_BUCKETS
                )
                and _CASUAL_SHORT_PHRASE_RE.search(static_hit) is not None
            ):
                static_hit = None
            if static_hit is not None:
                final_static = restore_normalization(
                    static_hit,
                    state,
                    postedit_fn=lambda body, cur=item, st=state: self._finalize_candidate(
                        cur, body, state=st
                    ),
                )
                stats["short_phrase_hits"] += 1
                short_phrase_items.append(item)
                results_by_unit[item.unit_id] = TranslatedItemResult(
                    unit_id=item.unit_id,
                    source_text=item.source_text,
                    translated_text=final_static,
                    origin="draft_mt",
                    qa_flags=("short_phrase_dict",),
                )
                instant_count += 1
                last_instant_file = item.file_name
                continue

            if _is_nonverbal_onomatopoeia(state.normalized_body):
                nonverbal_items.append(item)
                results_by_unit[item.unit_id] = TranslatedItemResult(
                    unit_id=item.unit_id,
                    source_text=item.source_text,
                    translated_text=item.source_text,
                    origin="draft_mt",
                    qa_flags=("nonverbal_onomatopoeia",),
                )
                instant_count += 1
                last_instant_file = item.file_name
                continue

            if _is_expressive_vocalization(state.normalized_body):
                localized_vocal = self._localize_expressive_vocalization(item, state)
                if localized_vocal is not None:
                    nonverbal_items.append(item)
                    results_by_unit[item.unit_id] = TranslatedItemResult(
                        unit_id=item.unit_id,
                        source_text=item.source_text,
                        translated_text=localized_vocal,
                        origin="draft_mt",
                        qa_flags=("expressive_vocalization",),
                    )
                    instant_count += 1
                    last_instant_file = item.file_name
                    continue

            base_key = make_dedup_key(
                item.bucket,
                item.speaker,
                state.normalized_body,
                speaker_style=item.speaker_style,
            )
            terms_key = tuple(sorted(self._effective_protected_terms(item)))
            if "\n" in state.normalized_body:
                multiline_groups.setdefault((*base_key, terms_key), []).append(item)
            else:
                dedup_groups.setdefault((*base_key, terms_key), []).append(item)

        _emit_prog(instant_count, last_instant_file)

        if multiline_groups:
            await self._translate_multiline_groups(
                multiline_groups,
                states_by_unit=states_by_unit,
                results_by_unit=results_by_unit,
                stats=stats,
                emit_prog=_emit_prog,
            )

        unique_reps = [group[0] for group in dedup_groups.values()]
        tier1_payloads: list[ShieldedPayload] = [
            shield_text(
                states_by_unit[rep.unit_id].normalized_body,
                mode=self._primary_shield_mode,
                protected_terms=self._effective_protected_terms(rep),
                normalize=False,
                ignore_case=states_by_unit[rep.unit_id].was_all_caps,
                bucket=rep.bucket,
                custom_tags=self.custom_tags,
            )
            for rep in unique_reps
        ]
        tier1_raw = await self._translate_texts(
            [p.masked_text for p in tier1_payloads],
            fmt=self._primary_translate_fmt,
            stats=stats,
        )

        tier2_pending: list[
            tuple[TranslationItem, ShieldedPayload, tuple[ValidationIssue, ...]]
        ] = []
        tier3_pending: list[tuple[TranslationItem, tuple[ValidationIssue, ...]]] = []
        dedup_keys = list(dedup_groups.keys())

        for d_key, payload, raw_mt in zip(dedup_keys, tier1_payloads, tier1_raw):
            if raw_mt is not None and _all_dummy_names_preserved(raw_mt, payload.name_map):
                unshielded_body = unshield_text(raw_mt, payload, restore_norm=False)
            else:
                unshielded_body = None
            for member in dedup_groups[d_key]:
                member_state = states_by_unit[member.unit_id]
                last_issues: tuple[ValidationIssue, ...] = ()
                if unshielded_body is not None:
                    if not _has_alnum_translation_body(raw_mt, unshielded_body, member_state):
                        last_issues = (
                            ValidationIssue(
                                layer=1,
                                code="empty_translation_body",
                                message="Tier 1 MT returned empty or non-alphanumeric body",
                            ),
                        )
                    elif _has_partial_english_first_sentence(
                        member_state,
                        unshielded_body,
                        self._effective_protected_terms(member),
                    ) or _has_partial_english_pause_clause(
                        member_state,
                        unshielded_body,
                        self._effective_protected_terms(member),
                    ):
                        last_issues = (
                            ValidationIssue(
                                layer=1,
                                code="partial_english_first_sentence",
                                message="Tier 1 MT left first English sentence untranslated",
                            ),
                        )
                    else:
                        candidate = restore_normalization(
                            unshielded_body,
                            member_state,
                            postedit_fn=lambda body, cur=member, st=member_state: (
                                self._finalize_candidate(cur, body, state=st)
                            ),
                        )
                        validation = validate_translation(
                            member.source_text,
                            candidate,
                            bucket=member.bucket,
                        )
                        if validation.valid:
                            results_by_unit[member.unit_id] = TranslatedItemResult(
                                unit_id=member.unit_id,
                                source_text=member.source_text,
                                translated_text=candidate,
                                origin="draft_mt",
                            )
                            _emit_prog(1, member.file_name)
                            continue
                        last_issues = validation.issues

                if self.circuit_breaker.state != "open":
                    if self._enable_tier2_plain_fallback:
                        plain_payload = shield_text(
                            member_state.normalized_body,
                            mode="free_plain",
                            protected_terms=self._effective_protected_terms(member),
                            normalize=False,
                            ignore_case=member_state.was_all_caps,
                            bucket=member.bucket,
                            custom_tags=self.custom_tags,
                        )
                        tier2_pending.append((member, plain_payload, last_issues))
                    else:
                        tier3_pending.append((member, last_issues))
                else:
                    results_by_unit[member.unit_id] = TranslatedItemResult(
                        unit_id=member.unit_id,
                        source_text=member.source_text,
                        translated_text=member.source_text,
                        origin="draft_mt",
                        qa_flags=("quarantined_fallback_en",),
                        quarantined=True,
                        issues=last_issues,
                    )
                    _emit_prog(1, member.file_name)

        if tier2_pending:
            tier2_raw = await self._translate_texts(
                [p.masked_text for _, p, _ in tier2_pending],
                fmt="text",
                stats=stats,
            )
            for (member, plain_payload, prev_issues), raw_mt in zip(tier2_pending, tier2_raw):
                last_issues = prev_issues
                if raw_mt is not None and _all_dummy_names_preserved(
                    raw_mt, plain_payload.name_map
                ):
                    unshielded_body = unshield_text(raw_mt, plain_payload, restore_norm=False)
                    member_state = states_by_unit[member.unit_id]
                    if not _has_alnum_translation_body(raw_mt, unshielded_body, member_state):
                        last_issues = (
                            ValidationIssue(
                                layer=1,
                                code="empty_translation_body",
                                message="Tier 2 MT returned empty or non-alphanumeric body",
                            ),
                        )
                    elif _has_partial_english_first_sentence(
                        member_state,
                        unshielded_body,
                        self._effective_protected_terms(member),
                    ) or _has_partial_english_pause_clause(
                        member_state,
                        unshielded_body,
                        self._effective_protected_terms(member),
                    ):
                        last_issues = (
                            ValidationIssue(
                                layer=1,
                                code="partial_english_first_sentence",
                                message="Tier 2 MT left first English sentence untranslated",
                            ),
                        )
                    else:
                        candidate = restore_normalization(
                            unshielded_body,
                            member_state,
                            postedit_fn=lambda body, cur=member, st=member_state: (
                                self._finalize_candidate(cur, body, state=st)
                            ),
                        )
                        validation = validate_translation(
                            member.source_text,
                            candidate,
                            bucket=member.bucket,
                        )
                        if validation.valid:
                            stats["fallback_tier2"] += 1
                            results_by_unit[member.unit_id] = TranslatedItemResult(
                                unit_id=member.unit_id,
                                source_text=member.source_text,
                                translated_text=candidate,
                                origin="draft_mt",
                                qa_flags=("fallback_free_plain",),
                            )
                            _emit_prog(1, member.file_name)
                            continue
                        last_issues = validation.issues

                tier3_pending.append((member, last_issues))

        for member, last_issues in tier3_pending:
            tier3_res: TranslatedItemResult | None = None
            if self.circuit_breaker.state != "open":
                tier3_res, tier3_issues = await self._try_tier3_per_segment(
                    member,
                    states_by_unit[member.unit_id],
                    stats,
                )
                if tier3_issues:
                    last_issues = tier3_issues
            if tier3_res is not None:
                results_by_unit[member.unit_id] = tier3_res
            else:
                results_by_unit[member.unit_id] = TranslatedItemResult(
                    unit_id=member.unit_id,
                    source_text=member.source_text,
                    translated_text=member.source_text,
                    origin="draft_mt",
                    qa_flags=("quarantined_fallback_en",),
                    quarantined=True,
                    issues=last_issues,
                )
            _emit_prog(1, member.file_name)

        new_cache_entries: list[CacheEntry] = []
        for sp_item in (*short_phrase_items, *nonverbal_items):
            if self.cache is not None:
                sp_res = results_by_unit[sp_item.unit_id]
                new_cache_entries.append(
                    CacheEntry(
                        cache_key=self._build_key(sp_item, self._primary_shield_mode),
                        source_hash=hash_source_text(sp_item.source_text),
                        context_bucket=sp_item.bucket,
                        speaker_id=sp_item.speaker,
                        mode=self._primary_shield_mode,
                        provider=self.provider_name,
                        model_id=self.model_id,
                        source_text=sp_item.source_text,
                        translated_text=sp_res.translated_text,
                        origin="draft_mt",
                        qa_flags=sp_res.qa_flags,
                    )
                )
        for group in (*dedup_groups.values(), *multiline_groups.values()):
            for member in group:
                member_res = results_by_unit[member.unit_id]
                if member_res.quarantined:
                    stats["quarantined"] += 1
                elif self.cache is not None:
                    new_cache_entries.append(
                        CacheEntry(
                            cache_key=self._build_key(member, self._primary_shield_mode),
                            source_hash=hash_source_text(member.source_text),
                            context_bucket=member.bucket,
                            speaker_id=member.speaker,
                            mode=self._primary_shield_mode,
                            provider=self.provider_name,
                            model_id=self.model_id,
                            source_text=member.source_text,
                            translated_text=member_res.translated_text,
                            origin="draft_mt",
                            qa_flags=member_res.qa_flags,
                        )
                    )

        if self.cache is not None and new_cache_entries:
            async with self.cache.async_writer() as writer:
                await writer.upsert_translations(new_cache_entries)

        ordered = tuple(results_by_unit[item.unit_id] for item in items)
        return BatchTranslationResult(results=ordered, stats=stats)


class FreeGoogleTranslator(BaseFreeTranslator):
    """Mode 1 Free Draft EN->ID backend using clients5 POST + gtx fallback."""

    provider_name = "google_free"
    model_id = "clients5+gtx"
    _primary_shield_mode: ShieldMode = "free_html"
    _primary_translate_fmt: Literal["html", "text"] = "html"
    _enable_tier2_plain_fallback: bool = True

    def __init__(
        self,
        *,
        cache: TranslationCache | None = None,
        client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        post_editor: PostEditor | None = None,
        short_phrases_path: Path | None = None,
        circuit_breaker: CircuitBreaker | None = None,
        rate_limiter: AsyncRateLimiter | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
        rng: Callable[[], float] = random.random,
        max_batch_chars: int = 2000,
        max_batch_items: int = 25,
        max_rate_limit_retries: int = 1,
        prompt_ver: str | None = None,
        glossary_hash: str = "none",
        glossary_keep_terms: Sequence[str] = (),
        pronoun_matrix_hash: str = "none",
        style_guide_hash: str = "none",
        style_profile: GameStyleProfile | None = None,
        request_timeout: float = 10.0,
        telemetry: BackendTelemetry | None = None,
        custom_tags: Sequence[str] = (),
    ) -> None:
        super().__init__(
            cache=cache,
            post_editor=post_editor,
            short_phrases_path=short_phrases_path,
            circuit_breaker=circuit_breaker,
            sleep_fn=sleep_fn,
            clock=clock,
            rng=rng,
            max_batch_chars=max_batch_chars,
            max_batch_items=max_batch_items,
            prompt_ver=prompt_ver,
            glossary_hash=glossary_hash,
            glossary_keep_terms=glossary_keep_terms,
            pronoun_matrix_hash=pronoun_matrix_hash,
            style_guide_hash=style_guide_hash,
            style_profile=style_profile,
            telemetry=telemetry,
            custom_tags=custom_tags,
        )
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            transport=transport,
            timeout=request_timeout,
            headers={"User-Agent": "Mozilla/5.0"},
        )
        self._gtx_circuit_breaker = CircuitBreaker(
            failure_threshold=self.circuit_breaker.failure_threshold,
            cooldown_seconds=self.circuit_breaker.cooldown_seconds,
            jitter_ratio=self.circuit_breaker.jitter_ratio,
            clock=clock,
            rng=rng,
        )
        self.rate_limiter = rate_limiter or AsyncRateLimiter(
            sleep_fn=sleep_fn,
            clock=clock,
            rng=rng,
            on_wait=self._record_pacer_wait,
        )
        self.max_rate_limit_retries = max(0, max_rate_limit_retries)

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def _post_clients5(
        self,
        texts: Sequence[str],
        *,
        fmt: Literal["html", "text"],
        stats: dict[str, int],
    ) -> list[str]:
        query_params = {
            "client": "dict-chrome-ex",
            "sl": "en",
            "tl": "id",
            "format": fmt,
        }
        encoded_body = urlencode([("q", q) for q in texts]).encode("utf-8")
        form_headers = {"Content-Type": "application/x-www-form-urlencoded"}

        for attempt in range(self.max_rate_limit_retries + 1):
            self.circuit_breaker.ensure_closed()
            async with self.rate_limiter:
                stats["api_calls"] = stats.get("api_calls", 0) + 1
                self.telemetry.requests_count += 1
                net_start = self._clock()
                try:
                    resp = await self._client.post(
                        CLIENTS5_URL,
                        params=query_params,
                        content=encoded_body,
                        headers=form_headers,
                    )
                except httpx.HTTPError as exc:
                    raise TranslationBackendError(f"clients5 network error: {exc}") from exc
                finally:
                    self.telemetry.api_network_seconds += max(0.0, self._clock() - net_start)

            if resp.status_code in _RATE_LIMIT_STATUSES:
                if resp.status_code == 429:
                    self.telemetry.rate_limit_429_count += 1
                self.circuit_breaker.record_failure()
                if self.circuit_breaker.state == "open" or attempt >= self.max_rate_limit_retries:
                    raise TranslationBackendError(
                        f"Rate limited by clients5 (HTTP {resp.status_code})",
                        status_code=resp.status_code,
                        retryable=True,
                    )
                stats["rate_limit_retries"] = stats.get("rate_limit_retries", 0) + 1
                backoff = min(8.0, 1.0 * (2**attempt)) + 0.25 * self._rng()
                self.telemetry.retry_count += 1
                self.telemetry.retry_backoff_seconds += backoff
                if self.telemetry.on_rate_limit is not None:
                    self.telemetry.on_rate_limit(resp.status_code, backoff, None)
                await self._sleep_fn(backoff)
                continue

            if resp.status_code in _BISECT_STATUSES:
                raise _NeedsBisectionError()

            if resp.status_code >= 500 or resp.status_code != 200:
                raise TranslationBackendError(
                    f"clients5 HTTP {resp.status_code}",
                    status_code=resp.status_code,
                )

            try:
                decoded = _decode_clients5_payload(
                    resp.json(),
                    len(texts),
                    unescape=(fmt == "text"),
                )
            except ValueError:
                decoded = None
            if decoded is None:
                raise _NeedsBisectionError()

            self.circuit_breaker.record_success()
            return decoded

        raise TranslationBackendError("Exhausted clients5 retries", retryable=True)

    async def _get_gtx_singleton(
        self,
        text: str,
        *,
        fmt: Literal["html", "text"],
        stats: dict[str, int],
    ) -> str:
        params = {
            "client": "gtx",
            "sl": "en",
            "tl": "id",
            "dt": "t",
            "q": text,
        }
        for attempt in range(self.max_rate_limit_retries + 1):
            self.circuit_breaker.ensure_closed()
            self._gtx_circuit_breaker.ensure_closed()
            async with self.rate_limiter:
                stats["api_calls"] = stats.get("api_calls", 0) + 1
                self.telemetry.requests_count += 1
                net_start = self._clock()
                try:
                    resp = await self._client.get(GTX_URL, params=params)
                except httpx.HTTPError as exc:
                    raise TranslationBackendError(f"gtx network error: {exc}") from exc
                finally:
                    self.telemetry.api_network_seconds += max(0.0, self._clock() - net_start)

            if resp.status_code in _RATE_LIMIT_STATUSES:
                if resp.status_code == 429:
                    self.telemetry.rate_limit_429_count += 1
                self._gtx_circuit_breaker.record_failure()
                if (
                    self._gtx_circuit_breaker.state == "open"
                    or attempt >= self.max_rate_limit_retries
                ):
                    raise TranslationBackendError(
                        f"Rate limited by gtx (HTTP {resp.status_code})",
                        status_code=resp.status_code,
                        retryable=True,
                    )
                stats["rate_limit_retries"] = stats.get("rate_limit_retries", 0) + 1
                backoff = min(8.0, 1.0 * (2**attempt)) + 0.25 * self._rng()
                self.telemetry.retry_count += 1
                self.telemetry.retry_backoff_seconds += backoff
                if self.telemetry.on_rate_limit is not None:
                    self.telemetry.on_rate_limit(resp.status_code, backoff, None)
                await self._sleep_fn(backoff)
                continue

            if resp.status_code != 200:
                raise TranslationBackendError(
                    f"gtx HTTP {resp.status_code}",
                    status_code=resp.status_code,
                )

            try:
                decoded = _decode_gtx_payload(resp.json(), unescape=(fmt == "text"))
            except ValueError:
                decoded = None
            if decoded is None:
                raise TranslationBackendError("Malformed gtx response payload")

            self._gtx_circuit_breaker.record_success()
            return decoded

        raise TranslationBackendError("Exhausted gtx retries", retryable=True)

    async def _fallback_chunk_to_gtx(
        self,
        chunk: Sequence[str],
        *,
        fmt: Literal["html", "text"],
        stats: dict[str, int],
    ) -> list[str | None]:
        outs: list[str | None] = []
        for idx, text in enumerate(chunk):
            try:
                outs.append(await self._get_gtx_singleton(text, fmt=fmt, stats=stats))
            except (CircuitBreakerOpenError, TranslationBackendError) as exc:
                if self.circuit_breaker.state == "open":
                    raise
                if (
                    isinstance(exc, CircuitBreakerOpenError)
                    or self._gtx_circuit_breaker.state == "open"
                ):
                    outs.extend([None] * (len(chunk) - idx))
                    break
                outs.append(None)
        return outs

    async def _translate_chunk(
        self,
        chunk: list[str],
        *,
        fmt: Literal["html", "text"],
        stats: dict[str, int],
    ) -> list[str | None]:
        try:
            return list(await self._post_clients5(chunk, fmt=fmt, stats=stats))
        except _NeedsBisectionError:
            if len(chunk) > 1:
                mid = len(chunk) // 2
                left = await self._translate_chunk(chunk[:mid], fmt=fmt, stats=stats)
                right = await self._translate_chunk(chunk[mid:], fmt=fmt, stats=stats)
                return left + right
            return await self._fallback_chunk_to_gtx(chunk, fmt=fmt, stats=stats)
        except TranslationBackendError as exc:
            if exc.status_code in _RATE_LIMIT_STATUSES:
                raise
            # Non-rate-limit upstream errors (e.g. 5xx) go directly to gtx per item.
            return await self._fallback_chunk_to_gtx(chunk, fmt=fmt, stats=stats)

    async def _translate_texts(
        self,
        texts: Sequence[str],
        *,
        fmt: Literal["html", "text"],
        stats: dict[str, int],
    ) -> list[str | None]:
        """Translate a sequence of masked strings; returns None on items blocked by errors."""
        if not texts:
            return []
        outputs: list[str | None] = [None] * len(texts)
        chunks = _chunk_by_char_budget(
            texts,
            max_chars=self.max_batch_chars,
            max_items=self.max_batch_items,
        )
        chunk_offsets: list[tuple[int, list[str]]] = []
        offset = 0
        for chunk in chunks:
            chunk_offsets.append((offset, chunk))
            offset += len(chunk)

        max_workers = max(1, getattr(self.rate_limiter, "max_concurrency", 1))
        semaphore = asyncio.Semaphore(max_workers)

        async def _run_chunk(start_offset: int, chunk: list[str]) -> None:
            async with semaphore:
                if self.circuit_breaker.state == "open":
                    return
                try:
                    translated_chunk = await self._translate_chunk(chunk, fmt=fmt, stats=stats)
                except (CircuitBreakerOpenError, TranslationBackendError):
                    return
                for idx, val in enumerate(translated_chunk):
                    outputs[start_offset + idx] = val

        await gather_or_cancel(
            [_run_chunk(start_offset, chunk) for start_offset, chunk in chunk_offsets]
        )
        return outputs
