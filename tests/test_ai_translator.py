from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from lokarpg.core.cache import (
    TranslationCache,
    assert_no_secrets,
    build_cache_key,
    hash_source_text,
)
from lokarpg.core.models import (
    BatchTranslationResult,
    CacheEntry,
    CacheSecurityError,
    DatabaseTerms,
    DirectedPronounRule,
    GameStyleProfile,
    GlossaryTerm,
    ParsedProject,
    PronounRule,
    TextUnit,
    TranslationItem,
)
from lokarpg.engines.rm_json.inspector import inspect_project
from lokarpg.engines.rm_json.parser import extract_project
from lokarpg.translators.ai_client import (
    AIClient,
    AIProviderConfig,
    UnsupportedModelStageError,
    detect_textual_refusal,
    estimate_translation_cost,
)
from lokarpg.translators.ai_translator import (
    AITranslator,
    filter_batch_glossary,
    translation_items_from_parsed,
)
from lokarpg.translators.base import CircuitBreaker, TranslationBackendError
from lokarpg.translators.profiler import GameStyleProfiler, build_profiler_sample

FIXTURE_ROOT = Path(__file__).resolve().parent / "fixtures" / "sample_mv_game"


def _instant_clock_and_sleep() -> tuple[list[float], object, object]:
    now = [100.0]
    sleeps: list[float] = []

    def clock() -> float:
        return now[0]

    async def sleep_fn(delay: float) -> None:
        sleeps.append(delay)
        now[0] += delay

    return sleeps, clock, sleep_fn


def _make_sample_profile() -> GameStyleProfile:
    return GameStyleProfile(
        game_title="Silverbrook Chronicles",
        genre_and_tone="Classic fantasy JRPG with brisk heroic dialogue",
        pronoun_matrix={
            "Aldric": PronounRule(
                self_pronoun="aku",
                other_pronoun="kamu",
                tone="earnest casual",
                addressee_overrides={
                    "King": DirectedPronounRule(
                        self_pronoun="hamba",
                        other_pronoun="Paduka",
                        tone="royal deference",
                    )
                },
            ),
            "Shopkeeper": PronounRule(
                self_pronoun="saya",
                other_pronoun="Anda",
                tone="polite merchant",
            ),
        },
        glossary={
            "Ash": GlossaryTerm(
                target="Ash",
                mode="keep",
                confidence="high",
                category="Actor",
            ),
            "Mana Crystal": GlossaryTerm(
                target="Kristal Mana",
                mode="translate",
                confidence="high",
                category="Custom",
            ),
            "Silverbrook Village": GlossaryTerm(
                target="Silverbrook Village",
                mode="keep",
                confidence="high",
                category="MapInfos",
            ),
        },
    )


def test_cost_estimator_rates_expansion_and_prefix_cache_discount() -> None:
    single_item = [TranslationItem(unit_id="u1", source_text="Hello hero!" * 10, bucket="DIALOGUE")]
    gemini_est = estimate_translation_cost(
        single_item,
        provider="gemini",
        model_id="gemini-2.5-flash-lite",
    )
    assert gemini_est.pricing_table_date == "2026-12"
    assert gemini_est.input_tokens > 0
    assert gemini_est.estimated_output_tokens_min < gemini_est.estimated_output_tokens_max
    assert 0.0 < gemini_est.min_usd <= gemini_est.max_usd

    deepseek_est = estimate_translation_cost(
        single_item,
        provider="deepseek",
        model_id="deepseek-flash",
    )
    # Off-peak + cached min_usd must stay clearly below peak uncached max_usd.
    assert 0.0 < deepseek_est.min_usd < deepseek_est.max_usd

    groq_est = estimate_translation_cost(
        single_item,
        provider="groq",
        model_id="openai/gpt-oss-20b",
    )
    assert 0.0 < groq_est.min_usd <= groq_est.max_usd

    ollama_est = estimate_translation_cost(
        single_item,
        provider="ollama",
        model_id="qwen3:8b",
    )
    assert ollama_est.min_usd == 0.0
    assert ollama_est.max_usd == 0.0

    # Prefix caching lowers per-batch input USD when there are >= 2 batches vs 1 batch.
    one_batch = [
        TranslationItem(unit_id=f"b1_{i}", source_text="A brave knight speaks.", bucket="DIALOGUE")
        for i in range(10)
    ]
    two_batches = [
        TranslationItem(unit_id=f"b2_{i}", source_text="A brave knight speaks.", bucket="DIALOGUE")
        for i in range(20)
    ]
    est_1 = estimate_translation_cost(
        one_batch,
        provider="gemini",
        model_id="gemini-2.5-flash-lite",
        batch_size=10,
        system_prompt_tokens=1000,
    )
    est_2 = estimate_translation_cost(
        two_batches,
        provider="gemini",
        model_id="gemini-2.5-flash-lite",
        batch_size=10,
        system_prompt_tokens=1000,
    )
    assert est_2.min_usd < est_1.min_usd * 2.0


def test_secret_str_never_leaks_into_config_cache_or_http_errors() -> None:
    secret_val = "sk-very-secret-test-key-987654321"
    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-4o-mini",
        api_key=SecretStr(secret_val),
        base_url="https://api.example.invalid/v1",
    )
    assert secret_val not in repr(cfg)
    assert secret_val not in str(cfg)

    safe_cfg = cfg.to_safe_config()
    assert "api_key" not in safe_cfg
    assert_no_secrets(safe_cfg)

    def failing_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"Connection failed with key {secret_val}", request=request)

    async def run() -> None:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with AIClient(
            cfg,
            transport=httpx.MockTransport(failing_handler),
            sleep_fn=sleep_fn,
            clock=clock,
        ) as client:
            await client.complete(
                system_prompt="sys",
                user_prompt="usr",
                stage="translator",
            )

    with pytest.raises(Exception) as exc_info:
        asyncio.run(run())
    assert secret_val not in str(exc_info.value)


def test_gemini_uses_header_auth_and_uppercase_response_schema() -> None:
    seen_requests: list[tuple[str, dict[str, str], dict[str, Any]]] = []
    secret_val = "AIzaTestKeyNeverPutInUrl123456"

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_requests.append((str(request.url), dict(request.headers), body))
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {"thought": True, "text": "Internal reasoning"},
                                {
                                    "text": json.dumps(
                                        {"translations": [{"id": 0, "text": "Halo kesatria."}]}
                                    )
                                },
                            ],
                            "role": "model",
                        },
                        "finishReason": "STOP",
                    }
                ]
            },
        )

    cfg = AIProviderConfig(
        provider="gemini",
        model_id="gemini-2.5-flash-lite",
        api_key=SecretStr(secret_val),
    )
    items = [TranslationItem(unit_id="g1", source_text="Hello knight.", bucket="DIALOGUE")]

    async def run() -> BatchTranslationResult:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with AITranslator(
            cfg,
            style_profile=_make_sample_profile(),
            transport=httpx.MockTransport(handler),
            sleep_fn=sleep_fn,
            clock=clock,
        ) as translator:
            return await translator.translate_batch(items)

    res = asyncio.run(run())
    assert len(seen_requests) == 1
    req_url, req_headers, req_body = seen_requests[0]
    assert secret_val not in req_url
    assert req_headers.get("x-goog-api-key") == secret_val
    gen_cfg = req_body["generationConfig"]
    assert gen_cfg["responseMimeType"] == "application/json"
    assert gen_cfg["responseSchema"]["type"] == "OBJECT"
    assert "additionalProperties" not in json.dumps(gen_cfg["responseSchema"])
    assert res.results[0].translated_text == "Halo kesatria."
    assert res.results[0].origin == "ai_cerdas"


def test_openrouter_strict_schema_includes_require_parameters() -> None:
    captured_bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_bodies.append(body)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": json.dumps(
                                {"translations": [{"id": 0, "text": "Masuk ke menara."}]}
                            )
                        },
                    }
                ]
            },
        )

    cfg = AIProviderConfig(
        provider="openrouter",
        model_id="google/gemini-2.5-flash-lite",
        api_key=SecretStr("sk-or-test-1234567890"),
        output_format="json_schema",
    )
    items = [TranslationItem(unit_id="or1", source_text="Enter the tower.", bucket="DIALOGUE")]

    async def run() -> BatchTranslationResult:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with AITranslator(
            cfg,
            style_profile=_make_sample_profile(),
            transport=httpx.MockTransport(handler),
            sleep_fn=sleep_fn,
            clock=clock,
        ) as translator:
            return await translator.translate_batch(items)

    res = asyncio.run(run())
    assert captured_bodies[0]["provider"] == {"require_parameters": True}
    assert captured_bodies[0]["response_format"]["type"] == "json_schema"
    assert res.results[0].translated_text == "Masuk ke menara."


def test_ollama_num_ctx_think_stripping_concurrency_and_translategemma_guards() -> None:
    calls: list[dict[str, Any]] = []

    def qwen_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        calls.append(body)
        if body["options"]["num_ctx"] == 16384:
            payload = {
                "genre_and_tone": "Heroic fantasy RPG",
                "pronoun_matrix": {
                    "Aldric": {
                        "self_pronoun": "aku",
                        "other_pronoun": "kamu",
                        "tone": "casual",
                        "addressee_overrides": {},
                    }
                },
                "glossary": {},
            }
            content = f"<think>Let me analyze this carefully.</think>{json.dumps(payload)}"
        else:
            payload = {"translations": [{"id": 0, "text": "Selamat datang, kesatria."}]}
            content = f"<think>Internal chain of thought</think>\n{json.dumps(payload)}"
        return httpx.Response(200, json={"message": {"role": "assistant", "content": content}})

    qwen_cfg = AIProviderConfig(provider="ollama", model_id="qwen3:8b")
    assert qwen_cfg.resolved_concurrency() == 1

    profile = inspect_project(FIXTURE_ROOT)
    parsed = extract_project(profile)

    async def run_qwen() -> tuple[GameStyleProfile, BatchTranslationResult]:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        profiler = GameStyleProfiler(
            qwen_cfg,
            transport=httpx.MockTransport(qwen_handler),
            sleep_fn=sleep_fn,
            clock=clock,
        )
        style = await profiler.profile_project(parsed)
        async with AITranslator(
            qwen_cfg,
            style_profile=style,
            transport=httpx.MockTransport(qwen_handler),
            sleep_fn=sleep_fn,
            clock=clock,
        ) as translator:
            batch_res = await translator.translate_batch(
                [TranslationItem(unit_id="o1", source_text="Welcome, knight.", bucket="DIALOGUE")]
            )
        return style, batch_res

    style_out, trans_out = asyncio.run(run_qwen())
    assert calls[0]["options"]["num_ctx"] == 16384
    assert calls[0]["think"] is False
    assert calls[0]["keep_alive"] == "10m"
    assert calls[0]["stream"] is False
    assert calls[1]["options"]["num_ctx"] == 8192
    assert calls[1]["think"] is False
    assert "<think>" not in style_out.genre_and_tone
    assert trans_out.results[0].translated_text == "Selamat datang, kesatria."

    # translategemma must be rejected in Stage 1 Auto-Profiler with 0 HTTP calls.
    tg_calls = 0

    def tg_handler(request: httpx.Request) -> httpx.Response:
        nonlocal tg_calls
        tg_calls += 1
        return httpx.Response(
            200,
            json={"message": {"role": "assistant", "content": "Ramuan Merah siap dipakai."}},
        )

    tg_cfg = AIProviderConfig(provider="ollama", model_id="translategemma:4b")
    profiler_tg = GameStyleProfiler(
        tg_cfg,
        transport=httpx.MockTransport(tg_handler),
    )
    with pytest.raises(UnsupportedModelStageError):
        asyncio.run(profiler_tg.profile_project(parsed))
    assert tg_calls == 0

    # In Stage 2, translategemma uses plain-text adapter (no format/json_schema).
    tg_requests: list[dict[str, Any]] = []

    def tg_stage2_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        tg_requests.append(body)
        return httpx.Response(
            200,
            json={"message": {"role": "assistant", "content": "Gunakan <T0> sekarang."}},
        )

    async def run_tg_stage2() -> BatchTranslationResult:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with AITranslator(
            tg_cfg,
            style_profile=_make_sample_profile(),
            transport=httpx.MockTransport(tg_stage2_handler),
            sleep_fn=sleep_fn,
            clock=clock,
        ) as translator:
            return await translator.translate_batch(
                [
                    TranslationItem(
                        unit_id="tg1",
                        source_text="Use Red Potion now.",
                        bucket="DIALOGUE",
                        protected_terms=("Red Potion",),
                    )
                ]
            )

    tg_res = asyncio.run(run_tg_stage2())
    assert "format" not in tg_requests[0]
    assert tg_res.results[0].translated_text == "Gunakan Red Potion sekarang."


def test_profiler_stratified_sampling_db_defaults_and_yaml_hash_roundtrip() -> None:
    units: list[TextUnit] = []
    for map_idx in range(1, 10):
        fname = f"Map{map_idx:03d}.json"
        for i in range(6):
            units.append(
                TextUnit(
                    unit_id=f"Map{map_idx:03d}:ev1:p0:cmd{i}:101:p0",
                    file_name=fname,
                    bucket="DIALOGUE",
                    source_text=f"Map {map_idx} dialogue line {i} by speaker.",
                    speaker=f"Speaker{map_idx}_{i % 2}",
                    location=f"Map{map_idx:03d}:ev1:p0.list[{i}]",
                )
            )
    for i in range(6):
        units.append(
            TextUnit(
                unit_id=f"CommonEvents:ce{i}:cmd0:101:p0",
                file_name="CommonEvents.json",
                bucket="DIALOGUE",
                source_text=f"Common event tutorial line {i}.",
                speaker="Guide",
                location=f"CommonEvents:ce{i}.list[0]",
            )
        )

    profile = inspect_project(FIXTURE_ROOT)
    db = DatabaseTerms(
        actor_names_by_id={1: "Aldric"},
        terms_by_table={
            "Actors": ("Aldric",),
            "Items": ("Elixir",),
            "Skills": ("Fireball",),
            "MapInfos": ("Silverbrook Village",),
        },
        protected_terms=frozenset({"Aldric", "Elixir", "Fireball", "Silverbrook Village"}),
        loaded_tables=("Actors", "Items", "Skills", "MapInfos"),
    )
    synth_parsed = ParsedProject(
        profile=profile.model_copy(update={"database": db}),
        logic_scan=extract_project(profile).logic_scan,
        units=tuple(units),
    )

    sample = build_profiler_sample(synth_parsed, max_samples=24)
    sample_files = {u.file_name for u in sample}
    assert len(sample) == 24
    assert "Map001.json" in sample_files
    assert any(f in sample_files for f in ("Map004.json", "Map005.json", "Map006.json"))
    assert any(f in sample_files for f in ("Map007.json", "Map008.json", "Map009.json"))
    assert "CommonEvents.json" in sample_files

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": json.dumps(
                                {
                                    "genre_and_tone": "Lighthearted fantasy JRPG",
                                    "pronoun_matrix": {
                                        "Aldric": {
                                            "self_pronoun": "aku",
                                            "other_pronoun": "kamu",
                                            "tone": "friendly",
                                            "addressee_overrides": {},
                                        }
                                    },
                                    "glossary": {
                                        "Mana Stone": {
                                            "target": "Batu Mana",
                                            "mode": "translate",
                                            "confidence": "low",
                                            "category": "Custom",
                                        }
                                    },
                                }
                            )
                        },
                    }
                ]
            },
        )

    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-4o-mini",
        api_key=SecretStr("sk-test-profiler-key-123456"),
        base_url="https://api.example.invalid/v1",
    )

    async def run() -> GameStyleProfile:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        profiler = GameStyleProfiler(
            cfg,
            transport=httpx.MockTransport(handler),
            sleep_fn=sleep_fn,
            clock=clock,
        )
        return await profiler.profile_project(synth_parsed, max_samples=24)

    built = asyncio.run(run())
    # Omitted DB terms (Items/Skills/MapInfos) must default into glossary with mode='keep'.
    assert built.glossary["Elixir"].mode == "keep"
    assert built.glossary["Fireball"].mode == "keep"
    assert built.glossary["Silverbrook Village"].mode == "keep"
    assert built.glossary["Mana Stone"].confidence == "low"

    yaml_text = built.to_yaml()
    reloaded = GameStyleProfile.from_yaml(yaml_text)
    assert reloaded == built
    assert reloaded.profile_hash() == built.profile_hash()

    edited = reloaded.model_copy(
        update={
            "glossary": {
                **reloaded.glossary,
                "Mana Stone": GlossaryTerm(
                    target="Kristal Mana",
                    mode="translate",
                    confidence="high",
                ),
            }
        }
    )
    assert edited.glossary_hash() != built.glossary_hash()
    assert edited.profile_hash() != built.profile_hash()


def test_dynamic_glossary_word_boundary_prevents_ash_matching_crash() -> None:
    profile = _make_sample_profile()
    matched_crash = filter_batch_glossary(
        profile.glossary,
        ["Did you hear that loud crash in the hallway?"],
    )
    assert "Ash" not in matched_crash
    assert "Mana Crystal" not in matched_crash

    matched_ash = filter_batch_glossary(
        profile.glossary,
        ["Wait for ash near Ash's Mana Crystal!"],
    )
    assert set(matched_ash.keys()) == {"Ash", "Mana Crystal"}


def test_sliding_window_resets_on_file_or_event_change_and_preserves_register() -> None:
    prompts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        user_msg = body["messages"][1]["content"]
        prompts.append(user_msg)
        # Return JSONL line(s) for each requested ID in the prompt.
        lines: list[str] = []
        for idx in range(20):
            marker = f'"id": {idx}'
            if marker in user_msg:
                if "ev2 line" in user_msg and idx == 0:
                    lines.append(json.dumps({"id": idx, "text": "Saya tidak punya kunci itu."}))
                elif "royal line" in user_msg and idx == 0:
                    lines.append(json.dumps({"id": idx, "text": "Hamba siap melayani Paduka."}))
                else:
                    lines.append(json.dumps({"id": idx, "text": f"Terjemahan baris {idx}."}))
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": "\n".join(lines)}}]},
        )

    items = [
        TranslationItem(
            unit_id="u1",
            file_name="Map001.json",
            event_id="ev1",
            speaker="Aldric",
            source_text="ev1 secret clue line 1.",
            bucket="DIALOGUE",
        ),
        TranslationItem(
            unit_id="u2",
            file_name="Map001.json",
            event_id="ev1",
            speaker="Aldric",
            source_text="ev1 line 2.",
            bucket="DIALOGUE",
        ),
        TranslationItem(
            unit_id="u3",
            file_name="Map001.json",
            event_id="ev1",
            speaker="Aldric",
            source_text="ev1 line 3.",
            bucket="DIALOGUE",
        ),
        TranslationItem(
            unit_id="u4",
            file_name="Map001.json",
            event_id="ev1",
            speaker="Aldric",
            source_text="ev1 line 4.",
            bucket="DIALOGUE",
        ),
        TranslationItem(
            unit_id="u5",
            file_name="Map001.json",
            event_id="ev2",
            speaker="Shopkeeper",
            source_text="ev2 line sorry no key.",
            bucket="DIALOGUE",
        ),
        TranslationItem(
            unit_id="u6",
            file_name="Map002.json",
            event_id="ev1",
            speaker="Aldric",
            addressee="King",
            source_text="royal line in throne room.",
            bucket="DIALOGUE",
        ),
    ]

    cfg = AIProviderConfig(
        provider="deepseek",
        model_id="deepseek-flash",
        api_key=SecretStr("sk-ds-test-key-1234567890"),
    )

    async def run() -> BatchTranslationResult:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with AITranslator(
            cfg,
            style_profile=_make_sample_profile(),
            transport=httpx.MockTransport(handler),
            sleep_fn=sleep_fn,
            clock=clock,
            max_batch_items=2,
        ) as translator:
            return await translator.translate_batch(items)

    res = asyncio.run(run())
    # Map001 ev1 split into batch 1 (u1,u2) + batch 2 (u3,u4), then ev2 (u5), then Map002 ev1 (u6).
    assert len(prompts) == 4
    # Within same scene ev1: batch 1 sees <next_context> u3..u4; batch 2 sees <prev_context> u1..u2.
    assert "ev1 line 3." in prompts[0]
    assert "ev1 secret clue line 1." in prompts[1]
    # Crossing event_id -> ev2 MUST NOT include ev1 lines in <prev_context>.
    assert "ev1" not in prompts[2]
    # Crossing file_name Map002 -> MUST NOT include Map001 ev2 in <prev_context>.
    assert "ev2" not in prompts[3]
    # Directed override Aldric -> King should appear in prompt for u6.
    assert "Paduka" in prompts[3]

    by_id = {r.unit_id: r for r in res.results}
    # Stage 2 must NOT run Mode 1 PostEditor that would clobber Saya->Aku or Hamba->Aku.
    assert by_id["u5"].translated_text == "Saya tidak punya kunci itu."
    assert by_id["u6"].translated_text == "Hamba siap melayani Paduka."


def test_jsonl_multiline_br_partial_commit_and_binary_split_retry(tmp_path: Path) -> None:
    db_path = tmp_path / "partial_cache.db"
    request_batches: list[list[str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        user_msg = body["messages"][1]["content"]
        # Extract source hints to track batch composition cleanly.
        batch_tags = [
            tag for tag in ("Item zero", "Item one", "Item two", "Item three") if tag in user_msg
        ]
        request_batches.append(batch_tags)

        if len(batch_tags) == 4:
            # Item 2 is intentionally omitted / corrupted in initial batch, 0/1/3 are valid.
            content = "\n".join(
                [
                    json.dumps({"id": 0, "text": "Baris nol<BR>lanjutan."}),
                    json.dumps({"id": 1, "text": "Pakai <N1> sekarang."}),
                    "CORRUPT_JSON_LINE_FOR_ID_2",
                    json.dumps({"id": 3, "text": "Berhasil sampai ujung."}),
                ]
            )
        elif batch_tags == ["Item two"]:
            content = json.dumps({"id": 0, "text": "Item dua pulih."})
        else:
            content = "\n".join(
                json.dumps({"id": idx, "text": f"Pulih {tag}."})
                for idx, tag in enumerate(batch_tags)
            )
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": content}}]},
        )

    items = [
        TranslationItem(unit_id="p0", source_text="Item zero\ncontinued.", bucket="BATTLE_LOG"),
        TranslationItem(unit_id="p1", source_text=r"Item one \N[1] now.", bucket="DIALOGUE"),
        TranslationItem(unit_id="p2", source_text="Item two broken once.", bucket="DIALOGUE"),
        TranslationItem(unit_id="p3", source_text="Item three clear.", bucket="DIALOGUE"),
    ]

    cfg = AIProviderConfig(
        provider="deepseek",
        model_id="deepseek-flash",
        api_key=SecretStr("sk-ds-partial-1234567890"),
    )
    style = _make_sample_profile()

    async def run() -> BatchTranslationResult:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        with TranslationCache(db_path) as cache:
            async with AITranslator(
                cfg,
                style_profile=style,
                cache=cache,
                transport=httpx.MockTransport(handler),
                sleep_fn=sleep_fn,
                clock=clock,
                max_batch_items=4,
            ) as translator:
                return await translator.translate_batch(items)

    res = asyncio.run(run())
    assert request_batches == [
        ["Item zero", "Item one", "Item two", "Item three"],
        ["Item two"],
    ]
    by_id = {r.unit_id: r for r in res.results}
    assert by_id["p0"].translated_text == "Baris nol\nlanjutan."
    assert by_id["p1"].translated_text == r"Pakai \N[1] sekarang."
    assert by_id["p2"].translated_text == "Item dua pulih."
    assert by_id["p3"].translated_text == "Berhasil sampai ujung."

    with TranslationCache(db_path) as cache:
        for it in items:
            key = build_cache_key(
                mode="ai_cerdas",
                provider="deepseek",
                model_id="deepseek-flash",
                prompt_ver="v1",
                glossary_hash=style.glossary_hash(),
                pronoun_matrix_hash=style.pronoun_matrix_hash(),
                style_guide_hash=style.style_guide_hash(),
                speaker_id=it.speaker,
                context_bucket=it.bucket,
                normalized_source=it.source_text,
            )
            assert cache.get_translation(key) is not None


def test_refusal_detection_across_providers_prevents_leakage_and_quarantines(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "refusal_cache.db"

    # Soft textual refusal detection checks including negative NPC dialogue check.
    assert detect_textual_refusal("I'm sorry, I cannot translate that line.") is not None
    assert detect_textual_refusal("As an AI, I can't assist with this.") is not None
    assert detect_textual_refusal("Maaf, saya tidak bisa menerjemahkan konten ini.") is not None
    assert detect_textual_refusal("Maaf, saya tidak punya kunci itu.") is None

    def openai_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        user_msg = body["messages"][1]["content"]
        keys = ("Clean line", "Refusal field", "Filter line", "Soft line")
        items_present = [k for k in keys if k in user_msg]
        if len(items_present) > 1:
            return httpx.Response(
                200,
                json={
                    "choices": [{"finish_reason": "content_filter", "message": {"content": None}}]
                },
            )
        tag = items_present[0]
        if tag == "Clean line":
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {
                                "content": json.dumps({"id": 0, "text": "Baris aman sekali."})
                            },
                        }
                    ]
                },
            )
        if tag == "Refusal field":
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {"content": None, "refusal": "Policy violation"},
                        }
                    ]
                },
            )
        if tag == "Filter line":
            return httpx.Response(
                200,
                json={"choices": [{"finish_reason": "content_filter", "message": {"content": ""}}]},
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": json.dumps(
                                {
                                    "id": 0,
                                    "text": "Maaf, saya tidak bisa menerjemahkan dialog ini.",
                                }
                            )
                        },
                    }
                ]
            },
        )

    items = [
        TranslationItem(
            unit_id="r0",
            file_name="Map001.json",
            event_id="ev1",
            source_text="Clean line in cave.",
            bucket="DIALOGUE",
        ),
        TranslationItem(
            unit_id="r1",
            file_name="Map001.json",
            event_id="ev1",
            source_text="Refusal field trigger.",
            bucket="DIALOGUE",
        ),
        TranslationItem(
            unit_id="r2",
            file_name="Map001.json",
            event_id="ev1",
            source_text="Filter line trigger.",
            bucket="DIALOGUE",
        ),
        TranslationItem(
            unit_id="r3",
            file_name="Map001.json",
            event_id="ev1",
            source_text="Soft line trigger.",
            bucket="DIALOGUE",
        ),
    ]

    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-4o-mini",
        api_key=SecretStr("sk-refusal-test-1234567890"),
        base_url="https://api.example.invalid/v1",
    )
    style = _make_sample_profile()

    async def run_openai() -> BatchTranslationResult:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        with TranslationCache(db_path) as cache:
            async with AITranslator(
                cfg,
                style_profile=style,
                cache=cache,
                transport=httpx.MockTransport(openai_handler),
                sleep_fn=sleep_fn,
                clock=clock,
                max_batch_items=4,
            ) as translator:
                return await translator.translate_batch(items)

    res = asyncio.run(run_openai())
    by_id = {r.unit_id: r for r in res.results}
    assert by_id["r0"].quarantined is False
    assert by_id["r0"].translated_text == "Baris aman sekali."
    for uid, src in [
        ("r1", "Refusal field trigger."),
        ("r2", "Filter line trigger."),
        ("r3", "Soft line trigger."),
    ]:
        assert by_id[uid].quarantined is True
        assert by_id[uid].translated_text == src
        assert "refused_by_provider" in by_id[uid].qa_flags

    assert {seg.unit_id for seg in res.refused_segments} == {"r1", "r2", "r3"}

    # Refused segments must never be cached into SQLite.
    with TranslationCache(db_path) as cache:
        r3_key = build_cache_key(
            mode="ai_cerdas",
            provider="openai_compat",
            model_id="gpt-4o-mini",
            prompt_ver="v1",
            glossary_hash=style.glossary_hash(),
            pronoun_matrix_hash=style.pronoun_matrix_hash(),
            style_guide_hash=style.style_guide_hash(),
            speaker_id="NARRATOR",
            context_bucket="DIALOGUE",
            normalized_source="Soft line trigger.",
        )
        assert cache.get_translation(r3_key) is None

    # Verify Gemini promptFeedback.blockReason & SAFETY finishReason refusal detection.
    gemini_responses = iter(
        [
            {"promptFeedback": {"blockReason": "SAFETY"}},
            {"candidates": [{"finishReason": "SAFETY"}]},
            {"candidates": [{"finishReason": "PROHIBITED_CONTENT"}]},
        ]
    )

    def gemini_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=next(gemini_responses))

    gemini_cfg = AIProviderConfig(
        provider="gemini",
        model_id="gemini-2.5-flash-lite",
        api_key=SecretStr("AIzaRefusalTestKey123456789"),
    )

    async def run_gemini_refusal() -> BatchTranslationResult:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with AITranslator(
            gemini_cfg,
            style_profile=style,
            transport=httpx.MockTransport(gemini_handler),
            sleep_fn=sleep_fn,
            clock=clock,
            max_singleton_retries=2,
        ) as translator:
            return await translator.translate_batch(
                [TranslationItem(unit_id="gem_r", source_text="Dangerous text.", bucket="DIALOGUE")]
            )

    gem_res = asyncio.run(run_gemini_refusal())
    assert gem_res.results[0].quarantined is True
    assert gem_res.results[0].translated_text == "Dangerous text."
    assert len(gem_res.refused_segments) == 1

    # Verify Anthropic stop_reason == "refusal" detection.
    def anthropic_proxy_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"stop_reason": "refusal", "content": []})

    async def run_anthropic_refusal() -> BatchTranslationResult:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with AITranslator(
            cfg,
            style_profile=style,
            transport=httpx.MockTransport(anthropic_proxy_handler),
            sleep_fn=sleep_fn,
            clock=clock,
            max_singleton_retries=0,
        ) as translator:
            return await translator.translate_batch(
                [TranslationItem(unit_id="ant_r", source_text="Blocked text.", bucket="DIALOGUE")]
            )

    ant_res = asyncio.run(run_anthropic_refusal())
    assert ant_res.results[0].quarantined is True
    assert ant_res.refused_segments[0].unit_id == "ant_r"


def test_ai_translator_cache_hit_and_human_edit_override(tmp_path: Path) -> None:
    db_path = tmp_path / "ai_cache.db"
    http_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal http_calls
        http_calls += 1
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": json.dumps(
                                {"translations": [{"id": 0, "text": "Hutan gelap menunggu."}]}
                            )
                        },
                    }
                ]
            },
        )

    cfg = AIProviderConfig(
        provider="openrouter",
        model_id="google/gemini-2.5-flash-lite",
        api_key=SecretStr("sk-or-cache-test-1234567890"),
        output_format="json_schema",
    )
    style = _make_sample_profile()
    human_src = "Follow me into the ruins."
    human_key = build_cache_key(
        mode="ai_cerdas",
        provider="openrouter",
        model_id="google/gemini-2.5-flash-lite",
        prompt_ver="v1",
        glossary_hash=style.glossary_hash(),
        pronoun_matrix_hash=style.pronoun_matrix_hash(),
        style_guide_hash=style.style_guide_hash(),
        speaker_id="Aldric",
        context_bucket="DIALOGUE",
        normalized_source=human_src,
    )
    items = [
        TranslationItem(
            unit_id="u_h",
            file_name="Map001.json",
            event_id="ev1",
            speaker="Aldric",
            source_text=human_src,
            bucket="DIALOGUE",
        ),
        TranslationItem(
            unit_id="u_ai",
            file_name="Map001.json",
            event_id="ev1",
            speaker="Lyra",
            source_text="The dark forest awaits.",
            bucket="DIALOGUE",
        ),
    ]

    async def run() -> tuple[BatchTranslationResult, BatchTranslationResult]:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        with TranslationCache(db_path) as cache:
            cache.upsert_translations(
                [
                    CacheEntry(
                        cache_key=human_key,
                        source_hash=hash_source_text(human_src),
                        context_bucket="DIALOGUE",
                        speaker_id="Aldric",
                        mode="ai_cerdas",
                        provider="openrouter",
                        model_id="google/gemini-2.5-flash-lite",
                        source_text=human_src,
                        translated_text="Ikuti aku menuju reruntuhan.",
                        origin="human_edit",
                    )
                ]
            )
            async with AITranslator(
                cfg,
                style_profile=style,
                cache=cache,
                transport=httpx.MockTransport(handler),
                sleep_fn=sleep_fn,
                clock=clock,
            ) as translator:
                first = await translator.translate_batch(items)
                second = await translator.translate_batch(items)
            return first, second

    first, second = asyncio.run(run())
    assert http_calls == 1
    assert first.results[0].translated_text == "Ikuti aku menuju reruntuhan."
    assert first.results[0].from_cache is True
    assert first.results[0].origin == "human_edit"
    assert first.results[1].translated_text == "Hutan gelap menunggu."
    assert first.results[1].from_cache is False
    assert second.results[1].from_cache is True
    assert second.results[1].translated_text == "Hutan gelap menunggu."


def test_translation_items_from_parsed_populates_file_name_and_event_id() -> None:
    profile = inspect_project(FIXTURE_ROOT)
    parsed = extract_project(profile)
    built_items = translation_items_from_parsed(parsed)
    assert built_items
    map_dialogue = [
        it for it in built_items if it.file_name == "Map001.json" and it.bucket == "DIALOGUE"
    ]
    assert map_dialogue
    assert all(it.event_id is not None and it.event_id != "" for it in map_dialogue)
    assert any("Red Potion" in it.protected_terms for it in map_dialogue)


def test_profiler_schema_array_format_null_yaml_and_schema_prompt_hints(tmp_path: Path) -> None:
    seen_system_prompts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_system_prompts.append(body["messages"][0]["content"])
        payload = {
            "genre_and_tone": "Mystery fantasy RPG",
            "pronoun_matrix": {},
            "pronoun_entries": [
                {
                    "speaker_id": "Aldric",
                    "self_pronoun": "aku",
                    "other_pronoun": "kamu",
                    "tone": None,
                    "addressee_overrides": [
                        {
                            "addressee_id": "Queen",
                            "self_pronoun": "hamba",
                            "other_pronoun": "Baginda",
                            "tone": "royal",
                        }
                    ],
                }
            ],
            "glossary": {},
            "glossary_entries": [
                {
                    "term": "elixIr",
                    "target": "Elixir",
                    "mode": "keep",
                    "confidence": "high",
                    "category": "Items",
                },
                {
                    "term": "Moon Shard",
                    "target": "Pecahan Bulan",
                    "mode": "translate",
                    "confidence": "low",
                    "category": "Custom",
                },
            ],
        }
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(payload)}}]
            },
        )

    profile = inspect_project(FIXTURE_ROOT)
    parsed = extract_project(profile)
    cfg = AIProviderConfig(
        provider="deepseek",
        model_id="deepseek-flash",
        api_key=SecretStr("sk-ds-schema-test-1234567890"),
    )

    async def run() -> GameStyleProfile:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        profiler = GameStyleProfiler(
            cfg,
            transport=httpx.MockTransport(handler),
            sleep_fn=sleep_fn,
            clock=clock,
        )
        return await profiler.profile_project(parsed)

    built = asyncio.run(run())
    # DeepSeek auto mode disables response_format; prompt must specify JSON structure.
    assert "pronoun_entries" in seen_system_prompts[0]
    assert "glossary_entries" in seen_system_prompts[0]
    royal_rule = built.resolve_pronouns("Aldric", "Queen")
    assert royal_rule is not None
    assert royal_rule.other_pronoun == "Baginda"
    assert built.glossary["Moon Shard"].mode == "translate"
    assert built.glossary["Moon Shard"].confidence == "low"

    yaml_path = tmp_path / "style.yaml"
    built.save_yaml(yaml_path)
    assert GameStyleProfile.load_yaml(yaml_path) == built
    assert GameStyleProfile.from_json(built.to_json()) == built

    blank_yaml = "version: 1\ngenre_and_tone: Dark dungeon RPG\npronoun_matrix:\nglossary:\n"
    loaded_blank = GameStyleProfile.from_yaml(blank_yaml)
    assert loaded_blank.pronoun_matrix == {}
    assert loaded_blank.glossary == {}

    with pytest.raises(CacheSecurityError):
        assert_no_secrets(SecretStr("sk-nested-secret-1234567890"))


def test_all_caps_keep_terms_translate_override_and_per_item_tags() -> None:
    captured_prompts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        user_msg = body["messages"][1]["content"]
        captured_prompts.append(user_msg)
        if "Use Red Potion now." in user_msg:
            lines = [json.dumps({"id": 0, "text": "Gunakan Ramuan Merah sekarang."})]
        else:
            lines = [
                json.dumps({"id": 0, "text": "Minum <T0>!"}),
                json.dumps({"id": 1, "text": "Bawa <T0> dengan aman."}),
                json.dumps({"id": 2, "text": "Gunakan <T0> sekarang."}),
            ]
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": "\n".join(lines)}}]},
        )

    keep_profile = GameStyleProfile(
        genre_and_tone="Fantasy RPG",
        glossary={
            "Red Potion": GlossaryTerm(target="Red Potion", mode="keep", confidence="high"),
            "Ash": GlossaryTerm(target="Ash", mode="keep", confidence="high"),
            "Fireball": GlossaryTerm(target="Fireball", mode="keep", confidence="high"),
        },
    )
    items = [
        TranslationItem(
            unit_id="k1",
            source_text="DRINK THE RED POTION!",
            bucket="DIALOGUE",
            protected_terms=("Red Potion",),
        ),
        TranslationItem(
            unit_id="k2",
            source_text="Bring Ash safely.",
            bucket="DIALOGUE",
            protected_terms=("Ash",),
        ),
        TranslationItem(
            unit_id="k3",
            source_text="Cast Fireball now.",
            bucket="DIALOGUE",
            protected_terms=("Fireball",),
        ),
    ]
    cfg = AIProviderConfig(
        provider="deepseek",
        model_id="deepseek-flash",
        api_key=SecretStr("sk-ds-tags-1234567890"),
    )

    async def run_keep() -> BatchTranslationResult:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with AITranslator(
            cfg,
            style_profile=keep_profile,
            transport=httpx.MockTransport(handler),
            sleep_fn=sleep_fn,
            clock=clock,
        ) as translator:
            return await translator.translate_batch(items)

    res = asyncio.run(run_keep())
    by_id = {r.unit_id: r for r in res.results}
    # Each row must retain its own <T0> mapping without global overwrite collisions.
    assert '"<T0>": "red potion"' in captured_prompts[0]
    assert '"<T0>": "Ash"' in captured_prompts[0]
    assert '"<T0>": "Fireball"' in captured_prompts[0]
    assert by_id["k1"].translated_text == "MINUM RED POTION!"
    assert by_id["k2"].translated_text == "Bawa Ash dengan aman."
    assert by_id["k3"].translated_text == "Gunakan Fireball sekarang."

    # Stage 1 mode='translate' overrides DB protected_terms so the term is not shielded as <T0>.
    translate_profile = GameStyleProfile(
        genre_and_tone="Fantasy RPG",
        glossary={
            "Red Potion": GlossaryTerm(
                target="Ramuan Merah",
                mode="translate",
                confidence="high",
            )
        },
    )

    async def run_translate_override() -> BatchTranslationResult:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with AITranslator(
            cfg,
            style_profile=translate_profile,
            transport=httpx.MockTransport(handler),
            sleep_fn=sleep_fn,
            clock=clock,
        ) as translator:
            return await translator.translate_batch(
                [
                    TranslationItem(
                        unit_id="ov1",
                        source_text="Use Red Potion now.",
                        bucket="DIALOGUE",
                        protected_terms=("Red Potion",),
                    )
                ]
            )

    ov_res = asyncio.run(run_translate_override())
    assert "<T0>" not in captured_prompts[1]
    assert '"Red Potion" => "Ramuan Merah"' in captured_prompts[1]
    assert ov_res.results[0].translated_text == "Gunakan Ramuan Merah sekarang."


def test_transport_429_403_401_no_bisection_and_schema_fallback_rules() -> None:
    calls_429 = 0

    def handler_429(request: httpx.Request) -> httpx.Response:
        nonlocal calls_429
        calls_429 += 1
        return httpx.Response(429, text="Too Many Requests")

    breaker = CircuitBreaker(failure_threshold=1, cooldown_seconds=30.0, jitter_ratio=0.0)
    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-4o-mini",
        api_key=SecretStr("sk-rate-test-1234567890"),
        base_url="https://api.example.invalid/v1",
    )
    items = [
        TranslationItem(unit_id=f"r{i}", source_text=f"Sentence {i}.", bucket="DIALOGUE")
        for i in range(4)
    ]

    async def run_429() -> BatchTranslationResult:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        client = AIClient(
            cfg,
            transport=httpx.MockTransport(handler_429),
            circuit_breaker=breaker,
            sleep_fn=sleep_fn,
            clock=clock,
            max_retries=0,
        )
        async with AITranslator(
            cfg,
            style_profile=_make_sample_profile(),
            client=client,
            sleep_fn=sleep_fn,
            clock=clock,
        ) as translator:
            return await translator.translate_batch(items)

    res_429 = asyncio.run(run_429())
    assert calls_429 == 1
    assert breaker.state == "open"
    assert res_429.refused_segments == ()
    assert all(r.quarantined and "refused_by_provider" not in r.qa_flags for r in res_429.results)

    # HTTP 403 must fail immediately without retries, and error redacts trailing secret after 200ch.
    long_secret = "sk-long-secret-spanning-index-200-abcdef1234567890"
    calls_403 = 0

    def handler_403(request: httpx.Request) -> httpx.Response:
        nonlocal calls_403
        calls_403 += 1
        padding = "x" * 190
        return httpx.Response(403, text=f"{padding}{long_secret}")

    async def run_403() -> None:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        cfg_403 = cfg.model_copy(update={"api_key": SecretStr(long_secret)})
        async with AIClient(
            cfg_403,
            transport=httpx.MockTransport(handler_403),
            sleep_fn=sleep_fn,
            clock=clock,
            max_retries=2,
        ) as client:
            await client.complete(system_prompt="s", user_prompt="u", stage="translator")

    with pytest.raises(TranslationBackendError) as err_403:
        asyncio.run(run_403())
    assert calls_403 == 1
    assert long_secret not in str(err_403.value)
    assert err_403.value.__cause__ is None

    # Schema-parse failure downgrades json_schema -> jsonl, whereas safety refusal keeps schema.
    or_bodies: list[dict[str, Any]] = []

    def or_fallback_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        or_bodies.append(body)
        user_msg = body["messages"][1]["content"]
        if "response_format" in body:
            return httpx.Response(
                200,
                json={"choices": [{"finish_reason": "stop", "message": {"content": "not json!"}}]},
            )
        content_lines: list[str] = []
        if "Sentence 0." in user_msg and "Sentence 1." in user_msg:
            content_lines = [
                json.dumps({"id": 0, "text": "Satu."}),
                json.dumps({"id": 1, "text": "Dua."}),
            ]
        elif "Sentence 1." in user_msg:
            content_lines = [json.dumps({"id": 0, "text": "Dua."})]
        else:
            content_lines = [json.dumps({"id": 0, "text": "Satu."})]
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"finish_reason": "stop", "message": {"content": "\n".join(content_lines)}}
                ]
            },
        )

    or_cfg = AIProviderConfig(
        provider="openrouter",
        model_id="google/gemini-2.5-flash-lite",
        api_key=SecretStr("sk-or-fallback-1234567890"),
        output_format="json_schema",
    )

    async def run_or_fallback() -> BatchTranslationResult:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with AITranslator(
            or_cfg,
            style_profile=_make_sample_profile(),
            transport=httpx.MockTransport(or_fallback_handler),
            sleep_fn=sleep_fn,
            clock=clock,
        ) as translator:
            return await translator.translate_batch(items[:2])

    or_res = asyncio.run(run_or_fallback())
    assert "response_format" in or_bodies[0]
    assert "response_format" not in or_bodies[1]
    assert [r.translated_text for r in or_res.results] == ["Satu.", "Dua."]

    # On safety refusal, Gemini keeps responseSchema across retries (never downgrading schema off).
    gem_bodies: list[dict[str, Any]] = []

    def gem_safety_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        gem_bodies.append(body)
        return httpx.Response(200, json={"candidates": [{"finishReason": "SAFETY"}]})

    gem_cfg = AIProviderConfig(
        provider="gemini",
        model_id="gemini-2.5-flash-lite",
        api_key=SecretStr("AIzaSchemaKeepTest123456"),
    )

    async def run_gem_safety() -> BatchTranslationResult:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with AITranslator(
            gem_cfg,
            style_profile=_make_sample_profile(),
            transport=httpx.MockTransport(gem_safety_handler),
            sleep_fn=sleep_fn,
            clock=clock,
            max_singleton_retries=1,
        ) as translator:
            return await translator.translate_batch(items[:2])

    gem_safety_res = asyncio.run(run_gem_safety())
    assert all("responseSchema" in b["generationConfig"] for b in gem_bodies)
    assert len(gem_safety_res.refused_segments) == 2


def test_addressee_cache_isolation_tm_lookup_and_glossary_escape_safety(tmp_path: Path) -> None:
    db_path = tmp_path / "addressee_cache.db"

    # Short glossary keys must never match MV escape tokens, and scoped English refuses safely.
    escape_glossary = {
        "c": GlossaryTerm(target="c", mode="keep"),
        "n": GlossaryTerm(target="n", mode="keep"),
        "br": GlossaryTerm(target="br", mode="keep"),
        "WordWrap": GlossaryTerm(target="WordWrap", mode="keep"),
    }
    assert filter_batch_glossary(escape_glossary, [r"\C[2]\N[1] Hello<br><WordWrap>"]) == {}
    assert detect_textual_refusal("I'm sorry, I lost the key.") is None
    assert detect_textual_refusal("I cannot open this chest.") is None

    api_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal api_calls
        api_calls += 1
        body = json.loads(request.content.decode("utf-8"))
        user_msg = body["messages"][1]["content"]
        if '"addressee": "King"' in user_msg:
            msg_json = json.dumps({"id": 0, "text": "Ikuti hamba, Paduka."})
            return httpx.Response(
                200,
                json={"choices": [{"finish_reason": "stop", "message": {"content": msg_json}}]},
            )
        msg_json = json.dumps({"id": 0, "text": "Ikuti aku."})
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": msg_json}}]},
        )

    cfg = AIProviderConfig(
        provider="groq",
        model_id="openai/gpt-oss-20b",
        api_key=SecretStr("gsk-test-addressee-1234567890"),
    )
    style = _make_sample_profile()
    tm_source = "Open the iron gate."
    tm_key = build_cache_key(
        mode="ai_cerdas",
        provider="openai_compat",
        model_id="other",
        prompt_ver="v1",
        glossary_hash="old",
        pronoun_matrix_hash="old",
        style_guide_hash="old",
        speaker_id="Guard",
        context_bucket="DIALOGUE",
        normalized_source=tm_source,
    )
    batch_items = [
        TranslationItem(
            unit_id="v1",
            file_name="Map001.json",
            event_id="ev1",
            speaker="Aldric",
            addressee=None,
            source_text="Follow me.",
            bucket="DIALOGUE",
        ),
        TranslationItem(
            unit_id="k1",
            file_name="Map002.json",
            event_id="ev1",
            speaker="Aldric",
            addressee="King",
            source_text="Follow me.",
            bucket="DIALOGUE",
        ),
        TranslationItem(
            unit_id="tm1",
            file_name="Map003.json",
            event_id="ev1",
            speaker="Villager",
            source_text=tm_source,
            bucket="DIALOGUE",
        ),
        TranslationItem(
            unit_id="tm2",
            file_name="Map004.json",
            event_id="ev1",
            speaker="Merchant",
            source_text=tm_source,
            bucket="DIALOGUE",
        ),
    ]

    async def run() -> tuple[BatchTranslationResult, BatchTranslationResult]:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        with TranslationCache(db_path) as cache:
            cache.upsert_translations(
                [
                    CacheEntry(
                        cache_key=tm_key,
                        source_hash=hash_source_text(tm_source),
                        context_bucket="DIALOGUE",
                        speaker_id="Guard",
                        mode="ai_cerdas",
                        provider="openai_compat",
                        model_id="other",
                        source_text=tm_source,
                        translated_text="Buka gerbang besinya.",
                        origin="human_edit",
                    )
                ]
            )
            async with AITranslator(
                cfg,
                style_profile=style,
                cache=cache,
                transport=httpx.MockTransport(handler),
                sleep_fn=sleep_fn,
                clock=clock,
            ) as translator:
                first = await translator.translate_batch(batch_items)
                second = await translator.translate_batch(batch_items)
            return first, second

    first_res, second_res = asyncio.run(run())
    assert api_calls == 2
    assert first_res.results[0].translated_text == "Ikuti aku."
    assert first_res.results[1].translated_text == "Ikuti hamba, Paduka."
    assert first_res.results[2].translated_text == "Buka gerbang besinya."
    assert first_res.results[3].translated_text == "Buka gerbang besinya."
    assert second_res.results[0].from_cache is True
    assert second_res.results[1].from_cache is True
    assert second_res.results[0].translated_text == "Ikuti aku."
    assert second_res.results[1].translated_text == "Ikuti hamba, Paduka."


def test_groq_and_ollama_gemma4_wiring() -> None:
    groq_reqs: list[str] = []

    def groq_handler(request: httpx.Request) -> httpx.Response:
        groq_reqs.append(str(request.url))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": json.dumps({"id": 0, "text": "Baris 1<br>Baris 2"})},
                    }
                ]
            },
        )

    groq_cfg = AIProviderConfig(
        provider="groq",
        model_id="openai/gpt-oss-20b",
        api_key=SecretStr("gsk-test-wire-1234567890"),
    )

    gemma_bodies: list[dict[str, Any]] = []

    def gemma_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        gemma_bodies.append(body)
        payload = {"translations": [{"id": 0, "text": "Api suci menyala."}]}
        raw_msg = f"<think>thought</think>{json.dumps(payload)}"
        return httpx.Response(
            200,
            json={"message": {"role": "assistant", "content": raw_msg}},
        )

    gemma_cfg = AIProviderConfig(provider="ollama", model_id="gemma4:12b")

    async def run() -> tuple[BatchTranslationResult, BatchTranslationResult]:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with (
            AITranslator(
                groq_cfg,
                style_profile=_make_sample_profile(),
                transport=httpx.MockTransport(groq_handler),
                sleep_fn=sleep_fn,
                clock=clock,
            ) as t_groq,
            AITranslator(
                gemma_cfg,
                style_profile=_make_sample_profile(),
                transport=httpx.MockTransport(gemma_handler),
                sleep_fn=sleep_fn,
                clock=clock,
            ) as t_gemma,
        ):
            r1 = await t_groq.translate_batch(
                [TranslationItem(unit_id="gr1", source_text="Line 1\nLine 2", bucket="BATTLE_LOG")]
            )
            r2 = await t_gemma.translate_batch(
                [
                    TranslationItem(
                        unit_id="gm1",
                        source_text="Sacred fire burns.",
                        bucket="DIALOGUE",
                    )
                ]
            )
            return r1, r2

    groq_res, gemma_res = asyncio.run(run())
    assert groq_reqs == ["https://api.groq.com/openai/v1/chat/completions"]
    assert groq_res.results[0].translated_text == "Baris 1\nBaris 2"
    assert gemma_bodies[0]["think"] is False
    assert gemma_bodies[0]["options"]["num_ctx"] == 8192
    assert gemma_res.results[0].translated_text == "Api suci menyala."


def test_profiler_3tier_casualness_backwards_compat_and_ai_pragmatic_prompts(
    tmp_path: Path,
) -> None:
    """Verify v0.2 3-tier character profiles, legacy YAML compat, and EN->ID AI prompt rules."""
    from lokarpg.core.models import CharacterProfile

    assert CharacterProfile is PronounRule

    # Legacy YAML without casualness_tier / genre_guard must deserialize with clean defaults.
    legacy_yaml = (
        "version: 1\n"
        "game_title: Old Save\n"
        "genre_and_tone: Classic Fantasy RPG\n"
        "pronoun_matrix:\n"
        "  Aldric:\n"
        "    self_pronoun: aku\n"
        "    other_pronoun: kamu\n"
        "    tone: brave\n"
        "glossary: {}\n"
    )
    legacy_prof = GameStyleProfile.from_yaml(legacy_yaml)
    assert legacy_prof.default_casualness_tier == "tier_2_santai_natural"
    assert legacy_prof.genre_guard == ""
    assert legacy_prof.pronoun_matrix["Aldric"].casualness_tier == "tier_2_santai_natural"
    assert legacy_prof.pronoun_matrix["Aldric"].emotional_style_shifts == ""

    # Profiler schema + parser accepts 3-tier casualness, emotional shifts, and genre_guard.
    parsed = extract_project(inspect_project(FIXTURE_ROOT))
    profiler_prompts: list[str] = []

    def prof_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        profiler_prompts.append(body["systemInstruction"]["parts"][0]["text"])
        payload = {
            "genre_and_tone": "Serious Dark Fantasy RPG",
            "default_casualness_tier": "tier_2_santai_natural",
            "genre_guard": "Max 2 archaic words per line; no modern internet slang.",
            "pronoun_entries": [
                {
                    "speaker_id": "Aldric",
                    "self_pronoun": "saya",
                    "other_pronoun": "Anda",
                    "tone": "knightly",
                    "casualness_tier": "tier_1_sopan_santai",
                    "emotional_style_shifts": "blunt when urgent in battle",
                    "addressee_overrides": [],
                },
                {
                    "speaker_id": "Lyra",
                    "self_pronoun": "gue",
                    "other_pronoun": "lo",
                    "tone": "streetwise",
                    "casualness_tier": "tier_3_sangat_gaul",
                    "emotional_style_shifts": "softer aku/kamu when worried",
                    "addressee_overrides": [],
                },
            ],
            "glossary_entries": [],
        }
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": json.dumps(payload)}]}}]},
        )

    async def run_prof() -> GameStyleProfile:
        cfg = AIProviderConfig(
            provider="gemini",
            model_id="gemini-2.5-flash-lite",
            api_key=SecretStr("AIzaFakeProf3Tier99999"),
        )
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with GameStyleProfiler(
            cfg,
            transport=httpx.MockTransport(prof_handler),
            sleep_fn=sleep_fn,
            clock=clock,
        ) as profiler:
            return await profiler.profile_project(parsed)

    built_prof = asyncio.run(run_prof())
    assert "tier_1_sopan_santai" in profiler_prompts[0]
    assert "tier_3_sangat_gaul" in profiler_prompts[0]
    assert built_prof.genre_guard.startswith("Max 2 archaic words")
    assert built_prof.pronoun_matrix["Aldric"].casualness_tier == "tier_1_sopan_santai"
    assert built_prof.pronoun_matrix["Lyra"].casualness_tier == "tier_3_sangat_gaul"
    assert "worried" in built_prof.pronoun_matrix["Lyra"].emotional_style_shifts
    reloaded = GameStyleProfile.from_yaml(built_prof.to_yaml())
    assert reloaded == built_prof

    # Translator system prompt enforces v0.2 EN->ID pragmatics and 0%-tolerance rules.
    trans_sys_prompts: list[str] = []
    trans_user_prompts: list[str] = []

    def trans_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        trans_sys_prompts.append(body["systemInstruction"]["parts"][0]["text"])
        trans_user_prompts.append(body["contents"][0]["parts"][0]["text"])
        resp_json = {"translations": [{"id": 0, "text": "Tenang, kami siap kok."}]}
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": json.dumps(resp_json)}]}}]},
        )

    async def run_trans() -> BatchTranslationResult:
        cfg = AIProviderConfig(
            provider="gemini",
            model_id="gemini-2.5-flash-lite",
            api_key=SecretStr("AIzaFakeTransPragmatics99"),
        )
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with AITranslator(
            cfg,
            style_profile=built_prof,
            transport=httpx.MockTransport(trans_handler),
            sleep_fn=sleep_fn,
            clock=clock,
        ) as tr:
            return await tr.translate_batch(
                [
                    TranslationItem(
                        unit_id="u_prag",
                        source_text="You know, we will SO survive at 08:00.",
                        bucket="DIALOGUE",
                        speaker="Lyra",
                    )
                ]
            )

    asyncio.run(run_trans())
    sys_txt = trans_sys_prompts[0]
    assert "kami" in sys_txt and "kita" in sys_txt
    assert "08.00" in sys_txt
    assert "kayak" in sys_txt
    assert "gawai" in sys_txt
    assert "tier_3_sangat_gaul" in trans_user_prompts[0]
    assert "Max 2 archaic words" in sys_txt

    # OpenAI/OpenRouter strict JSON schema requires all object properties in required.
    from lokarpg.translators.profiler import _PROFILER_SCHEMA

    def _assert_strict_object_schema(node: Any) -> None:
        if isinstance(node, dict):
            if node.get("additionalProperties") is False:
                props = set(node.get("properties", {}).keys())
                reqs = set(node.get("required", []))
                assert reqs == props, f"Missing strict required fields: {props - reqs}"
            for val in node.values():
                _assert_strict_object_schema(val)
        elif isinstance(node, list):
            for item in node:
                _assert_strict_object_schema(item)

    _assert_strict_object_schema(_PROFILER_SCHEMA)


def test_ai_and_profiler_prompts_cover_universal_rulebook_pragmatics() -> None:
    """AI & Profiler prompts encode universal EN->ID pragmatics with zero NSFW/game leakage."""
    from lokarpg.l10n.en_id.postedit import (
        DEFAULT_FORBIDDEN_WORDS_PATH,
        DEFAULT_POSTEDIT_RULES_PATH,
    )
    from lokarpg.translators.ai_translator import _INDONESIAN_PRAGMATIC_RULES
    from lokarpg.translators.profiler import _build_profiler_prompts

    parsed = extract_project(inspect_project(FIXTURE_ROOT))
    prof_sys, _ = _build_profiler_prompts(parsed, [], {}, include_schema_shape=False)

    # AI pragmatic prompt rules derived from Prompt Translate Utama & Analisa Karakter.
    low_rules = _INDONESIAN_PRAGMATIC_RULES.lower()
    assert "actually" in low_rules
    assert "are you okay?" in low_rules or "kamu gak apa-apa" in low_rules
    assert "tail" in low_rules
    assert "ngechat" in low_rules or "dighosting" in low_rules
    assert "d-m" in low_rules or "pedang besi" in low_rules
    assert "max 2 archaic" in low_rules or "2 archaic" in low_rules

    # Profiler evidence-based & 3-tier suffix guidance.
    low_prof = prof_sys.lower()
    assert "evidence" in low_prof
    assert "-kan" in low_prof and "-in" in low_prof
    assert "revert" in low_prof or "trigger" in low_prof

    # Strict SFW + IP-cleanliness guard across bundled prompts & YAML rulebooks.
    corpus = "\n".join(
        [
            _INDONESIAN_PRAGMATIC_RULES,
            prof_sys,
            DEFAULT_FORBIDDEN_WORDS_PATH.read_text(encoding="utf-8"),
            DEFAULT_POSTEDIT_RULES_PATH.read_text(encoding="utf-8"),
        ]
    ).lower()
    for banned in (
        "stardust",
        "velo",
        "celeste",
        "ntr phone",
        "usuimo",
        "destopian",
        "ngentot",
        "memek",
        "kontol",
        "syahwat",
    ):
        assert banned not in corpus, banned


def test_ai_json_escape_recovery_fixes_formfeed_italic_bold_reset() -> None:
    """Recover single-backslash \\fi/\\fb/\\fr/\\b JSON artifacts without \\x0c corruption."""
    from lokarpg.translators.ai_translator import _parse_batch_output

    raw_json_with_single_slash = (
        '{"translations": [{"id": 0, "text": "Bisikan \\fiLina\\fb keras\\fr! \\brStop"}]}'
    )
    recovered = _parse_batch_output(raw_json_with_single_slash, fmt="json_schema", expected_count=1)
    assert "\x0c" not in recovered[0]
    assert "\x08" not in recovered[0]
    assert r"\fiLina\fb keras\fr! \frStop" in recovered[0]

    # End-to-end AITranslator with literal JSON control escape artifacts preserves MV codes cleanly.
    async def run_end_to_end() -> BatchTranslationResult:
        def malformed_json_handler(request: httpx.Request) -> httpx.Response:
            raw_body = '{"translations": [{"id": 0, "text": "<Y1>Miring \\fiLina\\fr<Y2>"}]}'
            return httpx.Response(
                200,
                json={"candidates": [{"content": {"parts": [{"text": raw_body}]}}]},
            )

        cfg = AIProviderConfig(
            provider="gemini",
            model_id="gemini-3.5-flash-lite",
            api_key=SecretStr("AIzaFakeKey123456"),
        )
        items = [TranslationItem(unit_id="it1", source_text=r"\fiSecret\fr", bucket="DIALOGUE")]
        async with AITranslator(
            cfg,
            style_profile=_make_sample_profile(),
            transport=httpx.MockTransport(malformed_json_handler),
        ) as tr:
            return await tr.translate_batch(items)

    res = asyncio.run(run_end_to_end())
    assert "\x0c" not in res.results[0].translated_text
    assert r"\fi" in res.results[0].translated_text and r"\fr" in res.results[0].translated_text


def test_common_item_nouns_star_and_candy_do_not_block_dialogue_translation(
    tmp_path: Path,
) -> None:
    """Common single-word items like Star/Candy must not lock into protected_terms or keep."""
    import shutil

    from lokarpg.core.shield import collect_shield_terms
    from lokarpg.engines.rm_json.inspector import read_mv_json, write_mv_json
    from lokarpg.translators.profiler import _parse_profiler_response

    game_root = tmp_path / "game_common_items"
    shutil.copytree(FIXTURE_ROOT, game_root)
    data_dir = game_root / "www" / "data"
    items_path = data_dir / "Items.json"
    items_data = read_mv_json(items_path)
    items_data.extend(
        [
            {"id": 10, "name": "Star"},
            {"id": 11, "name": "Candy"},
            {"id": 12, "name": "Lunar Elixir"},
        ]
    )
    write_mv_json(items_path, items_data)

    # Also ensure Actors named Aldric stay protected while common Items Star / Candy do not.
    profile = inspect_project(game_root)
    assert "Star" not in profile.database.protected_terms
    assert "Candy" not in profile.database.protected_terms
    assert "Lunar Elixir" in profile.database.protected_terms
    assert "Aldric" in profile.database.protected_terms

    db_shield = collect_shield_terms(profile.database)
    assert "Star" not in db_shield
    assert "Candy" not in db_shield
    assert "Lunar Elixir" in db_shield

    parsed = extract_project(profile)
    raw_prof = json.dumps(
        {
            "genre_and_tone": "Slice of life RPG",
            "default_casualness_tier": "tier_2_santai_natural",
            "genre_guard": "Modern natural Indonesian",
            "pronoun_entries": [],
            "glossary_entries": [],
        }
    )
    style_prof = _parse_profiler_response(raw_prof, parsed)
    assert "Star" not in style_prof.glossary
    assert "Candy" not in style_prof.glossary
    assert style_prof.glossary["Lunar Elixir"].mode == "keep"
    assert style_prof.glossary["Aldric"].mode == "keep"

    captured_prompts: list[str] = []

    def ai_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        user_txt = body["contents"][0]["parts"][0]["text"]
        captured_prompts.append(user_txt)
        sys_txt = body["systemInstruction"]["parts"][0]["text"]
        assert "cheesecake" in sys_txt.lower()
        assert "proper" in sys_txt.lower()
        trans = [
            {"id": 0, "text": "Bagaikan bintang yang sekarat, <T0> bersinar!"},
            {"id": 1, "text": "Jangan makan terlalu banyak permen hari ini."},
        ]
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {"content": {"parts": [{"text": json.dumps({"translations": trans})}]}}
                ]
            },
        )

    async def run_dialogue() -> BatchTranslationResult:
        cfg = AIProviderConfig(
            provider="gemini",
            model_id="gemini-3.5-flash-lite",
            api_key=SecretStr("AIzaFakeKey123456"),
        )
        dlg_items = [
            TranslationItem(
                unit_id="d1",
                source_text="Like a dying star, Lunar Elixir shines!",
                bucket="DIALOGUE",
                protected_terms=tuple(t for t in ("Star", "Lunar Elixir") if t in db_shield),
            ),
            TranslationItem(
                unit_id="d2",
                source_text="Don't eat too much Candy today.",
                bucket="DIALOGUE",
                protected_terms=tuple(t for t in ("Candy",) if t in db_shield),
            ),
        ]
        async with AITranslator(
            cfg,
            style_profile=style_prof,
            transport=httpx.MockTransport(ai_handler),
        ) as tr:
            return await tr.translate_batch(dlg_items)

    res = asyncio.run(run_dialogue())
    assert "star" in captured_prompts[0].lower()
    assert "candy" in captured_prompts[0].lower()
    assert "bintang" in res.results[0].translated_text.lower()
    assert "permen" in res.results[1].translated_text.lower()
    assert "Lunar Elixir" in res.results[0].translated_text


def test_dec2026_presets_gemini3_param_omission_and_provider_flags() -> None:
    """Verify Dec 2026 presets, Gemini 3/4 temperature/top_p/top_k omission, and reasoning opts."""
    from lokarpg.translators.ai_client import DEFAULT_MODEL_BY_PROVIDER, PROVIDER_MODEL_PRESETS

    assert DEFAULT_MODEL_BY_PROVIDER["gemini"] == "gemini-3.5-flash-lite"
    assert DEFAULT_MODEL_BY_PROVIDER["mistral"] == "mistral-small-latest"
    assert DEFAULT_MODEL_BY_PROVIDER["openai_compat"] == "gpt-6-luna"

    gem_ids = [p["id"] for p in PROVIDER_MODEL_PRESETS["gemini"]]
    for expected in (
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
        "gemini-3.6-flash",
        "gemini-3.8-flash",
        "gemma-4-31b-it",
        "gemma-4-26b-a4b-it",
    ):
        assert expected in gem_ids

    assert [p["id"] for p in PROVIDER_MODEL_PRESETS["deepseek"]] == [
        "deepseek-flash",
        "deepseek-v4-pro",
    ]
    assert [p["id"] for p in PROVIDER_MODEL_PRESETS["groq"]] == [
        "openai/gpt-oss-120b",
        "openai/gpt-oss-20b",
        "qwen/qwen3.8-27b",
    ]
    assert [p["id"] for p in PROVIDER_MODEL_PRESETS["openrouter"]] == [
        "openrouter/free",
        "google/gemma-4-26b-a4b-it:free",
        "google/gemma-4-31b-it:free",
        "tencent/hy4-flash:free",
        "deepseek/deepseek-v4-flash-0731",
    ]
    assert [p["id"] for p in PROVIDER_MODEL_PRESETS["openai_compat"]] == [
        "gpt-6-luna",
        "gpt-6.1-terra",
    ]
    assert [p["id"] for p in PROVIDER_MODEL_PRESETS["mistral"]] == [
        "mistral-small-latest",
        "ministral-3-14b",
        "ministral-3-8b",
    ]
    assert [p["id"] for p in PROVIDER_MODEL_PRESETS["ollama"]] == [
        "gemma4:12b",
        "gemma4:e4b",
        "gemma4:26b",
        "gemma4:31b",
        "qwen3:8b",
        "qwen3:14b",
        "sailor2",
        "translategemma:12b",
    ]

    # Gemini 3 & Gemini 4 omit temperature/top_p/top_k; 3.5-flash-lite sets thinkingLevel minimal.
    for g_model in ("gemini-3.5-flash-lite", "gemini-4.0-flash"):
        c = AIClient(AIProviderConfig(provider="gemini", model_id=g_model, api_key=SecretStr("k1")))
        _, _, g_body = c._build_request(
            system_prompt="s",
            user_prompt="u",
            stage="translator",
            json_schema=None,
            schema_name="batch",
        )
        gen_cfg = g_body.get("generationConfig", {})
        assert "temperature" not in gen_cfg
        assert "top_p" not in gen_cfg and "topP" not in gen_cfg
        assert "top_k" not in gen_cfg and "topK" not in gen_cfg
        if g_model == "gemini-3.5-flash-lite":
            assert gen_cfg.get("thinkingConfig") == {"thinkingLevel": "minimal"}

    # Non-Gemini-3/4 models (e.g. gemma-4-31b-it) still carry temperature cleanly.
    gemma_client = AIClient(
        AIProviderConfig(provider="gemini", model_id="gemma-4-31b-it", api_key=SecretStr("k1"))
    )
    _, _, gemma_body = gemma_client._build_request(
        system_prompt="s",
        user_prompt="u",
        stage="translator",
        json_schema=None,
        schema_name="batch",
    )
    assert gemma_body["generationConfig"]["temperature"] == 0.2

    # deepseek-flash disables thinking, gpt-6-luna sets reasoning.effort="none", mistral URL checks.
    ds_client = AIClient(
        AIProviderConfig(provider="deepseek", model_id="deepseek-flash", api_key=SecretStr("sk-1"))
    )
    _, _, ds_body = ds_client._build_request(
        system_prompt="s",
        user_prompt="u",
        stage="translator",
        json_schema=None,
        schema_name="batch",
    )
    assert ds_body.get("thinking") == {"type": "disabled"}

    oa_client = AIClient(
        AIProviderConfig(provider="openai_compat", model_id="gpt-6-luna", api_key=SecretStr("sk-1"))
    )
    _, _, oa_body = oa_client._build_request(
        system_prompt="s",
        user_prompt="u",
        stage="translator",
        json_schema=None,
        schema_name="batch",
    )
    assert oa_body.get("reasoning") == {"effort": "none"}

    mis_client = AIClient(
        AIProviderConfig(
            provider="mistral",
            model_id="mistral-small-latest",
            api_key=SecretStr("ms-secret-key"),
        )
    )
    mis_url, mis_hdr, _ = mis_client._build_request(
        system_prompt="s",
        user_prompt="u",
        stage="translator",
        json_schema=None,
        schema_name="batch",
    )
    assert mis_url == "https://api.mistral.ai/v1/chat/completions"
    assert mis_hdr["Authorization"] == "Bearer ms-secret-key"


def test_token_bucket_pacer_rpm_and_tpm_defaults_and_override() -> None:
    from lokarpg.translators.base import TokenBucketPacer

    gem_cfg = AIProviderConfig(provider="gemini", model_id="gemini-3.5-flash-lite")
    assert gem_cfg.resolved_rpm_limit() == 12
    groq_cfg = AIProviderConfig(provider="groq", model_id="openai/gpt-oss-20b")
    assert groq_cfg.resolved_tpm_limit() == 8000

    paid_cfg = AIProviderConfig(
        provider="gemini",
        model_id="gemini-3.5-flash-lite",
        rpm_limit=0,
        tpm_limit=0,
    )
    assert paid_cfg.resolved_rpm_limit() is None
    assert paid_cfg.resolved_tpm_limit() is None

    custom_cfg = AIProviderConfig(
        provider="groq",
        model_id="openai/gpt-oss-20b",
        rpm_limit=60,
        tpm_limit=40000,
    )
    assert custom_cfg.resolved_rpm_limit() == 60
    assert custom_cfg.resolved_tpm_limit() == 40000

    now = 0.0
    sleeps: list[float] = []

    def clock() -> float:
        return now

    async def sleep_fn(sec: float) -> None:
        nonlocal now
        sleeps.append(sec)
        now += sec

    async def run() -> None:
        pacer = TokenBucketPacer(rpm=12, tpm=8000, sleep_fn=sleep_fn, clock=clock)
        await pacer.acquire(4000)  # 1st req: immediate (1 RPM token, 4000 TPM tokens used)
        assert sleeps == []
        await pacer.acquire(4000)  # 2nd req: waits 5s for RPM (refills 666.7 TPM tokens too)
        assert len(sleeps) == 1
        assert sleeps[0] == pytest.approx(5.0, abs=0.01)
        await pacer.acquire(4000)  # 3rd req: TPM bucket needs ~3333 tokens -> ~25s wait
        assert sleeps[-1] >= 20.0

    asyncio.run(run())


def test_ai_429_rpm_respects_retry_info_delay_and_retry_after() -> None:
    gem_calls = 0

    def gem_handler(request: httpx.Request) -> httpx.Response:
        nonlocal gem_calls
        gem_calls += 1
        if gem_calls == 1:
            return httpx.Response(
                429,
                json={
                    "error": {
                        "code": 429,
                        "message": "Resource has been exhausted (e.g. check quota).",
                        "status": "RESOURCE_EXHAUSTED",
                        "details": [
                            {
                                "@type": "type.googleapis.com/google.rpc.RetryInfo",
                                "retryDelay": "4.5s",
                            }
                        ],
                    }
                },
            )
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "finishReason": "STOP",
                        "content": {
                            "parts": [
                                {"text": json.dumps({"translations": [{"id": 0, "text": "Halo!"}]})}
                            ]
                        },
                    }
                ]
            },
        )

    sleeps: list[float] = []
    now = 0.0

    def clock() -> float:
        return now

    async def sleep_fn(sec: float) -> None:
        nonlocal now
        sleeps.append(sec)
        now += sec

    gem_cfg = AIProviderConfig(
        provider="gemini",
        model_id="gemini-3.5-flash-lite",
        api_key=SecretStr("AIzaTestKey123456"),
        rpm_limit=0,
        tpm_limit=0,
    )

    async def run_gem() -> str:
        async with AIClient(
            gem_cfg,
            transport=httpx.MockTransport(gem_handler),
            sleep_fn=sleep_fn,
            clock=clock,
            max_retries=2,
        ) as client:
            res = await client.complete(
                system_prompt="sys",
                user_prompt="usr",
                stage="translator",
            )
            return res.text

    out_gem = asyncio.run(run_gem())
    assert "Halo!" in out_gem
    assert gem_calls == 2
    assert any(s >= 4.5 for s in sleeps)

    # Also verify HTTP Retry-After header parsing on OpenAI-compatible 429.
    oa_calls = 0

    def oa_handler(request: httpx.Request) -> httpx.Response:
        nonlocal oa_calls
        oa_calls += 1
        if oa_calls == 1:
            return httpx.Response(429, headers={"Retry-After": "3"}, text="Rate limited")
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": "Oke."}}]},
        )

    sleeps.clear()
    oa_cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-4o-mini",
        api_key=SecretStr("sk-retry-after-123456"),
        base_url="https://api.example.invalid/v1",
        rpm_limit=0,
        tpm_limit=0,
    )

    async def run_oa() -> str:
        async with AIClient(
            oa_cfg,
            transport=httpx.MockTransport(oa_handler),
            sleep_fn=sleep_fn,
            clock=clock,
            max_retries=2,
        ) as client:
            res = await client.complete(
                system_prompt="sys",
                user_prompt="usr",
                stage="translator",
            )
            return res.text

    assert asyncio.run(run_oa()) == "Oke."
    assert oa_calls == 2
    assert any(s >= 3.0 for s in sleeps)


def test_ai_429_rpd_per_day_pauses_job_and_preserves_cache_without_mass_quarantine(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import shutil

    from lokarpg.translators.ai_client import DEFAULT_RATE_LIMITS_BY_PROVIDER
    from lokarpg.translators.base import DailyQuotaExhaustedError
    from lokarpg.web.job_manager import JobManager
    from lokarpg.web.security import CredentialStore

    monkeypatch.setitem(DEFAULT_RATE_LIMITS_BY_PROVIDER, "gemini", (60000, None))

    game_root = tmp_path / "game"
    shutil.copytree(FIXTURE_ROOT, game_root)

    call_idx = 0

    def rpd_handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_idx
        call_idx += 1
        body = json.loads(request.content.decode("utf-8"))
        user_text = body["contents"][0]["parts"][0]["text"]
        if call_idx == 1:
            # First chunk/subbatch succeeds cleanly.
            rows = []
            for line in user_text.splitlines():
                if line.startswith('{"id":'):
                    obj = json.loads(line)
                    rows.append({"id": obj["id"], "text": f"Terjemahan {obj['id']}."})
            return httpx.Response(
                200,
                json={
                    "candidates": [
                        {
                            "finishReason": "STOP",
                            "content": {"parts": [{"text": json.dumps({"translations": rows})}]},
                        }
                    ]
                },
            )
        # Second call hits Gemini daily RPD limit.
        return httpx.Response(
            429,
            json={
                "error": {
                    "code": 429,
                    "message": (
                        "Quota exceeded for quota metric 'Requests' and limit 'Requests per day'."
                    ),
                    "status": "RESOURCE_EXHAUSTED",
                    "details": [
                        {
                            "@type": "type.googleapis.com/google.rpc.QuotaFailure",
                            "violations": [
                                {
                                    "quotaMetric": (
                                        "generativelanguage.googleapis.com/"
                                        "generate_content_free_tier_requests"
                                    ),
                                    "quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier",
                                }
                            ],
                        }
                    ],
                }
            },
        )

    # First verify AIClient raises DailyQuotaExhaustedError directly.
    gem_cfg = AIProviderConfig(
        provider="gemini",
        model_id="gemini-3.5-flash-lite",
        api_key=SecretStr("AIzaDailyQuota123456"),
        rpm_limit=0,
        tpm_limit=0,
    )

    async def check_direct() -> None:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with AIClient(
            gem_cfg,
            transport=httpx.MockTransport(lambda _r: rpd_handler(_r)),
            sleep_fn=sleep_fn,
            clock=clock,
            max_retries=2,
        ) as client:
            with pytest.raises(DailyQuotaExhaustedError):
                await client.complete(system_prompt="s", user_prompt="u", stage="translator")

    # Reset call_idx after direct check.
    call_idx = 1
    asyncio.run(check_direct())

    # Now test JobManager AI job pausing cleanly with cached progress and 0 mass-quarantine.
    call_idx = 0
    store = CredentialStore(environ={})
    store.set_key("gemini", "AIzaDailyQuota123456", persist="session")
    jm = JobManager(
        credential_store=store,
        transport=httpx.MockTransport(rpd_handler),
        keepalive_interval=0.05,
    )

    async def run_job_flow() -> Any:
        try:
            scan = await jm.register_scan(project_path=game_root, provider="gemini")
            snap = await jm.start_job(
                scan_id=scan.scan_id,
                mode="ai",
                provider="gemini",
                model_id="gemini-3.5-flash-lite",
                profile_yaml=GameStyleProfile(genre_and_tone="Fantasy RPG").to_yaml(),
            )
            for _ in range(100):
                cur = jm.get_snapshot(snap.job_id)
                if cur.status in ("paused", "completed", "failed", "cancelled"):
                    return cur
                await asyncio.sleep(0.02)
            return jm.get_snapshot(snap.job_id)
        finally:
            await jm.shutdown()

    final_snap = asyncio.run(run_job_flow())
    assert final_snap.status == "paused"
    assert final_snap.error is not None
    assert "kuota harian" in final_snap.error.lower() or "rpd" in final_snap.error.lower()
    assert final_snap.quarantined_units == 0

    # Verify subbatch 1's progress is already persisted in SQLite cache for resume.
    from lokarpg.core.cache import TranslationCache

    ws = jm._get_workspace(final_snap.scan_id)
    with TranslationCache(ws.db_path) as cache:
        cached_rows = cache._conn.execute("SELECT COUNT(*) FROM translations").fetchone()[0]
    assert cached_rows >= 1


def test_ai_503_cooldown_wait_and_half_open_probe_recovery() -> None:
    calls = 0

    def handler_503_recover(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls <= 2:
            return httpx.Response(503, text="Service Unavailable")
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": json.dumps({"translations": [{"id": 0, "text": "Pulih!"}]})
                        },
                    }
                ]
            },
        )

    now = 0.0
    sleeps: list[float] = []

    def clock() -> float:
        return now

    async def sleep_fn(sec: float) -> None:
        nonlocal now
        sleeps.append(sec)
        now += sec

    breaker = CircuitBreaker(
        failure_threshold=2,
        cooldown_seconds=30.0,
        jitter_ratio=0.0,
        clock=clock,
    )
    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-4o-mini",
        api_key=SecretStr("sk-503-probe-123456"),
        base_url="https://api.example.invalid/v1",
        rpm_limit=0,
        tpm_limit=0,
    )
    items = [TranslationItem(unit_id="u1", source_text="Recovered!", bucket="DIALOGUE")]

    async def run_recover() -> BatchTranslationResult:
        client = AIClient(
            cfg,
            transport=httpx.MockTransport(handler_503_recover),
            circuit_breaker=breaker,
            sleep_fn=sleep_fn,
            clock=clock,
            max_retries=2,
        )
        async with AITranslator(
            cfg,
            style_profile=_make_sample_profile(),
            client=client,
            sleep_fn=sleep_fn,
            clock=clock,
        ) as translator:
            return await translator.translate_batch(items)

    res = asyncio.run(run_recover())
    assert calls == 3
    assert any(s >= 30.0 for s in sleeps)
    assert breaker.state == "closed"
    assert res.results[0].translated_text == "Pulih!"
    assert not res.results[0].quarantined

    # If the HALF_OPEN probe also returns 503, stop cleanly without infinite retries.
    fail_calls = 0

    def handler_503_always(request: httpx.Request) -> httpx.Response:
        nonlocal fail_calls
        fail_calls += 1
        return httpx.Response(503, text="Still Unavailable")

    now = 0.0
    sleeps.clear()
    fail_breaker = CircuitBreaker(
        failure_threshold=2,
        cooldown_seconds=30.0,
        jitter_ratio=0.0,
        clock=clock,
    )

    async def run_always_503() -> None:
        async with AIClient(
            cfg,
            transport=httpx.MockTransport(handler_503_always),
            circuit_breaker=fail_breaker,
            sleep_fn=sleep_fn,
            clock=clock,
            max_retries=2,
        ) as client:
            with pytest.raises(TranslationBackendError):
                await client.complete(system_prompt="s", user_prompt="u", stage="translator")

    asyncio.run(run_always_503())
    assert fail_calls == 3  # 2 initial failures + 1 half-open probe
    assert fail_breaker.state == "open"


def test_ws7_ai_prompts_register_consistency_letters_and_endearments() -> None:
    from lokarpg.core.shield import normalize_for_translation, shield_text
    from lokarpg.translators.ai_translator import _PreparedItem
    from lokarpg.translators.profiler import _build_profiler_prompts

    cfg = AIProviderConfig(
        provider="gemini",
        model_id="gemini-3.5-flash-lite",
        api_key=SecretStr("AIzaWs7PromptTest123"),
    )
    translator = AITranslator(cfg, style_profile=_make_sample_profile())
    item = TranslationItem(
        unit_id="w1", source_text="I think this is fine, sweetheart.", bucket="DIALOGUE"
    )
    payload = shield_text(item.source_text, mode="ai")

    prep = _PreparedItem(index=0, item=item, state=normalize_for_translation(item.source_text))
    sys_prompt, _ = translator._build_prompts(
        [prep],
        [payload],
        fmt="json_schema",
        prev_context=(),
        next_context=(),
    )
    lower_sys = sys_prompt.lower()
    assert "kayaknya" in lower_sys
    assert "semoga surat ini menjumpaimu" in lower_sys
    assert "sweetheart" in lower_sys and "kiddo" in lower_sys

    parsed = extract_project(inspect_project(FIXTURE_ROOT))
    prof_sys, _ = _build_profiler_prompts(parsed, [], {})
    assert "endearment" in prof_sys.lower() or "sweetheart" in prof_sys.lower()


def test_translation_items_harvests_safe_npc_speakers_only(tmp_path: Path) -> None:
    """Non-Actors single-word Title-Case speakers >=2x are protected; roles/common are not."""
    from lokarpg.core.models import (
        DatabaseTerms,
        FontInfo,
        LogicScanReport,
        PluginFlags,
        ProjectProfile,
    )

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    profile = ProjectProfile(
        project_root=tmp_path,
        app_root=tmp_path,
        data_dir=data_dir,
        game_title="NPC Test",
        plugins=PluginFlags(),
        font=FontInfo(),
        database=DatabaseTerms(
            terms_by_table={"Actors": ("Aldric",)},
            protected_terms=frozenset({"Aldric"}),
        ),
    )
    units = (
        # Proper NPC names appearing >= 2x as speakers (not in Actors.json).
        TextUnit(
            unit_id="u1",
            file_name="Map001.json",
            bucket="DIALOGUE",
            source_text="Isaac: Hello.",
            speaker="Isaac",
            location="e1",
        ),
        TextUnit(
            unit_id="u2",
            file_name="Map001.json",
            bucket="DIALOGUE",
            source_text="Isaac: Wait.",
            speaker="Isaac",
            location="e2",
        ),
        TextUnit(
            unit_id="u3",
            file_name="Map001.json",
            bucket="DIALOGUE",
            source_text="Benjamin: Over here.",
            speaker="Benjamin",
            location="e3",
        ),
        TextUnit(
            unit_id="u4",
            file_name="Map001.json",
            bucket="DIALOGUE",
            source_text="Benjamin: Follow me.",
            speaker="Benjamin",
            location="e4",
        ),
        TextUnit(
            unit_id="u5",
            file_name="Map001.json",
            bucket="DIALOGUE",
            source_text="Elena: Good morning.",
            speaker="Elena",
            location="e5",
        ),
        TextUnit(
            unit_id="u6",
            file_name="Map001.json",
            bucket="DIALOGUE",
            source_text="Elena: Be careful.",
            speaker="Elena",
            location="e6",
        ),
        # Appears only once -> must NOT be harvested.
        TextUnit(
            unit_id="u7",
            file_name="Map001.json",
            bucket="DIALOGUE",
            source_text="Garrick: Once.",
            speaker="Garrick",
            location="e7",
        ),
        # Role / common English words appearing >= 2x -> must NOT be harvested.
        TextUnit(
            unit_id="u8",
            file_name="Map001.json",
            bucket="DIALOGUE",
            source_text="Guard: Halt.",
            speaker="Guard",
            location="e8",
        ),
        TextUnit(
            unit_id="u9",
            file_name="Map001.json",
            bucket="DIALOGUE",
            source_text="Guard: Move.",
            speaker="Guard",
            location="e9",
        ),
        TextUnit(
            unit_id="u10",
            file_name="Map001.json",
            bucket="DIALOGUE",
            source_text="Man: Hi.",
            speaker="Man",
            location="e10",
        ),
        TextUnit(
            unit_id="u11",
            file_name="Map001.json",
            bucket="DIALOGUE",
            source_text="Man: Bye.",
            speaker="Man",
            location="e11",
        ),
        TextUnit(
            unit_id="u12",
            file_name="Map001.json",
            bucket="DIALOGUE",
            source_text="Wait: Hold on.",
            speaker="Wait",
            location="e12",
        ),
        TextUnit(
            unit_id="u13",
            file_name="Map001.json",
            bucket="DIALOGUE",
            source_text="Wait: Ready.",
            speaker="Wait",
            location="e13",
        ),
        TextUnit(
            unit_id="u14",
            file_name="Map001.json",
            bucket="DIALOGUE",
            source_text="Rush: Hurry!",
            speaker="Rush",
            location="e14",
        ),
        TextUnit(
            unit_id="u15",
            file_name="Map001.json",
            bucket="DIALOGUE",
            source_text="Rush: Now!",
            speaker="Rush",
            location="e15",
        ),
        TextUnit(
            unit_id="u16",
            file_name="Map001.json",
            bucket="DIALOGUE",
            source_text="Till: Later.",
            speaker="Till",
            location="e16",
        ),
        TextUnit(
            unit_id="u17",
            file_name="Map001.json",
            bucket="DIALOGUE",
            source_text="Till: Fine.",
            speaker="Till",
            location="e17",
        ),
        TextUnit(
            unit_id="u18",
            file_name="Map001.json",
            bucket="DIALOGUE",
            source_text="Mole: Quiet.",
            speaker="Mole",
            location="e18",
        ),
        TextUnit(
            unit_id="u19",
            file_name="Map001.json",
            bucket="DIALOGUE",
            source_text="Mole: Listen.",
            speaker="Mole",
            location="e19",
        ),
        TextUnit(
            unit_id="u20",
            file_name="Map001.json",
            bucket="DIALOGUE",
            source_text="Innkeeper: Welcome.",
            speaker="Innkeeper",
            location="e20",
        ),
        TextUnit(
            unit_id="u21",
            file_name="Map001.json",
            bucket="DIALOGUE",
            source_text="Innkeeper: Rest well.",
            speaker="Innkeeper",
            location="e21",
        ),
        # Target sentences containing mentions in prose/location.
        TextUnit(
            unit_id="target_house",
            file_name="Map001.json",
            bucket="UI_MENU",
            source_text="Isaac's House",
            speaker="NARRATOR",
            location="displayName",
        ),
        TextUnit(
            unit_id="target_ask",
            file_name="Map001.json",
            bucket="DIALOGUE",
            source_text=(
                "Ask Benjamin and Elena, not Garrick or the Guard or Man or Innkeeper. "
                "Wait and Rush till morning."
            ),
            speaker="NARRATOR",
            location="e20",
        ),
    )
    parsed = ParsedProject(profile=profile, logic_scan=LogicScanReport(), units=units)
    items = translation_items_from_parsed(parsed)
    by_id = {it.unit_id: it for it in items}

    assert "Isaac" in by_id["target_house"].protected_terms
    assert set(by_id["target_ask"].protected_terms) == {"Benjamin", "Elena"}
    for forbidden in ("Garrick", "Guard", "Man", "Innkeeper", "Wait", "Rush", "Till", "Mole"):
        assert forbidden not in by_id["target_ask"].protected_terms
