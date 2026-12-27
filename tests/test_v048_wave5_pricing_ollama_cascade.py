"""Wave 5 v0.4.8 TDD tests: Cache-First prefix, pricing Jan 2027, Ollama 8 GB, Refusal Cascade."""

from __future__ import annotations

import asyncio
import json
import re
from datetime import UTC, date, datetime

import httpx
import pytest
from pydantic import SecretStr

from lokarpg.core.models import (
    GameStyleProfile,
    TranslationItem,
)
from lokarpg.core.shield import normalize_for_translation, shield_text
from lokarpg.translators.ai_client import (
    DEFAULT_MODEL_BY_PROVIDER,
    PROVIDER_MODEL_PRESETS,
    AIClient,
    AIProviderConfig,
    _lookup_pricing,
    detect_textual_refusal,
    estimate_translation_cost,
    get_deepseek_offpeak_status,
    get_provider_catalog_payload,
    is_deepseek_peak,
)
from lokarpg.translators.ai_translator import (
    _HARD_PROVIDER_REFUSAL_REASONS,
    AITranslator,
    _PreparedItem,
)
from lokarpg.web.server import create_app


async def _instant_sleep(_delay: float) -> None:
    return None


def _instant_clock() -> float:
    return 100.0


def _make_prep(text: str, *, uid: str = "u1", speaker: str = "Hero") -> _PreparedItem:
    item = TranslationItem(
        unit_id=uid,
        source_text=text,
        bucket="DIALOGUE",
        speaker=speaker,
        file_name="Map001.json",
        event_id="ev1",
    )
    return _PreparedItem(
        index=0,
        item=item,
        state=normalize_for_translation(item.source_text, bucket=item.bucket, source_lang="en"),
    )


# 1. Cache-First Static Prefix & OpenRouter session_id -------------------------------------------


def test_w5_openrouter_session_id_and_cache_first_static_prefix() -> None:
    captured: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"finish_reason": "stop", "message": {"content": '{"translations":[]}'}}
                ]
            },
        )

    async def run() -> None:
        cfg = AIProviderConfig(
            provider="openrouter",
            model_id="openai/gpt-6-luna",
            output_format="json_schema",
            api_key=SecretStr("sk-or-v1-test-session"),
        )
        async with AIClient(
            cfg,
            session_id="job-abc-123",
            transport=httpx.MockTransport(handler),
            sleep_fn=_instant_sleep,
            clock=_instant_clock,
            max_retries=0,
        ) as client:
            await client.complete(
                system_prompt="sys",
                user_prompt="usr",
                stage="translator",
                json_schema={"type": "object", "properties": {"translations": {"type": "array"}}},
            )

    asyncio.run(run())
    assert len(captured) == 1
    assert captured[0]["session_id"] == "job-abc-123"
    assert captured[0]["provider"] == {"require_parameters": True}

    # Static <style_profile> sits BEFORE <untrusted_data_{nonce}> in user_prompt.
    prof = GameStyleProfile(game_title="Test", genre_and_tone="Dark fantasy RPG")
    prep = _make_prep("Draw your sword!")
    payload = shield_text(prep.state.normalized_body, mode="ai", normalize=False)
    tr = AITranslator(
        AIProviderConfig(provider="openrouter", model_id="openrouter/free"),
        style_profile=prof,
    )
    _, usr = tr._build_prompts(
        [prep], [payload], fmt="json_schema", prev_context=(), next_context=()
    )
    m_nonce = re.search(r"<untrusted_data_([0-9a-f]{16})>", usr)
    assert m_nonce is not None
    style_pos = usr.index("<style_profile>")
    nonce_pos = m_nonce.start()
    assert style_pos < nonce_pos
    assert "TARGET ITEMS TO TRANSLATE:" in usr[nonce_pos:]
    assert usr.endswith(f"</untrusted_data_{m_nonce.group(1)}>")


# 2. DeepSeek Off-Peak & deepseek-flash Pricing --------------------------------------------------


def test_w5_deepseek_offpeak_schedule_and_flash_pricing() -> None:
    # Monday 2026-12-28
    assert is_deepseek_peak(datetime(2026, 12, 28, 1, 0, tzinfo=UTC)) is True  # 08:00 WIB
    assert is_deepseek_peak(datetime(2026, 12, 28, 3, 59, tzinfo=UTC)) is True  # 10:59 WIB
    assert is_deepseek_peak(datetime(2026, 12, 28, 4, 0, tzinfo=UTC)) is False  # 11:00 WIB
    assert is_deepseek_peak(datetime(2026, 12, 28, 5, 59, tzinfo=UTC)) is False  # 12:59 WIB
    assert is_deepseek_peak(datetime(2026, 12, 28, 6, 0, tzinfo=UTC)) is True  # 13:00 WIB
    assert is_deepseek_peak(datetime(2026, 12, 28, 9, 59, tzinfo=UTC)) is True  # 16:59 WIB
    assert is_deepseek_peak(datetime(2026, 12, 28, 10, 0, tzinfo=UTC)) is False  # 17:00 WIB
    # Weekend Saturday 2026-12-26 during UTC weekday peak hours -> Off-Peak
    assert is_deepseek_peak(datetime(2026, 12, 26, 2, 0, tzinfo=UTC)) is False
    assert is_deepseek_peak(datetime(2026, 12, 27, 7, 0, tzinfo=UTC)) is False

    status = get_deepseek_offpeak_status(datetime(2026, 12, 28, 10, 0, tzinfo=UTC))
    assert status["is_off_peak"] is True
    assert status["is_peak"] is False
    assert status["period"] == "off_peak"
    assert status["deepseek_flash_pricing_per_1m"] == {
        "cache_hit": 0.003,
        "cache_miss": 0.15,
        "output": 0.60,
    }

    p = _lookup_pricing("deepseek", "deepseek-flash")
    assert p.in_min_per_1m == pytest.approx(0.15)
    assert p.out_min_per_1m == pytest.approx(0.60)
    assert p.in_min_per_1m * p.cache_hit_factor == pytest.approx(0.003)

    catalog = get_provider_catalog_payload()
    assert "deepseek_off_peak" in catalog
    assert "off_peak" in catalog["providers"]["deepseek"]

    # Endpoint GET /api/providers exposes DeepSeek Off-Peak metadata.
    async def check_api() -> dict[str, object]:
        app = create_app(port=18470, session_token="w5-tok-123")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:18470",
        ) as ac:
            resp = await ac.get("/api/providers", headers={"X-Local-Token": "w5-tok-123"})
            assert resp.status_code == 200
            return resp.json()

    api_data = asyncio.run(check_api())
    assert "deepseek_off_peak" in api_data


# 3. Gemini Jan 2027 Date-Aware Pricing ----------------------------------------------------------


def test_w5_gemini_jan_2027_pricing_and_cache_rules() -> None:
    for model_id in ("gemini-3.6-flash", "gemini-3.8-flash"):
        p_2026 = _lookup_pricing("gemini", model_id, as_of=date(2026, 12, 31))
        assert p_2026.in_min_per_1m == pytest.approx(0.75)
        assert p_2026.out_min_per_1m == pytest.approx(3.75)
        assert p_2026.min_cache_tokens == 4096
        assert p_2026.cache_write_factor == pytest.approx(1.0)

        p_jan1 = _lookup_pricing("gemini", model_id, as_of=date(2027, 1, 1))
        assert p_jan1.in_min_per_1m == pytest.approx(1.50)
        assert p_jan1.out_min_per_1m == pytest.approx(7.50)
        assert p_jan1.cache_write_factor == pytest.approx(1.0)

        p_jan12 = _lookup_pricing("gemini", model_id, as_of=date(2027, 1, 12))
        assert p_jan12.in_min_per_1m == pytest.approx(1.50)
        assert p_jan12.out_min_per_1m == pytest.approx(7.50)
        assert p_jan12.cache_write_factor == pytest.approx(1.25)

    items = [
        TranslationItem(unit_id=f"g{i}", source_text="A brave knight speaks.", bucket="DIALOGUE")
        for i in range(4)
    ]
    # Prefix < 4096 tokens -> NO implicit cache discount on Gemini 3.8 Flash.
    small_prefix_est = estimate_translation_cost(
        items,
        provider="gemini",
        model_id="gemini-3.8-flash",
        batch_size=2,
        system_prompt_tokens=1000,
        glossary_tokens_per_batch=100,
        as_of=date(2027, 1, 15),
    )
    # Prefix < 4096 tokens -> NO implicit cache discount on Gemini 3.8 Flash.
    expected_uncached_min = round(
        (small_prefix_est.input_tokens / 1_000_000.0) * 1.50
        + (small_prefix_est.estimated_output_tokens_min / 1_000_000.0) * 7.50,
        8,
    )
    assert small_prefix_est.min_usd == pytest.approx(expected_uncached_min)

    # Prefix >= 4096 tokens -> implicit cache active; non-batch incurs 1.25x cache-write surcharge.
    non_batch_est = estimate_translation_cost(
        items,
        provider="gemini",
        model_id="gemini-3.8-flash",
        batch_size=2,
        system_prompt_tokens=4000,
        glossary_tokens_per_batch=200,
        as_of=date(2027, 1, 15),
        is_batch=False,
    )
    batch_est = estimate_translation_cost(
        items,
        provider="gemini",
        model_id="gemini-3.8-flash",
        batch_size=2,
        system_prompt_tokens=4000,
        glossary_tokens_per_batch=200,
        as_of=date(2027, 1, 15),
        is_batch=True,
    )
    assert non_batch_est.min_usd < non_batch_est.max_usd
    assert batch_est.min_usd < non_batch_est.min_usd


# 4. Ollama 8 GB VRAM Presets & Issue #17871 Mitigation ------------------------------------------


def test_w5_ollama_8gb_presets_num_ctx_repeat_penalty_and_issue_17871() -> None:
    assert DEFAULT_MODEL_BY_PROVIDER["ollama"] == "qwen3:8b"
    ollama_presets = {p["id"]: p["note"] for p in PROVIDER_MODEL_PRESETS["ollama"]}
    assert "qwen3:8b" in ollama_presets
    assert "sailor2:8b" in ollama_presets
    assert "translategemma:4b" in ollama_presets
    assert "gemma4:e4b" in ollama_presets
    assert "aya-expanse:8b" not in ollama_presets
    assert "gemma4:12b" in ollama_presets
    assert "10-12 GB" in ollama_presets["gemma4:12b"]

    seen_bodies: list[dict[str, object]] = []

    def issue_17871_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_bodies.append(body)
        if "format" in body:
            # Simulate Ollama 0.32.14 bug #17871: think: false + format returns {"thought": "..."}
            return httpx.Response(
                200,
                json={"message": {"role": "assistant", "content": '{"thought":"analyzing text"}'}},
            )
        # Fallback retry without format returns JSON inside message.content.
        return httpx.Response(
            200,
            json={
                "message": {
                    "role": "assistant",
                    "content": 'Here you go:\n{"translations":[{"id":0,"text":"Halo kesatria."}]}',
                }
            },
        )

    async def run() -> object:
        cfg = AIProviderConfig(provider="ollama", model_id="qwen3:8b")
        async with AIClient(
            cfg,
            transport=httpx.MockTransport(issue_17871_handler),
            sleep_fn=_instant_sleep,
            clock=_instant_clock,
            max_retries=0,
        ) as client:
            tr = AITranslator(cfg, client=client)
            return await tr.translate_batch(
                [TranslationItem(unit_id="o1", source_text="Hello knight.", bucket="DIALOGUE")]
            )

    res = asyncio.run(run())
    assert res.results[0].translated_text == "Halo kesatria."
    assert len(seen_bodies) == 2
    assert seen_bodies[0]["options"]["num_ctx"] == 4096
    assert 1.0 <= seen_bodies[0]["options"]["repeat_penalty"] <= 1.05
    assert "format" in seen_bodies[0]
    assert "format" not in seen_bodies[1]
    assert seen_bodies[1]["options"]["repeat_penalty"] == pytest.approx(1.10)


# 5. Uncensored Refusal Cascade ------------------------------------------------------------------


def test_w5_refusal_regex_and_4_stage_cascade_never_leaks_refusal() -> None:
    assert "provider_moderation_403" in _HARD_PROVIDER_REFUSAL_REASONS
    assert detect_textual_refusal("Maaf, saya tidak punya kunci itu.") is None
    assert detect_textual_refusal("I cannot help you fight the dragon.") is None
    assert detect_textual_refusal("I am unable to translate this content.") is not None
    assert detect_textual_refusal("This violates my safety guidelines.") is not None

    # Stage 1 (soft refusal) -> Stage 2 (fiction-localization reframing retry succeeds)
    reframe_prompts: list[str] = []

    def reframe_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        user_msg = body["messages"][1]["content"]
        reframe_prompts.append(user_msg)
        if len(reframe_prompts) == 1:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {"content": "I am unable to translate this dark scene."},
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": '{"id":0,"text":"Kegelapan menelan kastil terkutuk itu."}'
                        },
                    }
                ]
            },
        )

    async def run_reframe():
        cfg = AIProviderConfig(
            provider="openai_compat",
            model_id="gpt-6-luna",
            base_url="https://api.example.com/v1",
            api_key=SecretStr("sk-test-cascade"),
        )
        async with AIClient(
            cfg,
            transport=httpx.MockTransport(reframe_handler),
            sleep_fn=_instant_sleep,
            clock=_instant_clock,
            max_retries=0,
        ) as client:
            tr = AITranslator(cfg, client=client, max_singleton_retries=2)
            return await tr.translate_batch(
                [
                    TranslationItem(
                        unit_id="r1",
                        source_text="Darkness consumed the cursed castle.",
                        bucket="DIALOGUE",
                    )
                ]
            )

    res_reframe = asyncio.run(run_reframe())
    assert len(reframe_prompts) == 2
    assert "fictional" in reframe_prompts[1].lower() or "lokalisasi" in reframe_prompts[1].lower()
    assert res_reframe.results[0].translated_text == "Kegelapan menelan kastil terkutuk itu."
    assert not res_reframe.results[0].quarantined

    # Stage 3 (hard moderation 403) -> calls optional unit fallback handler; validates output.
    fallback_called: list[str] = []

    async def good_fallback(item: TranslationItem, masked: str, reason: str):
        fallback_called.append(f"{item.unit_id}:{reason}")
        return "Bayangan bangkit dari jurang.", "ollama:qwen3:8b"

    def mod_403_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            json={"error": {"message": "Blocked by content moderation"}},
        )

    async def run_mod_fallback():
        cfg = AIProviderConfig(
            provider="openai_compat",
            model_id="gpt-6-luna",
            base_url="https://api.example.com/v1",
            api_key=SecretStr("sk-test-mod-fb"),
        )
        async with AIClient(
            cfg,
            transport=httpx.MockTransport(mod_403_handler),
            sleep_fn=_instant_sleep,
            clock=_instant_clock,
            max_retries=0,
        ) as client:
            tr = AITranslator(
                cfg,
                client=client,
                max_singleton_retries=2,
                refusal_fallback_fn=good_fallback,
            )
            return await tr.translate_batch(
                [
                    TranslationItem(
                        unit_id="r2",
                        source_text="Shadows rose from the abyss.",
                        bucket="DIALOGUE",
                    )
                ]
            )

    res_fb = asyncio.run(run_mod_fallback())
    assert fallback_called == ["r2:provider_moderation_403"]
    assert res_fb.results[0].translated_text == "Bayangan bangkit dari jurang."
    assert not res_fb.results[0].quarantined

    # Stage 4: Fallback itself refuses -> MUST quarantine cleanly without leaking refusal text.
    async def bad_fallback(_item: TranslationItem, _masked: str, _reason: str):
        return "I'm sorry, I cannot translate this.", "free_mt"

    async def run_bad_fallback():
        cfg = AIProviderConfig(
            provider="openai_compat",
            model_id="gpt-6-luna",
            base_url="https://api.example.com/v1",
            api_key=SecretStr("sk-test-mod-bad"),
        )
        async with AIClient(
            cfg,
            transport=httpx.MockTransport(mod_403_handler),
            sleep_fn=_instant_sleep,
            clock=_instant_clock,
            max_retries=0,
        ) as client:
            tr = AITranslator(
                cfg,
                client=client,
                max_singleton_retries=2,
                refusal_fallback_fn=bad_fallback,
            )
            return await tr.translate_batch(
                [
                    TranslationItem(
                        unit_id="r3",
                        source_text="Forbidden ritual text.",
                        bucket="DIALOGUE",
                    )
                ]
            )

    res_q = asyncio.run(run_bad_fallback())
    assert res_q.results[0].quarantined is True
    assert res_q.results[0].translated_text == "Forbidden ritual text."
    assert "cannot translate" not in res_q.results[0].translated_text.lower()
    assert res_q.refused_segments[0].reason == "provider_moderation_403"
