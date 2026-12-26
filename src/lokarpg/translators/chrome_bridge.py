"""Chrome Built-in Translator (on-device) EN->ID backend via in-tab HTTP bridge."""

from __future__ import annotations

import asyncio
import random
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from lokarpg.core.cache import TranslationCache
from lokarpg.core.models import GameStyleProfile, JpEntityMode, ShieldMode
from lokarpg.l10n.en_id.postedit import PostEditor
from lokarpg.translators.base import (
    BackendTelemetry,
    CircuitBreaker,
    PauseableBackendError,
)
from lokarpg.translators.free_google import BaseFreeTranslator, _chunk_by_char_budget


class StaleClientBatchError(KeyError):
    """Raised when a client-batch submission references an unknown or expired batch_id."""


@dataclass
class _PendingClientBatch:
    batch_id: str
    texts: list[str]
    future: asyncio.Future[list[str | None]]
    source_lang: str = "en"


class ChromeBridgeTranslator(BaseFreeTranslator):
    """EN->ID backend delegating plain-text chunks to browser `window.Translator`."""

    provider_name = "chrome_builtin"
    model_id = "chrome-translator-api"
    _primary_shield_mode: ShieldMode = "free_plain"
    _primary_translate_fmt: Literal["html", "text"] = "text"
    _enable_tier2_plain_fallback: bool = False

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
        batch_timeout_seconds: float = 75.0,
        source_lang: str = "en",
        target_lang: str = "id",
        prompt_ver: str | None = None,
        glossary_hash: str = "none",
        glossary_keep_terms: Sequence[str] = (),
        pronoun_matrix_hash: str = "none",
        style_guide_hash: str = "none",
        style_profile: GameStyleProfile | None = None,
        telemetry: BackendTelemetry | None = None,
        custom_tags: Sequence[str] = (),
        unlocked_actor_terms: Sequence[str] = (),
        jp_entity_mode: JpEntityMode = "default",
        enable_mz_slug_macros: bool = True,
    ) -> None:
        if max_batch_chars is None:
            max_batch_chars = 650 if source_lang == "ja" else 2000
        if max_batch_items is None:
            max_batch_items = 15 if source_lang == "ja" else 20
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
            unlocked_actor_terms=unlocked_actor_terms,
            jp_entity_mode=jp_entity_mode,
            enable_mz_slug_macros=enable_mz_slug_macros,
        )
        self.batch_timeout_seconds = max(0.01, float(batch_timeout_seconds))
        self.source_lang = source_lang
        self.target_lang = target_lang
        self._pending_queue: deque[_PendingClientBatch] = deque()
        self._active_batches: dict[str, _PendingClientBatch] = {}
        self._batch_available = asyncio.Event()
        self._closed_event = asyncio.Event()
        self._closed = False

    def cancel_pending(
        self,
        reason: str = "Jembatan Chrome Translator ditutup atau dibatalkan.",
        *,
        close: bool = True,
        pause_reason: str | None = None,
    ) -> None:
        """Unblock all waiting bridge producers and consumers immediately."""
        if close:
            self._closed = True
            self._closed_event.set()
        self._batch_available.set()
        while self._pending_queue:
            batch = self._pending_queue.popleft()
            if not batch.future.done():
                batch.future.set_exception(PauseableBackendError(reason, pause_reason=pause_reason))
        for batch in list(self._active_batches.values()):
            if not batch.future.done():
                batch.future.set_exception(PauseableBackendError(reason, pause_reason=pause_reason))
        self._active_batches.clear()

    async def aclose(self) -> None:
        self.cancel_pending()

    async def claim_next_batch(self, *, timeout: float = 15.0) -> dict[str, Any] | None:
        """Wait briefly for the next queued text batch and lease it to the browser tab."""
        if self._closed:
            return None
        if not self._pending_queue:
            self._batch_available.clear()
            if not self._pending_queue and not self._closed:
                avail_task = asyncio.create_task(self._batch_available.wait())
                close_task = asyncio.create_task(self._closed_event.wait())
                try:
                    await asyncio.wait(
                        {avail_task, close_task},
                        timeout=max(0.0, float(timeout)),
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    for task in (avail_task, close_task):
                        if not task.done():
                            task.cancel()
                            with suppress(asyncio.CancelledError):
                                await task

        if self._closed or not self._pending_queue:
            return None

        batch = self._pending_queue.popleft()
        if not self._pending_queue and not self._closed:
            self._batch_available.clear()
        self._active_batches[batch.batch_id] = batch
        return {
            "status": "batch",
            "batch_id": batch.batch_id,
            "source_lang": batch.source_lang,
            "target_lang": self.target_lang,
            "texts": list(batch.texts),
        }

    async def submit_batch_result(
        self,
        batch_id: str,
        *,
        translations: Sequence[str],
        failed_indices: Sequence[int] = (),
        error: str | None = None,
    ) -> None:
        """Resolve a claimed batch future or raise StaleClientBatchError if unknown."""
        batch = self._active_batches.pop(batch_id, None)
        if batch is None:
            raise StaleClientBatchError(f"Batch '{batch_id}' tidak ditemukan atau kedaluwarsa.")

        if error:
            if not batch.future.done():
                batch.future.set_exception(
                    PauseableBackendError(f"Chrome Translator terhenti: {error}")
                )
            return

        expected = len(batch.texts)
        if len(translations) != expected:
            if not batch.future.done():
                batch.future.set_exception(
                    PauseableBackendError(
                        "Jumlah hasil Chrome Translator tidak cocok "
                        f"({len(translations)} != {expected})."
                    )
                )
            raise ValueError(
                f"Expected {expected} translations for batch {batch_id}, got {len(translations)}"
            )

        failed_set = set(failed_indices)
        resolved: list[str | None] = []
        for idx in range(expected):
            if idx in failed_set:
                resolved.append(None)
                continue
            val = translations[idx]
            if not isinstance(val, str):
                err_msg = (
                    f"Hasil Chrome Translator pada indeks {idx} tidak valid "
                    f"(diharapkan str, diterima {type(val).__name__})."
                )
                if not batch.future.done():
                    batch.future.set_exception(PauseableBackendError(err_msg))
                raise TypeError(
                    f"Expected str at translation index {idx} for batch {batch_id}, "
                    f"got {type(val).__name__}"
                )
            resolved.append(val)
        if not batch.future.done():
            batch.future.set_result(resolved)

    async def _translate_texts(
        self,
        texts: Sequence[str],
        *,
        fmt: Literal["html", "text"],
        stats: dict[str, int],
        failed_5xx_indices: set[int] | None = None,
        on_chunk_done: (Callable[[int, Sequence[str | None], bool], Awaitable[None]] | None) = None,
    ) -> list[str | None]:
        if not texts:
            return []
        outputs: list[str | None] = [None] * len(texts)
        chunks = _chunk_by_char_budget(
            texts,
            max_chars=self.max_batch_chars,
            max_items=self.max_batch_items,
        )
        loop = asyncio.get_running_loop()
        offset = 0

        for chunk in chunks:
            if self._closed:
                raise PauseableBackendError(
                    "Jembatan Chrome Translator ditutup sebelum batch selesai."
                )
            batch_id = f"cb-{uuid.uuid4().hex[:12]}"
            fut: asyncio.Future[list[str | None]] = loop.create_future()
            entry = _PendingClientBatch(
                batch_id=batch_id,
                texts=list(chunk),
                future=fut,
                source_lang=self.source_lang,
            )
            self._pending_queue.append(entry)
            self._batch_available.set()

            stats["api_calls"] = stats.get("api_calls", 0) + 1
            self.telemetry.requests_count += 1
            wait_start = self._clock()
            try:
                translated = await asyncio.wait_for(fut, timeout=self.batch_timeout_seconds)
            except TimeoutError as exc:
                self._remove_batch(entry)
                raise PauseableBackendError(
                    "Tab browser Chrome tidak merespons tepat waktu (timeout). "
                    "Progres aman tersimpan dan proses dijeda."
                ) from exc
            except asyncio.CancelledError:
                self._remove_batch(entry)
                raise
            finally:
                self.telemetry.api_network_seconds += max(0.0, self._clock() - wait_start)

            for idx, val in enumerate(translated):
                outputs[offset + idx] = val
            if on_chunk_done is not None:
                await on_chunk_done(offset, translated, False)
            offset += len(chunk)

        return outputs

    def _remove_batch(self, entry: _PendingClientBatch) -> None:
        self._active_batches.pop(entry.batch_id, None)
        with suppress(ValueError):
            self._pending_queue.remove(entry)
        if not entry.future.done():
            entry.future.cancel()
