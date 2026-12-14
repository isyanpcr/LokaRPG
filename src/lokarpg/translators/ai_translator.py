"""Stage 2 Context-Aware Batch AI Translator with sliding window and refusal recovery."""

from __future__ import annotations

import asyncio
import json
import random
import re
import threading
import time
from collections import Counter, OrderedDict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal, Self

import httpx

from lokarpg.core.cache import (
    AsyncCacheWriter,
    TranslationCache,
    build_cache_key,
    hash_source_text,
)
from lokarpg.core.models import (
    BatchTranslationResult,
    CacheEntry,
    DatabaseTerms,
    GameStyleProfile,
    GlossaryTerm,
    NormalizationState,
    ParsedProject,
    QAIssue,
    RefusedSegment,
    ShieldedPayload,
    TextUnit,
    TranslatedItemResult,
    TranslationItem,
    ValidationIssue,
)
from lokarpg.core.qa import check_unit_qa
from lokarpg.core.shield import (
    STAT_ACRONYMS,
    collect_actor_shield_terms,
    collect_safe_speaker_names,
    collect_shield_terms,
    is_common_english_term,
    is_neutral_cross_speaker_dialogue,
    make_dedup_key,
    normalize_for_translation,
    restore_normalization,
    shield_text,
    tokenize_mv_escapes,
    unshield_text,
)
from lokarpg.core.validator import validate_translation
from lokarpg.l10n.en_id.postedit import (
    DEFAULT_DEITY_NYA_WHITELIST,
    _cleanup_punctuation,
    _fix_misused_deity_nya,
)
from lokarpg.translators.ai_client import (
    AIChatResult,
    AIClient,
    AIOutputFormat,
    AIProviderConfig,
    count_tokens_estimate,
    detect_textual_refusal,
    is_translategemma,
    strip_code_fences,
)
from lokarpg.translators.base import (
    AsyncRateLimiter,
    BackendTelemetry,
    CircuitBreaker,
    CircuitBreakerOpenError,
    PauseableBackendError,
    TokenBucketPacer,
    TranslationBackendError,
    gather_or_cancel,
)
from lokarpg.translators.free_google import ShortPhraseDict, _is_nonverbal_onomatopoeia

_BR_TAG_RE = re.compile(r"<BR>", re.IGNORECASE)
_WORD_TOKEN_RE = re.compile(r"\w+")
_RE_I_UNICODE_QUIRK_CHARS = frozenset("\u0130\u0131\u017f\u212aßẞςσµμ")
_RE_I_FOLD_MAP = str.maketrans(
    {
        "\u0130": "i",
        "\u0131": "i",
        "\u017f": "s",
        "\u212a": "k",
        "\u1e9e": "ß",
        "\u03c2": "σ",
        "\u03a3": "σ",
        "\u00b5": "μ",
        "\u039c": "μ",
        "\u1fbe": "ι",
        "\u03d0": "β",
        "\u03d1": "θ",
        "\u03d5": "φ",
        "\u03d6": "π",
        "\u03f0": "κ",
        "\u03f1": "ρ",
        "\u03f5": "ε",
        "\u1e9b": "ṡ",
        "\ufb05": "\ufb06",
        "\u0390": "\u1fd3",
        "\u03b0": "\u1fe3",
        "\u1c80": "в",
        "\u1c81": "д",
        "\u1c82": "о",
        "\u1c83": "с",
        "\u1c84": "т",
        "\u1c85": "т",
        "\u1c86": "ъ",
        "\u1c87": "ѣ",
        "\u1c88": "ꙋ",
    }
)


def _fold_token_text(text: str) -> str:
    return text.lower() if text.isascii() else text.translate(_RE_I_FOLD_MAP).lower()


_FORMFEED_YANFLY_RE = re.compile(r"\x0c([ibr])", re.IGNORECASE)
_BACKSPACE_YANFLY_RE = re.compile(r"\x08([ibr]?)", re.IGNORECASE)
_NO_NEW_TAG_RULE = (
    "Never alter placeholders (do not add colon labels, asterisks, or closing tags) "
    "and never wrap normal words in new <...> tags."
)
_QA_RETRY_CODES: frozenset[str] = frozenset(
    {
        "qa_untranslated_exact",
        "qa_still_english",
        "qa_forbidden_word",
        "qa_forbidden_format",
        "qa_lost_number",
        "qa_glossary_mismatch",
        "qa_repetition",
        "qa_tag_leak",
    }
)
_TAIL_GRACE_ITEMS = 3


def _format_retry_feedback(
    is_refusal: bool,
    fail_reason: str | None,
    fail_issues: Sequence[ValidationIssue],
) -> tuple[str, ...]:
    if is_refusal:
        return ()
    if fail_issues:
        return tuple(f"[{iss.code}] {iss.message}" for iss in fail_issues)
    if fail_reason:
        return (f"Previous attempt failed ({fail_reason}). Return a valid translation.",)
    return ()


@dataclass(frozen=True)
class _RepairCandidate:
    prep: Any
    retry_fmt: Literal["json_schema", "jsonl", "plain_text"]
    fail_reason: str | None
    fail_issues: tuple[ValidationIssue, ...]
    feedback: tuple[str, ...]


def _recover_malformed_json_escapes(text: str) -> str:
    """Restore \\fi/\\fb/\\fr when an LLM emits single-backslash \\f or \\b in JSON."""
    if "\x0c" not in text and "\x08" not in text:
        return text
    out = _FORMFEED_YANFLY_RE.sub(lambda m: f"\\f{m.group(1)}", text)

    def _replace_bs(match: re.Match[str]) -> str:
        suffix = match.group(1)
        if suffix.lower() in ("i", "r"):
            return f"\\f{suffix}"
        return "\\fb"

    out = _BACKSPACE_YANFLY_RE.sub(_replace_bs, out)
    return out.replace("\x0c", "")


_INDONESIAN_PRAGMATIC_RULES = (
    "Casualness tiers: tier_1_sopan_santai (polite/warm aku-kamu or saya-Anda; keep -kan/-i "
    "verbs like lupakan/memberikan), tier_2_santai_natural (everyday aku-kamu with soft "
    "particles kok/sih/nih/deh and natural -in verbs), tier_3_sangat_gaul (very casual gue/lu "
    "buddies when genre allows). "
    "Dialogue unity & EN->ID pragmatics: read 1 line before/after and merge or split choppy "
    "clauses mid-sentence so Indonesian flows naturally while keeping 100% ending punctuation "
    "parity; distinguish kami (exclusive) vs kita (inclusive); reorder English tail phrases "
    "(', you know', ', though', ', I swear', ', honestly') to the start (Sumpah, Jujur, Kamu "
    "tahu kan) or soft particles (kan/sih/dong/ya); drop filler 'Well,'/'So,' and "
    "non-corrective 'actually' (sebenarnya -> kok/sih); avoid rendering emotional 'tired/sick "
    "of' as physical 'capek banget' (use muak/pusing/enek); translate empathy checks like "
    "'Are you okay?' as 'Kamu gak apa-apa?' (never 'Kamu okay?') and negative-question 'No.' "
    "as 'Nggak kok.'; keep mid-sentence emphasis lowercase unless shouting a whole phrase; "
    "write 'kayak' (like/as if), never 'kaya'; write 'lho' not 'loh'; format clock times "
    "with a dot (08.00, 14.30), decimals with comma (1,5x), and preserve all currency symbols "
    "(£, $, €, ¥, ₩, etc.) and source numeric formats verbatim (never spell currency symbols "
    "into words like poundsterling or dolar); localize time-skips (4 minutes later -> 4 menit "
    "kemudian); use "
    "Indonesian D-M head-first order for items/skills (Pedang Besi, Ramuan Penyembuh); infer "
    "short 1-3 word lines from neighboring context; allow max 2 archaic words per line only "
    "for nobles/elders/lore without mixing modern slang. "
    "Register consistency & naturalization: in casual dialogue using particles "
    "(nggak, deh, sih, dong), "
    "render 'I think'/'I guess' as 'Kayaknya' instead of stiff mixed 'Aku rasa ... nggak ... deh'; "
    "use 'nggak' consistently in casual register (never mix with 'gak'), keep '-nya' lowercase "
    "for non-deity characters (never '-Nya'), and never mix 'saya' with 'kamu' in the same "
    "sentence or speaker; "
    "avoid literal English letter cliches like 'Semoga surat ini menjumpaimu dalam keadaan baik' "
    "('I hope this letter finds you well') unless the speaker is genuinely archaic—use natural "
    "'Semoga kabarmu baik-baik saja' or 'Semoga kamu selalu sehat'; translate terms of endearment "
    "(sweetheart, honey, dear, kiddo, buddy, pal) contextually by age and relationship rather than "
    "stiff literal glosses. "
    "Zero-tolerance bans: avoid textbook connectors in casual chat (tetapi, mengapa, "
    "memiliki, sehingga, dapat -> use tapi, kenapa, punya, jadi, bisa), stiff KBBI tech "
    "calques (swafoto, gawai, telepon genggam/seluler, surel, pos-el, daring, luring, laman, "
    "pranala, tetikus, papan ketik/tombol -> use selfie, HP, email, online, offline, situs, "
    "link, mouse, keyboard), machine artifacts (kelekatan, baal, selerang, selarang, tetemu, "
    "browsertku, ya/oh tuhanku), digit-2 reduplication (bener2), hyphenated decades (90-an -> "
    "tahun 90an), or hyphenated loanword affixes/clitics (ngechat, dighosting, vibesnya, HPmu, "
    "makeup, nonstop; keep -nya directly on base words, never hyphenated after escape tags) "
    "and keep ending punctuation/emojis verbatim. "
    "Protected terms & loanwords: keep placeholder tags (such as <T0>, <T1>) and glossary "
    "entries only when referring to "
    "proper names or unique entities contextually (never leave common English nouns untranslated "
    "in ordinary dialogue); keep popular culinary/cultural loanwords natural in Indonesian "
    "(cheesecake, ramen, pizza, pancake, cupcake, croissant, sushi, latte; never 'kue keju')."
)


def _resolve_pronoun_guidance(
    style_profile: GameStyleProfile,
    speaker: str,
    addressee: str | None,
) -> dict[str, str] | None:
    pr = style_profile.resolve_pronouns(speaker, addressee)
    if pr is None:
        return None
    sp_rule = style_profile.pronoun_matrix.get(speaker)
    tier = sp_rule.casualness_tier if sp_rule is not None else style_profile.default_casualness_tier
    guidance: dict[str, str] = {
        "self": pr.self_pronoun,
        "other": pr.other_pronoun,
        "tone": pr.tone,
        "casualness_tier": tier,
    }
    if sp_rule is not None and sp_rule.emotional_style_shifts:
        guidance["emotional_style_shifts"] = sp_rule.emotional_style_shifts
    return guidance


_TRANSLATION_BATCH_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "translations": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "text": {"type": "string"},
                },
                "required": ["id", "text"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["translations"],
    "additionalProperties": False,
}


@dataclass(frozen=True)
class _PreparedItem:
    index: int
    item: TranslationItem
    state: NormalizationState
    protected_terms: tuple[str, ...] | None = None


@dataclass(frozen=True)
class _SceneBatch:
    indices: tuple[int, ...]
    prev_context: tuple[str, ...]
    next_context: tuple[str, ...]


def _extract_plain_text_haystack(texts: Sequence[str]) -> str:
    if not texts:
        return ""
    plain_spans: list[str] = []
    for text in texts:
        if not text:
            continue
        if (
            "\\" not in text
            and "<" not in text
            and "%" not in text
            and "if(" not in text
            and "en(" not in text
        ):
            plain_spans.append(text)
        else:
            for tok in tokenize_mv_escapes(text):
                if tok.kind == "TEXT":
                    plain_spans.append(tok.raw)
    return "\n".join(plain_spans) if plain_spans else ""


@dataclass(frozen=True)
class _GlossaryIndex:
    """Pre-compiled boundary patterns and \\w+-token inverted index for a glossary."""

    glossary_entries: dict[str, GlossaryTerm]
    term_order: dict[str, int]
    token_index: dict[str, list[tuple[str, re.Pattern[str], tuple[str, ...]]]]
    fallback_patterns: tuple[tuple[str, re.Pattern[str]], ...]
    fallback_any_re: re.Pattern[str] | None
    translate_lower_terms: frozenset[str]
    protectable_keep_terms: dict[str, str]

    @classmethod
    def from_glossary(
        cls,
        glossary: Mapping[str, GlossaryTerm] | Sequence[tuple[str, GlossaryTerm]],
    ) -> _GlossaryIndex:
        items = glossary if isinstance(glossary, Sequence) else tuple(glossary.items())
        glossary_entries = dict(items)
        term_order: dict[str, int] = {}
        indexed_candidates: list[tuple[str, re.Pattern[str], tuple[str, ...]]] = []
        fallback_patterns: list[tuple[str, re.Pattern[str]]] = []
        fallback_cleaned: list[str] = []
        token_freq: Counter[str] = Counter()
        lower_modes: dict[str, str] = {}
        protectable_keep_terms: dict[str, str] = {}

        for idx, (term, entry) in enumerate(items):
            cleaned = term.strip()
            if not cleaned:
                continue
            lower_modes[cleaned.lower()] = entry.mode
            if (
                entry.mode == "keep"
                and cleaned.upper() not in STAT_ACRONYMS
                and (entry.category == "Actors" or not is_common_english_term(cleaned))
            ):
                protectable_keep_terms[term] = cleaned

            term_order[term] = idx
            pat = _compile_boundary_pattern(cleaned, ignore_case=True)
            if "\u0345" not in cleaned:
                tokens = tuple(dict.fromkeys(_WORD_TOKEN_RE.findall(_fold_token_text(cleaned))))
                if tokens:
                    indexed_candidates.append((term, pat, tokens))
                    token_freq.update(tokens)
                    continue
            fallback_patterns.append((term, pat))
            fallback_cleaned.append(cleaned)

        token_index = _build_token_index(indexed_candidates, token_freq)
        fallback_any_re = (
            re.compile(
                "|".join(
                    re.escape(c) for c in sorted(fallback_cleaned, key=lambda s: (-len(s), s))
                ),
                re.IGNORECASE,
            )
            if fallback_cleaned
            else None
        )
        translate_lower_terms = frozenset(
            k_low for k_low, mode in lower_modes.items() if mode == "translate"
        )
        return cls(
            glossary_entries=glossary_entries,
            term_order=term_order,
            token_index=token_index,
            fallback_patterns=tuple(fallback_patterns),
            fallback_any_re=fallback_any_re,
            translate_lower_terms=translate_lower_terms,
            protectable_keep_terms=protectable_keep_terms,
        )

    def match_keys(self, texts: Sequence[str]) -> set[str]:
        if not self.term_order or not texts:
            return set()
        haystack = _extract_plain_text_haystack(texts)
        if not haystack:
            return set()
        matched_set: set[str] = set()
        if not haystack.isascii() and "\u0345" in haystack:
            for candidates in self.token_index.values():
                for term, pat, _ in candidates:
                    if pat.search(haystack) is not None:
                        matched_set.add(term)
            for term, pat in self.fallback_patterns:
                if pat.search(haystack) is not None:
                    matched_set.add(term)
            return matched_set
        if self.token_index:
            haystack_tokens = set(_WORD_TOKEN_RE.findall(_fold_token_text(haystack)))
            if haystack_tokens:
                _match_indexed_terms(haystack, haystack_tokens, self.token_index, matched_set)
        if self.fallback_any_re is not None and self.fallback_any_re.search(haystack) is not None:
            for term, pat in self.fallback_patterns:
                if pat.search(haystack) is not None:
                    matched_set.add(term)
        return matched_set

    def match_terms(self, texts: Sequence[str]) -> dict[str, GlossaryTerm]:
        matched_set = self.match_keys(texts)
        if not matched_set:
            return {}
        if len(matched_set) == 1:
            term = next(iter(matched_set))
            return {term: self.glossary_entries[term]}
        return {
            term: self.glossary_entries[term]
            for term in sorted(matched_set, key=self.term_order.__getitem__)
        }


_GLOSSARY_INDEX_CACHE_MAX = 8
_GLOSSARY_INDEX_LOCK = threading.Lock()
_GLOSSARY_INDEX_CACHE: OrderedDict[
    int,
    tuple[tuple[tuple[str, GlossaryTerm], ...], _GlossaryIndex],
] = OrderedDict()


def _get_glossary_index(glossary: Mapping[str, GlossaryTerm]) -> _GlossaryIndex:
    gid = id(glossary)
    items = tuple(glossary.items())
    with _GLOSSARY_INDEX_LOCK:
        cached = _GLOSSARY_INDEX_CACHE.get(gid)
        if cached is not None and cached[0] == items:
            _GLOSSARY_INDEX_CACHE.move_to_end(gid)
            return cached[1]
    index = _GlossaryIndex.from_glossary(items)
    with _GLOSSARY_INDEX_LOCK:
        _GLOSSARY_INDEX_CACHE[gid] = (items, index)
        _GLOSSARY_INDEX_CACHE.move_to_end(gid)
        while len(_GLOSSARY_INDEX_CACHE) > _GLOSSARY_INDEX_CACHE_MAX:
            _GLOSSARY_INDEX_CACHE.popitem(last=False)
    return index


def filter_batch_glossary(
    glossary: Mapping[str, GlossaryTerm],
    texts: Sequence[str],
    *,
    _index: _GlossaryIndex | None = None,
) -> dict[str, GlossaryTerm]:
    """Filter glossary terms appearing in plain TEXT spans using word boundaries."""
    if not glossary or not texts:
        return {}
    index = _index if _index is not None else _get_glossary_index(glossary)
    return index.match_terms(texts)


def _infer_event_id_from_unit(unit_id: str, location: str) -> str:
    if ":cmd" in unit_id:
        return unit_id.split(":cmd", 1)[0]
    if location == "displayName":
        return "displayName"
    return location


def _has_re_i_quirk_chars(text: str) -> bool:
    return any(ch in _RE_I_UNICODE_QUIRK_CHARS for ch in text)


def _compile_boundary_pattern(term: str, *, ignore_case: bool = False) -> re.Pattern[str]:
    left = r"(?<!\w)" if term[0].isalnum() or term[0] == "_" else ""
    right = r"(?!\w)" if term[-1].isalnum() or term[-1] == "_" else ""
    flags = re.IGNORECASE if ignore_case else 0
    return re.compile(f"{left}{re.escape(term)}{right}", flags)


def _compile_case_variants_boundary_pattern(term: str) -> re.Pattern[str]:
    variants: list[str] = [term]
    if term and term.islower():
        title = term[0].upper() + term[1:]
        if title not in variants:
            variants.append(title)
    upper = term.upper()
    if upper not in variants:
        variants.append(upper)
    left = r"(?<!\w)" if term[0].isalnum() or term[0] == "_" else ""
    right = r"(?!\w)" if term[-1].isalnum() or term[-1] == "_" else ""
    joined = "|".join(re.escape(v) for v in variants)
    return re.compile(f"{left}(?:{joined}){right}")


def _match_indexed_terms(
    src: str,
    unit_tokens: set[str],
    index: dict[str, list[tuple[str, re.Pattern[str], tuple[str, ...]]]],
    matched_set: set[str],
) -> None:
    for tok in unit_tokens:
        candidates = index.get(tok)
        if not candidates:
            continue
        for term, pat, other_tokens in candidates:
            if (not other_tokens or all(ot in unit_tokens for ot in other_tokens)) and pat.search(
                src
            ) is not None:
                matched_set.add(term)


def _build_token_index(
    entries: Sequence[tuple[str, re.Pattern[str], tuple[str, ...]]],
    freq: Counter[str],
) -> dict[str, list[tuple[str, re.Pattern[str], tuple[str, ...]]]]:
    index: dict[str, list[tuple[str, re.Pattern[str], tuple[str, ...]]]] = {}
    for term, pat, tokens in entries:
        anchor = min(tokens, key=freq.__getitem__)
        other_tokens = tuple(tok for tok in tokens if tok != anchor)
        index.setdefault(anchor, []).append((term, pat, other_tokens))
    return index


def translation_items_from_parsed(
    parsed: ParsedProject,
    database: DatabaseTerms | None = None,
) -> list[TranslationItem]:
    """Convert extracted ParsedProject units into TranslationItems with scene metadata."""
    db = database or parsed.profile.database
    all_terms = collect_shield_terms(db)
    actor_terms = collect_actor_shield_terms(db)
    npc_speaker_terms = collect_safe_speaker_names(
        parsed.units,
        exclude_terms=(*all_terms, *actor_terms),
    )

    term_patterns: list[tuple[str, re.Pattern[str]]] = []
    indexed_term_candidates: list[tuple[str, re.Pattern[str], tuple[str, ...]]] = []
    fallback_term_patterns: list[tuple[str, re.Pattern[str]]] = []
    term_token_freq: Counter[str] = Counter()
    for term in all_terms:
        use_ignore_case = any(ch.isspace() for ch in term) or term.isupper()
        pat = (
            _compile_boundary_pattern(term, ignore_case=True)
            if use_ignore_case
            else _compile_case_variants_boundary_pattern(term)
        )
        term_patterns.append((term, pat))
        if not _has_re_i_quirk_chars(term):
            tokens = tuple(dict.fromkeys(tok.lower() for tok in _WORD_TOKEN_RE.findall(term)))
            if tokens:
                indexed_term_candidates.append((term, pat, tokens))
                term_token_freq.update(tokens)
                continue
        fallback_term_patterns.append((term, pat))
    term_index = _build_token_index(indexed_term_candidates, term_token_freq)
    sorted_fallback_terms = sorted(
        fallback_term_patterns,
        key=lambda pair: (-len(pair[0]), pair[0]),
    )
    fallback_term_any_re = (
        re.compile(
            "|".join(re.escape(term) for term, _ in sorted_fallback_terms),
            re.IGNORECASE,
        )
        if sorted_fallback_terms
        else None
    )

    exact_candidates: list[tuple[str, re.Pattern[str], tuple[str, ...]]] = []
    upper_candidates: list[tuple[str, re.Pattern[str], tuple[str, ...]]] = []
    exact_freq: Counter[str] = Counter()
    upper_freq: Counter[str] = Counter()
    fallback_actor_patterns: list[tuple[str, re.Pattern[str], re.Pattern[str]]] = []
    for term in (*actor_terms, *npc_speaker_terms):
        exact_pat = _compile_boundary_pattern(term)
        upper_term = term.upper()
        upper_pat = _compile_boundary_pattern(upper_term)
        exact_tokens = tuple(dict.fromkeys(_WORD_TOKEN_RE.findall(term)))
        upper_tokens = tuple(dict.fromkeys(_WORD_TOKEN_RE.findall(upper_term)))
        if exact_tokens and upper_tokens:
            exact_candidates.append((term, exact_pat, exact_tokens))
            upper_candidates.append((term, upper_pat, upper_tokens))
            exact_freq.update(exact_tokens)
            upper_freq.update(upper_tokens)
            continue
        fallback_actor_patterns.append((term, exact_pat, upper_pat))
    actor_exact_index = _build_token_index(exact_candidates, exact_freq)
    actor_upper_index = _build_token_index(upper_candidates, upper_freq)
    sorted_fallback_actors = sorted(
        fallback_actor_patterns,
        key=lambda triple: (-len(triple[0]), triple[0]),
    )
    fallback_actor_exact_any_re = (
        re.compile("|".join(re.escape(term) for term, _, _ in sorted_fallback_actors))
        if sorted_fallback_actors
        else None
    )
    fallback_actor_upper_any_re = (
        re.compile("|".join(re.escape(term.upper()) for term, _, _ in sorted_fallback_actors))
        if sorted_fallback_actors
        else None
    )

    event_by_unit: dict[str, str] = {}
    for block in parsed.dialogue_blocks:
        loc = block.location
        scene_id = f"{loc.container_kind}:{loc.owner_id}:p{loc.page_index}"
        if block.speaker_name_unit_id:
            event_by_unit[block.speaker_name_unit_id] = scene_id
        for uid in block.unit_ids:
            event_by_unit[uid] = scene_id
    for group in parsed.choice_groups:
        loc = group.location
        scene_id = f"{loc.container_kind}:{loc.owner_id}:p{loc.page_index}"
        for c_item in group.items:
            if c_item.unit_id:
                event_by_unit[c_item.unit_id] = scene_id
    for scroll in parsed.scroll_blocks:
        loc = scroll.location
        scene_id = f"{loc.container_kind}:{loc.owner_id}:p{loc.page_index}"
        for seg in scroll.segments:
            if seg.unit_id:
                event_by_unit[seg.unit_id] = scene_id

    built: list[TranslationItem] = []
    for unit in parsed.units:
        if unit.protected_logic or unit.unsupported:
            continue
        src = unit.source_text
        unit_tokens = _WORD_TOKEN_RE.findall(src)
        matched_set: set[str] = set()
        if any(ch in src for ch in _RE_I_UNICODE_QUIRK_CHARS):
            for term, pat in term_patterns:
                if pat.search(src) is not None:
                    matched_set.add(term)
        else:
            if unit_tokens and term_index:
                unit_tokens_lower = {tok.lower() for tok in unit_tokens}
                _match_indexed_terms(src, unit_tokens_lower, term_index, matched_set)
            if fallback_term_any_re is not None and fallback_term_any_re.search(src) is not None:
                for term, pat in fallback_term_patterns:
                    if pat.search(src) is not None:
                        matched_set.add(term)

        is_upper_src = src.isupper()
        if unit_tokens:
            unit_tokens_exact = set(unit_tokens)
            if actor_exact_index:
                _match_indexed_terms(src, unit_tokens_exact, actor_exact_index, matched_set)
            if is_upper_src and actor_upper_index:
                _match_indexed_terms(src, unit_tokens_exact, actor_upper_index, matched_set)
        check_fb_exact = (
            fallback_actor_exact_any_re is not None
            and fallback_actor_exact_any_re.search(src) is not None
        )
        check_fb_upper = (
            is_upper_src
            and fallback_actor_upper_any_re is not None
            and fallback_actor_upper_any_re.search(src) is not None
        )
        if check_fb_exact or check_fb_upper:
            for term, exact_pat, upper_pat in fallback_actor_patterns:
                if (check_fb_exact and exact_pat.search(src) is not None) or (
                    check_fb_upper and upper_pat.search(src) is not None
                ):
                    matched_set.add(term)
        matched_terms = tuple(sorted(matched_set, key=lambda t: (-len(t), t)))
        event_id = event_by_unit.get(unit.unit_id) or _infer_event_id_from_unit(
            unit.unit_id,
            unit.location,
        )
        built.append(
            TranslationItem(
                unit_id=unit.unit_id,
                source_text=src,
                bucket=unit.bucket,
                speaker=unit.speaker,
                protected_terms=matched_terms,
                file_name=unit.file_name,
                event_id=event_id,
            )
        )
    return built


def _can_absorb_tail(
    prev_len: int,
    prev_toks: int,
    tail_len: int,
    tail_toks: int,
    *,
    effective_max_items: int,
    max_batch_tokens: int,
) -> bool:
    # Plain-text mode (effective_max_items <= 1) and full-batch chunks must never merge.
    return (
        effective_max_items > 1
        and 1 <= tail_len <= _TAIL_GRACE_ITEMS
        and tail_len < effective_max_items
        and prev_len + tail_len <= effective_max_items + _TAIL_GRACE_ITEMS
        and prev_toks + tail_toks <= max_batch_tokens
    )


def _scene_key(item: TranslationItem) -> tuple[str, str | None]:
    return (item.file_name, item.event_id)


_OPENROUTER_JSONL_AUTO_HINTS: tuple[str, ...] = (
    ":free",
    "openrouter/free",
    "qwen",
    "mistral",
    "deepseek",
    "gemma",
    "llama",
    "hy4",
)
_HARD_PROVIDER_REFUSAL_REASONS: frozenset[str] = frozenset(
    {
        "gemini_prompt_blocked",
        "gemini_finish_blocked",
        "openai_content_filter",
        "anthropic_refusal",
        "openai_message_refusal",
    }
)


@lru_cache(maxsize=1)
def _default_short_phrases() -> ShortPhraseDict:
    return ShortPhraseDict()


_HYBRID_WORD_RE = re.compile(r"[A-Za-z0-9]+(?:['’-][A-Za-z0-9]+)*")


def classify_hybrid_route(
    item: TranslationItem,
    style_profile: GameStyleProfile | None = None,
    short_phrases: ShortPhraseDict | None = None,
) -> Literal["free", "ai"]:
    """Route non-dialogue/short-phrase/nonverbal units to Free ($0) and narrative DIALOGUE to AI."""
    _ = style_profile
    if item.bucket in ("UI_MENU", "BATTLE_LOG", "SCROLL"):
        return "free"
    state = normalize_for_translation(item.source_text, bucket=item.bucket)
    if state.skip_translation:
        return "free"
    sp_dict = short_phrases if short_phrases is not None else _default_short_phrases()
    if item.bucket == "CHOICE":
        plain = "".join(
            t.raw for t in tokenize_mv_escapes(state.normalized_body) if t.kind == "TEXT"
        )
        words = _HYBRID_WORD_RE.findall(plain)
        if (
            len(words) <= 1
            or sp_dict.lookup(state.normalized_body, "CHOICE") is not None
            or _is_nonverbal_onomatopoeia(state.normalized_body)
        ):
            return "free"
        return "ai"
    if sp_dict.lookup(state.normalized_body, "DIALOGUE") is not None or _is_nonverbal_onomatopoeia(
        state.normalized_body
    ):
        return "free"
    return "ai"


def _effective_output_format(
    config: AIProviderConfig,
) -> Literal["json_schema", "jsonl", "plain_text"]:
    if config.provider == "ollama" and is_translategemma(config.model_id):
        return "plain_text"
    fmt: AIOutputFormat = config.output_format
    if fmt != "auto":
        return fmt
    if config.provider == "openrouter":
        lower_model = config.model_id.strip().lower()
        if any(tok in lower_model for tok in _OPENROUTER_JSONL_AUTO_HINTS):
            return "jsonl"
        return "json_schema"
    if config.provider in ("gemini", "ollama"):
        return "json_schema"
    return "jsonl"


def _parse_batch_output(
    raw_text: str,
    *,
    fmt: Literal["json_schema", "jsonl", "plain_text"],
    expected_count: int,
) -> dict[int, str]:
    cleaned = strip_code_fences(raw_text)
    if not cleaned:
        return {}

    if fmt == "plain_text":
        if expected_count != 1:
            return {}
        return {0: _recover_malformed_json_escapes(cleaned)}

    parsed_map: dict[int, str] = {}
    if fmt == "json_schema":
        try:
            obj = json.loads(cleaned)
        except json.JSONDecodeError:
            return {}
        if isinstance(obj, dict) and isinstance(obj.get("translations"), list):
            for entry in obj["translations"]:
                if (
                    isinstance(entry, dict)
                    and type(entry.get("id")) is int
                    and isinstance(entry.get("text"), str)
                ):
                    parsed_map[entry["id"]] = _recover_malformed_json_escapes(entry["text"])
            return parsed_map
        if (
            isinstance(obj, dict)
            and type(obj.get("id")) is int
            and isinstance(obj.get("text"), str)
        ):
            return {obj["id"]: _recover_malformed_json_escapes(obj["text"])}
        return {}

    # JSONL fallback: parse line-by-line so partial valid lines survive corrupted siblings.
    for line in cleaned.splitlines():
        row_text = line.strip()
        if not row_text:
            continue
        try:
            entry = json.loads(row_text)
        except json.JSONDecodeError:
            continue
        if isinstance(entry, dict) and isinstance(entry.get("translations"), list):
            for item in entry["translations"]:
                if (
                    isinstance(item, dict)
                    and type(item.get("id")) is int
                    and isinstance(item.get("text"), str)
                ):
                    parsed_map[item["id"]] = _recover_malformed_json_escapes(item["text"])
        elif (
            isinstance(entry, dict)
            and type(entry.get("id")) is int
            and isinstance(entry.get("text"), str)
        ):
            parsed_map[entry["id"]] = _recover_malformed_json_escapes(entry["text"])
    return parsed_map


def _effective_protected_terms(
    item: TranslationItem,
    style_profile: GameStyleProfile | None,
    normalized_body: str,
    *,
    _index: _GlossaryIndex | None = None,
) -> tuple[str, ...]:
    terms: set[str] = {
        t.strip()
        for t in item.protected_terms
        if t.strip() and t.strip().upper() not in STAT_ACRONYMS and not is_common_english_term(t)
    }
    if style_profile is None:
        return tuple(sorted(terms, key=lambda t: (-len(t), t)))

    index = _index if _index is not None else _get_glossary_index(style_profile.glossary)
    translate_lower = index.translate_lower_terms
    # Remove any term explicitly overridden as 'translate' in Stage 1/human YAML profile.
    filtered: set[str] = {t for t in terms if t.lower() not in translate_lower}

    # Also protect active glossary 'keep' terms unless generic non-Actor common words.
    if index.term_order and normalized_body:
        for term in index.match_keys((normalized_body,)):
            cleaned = index.protectable_keep_terms.get(term)
            if cleaned is not None:
                filtered.add(cleaned)

    return tuple(sorted(filtered, key=lambda t: (-len(t), t)))


class AITranslator:
    """Mode 2 Context-Aware AI Batch Translator implementing TranslatorBackend."""

    def __init__(
        self,
        config: AIProviderConfig,
        *,
        style_profile: GameStyleProfile | None = None,
        cache: TranslationCache | None = None,
        client: AIClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        circuit_breaker: CircuitBreaker | None = None,
        rate_limiter: AsyncRateLimiter | None = None,
        pacer: TokenBucketPacer | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
        rng: Callable[[], float] = random.random,
        max_batch_items: int = 20,
        max_batch_tokens: int = 2000,
        prev_context_lines: int = 5,
        next_context_lines: int = 2,
        max_singleton_retries: int = 2,
        prompt_ver: str = "v1",
        register: Literal["santai", "netral", "formal"] | None = None,
        use_short_phrases: bool = True,
        short_phrases_path: Path | None = None,
        qa_retry_enabled: bool = False,
        pack_micro_scenes: bool = True,
        micro_scene_max_items: int = 15,
        telemetry: BackendTelemetry | None = None,
    ) -> None:
        self.config = config
        self.provider_name = config.provider
        self.model_id = config.model_id
        self.style_profile = style_profile
        self.cache = cache
        self._owns_client = client is None
        self._client = client or AIClient(
            config,
            transport=transport,
            circuit_breaker=circuit_breaker,
            rate_limiter=rate_limiter,
            pacer=pacer,
            sleep_fn=sleep_fn,
            clock=clock,
            rng=rng,
            telemetry=telemetry,
        )
        self.telemetry = self._client.telemetry
        self.max_batch_items = max(1, max_batch_items)
        self.max_batch_tokens = max(100, max_batch_tokens)
        self.prev_context_lines = max(0, prev_context_lines)
        self.next_context_lines = max(0, next_context_lines)
        self.max_singleton_retries = max(0, max_singleton_retries)
        self.prompt_ver = prompt_ver
        self.register = register
        self.use_short_phrases = use_short_phrases
        self.short_phrases = ShortPhraseDict(short_phrases_path) if use_short_phrases else None
        self.qa_retry_enabled = qa_retry_enabled
        self.pack_micro_scenes = pack_micro_scenes
        self.micro_scene_max_items = max(1, micro_scene_max_items)
        self._cached_ctx_index: tuple[int, int, str | None, str | None, dict[str, int]] | None = (
            None
        )
        self._profile_hashes_for: GameStyleProfile | None = None
        self._profile_glossary_len: int = -1
        self._profile_pronoun_len: int = -1
        self._profile_hashes: tuple[str, str, str] = ("none", "none", "none")
        if style_profile is not None:
            self._refresh_profile_hashes(style_profile)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close the owned AIClient instance."""
        if self._owns_client:
            await self._client.aclose()

    @property
    def effective_prompt_ver(self) -> str:
        """Return prompt version tag including any explicit register override."""
        return f"{self.prompt_ver}:{self.register}" if self.register else self.prompt_ver

    @staticmethod
    def _effective_speaker_id(item: TranslationItem) -> str:
        return f"{item.speaker}->{item.addressee}" if item.addressee else item.speaker

    def _refresh_profile_hashes(self, prof: GameStyleProfile) -> tuple[str, str, str]:
        hashes = (
            prof.glossary_hash(),
            prof.pronoun_matrix_hash(),
            prof.style_guide_hash(),
        )
        self._profile_hashes = hashes
        self._profile_glossary_len = len(prof.glossary)
        self._profile_pronoun_len = len(prof.pronoun_matrix)
        self._profile_hashes_for = prof
        return hashes

    def _resolved_profile_hashes(self) -> tuple[str, str, str]:
        prof = self.style_profile
        if prof is None:
            return ("none", "none", "none")
        if (
            prof is not self._profile_hashes_for
            or len(prof.glossary) != self._profile_glossary_len
            or len(prof.pronoun_matrix) != self._profile_pronoun_len
        ):
            return self._refresh_profile_hashes(prof)
        return self._profile_hashes

    def _resolved_glossary_index(self) -> _GlossaryIndex | None:
        prof = self.style_profile
        if prof is None:
            return None
        return _get_glossary_index(prof.glossary)

    def _build_key(self, item: TranslationItem) -> str:
        glossary_h, pronoun_h, style_h = self._resolved_profile_hashes()
        return build_cache_key(
            mode="ai_cerdas",
            provider=self.config.provider,
            model_id=self.config.model_id,
            prompt_ver=self.effective_prompt_ver,
            glossary_hash=glossary_h,
            pronoun_matrix_hash=pronoun_h,
            style_guide_hash=style_h,
            speaker_id=self._effective_speaker_id(item),
            context_bucket=item.bucket,
            normalized_source=item.source_text,
        )

    def _build_scene_batches(
        self,
        all_items: Sequence[TranslationItem],
        pending_indices: Sequence[int],
        *,
        effective_max_items: int,
        context_items: Sequence[TranslationItem] | None = None,
    ) -> list[_SceneBatch]:
        if not pending_indices:
            return []

        # Split pending items into contiguous single-scene runs.
        scene_runs: list[tuple[tuple[str, str | None], list[int], list[int]]] = []
        for pos in pending_indices:
            item = all_items[pos]
            scene = _scene_key(item)
            toks, _ = count_tokens_estimate(item.source_text, self.config.model_id)
            if scene_runs and scene_runs[-1][0] == scene:
                scene_runs[-1][1].append(pos)
                scene_runs[-1][2].append(toks)
            else:
                scene_runs.append((scene, [pos], [toks]))

        micro_limit = min(self.micro_scene_max_items, effective_max_items)
        file_pending_counts = Counter(all_items[pos].file_name for pos in pending_indices)

        # Pack consecutive micro-scenes (same file or consecutive micro-maps) within limits.
        groups: list[list[int]] = []
        group_tokens: list[int] = []
        group_packable: list[bool] = []
        file_group_is_micromap: list[bool] = []

        for scene, run_positions, run_toks in scene_runs:
            total_run_toks = sum(run_toks)
            is_micro = (
                self.pack_micro_scenes
                and len(run_positions) <= micro_limit
                and total_run_toks <= self.max_batch_tokens
            )
            cur_is_micromap = file_pending_counts[scene[0]] <= micro_limit
            if is_micro:
                can_pack = False
                if groups and group_packable[-1] and effective_max_items > 1:
                    same_file = all_items[groups[-1][-1]].file_name == scene[0]
                    if same_file or (file_group_is_micromap[-1] and cur_is_micromap):
                        prev_len = len(groups[-1])
                        prev_toks = group_tokens[-1]
                        run_len = len(run_positions)
                        within_std = (
                            prev_len + run_len <= effective_max_items
                            and prev_toks + total_run_toks <= self.max_batch_tokens
                        )
                        can_pack = within_std or _can_absorb_tail(
                            prev_len,
                            prev_toks,
                            run_len,
                            total_run_toks,
                            effective_max_items=effective_max_items,
                            max_batch_tokens=self.max_batch_tokens,
                        )
                if can_pack:
                    groups[-1].extend(run_positions)
                    group_tokens[-1] += total_run_toks
                else:
                    groups.append(list(run_positions))
                    group_tokens.append(total_run_toks)
                    group_packable.append(True)
                    file_group_is_micromap.append(cur_is_micromap)
                continue

            # Non-micro or oversized scene: split cleanly into single-scene chunks.
            scene_chunks: list[tuple[list[int], int]] = []
            cur_chunk: list[int] = []
            cur_chunk_toks = 0
            for pos, toks in zip(run_positions, run_toks):
                if cur_chunk and (
                    len(cur_chunk) >= effective_max_items
                    or cur_chunk_toks + toks > self.max_batch_tokens
                ):
                    scene_chunks.append((cur_chunk, cur_chunk_toks))
                    cur_chunk = [pos]
                    cur_chunk_toks = toks
                else:
                    cur_chunk.append(pos)
                    cur_chunk_toks += toks
            if cur_chunk:
                scene_chunks.append((cur_chunk, cur_chunk_toks))
            if len(scene_chunks) >= 2:
                prev_chunk, prev_toks = scene_chunks[-2]
                tail_chunk, tail_toks = scene_chunks[-1]
                if _can_absorb_tail(
                    len(prev_chunk),
                    prev_toks,
                    len(tail_chunk),
                    tail_toks,
                    effective_max_items=effective_max_items,
                    max_batch_tokens=self.max_batch_tokens,
                ):
                    prev_chunk.extend(tail_chunk)
                    scene_chunks[-2] = (prev_chunk, prev_toks + tail_toks)
                    scene_chunks.pop()
            for chunk, chunk_toks in scene_chunks:
                groups.append(chunk)
                group_tokens.append(chunk_toks)
                group_packable.append(False)
                file_group_is_micromap.append(False)

        ctx_pos_by_id: dict[str, int] = {}
        if context_items is not None:
            first_uid = context_items[0].unit_id if context_items else None
            last_uid = context_items[-1].unit_id if context_items else None
            cache_sig = (id(context_items), len(context_items), first_uid, last_uid)
            cached = self._cached_ctx_index
            if cached is not None and cached[:4] == cache_sig:
                ctx_pos_by_id = cached[4]
            else:
                ctx_pos_by_id = {it.unit_id: idx for idx, it in enumerate(context_items)}
                self._cached_ctx_index = (*cache_sig, ctx_pos_by_id)

        batches: list[_SceneBatch] = []
        for group in groups:
            scenes_in_group = {_scene_key(all_items[pos]) for pos in group}
            if len(scenes_in_group) > 1:
                batches.append(
                    _SceneBatch(
                        indices=tuple(group),
                        prev_context=(),
                        next_context=(),
                    )
                )
                continue

            batch_scene = next(iter(scenes_in_group))
            first_item = all_items[group[0]]
            last_item = all_items[group[-1]]
            if (
                context_items is not None
                and first_item.unit_id in ctx_pos_by_id
                and last_item.unit_id in ctx_pos_by_id
            ):
                ctx_seq = context_items
                first_pos = ctx_pos_by_id[first_item.unit_id]
                last_pos = ctx_pos_by_id[last_item.unit_id]
            else:
                ctx_seq = all_items
                first_pos = group[0]
                last_pos = group[-1]

            prev_lines: list[str] = []
            scan = first_pos - 1
            while scan >= 0 and len(prev_lines) < self.prev_context_lines:
                cand = ctx_seq[scan]
                if _scene_key(cand) != batch_scene:
                    break
                if cand.source_text.strip():
                    prev_lines.append(f"[{cand.speaker}] {cand.source_text}")
                scan -= 1
            prev_lines.reverse()

            next_lines: list[str] = []
            scan = last_pos + 1
            while scan < len(ctx_seq) and len(next_lines) < self.next_context_lines:
                cand = ctx_seq[scan]
                if _scene_key(cand) != batch_scene:
                    break
                if cand.source_text.strip():
                    next_lines.append(f"[{cand.speaker}] {cand.source_text}")
                scan += 1

            batches.append(
                _SceneBatch(
                    indices=tuple(group),
                    prev_context=tuple(prev_lines),
                    next_context=tuple(next_lines),
                )
            )
        return batches

    def _build_prompts(
        self,
        prepared: Sequence[_PreparedItem],
        payloads: Sequence[ShieldedPayload],
        *,
        fmt: Literal["json_schema", "jsonl", "plain_text"],
        prev_context: Sequence[str],
        next_context: Sequence[str],
        retry_feedback: Sequence[str] = (),
    ) -> tuple[str, str]:
        tone_hint = (
            self.style_profile.genre_and_tone
            if self.style_profile
            else "Natural Indonesian RPG localization."
        )
        if self.style_profile:
            tone_hint += f" Default casualness tier: {self.style_profile.default_casualness_tier}."
            if self.style_profile.genre_guard:
                tone_hint += (
                    " Genre guard (style/slang only; never turn explicit modern/tech source "
                    f"terms into fantasy euphemisms): {self.style_profile.genre_guard}."
                )
        if self.register == "santai":
            tone_hint += " Default register when no override applies: santai (aku/kamu)."
        elif self.register == "netral":
            tone_hint += " Default register when no override applies: netral (aku/Anda)."
        elif self.register == "formal":
            tone_hint += " Default register when no override applies: formal (saya/Anda)."

        raw_texts = [p.state.normalized_body for p in prepared]
        active_glossary = (
            filter_batch_glossary(
                self.style_profile.glossary,
                raw_texts,
                _index=self._resolved_glossary_index(),
            )
            if self.style_profile
            else {}
        )
        glossary_hints: list[str] = []
        for term, entry in sorted(active_glossary.items()):
            if entry.mode == "translate":
                glossary_hints.append(f'"{term}" => "{entry.target}"')
            else:
                glossary_hints.append(f'"{term}" => keep verbatim')

        if fmt == "plain_text":
            system_prompt = (
                f"Translate the English RPG line to Indonesian ({tone_hint}). "
                f"{_INDONESIAN_PRAGMATIC_RULES} "
                "Preserve every numbered placeholder verbatim (such as <N1>, <V1>, <C1>, <T0>) "
                f"in natural Indonesian syntax. {_NO_NEW_TAG_RULE} "
                "Output ONLY the translated Indonesian line."
            )
            only = prepared[0]
            only_payload = payloads[0]
            parts = [f"Text: {only_payload.masked_text}"]
            if glossary_hints:
                parts.append("Glossary: " + "; ".join(glossary_hints))
            only_tags = {
                k: v for k, v in sorted(only_payload.inline_map.items()) if k.startswith("<T")
            }
            if only_tags:
                parts.append("Keep tags: " + ", ".join(f"{k}={v}" for k, v in only_tags.items()))
            if self.style_profile:
                guidance = _resolve_pronoun_guidance(
                    self.style_profile,
                    only.item.speaker,
                    only.item.addressee,
                )
                if guidance is not None:
                    shift_info = (
                        f"; shifts={guidance['emotional_style_shifts']}"
                        if "emotional_style_shifts" in guidance
                        else ""
                    )
                    parts.append(
                        f"Speaker {only.item.speaker} pronouns: "
                        f"{guidance['self']}/{guidance['other']} "
                        f"({guidance['tone']}; tier={guidance['casualness_tier']}{shift_info})"
                    )
            if retry_feedback:
                parts.append("Fix previous errors: " + "; ".join(retry_feedback))
            return system_prompt, "\n".join(parts)

        if fmt == "json_schema":
            fmt_instr = (
                'Return ONLY valid JSON matching {"translations": [{"id": int, "text": str}]}.'
            )
        else:
            fmt_instr = (
                'Return ONLY JSON Lines, one object per line: {"id": <int>, "text": "<str>"}. '
                "Do NOT insert <BR> unless <BR> appears in that item's input text."
            )

        system_prompt = (
            f"You are an expert EN->ID RPG localizer. Style: {tone_hint} "
            f"{_INDONESIAN_PRAGMATIC_RULES} "
            f"{fmt_instr} Preserve every numbered placeholder verbatim (such as <N1>, <V1>, "
            "<C1>, <I1>, <F1>, <G1>, <P1>, <Y1>, <T0>, <T1>) in natural Indonesian syntax. "
            f"{_NO_NEW_TAG_RULE} Follow <speaker_pronouns> when provided "
            "(prefer speaker->addressee override if listed). Double-escape any backslashes "
            "(\\\\) inside JSON strings (e.g. \\\\fi, \\\\fb, \\\\fr). Never omit items or "
            "include context lines."
        )

        speaker_pronouns: dict[str, dict[str, str]] = {}
        multi_scene = len({_scene_key(p.item) for p in prepared}) > 1
        target_rows: list[dict[str, Any]] = []
        for local_id, (prep, payload) in enumerate(zip(prepared, payloads)):
            text_for_llm = payload.masked_text
            if fmt == "jsonl":
                text_for_llm = text_for_llm.replace("\r\n", "<BR>").replace("\n", "<BR>")
            row: dict[str, Any] = {
                "id": local_id,
                "bucket": prep.item.bucket,
                "speaker": prep.item.speaker,
                "text": text_for_llm,
            }
            if multi_scene:
                row["scene"] = f"{prep.item.file_name}:{prep.item.event_id}"
            if prep.item.addressee:
                row["addressee"] = prep.item.addressee
            item_tags = {k: v for k, v in sorted(payload.inline_map.items()) if k.startswith("<T")}
            if item_tags:
                row["tags"] = item_tags

            has_pronoun_guidance = False
            if self.style_profile:
                guidance = _resolve_pronoun_guidance(
                    self.style_profile,
                    prep.item.speaker,
                    prep.item.addressee,
                )
                if guidance is not None:
                    has_pronoun_guidance = True
                    sp_rule = self.style_profile.pronoun_matrix.get(prep.item.speaker)
                    has_override = (
                        sp_rule is not None
                        and bool(prep.item.addressee)
                        and prep.item.addressee in sp_rule.addressee_overrides
                    )
                    pronoun_key = (
                        f"{prep.item.speaker}->{prep.item.addressee}"
                        if has_override
                        else prep.item.speaker
                    )
                    speaker_pronouns.setdefault(pronoun_key, guidance)
            if not has_pronoun_guidance and prep.item.speaker_style:
                row["style"] = prep.item.speaker_style
            target_rows.append(row)

        sections: list[str] = []
        if glossary_hints:
            sections.append("<glossary>\n" + "\n".join(glossary_hints) + "\n</glossary>")
        if speaker_pronouns:
            sections.append(
                "<speaker_pronouns>\n"
                + json.dumps(speaker_pronouns, ensure_ascii=False)
                + "\n</speaker_pronouns>"
            )
        if prev_context:
            sections.append("<prev_context>\n" + "\n".join(prev_context) + "\n</prev_context>")
        if next_context:
            sections.append("<next_context>\n" + "\n".join(next_context) + "\n</next_context>")
        if retry_feedback:
            sections.append(
                "<retry_feedback>\n" + "\n".join(retry_feedback) + "\n</retry_feedback>"
            )

        sections.append(
            "TARGET ITEMS TO TRANSLATE:\n"
            + "\n".join(json.dumps(r, ensure_ascii=False) for r in target_rows)
        )
        return system_prompt, "\n\n".join(sections)

    async def _commit_valid_results(
        self,
        writer: AsyncCacheWriter | None,
        accepted: Sequence[tuple[TranslationItem, TranslatedItemResult]],
    ) -> None:
        if writer is None or not accepted:
            return
        entries = [
            CacheEntry(
                cache_key=self._build_key(item),
                source_hash=hash_source_text(item.source_text),
                context_bucket=item.bucket,
                speaker_id=self._effective_speaker_id(item),
                mode="ai_cerdas",
                provider=self.config.provider,
                model_id=self.config.model_id,
                source_text=item.source_text,
                translated_text=res.translated_text,
                origin="ai_cerdas",
                qa_flags=res.qa_flags,
            )
            for item, res in accepted
        ]
        await writer.upsert_translations(entries)

    def _quarantine_items(
        self,
        items: Sequence[_PreparedItem],
        *,
        results_by_unit: dict[str, TranslatedItemResult],
        refused_by_unit: dict[str, RefusedSegment],
        stats: dict[str, int],
        is_refusal: bool,
        reason: str = "",
        detail: str = "",
        issues: tuple[ValidationIssue, ...] = (),
    ) -> None:
        flags: tuple[str, ...] = (
            ("refused_by_provider", "quarantined_fallback_en")
            if is_refusal
            else ("quarantined_fallback_en",)
        )
        for prep in items:
            results_by_unit[prep.item.unit_id] = TranslatedItemResult(
                unit_id=prep.item.unit_id,
                source_text=prep.item.source_text,
                translated_text=prep.item.source_text,
                origin="ai_cerdas",
                qa_flags=flags,
                quarantined=True,
                issues=issues,
            )
            stats["quarantined"] = stats.get("quarantined", 0) + 1
            if is_refusal:
                stats["refused"] = stats.get("refused", 0) + 1
                refused_by_unit[prep.item.unit_id] = RefusedSegment(
                    unit_id=prep.item.unit_id,
                    file_name=prep.item.file_name,
                    speaker=prep.item.speaker,
                    reason=reason or "refused_by_provider",
                    detail=detail,
                    source_text=prep.item.source_text,
                )

    async def _execute_subbatch(
        self,
        sub_prepared: list[_PreparedItem],
        *,
        fmt: Literal["json_schema", "jsonl", "plain_text"],
        prev_context: tuple[str, ...],
        next_context: tuple[str, ...],
        writer: AsyncCacheWriter | None,
        results_by_unit: dict[str, TranslatedItemResult],
        refused_by_unit: dict[str, RefusedSegment],
        stats: dict[str, int],
        singleton_attempt: int = 0,
        retry_feedback: Sequence[str] = (),
        qa_fallback: TranslatedItemResult | None = None,
        repair_queue: list[_RepairCandidate] | None = None,
        collective_repair_mode: bool = False,
    ) -> None:
        if not sub_prepared:
            return

        glossary_index = (
            self._resolved_glossary_index()
            if any(prep.protected_terms is None for prep in sub_prepared)
            else None
        )
        payloads = [
            shield_text(
                prep.state.normalized_body,
                mode="ai",
                protected_terms=(
                    prep.protected_terms
                    if prep.protected_terms is not None
                    else _effective_protected_terms(
                        prep.item,
                        self.style_profile,
                        prep.state.normalized_body,
                        _index=glossary_index,
                    )
                ),
                normalize=False,
                ignore_case=prep.state.was_all_caps,
            )
            for prep in sub_prepared
        ]
        system_prompt, user_prompt = self._build_prompts(
            sub_prepared,
            payloads,
            fmt=fmt,
            prev_context=prev_context,
            next_context=next_context,
            retry_feedback=retry_feedback,
        )

        schema = _TRANSLATION_BATCH_SCHEMA if fmt == "json_schema" else None
        chat_res: AIChatResult | None = None
        transport_error: str | None = None
        transport_status: int | None = None

        try:
            if self._client.max_retries == 0:
                self._client.circuit_breaker.ensure_closed()
            stats["api_calls"] = stats.get("api_calls", 0) + 1
            chat_res = await self._client.complete(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                stage="translator",
                json_schema=schema,
                schema_name="translation_batch",
            )
        except PauseableBackendError:
            raise
        except CircuitBreakerOpenError as exc:
            transport_error = str(exc)
        except TranslationBackendError as exc:
            if (
                exc.status_code == 401
                or exc.fail_fast
                or (self.config.provider == "ollama" and exc.status_code in (None, 404))
            ):
                raise
            transport_error = str(exc)
            transport_status = exc.status_code

        if transport_error is not None:
            if (
                transport_status in (400, 404)
                and fmt == "json_schema"
                and qa_fallback is None
                and self.config.output_format == "auto"
            ):
                await self._execute_subbatch(
                    sub_prepared,
                    fmt="jsonl",
                    prev_context=prev_context,
                    next_context=next_context,
                    writer=writer,
                    results_by_unit=results_by_unit,
                    refused_by_unit=refused_by_unit,
                    stats=stats,
                    singleton_attempt=singleton_attempt,
                    retry_feedback=retry_feedback,
                    qa_fallback=qa_fallback,
                    repair_queue=repair_queue,
                    collective_repair_mode=collective_repair_mode,
                )
                return
            if qa_fallback is not None:
                prep = sub_prepared[0]
                results_by_unit[prep.item.unit_id] = qa_fallback
                await self._commit_valid_results(writer, [(prep.item, qa_fallback)])
                return
            # Split only on 413 Payload Too Large; never amplify rate limits or auth/5xx errors.
            if transport_status == 413 and len(sub_prepared) > 1:
                mid = len(sub_prepared) // 2
                for slice_items in (sub_prepared[:mid], sub_prepared[mid:]):
                    await self._execute_subbatch(
                        slice_items,
                        fmt=fmt,
                        prev_context=(),
                        next_context=(),
                        writer=writer,
                        results_by_unit=results_by_unit,
                        refused_by_unit=refused_by_unit,
                        stats=stats,
                        singleton_attempt=0,
                        repair_queue=repair_queue,
                        collective_repair_mode=collective_repair_mode,
                    )
                return
            self._quarantine_items(
                sub_prepared,
                results_by_unit=results_by_unit,
                refused_by_unit=refused_by_unit,
                stats=stats,
                is_refusal=False,
            )
            return

        batch_refused_reason: str | None = None
        batch_refused_detail = ""
        parsed_texts: dict[int, str] = {}
        batch_was_refused = False

        assert chat_res is not None
        if chat_res.refused:
            batch_was_refused = True
            batch_refused_reason = chat_res.refusal_reason or "provider_refusal"
            batch_refused_detail = chat_res.refusal_detail
        else:
            parsed_texts = _parse_batch_output(
                chat_res.text,
                fmt=fmt,
                expected_count=len(sub_prepared),
            )

        accepted_for_cache: list[tuple[TranslationItem, TranslatedItemResult]] = []
        qa_retry_candidates: list[
            tuple[_PreparedItem, TranslatedItemResult, tuple[QAIssue, ...]]
        ] = []
        failed_entries: list[
            tuple[_PreparedItem, bool, str | None, str, tuple[ValidationIssue, ...]]
        ] = []

        for local_id, (prep, payload) in enumerate(zip(sub_prepared, payloads)):
            raw_cand = parsed_texts.get(local_id)
            if raw_cand is None:
                if batch_was_refused:
                    failed_entries.append(
                        (prep, True, batch_refused_reason, batch_refused_detail, ())
                    )
                else:
                    failed_entries.append((prep, False, "missing_or_malformed_item", "", ()))
                continue

            decoded = _BR_TAG_RE.sub("\n", raw_cand) if fmt == "jsonl" else raw_cand
            soft_refusal = detect_textual_refusal(decoded)
            if soft_refusal is not None:
                failed_entries.append((prep, True, soft_refusal, decoded[:200], ()))
                continue

            decoded = _fix_misused_deity_nya(decoded, DEFAULT_DEITY_NYA_WHITELIST)
            unshielded = unshield_text(decoded, payload, restore_norm=False)
            # Only clean punctuation spacing; keep EYD V clitics (HP-ku/HP-mu/mouse-mu) intact.
            cleaned_body = _cleanup_punctuation(unshielded)
            candidate = restore_normalization(cleaned_body, prep.state)
            validation = validate_translation(
                prep.item.source_text,
                candidate,
                bucket=prep.item.bucket,
            )
            if not validation.valid:
                failed_entries.append((prep, False, None, "", validation.issues))
                continue

            ok_res = TranslatedItemResult(
                unit_id=prep.item.unit_id,
                source_text=prep.item.source_text,
                translated_text=candidate,
                origin="ai_cerdas",
            )
            results_by_unit[prep.item.unit_id] = ok_res
            if (
                self.qa_retry_enabled
                and qa_fallback is None
                and singleton_attempt == 0
                and prep.item.bucket in ("DIALOGUE", "SCROLL")
            ):
                qa_unit = TextUnit(
                    unit_id=prep.item.unit_id,
                    file_name=prep.item.file_name or "Map001.json",
                    bucket=prep.item.bucket,
                    source_text=prep.item.source_text,
                    speaker=prep.item.speaker,
                    location=prep.item.event_id or "dialogue",
                )
                qa_issues = check_unit_qa(
                    qa_unit,
                    candidate,
                    style_profile=self.style_profile,
                    protected_terms=prep.item.protected_terms,
                    force_no_lingua=True,
                )
                actionable_qa = tuple(qi for qi in qa_issues if qi.code in _QA_RETRY_CODES)
                if actionable_qa:
                    qa_retry_candidates.append((prep, ok_res, actionable_qa))
                    continue
            accepted_for_cache.append((prep.item, ok_res))

        await self._commit_valid_results(writer, accepted_for_cache)

        for prep, fallback_res, actionable_qa in qa_retry_candidates:
            if self._client.circuit_breaker.state == "open":
                await self._commit_valid_results(writer, [(prep.item, fallback_res)])
                continue
            stats["retries"] = stats.get("retries", 0) + 1
            qa_feedback = tuple(f"[{qi.code}] {qi.detail}" for qi in actionable_qa)
            await self._execute_subbatch(
                [prep],
                fmt=fmt,
                prev_context=(),
                next_context=(),
                writer=writer,
                results_by_unit=results_by_unit,
                refused_by_unit=refused_by_unit,
                stats=stats,
                singleton_attempt=0,
                retry_feedback=qa_feedback,
                qa_fallback=fallback_res,
            )

        if not failed_entries:
            return

        if qa_fallback is not None:
            prep = sub_prepared[0]
            results_by_unit[prep.item.unit_id] = qa_fallback
            await self._commit_valid_results(writer, [(prep.item, qa_fallback)])
            return

        # Downgrade to jsonl only when strict schema text was returned unparseable, not on refusal.
        schema_parse_failed = fmt == "json_schema" and not chat_res.refused and not parsed_texts
        retry_fmt: Literal["json_schema", "jsonl", "plain_text"] = (
            "jsonl" if schema_parse_failed else fmt
        )

        if len(sub_prepared) > 1:
            if collective_repair_mode:
                for f_prep, f_is_refusal, f_reason, f_detail, f_issues in failed_entries:
                    f_is_hard = f_is_refusal and (f_reason in _HARD_PROVIDER_REFUSAL_REASONS)
                    if (
                        not f_is_hard
                        and self.max_singleton_retries > 0
                        and self._client.circuit_breaker.state != "open"
                    ):
                        stats["retries"] = stats.get("retries", 0) + 1
                        f_feedback = _format_retry_feedback(f_is_refusal, f_reason, f_issues)
                        await self._execute_subbatch(
                            [f_prep],
                            fmt=retry_fmt,
                            prev_context=(),
                            next_context=(),
                            writer=writer,
                            results_by_unit=results_by_unit,
                            refused_by_unit=refused_by_unit,
                            stats=stats,
                            singleton_attempt=1,
                            retry_feedback=f_feedback,
                        )
                    else:
                        self._quarantine_items(
                            [f_prep],
                            results_by_unit=results_by_unit,
                            refused_by_unit=refused_by_unit,
                            stats=stats,
                            is_refusal=f_is_refusal,
                            reason=f_reason or "",
                            detail=f_detail,
                            issues=f_issues,
                        )
                return

            if repair_queue is not None:
                refusal_entries = [entry for entry in failed_entries if entry[1]]
                non_refusal_entries = [entry for entry in failed_entries if not entry[1]]
                for f_prep, _f_is_ref, f_reason, _f_detail, f_issues in non_refusal_entries:
                    repair_queue.append(
                        _RepairCandidate(
                            prep=f_prep,
                            retry_fmt=retry_fmt,
                            fail_reason=f_reason,
                            fail_issues=f_issues,
                            feedback=_format_retry_feedback(False, f_reason, f_issues),
                        )
                    )
                if not refusal_entries:
                    return
                entries_to_split = refusal_entries
            else:
                entries_to_split = failed_entries

            stats["retries"] = stats.get("retries", 0) + 1
            # Reset sliding-window context cleanly and binary-split remaining failed subset.
            failed_preps = [entry[0] for entry in entries_to_split]
            if len(failed_preps) == 1:
                _, is_refusal, fail_reason, _fail_detail, fail_issues = entries_to_split[0]
                feedback = _format_retry_feedback(is_refusal, fail_reason, fail_issues)
                await self._execute_subbatch(
                    failed_preps,
                    fmt=retry_fmt,
                    prev_context=(),
                    next_context=(),
                    writer=writer,
                    results_by_unit=results_by_unit,
                    refused_by_unit=refused_by_unit,
                    stats=stats,
                    singleton_attempt=0,
                    retry_feedback=feedback,
                )
                return

            mid = len(failed_preps) // 2
            await self._execute_subbatch(
                failed_preps[:mid],
                fmt=retry_fmt,
                prev_context=(),
                next_context=(),
                writer=writer,
                results_by_unit=results_by_unit,
                refused_by_unit=refused_by_unit,
                stats=stats,
                singleton_attempt=0,
            )
            await self._execute_subbatch(
                failed_preps[mid:],
                fmt=retry_fmt,
                prev_context=(),
                next_context=(),
                writer=writer,
                results_by_unit=results_by_unit,
                refused_by_unit=refused_by_unit,
                stats=stats,
                singleton_attempt=0,
            )
            return

        prep, is_refusal, fail_reason, fail_detail, fail_issues = failed_entries[0]
        is_hard_refusal = is_refusal and (fail_reason in _HARD_PROVIDER_REFUSAL_REASONS)
        if (
            not is_hard_refusal
            and singleton_attempt < self.max_singleton_retries
            and self._client.circuit_breaker.state != "open"
        ):
            stats["retries"] = stats.get("retries", 0) + 1
            feedback = _format_retry_feedback(is_refusal, fail_reason, fail_issues)
            await self._execute_subbatch(
                [prep],
                fmt=retry_fmt,
                prev_context=(),
                next_context=(),
                writer=writer,
                results_by_unit=results_by_unit,
                refused_by_unit=refused_by_unit,
                stats=stats,
                singleton_attempt=singleton_attempt + 1,
                retry_feedback=feedback,
            )
            return

        # Terminal quarantine: pass original English through unchanged and never cache refusal.
        self._quarantine_items(
            [prep],
            results_by_unit=results_by_unit,
            refused_by_unit=refused_by_unit,
            stats=stats,
            is_refusal=is_refusal,
            reason=fail_reason or "",
            detail=fail_detail,
            issues=fail_issues,
        )

    async def translate_batch(
        self,
        items: Sequence[TranslationItem],
        *,
        context_items: Sequence[TranslationItem] | None = None,
    ) -> BatchTranslationResult:
        """Translate items using cache lookup, scene sliding window, and safe recovery."""
        stats: dict[str, int] = {
            "cache_hits": 0,
            "short_phrase_hits": 0,
            "dedup_hits": 0,
            "api_calls": 0,
            "retries": 0,
            "quarantined": 0,
            "refused": 0,
        }
        results_by_unit: dict[str, TranslatedItemResult] = {}
        refused_by_unit: dict[str, RefusedSegment] = {}
        prepared_by_index: dict[int, _PreparedItem] = {}
        non_noise: list[tuple[int, TranslationItem, NormalizationState, str]] = []

        if self.style_profile is not None:
            self._refresh_profile_hashes(self.style_profile)
        for idx, item in enumerate(items):
            state = normalize_for_translation(item.source_text, bucket=item.bucket)
            if state.skip_translation:
                results_by_unit[item.unit_id] = TranslatedItemResult(
                    unit_id=item.unit_id,
                    source_text=item.source_text,
                    translated_text=item.source_text,
                    origin="ai_cerdas",
                )
            else:
                non_noise.append((idx, item, state, self._build_key(item)))

        batch_cached: dict[str, CacheEntry] = {}
        if self.cache is not None and non_noise:
            batch_cached = self.cache.get_translations_batch([k for _, _, _, k in non_noise])

        tm_memo: dict[tuple[str, str], CacheEntry | None] = {}
        short_phrase_accepted: list[tuple[TranslationItem, TranslatedItemResult]] = []
        dedup_groups: dict[
            tuple[tuple[str, str, str], str, tuple[str, ...]],
            list[tuple[int, TranslationItem]],
        ] = {}
        pending_indices: list[int] = []
        glossary_index = self._resolved_glossary_index()
        pronoun_speakers = (
            set(self.style_profile.pronoun_matrix.keys())
            if self.style_profile is not None
            else None
        )
        for idx, item, state, cache_key in non_noise:
            if self.cache is not None:
                cached = batch_cached.get(cache_key)
                if cached is None:
                    tm_key = (hash_source_text(item.source_text), item.bucket)
                    if tm_key not in tm_memo:
                        tm_memo[tm_key] = self.cache.lookup_human_tm(*tm_key)
                    cached = tm_memo[tm_key]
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
                    continue

            if self.short_phrases is not None and item.bucket in (
                "UI_MENU",
                "CHOICE",
                "BATTLE_LOG",
            ):
                static_hit = self.short_phrases.lookup(state.normalized_body, item.bucket)
                if static_hit is not None:
                    restored = restore_normalization(static_hit, state)
                    if validate_translation(
                        item.source_text,
                        restored,
                        bucket=item.bucket,
                    ).valid:
                        sp_res = TranslatedItemResult(
                            unit_id=item.unit_id,
                            source_text=item.source_text,
                            translated_text=restored,
                            origin="ai_cerdas",
                            qa_flags=("short_phrase_dict",),
                        )
                        stats["short_phrase_hits"] += 1
                        results_by_unit[item.unit_id] = sp_res
                        short_phrase_accepted.append((item, sp_res))
                        continue

            eff_terms = _effective_protected_terms(
                item,
                self.style_profile,
                state.normalized_body,
                _index=glossary_index,
            )
            dedup_speaker = self._effective_speaker_id(item)
            if item.bucket == "DIALOGUE" and is_neutral_cross_speaker_dialogue(
                state.normalized_body,
                speaker=item.speaker,
                speaker_style=item.speaker_style,
                pronoun_speakers=pronoun_speakers,
            ):
                dedup_speaker = "__neutral__"
            dedup_key = (
                make_dedup_key(
                    item.bucket,
                    dedup_speaker,
                    state.normalized_body,
                    speaker_style=item.speaker_style,
                ),
                item.source_text,
                eff_terms,
            )
            group = dedup_groups.setdefault(dedup_key, [])
            group.append((idx, item))
            if len(group) == 1:
                prepared_by_index[idx] = _PreparedItem(
                    index=idx,
                    item=item,
                    state=state,
                    protected_terms=eff_terms,
                )
                pending_indices.append(idx)

        fmt = _effective_output_format(self.config)
        eff_max_items = 1 if fmt == "plain_text" else self.max_batch_items
        scene_batches = self._build_scene_batches(
            items,
            pending_indices,
            effective_max_items=eff_max_items,
            context_items=context_items,
        )

        semaphore = asyncio.Semaphore(self.config.resolved_concurrency())

        async with AsyncExitStack() as stack:
            writer: AsyncCacheWriter | None = None
            if self.cache is not None and (scene_batches or short_phrase_accepted):
                writer = await stack.enter_async_context(self.cache.async_writer())

            if short_phrase_accepted:
                await self._commit_valid_results(writer, short_phrase_accepted)

            repair_queue: list[_RepairCandidate] = []

            async def run_batch(batch: _SceneBatch) -> None:
                async with semaphore:
                    sub_prepared = [prepared_by_index[i] for i in batch.indices]
                    await self._execute_subbatch(
                        sub_prepared,
                        fmt=fmt,
                        prev_context=batch.prev_context,
                        next_context=batch.next_context,
                        writer=writer,
                        results_by_unit=results_by_unit,
                        refused_by_unit=refused_by_unit,
                        stats=stats,
                        repair_queue=repair_queue,
                    )

            if scene_batches:
                await gather_or_cancel([run_batch(b) for b in scene_batches])

            if repair_queue:
                if self._client.circuit_breaker.state == "open":
                    for cand in repair_queue:
                        self._quarantine_items(
                            [cand.prep],
                            results_by_unit=results_by_unit,
                            refused_by_unit=refused_by_unit,
                            stats=stats,
                            is_refusal=False,
                            reason=cand.fail_reason or "",
                            issues=cand.fail_issues,
                        )
                else:
                    by_fmt: dict[
                        Literal["json_schema", "jsonl", "plain_text"],
                        list[_RepairCandidate],
                    ] = {}
                    for cand in repair_queue:
                        by_fmt.setdefault(cand.retry_fmt, []).append(cand)

                    for r_fmt, cands in by_fmt.items():
                        repair_chunks: list[list[_RepairCandidate]] = []
                        cur_chunk: list[_RepairCandidate] = []
                        cur_toks = 0
                        for cand in cands:
                            toks, _ = count_tokens_estimate(
                                cand.prep.item.source_text, self.config.model_id
                            )
                            if cur_chunk and (
                                len(cur_chunk) >= 15 or cur_toks + toks > self.max_batch_tokens
                            ):
                                repair_chunks.append(cur_chunk)
                                cur_chunk = [cand]
                                cur_toks = toks
                            else:
                                cur_chunk.append(cand)
                                cur_toks += toks
                        if cur_chunk:
                            repair_chunks.append(cur_chunk)

                        for chunk in repair_chunks:
                            if self._client.circuit_breaker.state == "open":
                                for cand in chunk:
                                    self._quarantine_items(
                                        [cand.prep],
                                        results_by_unit=results_by_unit,
                                        refused_by_unit=refused_by_unit,
                                        stats=stats,
                                        is_refusal=False,
                                        reason=cand.fail_reason or "",
                                        issues=cand.fail_issues,
                                    )
                                continue
                            stats["retries"] = stats.get("retries", 0) + 1
                            combined_feedback = tuple(
                                dict.fromkeys(msg for cand in chunk for msg in cand.feedback)
                            )
                            async with semaphore:
                                await self._execute_subbatch(
                                    [cand.prep for cand in chunk],
                                    fmt=r_fmt,
                                    prev_context=(),
                                    next_context=(),
                                    writer=writer,
                                    results_by_unit=results_by_unit,
                                    refused_by_unit=refused_by_unit,
                                    stats=stats,
                                    singleton_attempt=0,
                                    retry_feedback=combined_feedback,
                                    collective_repair_mode=True,
                                )

            dedup_accepted: list[tuple[TranslationItem, TranslatedItemResult]] = []
            for group in dedup_groups.values():
                if len(group) <= 1:
                    continue
                _, rep_item = group[0]
                rep_res = results_by_unit[rep_item.unit_id]
                rep_refused = refused_by_unit.get(rep_item.unit_id)
                for _, sib_item in group[1:]:
                    stats["dedup_hits"] += 1
                    sib_res = TranslatedItemResult(
                        unit_id=sib_item.unit_id,
                        source_text=sib_item.source_text,
                        translated_text=rep_res.translated_text,
                        origin=rep_res.origin,
                        qa_flags=rep_res.qa_flags,
                        quarantined=rep_res.quarantined,
                        issues=rep_res.issues,
                        from_cache=rep_res.from_cache,
                    )
                    results_by_unit[sib_item.unit_id] = sib_res
                    if rep_res.quarantined:
                        stats["quarantined"] += 1
                        if rep_refused is not None:
                            stats["refused"] += 1
                            refused_by_unit[sib_item.unit_id] = RefusedSegment(
                                unit_id=sib_item.unit_id,
                                file_name=sib_item.file_name,
                                speaker=sib_item.speaker,
                                reason=rep_refused.reason,
                                detail=rep_refused.detail,
                                source_text=sib_item.source_text,
                            )
                    else:
                        dedup_accepted.append((sib_item, sib_res))

            if dedup_accepted:
                await self._commit_valid_results(writer, dedup_accepted)

        ordered = tuple(results_by_unit[item.unit_id] for item in items)
        ordered_refused = tuple(
            refused_by_unit[item.unit_id] for item in items if item.unit_id in refused_by_unit
        )
        return BatchTranslationResult(
            results=ordered,
            stats=stats,
            refused_segments=ordered_refused,
        )
