from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from pydantic import SecretStr

from lokarpg.translators.ai_client import AIClient, AIProviderConfig
from lokarpg.translators.base import (
    BackendTelemetry,
    CircuitBreaker,
    CircuitBreakerOpenError,
    TokenBucketPacer,
    TranslationBackendError,
)


def _fake_clock_and_sleep() -> tuple[list[float], object, object]:
    now = [100.0]
    sleeps: list[float] = []

    def clock() -> float:
        return now[0]

    async def sleep_fn(delay: float) -> None:
        sleeps.append(delay)
        now[0] += delay

    return sleeps, clock, sleep_fn


def _gemini_ok_response(text: str = "Halo petualang!") -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "candidates": [
                {
                    "finishReason": "STOP",
                    "content": {"parts": [{"text": text}]},
                }
            ],
            "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5},
        },
    )


def test_ai_client_http_503_retries_with_backoff_refunds_tpm_and_skips_429_accounting() -> None:
    calls = 0
    rate_events: list[tuple[int, float, float | None]] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(503, headers={"Retry-After": "1.5"}, text="Service Unavailable")
        if calls == 2:
            return httpx.Response(503, text="Still Busy")
        return _gemini_ok_response("Selamat datang di desa!")

    sleeps, clock, sleep_fn = _fake_clock_and_sleep()
    telemetry = BackendTelemetry(
        on_rate_limit=lambda status, backoff, rpm: rate_events.append((status, backoff, rpm))
    )
    breaker = CircuitBreaker(
        failure_threshold=2, cooldown_seconds=30.0, jitter_ratio=0.0, clock=clock
    )
    # Tight TPM=120 vs ~70 est_tokens: without 503 refund, retry #2 blocks in pacer.acquire().
    pacer = TokenBucketPacer(rpm=12.0, tpm=120.0, sleep_fn=sleep_fn, clock=clock)
    cfg = AIProviderConfig(
        provider="gemini",
        model_id="gemini-3.5-flash-lite",
        api_key=SecretStr("AIzaTestKey503Recover123"),
    )
    prompt_text = "Translate this village greeting naturally into Indonesian dialogue. " * 2

    async def run() -> str:
        async with AIClient(
            cfg,
            transport=httpx.MockTransport(handler),
            circuit_breaker=breaker,
            pacer=pacer,
            sleep_fn=sleep_fn,
            clock=clock,
            rng=lambda: 0.0,
            max_retries=2,
            telemetry=telemetry,
        ) as client:
            res = await client.complete(
                system_prompt="sys", user_prompt=prompt_text, stage="translator"
            )
            return res.text

    out = asyncio.run(run())
    assert out == "Selamat datang di desa!"
    assert calls == 3
    assert telemetry.rate_limit_429_count == 0
    assert telemetry.retry_count == 2
    assert pacer.rpm == pytest.approx(12.0)
    assert breaker.state == "closed"
    assert breaker._failures == 0
    # Backoff sleeps (1.5s, 2.0s) are shorter than 12-RPM 5s interval, so pacer adds remaining wait;
    # critically, TPM must NOT add a multi-second penalty (pacer_wait <= 10.0s for 2 RPM intervals).
    assert telemetry.pacer_wait_seconds <= 10.0
    assert any(pytest.approx(1.5) == s for s in sleeps)
    assert any(pytest.approx(2.0) == s for s in sleeps)
    assert [ev[0] for ev in rate_events] == [503, 503]
    assert all(ev[2] is None for ev in rate_events)


def test_ai_client_http_503_exhausted_no_rate_limit_label_and_single_breaker_trip() -> None:
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(503, text="Upstream overloaded")

    sleeps, clock, sleep_fn = _fake_clock_and_sleep()
    breaker = CircuitBreaker(
        failure_threshold=2,
        cooldown_seconds=30.0,
        jitter_ratio=0.0,
        clock=clock,
    )
    # Tight TPM=120 (~70 est_tokens): any unrefunded attempt forces wait and drains the bucket.
    pacer = TokenBucketPacer(rpm=None, tpm=120.0, sleep_fn=sleep_fn, clock=clock)
    telemetry = BackendTelemetry()
    cfg = AIProviderConfig(
        provider="gemini",
        model_id="gemini-3.5-flash-lite",
        api_key=SecretStr("AIzaTestKey503Exhaust123"),
    )
    prompt_text = "Translate this village greeting naturally into Indonesian dialogue. " * 2

    async def run() -> None:
        async with AIClient(
            cfg,
            transport=httpx.MockTransport(handler),
            circuit_breaker=breaker,
            pacer=pacer,
            sleep_fn=sleep_fn,
            clock=clock,
            rng=lambda: 0.0,
            max_retries=2,
            telemetry=telemetry,
        ) as client:
            with pytest.raises(TranslationBackendError) as exc1:
                await client.complete(
                    system_prompt="sys", user_prompt=prompt_text, stage="profiler"
                )
            assert exc1.value.status_code == 503
            assert exc1.value.retryable is True
            assert "rate limited" not in str(exc1.value).lower()
            assert "503" in str(exc1.value)
            # Retries exhausted once -> only 1 breaker failure recorded (not 3).
            assert breaker._failures == 1
            assert breaker.state == "closed"
            assert client.remaining_cooldown_seconds() == pytest.approx(0.0)
            assert telemetry.pacer_wait_seconds == pytest.approx(0.0)
            assert pacer._tpm_tokens == pytest.approx(120.0)

            with pytest.raises(TranslationBackendError) as exc2:
                await client.complete(
                    system_prompt="sys", user_prompt=prompt_text, stage="profiler"
                )
            assert exc2.value.status_code == 503
            assert breaker._failures == 2
            assert breaker.state == "open"
            assert client.remaining_cooldown_seconds() == pytest.approx(30.0)
            assert telemetry.pacer_wait_seconds == pytest.approx(0.0)
            assert pacer._tpm_tokens == pytest.approx(120.0)

            # While breaker is open, next call raises CircuitBreakerOpenError without HTTP call.
            calls_before = calls
            with pytest.raises(CircuitBreakerOpenError):
                await client.complete(
                    system_prompt="sys", user_prompt=prompt_text, stage="profiler"
                )
            assert calls == calls_before

    asyncio.run(run())
    assert calls == 6
    assert len(sleeps) == 4


@pytest.mark.parametrize("status_code", [500, 502, 504])
def test_ai_client_retries_5xx_server_errors_with_retry_after_and_refunds_tokens(
    status_code: int,
) -> None:
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(status_code, headers={"Retry-After": "1.2"}, text="Server error")
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": json.dumps({"translations": [{"id": 0, "text": "Oke"}]})
                        },
                    }
                ],
                "usage": {"prompt_tokens": 12, "completion_tokens": 4},
            },
        )

    sleeps, clock, sleep_fn = _fake_clock_and_sleep()
    telemetry = BackendTelemetry()
    pacer = TokenBucketPacer(rpm=None, tpm=120.0, sleep_fn=sleep_fn, clock=clock)
    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-4o-mini",
        api_key=SecretStr("sk-5xx-retry-123456"),
        base_url="https://api.example.invalid/v1",
    )
    prompt_text = "Translate this village greeting naturally into Indonesian dialogue. " * 2

    async def run() -> str:
        async with AIClient(
            cfg,
            transport=httpx.MockTransport(handler),
            pacer=pacer,
            sleep_fn=sleep_fn,
            clock=clock,
            rng=lambda: 0.0,
            max_retries=2,
            telemetry=telemetry,
        ) as client:
            res = await client.complete(
                system_prompt="sys", user_prompt=prompt_text, stage="translator"
            )
            return res.text

    out = asyncio.run(run())
    assert "Oke" in out
    assert calls == 2
    assert telemetry.rate_limit_429_count == 0
    assert telemetry.retry_count == 1
    assert telemetry.pacer_wait_seconds == pytest.approx(0.0)
    assert sleeps == [pytest.approx(1.2)]
    assert pacer._tpm_tokens == pytest.approx(120.0 - 16.0)


@pytest.mark.parametrize(
    "exc_factory",
    [
        lambda req: httpx.ReadTimeout("Timed out", request=req),
        lambda req: httpx.ConnectError("Connection reset", request=req),
    ],
)
def test_ai_client_retries_timeout_and_transport_error_and_refunds_tokens(
    exc_factory: object,
) -> None:
    calls = 0

    def handler_recover(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls <= 2:
            raise exc_factory(request)  # type: ignore[operator]
        return _gemini_ok_response("Aman!")

    sleeps, clock, sleep_fn = _fake_clock_and_sleep()
    telemetry = BackendTelemetry()
    breaker = CircuitBreaker(
        failure_threshold=2, cooldown_seconds=30.0, jitter_ratio=0.0, clock=clock
    )
    pacer = TokenBucketPacer(rpm=None, tpm=120.0, sleep_fn=sleep_fn, clock=clock)
    cfg = AIProviderConfig(
        provider="gemini",
        model_id="gemini-3.5-flash-lite",
        api_key=SecretStr("AIzaTransportRetry1234"),
    )
    prompt_text = "Translate this village greeting naturally into Indonesian dialogue. " * 2

    async def run_recover() -> str:
        async with AIClient(
            cfg,
            transport=httpx.MockTransport(handler_recover),
            circuit_breaker=breaker,
            pacer=pacer,
            sleep_fn=sleep_fn,
            clock=clock,
            rng=lambda: 0.0,
            max_retries=2,
            telemetry=telemetry,
        ) as client:
            res = await client.complete(
                system_prompt="sys", user_prompt=prompt_text, stage="translator"
            )
            return res.text

    assert asyncio.run(run_recover()) == "Aman!"
    assert calls == 3
    assert telemetry.rate_limit_429_count == 0
    assert telemetry.retry_count == 2
    assert telemetry.pacer_wait_seconds == pytest.approx(0.0)
    assert sleeps == [pytest.approx(1.0), pytest.approx(2.0)]
    assert breaker._failures == 0
    assert pacer._tpm_tokens == pytest.approx(120.0 - 15.0)

    # Exhausted transport/timeout retries refund all estimated tokens and record 1 breaker failure.
    always_calls = 0

    def handler_always(request: httpx.Request) -> httpx.Response:
        nonlocal always_calls
        always_calls += 1
        raise exc_factory(request)  # type: ignore[operator]

    exhaust_pacer = TokenBucketPacer(rpm=None, tpm=120.0, sleep_fn=sleep_fn, clock=clock)
    exhaust_breaker = CircuitBreaker(
        failure_threshold=2, cooldown_seconds=30.0, jitter_ratio=0.0, clock=clock
    )
    exhaust_telemetry = BackendTelemetry()

    async def run_exhaust() -> None:
        async with AIClient(
            cfg,
            transport=httpx.MockTransport(handler_always),
            circuit_breaker=exhaust_breaker,
            pacer=exhaust_pacer,
            sleep_fn=sleep_fn,
            clock=clock,
            rng=lambda: 0.0,
            max_retries=2,
            telemetry=exhaust_telemetry,
        ) as client:
            with pytest.raises(TranslationBackendError) as err:
                await client.complete(
                    system_prompt="sys", user_prompt=prompt_text, stage="translator"
                )
            assert err.value.retryable is True
            assert "AI transport error:" in str(err.value)

    asyncio.run(run_exhaust())
    assert always_calls == 3
    assert exhaust_breaker._failures == 1
    assert exhaust_telemetry.pacer_wait_seconds == pytest.approx(0.0)
    assert exhaust_pacer._tpm_tokens == pytest.approx(120.0)
