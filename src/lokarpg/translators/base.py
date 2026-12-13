"""Shared translator backend protocol, circuit breaker, and rate-limiter."""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Awaitable, Callable, Sequence
from typing import Literal, Protocol, Self

from lokarpg.core.models import BatchTranslationResult, TranslationItem

BreakerState = Literal["closed", "open", "half_open"]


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
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retryable = retryable


class DailyQuotaExhaustedError(TranslationBackendError):
    """Raised when the upstream provider reports daily (RPD) quota exhaustion."""

    def __init__(self, message: str, *, status_code: int | None = 429) -> None:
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

    @property
    def state(self) -> BreakerState:
        if self._state == "open" and self._clock() >= self._opened_until:
            self._state = "half_open"
        return self._state

    def ensure_closed(self) -> None:
        """Raise CircuitBreakerOpenError if the breaker is open and still cooling down."""
        current = self.state
        if current == "open":
            remaining = self._opened_until - self._clock()
            raise CircuitBreakerOpenError(remaining)

    def remaining_cooldown_seconds(self) -> float:
        """Return seconds remaining in open cooldown, or 0.0 when not open."""
        if self.state != "open":
            return 0.0
        return max(0.0, self._opened_until - self._clock())

    def record_success(self) -> None:
        """Reset failure count and close the circuit when closed or probing."""
        current = self.state
        if current == "open":
            return
        self._failures = 0
        self._state = "closed"
        self._opened_until = 0.0

    def record_failure(self) -> None:
        """Record a rate-limit/service failure and open the circuit once threshold is hit."""
        current = self.state
        self._failures += 1
        if current == "half_open" or self._failures >= self.failure_threshold:
            jitter = self.cooldown_seconds * self.jitter_ratio * self._rng()
            self._opened_until = self._clock() + self.cooldown_seconds + jitter
            self._state = "open"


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
    ) -> None:
        self._semaphore = asyncio.Semaphore(max(1, max_concurrency))
        self.min_delay = max(0.0, min_delay)
        self.max_delay = max(self.min_delay, max_delay)
        self._sleep_fn = sleep_fn
        self._clock = clock
        self._rng = rng
        self._gate_lock = asyncio.Lock()
        self._next_allowed_at = 0.0

    async def __aenter__(self) -> Self:
        await self._semaphore.acquire()
        try:
            async with self._gate_lock:
                now = self._clock()
                wait = self._next_allowed_at - now
                if wait > 0:
                    await self._sleep_fn(wait)
                    now = self._clock()
                jitter = self.min_delay + (self.max_delay - self.min_delay) * self._rng()
                self._next_allowed_at = now + jitter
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
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.rpm = float(rpm) if rpm is not None and rpm > 0 else None
        self.tpm = float(tpm) if tpm is not None and tpm > 0 else None
        self._sleep_fn = sleep_fn
        self._clock = clock
        self._lock = asyncio.Lock()
        self._rpm_capacity = 1.0 if self.rpm is not None else 0.0
        self._rpm_tokens = self._rpm_capacity
        self._tpm_capacity = float(self.tpm) if self.tpm is not None else 0.0
        self._tpm_tokens = self._tpm_capacity
        self._last_refill = clock()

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

    async def acquire(self, estimated_tokens: int = 0) -> float:
        """Wait until both RPM and TPM buckets can satisfy one request."""
        if self.rpm is None and self.tpm is None:
            return 0.0
        slept = 0.0
        tok_need = min(float(max(0, estimated_tokens)), self._tpm_capacity) if self.tpm else 0.0
        async with self._lock:
            while True:
                now = self._clock()
                self._refill(now)
                wait_rpm = 0.0
                if self.rpm is not None and self._rpm_tokens < 1.0:
                    wait_rpm = (1.0 - self._rpm_tokens) / (self.rpm / 60.0)
                wait_tpm = 0.0
                if self.tpm is not None and tok_need > 0.0 and self._tpm_tokens < tok_need:
                    wait_tpm = (tok_need - self._tpm_tokens) / (self.tpm / 60.0)
                wait = max(wait_rpm, wait_tpm)
                if wait <= 1e-9:
                    if self.rpm is not None:
                        self._rpm_tokens = max(0.0, self._rpm_tokens - 1.0)
                    if self.tpm is not None and tok_need > 0.0:
                        self._tpm_tokens = max(0.0, self._tpm_tokens - tok_need)
                    return slept
                await self._sleep_fn(wait)
                slept += wait


class TranslatorBackend(Protocol):
    """Protocol implemented by all EN->ID translation backends."""

    provider_name: str
    model_id: str

    async def translate_batch(self, items: Sequence[TranslationItem]) -> BatchTranslationResult:
        """Translate a sequence of TranslationItem records."""
        ...
