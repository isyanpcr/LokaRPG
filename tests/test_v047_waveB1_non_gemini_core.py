"""Wave B1 TDD contract tests for non-Gemini multi-provider core fixes (C1-C4, H1, H2, H5)."""

from __future__ import annotations

import asyncio
import json
import socket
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
    LogicScanReport,
    ParsedProject,
    PluginFlags,
    ProjectProfile,
    TextUnit,
    TranslationItem,
    UnitProgressRecord,
)
from lokarpg.translators._http import PinnedDNSTransport
from lokarpg.translators.ai_client import (
    AIClient,
    AIProviderConfig,
    estimate_translation_cost,
    is_paid_tier_config,
    is_thinking_ollama_model,
    merge_extra_params,
    recommended_batch_sizing,
    resolve_thinking_suppression,
    strip_think_blocks,
)
from lokarpg.translators.auto_repair import AutoRepairConfig, run_auto_repair_pass
from lokarpg.translators.base import TranslationBackendError
from lokarpg.translators.profiler import GameStyleProfiler


def _make_parsed(tmp_path: Path, texts: tuple[str, ...] = ("Hello hero!",)) -> ParsedProject:
    profile = ProjectProfile(
        project_root=tmp_path,
        app_root=tmp_path,
        data_dir=tmp_path / "data",
        game_title="WaveB1 Test",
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


async def _instant_sleep(_delay: float) -> None:
    return None


# C1: openrouter/free Stage-1 Profiler avoids strict schema & falls back on 400/422


def test_b1_c1_openrouter_free_profiler_avoids_strict_schema_and_falls_back(tmp_path: Path) -> None:
    from lokarpg.translators.ai_client import _OPENROUTER_JSONL_AUTO_HINTS as client_hints
    from lokarpg.translators.ai_translator import _OPENROUTER_JSONL_AUTO_HINTS as tr_hints

    assert client_hints == tr_hints
    parsed = _make_parsed(tmp_path)
    profile_json = json.dumps(
        {
            "genre_and_tone": "Fantasy RPG",
            "default_casualness_tier": "tier_2_santai_natural",
            "pronoun_entries": [],
            "glossary_entries": [],
        }
    )

    # 1. openrouter/free under output_format="auto" must NOT send response_format json_schema.
    free_bodies: list[dict[str, Any]] = []

    def free_handler(request: httpx.Request) -> httpx.Response:
        free_bodies.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": profile_json}}]},
        )

    cfg_free = AIProviderConfig(
        provider="openrouter",
        model_id="openrouter/free",
        api_key=SecretStr("sk-or-test-123456"),
        output_format="auto",
    )

    async def run_free() -> Any:
        async with GameStyleProfiler(
            cfg_free,
            transport=httpx.MockTransport(free_handler),
            sleep_fn=_instant_sleep,
        ) as profiler:
            return await profiler.profile_project(parsed)

    prof = asyncio.run(run_free())
    assert prof.genre_and_tone == "Fantasy RPG"
    assert len(free_bodies) == 1
    assert "response_format" not in free_bodies[0]
    assert "genre_and_tone" in free_bodies[0]["messages"][0]["content"]

    # 2. Paid OpenRouter model under auto tries json_schema, falls back cleanly on HTTP 400.
    paid_bodies: list[dict[str, Any]] = []

    def paid_fallback_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        paid_bodies.append(body)
        if "response_format" in body:
            return httpx.Response(400, json={"error": {"message": "json_schema unsupported"}})
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": profile_json}}]},
        )

    cfg_paid = AIProviderConfig(
        provider="openrouter",
        model_id="openai/gpt-4o-mini",
        api_key=SecretStr("sk-or-test-123456"),
        output_format="auto",
    )

    async def run_paid() -> Any:
        async with GameStyleProfiler(
            cfg_paid,
            transport=httpx.MockTransport(paid_fallback_handler),
            sleep_fn=_instant_sleep,
        ) as profiler:
            return await profiler.profile_project(parsed)

    prof2 = asyncio.run(run_paid())
    assert prof2.genre_and_tone == "Fantasy RPG"
    assert len(paid_bodies) == 2
    assert "response_format" in paid_bodies[0]
    assert "response_format" not in paid_bodies[1]
    assert "genre_and_tone" in paid_bodies[1]["messages"][0]["content"]


# C2: OpenAI reasoning models (o1/o3/o4-mini/gpt-5*) & gpt-6-luna + merge_extra_params


def test_b1_c2_openai_reasoning_models_and_gpt6_luna_and_extra_params_override() -> None:
    assert resolve_thinking_suppression("openai_compat", "gpt-6-luna") == (
        "reasoning_effort",
        "none",
    )
    assert resolve_thinking_suppression("openai_compat", "o3-mini") == (
        "reasoning_effort",
        "low",
    )

    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": "Halo!"}}]},
        )

    prompt = "Translate the following RPG Maker dialogue lines into Indonesian.\n" * 6

    async def run() -> None:
        for model_id in ("o3-mini", "gpt-5-mini", "gpt-6-luna", "gpt-4o-mini"):
            cfg = AIProviderConfig(
                provider="openai_compat",
                model_id=model_id,
                base_url="https://api.openai.com/v1",
                api_key=SecretStr("sk-test-oai-123456"),
            )
            async with AIClient(
                cfg,
                transport=httpx.MockTransport(handler),
                sleep_fn=_instant_sleep,
            ) as client:
                await client.complete(system_prompt="sys", user_prompt=prompt, stage="translator")

    asyncio.run(run())
    o3_body, gpt5_body, luna_body, gpt4o_body = captured

    # o3-mini & gpt-5-mini: max_completion_tokens (not max_tokens), no temperature, reasoning_effort
    for reasoning_body in (o3_body, gpt5_body):
        assert "max_completion_tokens" in reasoning_body
        assert "max_tokens" not in reasoning_body
        assert "temperature" not in reasoning_body
        assert reasoning_body.get("reasoning_effort") == "low"
        assert "reasoning" not in reasoning_body

    # gpt-6-luna uses Chat Completions reasoning_effort string, not Responses API object
    assert luna_body.get("reasoning_effort") == "none"
    assert "reasoning" not in luna_body

    # Negative: standard non-reasoning gpt-4o-mini keeps max_tokens & temperature
    assert "max_tokens" in gpt4o_body and "max_completion_tokens" not in gpt4o_body
    assert gpt4o_body.get("temperature") == 0.2

    # merge_extra_params allows controlled override of max_completion_tokens/max_tokens/temperature
    core = {"model": "gpt-4o", "messages": [], "max_tokens": 1024, "temperature": 0.2}
    merged = merge_extra_params(
        core,
        {
            "model": "hijack",
            "stream": True,
            "max_completion_tokens": 4096,
            "temperature": 0.7,
        },
        has_json_schema=True,
    )
    assert merged["model"] == "gpt-4o"
    assert "stream" not in merged
    assert merged["max_completion_tokens"] == 4096
    assert "max_tokens" not in merged
    assert merged["temperature"] == 0.7


# C3: Reasoning max_tokens headroom, auto_repair cap, and unclosed/prefilled <think>


def test_b1_c3_reasoning_headroom_auto_repair_and_think_stripping(tmp_path: Path) -> None:
    assert is_thinking_ollama_model("deepseek-r1:8b") is True
    assert is_thinking_ollama_model("qwq:32b") is True
    assert is_thinking_ollama_model("gpt-oss:20b") is True
    assert is_thinking_ollama_model("llama3:8b") is False

    # Strip closed, prefilled, trailing unclosed, and whole-response unclosed <think>
    assert strip_think_blocks("<think>internal</think>Halo!") == "Halo!"
    assert strip_think_blocks('step 1\nstep 2\n</think>\n{"id": 0, "text": "Halo"}') == (
        '{"id": 0, "text": "Halo"}'
    )
    assert strip_think_blocks("Halo!\n<think>dangling thought") == "Halo!"
    assert strip_think_blocks("<think>still thinking without close...") == ""

    # Translator dynamic headroom for reasoning models (deepseek-reasoner, Groq gpt-oss-20b)
    seen_max: list[int | None] = []

    def cap_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_max.append(body.get("max_tokens") or body.get("max_completion_tokens"))
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": "Halo!"}}]},
        )

    prompt = "Translate the following RPG Maker dialogue lines into Indonesian.\n" * 6

    async def run_headroom() -> None:
        for provider, model_id in (
            ("deepseek", "deepseek-reasoner"),
            ("groq", "openai/gpt-oss-20b"),
            ("deepseek", "deepseek-chat"),
        ):
            cfg = AIProviderConfig(
                provider=provider,  # type: ignore[arg-type]
                model_id=model_id,
                api_key=SecretStr("sk-test-headroom-123"),
            )
            async with AIClient(
                cfg,
                transport=httpx.MockTransport(cap_handler),
                sleep_fn=_instant_sleep,
            ) as client:
                await client.complete(system_prompt="sys", user_prompt=prompt, stage="translator")

    asyncio.run(run_headroom())
    assert seen_max[0] is not None and seen_max[0] >= 2048
    assert seen_max[1] is not None and seen_max[1] >= 2048
    assert seen_max[2] is not None and seen_max[2] == 1024

    # auto_repair expands max_tokens for reasoning models while preserving <=512 for non-reasoning
    parsed = _make_parsed(tmp_path, ("ウナの勝利！",))

    def run_repair_for(provider: str, model_id: str) -> int:
        recorded: list[int] = []

        def repair_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            recorded.append(int(body.get("max_tokens") or body.get("max_completion_tokens") or 0))
            return httpx.Response(
                200,
                json={
                    "choices": [{"finish_reason": "stop", "message": {"content": "Una menang!"}}]
                },
            )

        db_path = tmp_path / f"cache_{provider}_{model_id.replace('/', '_')}.sqlite"
        cache = TranslationCache(db_path)
        try:
            cache.create_job(
                job_id="j1",
                project_root=tmp_path,
                mode="hybrid",
                provider=provider,
                model_id=model_id,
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
                "j1",
                [
                    UnitProgressRecord(
                        job_id="j1",
                        unit_id="u0",
                        file_name="Map001.json",
                        status="translated",
                        cache_key=ckey,
                    )
                ],
            )
            cfg = AIProviderConfig(
                provider=provider,  # type: ignore[arg-type]
                model_id=model_id,
                api_key=SecretStr("sk-test-repair-123"),
            )

            async def _exec() -> None:
                async with AIClient(
                    cfg,
                    transport=httpx.MockTransport(repair_handler),
                    sleep_fn=_instant_sleep,
                ) as client:
                    await run_auto_repair_pass(
                        parsed,
                        cache,
                        ai_client=client,
                        job_id="j1",
                        source_lang="ja",
                        config=AutoRepairConfig(enabled=True, budget_ratio=1.0, budget_cap=5),
                    )

            asyncio.run(_exec())
        finally:
            cache.close()
        assert len(recorded) == 1
        return recorded[0]

    assert run_repair_for("deepseek", "deepseek-reasoner") >= 2048
    assert run_repair_for("openai_compat", "gpt-4o-mini") == 512


# C4: Local openai_compat (LM Studio / llama-server / KoboldCpp) uses local profile & $0 cost


def test_b1_c4_local_openai_compat_profile_and_zero_cost() -> None:
    from lokarpg.translators.ai_client import is_local_openai_compat

    assert is_local_openai_compat("openai_compat", "http://localhost:1234/v1") is True
    assert is_local_openai_compat("openai_compat", "http://127.0.0.1:8080/v1") is True
    assert is_local_openai_compat("openai_compat", "http://[::1]:5001/v1") is True
    assert is_local_openai_compat("openai_compat", "http://192.168.1.25:1234/v1") is True
    assert is_local_openai_compat("openai_compat", None) is False
    assert is_local_openai_compat("openai_compat", "https://api.openai.com/v1") is False

    assert (
        is_paid_tier_config("openai_compat", "qwen3", base_url="http://localhost:1234/v1") is False
    )
    assert is_paid_tier_config("openai_compat", "gpt-4o-mini") is True

    local_cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="qwen3-8b",
        base_url="http://localhost:1234/v1",
    )
    assert local_cfg.resolved_concurrency() == 1
    assert local_cfg.resolved_rpm_limit() is None
    assert local_cfg.resolved_timeout() == 120.0
    local_sizing = recommended_batch_sizing(local_cfg)
    assert local_sizing.max_batch_items == 20
    assert local_sizing.max_batch_tokens == 2000

    cloud_cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-4o-mini",
    )
    assert cloud_cfg.resolved_concurrency() == 6
    assert cloud_cfg.resolved_timeout() == 60.0
    assert recommended_batch_sizing(cloud_cfg).max_batch_items == 30

    est = estimate_translation_cost(
        [TranslationItem(unit_id="u1", source_text="Hello world!", bucket="DIALOGUE")],
        provider="openai_compat",
        model_id="qwen3-8b",
        base_url="http://localhost:1234/v1",
    )
    assert est.min_usd == 0.0
    assert est.max_usd == 0.0


# H1: PinnedDNSTransport promotes working IPv4 after IPv6 ::1 refusal


@pytest.mark.anyio
async def test_b1_h1_pinned_dns_promotes_working_ipv4_on_localhost() -> None:
    attempts: list[str] = []
    dns_calls = 0

    class _DualStackTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            host = request.url.host
            attempts.append(host)
            if host == "::1":
                raise httpx.ConnectError("IPv6 refused", request=request)
            return httpx.Response(200, json={"ip": host}, request=request)

        async def aclose(self) -> None:
            return None

    async def _resolver(_host: str, port: int) -> list[tuple[Any, ...]]:
        nonlocal dns_calls
        dns_calls += 1
        return [
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", port, 0, 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port)),
        ]

    tr = PinnedDNSTransport(
        transport_factory=_DualStackTransport,
        resolver=_resolver,
        dns_ttl_seconds=300.0,
    )
    async with httpx.AsyncClient(transport=tr, follow_redirects=False) as client:
        r1 = await client.get("http://localhost:11434/api/tags")
        assert r1.status_code == 200 and r1.json()["ip"] == "127.0.0.1"
        r2 = await client.get("http://localhost:11434/api/tags")
        assert r2.status_code == 200 and r2.json()["ip"] == "127.0.0.1"

    assert dns_calls == 1
    assert attempts == ["::1", "127.0.0.1", "127.0.0.1"]


# H2: Ollama ReadTimeout retries (fail_fast=False) while ConnectTimeout stays fail_fast=True


@pytest.mark.anyio
async def test_b1_h2_ollama_read_timeout_retryable_and_connect_timeout_fail_fast() -> None:
    cfg = AIProviderConfig(provider="ollama", model_id="gemma4:12b")

    # 1. ConnectTimeout -> fail_fast=True, retryable=False, single attempt
    conn_calls = 0

    def connect_timeout_handler(request: httpx.Request) -> httpx.Response:
        nonlocal conn_calls
        conn_calls += 1
        raise httpx.ConnectTimeout("connect timed out", request=request)

    async with AIClient(
        cfg,
        transport=httpx.MockTransport(connect_timeout_handler),
        sleep_fn=_instant_sleep,
        max_retries=2,
    ) as client:
        with pytest.raises(TranslationBackendError) as exc_ct:
            await client.complete(system_prompt="sys", user_prompt="usr", stage="translator")
    assert conn_calls == 1
    assert exc_ct.value.fail_fast is True
    assert exc_ct.value.retryable is False

    # 2. ReadTimeout -> retries and succeeds when second attempt responds
    read_calls = 0

    def flaky_read_handler(request: httpx.Request) -> httpx.Response:
        nonlocal read_calls
        read_calls += 1
        if read_calls == 1:
            raise httpx.ReadTimeout("slow local inference", request=request)
        return httpx.Response(200, json={"message": {"content": "Halo lokal!"}, "done": True})

    async with AIClient(
        cfg,
        transport=httpx.MockTransport(flaky_read_handler),
        sleep_fn=_instant_sleep,
        max_retries=2,
    ) as client:
        res = await client.complete(system_prompt="sys", user_prompt="usr", stage="translator")
    assert read_calls == 2
    assert res.text == "Halo lokal!"

    # 3. Persistent ReadTimeout exhausts retries with retryable=True, fail_fast=False
    always_calls = 0

    def always_read_timeout(request: httpx.Request) -> httpx.Response:
        nonlocal always_calls
        always_calls += 1
        raise httpx.ReadTimeout("still timing out", request=request)

    async with AIClient(
        cfg,
        transport=httpx.MockTransport(always_read_timeout),
        sleep_fn=_instant_sleep,
        max_retries=1,
    ) as client:
        with pytest.raises(TranslationBackendError) as exc_rt:
            await client.complete(system_prompt="sys", user_prompt="usr", stage="translator")
    assert always_calls == 2
    assert exc_rt.value.fail_fast is False
    assert exc_rt.value.retryable is True


# H5: message.content list/array blocks extracted cleanly for OpenAI-compat & Ollama


@pytest.mark.anyio
async def test_b1_h5_message_content_list_blocks_extracted_cleanly() -> None:
    def oai_list_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": [
                                {"type": "thinking", "thinking": "hidden chain"},
                                {"type": "text", "text": "Halo "},
                                {"type": "output_text", "text": "dunia!"},
                            ]
                        },
                    }
                ]
            },
        )

    cfg_oai = AIProviderConfig(
        provider="openai_compat",
        model_id="magistral-small",
        base_url="https://api.example.com/v1",
        api_key=SecretStr("sk-test-list-123"),
    )
    async with AIClient(cfg_oai, transport=httpx.MockTransport(oai_list_handler)) as client:
        res = await client.complete(system_prompt="sys", user_prompt="usr", stage="translator")
    assert res.refused is False
    assert res.text == "Halo dunia!"

    def ollama_list_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "message": {
                    "content": [
                        {"type": "reasoning", "text": "do not emit"},
                        {"type": "text", "text": "Selamat pagi!"},
                    ]
                },
                "done": True,
            },
        )

    cfg_ol = AIProviderConfig(provider="ollama", model_id="gemma4:12b")
    async with AIClient(cfg_ol, transport=httpx.MockTransport(ollama_list_handler)) as client:
        res_ol = await client.complete(system_prompt="sys", user_prompt="usr", stage="translator")
    assert res_ol.refused is False
    assert res_ol.text == "Selamat pagi!"

    def only_thinking_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": [{"type": "thinking", "thinking": "only thought"}]},
                    }
                ]
            },
        )

    async with AIClient(cfg_oai, transport=httpx.MockTransport(only_thinking_handler)) as client:
        res_empty = await client.complete(
            system_prompt="sys", user_prompt="usr", stage="translator"
        )
    assert res_empty.refused is True
    assert res_empty.refusal_reason == "empty_response"
