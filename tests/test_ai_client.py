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


def test_resolve_thinking_suppression_capability_matrix() -> None:
    from lokarpg.translators.ai_client import resolve_thinking_suppression

    assert resolve_thinking_suppression("gemini", "gemini-2.5-flash") == (
        "generationConfig.thinkingConfig",
        {"thinkingBudget": 0},
    )
    assert resolve_thinking_suppression("gemini", "gemini-3.8-flash") == (
        "generationConfig.thinkingConfig",
        {"thinkingLevel": "minimal"},
    )
    assert resolve_thinking_suppression("gemini", "gemini-4.0-flash") == (
        "generationConfig.thinkingConfig",
        {"thinkingLevel": "minimal"},
    )
    assert resolve_thinking_suppression("gemini", "gemini-2.5-pro") is None
    assert resolve_thinking_suppression("gemini", "gemma-4-31b-it") is None

    assert resolve_thinking_suppression("openrouter", "deepseek/deepseek-v4-flash-0731") == (
        "reasoning",
        {"enabled": False},
    )
    assert resolve_thinking_suppression("openrouter", "google/gemma-4-26b-a4b-it:free") == (
        "reasoning",
        {"enabled": False},
    )
    assert resolve_thinking_suppression("openrouter", "tencent/hy4-flash:free") == (
        "reasoning",
        {"enabled": False},
    )
    assert resolve_thinking_suppression("openrouter", "google/gemini-3.5-flash-lite") == (
        "reasoning",
        {"enabled": False},
    )
    assert resolve_thinking_suppression("openrouter", "openrouter/free") is None
    assert resolve_thinking_suppression("openrouter", "google/gemini-2.5-pro") is None

    assert resolve_thinking_suppression("groq", "qwen/qwen3.8-27b") == (
        "reasoning_effort",
        "none",
    )
    assert resolve_thinking_suppression("groq", "openai/gpt-oss-120b") == (
        "reasoning_effort",
        "low",
    )
    assert resolve_thinking_suppression("deepseek", "deepseek-flash") == (
        "thinking",
        {"type": "disabled"},
    )
    assert resolve_thinking_suppression("openai_compat", "gpt-6-luna") == (
        "reasoning",
        {"effort": "none"},
    )
    assert resolve_thinking_suppression("ollama", "qwen3:8b") == ("think", False)


def test_thinking_400_fallback_cross_instance_cache_and_thoughts_tokens() -> None:
    from lokarpg.translators.ai_client import clear_thinking_param_unsupported_cache

    clear_thinking_param_unsupported_cache()
    try:
        # 1. Groq reasoning_effort 400 fallback + cross-instance module cache reuse.
        seen_bodies: list[dict[str, object]] = []

        def groq_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            seen_bodies.append(body)
            if "reasoning_effort" in body:
                return httpx.Response(
                    400,
                    json={"error": {"message": "Unsupported parameter: reasoning_effort"}},
                )
            return httpx.Response(
                200,
                json={"choices": [{"finish_reason": "stop", "message": {"content": "Siap!"}}]},
            )

        async def run_cross_instance() -> tuple[str, str]:
            _, clock, sleep_fn = _fake_clock_and_sleep()
            cfg = AIProviderConfig(
                provider="groq",
                model_id="qwen/qwen3.8-27b",
                api_key=SecretStr("gsk-cross-instance-123"),
            )
            async with AIClient(
                cfg,
                transport=httpx.MockTransport(groq_handler),
                sleep_fn=sleep_fn,
                clock=clock,
                max_retries=0,
            ) as c1:
                r1 = await c1.complete(system_prompt="s", user_prompt="u1", stage="profiler")
            async with AIClient(
                cfg,
                transport=httpx.MockTransport(groq_handler),
                sleep_fn=sleep_fn,
                clock=clock,
                max_retries=0,
            ) as c2:
                r2 = await c2.complete(system_prompt="s", user_prompt="u2", stage="translator")
            return r1.text, r2.text

        t1, t2 = asyncio.run(run_cross_instance())
        assert t1 == "Siap." or t1 == "Siap!"
        assert t2 == "Siap!"
        assert len(seen_bodies) == 3
        assert "reasoning_effort" in seen_bodies[0]
        assert "reasoning_effort" not in seen_bodies[1]
        assert "reasoning_effort" not in seen_bodies[2]

        # 2. clear_thinking_param_unsupported_cache() resets module cache; enable_thinking error
        # also triggers.
        clear_thinking_param_unsupported_cache()
        enable_seen: list[dict[str, object]] = []

        def enable_thinking_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            enable_seen.append(body)
            if "reasoning_effort" in body:
                return httpx.Response(
                    400,
                    json={"error": {"message": "enable_thinking is not supported on this route"}},
                )
            return httpx.Response(
                200,
                json={"choices": [{"finish_reason": "stop", "message": {"content": "Aman!"}}]},
            )

        async def run_after_clear() -> str:
            _, clock, sleep_fn = _fake_clock_and_sleep()
            cfg = AIProviderConfig(
                provider="groq",
                model_id="qwen/qwen3.8-27b",
                api_key=SecretStr("gsk-after-clear-123"),
            )
            async with AIClient(
                cfg,
                transport=httpx.MockTransport(enable_thinking_handler),
                sleep_fn=sleep_fn,
                clock=clock,
                max_retries=0,
            ) as c3:
                res = await c3.complete(system_prompt="s", user_prompt="u3", stage="translator")
                return res.text

        assert asyncio.run(run_after_clear()) == "Aman!"
        assert len(enable_seen) == 2
        assert "reasoning_effort" in enable_seen[0]
        assert "reasoning_effort" not in enable_seen[1]

        # 3. Gemini thoughtsTokenCount adds to output_tokens.
        def gemini_thoughts_handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "candidates": [
                        {"finishReason": "STOP", "content": {"parts": [{"text": "Halo!"}]}}
                    ],
                    "usageMetadata": {
                        "promptTokenCount": 20,
                        "candidatesTokenCount": 5,
                        "thoughtsTokenCount": 35,
                    },
                },
            )

        async def run_thoughts_usage() -> tuple[int, int]:
            _, clock, sleep_fn = _fake_clock_and_sleep()
            cfg = AIProviderConfig(
                provider="gemini",
                model_id="gemini-3.8-flash",
                api_key=SecretStr("AIzaThoughtsTest123"),
            )
            async with AIClient(
                cfg,
                transport=httpx.MockTransport(gemini_thoughts_handler),
                sleep_fn=sleep_fn,
                clock=clock,
                max_retries=0,
            ) as client:
                res = await client.complete(system_prompt="s", user_prompt="u", stage="translator")
                return res.input_tokens, res.output_tokens

        assert asyncio.run(run_thoughts_usage()) == (20, 40)
    finally:
        clear_thinking_param_unsupported_cache()
