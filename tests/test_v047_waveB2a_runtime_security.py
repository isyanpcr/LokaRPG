"""Wave B2a TDD contract tests: 5 Wave B1 micro-fixes + H3, H4, H6, H7, H8, M1, M2, M5."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from lokarpg.core.cache import TranslationCache, build_cache_key, hash_source_text
from lokarpg.core.models import (
    CacheEntry,
    DatabaseTerms,
    FontInfo,
    GameStyleProfile,
    LogicScanReport,
    ParsedProject,
    PluginFlags,
    ProjectProfile,
    TextUnit,
    TranslationItem,
    UnitProgressRecord,
)
from lokarpg.translators.ai_client import (
    AIClient,
    AIProviderConfig,
    DailyQuotaExhaustedError,
    PaymentRequiredError,
    _is_daily_quota_exhausted,
    _is_payment_or_quota_exhausted,
    _is_thinking_param_error,
    _parse_retry_delay_seconds,
    build_token_bucket_pacer,
    is_local_base_url,
    merge_extra_params,
    sanitize_error_text,
    strip_think_blocks,
)
from lokarpg.translators.ai_translator import AITranslator
from lokarpg.translators.auto_repair import AutoRepairConfig, run_auto_repair_pass
from lokarpg.translators.base import TranslationBackendError
from lokarpg.translators.profiler import GameStyleProfiler


async def _instant_sleep(_delay: float) -> None:
    return None


def _make_parsed(tmp_path: Path, texts: tuple[str, ...] = ("Hello hero!",)) -> ParsedProject:
    profile = ProjectProfile(
        project_root=tmp_path,
        app_root=tmp_path,
        data_dir=tmp_path / "data",
        game_title="WaveB2a Test",
        plugins=PluginFlags(),
        font=FontInfo(),
        database=DatabaseTerms(),
    )
    units = tuple(
        TextUnit(
            unit_id=f"u{idx}",
            file_name="Map001.json",
            bucket="DIALOGUE",
            source_text=txt,
            speaker="Hero",
            location=f"Map001:0:{idx}",
        )
        for idx, txt in enumerate(texts)
    )
    return ParsedProject(profile=profile, logic_scan=LogicScanReport(), units=units)


# Bagian 1 — 5 Micro-Fix Wave B1


@pytest.mark.anyio
async def test_b1_microfix_h2_ollama_read_timeout_stage2_bisects_instead_of_aborting() -> None:
    cfg = AIProviderConfig(provider="ollama", model_id="gemma4:12b", output_format="json_schema")
    items = [
        TranslationItem(unit_id="u1", source_text="Welcome to the village inn.", bucket="DIALOGUE"),
        TranslationItem(unit_id="u2", source_text="Rest until morning comes.", bucket="DIALOGUE"),
    ]
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        body = json.loads(request.content.decode("utf-8"))
        user_msg = body["messages"][-1]["content"]
        # Timeout when both items are sent together; succeed when bisected into singletons.
        if '"id": 1' in user_msg:
            raise httpx.ReadTimeout("slow batch inference", request=request)
        payload = {"translations": [{"id": 0, "text": "Selamat datang!"}]}
        return httpx.Response(
            200,
            json={"message": {"content": json.dumps(payload)}, "done": True},
        )

    async with (
        AIClient(
            cfg,
            transport=httpx.MockTransport(handler),
            sleep_fn=_instant_sleep,
            max_retries=0,
        ) as client,
        AITranslator(
            cfg,
            style_profile=GameStyleProfile(genre_and_tone="RPG"),
            client=client,
            sleep_fn=_instant_sleep,
        ) as tr,
    ):
        res = await tr.translate_batch(items)

    assert len(res.results) == 2
    assert all(not r.quarantined for r in res.results)
    assert calls >= 3


@pytest.mark.anyio
async def test_b1_microfix_c1_profiler_does_not_retry_fail_fast_404(tmp_path: Path) -> None:
    parsed = _make_parsed(tmp_path)
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(404, json={"error": "model 'gemma4:12b' not found"})

    cfg = AIProviderConfig(provider="ollama", model_id="gemma4:12b", output_format="auto")
    async with GameStyleProfiler(
        cfg,
        transport=httpx.MockTransport(handler),
        sleep_fn=_instant_sleep,
    ) as profiler:
        with pytest.raises(TranslationBackendError) as exc_info:
            await profiler.profile_project(parsed)

    assert exc_info.value.fail_fast is True
    assert calls == 1


def test_b1_microfix_c2_merge_extra_params_case_and_bounds() -> None:
    core = {"model": "gpt-4o", "messages": [], "max_tokens": 1024, "temperature": 0.2}
    merged = merge_extra_params(
        core,
        {
            "Max_Tokens": 2048,
            "temperature": -5.0,
            "max_completion_tokens": 0,
        },
        has_json_schema=True,
    )
    assert "Max_Tokens" not in merged
    assert merged["max_tokens"] == 2048
    assert "max_completion_tokens" not in merged
    # Out-of-range temperature -5.0 must be rejected, preserving core 0.2.
    assert merged["temperature"] == 0.2

    nan_merged = merge_extra_params(
        core,
        {"temperature": float("nan"), "max_completion_tokens": 4096},
        has_json_schema=True,
    )
    assert nan_merged["temperature"] == 0.2
    assert nan_merged["max_completion_tokens"] == 4096
    assert "max_tokens" not in nan_merged


def test_b1_microfix_c3_strip_think_blocks_preserves_midline_json_literal() -> None:
    literal_json = '{"id": 0, "text": "Use <think> tag for reasoning."}'
    assert strip_think_blocks(literal_json) == literal_json
    assert strip_think_blocks("   <think>unclosed at start") == ""
    assert strip_think_blocks("Halo!\n<think>unclosed on new line") == "Halo!"
    assert strip_think_blocks("thought\n</think>\nHalo!") == "Halo!"


def test_b1_microfix_c4_local_url_rejects_mapped_metadata_and_unspecified_and_pacer_burst() -> None:
    assert is_local_base_url("http://[::ffff:169.254.169.254]/v1") is False
    assert is_local_base_url("http://0.0.0.0:1234/v1") is False
    assert is_local_base_url("http://169.254.169.254/v1") is False
    assert is_local_base_url("http://127.0.0.1:1234/v1") is True

    # Local openai_compat with manual rpm_limit must not get cloud paid burst.
    local_cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="qwen3",
        base_url="http://localhost:1234/v1",
        rpm_limit=60,
        concurrency=3,
    )
    pacer = build_token_bucket_pacer(local_cfg)
    assert pacer._rpm_capacity == 1.0


# Bagian 2 — Wave B2a (H3, H4, H6, H7, H8, M1, M2, M5)


@pytest.mark.anyio
async def test_b2a_h3_transient_529_408_524_moderation_403_rpd_tpd_400_credit_and_200_error() -> (
    None
):
    cfg = AIProviderConfig(
        provider="openrouter",
        model_id="openrouter/free",
        api_key=SecretStr("sk-or-v1-test123456"),
    )

    # 1. HTTP 529, 408, 524 retry cleanly and succeed.
    for code in (529, 408, 524):
        calls = 0

        def transient_handler(_req: httpx.Request, _c: int = code) -> httpx.Response:
            nonlocal calls
            calls += 1
            if calls == 1:
                return httpx.Response(_c, json={"error": {"message": "overloaded"}})
            return httpx.Response(
                200,
                json={"choices": [{"finish_reason": "stop", "message": {"content": "OK"}}]},
            )

        async with AIClient(
            cfg,
            transport=httpx.MockTransport(transient_handler),
            sleep_fn=_instant_sleep,
            max_retries=2,
        ) as client:
            res = await client.complete(system_prompt="s", user_prompt="u", stage="translator")
        assert calls == 2 and res.text == "OK"

    # 2. HTTP 403 moderation returns refusal WITHOUT disabling key pool.
    pool_cfg = AIProviderConfig(
        provider="openrouter",
        model_id="openrouter/free",
        api_keys=(SecretStr("sk-or-v1-keyA123456"), SecretStr("sk-or-v1-keyB123456")),
    )

    def mod_403_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            json={"error": {"message": "Your input was flagged by moderation policy"}},
        )

    async with AIClient(
        pool_cfg,
        transport=httpx.MockTransport(mod_403_handler),
        sleep_fn=_instant_sleep,
    ) as client:
        mod_res = await client.complete(system_prompt="s", user_prompt="u", stage="translator")
        assert client._key_pool is not None
        assert client._key_pool.enabled_count() == 2
    assert mod_res.refused is True

    # 3. Daily quota TPD/free-models-per-day/metadata.raw & HTTP 400 credit balance.
    r_groq_tpd = httpx.Response(
        429,
        json={"error": {"message": "Rate limit reached on tokens per day (TPD)"}},
    )
    r_or_day = httpx.Response(
        429,
        json={
            "error": {
                "message": "Rate limit exceeded",
                "metadata": {"raw": "free-models-per-day-high-tier limit hit"},
            }
        },
    )
    r_anth_400 = httpx.Response(
        400,
        json={"error": {"message": "Your credit balance is too low to access the API"}},
    )
    assert _is_daily_quota_exhausted(r_groq_tpd) is True
    assert _is_daily_quota_exhausted(r_or_day) is True
    assert _is_payment_or_quota_exhausted(r_anth_400) is True

    # 4. OpenRouter HTTP 200 with error body (and no choices) raises error instead of empty refusal.
    def or_200_err_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"error": {"code": 402, "message": "Insufficient credits"}},
        )

    async with AIClient(
        cfg,
        transport=httpx.MockTransport(or_200_err_handler),
        sleep_fn=_instant_sleep,
        max_retries=0,
    ) as client:
        with pytest.raises(PaymentRequiredError):
            await client.complete(system_prompt="s", user_prompt="u", stage="translator")

    def or_200_daily_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"error": {"code": 429, "message": "free-models-per-day limit exceeded"}},
        )

    async with AIClient(
        cfg,
        transport=httpx.MockTransport(or_200_daily_handler),
        sleep_fn=_instant_sleep,
        max_retries=0,
    ) as client:
        with pytest.raises(DailyQuotaExhaustedError):
            await client.complete(system_prompt="s", user_prompt="u", stage="translator")


def test_b2a_h4_parse_retry_delay_go_duration_unix_ms_rfc3339_mistral_and_past() -> None:
    r_go = httpx.Response(
        429,
        headers={"x-ratelimit-reset-requests": "1m30s", "x-ratelimit-reset-tokens": "500ms"},
        json={"error": {"message": "rate limit"}},
    )
    assert _parse_retry_delay_seconds(r_go) == pytest.approx(90.0)

    r_ms = httpx.Response(
        429,
        headers={"x-ratelimit-reset-tokens": "500ms"},
        json={"error": {"message": "rate limit"}},
    )
    assert _parse_retry_delay_seconds(r_ms) == pytest.approx(0.5)

    future_ms = int((datetime.now(UTC) + timedelta(seconds=25)).timestamp() * 1000)
    r_unix_ms = httpx.Response(
        429,
        headers={"X-RateLimit-Reset": str(future_ms)},
        json={"error": {"message": "rate limit"}},
    )
    parsed_ms = _parse_retry_delay_seconds(r_unix_ms)
    assert parsed_ms is not None and 20.0 <= parsed_ms <= 30.0

    future_rfc = (datetime.now(UTC) + timedelta(seconds=15)).strftime("%Y-%m-%dT%H:%M:%SZ")
    r_rfc = httpx.Response(
        429,
        headers={"anthropic-ratelimit-requests-reset": future_rfc},
        json={"error": {"message": "rate limit"}},
    )
    parsed_rfc = _parse_retry_delay_seconds(r_rfc)
    assert parsed_rfc is not None and 10.0 <= parsed_rfc <= 20.0

    r_mistral = httpx.Response(
        429,
        headers={"ratelimit-reset": "12"},
        json={"error": {"message": "rate limit"}},
    )
    assert _parse_retry_delay_seconds(r_mistral) == pytest.approx(12.0)

    # Past Retry-After must return None (never 0.0 tight-loop).
    r_past = httpx.Response(
        429,
        headers={"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"},
        json={"error": {"message": "rate limit"}},
    )
    assert _parse_retry_delay_seconds(r_past) is None


@pytest.mark.anyio
async def test_b2a_h6_h7_m2_fail_fast_404_422_schema_cache_and_400_context_bisect() -> None:
    # H7: 422 thinking param error detected
    resp_422 = httpx.Response(422, json={"detail": "Extra inputs are not permitted: reasoning"})
    assert _is_thinking_param_error(resp_422, "openai_compat") is True

    # H6: 404 model_not_found without json_schema fails fast (no silent mass quarantine)
    cfg_bad = AIProviderConfig(
        provider="deepseek",
        model_id="deepseek-nonexistent",
        api_key=SecretStr("sk-test-404-123456"),
    )

    def bad_model_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            404,
            json={"error": {"code": "model_not_found", "message": "Model does not exist"}},
        )

    async with (
        AIClient(
            cfg_bad,
            transport=httpx.MockTransport(bad_model_handler),
            sleep_fn=_instant_sleep,
            max_retries=0,
        ) as cl_bad,
        AITranslator(cfg_bad, client=cl_bad, sleep_fn=_instant_sleep) as tr,
    ):
        with pytest.raises(TranslationBackendError) as exc_404:
            await tr.translate_batch(
                [TranslationItem(unit_id="u1", source_text="Hello!", bucket="DIALOGUE")]
            )
    assert exc_404.value.fail_fast is True
    assert "model not found" in str(exc_404.value).lower()

    # H6 + H7: 422 on json_schema downgrades to jsonl AND caches downgrade across batches!
    cfg_or = AIProviderConfig(
        provider="openrouter",
        model_id="openai/gpt-4o-mini",
        api_key=SecretStr("sk-or-v1-test123456"),
        output_format="auto",
    )
    schema_calls = 0

    def schema_422_handler(request: httpx.Request) -> httpx.Response:
        nonlocal schema_calls
        body = json.loads(request.content.decode("utf-8"))
        if "response_format" in body:
            schema_calls += 1
            return httpx.Response(422, json={"error": {"message": "json_schema not supported"}})
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": json.dumps({"id": 0, "text": "Halo!"})},
                    }
                ]
            },
        )

    async with (
        AIClient(
            cfg_or,
            transport=httpx.MockTransport(schema_422_handler),
            sleep_fn=_instant_sleep,
            max_retries=0,
        ) as cl_or,
        AITranslator(cfg_or, client=cl_or, sleep_fn=_instant_sleep) as tr_or,
    ):
        r1 = await tr_or.translate_batch(
            [TranslationItem(unit_id="u1", source_text="Hello!", bucket="DIALOGUE")]
        )
        r2 = await tr_or.translate_batch(
            [TranslationItem(unit_id="u2", source_text="Goodbye!", bucket="DIALOGUE")]
        )
    assert r1.results[0].translated_text == "Halo!"
    assert r2.results[0].translated_text == "Halo!"
    # Second batch skips doomed json_schema attempt because downgrade is cached!
    assert schema_calls == 1

    # M2: HTTP 400 context_length_exceeded triggers binary-split bisection
    cfg_ctx = AIProviderConfig(
        provider="deepseek",
        model_id="deepseek-chat",
        api_key=SecretStr("sk-test-ctx-123456"),
    )
    ctx_calls = 0

    def ctx_400_handler(request: httpx.Request) -> httpx.Response:
        nonlocal ctx_calls
        ctx_calls += 1
        body = json.loads(request.content.decode("utf-8"))
        user_msg = body["messages"][-1]["content"]
        if '"id": 1' in user_msg:
            return httpx.Response(
                400,
                json={
                    "error": {
                        "code": "context_length_exceeded",
                        "message": "This model's maximum context length is 4096 tokens.",
                    }
                },
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": json.dumps({"id": 0, "text": "Terjemahan!"})},
                    }
                ]
            },
        )

    async with (
        AIClient(
            cfg_ctx,
            transport=httpx.MockTransport(ctx_400_handler),
            sleep_fn=_instant_sleep,
            max_retries=0,
        ) as cl_ctx,
        AITranslator(cfg_ctx, client=cl_ctx, sleep_fn=_instant_sleep) as tr_ctx,
    ):
        ctx_res = await tr_ctx.translate_batch(
            [
                TranslationItem(unit_id="c1", source_text="First long line.", bucket="DIALOGUE"),
                TranslationItem(unit_id="c2", source_text="Second long line.", bucket="DIALOGUE"),
            ]
        )
    assert len(ctx_res.results) == 2
    assert all(not r.quarantined for r in ctx_res.results)
    assert ctx_calls == 3


@pytest.mark.anyio
async def test_b2a_h8_translategemma_guard_and_truncated_rejection_in_auto_repair(
    tmp_path: Path,
) -> None:
    parsed = _make_parsed(tmp_path, ("ウナの勝利！",))
    cache = TranslationCache(tmp_path / "h8.sqlite")
    try:
        cache.create_job(
            job_id="jh8",
            project_root=tmp_path,
            mode="hybrid",
            provider="ollama",
            model_id="translategemma:12b",
            config={},
            total_units=1,
        )
        ckey = build_cache_key(
            mode="hybrid",
            provider="free_google",
            model_id="google",
            prompt_ver="v1",
            glossary_hash="none",
            pronoun_matrix_hash="none",
            style_guide_hash="none",
            speaker_id="Hero",
            context_bucket="DIALOGUE",
            normalized_source="ウナの勝利！",
            source_lang="ja",
        )
        cache.upsert_translations(
            [
                CacheEntry(
                    cache_key=ckey,
                    source_hash=hash_source_text("ウナの勝利！"),
                    context_bucket="DIALOGUE",
                    speaker_id="Hero",
                    mode="hybrid",
                    provider="free_google",
                    model_id="google",
                    source_text="ウナの勝利！",
                    translated_text="Una dikalahkan!",
                    origin="draft_mt",
                    source_lang="ja",
                )
            ]
        )
        cache.register_job_units(
            "jh8",
            [
                UnitProgressRecord(
                    job_id="jh8",
                    unit_id="u0",
                    file_name="Map001.json",
                    status="translated",
                    cache_key=ckey,
                )
            ],
        )

        # 1. translategemma is cleanly skipped without hitting network
        def forbid_net(_req: httpx.Request) -> httpx.Response:
            raise AssertionError("translategemma must be skipped in auto_repair")

        cfg_tg = AIProviderConfig(provider="ollama", model_id="translategemma:12b")
        async with AIClient(cfg_tg, transport=httpx.MockTransport(forbid_net)) as cl_tg:
            summary_tg = await run_auto_repair_pass(
                parsed,
                cache,
                ai_client=cl_tg,
                job_id="jh8",
                source_lang="ja",
                config=AutoRepairConfig(enabled=True, budget_ratio=1.0, budget_cap=5),
            )
        assert summary_tg.aborted_reason == "unsupported_model"
        assert summary_tg.attempted == 0

        # 2. Truncated repair output (finish_reason="length") is rejected
        def trunc_handler(_req: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "choices": [{"finish_reason": "length", "message": {"content": "Una menang"}}]
                },
            )

        cfg_oai = AIProviderConfig(
            provider="openai_compat",
            model_id="gpt-4o-mini",
            base_url="https://api.openai.com/v1",
            api_key=SecretStr("sk-test-trunc-123"),
        )
        async with AIClient(cfg_oai, transport=httpx.MockTransport(trunc_handler)) as cl_tr:
            summary_tr = await run_auto_repair_pass(
                parsed,
                cache,
                ai_client=cl_tr,
                job_id="jh8",
                source_lang="ja",
                config=AutoRepairConfig(enabled=True, budget_ratio=1.0, budget_cap=5),
            )
        assert summary_tr.accepted == 0
        assert summary_tr.rejected == 1
    finally:
        cache.close()


@pytest.mark.anyio
async def test_b2a_m1_groq_free_8k_tpm_clamps_dynamic_max_tokens() -> None:
    seen_bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_bodies.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": "OK"}}]},
        )

    cfg = AIProviderConfig(
        provider="groq",
        model_id="openai/gpt-oss-20b",
        api_key=SecretStr("gsk_test_groq_cap_12345"),
    )
    big_user_prompt = "Translate this long RPG Maker scene line into natural Indonesian.\n" * 180
    sys_prompt = "System instructions for localization.\n" * 40

    async with AIClient(cfg, transport=httpx.MockTransport(handler)) as client:
        await client.complete(
            system_prompt=sys_prompt, user_prompt=big_user_prompt, stage="translator"
        )

    assert len(seen_bodies) == 1
    sent_max = seen_bodies[0].get("max_tokens")
    assert isinstance(sent_max, int)
    # Input (~3000+ tok) + max_tokens must stay safely below Groq Free 8,000 TPM limit.
    assert sent_max < 5000


def test_b2a_m5_secret_redaction_patterns_and_cli_logging_filter() -> None:
    from lokarpg.cli import _install_cli_secret_redaction_filter

    samples = [
        ("gsk_AbCd_Ef1234567890xyz", "gsk_"),
        ("gsk_12345678-secretpart", "secretpart"),
        ("csk-4m9x8k2p99887766", "4m9x8k2p"),
        ("fw_3Zabcd1234567890", "3Zabcd"),
        ("tgp_v1_AbCdEf1234567890", "AbCdEf"),
        ("Authorization: ApiKey supersecretvalue12345", "supersecretvalue12345"),
    ]
    for raw, leak in samples:
        redacted = sanitize_error_text(raw)
        assert leak not in redacted, f"Secret leaked in {raw!r} -> {redacted!r}"

    # Normal text and shield placeholders must remain intact.
    safe_txt = r"Halo \N[1] <T0> <Y1> selamat datang di desa!"
    assert sanitize_error_text(safe_txt) == safe_txt

    # CLI secret redaction filter installs idempotently on root logger.
    root_logger = logging.getLogger()
    orig_filters = list(root_logger.filters)
    try:
        _install_cli_secret_redaction_filter()
        rec = logging.LogRecord(
            name="test.cli",
            level=logging.WARNING,
            pathname=__file__,
            lineno=1,
            msg="Failed request with csk-4m9x8k2p99887766 and gsk_AbCd_Ef1234567890xyz",
            args=(),
            exc_info=None,
        )
        for flt in root_logger.filters:
            flt.filter(rec)
        assert "4m9x8k2p" not in str(rec.msg)
        assert "Ef1234567890xyz" not in str(rec.msg)
    finally:
        root_logger.filters = orig_filters
