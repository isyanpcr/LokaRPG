"""Free Google Translate (clients5 POST + gtx fallback) EN->ID backend."""

from __future__ import annotations

import asyncio
import email.utils
import hashlib
import html
import json
import math
import random
import re
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path
from typing import Any, Literal, Self
from urllib.parse import urlencode

import httpx

from lokarpg._paths import EN_ID_DATA_DIR, get_data_dir
from lokarpg.core.cache import TranslationCache, build_cache_key, hash_source_text
from lokarpg.core.models import (
    BatchTranslationResult,
    CacheEntry,
    EscapeToken,
    GameStyleProfile,
    GlossaryTerm,
    JpEntityMode,
    NormalizationState,
    ShieldedPayload,
    ShieldMode,
    TranslatedItemResult,
    TranslationItem,
    UnitBucket,
    ValidationIssue,
    _build_jp_term_replacements,
    apply_jp_entity_prereplace,
    is_active_keep_glossary_term,
    is_exempt_keep_category,
    release_jp_compound_terms,
)
from lokarpg.core.qa import (
    _EN_STOPWORDS,
    _ID_STOPWORDS,
    _LOANWORDS,
    is_strict_en_passthrough,
)
from lokarpg.core.script_detect import _JP_SCRIPT_RE, has_translatable_script
from lokarpg.core.shield import (
    STAT_ACRONYMS,
    _protect_urls_and_domains,
    is_common_english_term,
    is_expressive_vocalization,
    make_dedup_key,
    needs_ja_mv_battle_leading_space,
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
    normalize_jp_ellipsis_runs_preserving_urls,
)
from lokarpg.l10n.ja_id.romanize import expand_jp_actor_name_entries, romanize_katakana
from lokarpg.translators._http import read_capped_response as _read_capped_response
from lokarpg.translators.base import (
    AsyncRateLimiter,
    BackendTelemetry,
    CircuitBreaker,
    CircuitBreakerOpenError,
    TranslationBackendError,
    gather_or_cancel,
    sleep_cancelable,
)

DEFAULT_SHORT_PHRASES_PATH = EN_ID_DATA_DIR / "short_phrases_id.json"
CLIENTS5_URL = "https://clients5.google.com/translate_a/t"
GTX_URL = "https://translate.googleapis.com/translate_a/single"
_MAX_FREE_RESPONSE_BYTES = 4 * 1024 * 1024


def _is_html_or_captcha_response(resp: httpx.Response, body: bytes) -> bool:
    ctype = (resp.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if ctype in ("text/html", "application/xhtml+xml"):
        return True
    head = body.lstrip()[:512].lower()
    if head.startswith((b"<!doctype html", b"<html", b"<?xml")):
        return True
    return b"recaptcha" in head or b"g-recaptcha" in head


_RATE_LIMIT_STATUSES = frozenset({302, 403, 429, 503})
_TRANSIENT_FREE_STATUSES = frozenset({408, 500, 502, 504})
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


_ID_CLITIC_SUFFIX_PAT = r"(?=(?:[-']?(?:nya|ku|mu|kah|lah|tah|pun))?(?!\w))"


def _all_dummy_names_preserved(
    raw_mt: str,
    name_map: Mapping[str, str],
    source_masked: str | None = None,
) -> bool:
    """Return True when every masked dummy name still appears at expected count in MT."""
    if not name_map:
        return True
    for dummy in name_map:
        pat = re.compile(rf"\b{re.escape(dummy)}{_ID_CLITIC_SUFFIX_PAT}", re.IGNORECASE)
        if source_masked is not None:
            expected = len(pat.findall(source_masked))
            if expected > 0 and len(pat.findall(raw_mt)) < expected:
                return False
        elif pat.search(raw_mt) is None:
            return False
    return True


def _capitalize_jp_speaker_label(text: str) -> str:
    """Capitalize the first ASCII letter in plain text on each line of a JP speaker box."""
    parts: list[str] = []
    done = False
    for tok in tokenize_mv_escapes(text):
        if tok.kind == "TEXT":
            segs = tok.raw.split("\n")
            out_segs: list[str] = []
            for seg_idx, seg in enumerate(segs):
                if seg_idx > 0:
                    done = False
                if not done:
                    for idx, ch in enumerate(seg):
                        if ch.isalpha():
                            if ch.islower():
                                seg = f"{seg[:idx]}{ch.upper()}{seg[idx + 1 :]}"
                            done = True
                            break
                out_segs.append(seg)
            parts.append("\n".join(out_segs))
        else:
            parts.append(tok.raw)
    return "".join(parts)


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
    *,
    source_lang: str = "en",
) -> bool:
    """Return False when translatable source yielded an empty or punctuation-only MT body."""
    if state.skip_translation:
        return True
    if not has_translatable_script(_plain_text_of(state.normalized_body), source_lang):
        return True
    if raw_mt is None or not (
        _ALNUM_RE.search(raw_mt) or (source_lang == "ja" and has_translatable_script(raw_mt, "ja"))
    ):
        return False
    if unshielded_body is None:
        return False
    plain_body = _plain_text_of(unshielded_body)
    return _ALNUM_RE.search(plain_body) is not None or (
        source_lang == "ja" and has_translatable_script(plain_body, "ja")
    )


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


_JA_TERMINAL_PUNCT_TRANS = str.maketrans({"。": ".", "！": "!", "？": "?"})
_JA_ELLIPSIS_RUN_RE = re.compile(r"(?:\u2026+|\u30fb{3,}|\u00b7{3,}|。{3,})")
_UNICODE_ELLIPSIS_RE = re.compile(r"(?:\u2026+|\u30fb{3,})")
_OPEN_TAG_NAME_RE = re.compile(r"<([A-Za-z][A-Za-z0-9_-]*)(?=[\s>/])")


def _normalize_jp_skipped_ellipsis(text: str) -> str:
    """Normalize skipped JP ellipsis-only units while leaving non-ellipsis units verbatim."""
    if not text or _JA_ELLIPSIS_RUN_RE.search(text) is None:
        return text
    if "\\" not in text and "\uff3c" not in text:
        return _JA_ELLIPSIS_RUN_RE.sub("...", text).translate(_JA_TERMINAL_PUNCT_TRANS)
    return "".join(
        _JA_ELLIPSIS_RUN_RE.sub("...", tok.raw).translate(_JA_TERMINAL_PUNCT_TRANS)
        if tok.kind == "TEXT"
        else tok.raw
        for tok in tokenize_mv_escapes(text)
    )


def seed_free_ja_actor_profile(
    style_profile: GameStyleProfile | None,
    actor_names: Sequence[str],
    *,
    source_lang: str = "en",
    game_title: str = "",
) -> tuple[GameStyleProfile | None, tuple[str, ...]]:
    """Seed deterministic katakana actor romanizations and list unromanizable kanji actors."""
    if source_lang != "ja" or not actor_names:
        return style_profile, ()
    glossary = dict(style_profile.glossary) if style_profile is not None else {}
    existing_cf = {k.strip().casefold() for k in glossary if k.strip()}
    added_any = False
    unlocked: list[str] = []
    unlocked_cf: set[str] = set()

    for raw_actor in actor_names:
        raw_clean = raw_actor.strip()
        if not raw_clean:
            continue
        for key, latin in expand_jp_actor_name_entries(raw_clean).items():
            key_cf = key.casefold()
            if key_cf in existing_cf:
                continue
            if latin is not None:
                glossary[key] = GlossaryTerm(
                    target=latin,
                    mode="translate",
                    confidence="high",
                    category="Actors",
                )
                existing_cf.add(key_cf)
                added_any = True
            elif key_cf not in unlocked_cf:
                unlocked.append(key)
                unlocked_cf.add(key_cf)
        raw_cf = raw_clean.casefold()
        if (
            raw_cf not in existing_cf
            and raw_cf not in unlocked_cf
            and romanize_katakana(raw_clean) is None
        ):
            unlocked.append(raw_clean)
            unlocked_cf.add(raw_cf)

    if not added_any:
        return style_profile, tuple(unlocked)
    if style_profile is None:
        return (
            GameStyleProfile(
                game_title=game_title,
                genre_and_tone="Netral",
                glossary=glossary,
            ),
            tuple(unlocked),
        )
    return style_profile.model_copy(update={"glossary": glossary}), tuple(unlocked)


def fold_unlocked_actors_into_rules_hash(
    base_hash: str,
    unlocked_actor_terms: Sequence[str],
) -> str:
    """Fold unlocked free-mode kanji actor names into cache hash to avoid stale JP echoes."""
    cleaned = sorted({t.strip().casefold() for t in unlocked_actor_terms if t and t.strip()})
    if not cleaned:
        return base_hash
    payload = f"{base_hash}:unlocked:{'|'.join(cleaned)}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _split_trailing_wrapper(text: str, *, source_lang: str = "en") -> tuple[str, str]:
    """Peel trailing spaces, closing quotes/brackets, and trailing MV escapes."""
    closing_chars = "\"'”’)]「」『』" if source_lang == "ja" else "\"'”’)]"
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
        while idx > 0 and (raw[idx - 1].isspace() or raw[idx - 1] in closing_chars):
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
    source_lang: str = "en",
) -> str:
    """Conservatively strip spurious MT period or restore missing source terminal punctuation."""
    if not source_text or not translated_text:
        return translated_text
    src_core, _ = _split_trailing_wrapper(source_text, source_lang=source_lang)
    dst_core, dst_wrapper = _split_trailing_wrapper(translated_text)
    if not src_core or not dst_core:
        return translated_text

    # Normalize Unicode/JP ellipsis runs so recovery never re-injects raw '…' post-PostEditor.
    if source_lang == "ja":
        src_core = _JA_ELLIPSIS_RUN_RE.sub("...", src_core).translate(_JA_TERMINAL_PUNCT_TRANS)
    else:
        src_core = _UNICODE_ELLIPSIS_RE.sub("...", src_core)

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


_OUTER_ANGLE_TAG_LEAD_RE = re.compile(r"^<(/?[A-Za-z][A-Za-z0-9_:\- ]{0,60})>([ \t\u3000]*)")
_OUTER_ANGLE_TAG_TRAIL_RE = re.compile(r"([ \t\u3000]*)<(/?[A-Za-z][A-Za-z0-9_:\- ]{0,60})>$")


class ShortPhraseDict:
    """Static EN->ID / JA->ID lookup table respecting context buckets with CI fallback."""

    def __init__(self, path: Path | None = None, *, source_lang: str = "en") -> None:
        dict_path = path or (get_data_dir(source_lang) / "short_phrases_id.json")
        raw_bytes = dict_path.read_bytes()
        normalized_bytes = raw_bytes.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        self.phrases_hash: str = hashlib.sha256(normalized_bytes).hexdigest()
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
                ws_len = len(rest) - len(rest.lstrip(" \t\u3000"))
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
                ws_stripped = rest.rstrip(" \t\u3000")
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
    max_encoded_bytes: int | None = None,
) -> list[list[str]]:
    chunks: list[list[str]] = []
    current: list[str] = []
    current_chars = 0
    current_bytes = 0

    for text in items:
        t_len = len(text)
        t_bytes = (
            len(urlencode([("q", text)]).encode("utf-8")) + 1
            if max_encoded_bytes is not None
            else 0
        )
        exceeds_bytes = (
            max_encoded_bytes is not None and current_bytes + t_bytes > max_encoded_bytes
        )
        if current and (
            current_chars + t_len > max_chars or len(current) >= max_items or exceeds_bytes
        ):
            chunks.append(current)
            current = [text]
            current_chars = t_len
            current_bytes = t_bytes
        else:
            current.append(text)
            current_chars += t_len
            current_bytes += t_bytes

    if current:
        chunks.append(current)
    return chunks


_JA_GTX_SPLIT_RE = re.compile(r"(?<=[。！？!?…\n])")
_GTX_MAX_URL_BYTES = 1900


def _is_ascii_word_char(ch: str) -> bool:
    return ch.isascii() and (ch.isalnum() or ch == "_")


def _find_atomic_tag_end(text: str, tag_start: int) -> int | None:
    gt = text.find(">", tag_start)
    if gt == -1:
        return None
    open_end = gt + 1
    tag_m = _OPEN_TAG_NAME_RE.match(text, tag_start, open_end) if text[gt - 1] != "/" else None
    if tag_m is not None:
        close_tag = f"</{tag_m.group(1)}>"
        close_pos = text.find(close_tag, open_end)
        if close_pos != -1:
            return close_pos + len(close_tag)
    return open_end


def _gtx_encoded_url_len(text: str, source_lang: str) -> int:
    query = urlencode(
        {
            "client": "gtx",
            "sl": source_lang,
            "tl": "id",
            "dt": "t",
            "q": text,
        }
    )
    return len(GTX_URL) + 1 + len(query)


def _split_ja_gtx_text(text: str, limit: int = 180) -> list[str]:
    """Split long Japanese text into <= limit char pieces without breaking tags or ASCII words."""
    if len(text) <= limit:
        return [text]
    parts = [p for p in _JA_GTX_SPLIT_RE.split(text) if p]
    chunks: list[str] = []
    current = ""
    for part in parts:
        if current and len(current) + len(part) > limit:
            chunks.append(current)
            current = ""
        if len(part) <= limit:
            current += part
            continue
        pos = 0
        while pos < len(part):
            end = min(len(part), pos + limit)
            if end < len(part):
                tag_adjusted = False
                lt = part.rfind("<", pos, end)
                if lt > pos:
                    if part.find(">", lt, end) == -1:
                        end = lt
                        tag_adjusted = True
                    elif part[lt + 1 : lt + 2] != "/":
                        atomic_end = _find_atomic_tag_end(part, lt)
                        if atomic_end is not None and atomic_end > end:
                            end = lt
                            tag_adjusted = True
                elif lt == pos:
                    atomic_end = _find_atomic_tag_end(part, pos)
                    if atomic_end is not None and atomic_end > end:
                        end = atomic_end
                        tag_adjusted = True

                if not tag_adjusted and end < len(part):
                    clause_cut = max(
                        part.rfind("、", pos + limit // 2, end),
                        part.rfind("，", pos + limit // 2, end),
                        part.rfind(" ", pos + limit // 2, end),
                    )
                    if clause_cut > pos:
                        end = clause_cut + 1

                if (
                    pos < end < len(part)
                    and _is_ascii_word_char(part[end - 1])
                    and _is_ascii_word_char(part[end])
                ):
                    tok_start = end
                    while tok_start > pos and _is_ascii_word_char(part[tok_start - 1]):
                        tok_start -= 1
                    if tok_start > pos:
                        end = tok_start
                    else:
                        tok_end = end
                        while tok_end < len(part) and _is_ascii_word_char(part[tok_end]):
                            tok_end += 1
                        end = tok_end
            chunks.append(part[pos:end])
            pos = end
    if current:
        chunks.append(current)
    return chunks or [text]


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
    segments: list[str] = []
    for seg in data[0]:
        if not isinstance(seg, list) or not seg:
            continue
        if isinstance(seg[0], str):
            segments.append(seg[0])
        elif seg[0] is None and len(seg) >= 2 and isinstance(seg[1], str) and seg[1].strip():
            return None
    if not segments:
        return None
    joined = "".join(segments)
    return html.unescape(joined) if unescape else joined


_MAX_RETRY_AFTER_SECONDS = 30.0


def _parse_retry_after_seconds(
    resp: httpx.Response,
    *,
    max_seconds: float = _MAX_RETRY_AFTER_SECONDS,
) -> float | None:
    """Parse HTTP Retry-After header (seconds or HTTP-date) with finite clamping."""
    retry_after = resp.headers.get("retry-after")
    if not retry_after:
        return None
    raw_hdr = retry_after.strip()
    try:
        val = float(raw_hdr)
        if not math.isfinite(val):
            return None
        return max(0.0, min(max_seconds, val))
    except ValueError:
        try:
            dt = email.utils.parsedate_to_datetime(raw_hdr)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            delta = (dt - datetime.now(UTC)).total_seconds()
            if not math.isfinite(delta):
                return None
            return max(0.0, min(max_seconds, delta))
        except (TypeError, ValueError, OverflowError):
            return None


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
        max_batch_chars: int | None = None,
        max_batch_items: int | None = None,
        prompt_ver: str | None = None,
        glossary_hash: str = "none",
        glossary_keep_terms: Sequence[str] = (),
        pronoun_matrix_hash: str = "none",
        style_guide_hash: str = "none",
        style_profile: GameStyleProfile | None = None,
        telemetry: BackendTelemetry | None = None,
        custom_tags: Sequence[str] = (),
        source_lang: str = "en",
        raise_on_breaker_exhausted: bool = False,
        unlocked_actor_terms: Sequence[str] = (),
        jp_entity_mode: JpEntityMode = "default",
        enable_mz_slug_macros: bool = True,
        cancel_event: asyncio.Event | None = None,
    ) -> None:
        self.source_lang = source_lang
        self.jp_entity_mode: JpEntityMode = jp_entity_mode
        self.enable_mz_slug_macros: bool = enable_mz_slug_macros
        self._cancel_event: asyncio.Event | None = cancel_event
        self.raise_on_breaker_exhausted = raise_on_breaker_exhausted
        self.cache = cache
        self.telemetry = telemetry or BackendTelemetry()
        self.post_editor = post_editor or PostEditor(source_lang=source_lang)
        self.short_phrases = ShortPhraseDict(short_phrases_path, source_lang=source_lang)
        self.circuit_breaker = circuit_breaker or CircuitBreaker(clock=clock, rng=rng)
        self._sleep_fn = sleep_fn
        self._clock = clock
        self._rng = rng
        default_chars = 650 if source_lang == "ja" else 2000
        default_items = 15 if source_lang == "ja" else 25
        self._max_encoded_bytes: int | None = 5500 if source_lang == "ja" else None
        self.max_batch_chars = max(1, default_chars if max_batch_chars is None else max_batch_chars)
        self.max_batch_items = max(1, default_items if max_batch_items is None else max_batch_items)
        if prompt_ver is None:
            rules_fp = hashlib.sha256(
                f"{self.post_editor.rules_hash}:{self.short_phrases.phrases_hash}".encode()
            ).hexdigest()
            self.prompt_ver = f"v1:{rules_fp}"
        else:
            self.prompt_ver = prompt_ver
        self.glossary_hash = glossary_hash
        exempt_keep_cf: set[str] = (
            {
                raw_k.strip().casefold()
                for raw_k, entry in style_profile.glossary.items()
                if is_active_keep_glossary_term(entry, source_lang)
                and is_exempt_keep_category(entry.category)
                and raw_k.strip()
            }
            if style_profile is not None and style_profile.glossary
            else set()
        )
        inactive_keep_cf: set[str] = (
            {
                raw_k.strip().casefold()
                for raw_k, entry in style_profile.glossary.items()
                if entry.mode == "keep"
                and not is_active_keep_glossary_term(entry, source_lang)
                and raw_k.strip()
            }
            if style_profile is not None and style_profile.glossary
            else set()
        )
        self._glossary_keep_terms: tuple[str, ...] = tuple(
            dict.fromkeys(
                cleaned
                for t in glossary_keep_terms
                if t
                and (cleaned := t.strip())
                and cleaned.casefold() not in inactive_keep_cf
                and (
                    source_lang != "en"
                    or cleaned.casefold() in exempt_keep_cf
                    or not is_common_english_term(cleaned)
                )
            )
        )
        self.pronoun_matrix_hash = pronoun_matrix_hash
        self.style_guide_hash = style_guide_hash
        self.style_profile = style_profile
        self._free_unlocked_terms_cf: frozenset[str] = frozenset(
            t.strip().casefold() for t in unlocked_actor_terms if t and t.strip()
        )
        profile_keep_cf = (
            {
                raw_k.strip().casefold()
                for raw_k, entry in style_profile.glossary.items()
                if is_active_keep_glossary_term(entry, source_lang) and raw_k.strip()
            }
            if style_profile is not None and style_profile.glossary
            else set()
        )
        self._explicit_keep_terms_cf: frozenset[str] = frozenset(
            profile_keep_cf | {t.casefold() for t in self._glossary_keep_terms}
        )
        self.custom_tags: tuple[str, ...] = tuple(
            dict.fromkeys(
                t.strip().lower() for t in custom_tags if isinstance(t, str) and t.strip()
            )
        )

    def _record_pacer_wait(self, seconds: float) -> None:
        self.telemetry.pacer_wait_seconds += seconds

    def _raise_if_breaker_exhausted(self) -> None:
        if (
            self.raise_on_breaker_exhausted
            and self.circuit_breaker.state == "open"
            and not bool(getattr(self, "_clients5_open_via_5xx", False))
        ):
            self.circuit_breaker.ensure_closed()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        return None

    def _effective_protected_terms(self, item: TranslationItem) -> tuple[str, ...]:
        combined = (
            tuple(dict.fromkeys((*item.protected_terms, *self._glossary_keep_terms)))
            if self._glossary_keep_terms
            else item.protected_terms
        )
        if self._free_unlocked_terms_cf:
            combined = tuple(
                t
                for t in combined
                if (t_cf := t.strip().casefold()) not in self._free_unlocked_terms_cf
                or t_cf in self._explicit_keep_terms_cf
            )
        if self.style_profile is None or not self.style_profile.glossary:
            return combined
        translate_lower: set[str] = set()
        translate_buckets: dict[str, tuple[UnitBucket, ...]] = {}
        for raw_term, entry in self.style_profile.glossary.items():
            if entry.mode != "translate":
                continue
            key = raw_term.strip().lower()
            if not key:
                continue
            translate_lower.add(key)
            if entry.buckets:
                prev = translate_buckets.get(key)
                translate_buckets[key] = (
                    entry.buckets
                    if prev is None
                    else (prev if not prev else tuple(dict.fromkeys((*prev, *entry.buckets))))
                )
            else:
                translate_buckets[key] = ()
        if not translate_lower:
            return combined
        filtered = tuple(
            t
            for t in combined
            if (t_low := t.strip().lower()) not in translate_lower
            or (
                t_low in translate_buckets
                and bool(translate_buckets[t_low])
                and item.bucket not in translate_buckets[t_low]
            )
        )
        return release_jp_compound_terms(
            filtered,
            self.style_profile,
            source_lang=self.source_lang,
            bucket=item.bucket,
        )

    def _shield_text_for_free(
        self,
        normalized_body: str,
        *,
        mode: ShieldMode,
        protected_terms: Sequence[str],
        bucket: UnitBucket,
        ignore_case: bool,
    ) -> ShieldedPayload:
        jp_repl = _build_jp_term_replacements(
            self.style_profile,
            self.source_lang,
            bucket=bucket,
        )
        body_for_shield = normalized_body
        if self.source_lang == "ja" and ("【" in body_for_shield or "】" in body_for_shield):
            body_for_shield = body_for_shield.replace("【", "[").replace("】", "]")
        shield_terms = protected_terms
        shield_repl: Mapping[str, str] | None = jp_repl
        if self.source_lang == "ja" and self.jp_entity_mode == "prereplace" and jp_repl:
            body_for_shield = apply_jp_entity_prereplace(
                body_for_shield,
                jp_repl,
                custom_tags=self.custom_tags,
            )
            shield_terms = tuple(dict.fromkeys((*protected_terms, *jp_repl.values())))
            shield_repl = None
        return shield_text(
            body_for_shield,
            mode=mode,
            protected_terms=shield_terms,
            term_replacements=shield_repl,
            normalize=False,
            ignore_case=ignore_case,
            bucket=bucket,
            custom_tags=self.custom_tags,
            source_lang=self.source_lang,
            enable_mz_slug_macros=self.enable_mz_slug_macros,
        )

    def _build_key(self, item: TranslationItem, mode: str) -> str:
        glossary_h = self.glossary_hash
        norm_tags = tuple(sorted(set(self.custom_tags)))
        if norm_tags:
            glossary_h = hashlib.sha256(
                f"{glossary_h}|tags:{','.join(norm_tags)}".encode()
            ).hexdigest()
        eff_prompt_ver = self.prompt_ver
        if self.source_lang == "ja":
            if eff_prompt_ver.endswith(":jp2"):
                eff_prompt_ver = f"{eff_prompt_ver[:-4]}:jp3"
            elif not eff_prompt_ver.endswith(":jp3"):
                eff_prompt_ver = f"{eff_prompt_ver}:jp3"
            if self.jp_entity_mode == "prereplace":
                eff_prompt_ver = f"{eff_prompt_ver}:prereplace"
        return build_cache_key(
            mode=mode,
            provider=self.provider_name,
            model_id=self.model_id,
            prompt_ver=eff_prompt_ver,
            glossary_hash=glossary_h,
            pronoun_matrix_hash=self.pronoun_matrix_hash,
            style_guide_hash=self.style_guide_hash,
            speaker_id=item.speaker,
            context_bucket=item.bucket,
            normalized_source=item.source_text,
            source_lang=self.source_lang,
            enable_mz_slug_macros=self.enable_mz_slug_macros,
        )

    async def _translate_texts(
        self,
        texts: Sequence[str],
        *,
        fmt: Literal["html", "text"],
        stats: dict[str, int],
        failed_5xx_indices: set[int] | None = None,
        on_chunk_done: (Callable[[int, Sequence[str | None], bool], Awaitable[None]] | None) = None,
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
            source_lang=self.source_lang,
            custom_tags=self.custom_tags,
            enable_mz_slug_macros=self.enable_mz_slug_macros,
        )
        if (
            self.source_lang == "ja"
            and item.bucket == "UI_MENU"
            and item.unit_id.endswith(":speaker")
        ):
            edited = _capitalize_jp_speaker_label(edited)
        eff_state = (
            state
            if state is not None
            else normalize_for_translation(
                item.source_text,
                bucket=item.bucket,
                custom_tags=self.custom_tags,
                source_lang=self.source_lang,
                enable_mz_slug_macros=self.enable_mz_slug_macros,
            )
        )
        punct_source = (
            eff_state.normalized_body if not eff_state.skip_translation else item.source_text
        )
        return _recover_free_mt_terminal_punctuation(
            punct_source,
            edited,
            bucket=item.bucket,
            source_lang=self.source_lang,
        )

    def _restore_and_finalize(
        self,
        item: TranslationItem,
        body: str,
        state: NormalizationState,
        *,
        apply_postedit: bool = True,
    ) -> str:
        postedit_fn = (
            (lambda b, cur=item, st=state: self._finalize_candidate(cur, b, state=st))
            if apply_postedit
            else None
        )
        restored = restore_normalization(
            body,
            state,
            postedit_fn=postedit_fn,
            preserve_leading_space=needs_ja_mv_battle_leading_space(
                item.source_text,
                bucket=item.bucket,
                source_lang=self.source_lang,
            ),
        )
        if self.source_lang == "ja":
            return normalize_jp_ellipsis_runs_preserving_urls(restored)
        return restored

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

        candidate = self._restore_and_finalize(item, "".join(parts), state)
        if validate_translation(
            item.source_text,
            candidate,
            bucket=item.bucket,
            source_lang=self.source_lang,
            custom_tags=self.custom_tags,
            enable_mz_slug_macros=self.enable_mz_slug_macros,
        ).valid:
            return candidate
        return None

    async def _translate_tier3_body(
        self,
        item: TranslationItem,
        state: NormalizationState,
        stats: dict[str, int],
        *,
        term_replacements: Mapping[str, str] | None = None,
    ) -> tuple[str | None, tuple[ValidationIssue, ...]]:
        """Translate only unprotected alphabetic TEXT spans and return reassembled body."""
        raw_replacements = (
            term_replacements
            if term_replacements is not None
            else _build_jp_term_replacements(
                self.style_profile,
                self.source_lang,
                bucket=item.bucket,
            )
        )
        resolved_replacements = (
            {k.strip(): v for k, v in raw_replacements.items() if k.strip() and v}
            if raw_replacements
            else {}
        )
        effective_terms = self._effective_protected_terms(item)
        combined_terms = (
            (*effective_terms, *resolved_replacements.keys())
            if resolved_replacements
            else effective_terms
        )
        sorted_terms = _sort_protected_terms(combined_terms)
        tokens = tokenize_mv_escapes(
            state.normalized_body,
            custom_tags=self.custom_tags,
            enable_mz_slug_macros=self.enable_mz_slug_macros,
        )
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
        expanded = _protect_urls_and_domains(expanded)
        expanded = _split_text_items_by_sentence(expanded)
        text_indices = [
            idx
            for idx, (is_term, payload) in enumerate(expanded)
            if not is_term
            and isinstance(payload, EscapeToken)
            and payload.kind == "TEXT"
            and has_translatable_script(payload.raw, self.source_lang)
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
            seg is None
            or (self.source_lang == "ja" and _JP_SCRIPT_RE.search(seg) is not None)
            or (has_translatable_script(seg_in, self.source_lang) and _ALNUM_RE.search(seg) is None)
            for seg_in, seg in zip(seg_inputs, translated_segs)
        ):
            has_jp_leak = self.source_lang == "ja" and any(
                seg is not None and _JP_SCRIPT_RE.search(seg) is not None for seg in translated_segs
            )
            return None, (
                ValidationIssue(
                    layer=1,
                    code="untranslated_jp_script" if has_jp_leak else "empty_translation_body",
                    message=(
                        "Per-segment MT left Japanese script untranslated"
                        if has_jp_leak
                        else "Per-segment MT returned empty or non-alphanumeric output"
                    ),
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
                reassembled_parts.append(resolved_replacements.get(payload, payload))
            else:
                reassembled_parts.append(payload.raw)  # type: ignore[union-attr]

        reassembled_body = "".join(reassembled_parts)
        if self.source_lang == "en" and _has_partial_english_first_sentence(
            state, reassembled_body, effective_terms
        ):
            return None, (
                ValidationIssue(
                    layer=1,
                    code="partial_english_first_sentence",
                    message="Tier 3 MT left first English sentence untranslated",
                ),
            )
        return reassembled_body, ()

    async def _try_tier3_per_segment(
        self,
        item: TranslationItem,
        state: NormalizationState,
        stats: dict[str, int],
        *,
        apply_postedit: bool = True,
    ) -> tuple[TranslatedItemResult | None, tuple[ValidationIssue, ...]]:
        """Translate only unprotected alphabetic TEXT spans between escapes and DB terms."""
        reassembled_body, body_issues = await self._translate_tier3_body(
            item,
            state,
            stats,
            term_replacements=_build_jp_term_replacements(
                self.style_profile,
                self.source_lang,
                bucket=item.bucket,
            ),
        )
        if reassembled_body is None:
            return None, body_issues

        final_text = self._restore_and_finalize(
            item,
            reassembled_body,
            state,
            apply_postedit=apply_postedit,
        )
        validation = validate_translation(
            item.source_text,
            final_text,
            bucket=item.bucket,
            source_lang=self.source_lang,
            custom_tags=self.custom_tags,
            enable_mz_slug_macros=self.enable_mz_slug_macros,
        )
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
        on_group_done: Callable[[Sequence[TranslationItem]], Awaitable[None]] | None = None,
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
                    raw_line,
                    bucket=rep.bucket,
                    custom_tags=self.custom_tags,
                    source_lang=self.source_lang,
                    enable_mz_slug_macros=self.enable_mz_slug_macros,
                )
                if sub_state.skip_translation:
                    sub_entries.append((raw_line, None, None))
                    continue
                sub_payload = self._shield_text_for_free(
                    sub_state.normalized_body,
                    mode=self._primary_shield_mode,
                    protected_terms=eff_terms,
                    bucket=rep.bucket,
                    ignore_case=sub_state.was_all_caps,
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
            if (
                raw_mt is not None
                and not (self.source_lang == "ja" and _JP_SCRIPT_RE.search(raw_mt) is not None)
                and _all_dummy_names_preserved(raw_mt, payload.name_map, payload.masked_text)
            ):
                unshielded = unshield_text(raw_mt, payload, restore_norm=False)
                if _has_alnum_translation_body(
                    raw_mt, unshielded, sub_state, source_lang=self.source_lang
                ):
                    sub_item = rep.model_copy(update={"source_text": raw_line})
                    sub_cand = self._restore_and_finalize(
                        sub_item,
                        unshielded,
                        sub_state,
                        apply_postedit=False,
                    )
                    if validate_translation(
                        raw_line,
                        sub_cand,
                        bucket=rep.bucket,
                        source_lang=self.source_lang,
                        custom_tags=self.custom_tags,
                        enable_mz_slug_macros=self.enable_mz_slug_macros,
                    ).valid:
                        rebuilt_lines[(g_idx, l_idx)] = sub_cand
                        continue
            if self.circuit_breaker.state != "open":
                if self._enable_tier2_plain_fallback:
                    plain_payload = self._shield_text_for_free(
                        sub_state.normalized_body,
                        mode="free_plain",
                        protected_terms=self._effective_protected_terms(rep),
                        bucket=rep.bucket,
                        ignore_case=sub_state.was_all_caps,
                    )
                    tier2_slots.append((g_idx, l_idx, rep, raw_line, sub_state, plain_payload))
                else:
                    tier3_slots.append((g_idx, l_idx, rep, raw_line, sub_state))

        if tier2_slots and not stats.get("fail_fast"):
            tier2_raw = await self._translate_texts(
                [p.masked_text for _, _, _, _, _, p in tier2_slots],
                fmt="text",
                stats=stats,
            )
            for (g_idx, l_idx, rep, raw_line, sub_state, plain_payload), raw_mt in zip(
                tier2_slots, tier2_raw
            ):
                if (
                    raw_mt is not None
                    and not (self.source_lang == "ja" and _JP_SCRIPT_RE.search(raw_mt) is not None)
                    and _all_dummy_names_preserved(
                        raw_mt, plain_payload.name_map, plain_payload.masked_text
                    )
                ):
                    unshielded = unshield_text(raw_mt, plain_payload, restore_norm=False)
                    if _has_alnum_translation_body(
                        raw_mt, unshielded, sub_state, source_lang=self.source_lang
                    ):
                        sub_item = rep.model_copy(update={"source_text": raw_line})
                        sub_cand = self._restore_and_finalize(
                            sub_item,
                            unshielded,
                            sub_state,
                            apply_postedit=False,
                        )
                        if validate_translation(
                            raw_line,
                            sub_cand,
                            bucket=rep.bucket,
                            source_lang=self.source_lang,
                            custom_tags=self.custom_tags,
                            enable_mz_slug_macros=self.enable_mz_slug_macros,
                        ).valid:
                            stats["fallback_tier2"] += 1
                            rebuilt_lines[(g_idx, l_idx)] = sub_cand
                            continue
                if self.circuit_breaker.state != "open":
                    tier3_slots.append((g_idx, l_idx, rep, raw_line, sub_state))
                else:
                    self._raise_if_breaker_exhausted()

        for g_idx, l_idx, rep, raw_line, sub_state in tier3_slots:
            if self.circuit_breaker.state == "open" or stats.get("fail_fast"):
                self._raise_if_breaker_exhausted()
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
            tier3_res, _ = await self._try_tier3_per_segment(
                sub_item,
                sub_state,
                stats,
                apply_postedit=False,
            )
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
                    candidate = self._restore_and_finalize(member, joined_body, member_state)
                    validation = validate_translation(
                        member.source_text,
                        candidate,
                        bucket=member.bucket,
                        source_lang=self.source_lang,
                        custom_tags=self.custom_tags,
                        enable_mz_slug_macros=self.enable_mz_slug_macros,
                    )
                    if validation.valid:
                        if self.source_lang == "ja" and is_strict_en_passthrough(
                            member.source_text,
                            candidate,
                            protected_terms=self._effective_protected_terms(member),
                        ):
                            issues = (
                                ValidationIssue(
                                    layer=1,
                                    code="qa_untranslated_exact",
                                    message="Multiline MT echoed English source verbatim",
                                ),
                            )
                        else:
                            results_by_unit[member.unit_id] = TranslatedItemResult(
                                unit_id=member.unit_id,
                                source_text=member.source_text,
                                translated_text=candidate,
                                origin="draft_mt",
                            )
                            emit_prog(1, member.file_name)
                            continue
                    else:
                        issues = validation.issues
                else:
                    issues = (
                        ValidationIssue(
                            layer=1,
                            code="empty_translation_body",
                            message="Multiline sub-line translation failed",
                        ),
                    )
                q_flags = (
                    ("qa_untranslated_exact",)
                    if any(iss.code == "qa_untranslated_exact" for iss in issues)
                    else ("quarantined_fallback_en",)
                )
                results_by_unit[member.unit_id] = TranslatedItemResult(
                    unit_id=member.unit_id,
                    source_text=member.source_text,
                    translated_text=member.source_text,
                    origin="draft_mt",
                    qa_flags=q_flags,
                    quarantined=True,
                    issues=issues,
                )
                stats["quarantined"] += 1
                emit_prog(1, member.file_name)
            if on_group_done is not None:
                await on_group_done(multiline_groups[g_key])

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
            "dedup_hits": 0,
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
                item.source_text,
                bucket=item.bucket,
                custom_tags=self.custom_tags,
                source_lang=self.source_lang,
                enable_mz_slug_macros=self.enable_mz_slug_macros,
            )
            states_by_unit[item.unit_id] = state
            if state.skip_translation:
                skipped_out = (
                    _normalize_jp_skipped_ellipsis(item.source_text)
                    if self.source_lang == "ja"
                    else item.source_text
                )
                results_by_unit[item.unit_id] = TranslatedItemResult(
                    unit_id=item.unit_id,
                    source_text=item.source_text,
                    translated_text=skipped_out,
                    origin="draft_mt",
                )
                if skipped_out != item.source_text:
                    nonverbal_items.append(item)
                skip_count += 1
                last_skip_file = item.file_name
            else:
                non_noise.append((item, state, self._build_key(item, self._primary_shield_mode)))
        _emit_prog(skip_count, last_skip_file)

        batch_cached: dict[str, CacheEntry] = {}
        if self.cache is not None and non_noise:
            batch_cached = await asyncio.to_thread(
                self.cache.get_translations_batch, [k for _, _, k in non_noise]
            )

        tm_keys: list[tuple[str, str] | None] = [None] * len(non_noise)
        tm_hits: dict[tuple[str, str], CacheEntry] = {}
        if self.cache is not None and non_noise:
            missing_tm: list[tuple[str, str]] = []
            for idx, (item, _state, cache_key) in enumerate(non_noise):
                cached = batch_cached.get(cache_key)
                if cached is None or cached.origin != "human_edit":
                    tm_key = (hash_source_text(item.source_text), item.bucket)
                    tm_keys[idx] = tm_key
                    missing_tm.append(tm_key)
            if missing_tm:
                tm_hits = await asyncio.to_thread(
                    self.cache.lookup_human_tm_batch,
                    missing_tm,
                    source_lang=self.source_lang,
                )

        instant_count = 0
        last_instant_file = ""
        for idx, (item, state, cache_key) in enumerate(non_noise):
            if self.cache is not None:
                cached = batch_cached.get(cache_key)
                if cached is None or cached.origin != "human_edit":
                    tm_key = tm_keys[idx]
                    if tm_key is not None:
                        tm_hit = tm_hits.get(tm_key)
                        if tm_hit is not None:
                            cached = tm_hit
                if cached is not None and cached.origin == "draft_mt":
                    cached_val = validate_translation(
                        item.source_text,
                        cached.translated_text,
                        bucket=item.bucket,
                        source_lang=self.source_lang,
                        custom_tags=self.custom_tags,
                        enable_mz_slug_macros=self.enable_mz_slug_macros,
                    )
                    cached_body = normalize_for_translation(
                        cached.translated_text,
                        bucket=item.bucket,
                        custom_tags=self.custom_tags,
                        source_lang=self.source_lang,
                    ).normalized_body
                    if (
                        not cached_val.valid
                        or (
                            self.source_lang == "en"
                            and _has_partial_english_first_sentence(
                                state,
                                cached_body,
                                self._effective_protected_terms(item),
                            )
                        )
                        or (
                            self.source_lang == "ja"
                            and is_strict_en_passthrough(
                                item.source_text,
                                cached.translated_text,
                                protected_terms=self._effective_protected_terms(item),
                            )
                        )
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
                final_static = self._restore_and_finalize(item, static_hit, state)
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
                group = multiline_groups.setdefault((*base_key, terms_key), [])
                if group:
                    stats["dedup_hits"] += 1
                group.append(item)
            else:
                group = dedup_groups.setdefault((*base_key, terms_key), [])
                if group:
                    stats["dedup_hits"] += 1
                group.append(item)

        _emit_prog(instant_count, last_instant_file)

        _cache_chunk_size = 64

        def _make_cache_entry(
            item: TranslationItem,
            item_res: TranslatedItemResult,
        ) -> CacheEntry:
            return CacheEntry(
                cache_key=self._build_key(item, self._primary_shield_mode),
                source_hash=hash_source_text(item.source_text),
                context_bucket=item.bucket,
                speaker_id=item.speaker,
                mode=self._primary_shield_mode,
                provider=self.provider_name,
                model_id=self.model_id,
                source_text=item.source_text,
                translated_text=item_res.translated_text,
                origin="draft_mt",
                qa_flags=item_res.qa_flags,
                source_lang=self.source_lang,
            )

        async with AsyncExitStack() as stack:
            writer = (
                await stack.enter_async_context(self.cache.async_writer())
                if self.cache is not None
                else None
            )

            async def _flush_items(group_items: Sequence[TranslationItem]) -> None:
                if writer is None or not group_items:
                    return
                entries = [
                    _make_cache_entry(it, results_by_unit[it.unit_id])
                    for it in group_items
                    if it.unit_id in results_by_unit and not results_by_unit[it.unit_id].quarantined
                ]
                if entries:
                    await writer.upsert_translations(entries)

            if short_phrase_items or nonverbal_items:
                await _flush_items((*short_phrase_items, *nonverbal_items))

            if multiline_groups:
                await self._translate_multiline_groups(
                    multiline_groups,
                    states_by_unit=states_by_unit,
                    results_by_unit=results_by_unit,
                    stats=stats,
                    emit_prog=_emit_prog,
                    on_group_done=_flush_items,
                )

            tier1_groups: dict[
                tuple[tuple[str, str, str, tuple[str, ...]], str],
                tuple[ShieldedPayload, list[TranslationItem]],
            ] = {}
            for d_key, members in dedup_groups.items():
                for member in members:
                    member_state = states_by_unit[member.unit_id]
                    payload = self._shield_text_for_free(
                        member_state.normalized_body,
                        mode=self._primary_shield_mode,
                        protected_terms=self._effective_protected_terms(member),
                        bucket=member.bucket,
                        ignore_case=member_state.was_all_caps,
                    )
                    t1_key = (d_key, payload.masked_text)
                    if t1_key not in tier1_groups:
                        tier1_groups[t1_key] = (payload, [])
                    tier1_groups[t1_key][1].append(member)

            tier1_entries = list(tier1_groups.items())
            tier2_groups: dict[
                tuple[tuple[str, str, str, tuple[str, ...]], str],
                tuple[ShieldedPayload, list[tuple[TranslationItem, tuple[ValidationIssue, ...]]]],
            ] = {}
            tier3_groups: dict[
                tuple[tuple[str, str, str, tuple[str, ...]], bool],
                list[tuple[TranslationItem, tuple[ValidationIssue, ...]]],
            ] = {}
            tier1_flushed_ids: set[str] = set()

            async def _on_t1_chunk_done(
                start_offset: int,
                chunk_vals: Sequence[str | None],
                _had_5xx: bool,
            ) -> None:
                if writer is None:
                    return
                early_items: list[TranslationItem] = []
                for idx, raw_mt in enumerate(chunk_vals):
                    if raw_mt is None or (
                        self.source_lang == "ja" and _JP_SCRIPT_RE.search(raw_mt)
                    ):
                        continue
                    (_d_key, _masked), (payload, members) = tier1_entries[start_offset + idx]
                    if not _all_dummy_names_preserved(
                        raw_mt, payload.name_map, payload.masked_text
                    ):
                        continue
                    unshielded_body = unshield_text(raw_mt, payload, restore_norm=False)
                    for member in members:
                        if member.unit_id in tier1_flushed_ids:
                            continue
                        member_state = states_by_unit[member.unit_id]
                        if not _has_alnum_translation_body(
                            raw_mt, unshielded_body, member_state, source_lang=self.source_lang
                        ):
                            continue
                        if self.source_lang == "en" and (
                            _has_partial_english_first_sentence(
                                member_state,
                                unshielded_body,
                                self._effective_protected_terms(member),
                            )
                            or _has_partial_english_pause_clause(
                                member_state,
                                unshielded_body,
                                self._effective_protected_terms(member),
                            )
                        ):
                            continue
                        candidate = self._restore_and_finalize(
                            member, unshielded_body, member_state
                        )
                        validation = validate_translation(
                            member.source_text,
                            candidate,
                            bucket=member.bucket,
                            source_lang=self.source_lang,
                            custom_tags=self.custom_tags,
                            enable_mz_slug_macros=self.enable_mz_slug_macros,
                        )
                        if not validation.valid:
                            continue
                        if self.source_lang == "ja" and is_strict_en_passthrough(
                            member.source_text,
                            candidate,
                            protected_terms=self._effective_protected_terms(member),
                        ):
                            continue
                        results_by_unit[member.unit_id] = TranslatedItemResult(
                            unit_id=member.unit_id,
                            source_text=member.source_text,
                            translated_text=candidate,
                            origin="draft_mt",
                        )
                        tier1_flushed_ids.add(member.unit_id)
                        early_items.append(member)
                await _flush_items(early_items)

            tier1_5xx_indices: set[int] = set()
            tier1_raw = await self._translate_texts(
                [p.masked_text for _, (p, _) in tier1_entries],
                fmt=self._primary_translate_fmt,
                stats=stats,
                failed_5xx_indices=tier1_5xx_indices,
                on_chunk_done=_on_t1_chunk_done,
            )
            t1_post_flushed: list[TranslationItem] = []
            for entry_idx, (((d_key, _masked), (payload, members)), raw_mt) in enumerate(
                zip(tier1_entries, tier1_raw)
            ):
                pending_members = [m for m in members if m.unit_id not in tier1_flushed_ids]
                for m in members:
                    if m.unit_id in tier1_flushed_ids:
                        _emit_prog(1, m.file_name)
                if not pending_members:
                    continue
                has_jp_leak_t1 = (
                    self.source_lang == "ja"
                    and raw_mt is not None
                    and _JP_SCRIPT_RE.search(raw_mt) is not None
                )
                if (
                    raw_mt is not None
                    and not has_jp_leak_t1
                    and _all_dummy_names_preserved(raw_mt, payload.name_map, payload.masked_text)
                ):
                    unshielded_body = unshield_text(raw_mt, payload, restore_norm=False)
                else:
                    unshielded_body = None
                for member in pending_members:
                    member_state = states_by_unit[member.unit_id]
                    last_issues: tuple[ValidationIssue, ...] = (
                        (
                            ValidationIssue(
                                layer=1,
                                code="untranslated_jp_script",
                                message="Tier 1 MT left Japanese script untranslated",
                            ),
                        )
                        if has_jp_leak_t1
                        else ()
                    )
                    if unshielded_body is not None:
                        if not _has_alnum_translation_body(
                            raw_mt, unshielded_body, member_state, source_lang=self.source_lang
                        ):
                            last_issues = (
                                ValidationIssue(
                                    layer=1,
                                    code="empty_translation_body",
                                    message="Tier 1 MT returned empty or non-alphanumeric body",
                                ),
                            )
                        elif self.source_lang == "en" and (
                            _has_partial_english_first_sentence(
                                member_state,
                                unshielded_body,
                                self._effective_protected_terms(member),
                            )
                            or _has_partial_english_pause_clause(
                                member_state,
                                unshielded_body,
                                self._effective_protected_terms(member),
                            )
                        ):
                            last_issues = (
                                ValidationIssue(
                                    layer=1,
                                    code="partial_english_first_sentence",
                                    message="Tier 1 MT left first English sentence untranslated",
                                ),
                            )
                        else:
                            candidate = self._restore_and_finalize(
                                member, unshielded_body, member_state
                            )
                            validation = validate_translation(
                                member.source_text,
                                candidate,
                                bucket=member.bucket,
                                source_lang=self.source_lang,
                                custom_tags=self.custom_tags,
                                enable_mz_slug_macros=self.enable_mz_slug_macros,
                            )
                            if validation.valid:
                                if self.source_lang == "ja" and is_strict_en_passthrough(
                                    member.source_text,
                                    candidate,
                                    protected_terms=self._effective_protected_terms(member),
                                ):
                                    results_by_unit[member.unit_id] = TranslatedItemResult(
                                        unit_id=member.unit_id,
                                        source_text=member.source_text,
                                        translated_text=member.source_text,
                                        origin="draft_mt",
                                        qa_flags=("qa_untranslated_exact",),
                                        quarantined=True,
                                        issues=(
                                            ValidationIssue(
                                                layer=1,
                                                code="qa_untranslated_exact",
                                                message="Tier 1 MT echoed English source verbatim",
                                            ),
                                        ),
                                    )
                                    stats["quarantined"] += 1
                                    _emit_prog(1, member.file_name)
                                    continue
                                results_by_unit[member.unit_id] = TranslatedItemResult(
                                    unit_id=member.unit_id,
                                    source_text=member.source_text,
                                    translated_text=candidate,
                                    origin="draft_mt",
                                )
                                t1_post_flushed.append(member)
                                _emit_prog(1, member.file_name)
                                continue
                            last_issues = validation.issues

                    if (
                        (
                            self.circuit_breaker.state != "open"
                            or getattr(self, "_clients5_open_via_5xx", False)
                        )
                        and not stats.get("fail_fast")
                        and not (raw_mt is None and entry_idx in tier1_5xx_indices)
                    ):
                        if self._enable_tier2_plain_fallback:
                            plain_payload = self._shield_text_for_free(
                                member_state.normalized_body,
                                mode="free_plain",
                                protected_terms=self._effective_protected_terms(member),
                                bucket=member.bucket,
                                ignore_case=member_state.was_all_caps,
                            )
                            t2_key = (d_key, plain_payload.masked_text)
                            if t2_key not in tier2_groups:
                                tier2_groups[t2_key] = (plain_payload, [])
                            tier2_groups[t2_key][1].append((member, last_issues))
                        else:
                            t3_key = (d_key, member_state.was_all_caps)
                            tier3_groups.setdefault(t3_key, []).append((member, last_issues))
                    else:
                        await _flush_items(t1_post_flushed)
                        t1_post_flushed.clear()
                        self._raise_if_breaker_exhausted()
                        q_flags = (
                            ("qa_untranslated_exact",)
                            if any(iss.code == "qa_untranslated_exact" for iss in last_issues)
                            else ("quarantined_fallback_en",)
                        )
                        results_by_unit[member.unit_id] = TranslatedItemResult(
                            unit_id=member.unit_id,
                            source_text=member.source_text,
                            translated_text=member.source_text,
                            origin="draft_mt",
                            qa_flags=q_flags,
                            quarantined=True,
                            issues=last_issues,
                        )
                        stats["quarantined"] += 1
                        _emit_prog(1, member.file_name)
            await _flush_items(t1_post_flushed)

            if tier2_groups and not stats.get("fail_fast"):
                tier2_entries = list(tier2_groups.items())
                for chunk_start in range(0, len(tier2_entries), _cache_chunk_size):
                    t2_chunk = tier2_entries[chunk_start : chunk_start + _cache_chunk_size]
                    t2_raw_chunk = await self._translate_texts(
                        [p.masked_text for _, (p, _) in t2_chunk],
                        fmt="text",
                        stats=stats,
                    )
                    chunk_flushed_t2: list[TranslationItem] = []
                    for ((d_key, _masked), (plain_payload, members)), raw_mt in zip(
                        t2_chunk, t2_raw_chunk
                    ):
                        has_jp_leak_t2 = (
                            self.source_lang == "ja"
                            and raw_mt is not None
                            and _JP_SCRIPT_RE.search(raw_mt) is not None
                        )
                        if (
                            raw_mt is not None
                            and not has_jp_leak_t2
                            and _all_dummy_names_preserved(
                                raw_mt, plain_payload.name_map, plain_payload.masked_text
                            )
                        ):
                            unshielded_body = unshield_text(
                                raw_mt, plain_payload, restore_norm=False
                            )
                        else:
                            unshielded_body = None
                        for member, prev_issues in members:
                            member_state = states_by_unit[member.unit_id]
                            last_issues = (
                                (
                                    ValidationIssue(
                                        layer=1,
                                        code="untranslated_jp_script",
                                        message="Tier 2 MT left Japanese script untranslated",
                                    ),
                                )
                                if has_jp_leak_t2
                                else prev_issues
                            )
                            if unshielded_body is not None:
                                if not _has_alnum_translation_body(
                                    raw_mt,
                                    unshielded_body,
                                    member_state,
                                    source_lang=self.source_lang,
                                ):
                                    last_issues = (
                                        ValidationIssue(
                                            layer=1,
                                            code="empty_translation_body",
                                            message=(
                                                "Tier 2 MT returned empty or non-alphanumeric body"
                                            ),
                                        ),
                                    )
                                elif self.source_lang == "en" and (
                                    _has_partial_english_first_sentence(
                                        member_state,
                                        unshielded_body,
                                        self._effective_protected_terms(member),
                                    )
                                    or _has_partial_english_pause_clause(
                                        member_state,
                                        unshielded_body,
                                        self._effective_protected_terms(member),
                                    )
                                ):
                                    last_issues = (
                                        ValidationIssue(
                                            layer=1,
                                            code="partial_english_first_sentence",
                                            message=(
                                                "Tier 2 MT left first English sentence untranslated"
                                            ),
                                        ),
                                    )
                                else:
                                    candidate = self._restore_and_finalize(
                                        member, unshielded_body, member_state
                                    )
                                    validation = validate_translation(
                                        member.source_text,
                                        candidate,
                                        bucket=member.bucket,
                                        source_lang=self.source_lang,
                                        custom_tags=self.custom_tags,
                                        enable_mz_slug_macros=self.enable_mz_slug_macros,
                                    )
                                    if validation.valid:
                                        if self.source_lang == "ja" and is_strict_en_passthrough(
                                            member.source_text,
                                            candidate,
                                            protected_terms=self._effective_protected_terms(member),
                                        ):
                                            last_issues = (
                                                ValidationIssue(
                                                    layer=1,
                                                    code="qa_untranslated_exact",
                                                    message=(
                                                        "Tier 2 MT echoed English source verbatim"
                                                    ),
                                                ),
                                            )
                                        else:
                                            stats["fallback_tier2"] += 1
                                            results_by_unit[member.unit_id] = TranslatedItemResult(
                                                unit_id=member.unit_id,
                                                source_text=member.source_text,
                                                translated_text=candidate,
                                                origin="draft_mt",
                                                qa_flags=("fallback_free_plain",),
                                            )
                                            chunk_flushed_t2.append(member)
                                            _emit_prog(1, member.file_name)
                                            continue
                                    else:
                                        last_issues = validation.issues

                            t3_key = (d_key, member_state.was_all_caps)
                            tier3_groups.setdefault(t3_key, []).append((member, last_issues))
                    await _flush_items(chunk_flushed_t2)

            for members in tier3_groups.values():
                rep, _ = members[0]
                rep_state = states_by_unit[rep.unit_id]
                tier3_body: str | None = None
                tier3_issues: tuple[ValidationIssue, ...] = ()
                if self.circuit_breaker.state != "open" and not stats.get("fail_fast"):
                    tier3_body, tier3_issues = await self._translate_tier3_body(
                        rep,
                        rep_state,
                        stats,
                        term_replacements=_build_jp_term_replacements(
                            self.style_profile,
                            self.source_lang,
                            bucket=rep.bucket,
                        ),
                    )
                else:
                    self._raise_if_breaker_exhausted()
                t3_flushed: list[TranslationItem] = []
                for member, prev_issues in members:
                    last_issues = tier3_issues if tier3_issues else prev_issues
                    if tier3_body is not None:
                        member_state = states_by_unit[member.unit_id]
                        candidate = self._restore_and_finalize(member, tier3_body, member_state)
                        validation = validate_translation(
                            member.source_text,
                            candidate,
                            bucket=member.bucket,
                            source_lang=self.source_lang,
                            custom_tags=self.custom_tags,
                            enable_mz_slug_macros=self.enable_mz_slug_macros,
                        )
                        if validation.valid:
                            if self.source_lang == "ja" and is_strict_en_passthrough(
                                member.source_text,
                                candidate,
                                protected_terms=self._effective_protected_terms(member),
                            ):
                                last_issues = (
                                    ValidationIssue(
                                        layer=1,
                                        code="qa_untranslated_exact",
                                        message="Tier 3 MT echoed English source verbatim",
                                    ),
                                )
                            else:
                                stats["fallback_tier3"] = stats.get("fallback_tier3", 0) + 1
                                results_by_unit[member.unit_id] = TranslatedItemResult(
                                    unit_id=member.unit_id,
                                    source_text=member.source_text,
                                    translated_text=candidate,
                                    origin="draft_mt",
                                    qa_flags=("fallback_per_segment",),
                                )
                                t3_flushed.append(member)
                                _emit_prog(1, member.file_name)
                                continue
                        else:
                            last_issues = validation.issues
                    self._raise_if_breaker_exhausted()
                    q_flags = (
                        ("qa_untranslated_exact",)
                        if any(iss.code == "qa_untranslated_exact" for iss in last_issues)
                        else ("quarantined_fallback_en",)
                    )
                    results_by_unit[member.unit_id] = TranslatedItemResult(
                        unit_id=member.unit_id,
                        source_text=member.source_text,
                        translated_text=member.source_text,
                        origin="draft_mt",
                        qa_flags=q_flags,
                        quarantined=True,
                        issues=last_issues,
                    )
                    stats["quarantined"] += 1
                    _emit_prog(1, member.file_name)
                await _flush_items(t3_flushed)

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
        max_batch_chars: int | None = None,
        max_batch_items: int | None = None,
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
        source_lang: str = "en",
        raise_on_breaker_exhausted: bool = False,
        unlocked_actor_terms: Sequence[str] = (),
        jp_entity_mode: JpEntityMode = "default",
        enable_mz_slug_macros: bool = True,
        cancel_event: asyncio.Event | None = None,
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
            source_lang=source_lang,
            raise_on_breaker_exhausted=raise_on_breaker_exhausted,
            unlocked_actor_terms=unlocked_actor_terms,
            jp_entity_mode=jp_entity_mode,
            enable_mz_slug_macros=enable_mz_slug_macros,
            cancel_event=cancel_event,
        )
        self._owns_client = client is None
        if client is not None:
            self._client = client
        else:
            from lokarpg.translators._http import PinnedDNSTransport

            effective_transport = transport if transport is not None else PinnedDNSTransport()
            self._client = httpx.AsyncClient(
                transport=effective_transport,
                timeout=request_timeout,
                headers={"User-Agent": "Mozilla/5.0"},
                follow_redirects=False,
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
            cancel_event=cancel_event,
        )
        self.max_rate_limit_retries = max(0, max_rate_limit_retries)
        self._clients5_open_via_5xx = False
        self._clients5_non_5xx_failure_seen = False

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
            "sl": self.source_lang,
            "tl": "id",
            "format": fmt,
        }
        encoded_body = urlencode([("q", q) for q in texts]).encode("utf-8")
        form_headers = {"Content-Type": "application/x-www-form-urlencoded"}

        for attempt in range(self.max_rate_limit_retries + 1):
            if self._cancel_event is not None and self._cancel_event.is_set():
                raise asyncio.CancelledError("clients5 cancelled")
            probe_owned = self.circuit_breaker.try_enter()
            outcome_recorded = False
            try:
                async with self.rate_limiter:
                    stats["api_calls"] = stats.get("api_calls", 0) + 1
                    self.telemetry.requests_count += 1
                    net_start = self._clock()
                    try:
                        resp = await _read_capped_response(
                            self._client,
                            "POST",
                            CLIENTS5_URL,
                            max_bytes=_MAX_FREE_RESPONSE_BYTES,
                            params=query_params,
                            content=encoded_body,
                            headers=form_headers,
                        )
                    except TranslationBackendError:
                        self._clients5_non_5xx_failure_seen = True
                        self._clients5_open_via_5xx = False
                        self.circuit_breaker.record_failure()
                        outcome_recorded = True
                        stats["fail_fast"] = stats.get("fail_fast", 0) + 1
                        raise
                    except httpx.HTTPError as exc:
                        self._clients5_non_5xx_failure_seen = True
                        self._clients5_open_via_5xx = False
                        if (
                            isinstance(exc, (httpx.TimeoutException, httpx.TransportError))
                            and attempt < self.max_rate_limit_retries
                        ):
                            stats["rate_limit_retries"] = stats.get("rate_limit_retries", 0) + 1
                            backoff = min(8.0, 1.0 * (2**attempt)) + 0.25 * self._rng()
                            self.telemetry.retry_count += 1
                            self.telemetry.retry_backoff_seconds += backoff
                            await sleep_cancelable(
                                self._sleep_fn,
                                backoff,
                                self._cancel_event,
                                message="clients5 retry cancelled",
                            )
                            continue
                        self.circuit_breaker.record_failure()
                        outcome_recorded = True
                        raise TranslationBackendError(
                            f"clients5 network error: {exc}",
                            retryable=isinstance(
                                exc, (httpx.TimeoutException, httpx.TransportError)
                            ),
                            is_timeout=(
                                isinstance(exc, httpx.TimeoutException)
                                and not isinstance(exc, httpx.ConnectTimeout)
                            ),
                        ) from exc
                    finally:
                        self.telemetry.api_network_seconds += max(0.0, self._clock() - net_start)

                if resp.status_code in _RATE_LIMIT_STATUSES:
                    if resp.status_code == 429:
                        self.telemetry.rate_limit_429_count += 1
                    self._clients5_non_5xx_failure_seen = True
                    self._clients5_open_via_5xx = False
                    self.circuit_breaker.record_failure()
                    outcome_recorded = True
                    if (
                        self.circuit_breaker.state == "open"
                        or attempt >= self.max_rate_limit_retries
                    ):
                        raise TranslationBackendError(
                            f"Rate limited by clients5 (HTTP {resp.status_code})",
                            status_code=resp.status_code,
                            retryable=True,
                        )
                    stats["rate_limit_retries"] = stats.get("rate_limit_retries", 0) + 1
                    base_backoff = min(8.0, 1.0 * (2**attempt)) + 0.25 * self._rng()
                    retry_after = _parse_retry_after_seconds(resp)
                    backoff = (
                        max(base_backoff, retry_after) if retry_after is not None else base_backoff
                    )
                    self.telemetry.retry_count += 1
                    self.telemetry.retry_backoff_seconds += backoff
                    if self.telemetry.on_rate_limit is not None:
                        self.telemetry.on_rate_limit(resp.status_code, backoff, retry_after)
                    await sleep_cancelable(
                        self._sleep_fn,
                        backoff,
                        self._cancel_event,
                        message="clients5 retry cancelled",
                    )
                    continue

                if resp.status_code in _BISECT_STATUSES:
                    raise _NeedsBisectionError()

                if resp.status_code in _TRANSIENT_FREE_STATUSES:
                    if attempt < self.max_rate_limit_retries:
                        stats["rate_limit_retries"] = stats.get("rate_limit_retries", 0) + 1
                        base_backoff = min(8.0, 1.0 * (2**attempt)) + 0.25 * self._rng()
                        retry_after = _parse_retry_after_seconds(resp)
                        backoff = (
                            max(base_backoff, retry_after)
                            if retry_after is not None
                            else base_backoff
                        )
                        self.telemetry.retry_count += 1
                        self.telemetry.retry_backoff_seconds += backoff
                        await sleep_cancelable(
                            self._sleep_fn,
                            backoff,
                            self._cancel_event,
                            message="clients5 retry cancelled",
                        )
                        continue
                    if resp.status_code >= 500:
                        self.circuit_breaker.record_failure()
                        outcome_recorded = True
                        if self.circuit_breaker.state == "open":
                            self._clients5_open_via_5xx = not self._clients5_non_5xx_failure_seen
                    raise TranslationBackendError(
                        f"clients5 HTTP {resp.status_code}",
                        status_code=resp.status_code,
                        retryable=True,
                    )

                if resp.status_code >= 500 or resp.status_code != 200:
                    if resp.status_code >= 500:
                        self.circuit_breaker.record_failure()
                        outcome_recorded = True
                        if self.circuit_breaker.state == "open":
                            self._clients5_open_via_5xx = not self._clients5_non_5xx_failure_seen
                    raise TranslationBackendError(
                        f"clients5 HTTP {resp.status_code}",
                        status_code=resp.status_code,
                    )

                if _is_html_or_captcha_response(resp, resp.content):
                    self._clients5_non_5xx_failure_seen = True
                    self._clients5_open_via_5xx = False
                    self.circuit_breaker.record_failure()
                    outcome_recorded = True
                    stats["fail_fast"] = stats.get("fail_fast", 0) + 1
                    raise TranslationBackendError(
                        "clients5 returned HTML/captcha response",
                        status_code=200,
                        fail_fast=True,
                    )

                try:
                    payload = resp.json()
                except ValueError as exc:
                    if attempt < self.max_rate_limit_retries:
                        stats["rate_limit_retries"] = stats.get("rate_limit_retries", 0) + 1
                        backoff = min(8.0, 1.0 * (2**attempt)) + 0.25 * self._rng()
                        self.telemetry.retry_count += 1
                        self.telemetry.retry_backoff_seconds += backoff
                        await sleep_cancelable(
                            self._sleep_fn,
                            backoff,
                            self._cancel_event,
                            message="clients5 retry cancelled",
                        )
                        continue
                    self._clients5_non_5xx_failure_seen = True
                    self._clients5_open_via_5xx = False
                    self.circuit_breaker.record_failure()
                    outcome_recorded = True
                    raise TranslationBackendError(
                        "clients5 returned non-JSON HTTP 200 response",
                        status_code=502,
                        retryable=True,
                        fail_fast=False,
                    ) from exc

                decoded = _decode_clients5_payload(
                    payload,
                    len(texts),
                    unescape=(fmt == "text"),
                )
                if decoded is None:
                    raise _NeedsBisectionError()

                self._clients5_open_via_5xx = False
                self._clients5_non_5xx_failure_seen = False
                self.circuit_breaker.record_success()
                outcome_recorded = True
                return decoded
            finally:
                if probe_owned and not outcome_recorded:
                    self.circuit_breaker.release_half_open_probe()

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
            "sl": self.source_lang,
            "tl": "id",
            "dt": "t",
            "q": text,
        }
        for attempt in range(self.max_rate_limit_retries + 1):
            if self._cancel_event is not None and self._cancel_event.is_set():
                raise asyncio.CancelledError("gtx cancelled")
            if self.circuit_breaker.state == "closed":
                self._clients5_open_via_5xx = False
            main_probe_owned = False
            if not self._clients5_open_via_5xx and self.circuit_breaker.state != "half_open":
                main_probe_owned = self.circuit_breaker.try_enter()
            gtx_probe_owned = False
            gtx_outcome_recorded = False
            try:
                gtx_probe_owned = self._gtx_circuit_breaker.try_enter()
                async with self.rate_limiter:
                    stats["api_calls"] = stats.get("api_calls", 0) + 1
                    self.telemetry.requests_count += 1
                    net_start = self._clock()
                    try:
                        resp = await _read_capped_response(
                            self._client,
                            "GET",
                            GTX_URL,
                            max_bytes=_MAX_FREE_RESPONSE_BYTES,
                            params=params,
                        )
                    except TranslationBackendError:
                        self._gtx_circuit_breaker.record_failure()
                        gtx_outcome_recorded = True
                        stats["fail_fast"] = stats.get("fail_fast", 0) + 1
                        raise
                    except httpx.HTTPError as exc:
                        if (
                            isinstance(exc, (httpx.TimeoutException, httpx.TransportError))
                            and attempt < self.max_rate_limit_retries
                        ):
                            stats["rate_limit_retries"] = stats.get("rate_limit_retries", 0) + 1
                            backoff = min(8.0, 1.0 * (2**attempt)) + 0.25 * self._rng()
                            self.telemetry.retry_count += 1
                            self.telemetry.retry_backoff_seconds += backoff
                            await sleep_cancelable(
                                self._sleep_fn,
                                backoff,
                                self._cancel_event,
                                message="gtx retry cancelled",
                            )
                            continue
                        self._gtx_circuit_breaker.record_failure()
                        gtx_outcome_recorded = True
                        raise TranslationBackendError(
                            f"gtx network error: {exc}",
                            retryable=isinstance(
                                exc, (httpx.TimeoutException, httpx.TransportError)
                            ),
                            is_timeout=(
                                isinstance(exc, httpx.TimeoutException)
                                and not isinstance(exc, httpx.ConnectTimeout)
                            ),
                        ) from exc
                    finally:
                        self.telemetry.api_network_seconds += max(0.0, self._clock() - net_start)

                if resp.status_code in _RATE_LIMIT_STATUSES:
                    if resp.status_code == 429:
                        self.telemetry.rate_limit_429_count += 1
                    self._gtx_circuit_breaker.record_failure()
                    gtx_outcome_recorded = True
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
                    base_backoff = min(8.0, 1.0 * (2**attempt)) + 0.25 * self._rng()
                    retry_after = _parse_retry_after_seconds(resp)
                    backoff = (
                        max(base_backoff, retry_after) if retry_after is not None else base_backoff
                    )
                    self.telemetry.retry_count += 1
                    self.telemetry.retry_backoff_seconds += backoff
                    if self.telemetry.on_rate_limit is not None:
                        self.telemetry.on_rate_limit(resp.status_code, backoff, retry_after)
                    await sleep_cancelable(
                        self._sleep_fn,
                        backoff,
                        self._cancel_event,
                        message="gtx retry cancelled",
                    )
                    continue

                if resp.status_code in _TRANSIENT_FREE_STATUSES:
                    if attempt < self.max_rate_limit_retries:
                        stats["rate_limit_retries"] = stats.get("rate_limit_retries", 0) + 1
                        base_backoff = min(8.0, 1.0 * (2**attempt)) + 0.25 * self._rng()
                        retry_after = _parse_retry_after_seconds(resp)
                        backoff = (
                            max(base_backoff, retry_after)
                            if retry_after is not None
                            else base_backoff
                        )
                        self.telemetry.retry_count += 1
                        self.telemetry.retry_backoff_seconds += backoff
                        await sleep_cancelable(
                            self._sleep_fn,
                            backoff,
                            self._cancel_event,
                            message="gtx retry cancelled",
                        )
                        continue
                    if resp.status_code >= 500:
                        self._gtx_circuit_breaker.record_failure()
                        gtx_outcome_recorded = True
                    raise TranslationBackendError(
                        f"gtx HTTP {resp.status_code}",
                        status_code=resp.status_code,
                        retryable=True,
                    )

                if resp.status_code != 200:
                    if resp.status_code >= 500:
                        self._gtx_circuit_breaker.record_failure()
                        gtx_outcome_recorded = True
                    raise TranslationBackendError(
                        f"gtx HTTP {resp.status_code}",
                        status_code=resp.status_code,
                    )

                if _is_html_or_captcha_response(resp, resp.content):
                    self._gtx_circuit_breaker.record_failure()
                    gtx_outcome_recorded = True
                    stats["fail_fast"] = stats.get("fail_fast", 0) + 1
                    raise TranslationBackendError(
                        "gtx returned HTML/captcha response",
                        status_code=200,
                        fail_fast=True,
                    )

                try:
                    payload = resp.json()
                except ValueError as exc:
                    if attempt < self.max_rate_limit_retries:
                        stats["rate_limit_retries"] = stats.get("rate_limit_retries", 0) + 1
                        backoff = min(8.0, 1.0 * (2**attempt)) + 0.25 * self._rng()
                        self.telemetry.retry_count += 1
                        self.telemetry.retry_backoff_seconds += backoff
                        await sleep_cancelable(
                            self._sleep_fn,
                            backoff,
                            self._cancel_event,
                            message="gtx retry cancelled",
                        )
                        continue
                    self._gtx_circuit_breaker.record_failure()
                    gtx_outcome_recorded = True
                    raise TranslationBackendError(
                        "gtx returned non-JSON HTTP 200 response",
                        status_code=502,
                        retryable=True,
                        fail_fast=False,
                    ) from exc

                decoded = _decode_gtx_payload(payload, unescape=(fmt == "text"))
                if decoded is None:
                    self._gtx_circuit_breaker.record_failure()
                    gtx_outcome_recorded = True
                    raise TranslationBackendError("Malformed gtx response payload")

                self._gtx_circuit_breaker.record_success()
                gtx_outcome_recorded = True
                return decoded
            finally:
                # GTX fallback never calls record_success/failure on the main clients5 breaker.
                if main_probe_owned:
                    self.circuit_breaker.release_half_open_probe()
                if gtx_probe_owned and not gtx_outcome_recorded:
                    self._gtx_circuit_breaker.release_half_open_probe()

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
                if self.source_lang == "ja" and (
                    len(text) > 200
                    or _gtx_encoded_url_len(text, self.source_lang) > _GTX_MAX_URL_BYTES
                ):
                    raw_pieces = _split_ja_gtx_text(text, limit=180)
                    pieces: list[str] = []
                    for raw_piece in raw_pieces:
                        piece_url_len = _gtx_encoded_url_len(raw_piece, self.source_lang)
                        if piece_url_len > _GTX_MAX_URL_BYTES and len(raw_piece) > 1:
                            sub_limit = max(
                                1,
                                int(len(raw_piece) * (_GTX_MAX_URL_BYTES - 120) / piece_url_len),
                            )
                            pieces.extend(_split_ja_gtx_text(raw_piece, limit=sub_limit))
                        else:
                            pieces.append(raw_piece)
                    translated_pieces: list[str] = []
                    for piece in pieces:
                        core = piece.rstrip("\r\n")
                        trail = piece[len(core) :]
                        if core:
                            translated_core = await self._get_gtx_singleton(
                                core, fmt=fmt, stats=stats
                            )
                            if (
                                translated_pieces
                                and translated_pieces[-1]
                                and translated_pieces[-1][-1] in ".!?"
                                and translated_core
                                and translated_core[0].isalnum()
                            ):
                                translated_pieces.append(" ")
                            translated_pieces.append(f"{translated_core}{trail}")
                        else:
                            translated_pieces.append(trail)
                    outs.append("".join(translated_pieces))
                else:
                    outs.append(await self._get_gtx_singleton(text, fmt=fmt, stats=stats))
            except (CircuitBreakerOpenError, TranslationBackendError) as exc:
                if isinstance(exc, TranslationBackendError) and exc.fail_fast:
                    raise
                if self.circuit_breaker.state == "open" and not self._clients5_open_via_5xx:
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
        out_failed_5xx: list[bool] | None = None,
        _split_depth: int = 0,
        _split_budget: list[int] | None = None,
    ) -> list[str | None]:
        max_split_depth = 8
        split_budget = _split_budget if _split_budget is not None else [max(16, len(chunk) * 4)]
        try:
            return list(await self._post_clients5(chunk, fmt=fmt, stats=stats))
        except CircuitBreakerOpenError:
            if self._clients5_open_via_5xx and self._gtx_circuit_breaker.state != "open":
                if out_failed_5xx is not None:
                    out_failed_5xx.append(True)
                return await self._fallback_chunk_to_gtx(chunk, fmt=fmt, stats=stats)
            raise
        except _NeedsBisectionError:
            if len(chunk) > 1 and _split_depth < max_split_depth and split_budget[0] > 0:
                split_budget[0] -= 1
                mid = len(chunk) // 2
                left = await self._translate_chunk(
                    chunk[:mid],
                    fmt=fmt,
                    stats=stats,
                    out_failed_5xx=out_failed_5xx,
                    _split_depth=_split_depth + 1,
                    _split_budget=split_budget,
                )
                right = await self._translate_chunk(
                    chunk[mid:],
                    fmt=fmt,
                    stats=stats,
                    out_failed_5xx=out_failed_5xx,
                    _split_depth=_split_depth + 1,
                    _split_budget=split_budget,
                )
                return left + right
            return await self._fallback_chunk_to_gtx(chunk, fmt=fmt, stats=stats)
        except TranslationBackendError as exc:
            if (
                exc.fail_fast
                or exc.status_code in _RATE_LIMIT_STATUSES
                or (self.circuit_breaker.state == "open" and not self._clients5_open_via_5xx)
            ):
                raise
            # Non-rate-limit upstream errors (e.g. 5xx) go directly to gtx per item.
            if (
                out_failed_5xx is not None
                and exc.status_code is not None
                and exc.status_code >= 500
            ):
                out_failed_5xx.append(True)
            return await self._fallback_chunk_to_gtx(chunk, fmt=fmt, stats=stats)

    async def _translate_texts(
        self,
        texts: Sequence[str],
        *,
        fmt: Literal["html", "text"],
        stats: dict[str, int],
        failed_5xx_indices: set[int] | None = None,
        on_chunk_done: (Callable[[int, Sequence[str | None], bool], Awaitable[None]] | None) = None,
    ) -> list[str | None]:
        """Translate a sequence of masked strings; returns None on items blocked by errors."""
        if not texts:
            return []
        outputs: list[str | None] = [None] * len(texts)
        chunks = _chunk_by_char_budget(
            texts,
            max_chars=self.max_batch_chars,
            max_items=self.max_batch_items,
            max_encoded_bytes=self._max_encoded_bytes,
        )
        chunk_offsets: list[tuple[int, list[str]]] = []
        offset = 0
        for chunk in chunks:
            chunk_offsets.append((offset, chunk))
            offset += len(chunk)

        max_workers = max(1, getattr(self.rate_limiter, "max_concurrency", 1))
        semaphore = asyncio.Semaphore(max_workers)
        first_fail_fast: TranslationBackendError | None = None

        async def _run_chunk(start_offset: int, chunk: list[str]) -> None:
            nonlocal first_fail_fast
            async with semaphore:
                if self._cancel_event is not None and self._cancel_event.is_set():
                    raise asyncio.CancelledError("FreeGoogleTranslator cancelled")
                if stats.get("fail_fast") or (
                    self.circuit_breaker.state == "open" and not self._clients5_open_via_5xx
                ):
                    if first_fail_fast is None:
                        self._raise_if_breaker_exhausted()
                    return
                chunk_5xx: list[bool] = []
                try:
                    translated_chunk = await self._translate_chunk(
                        chunk, fmt=fmt, stats=stats, out_failed_5xx=chunk_5xx
                    )
                except CircuitBreakerOpenError:
                    if first_fail_fast is None:
                        self._raise_if_breaker_exhausted()
                    return
                except TranslationBackendError as exc:
                    if exc.fail_fast and first_fail_fast is None:
                        first_fail_fast = exc
                    if not (exc.fail_fast and self.raise_on_breaker_exhausted):
                        self._raise_if_breaker_exhausted()
                    return
                for idx, val in enumerate(translated_chunk):
                    outputs[start_offset + idx] = val
                    if val is None and chunk_5xx and failed_5xx_indices is not None:
                        failed_5xx_indices.add(start_offset + idx)
                if on_chunk_done is not None:
                    await on_chunk_done(start_offset, translated_chunk, bool(chunk_5xx))

        await gather_or_cancel(
            [_run_chunk(start_offset, chunk) for start_offset, chunk in chunk_offsets]
        )
        if first_fail_fast is not None and self.raise_on_breaker_exhausted:
            raise first_fail_fast
        return outputs
