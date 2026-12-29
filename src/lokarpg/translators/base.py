"""Shared translator backend protocol, circuit breaker, and rate-limiter."""

from __future__ import annotations

import asyncio
import random
import threading
import time
from collections.abc import Awaitable, Callable, Coroutine, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol, Self, TypeVar

from lokarpg.core.models import BatchTranslationResult, TranslationItem

BreakerState = Literal["closed", "open", "half_open"]


@dataclass
class BackendTelemetry:
    """Lightweight in-memory timing and request counters for a translation backend."""

    pacer_wait_seconds: float = 0.0
    api_network_seconds: float = 0.0
    retry_backoff_seconds: float = 0.0
    requests_count: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    rate_limit_429_count: int = 0
    retry_count: int = 0
    current_rpm: float | None = None
    on_rate_limit: Callable[[int, float, float | None], None] | None = None


class CircuitBreakerOpenError(RuntimeError):
    """Raised when a backend circuit breaker is open during cooldown."""

    def __init__(self, retry_after_seconds: float, message: str | None = None) -> None:
        self.retry_after_seconds = max(0.0, retry_after_seconds)
        super().__init__(
            message or f"Circuit breaker open; retry after {self.retry_after_seconds:.2f}s"
        )


class TranslationBackendError(RuntimeError):
    """Raised when an upstream translation transport call fails."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retryable: bool = False,
        fail_fast: bool = False,
        context_overflow: bool = False,
        is_timeout: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retryable = retryable
        self.fail_fast = fail_fast
        self.context_overflow = context_overflow
        self.is_timeout = is_timeout


class PauseableBackendError(TranslationBackendError):
    """Raised when an upstream backend error should pause the job safely."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retryable: bool = False,
        fail_fast: bool = False,
        context_overflow: bool = False,
        is_timeout: bool = False,
        pause_reason: str | None = None,
    ) -> None:
        super().__init__(
            message,
            status_code=status_code,
            retryable=retryable,
            fail_fast=fail_fast,
            context_overflow=context_overflow,
            is_timeout=is_timeout,
        )
        self.pause_reason = pause_reason


class DailyQuotaExhaustedError(PauseableBackendError):
    """Raised when the upstream provider reports daily (RPD) quota exhaustion."""

    def __init__(self, message: str, *, status_code: int | None = 429) -> None:
        super().__init__(message, status_code=status_code, retryable=False)


class PaymentRequiredError(PauseableBackendError):
    """Raised when the upstream provider reports insufficient credit or billing failure."""

    def __init__(self, message: str, *, status_code: int | None = 402) -> None:
        super().__init__(message, status_code=status_code, retryable=False)


class CircuitBreaker:
    """Consecutive-failure circuit breaker with cooldown and jitter."""

    def __init__(
        self,
        *,
        failure_threshold: int = 3,
        cooldown_seconds: float = 30.0,
        jitter_ratio: float = 0.2,
        clock: Callable[[], float] = time.monotonic,
        rng: Callable[[], float] = random.random,
    ) -> None:
        self.failure_threshold = max(1, failure_threshold)
        self.cooldown_seconds = max(0.0, cooldown_seconds)
        self.jitter_ratio = max(0.0, jitter_ratio)
        self._clock = clock
        self._rng = rng
        self._state: BreakerState = "closed"
        self._failures = 0
        self._opened_until = 0.0
        self._half_open_probe_in_flight = False
        self._lock = threading.Lock()

    def _state_unlocked(self) -> BreakerState:
        if self._state == "open" and self._clock() >= self._opened_until:
            self._state = "half_open"
        return self._state

    @property
    def state(self) -> BreakerState:
        with self._lock:
            return self._state_unlocked()

    def is_half_open_probe_in_flight(self) -> bool:
        """Return True while a half-open probe call currently holds the probe slot."""
        with self._lock:
            return self._state_unlocked() == "half_open" and self._half_open_probe_in_flight

    def try_acquire_half_open_probe(self) -> bool:
        """Atomically claim the single half-open probe slot when state is half_open."""
        with self._lock:
            if self._state_unlocked() != "half_open" or self._half_open_probe_in_flight:
                return False
            self._half_open_probe_in_flight = True
            return True

    def try_enter(self) -> bool:
        """Atomically admit one call; returns True when the caller owns a half-open probe."""
        with self._lock:
            current = self._state_unlocked()
            if current == "open":
                remaining = self._opened_until - self._clock()
                raise CircuitBreakerOpenError(remaining)
            if current == "half_open":
                if self._half_open_probe_in_flight:
                    raise CircuitBreakerOpenError(self.cooldown_seconds)
                self._half_open_probe_in_flight = True
                return True
            return False

    def ensure_closed(self) -> None:
        """Raise CircuitBreakerOpenError if open or if a half-open probe is already active."""
        self.try_enter()

    def release_half_open_probe(self) -> None:
        """Release an in-flight half-open probe slot without changing breaker state."""
        with self._lock:
            self._half_open_probe_in_flight = False

    def remaining_cooldown_seconds(self) -> float:
        """Return seconds remaining in open cooldown, or 0.0 when not open."""
        with self._lock:
            if self._state_unlocked() != "open":
                return 0.0
            return max(0.0, self._opened_until - self._clock())

    def record_success(self) -> None:
        """Reset failure count and close the circuit when closed or probing."""
        with self._lock:
            current = self._state_unlocked()
            if current == "open":
                return
            self._failures = 0
            self._state = "closed"
            self._opened_until = 0.0
            self._half_open_probe_in_flight = False

    def record_failure(self) -> None:
        """Record a rate-limit/service failure and open the circuit once threshold is hit."""
        with self._lock:
            current = self._state_unlocked()
            # Ignore late in-flight failures so concurrent workers cannot extend an active cooldown.
            if current == "open":
                return
            self._failures += 1
            self._half_open_probe_in_flight = False
            if current == "half_open" or self._failures >= self.failure_threshold:
                jitter = self.cooldown_seconds * self.jitter_ratio * self._rng()
                self._opened_until = self._clock() + self.cooldown_seconds + jitter
                self._state = "open"


async def sleep_cancelable(
    sleep_fn: Callable[[float], Awaitable[None]],
    wait: float,
    cancel_event: asyncio.Event | None,
    *,
    message: str = "Operation cancelled",
) -> None:
    """Sleep via `sleep_fn`, aborting immediately with CancelledError when `cancel_event` sets."""
    if cancel_event is None:
        await sleep_fn(wait)
        return
    if cancel_event.is_set():
        raise asyncio.CancelledError(message)

    async def _run_sleep() -> None:
        await sleep_fn(wait)

    sleep_task = asyncio.create_task(_run_sleep())
    cancel_task = asyncio.create_task(cancel_event.wait())
    try:
        done, pending = await asyncio.wait(
            {sleep_task, cancel_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        if cancel_event.is_set() or cancel_task in done:
            raise asyncio.CancelledError(message)
        if sleep_task in done:
            sleep_task.result()
    except BaseException:
        for task in (sleep_task, cancel_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(sleep_task, cancel_task, return_exceptions=True)
        raise


class AsyncRateLimiter:
    """Concurrency cap and inter-request delay throttle with injectable sleep/clock."""

    def __init__(
        self,
        *,
        max_concurrency: int = 2,
        min_delay: float = 0.8,
        max_delay: float = 1.5,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
        rng: Callable[[], float] = random.random,
        on_wait: Callable[[float], None] | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> None:
        self.max_concurrency = max(1, max_concurrency)
        self._semaphore = asyncio.Semaphore(self.max_concurrency)
        self.min_delay = max(0.0, min_delay)
        self.max_delay = max(self.min_delay, max_delay)
        self._sleep_fn = sleep_fn
        self._clock = clock
        self._rng = rng
        self._on_wait = on_wait
        self._cancel_event = cancel_event
        self.total_wait_seconds = 0.0
        self._gate_lock = asyncio.Lock()
        self._next_allowed_at = 0.0

    async def __aenter__(self) -> Self:
        if self._cancel_event is not None and self._cancel_event.is_set():
            raise asyncio.CancelledError("Rate limiter cancelled")
        await self._semaphore.acquire()
        try:
            async with self._gate_lock:
                if self._cancel_event is not None and self._cancel_event.is_set():
                    raise asyncio.CancelledError("Rate limiter cancelled")
                now = self._clock()
                slot_at = max(now, self._next_allowed_at)
                jitter = self.min_delay + (self.max_delay - self.min_delay) * self._rng()
                self._next_allowed_at = slot_at + jitter
                wait = slot_at - now
            if wait > 0:
                await sleep_cancelable(
                    self._sleep_fn,
                    wait,
                    self._cancel_event,
                    message="Rate limiter cancelled",
                )
                self.total_wait_seconds += wait
                if self._on_wait is not None:
                    self._on_wait(wait)
        except BaseException:
            self._semaphore.release()
            raise
        return self

    async def __aexit__(self, *_exc: object) -> None:
        self._semaphore.release()


class TokenBucketPacer:
    """Async dual token-bucket pacer enforcing RPM and TPM limits."""

    def __init__(
        self,
        *,
        rpm: float | None = None,
        tpm: float | None = None,
        rpm_burst: float | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
        on_wait: Callable[[float], None] | None = None,
    ) -> None:
        self.rpm = float(rpm) if rpm is not None and rpm > 0 else None
        self.tpm = float(tpm) if tpm is not None and tpm > 0 else None
        self._sleep_fn = sleep_fn
        self._clock = clock
        self._on_wait = on_wait
        self.total_wait_seconds = 0.0
        self._lock = asyncio.Lock()
        if self.rpm is not None:
            self._rpm_capacity = (
                float(rpm_burst) if rpm_burst is not None and rpm_burst > 0 else 1.0
            )
        else:
            self._rpm_capacity = 0.0
        self._rpm_tokens = self._rpm_capacity
        self._tpm_capacity = float(self.tpm) if self.tpm is not None else 0.0
        self._tpm_tokens = self._tpm_capacity
        self._last_refill = clock()
        self._initial_rpm = self.rpm
        self._initial_rpm_burst = self._rpm_capacity
        self._success_streak = 0

    def throttle_on_rate_limit(self, *, factor: float = 0.5, min_rpm: float = 6.0) -> None:
        """Adaptively reduce RPM and collapse burst capacity after an upstream 429."""
        self._success_streak = 0
        if self.rpm is None:
            return
        safe_factor = max(0.1, min(1.0, factor))
        if self.rpm <= min_rpm:
            self.rpm = max(1.0, self.rpm * safe_factor)
        else:
            self.rpm = max(min_rpm, self.rpm * safe_factor)
        self._rpm_capacity = 1.0
        self._rpm_tokens = min(self._rpm_tokens, 1.0)

    def record_success(self, step_rpm: float = 1.0, streak_threshold: int = 5) -> float:
        """AIMD recovery: gradually restore RPM and burst capacity after sustained successes."""
        if self.rpm is None or self._initial_rpm is None:
            return 0.0
        if self.rpm >= self._initial_rpm:
            self._success_streak = 0
            return self.rpm
        self._success_streak += 1
        threshold = max(1, int(streak_threshold))
        if self._success_streak >= threshold:
            self._success_streak = 0
            self.rpm = min(self._initial_rpm, self.rpm + max(0.0, float(step_rpm)))
            if self.rpm >= self._initial_rpm:
                self._rpm_capacity = self._initial_rpm_burst
        return self.rpm

    def reconcile_tokens(self, delta_tokens: int) -> None:
        """Adjust TPM bucket by (actual - estimated) tokens, preserving negative reservations."""
        if self.tpm is None or delta_tokens == 0:
            return
        adjusted = self._tpm_tokens - float(delta_tokens)
        if self._tpm_tokens >= 0.0:
            self._tpm_tokens = max(0.0, min(self._tpm_capacity, adjusted))
        else:
            self._tpm_tokens = min(self._tpm_capacity, adjusted)

    def record_rate_limit(self, *, factor: float = 0.5, min_rpm: float = 6.0) -> None:
        """Alias for throttle_on_rate_limit()."""
        self.throttle_on_rate_limit(factor=factor, min_rpm=min_rpm)

    def _refill(self, now: float) -> None:
        elapsed = max(0.0, now - self._last_refill)
        if elapsed <= 0.0:
            return
        if self.rpm is not None:
            self._rpm_tokens = min(
                self._rpm_capacity,
                self._rpm_tokens + elapsed * (self.rpm / 60.0),
            )
        if self.tpm is not None:
            self._tpm_tokens = min(
                self._tpm_capacity,
                self._tpm_tokens + elapsed * (self.tpm / 60.0),
            )
        self._last_refill = now

    def _refund_reservation(self, tok_need: float) -> None:
        if self.rpm is not None:
            self._rpm_tokens = min(self._rpm_capacity, self._rpm_tokens + 1.0)
        if self.tpm is not None and tok_need > 0.0:
            self._tpm_tokens = min(self._tpm_capacity, self._tpm_tokens + tok_need)

    async def _sleep_cancelable(
        self,
        wait: float,
        cancel_event: asyncio.Event | None,
    ) -> None:
        await sleep_cancelable(
            self._sleep_fn,
            wait,
            cancel_event,
            message="Pacer acquire cancelled",
        )

    async def acquire(
        self,
        estimated_tokens: int = 0,
        *,
        cancel_event: asyncio.Event | None = None,
    ) -> float:
        """Reserve an RPM/TPM slot under lock and sleep outside the lock if needed."""
        if self.rpm is None and self.tpm is None:
            return 0.0
        tok_need = min(float(max(0, estimated_tokens)), self._tpm_capacity) if self.tpm else 0.0
        async with self._lock:
            if cancel_event is not None and cancel_event.is_set():
                raise asyncio.CancelledError("Pacer acquire cancelled")
            now = self._clock()
            self._refill(now)
            wait_rpm = 0.0
            if self.rpm is not None and self._rpm_tokens < 1.0:
                wait_rpm = (1.0 - self._rpm_tokens) / (self.rpm / 60.0)
            wait_tpm = 0.0
            if self.tpm is not None and tok_need > 0.0 and self._tpm_tokens < tok_need:
                wait_tpm = (tok_need - self._tpm_tokens) / (self.tpm / 60.0)
            wait = max(wait_rpm, wait_tpm)
            if self.rpm is not None:
                self._rpm_tokens -= 1.0
            if self.tpm is not None and tok_need > 0.0:
                self._tpm_tokens -= tok_need
        if wait <= 1e-9:
            return 0.0
        try:
            await self._sleep_cancelable(wait, cancel_event)
        except BaseException:
            # _lock is never held across an await, so synchronous refund is atomic
            # and immune to nested cancellation.
            self._refund_reservation(tok_need)
            raise
        self.total_wait_seconds += wait
        if self._on_wait is not None:
            self._on_wait(wait)
        return wait


_T = TypeVar("_T")


async def gather_or_cancel(coros: Sequence[Coroutine[Any, Any, _T]]) -> list[_T]:
    """Run coroutines concurrently, cancelling and draining siblings on failure."""
    if not coros:
        return []
    if len(coros) == 1:
        return [await coros[0]]
    tasks = [asyncio.create_task(coro) for coro in coros]
    try:
        return list(await asyncio.gather(*tasks))
    finally:
        try:
            for task in tasks:
                if task.done() and not task.cancelled():
                    task.exception()
            pending = [task for task in tasks if not task.done()]
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        finally:
            for task in tasks:
                if task.done() and not task.cancelled():
                    task.exception()


class TranslatorBackend(Protocol):
    """Protocol implemented by all EN->ID translation backends."""

    provider_name: str
    model_id: str

    async def translate_batch(self, items: Sequence[TranslationItem]) -> BatchTranslationResult:
        """Translate a sequence of TranslationItem records."""
        ...
