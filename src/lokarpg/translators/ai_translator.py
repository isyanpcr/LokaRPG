"""Stage 2 Context-Aware Batch AI Translator with sliding window and refusal recovery."""

from __future__ import annotations

import asyncio
import json
import random
import re
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass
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
    make_dedup_key,
    normalize_for_translation,
    restore_normalization,
    shield_text,
    tokenize_mv_escapes,
    unshield_text,
)
from lokarpg.core.validator import validate_translation
from lokarpg.l10n.en_id.postedit import _cleanup_punctuation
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
    CircuitBreaker,
    CircuitBreakerOpenError,
    DailyQuotaExhaustedError,
    TranslationBackendError,
)
from lokarpg.translators.free_google import ShortPhraseDict

_BR_TAG_RE = re.compile(r"<BR>", re.IGNORECASE)
_FORMFEED_YANFLY_RE = re.compile(r"\x0c([ibr])", re.IGNORECASE)
_BACKSPACE_YANFLY_RE = re.compile(r"\x08([ibr]?)", re.IGNORECASE)
_QA_RETRY_CODES: frozenset[str] = frozenset(
    {
        "qa_untranslated_exact",
        "qa_still_english",
        "qa_forbidden_word",
        "qa_forbidden_format",
        "qa_lost_number",
        "qa_glossary_mismatch",
        "qa_repetition",
    }
)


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
    "with a dot (08.00, 14.30), decimals with comma (1,5x), and foreign money with currency "
    "($100k -> 100 ribu dolar); localize time-skips (4 minutes later -> 4 menit kemudian); use "
    "Indonesian D-M head-first order for items/skills (Pedang Besi, Ramuan Penyembuh); infer "
    "short 1-3 word lines from neighboring context; allow max 2 archaic words per line only "
    "for nobles/elders/lore without mixing modern slang. "
    "Register consistency & naturalization: in casual dialogue using particles "
    "(nggak, deh, sih, dong), "
    "render 'I think'/'I guess' as 'Kayaknya' instead of stiff mixed 'Aku rasa ... nggak ... deh'; "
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
    "Protected terms & loanwords: keep <T*> tokens and glossary entries only when referring to "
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


@dataclass(frozen=True)
class _SceneBatch:
    indices: tuple[int, ...]
    prev_context: tuple[str, ...]
    next_context: tuple[str, ...]


def filter_batch_glossary(
    glossary: Mapping[str, GlossaryTerm],
    texts: Sequence[str],
) -> dict[str, GlossaryTerm]:
    """Filter glossary terms appearing in plain TEXT spans using word boundaries."""
    if not glossary or not texts:
        return {}
    plain_spans = [
        tok.raw for text in texts for tok in tokenize_mv_escapes(text) if tok.kind == "TEXT"
    ]
    if not plain_spans:
        return {}
    haystack = "\n".join(plain_spans)
    matched: dict[str, GlossaryTerm] = {}
    for term, entry in glossary.items():
        cleaned = term.strip()
        if not cleaned:
            continue
        left = r"(?<!\w)" if cleaned[0].isalnum() or cleaned[0] == "_" else ""
        right = r"(?!\w)" if cleaned[-1].isalnum() or cleaned[-1] == "_" else ""
        if re.search(f"{left}{re.escape(cleaned)}{right}", haystack, re.IGNORECASE):
            matched[term] = entry
    return matched


def _infer_event_id_from_unit(unit_id: str, location: str) -> str:
    if ":cmd" in unit_id:
        return unit_id.split(":cmd", 1)[0]
    if location == "displayName":
        return "displayName"
    return location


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
    for term in all_terms:
        left = r"(?<!\w)" if term[0].isalnum() or term[0] == "_" else ""
        right = r"(?!\w)" if term[-1].isalnum() or term[-1] == "_" else ""
        term_patterns.append((term, re.compile(f"{left}{re.escape(term)}{right}", re.IGNORECASE)))

    actor_patterns: list[tuple[str, re.Pattern[str], re.Pattern[str]]] = []
    for term in (*actor_terms, *npc_speaker_terms):
        left = r"(?<!\w)" if term[0].isalnum() or term[0] == "_" else ""
        right = r"(?!\w)" if term[-1].isalnum() or term[-1] == "_" else ""
        actor_patterns.append(
            (
                term,
                re.compile(f"{left}{re.escape(term)}{right}"),
                re.compile(f"{left}{re.escape(term.upper())}{right}"),
            )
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
        matched_set = {
            term for term, pat in term_patterns if pat.search(unit.source_text) is not None
        }
        is_upper_src = unit.source_text.isupper()
        for term, exact_pat, upper_pat in actor_patterns:
            if exact_pat.search(unit.source_text) is not None or (
                is_upper_src and upper_pat.search(unit.source_text) is not None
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
                source_text=unit.source_text,
                bucket=unit.bucket,
                speaker=unit.speaker,
                protected_terms=matched_terms,
                file_name=unit.file_name,
                event_id=event_id,
            )
        )
    return built


def _scene_key(item: TranslationItem) -> tuple[str, str | None]:
    return (item.file_name, item.event_id)


def _effective_output_format(
    config: AIProviderConfig,
) -> Literal["json_schema", "jsonl", "plain_text"]:
    if config.provider == "ollama" and is_translategemma(config.model_id):
        return "plain_text"
    fmt: AIOutputFormat = config.output_format
    if fmt != "auto":
        return fmt
    if config.provider in ("gemini", "ollama", "openrouter"):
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
) -> tuple[str, ...]:
    terms: set[str] = {
        t.strip()
        for t in item.protected_terms
        if t.strip() and t.strip().upper() not in STAT_ACRONYMS and not is_common_english_term(t)
    }
    if style_profile is None:
        return tuple(sorted(terms, key=lambda t: (-len(t), t)))

    lower_glossary = {k.strip().lower(): (k.strip(), v) for k, v in style_profile.glossary.items()}
    # Remove any term explicitly overridden as 'translate' in Stage 1/human YAML profile.
    filtered: set[str] = set()
    for term in terms:
        entry = lower_glossary.get(term.lower())
        if entry is not None and entry[1].mode == "translate":
            continue
        filtered.add(term)

    # Also protect active glossary 'keep' terms unless generic non-Actor common words.
    active = filter_batch_glossary(style_profile.glossary, [normalized_body])
    for term, entry in active.items():
        cleaned = term.strip()
        if (
            cleaned
            and entry.mode == "keep"
            and cleaned.upper() not in STAT_ACRONYMS
            and (entry.category == "Actors" or not is_common_english_term(cleaned))
        ):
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
            sleep_fn=sleep_fn,
            clock=clock,
            rng=rng,
        )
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

    def _build_key(self, item: TranslationItem) -> str:
        glossary_h = self.style_profile.glossary_hash() if self.style_profile else "none"
        pronoun_h = self.style_profile.pronoun_matrix_hash() if self.style_profile else "none"
        style_h = self.style_profile.style_guide_hash() if self.style_profile else "none"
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
    ) -> list[_SceneBatch]:
        if not pending_indices:
            return []

        groups: list[list[int]] = []
        cur_group: list[int] = []
        cur_tokens = 0
        cur_scene: tuple[str, str | None] | None = None

        for pos in pending_indices:
            item = all_items[pos]
            scene = _scene_key(item)
            toks, _ = count_tokens_estimate(item.source_text, self.config.model_id)
            scene_changed = cur_scene is not None and scene != cur_scene
            over_limits = bool(cur_group) and (
                len(cur_group) >= effective_max_items or cur_tokens + toks > self.max_batch_tokens
            )
            if scene_changed or over_limits:
                groups.append(cur_group)
                cur_group = [pos]
                cur_tokens = toks
                cur_scene = scene
            else:
                cur_group.append(pos)
                cur_tokens += toks
                cur_scene = scene

        if cur_group:
            groups.append(cur_group)

        batches: list[_SceneBatch] = []
        for group in groups:
            batch_scene = _scene_key(all_items[group[0]])
            first_pos = group[0]
            last_pos = group[-1]

            prev_lines: list[str] = []
            scan = first_pos - 1
            while scan >= 0 and len(prev_lines) < self.prev_context_lines:
                cand = all_items[scan]
                if _scene_key(cand) != batch_scene:
                    break
                if cand.source_text.strip():
                    prev_lines.append(f"[{cand.speaker}] {cand.source_text}")
                scan -= 1
            prev_lines.reverse()

            next_lines: list[str] = []
            scan = last_pos + 1
            while scan < len(all_items) and len(next_lines) < self.next_context_lines:
                cand = all_items[scan]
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
                tone_hint += f" Genre guard: {self.style_profile.genre_guard}."
        if self.register == "santai":
            tone_hint += " Default register when no override applies: santai (aku/kamu)."
        elif self.register == "netral":
            tone_hint += " Default register when no override applies: netral (aku/Anda)."
        elif self.register == "formal":
            tone_hint += " Default register when no override applies: formal (saya/Anda)."

        raw_texts = [p.state.normalized_body for p in prepared]
        active_glossary = (
            filter_batch_glossary(self.style_profile.glossary, raw_texts)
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
                "Preserve every tag such as <N1>, <V1>, <C1>, <T0> verbatim. "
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
            f"{fmt_instr} Preserve all <N*>, <V*>, <C*>, <I*>, <F*>, <G*>, <P*>, <Y*>, <T*> tags "
            "exactly in natural Indonesian syntax. Double-escape any backslashes (\\\\) inside "
            "JSON strings (e.g. \\\\fi, \\\\fb, \\\\fr). Never omit items or include context lines."
        )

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
            if prep.item.addressee:
                row["addressee"] = prep.item.addressee
            item_tags = {k: v for k, v in sorted(payload.inline_map.items()) if k.startswith("<T")}
            if item_tags:
                row["tags"] = item_tags
            if self.style_profile:
                guidance = _resolve_pronoun_guidance(
                    self.style_profile,
                    prep.item.speaker,
                    prep.item.addressee,
                )
                if guidance is not None:
                    row["pronouns"] = guidance
            if "pronouns" not in row and prep.item.speaker_style:
                row["style"] = prep.item.speaker_style
            target_rows.append(row)

        sections: list[str] = []
        if glossary_hints:
            sections.append("<glossary>\n" + "\n".join(glossary_hints) + "\n</glossary>")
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
    ) -> None:
        if not sub_prepared:
            return

        payloads = [
            shield_text(
                prep.state.normalized_body,
                mode="ai",
                protected_terms=_effective_protected_terms(
                    prep.item,
                    self.style_profile,
                    prep.state.normalized_body,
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
        except DailyQuotaExhaustedError:
            raise
        except CircuitBreakerOpenError as exc:
            transport_error = str(exc)
        except TranslationBackendError as exc:
            transport_error = str(exc)
            transport_status = exc.status_code

        if transport_error is not None:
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

            unshielded = unshield_text(decoded, payload, restore_norm=False)
            # Only clean punctuation spacing; never run Mode 1 PostEditor register overrides.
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
            stats["retries"] = stats.get("retries", 0) + 1
            # Reset sliding-window context cleanly and binary-split remaining failed subset.
            failed_preps = [entry[0] for entry in failed_entries]
            if len(failed_preps) == 1:
                _, is_refusal, fail_reason, _fail_detail, fail_issues = failed_entries[0]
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
        if (
            singleton_attempt < self.max_singleton_retries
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

    async def translate_batch(self, items: Sequence[TranslationItem]) -> BatchTranslationResult:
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

        for idx, item in enumerate(items):
            state = normalize_for_translation(item.source_text)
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
            )
            dedup_key = (
                make_dedup_key(
                    item.bucket,
                    self._effective_speaker_id(item),
                    state.normalized_body,
                    speaker_style=item.speaker_style,
                ),
                item.source_text,
                tuple(sorted(eff_terms)),
            )
            group = dedup_groups.setdefault(dedup_key, [])
            group.append((idx, item))
            if len(group) == 1:
                prepared_by_index[idx] = _PreparedItem(index=idx, item=item, state=state)
                pending_indices.append(idx)

        fmt = _effective_output_format(self.config)
        eff_max_items = 1 if fmt == "plain_text" else self.max_batch_items
        scene_batches = self._build_scene_batches(
            items,
            pending_indices,
            effective_max_items=eff_max_items,
        )

        semaphore = asyncio.Semaphore(self.config.resolved_concurrency())

        async with AsyncExitStack() as stack:
            writer: AsyncCacheWriter | None = None
            if self.cache is not None and (scene_batches or short_phrase_accepted):
                writer = await stack.enter_async_context(self.cache.async_writer())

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
                    )

            if scene_batches:
                await asyncio.gather(*(run_batch(b) for b in scene_batches))

            for group in dedup_groups.values():
                if len(group) <= 1:
                    continue
                _, rep_item = group[0]
                rep_res = results_by_unit[rep_item.unit_id]
                rep_refused = refused_by_unit.get(rep_item.unit_id)
                for _, sib_item in group[1:]:
                    stats["dedup_hits"] += 1
                    results_by_unit[sib_item.unit_id] = TranslatedItemResult(
                        unit_id=sib_item.unit_id,
                        source_text=sib_item.source_text,
                        translated_text=rep_res.translated_text,
                        origin=rep_res.origin,
                        qa_flags=rep_res.qa_flags,
                        quarantined=rep_res.quarantined,
                        issues=rep_res.issues,
                        from_cache=rep_res.from_cache,
                    )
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

            if short_phrase_accepted:
                await self._commit_valid_results(writer, short_phrase_accepted)

        ordered = tuple(results_by_unit[item.unit_id] for item in items)
        ordered_refused = tuple(
            refused_by_unit[item.unit_id] for item in items if item.unit_id in refused_by_unit
        )
        return BatchTranslationResult(
            results=ordered,
            stats=stats,
            refused_segments=ordered_refused,
        )
