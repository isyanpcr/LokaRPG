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
    assert resolve_thinking_suppression("gemini", "gemma-4-31b-it") == (
        "generationConfig.thinkingConfig",
        {"thinkingLevel": "minimal"},
    )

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
    assert resolve_thinking_suppression("openrouter", "openrouter/free") == (
        "reasoning",
        {"enabled": False},
    )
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
        "reasoning_effort",
        "none",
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


def test_provider_api_key_validation_endpoints_and_ssrf_guards() -> None:
    from lokarpg.translators.ai_client import test_provider_api_key

    seen_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        url_str = str(request.url)
        host = request.url.host
        if host == "generativelanguage.googleapis.com":
            assert "key=" not in url_str
            key_hdr = request.headers.get("x-goog-api-key", "")
            if key_hdr == "AIzaValidKey123456":
                return httpx.Response(200, json={"models": [{"name": "models/gemini"}]})
            if key_hdr == "AIzaRateLimitedKey":
                return httpx.Response(429, json={"error": {"message": "Rate limit"}})
            if key_hdr == "AIzaBadBody400Key":
                return httpx.Response(
                    400,
                    json={"error": {"status": "INVALID_ARGUMENT", "message": "API_KEY_INVALID"}},
                )
            return httpx.Response(401, json={"error": {"message": "Unauthorized"}})
        if host == "openrouter.ai":
            auth = request.headers.get("authorization", "")
            if request.url.path.endswith("/key"):
                if auth == "Bearer sk-or-fallback-models":
                    return httpx.Response(404, json={"error": "Not found"})
                return httpx.Response(200, json={"data": {"label": "ok"}})
            if request.url.path.endswith("/models"):
                return httpx.Response(200, json={"data": []})
        if host in ("api.groq.com", "api.deepseek.com", "api.example.invalid"):
            auth = request.headers.get("authorization", "")
            if auth == "Bearer gsk_valid_secret":
                return httpx.Response(200, json={"data": [{"id": "m1"}]})
            return httpx.Response(401, json={"error": {"message": f"Bad token {auth}"}})
        if host == "127.0.0.1":
            return httpx.Response(200, json={"models": [{"name": "gemma4:12b"}]})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)

    async def exercise() -> None:
        res_ok = await test_provider_api_key("gemini", "AIzaValidKey123456", transport=transport)
        assert res_ok["valid"] is True
        assert res_ok["status"] == "valid"
        assert res_ok["status_code"] == 200
        assert "AIzaValidKey123456" not in res_ok["detail"]

        res_429 = await test_provider_api_key("gemini", "AIzaRateLimitedKey", transport=transport)
        assert res_429["valid"] is True
        assert res_429["status"] == "rate_limited"
        assert res_429["status_code"] == 429

        res_400 = await test_provider_api_key("gemini", "AIzaBadBody400Key", transport=transport)
        assert res_400["valid"] is False
        assert res_400["status"] == "invalid"
        assert res_400["status_code"] == 400

        res_or = await test_provider_api_key("openrouter", "sk-or-ok", transport=transport)
        assert res_or["valid"] is True
        assert res_or["status"] == "valid"

        res_or_fb = await test_provider_api_key(
            "openrouter", "sk-or-fallback-models", transport=transport
        )
        assert res_or_fb["valid"] is True
        assert res_or_fb["status"] == "valid"

        res_groq = await test_provider_api_key("groq", "gsk_valid_secret", transport=transport)
        assert res_groq["valid"] is True

        res_ds_bad = await test_provider_api_key(
            "deepseek", "sk-leak-check-9999", transport=transport
        )
        assert res_ds_bad["valid"] is False
        assert res_ds_bad["status"] == "invalid"
        assert "sk-leak-check-9999" not in res_ds_bad["detail"]

        res_compat = await test_provider_api_key(
            "openai_compat",
            "gsk_valid_secret",
            base_url="https://api.example.invalid/v1/chat/completions",
            transport=transport,
        )
        assert res_compat["valid"] is True
        assert seen_requests[-1].url.path == "/v1/models"

        res_ollama = await test_provider_api_key(
            "ollama", None, base_url="http://127.0.0.1:11434", transport=transport
        )
        assert res_ollama["valid"] is True
        assert res_ollama["status"] == "valid"

        calls_before = len(seen_requests)
        for bad_url in (
            "http://169.254.169.254/latest/meta-data",
            "file:///etc/passwd",
            "http://api.public.example.com/v1",
        ):
            res_ssrf = await test_provider_api_key(
                "openai_compat", "sk-any", base_url=bad_url, transport=transport
            )
            assert res_ssrf["valid"] is False
            assert res_ssrf["status"] == "error"
            assert res_ssrf["status_code"] is None
        assert len(seen_requests) == calls_before

    asyncio.run(exercise())


def test_ai_client_multi_key_rotation_rpd_401_402_rpm_and_exhaustion() -> None:
    from lokarpg.translators.base import DailyQuotaExhaustedError, PaymentRequiredError

    # 1. RPD on key1 -> rotates to key2 & remembers dead key1 on subsequent call.
    seen_keys_rpd: list[str] = []

    def rpd_handler(request: httpx.Request) -> httpx.Response:
        k = request.headers.get("x-goog-api-key", "")
        seen_keys_rpd.append(k)
        if k == "AIzaKeyOneRPD000001":
            return httpx.Response(
                429,
                json={
                    "error": {
                        "message": "Quota exceeded for quota metric 'Requests per day'",
                        "details": [
                            {
                                "@type": "type.googleapis.com/google.rpc.QuotaFailure",
                                "violations": [{"quotaId": "GenerateRequestsPerDayPerProject"}],
                            }
                        ],
                    }
                },
            )
        return _gemini_ok_response("Dari Key 2!")

    _, clock, sleep_fn = _fake_clock_and_sleep()
    cfg_rpd = AIProviderConfig(
        provider="gemini",
        model_id="gemini-3.5-flash-lite",
        api_keys=(SecretStr("AIzaKeyOneRPD000001"), SecretStr("AIzaKeyTwoOK0000002")),
    )

    async def run_rpd() -> tuple[str, str]:
        async with AIClient(
            cfg_rpd,
            transport=httpx.MockTransport(rpd_handler),
            sleep_fn=sleep_fn,
            clock=clock,
            rng=lambda: 0.0,
        ) as client:
            r1 = await client.complete(system_prompt="s", user_prompt="u1", stage="translator")
            r2 = await client.complete(system_prompt="s", user_prompt="u2", stage="translator")
            return r1.text, r2.text

    assert asyncio.run(run_rpd()) == ("Dari Key 2!", "Dari Key 2!")
    assert seen_keys_rpd == [
        "AIzaKeyOneRPD000001",
        "AIzaKeyTwoOK0000002",
        "AIzaKeyTwoOK0000002",
    ]

    # 2. 401 -> 402 -> success on key3.
    seen_keys_auth: list[str] = []

    def auth_pay_handler(request: httpx.Request) -> httpx.Response:
        k = request.headers.get("x-goog-api-key", "")
        seen_keys_auth.append(k)
        if k == "AIzaBad401Key00001":
            return httpx.Response(401, json={"error": {"message": "Invalid key"}})
        if k == "AIzaPay402Key00002":
            return httpx.Response(402, json={"error": {"message": "Payment required"}})
        return _gemini_ok_response("Dari Key 3!")

    cfg_3 = AIProviderConfig(
        provider="gemini",
        model_id="gemini-3.5-flash-lite",
        api_keys=(
            SecretStr("AIzaBad401Key00001"),
            SecretStr("AIzaPay402Key00002"),
            SecretStr("AIzaGoodKey0000003"),
        ),
    )

    async def run_3() -> str:
        async with AIClient(
            cfg_3,
            transport=httpx.MockTransport(auth_pay_handler),
            sleep_fn=sleep_fn,
            clock=clock,
            rng=lambda: 0.0,
        ) as client:
            res = await client.complete(system_prompt="s", user_prompt="u", stage="translator")
            return res.text

    assert asyncio.run(run_3()) == "Dari Key 3!"
    assert seen_keys_auth == [
        "AIzaBad401Key00001",
        "AIzaPay402Key00002",
        "AIzaGoodKey0000003",
    ]

    # 3. 429 RPM on key1 throttles key1 pacer & rotates immediately to fresh key2.
    rpm_seen: list[str] = []
    sleeps_rpm, clock_rpm, sleep_rpm = _fake_clock_and_sleep()

    def rpm_handler(request: httpx.Request) -> httpx.Response:
        k = request.headers.get("x-goog-api-key", "")
        rpm_seen.append(k)
        if k == "AIzaRpmKey10000001":
            return httpx.Response(
                429, headers={"Retry-After": "10"}, json={"error": {"message": "Too many"}}
            )
        return _gemini_ok_response("Key 2 cepat!")

    cfg_rpm = AIProviderConfig(
        provider="gemini",
        model_id="gemini-3.5-flash-lite",
        api_keys=(SecretStr("AIzaRpmKey10000001"), SecretStr("AIzaRpmKey20000002")),
    )

    async def run_rpm() -> str:
        async with AIClient(
            cfg_rpm,
            transport=httpx.MockTransport(rpm_handler),
            sleep_fn=sleep_rpm,
            clock=clock_rpm,
            rng=lambda: 0.0,
            max_retries=1,
        ) as client:
            res = await client.complete(system_prompt="s", user_prompt="u", stage="translator")
            return res.text

    assert asyncio.run(run_rpm()) == "Key 2 cepat!"
    assert rpm_seen == ["AIzaRpmKey10000001", "AIzaRpmKey20000002"]
    assert sleeps_rpm == []

    # 4. All keys exhausted -> raises DailyQuotaExhaustedError / PaymentRequiredError.
    def all_rpd(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            json={"error": {"message": "Requests per day exceeded"}},
        )

    async def run_all_rpd() -> None:
        async with AIClient(
            cfg_rpd,
            transport=httpx.MockTransport(all_rpd),
            sleep_fn=sleep_fn,
            clock=clock,
        ) as client:
            with pytest.raises(DailyQuotaExhaustedError):
                await client.complete(system_prompt="s", user_prompt="u", stage="translator")

    asyncio.run(run_all_rpd())

    def all_402(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(402, json={"error": {"message": "Payment required"}})

    async def run_all_402() -> None:
        async with AIClient(
            cfg_rpd,
            transport=httpx.MockTransport(all_402),
            sleep_fn=sleep_fn,
            clock=clock,
        ) as client:
            with pytest.raises(PaymentRequiredError):
                await client.complete(system_prompt="s", user_prompt="u", stage="translator")

    asyncio.run(run_all_402())


def test_w22_auth_error_rotation_and_single_key_fail_fast() -> None:
    """400 API_KEY_INVALID and 403 rotate in key pools and fail_fast on single keys."""
    seen: list[str] = []
    _, clock, sleep_fn = _fake_clock_and_sleep()

    def pool_handler(request: httpx.Request) -> httpx.Response:
        k = request.headers.get("x-goog-api-key", "")
        seen.append(k)
        if k == "AIzaBad400Key00001":
            return httpx.Response(
                400, json={"error": {"status": "INVALID_ARGUMENT", "message": "API_KEY_INVALID"}}
            )
        if k == "AIzaBad403Key00002":
            return httpx.Response(403, json={"error": {"message": "Forbidden"}})
        return _gemini_ok_response("Pool OK!")

    cfg_pool = AIProviderConfig(
        provider="gemini",
        model_id="gemini-3.5-flash-lite",
        api_keys=(
            SecretStr("AIzaBad400Key00001"),
            SecretStr("AIzaBad403Key00002"),
            SecretStr("AIzaGoodKey0000003"),
        ),
    )

    async def run_pool() -> str:
        async with AIClient(
            cfg_pool,
            transport=httpx.MockTransport(pool_handler),
            sleep_fn=sleep_fn,
            clock=clock,
            rng=lambda: 0.0,
        ) as client:
            res = await client.complete(system_prompt="s", user_prompt="u", stage="translator")
            return res.text

    assert asyncio.run(run_pool()) == "Pool OK!"
    assert seen == ["AIzaBad400Key00001", "AIzaBad403Key00002", "AIzaGoodKey0000003"]

    single_calls = 0

    def single_handler(_request: httpx.Request) -> httpx.Response:
        nonlocal single_calls
        single_calls += 1
        return httpx.Response(400, json={"error": {"message": "PERMISSION_DENIED"}})

    cfg_single = AIProviderConfig(
        provider="gemini",
        model_id="gemini-3.5-flash-lite",
        api_key=SecretStr("AIzaSingleBad00001"),
    )

    async def run_single() -> None:
        async with AIClient(
            cfg_single,
            transport=httpx.MockTransport(single_handler),
            sleep_fn=sleep_fn,
            clock=clock,
            max_retries=2,
        ) as client:
            with pytest.raises(TranslationBackendError) as exc_info:
                await client.complete(system_prompt="s", user_prompt="u", stage="translator")
            assert exc_info.value.fail_fast is True
            assert exc_info.value.status_code == 400

    asyncio.run(run_single())
    assert single_calls == 1


def test_w22_key_pool_active_breaker_and_half_open_probe() -> None:
    """active_circuit_breaker and is_any_half_open track enabled slots instead of slots[0]."""
    _, clock, sleep_fn = _fake_clock_and_sleep()
    cfg = AIProviderConfig(
        provider="gemini",
        model_id="gemini-3.5-flash-lite",
        api_keys=(SecretStr("AIzaSlot0000000001"), SecretStr("AIzaSlot0000000002")),
    )
    client = AIClient(cfg, sleep_fn=sleep_fn, clock=clock, rng=lambda: 0.0)
    assert client._key_pool is not None
    slot0, slot1 = client._key_pool.slots
    assert client.active_circuit_breaker is slot0.circuit_breaker
    assert client.is_any_half_open() is False

    # Disable slot 0 and move slot 1 to half_open after opening + advancing clock.
    client._key_pool.mark_disabled(slot0, "auth_error", RuntimeError("bad key"))
    assert client.active_circuit_breaker is slot1.circuit_breaker
    slot1.circuit_breaker.failure_threshold = 1
    slot1.circuit_breaker.record_failure()
    assert slot1.circuit_breaker.state == "open"
    t_now = clock()
    client._key_pool.slots[1].circuit_breaker._clock = lambda: t_now + 60.0
    assert slot1.circuit_breaker.state == "half_open"
    assert client.is_any_half_open() is True
    assert client.circuit_breaker is slot0.circuit_breaker


def test_w22_resolved_api_keys_strips_whitespace() -> None:
    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-4o-mini",
        api_key=SecretStr("  sk-primary-12345  "),
        api_keys=(SecretStr("sk-primary-12345"), SecretStr("\tsk-second-67890\n")),
    )
    assert [k.get_secret_value() for k in cfg.resolved_api_keys()] == [
        "sk-primary-12345",
        "sk-second-67890",
    ]


def test_w22_sanitize_error_text_userinfo_socks_and_fragment() -> None:
    from lokarpg.translators.ai_client import sanitize_error_text

    # Single-token userinfo is redacted while already-redacted user:pass stays untouched.
    assert (
        sanitize_error_text("https://tokSecret123@example.com/v1")
        == "https://[REDACTED]@example.com/v1"
    )
    assert (
        sanitize_error_text("https://user:[REDACTED]@example.com/v1")
        == "https://user:[REDACTED]@example.com/v1"
    )
    assert (
        sanitize_error_text("socks5://tokSecret123@proxy.local:1080")
        == "socks5://[REDACTED]@proxy.local:1080"
    )
    assert (
        sanitize_error_text("socks4a://alice:s3cr3t@proxy.local:1080")
        == "socks4a://alice:[REDACTED]@proxy.local:1080"
    )
    assert (
        sanitize_error_text("https://example.com/cb#access_token=abc999xyz&state=ok")
        == "https://example.com/cb#access_token=[REDACTED]&state=ok"
    )
    assert (
        sanitize_error_text("https://example.com/cb%23api_key%3Dabc999xyz")
        == "https://example.com/cb%23api_key%3D[REDACTED]"
    )


def test_429_rpm_quota_violation_is_not_payment_required() -> None:
    """429 PerMinute QuotaFailure retries/throttles; limit:0 and PerDay classify separately."""
    from lokarpg.translators.ai_client import (
        AIClient,
        _is_daily_quota_exhausted,
        _is_payment_or_quota_exhausted,
    )
    from lokarpg.translators.base import PaymentRequiredError

    rpm_resp = httpx.Response(
        429,
        json={
            "error": {
                "code": 429,
                "status": "RESOURCE_EXHAUSTED",
                "message": "Quota exceeded for quota metric.",
                "details": [
                    {
                        "@type": "type.googleapis.com/google.rpc.QuotaFailure",
                        "violations": [
                            {
                                "quotaMetric": "generativelanguage.googleapis.com/requests",
                                "quotaId": "GenerateRequestsPerMinutePerProjectPerModel",
                                "quotaValue": "15",
                            }
                        ],
                    }
                ],
            }
        },
    )
    assert _is_payment_or_quota_exhausted(rpm_resp) is False
    assert _is_daily_quota_exhausted(rpm_resp) is False

    limit_zero_resp = httpx.Response(
        429,
        json={
            "error": {
                "code": 429,
                "status": "RESOURCE_EXHAUSTED",
                "message": "You exceeded your current quota, limit: 0 for model.",
            }
        },
    )
    assert _is_payment_or_quota_exhausted(limit_zero_resp) is True

    daily_resp = httpx.Response(
        429,
        json={
            "error": {
                "code": 429,
                "status": "RESOURCE_EXHAUSTED",
                "message": "Daily quota exceeded.",
                "details": [
                    {
                        "@type": "type.googleapis.com/google.rpc.QuotaFailure",
                        "violations": [
                            {
                                "quotaId": "GenerateRequestsPerDayPerProjectPerModel",
                                "quotaValue": "50",
                            }
                        ],
                    }
                ],
            }
        },
    )
    assert _is_daily_quota_exhausted(daily_resp) is True

    calls = 0
    _, clock, sleep_fn = _fake_clock_and_sleep()

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return rpm_resp
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"parts": [{"text": "OK"}]}}],
                "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 2},
            },
        )

    cfg = AIProviderConfig(
        provider="gemini",
        model_id="gemini-2.5-flash",
        api_keys=(SecretStr("AIzaRpmOnlyTest00001"),),
    )

    async def run() -> str:
        async with AIClient(
            cfg,
            transport=httpx.MockTransport(handler),
            sleep_fn=sleep_fn,
            clock=clock,
            rng=lambda: 0.0,
            max_retries=1,
        ) as client:
            try:
                res = await client.complete(system_prompt="s", user_prompt="u", stage="translator")
            except PaymentRequiredError as exc:
                raise AssertionError(f"RPM 429 must not raise PaymentRequiredError: {exc}") from exc
            return res.text

    assert asyncio.run(run()) == "OK"
    assert calls == 2


def test_wave2a_max_tokens_mapping_repair_stage_and_timeout_override() -> None:
    """max_tokens=None omits limit keys; max_tokens=512 maps per provider; repair sets num_ctx."""
    recorded: list[tuple[str, dict[str, object], object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        recorded.append((str(request.url), body, request.extensions.get("timeout")))
        if "generateContent" in str(request.url):
            return httpx.Response(
                200,
                json={"candidates": [{"content": {"parts": [{"text": "OK"}]}}]},
            )
        if "/api/chat" in str(request.url):
            return httpx.Response(200, json={"message": {"content": "OK"}})
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": "OK"}}]},
        )

    async def run() -> None:
        _, clk, slp = _fake_clock_and_sleep()
        for cfg in (
            AIProviderConfig(
                provider="gemini",
                model_id="gemini-2.5-flash",
                api_keys=(SecretStr("AIzaWave2aTest00001"),),
            ),
            AIProviderConfig(
                provider="openai_compat",
                model_id="gpt-4o-mini",
                base_url="https://api.example.com/v1",
                api_keys=(SecretStr("sk-wave2a-test-0001"),),
            ),
            AIProviderConfig(
                provider="ollama",
                model_id="llama3.2:3b",
                base_url="http://127.0.0.1:11434",
            ),
        ):
            async with AIClient(
                cfg,
                transport=httpx.MockTransport(handler),
                sleep_fn=slp,
                clock=clk,
                rng=lambda: 0.0,
            ) as client:
                await client.complete(
                    system_prompt="s",
                    user_prompt="u",
                    stage="translator",
                )
                await client.complete(
                    system_prompt="s",
                    user_prompt="u",
                    stage="repair",
                    max_tokens=512,
                    timeout_override=20.0,
                )

    asyncio.run(run())
    assert len(recorded) == 6

    # Gemini
    gem_default, gem_repair = recorded[0][1], recorded[1][1]
    assert "maxOutputTokens" not in gem_default.get("generationConfig", {})
    assert gem_repair["generationConfig"]["maxOutputTokens"] == 512  # type: ignore[index]
    assert recorded[1][2] is not None
    assert recorded[1][2]["read"] == 20.0  # type: ignore[index]

    # OpenAI-compat
    oai_default, oai_repair = recorded[2][1], recorded[3][1]
    assert "max_tokens" not in oai_default
    assert oai_repair["max_tokens"] == 512

    # Ollama native
    oll_default, oll_repair = recorded[4][1], recorded[5][1]
    assert "num_predict" not in oll_default["options"]  # type: ignore[operator]
    assert oll_default["options"]["num_ctx"] == 8192  # type: ignore[index]
    assert oll_repair["options"]["num_predict"] == 512  # type: ignore[index]
    assert oll_repair["options"]["num_ctx"] == 4096  # type: ignore[index]


def test_wave2a_openai_compat_qwen3_non_thinking_and_400_strip_retry() -> None:
    """openai_compat Qwen3 disables thinking via chat_template_kwargs and strips on HTTP 400."""
    from lokarpg.translators.ai_client import (
        _strip_thinking_param,
        clear_thinking_param_unsupported_cache,
        resolve_thinking_suppression,
    )

    assert resolve_thinking_suppression("openai_compat", "Qwen/Qwen3-8B") == (
        "chat_template_kwargs",
        {"enable_thinking": False},
    )
    assert resolve_thinking_suppression("openai_compat", "qwen3.5-27b-instruct") == (
        "chat_template_kwargs",
        {"enable_thinking": False},
    )
    assert resolve_thinking_suppression("openai_compat", "gpt-6-luna") == (
        "reasoning_effort",
        "none",
    )
    assert resolve_thinking_suppression("openai_compat", "gpt-4o-mini") is None

    direct_body = {"enable_thinking": False, "model": "qwen3"}
    assert _strip_thinking_param(direct_body, "openai_compat") is True
    assert "enable_thinking" not in direct_body

    ctk_body = {"chat_template_kwargs": {"enable_thinking": False}, "model": "qwen3"}
    assert _strip_thinking_param(ctk_body, "openai_compat") is True
    assert "chat_template_kwargs" not in ctk_body

    clear_thinking_param_unsupported_cache()
    try:
        seen_bodies: list[dict[str, object]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            seen_bodies.append(body)
            if "chat_template_kwargs" in body:
                return httpx.Response(
                    400,
                    json={"error": {"message": "Unknown field: chat_template_kwargs"}},
                )
            return httpx.Response(
                200,
                json={"choices": [{"finish_reason": "stop", "message": {"content": "Halo!"}}]},
            )

        cfg = AIProviderConfig(
            provider="openai_compat",
            model_id="qwen3-8b",
            base_url="https://api.example.com/v1",
            api_keys=(SecretStr("sk-qwen3-test-00001"),),
        )

        async def run() -> str:
            _, clk, slp = _fake_clock_and_sleep()
            async with AIClient(
                cfg,
                transport=httpx.MockTransport(handler),
                sleep_fn=slp,
                clock=clk,
                rng=lambda: 0.0,
            ) as client:
                res = await client.complete(
                    system_prompt="s",
                    user_prompt="u",
                    stage="repair",
                    max_tokens=256,
                )
                return res.text

        assert asyncio.run(run()) == "Halo!"
        assert len(seen_bodies) == 2
        assert seen_bodies[0]["chat_template_kwargs"] == {"enable_thinking": False}
        assert "chat_template_kwargs" not in seen_bodies[1]
        assert seen_bodies[1]["max_tokens"] == 256
    finally:
        clear_thinking_param_unsupported_cache()
