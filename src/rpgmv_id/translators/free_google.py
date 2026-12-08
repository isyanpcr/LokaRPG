"""Free Google Translate (clients5 POST + gtx fallback) EN->ID backend."""

from __future__ import annotations

import asyncio
import hashlib
import html
import json
import random
import re
import time
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any, Literal, Self
from urllib.parse import urlencode

import httpx

from rpgmv_id.cache import TranslationCache, build_cache_key, hash_source_text
from rpgmv_id.models import (
    BatchTranslationResult,
    CacheEntry,
    NormalizationState,
    ShieldedPayload,
    TranslatedItemResult,
    TranslationItem,
    UnitBucket,
    ValidationIssue,
)
from rpgmv_id.shield import (
    STAT_ACRONYMS,
    make_dedup_key,
    normalize_for_translation,
    restore_normalization,
    shield_text,
    split_text_with_terms,
    tokenize_mv_escapes,
    unshield_text,
)
from rpgmv_id.translators.base import (
    AsyncRateLimiter,
    CircuitBreaker,
    CircuitBreakerOpenError,
    TranslationBackendError,
)
from rpgmv_id.translators.postedit_id import PostEditor
from rpgmv_id.validator import validate_translation

DEFAULT_SHORT_PHRASES_PATH = (
    Path(__file__).resolve().parents[1] / "data" / "short_phrases_id.json"
)
CLIENTS5_URL = "https://clients5.google.com/translate_a/t"
GTX_URL = "https://translate.googleapis.com/translate_a/single"

_RATE_LIMIT_STATUSES = frozenset({302, 403, 429, 503})
_BISECT_STATUSES = frozenset({400, 414})
_WORD_RE = re.compile(r"[A-Za-z]")


class _NeedsBisectionError(Exception):
    """Internal signal to split an oversized or misaligned batch."""


class ShortPhraseDict:
    """Exact-match static EN->ID lookup table respecting context buckets."""

    def __init__(self, path: Path | None = None) -> None:
        dict_path = path or DEFAULT_SHORT_PHRASES_PATH
        raw_bytes = dict_path.read_bytes()
        self.phrases_hash: str = hashlib.sha256(raw_bytes).hexdigest()
        data = json.loads(raw_bytes.decode("utf-8"))
        self._by_bucket: dict[str, dict[str, str]] = {
            str(b): {str(k): str(v) for k, v in entries.items()}
            for b, entries in data.get("by_bucket", {}).items()
        }
        self._shared: dict[str, str] = {
            str(k): str(v) for k, v in data.get("shared", {}).items()
        }

    def lookup(self, normalized_body: str, bucket: UnitBucket) -> str | None:
        """Return static Indonesian phrase only on exact full-string match."""
        bucket_hit = self._by_bucket.get(bucket, {}).get(normalized_body)
        if bucket_hit is not None:
            return bucket_hit
        return self._shared.get(normalized_body)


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
        seg[0]
        for seg in data[0]
        if isinstance(seg, list) and seg and isinstance(seg[0], str)
    ]
    if not segments:
        return None
    joined = "".join(segments)
    return html.unescape(joined) if unescape else joined


class FreeGoogleTranslator:
    """Mode 1 Free Draft EN->ID backend using clients5 POST + gtx fallback."""

    provider_name = "google_free"
    model_id = "clients5+gtx"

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
        pronoun_matrix_hash: str = "none",
        style_guide_hash: str = "none",
        request_timeout: float = 10.0,
    ) -> None:
        self.cache = cache
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            transport=transport,
            timeout=request_timeout,
            headers={"User-Agent": "Mozilla/5.0"},
        )
        self.post_editor = post_editor or PostEditor()
        self.short_phrases = ShortPhraseDict(short_phrases_path)
        self.circuit_breaker = circuit_breaker or CircuitBreaker(clock=clock, rng=rng)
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
        )
        self._sleep_fn = sleep_fn
        self._rng = rng
        self.max_batch_chars = max(1, max_batch_chars)
        self.max_batch_items = max(1, max_batch_items)
        self.max_rate_limit_retries = max(0, max_rate_limit_retries)
        if prompt_ver is None:
            rules_fp = hashlib.sha256(
                f"{self.post_editor.rules_hash}:{self.short_phrases.phrases_hash}".encode()
            ).hexdigest()[:16]
            self.prompt_ver = f"v1:{rules_fp}"
        else:
            self.prompt_ver = prompt_ver
        self.glossary_hash = glossary_hash
        self.pronoun_matrix_hash = pronoun_matrix_hash
        self.style_guide_hash = style_guide_hash

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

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
                try:
                    resp = await self._client.post(
                        CLIENTS5_URL,
                        params=query_params,
                        content=encoded_body,
                        headers=form_headers,
                    )
                except httpx.HTTPError as exc:
                    raise TranslationBackendError(f"clients5 network error: {exc}") from exc

            if resp.status_code in _RATE_LIMIT_STATUSES:
                self.circuit_breaker.record_failure()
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
                backoff = min(8.0, 1.0 * (2**attempt)) + 0.25 * self._rng()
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
                try:
                    resp = await self._client.get(GTX_URL, params=params)
                except httpx.HTTPError as exc:
                    raise TranslationBackendError(f"gtx network error: {exc}") from exc

            if resp.status_code in _RATE_LIMIT_STATUSES:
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
        offset = 0
        for chunk in chunks:
            try:
                translated_chunk = await self._translate_chunk(chunk, fmt=fmt, stats=stats)
                for idx, val in enumerate(translated_chunk):
                    outputs[offset + idx] = val
            except (CircuitBreakerOpenError, TranslationBackendError):
                # Once rate-limited/open, abort remaining chunks to protect IP reputation.
                if self.circuit_breaker.state == "open":
                    break
            offset += len(chunk)
        return outputs

    def _finalize_candidate(
        self,
        item: TranslationItem,
        raw_unshielded: str,
    ) -> str:
        return self.post_editor.postedit(
            raw_unshielded,
            bucket=item.bucket,
            speaker=item.speaker,
            speaker_style=item.speaker_style,
            protected_terms=item.protected_terms,
        )

    async def _try_tier3_per_segment(
        self,
        item: TranslationItem,
        state: NormalizationState,
        stats: dict[str, int],
    ) -> tuple[TranslatedItemResult | None, tuple[ValidationIssue, ...]]:
        """Translate only unprotected alphabetic TEXT spans between escapes and DB terms."""
        sorted_terms = tuple(
            sorted(
                {
                    t.strip()
                    for t in item.protected_terms
                    if t.strip() and t.strip().upper() not in STAT_ACRONYMS
                },
                key=lambda t: (-len(t), t),
            )
        )
        tokens = tokenize_mv_escapes(state.normalized_body)
        expanded = split_text_with_terms(
            tokens,
            sorted_terms,
            ignore_case=state.was_all_caps,
        )
        text_indices = [
            idx
            for idx, (is_term, payload) in enumerate(expanded)
            if not is_term
            and isinstance(payload, type(tokens[0]))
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
        if any(seg is None for seg in translated_segs):
            return None, ()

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

        restored = restore_normalization("".join(reassembled_parts), state)
        final_text = self._finalize_candidate(item, restored)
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

    async def translate_batch(self, items: Sequence[TranslationItem]) -> BatchTranslationResult:
        """Translate items via cache, short-phrase bypass, clients5/gtx, and 3-tier fallback."""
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
        dedup_groups: dict[tuple[str, str, str, tuple[str, ...]], list[TranslationItem]] = {}
        states_by_unit: dict[str, NormalizationState] = {}

        non_noise: list[tuple[TranslationItem, NormalizationState, str]] = []
        for item in items:
            state = normalize_for_translation(item.source_text)
            states_by_unit[item.unit_id] = state
            if state.skip_translation:
                results_by_unit[item.unit_id] = TranslatedItemResult(
                    unit_id=item.unit_id,
                    source_text=item.source_text,
                    translated_text=item.source_text,
                    origin="draft_mt",
                )
            else:
                non_noise.append((item, state, self._build_key(item, "free_html")))

        batch_cached: dict[str, CacheEntry] = {}
        if self.cache is not None and non_noise:
            batch_cached = self.cache.get_translations_batch([k for _, _, k in non_noise])

        for item, state, cache_key in non_noise:
            if self.cache is not None:
                cached = batch_cached.get(cache_key)
                if cached is None:
                    cached = self.cache.lookup_human_tm(
                        hash_source_text(item.source_text),
                        item.bucket,
                    )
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

            static_hit = self.short_phrases.lookup(state.normalized_body, item.bucket)
            if static_hit is not None:
                restored = restore_normalization(static_hit, state)
                final_static = self._finalize_candidate(item, restored)
                stats["short_phrase_hits"] += 1
                short_phrase_items.append(item)
                results_by_unit[item.unit_id] = TranslatedItemResult(
                    unit_id=item.unit_id,
                    source_text=item.source_text,
                    translated_text=final_static,
                    origin="draft_mt",
                    qa_flags=("short_phrase_dict",),
                )
                continue

            base_key = make_dedup_key(
                item.bucket,
                item.speaker,
                state.normalized_body,
                speaker_style=item.speaker_style,
            )
            terms_key = tuple(sorted(item.protected_terms))
            dedup_groups.setdefault((*base_key, terms_key), []).append(item)

        unique_reps = [group[0] for group in dedup_groups.values()]
        tier1_payloads: list[ShieldedPayload] = [
            shield_text(
                states_by_unit[rep.unit_id].normalized_body,
                mode="free_html",
                protected_terms=rep.protected_terms,
                normalize=False,
                ignore_case=states_by_unit[rep.unit_id].was_all_caps,
            )
            for rep in unique_reps
        ]
        tier1_raw = await self._translate_texts(
            [p.masked_text for p in tier1_payloads],
            fmt="html",
            stats=stats,
        )

        tier2_pending: list[
            tuple[TranslationItem, ShieldedPayload, tuple[ValidationIssue, ...]]
        ] = []
        dedup_keys = list(dedup_groups.keys())

        for d_key, payload, raw_mt in zip(dedup_keys, tier1_payloads, tier1_raw):
            unshielded_body = (
                unshield_text(raw_mt, payload, restore_norm=False)
                if raw_mt is not None
                else None
            )
            for member in dedup_groups[d_key]:
                last_issues: tuple[ValidationIssue, ...] = ()
                if unshielded_body is not None:
                    restored = restore_normalization(
                        unshielded_body,
                        states_by_unit[member.unit_id],
                    )
                    candidate = self._finalize_candidate(member, restored)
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
                        continue
                    last_issues = validation.issues

                if self.circuit_breaker.state != "open":
                    member_state = states_by_unit[member.unit_id]
                    plain_payload = shield_text(
                        member_state.normalized_body,
                        mode="free_plain",
                        protected_terms=member.protected_terms,
                        normalize=False,
                        ignore_case=member_state.was_all_caps,
                    )
                    tier2_pending.append((member, plain_payload, last_issues))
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

        if tier2_pending:
            tier2_raw = await self._translate_texts(
                [p.masked_text for _, p, _ in tier2_pending],
                fmt="text",
                stats=stats,
            )
            for (member, plain_payload, prev_issues), raw_mt in zip(tier2_pending, tier2_raw):
                last_issues = prev_issues
                if raw_mt is not None:
                    unshielded_body = unshield_text(raw_mt, plain_payload, restore_norm=False)
                    restored = restore_normalization(
                        unshielded_body,
                        states_by_unit[member.unit_id],
                    )
                    candidate = self._finalize_candidate(member, restored)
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
                        continue
                    last_issues = validation.issues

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

        new_cache_entries: list[CacheEntry] = []
        for sp_item in short_phrase_items:
            if self.cache is not None:
                sp_res = results_by_unit[sp_item.unit_id]
                new_cache_entries.append(
                    CacheEntry(
                        cache_key=self._build_key(sp_item, "free_html"),
                        source_hash=hash_source_text(sp_item.source_text),
                        context_bucket=sp_item.bucket,
                        speaker_id=sp_item.speaker,
                        mode="free_html",
                        provider=self.provider_name,
                        model_id=self.model_id,
                        source_text=sp_item.source_text,
                        translated_text=sp_res.translated_text,
                        origin="draft_mt",
                        qa_flags=sp_res.qa_flags,
                    )
                )
        for group in dedup_groups.values():
            for member in group:
                member_res = results_by_unit[member.unit_id]
                if member_res.quarantined:
                    stats["quarantined"] += 1
                elif self.cache is not None:
                    new_cache_entries.append(
                        CacheEntry(
                            cache_key=self._build_key(member, "free_html"),
                            source_hash=hash_source_text(member.source_text),
                            context_bucket=member.bucket,
                            speaker_id=member.speaker,
                            mode="free_html",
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
