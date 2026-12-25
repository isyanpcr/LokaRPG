from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import async_wait_until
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
    is_exempt_keep_category,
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
    # Omitted DB terms (Items/MapInfos) default to keep; Skills are not auto-backfilled.
    assert built.glossary["Elixir"].mode == "keep"
    assert "Fireball" not in built.glossary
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
        for raw_line in user_msg.splitlines():
            if not raw_line.strip().startswith('{"id":'):
                continue
            row = json.loads(raw_line)
            idx = row["id"]
            if "ev2 line" in row["text"]:
                lines.append(json.dumps({"id": idx, "text": "Saya tidak punya kunci ev2 itu."}))
            elif "royal line" in row["text"]:
                lines.append(json.dumps({"id": idx, "text": "Hamba siap melayani Paduka."}))
            else:
                lines.append(json.dumps({"id": idx, "text": f"Terjemahan: {row['text']}"}))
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
    assert by_id["u5"].translated_text == "Saya tidak punya kunci ev2 itu."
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
    assert '"<T0>":"red potion"' in captured_prompts[0]
    assert '"<T0>":"Ash"' in captured_prompts[0]
    assert '"<T0>":"Fireball"' in captured_prompts[0]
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
        rows = [
            json.loads(line)
            for line in user_msg.split("TARGET ITEMS TO TRANSLATE:\n", 1)[1].splitlines()
            if line.strip()
        ]
        lines = [
            json.dumps(
                {
                    "id": row["id"],
                    "text": (
                        "Ikuti hamba, Paduka." if row.get("addressee") == "King" else "Ikuti aku."
                    ),
                }
            )
            for row in rows
        ]
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": "\n".join(lines)}}]},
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
    assert api_calls == 1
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
    assert "nggak" in low_rules and "gak" in low_rules
    assert "-nya" in low_rules
    assert "saya" in low_rules and "kamu" in low_rules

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
        "deepseek-chat",
        "deepseek-reasoner",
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
        "qwen/qwen3-32b",
        "qwen/qwen3-235b-a22b:free",
        "mistralai/mistral-small-3.2-24b-instruct",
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
                    rows.append({"id": obj["id"], "text": "Baris terjemahan aman."})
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
            return await async_wait_until(
                lambda: (
                    cur
                    if (cur := jm.get_snapshot(snap.job_id)).status
                    in ("paused", "completed", "failed", "cancelled")
                    else None
                ),
                timeout=10.0,
                interval=0.02,
                message="RPD job did not reach paused/terminal status",
            )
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
        if calls <= 3:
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
        failure_threshold=1,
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
            rng=lambda: 0.0,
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
    # 3 attempts exhaust first complete() -> opens breaker -> 30s cooldown -> 4th call recovers.
    assert calls == 4
    assert any(s >= 30.0 for s in sleeps)
    assert breaker.state == "closed"
    assert res.results[0].translated_text == "Pulih!"
    assert not res.results[0].quarantined

    # Persistent 503 only records breaker failure after internal retries exhaust.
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
        nonlocal now
        from lokarpg.translators.base import CircuitBreakerOpenError

        async with AIClient(
            cfg,
            transport=httpx.MockTransport(handler_503_always),
            circuit_breaker=fail_breaker,
            sleep_fn=sleep_fn,
            clock=clock,
            rng=lambda: 0.0,
            max_retries=2,
        ) as client:
            with pytest.raises(TranslationBackendError):
                await client.complete(system_prompt="s", user_prompt="u", stage="translator")
            assert fail_calls == 3
            assert fail_breaker.state == "closed"

            with pytest.raises(TranslationBackendError):
                await client.complete(system_prompt="s", user_prompt="u", stage="translator")
            assert fail_calls == 6
            assert fail_breaker.state == "open"

            with pytest.raises(CircuitBreakerOpenError):
                await client.complete(system_prompt="s", user_prompt="u", stage="translator")
            assert fail_calls == 6

            now += 30.0
            assert fail_breaker.state == "half_open"
            with pytest.raises(TranslationBackendError):
                await client.complete(system_prompt="s", user_prompt="u", stage="translator")

    asyncio.run(run_always_503())
    assert fail_calls == 9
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


def test_models_hybrid_and_pause_reason_fields() -> None:
    from lokarpg.core.models import CostEstimate, JobSnapshot, PauseReason, TranslationMode

    modes: tuple[TranslationMode, ...] = ("free", "ai", "hybrid")
    reasons: tuple[PauseReason, ...] = ("user", "payment_required", "quota_rpd", "auth_error")
    assert len(modes) == 3
    assert len(reasons) == 4

    est = CostEstimate(
        provider="gemini",
        model_id="gemini-3.5-flash-lite",
        input_tokens=100,
        estimated_output_tokens_min=50,
        estimated_output_tokens_max=70,
        min_usd=0.001,
        max_usd=0.002,
        pricing_table_date="2026-12",
        tokenizer_backend="heuristic",
    )
    assert est.mode == "ai"
    assert est.ai_units == 0
    assert est.free_units == 0
    assert est.skipped_units == 0

    snap = JobSnapshot(
        job_id="job-1",
        scan_id="scan-1",
        mode="hybrid",
        provider="openrouter",
        model_id="qwen/qwen3-32b",
        status="paused",
        pause_reason="payment_required",
        ai_units=12,
        free_units=8,
    )
    assert snap.mode == "hybrid"
    assert snap.pause_reason == "payment_required"
    assert snap.ai_units == 12
    assert snap.free_units == 8


def test_openrouter_headers_auto_format_presets_and_ollama_url_normalization() -> None:
    # 1. OpenRouter always sends HTTP-Referer and X-Title; output_format="auto" omits
    #    provider.require_parameters and routes open-weight/:free cleanly.
    free_cfg = AIProviderConfig(
        provider="openrouter",
        model_id="qwen/qwen3-235b-a22b:free",
        api_key=SecretStr("sk-or-auto-123456"),
        output_format="auto",
    )
    client = AIClient(free_cfg)
    _, hdrs, body_no_schema = client._build_request(
        system_prompt="sys",
        user_prompt="usr",
        stage="translator",
        json_schema=None,
        schema_name="translation_batch",
    )
    assert hdrs["HTTP-Referer"] == "https://github.com/isyanpcr/LokaRPG"
    assert hdrs["X-Title"] == "LokaRPG"
    assert "provider" not in body_no_schema

    _, _, body_auto_schema = client._build_request(
        system_prompt="sys",
        user_prompt="usr",
        stage="translator",
        json_schema={"type": "object", "properties": {}},
        schema_name="translation_batch",
    )
    assert "provider" not in body_auto_schema

    # When output_format="auto" on OpenRouter with a model whose schema fails with 400/404,
    # AITranslator falls back to jsonl without quarantining.
    seen_bodies: list[dict[str, Any]] = []

    def handler_400_then_ok(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_bodies.append(body)
        if "response_format" in body:
            return httpx.Response(400, json={"error": {"message": "json_schema unsupported"}})
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": json.dumps({"id": 0, "text": "Halo petualang."})},
                    }
                ]
            },
        )

    paid_or_cfg = AIProviderConfig(
        provider="openrouter",
        model_id="openai/gpt-4o-mini",
        api_key=SecretStr("sk-or-auto-fallback-123"),
        output_format="auto",
    )

    async def run_fallback() -> BatchTranslationResult:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with AITranslator(
            paid_or_cfg,
            transport=httpx.MockTransport(handler_400_then_ok),
            sleep_fn=sleep_fn,
            clock=clock,
        ) as tr:
            return await tr.translate_batch(
                [TranslationItem(unit_id="u1", source_text="Hello adventurer.", bucket="DIALOGUE")]
            )

    res = asyncio.run(run_fallback())
    assert len(seen_bodies) == 2
    assert "response_format" in seen_bodies[0]
    assert "provider" not in seen_bodies[0]
    assert "response_format" not in seen_bodies[1]
    assert res.results[0].translated_text == "Halo petualang."
    assert not res.results[0].quarantined

    # 2. Ollama base_url strips trailing /v1 or /api/chat cleanly.
    ol1 = AIProviderConfig(
        provider="ollama",
        model_id="gemma4:12b",
        base_url="http://localhost:11434/v1/",
    )
    assert ol1.resolved_base_url() == "http://localhost:11434"
    ol2 = AIProviderConfig(
        provider="ollama",
        model_id="gemma4:12b",
        base_url="http://127.0.0.1:11434/api/chat",
    )
    assert ol2.resolved_base_url() == "http://127.0.0.1:11434"


def test_base_url_ssrf_validation() -> None:
    from pydantic import ValidationError

    # Valid URLs
    assert (
        AIProviderConfig(
            provider="openai_compat",
            model_id="gpt-6-luna",
            base_url="https://api.example.invalid/v1",
        ).resolved_base_url()
        == "https://api.example.invalid/v1"
    )
    assert (
        AIProviderConfig(
            provider="openai_compat",
            model_id="local-llm",
            base_url="http://127.0.0.1:9999/v1",
        ).resolved_base_url()
        == "http://127.0.0.1:9999/v1"
    )
    assert (
        AIProviderConfig(
            provider="openai_compat",
            model_id="local-llm",
            base_url="http://192.168.1.50:1234/v1",
        ).resolved_base_url()
        == "http://192.168.1.50:1234/v1"
    )
    assert (
        AIProviderConfig(
            provider="ollama",
            model_id="gemma4:12b",
            base_url="http://[::1]:11434/v1",
        ).resolved_base_url()
        == "http://[::1]:11434"
    )

    bad_configs = [
        ("openai_compat", "file:///etc/passwd"),
        ("openai_compat", "ftp://example.com/v1"),
        ("openai_compat", "https:///v1"),
        ("openai_compat", "http://169.254.169.254/latest/meta-data"),
        ("openai_compat", "https://169.254.169.254/latest/meta-data"),
        ("ollama", "http://metadata.google.internal/computeMetadata/v1/"),
        ("openai_compat", "http://api.public.example.com/v1"),
        ("gemini", "http://localhost:8080/v1"),
    ]
    for prov, bad_url in bad_configs:
        with pytest.raises(ValidationError):
            AIProviderConfig(provider=prov, model_id="m1", base_url=bad_url)  # type: ignore[arg-type]


def test_payment_required_402_insufficient_quota_401_and_short_phrase_early_commit(
    tmp_path: Path,
) -> None:
    from lokarpg.translators.base import PauseableBackendError, PaymentRequiredError

    assert issubclass(PaymentRequiredError, PauseableBackendError)

    secret = "sk-pay-secret-99887766"
    calls = 0

    def handler_402(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(402, text=f"Insufficient balance for key {secret}")

    cfg = AIProviderConfig(
        provider="deepseek",
        model_id="deepseek-chat",
        api_key=SecretStr(secret),
        rpm_limit=0,
    )

    async def run_402() -> None:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with AIClient(
            cfg,
            transport=httpx.MockTransport(handler_402),
            sleep_fn=sleep_fn,
            clock=clock,
            max_retries=2,
        ) as client:
            await client.complete(system_prompt="s", user_prompt="u", stage="translator")

    with pytest.raises(PaymentRequiredError) as err_402:
        asyncio.run(run_402())
    assert calls == 1
    assert secret not in str(err_402.value)

    # 429 with insufficient_quota also raises PaymentRequiredError immediately without retry.
    calls_iq = 0

    def handler_429_quota(request: httpx.Request) -> httpx.Response:
        nonlocal calls_iq
        calls_iq += 1
        return httpx.Response(
            429,
            json={
                "error": {
                    "message": (
                        "You exceeded your current quota, "
                        "please check your plan and billing details."
                    ),
                    "type": "insufficient_quota",
                    "code": "insufficient_quota",
                }
            },
        )

    async def run_429_quota() -> None:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with AIClient(
            cfg,
            transport=httpx.MockTransport(handler_429_quota),
            sleep_fn=sleep_fn,
            clock=clock,
            max_retries=2,
        ) as client:
            await client.complete(system_prompt="s", user_prompt="u", stage="translator")

    with pytest.raises(PaymentRequiredError):
        asyncio.run(run_429_quota())
    assert calls_iq == 1

    # AITranslator re-raises PaymentRequiredError AND persists short phrases before batch API calls.
    db_path = tmp_path / "early_commit.db"
    items = [
        TranslationItem(unit_id="ui1", source_text="Cancel", bucket="UI_MENU"),
        TranslationItem(
            unit_id="d1",
            source_text="The ancient bridge stands ahead.",
            bucket="DIALOGUE",
            file_name="Map001.json",
            event_id="ev1",
        ),
    ]

    async def run_translator_402() -> None:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        with TranslationCache(db_path) as cache:
            async with AITranslator(
                cfg,
                cache=cache,
                transport=httpx.MockTransport(handler_402),
                sleep_fn=sleep_fn,
                clock=clock,
            ) as tr:
                await tr.translate_batch(items)

    with pytest.raises(PaymentRequiredError):
        asyncio.run(run_translator_402())

    with TranslationCache(db_path) as cache:
        sp_key = build_cache_key(
            mode="ai_cerdas",
            provider="deepseek",
            model_id="deepseek-chat",
            prompt_ver="v1",
            glossary_hash="none",
            pronoun_matrix_hash="none",
            style_guide_hash="none",
            speaker_id="NARRATOR",
            context_bucket="UI_MENU",
            normalized_source="Cancel",
        )
        cached_sp = cache.get_translation(sp_key)
        assert cached_sp is not None
        assert cached_sp.translated_text == "Batal"

    # AITranslator re-raises 401 instead of quarantining.
    def handler_401(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": "Invalid API key"}})

    async def run_translator_401() -> None:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with AITranslator(
            cfg,
            transport=httpx.MockTransport(handler_401),
            sleep_fn=sleep_fn,
            clock=clock,
        ) as tr:
            await tr.translate_batch([items[1]])

    with pytest.raises(TranslationBackendError) as err_401:
        asyncio.run(run_translator_401())
    assert err_401.value.status_code == 401

    # Hard provider safety refusal on singleton quarantines immediately without extra retries.
    refusal_calls = 0

    def handler_hard_refusal(request: httpx.Request) -> httpx.Response:
        nonlocal refusal_calls
        refusal_calls += 1
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "content_filter", "message": {"content": ""}}]},
        )

    async def run_hard_refusal() -> BatchTranslationResult:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with AITranslator(
            cfg,
            transport=httpx.MockTransport(handler_hard_refusal),
            sleep_fn=sleep_fn,
            clock=clock,
            max_singleton_retries=2,
        ) as tr:
            return await tr.translate_batch([items[1]])

    hard_res = asyncio.run(run_hard_refusal())
    assert refusal_calls == 1
    assert hard_res.results[0].quarantined is True
    assert "refused_by_provider" in hard_res.results[0].qa_flags


def test_hybrid_routing_cost_estimate_and_context_items() -> None:
    from lokarpg.translators.ai_translator import classify_hybrid_route
    from lokarpg.translators.free_google import ShortPhraseDict

    sp = ShortPhraseDict()
    assert (
        classify_hybrid_route(
            TranslationItem(unit_id="1", source_text="Attack", bucket="UI_MENU"), short_phrases=sp
        )
        == "free"
    )
    assert (
        classify_hybrid_route(
            TranslationItem(unit_id="2", source_text="Enter", bucket="CHOICE"), short_phrases=sp
        )
        == "free"
    )
    for one_word_choice in ("Yes", "No", "Cancel", "Exit", "Hard"):
        assert (
            classify_hybrid_route(
                TranslationItem(
                    unit_id=f"1w_{one_word_choice}",
                    source_text=one_word_choice,
                    bucket="CHOICE",
                ),
                short_phrases=sp,
            )
            == "free"
        )
    for multi_word_choice in (
        "Open the locked gate",
        "Inspect marker 1-0",
        r"\i[84]Speak with Museum Staff",
    ):
        assert (
            classify_hybrid_route(
                TranslationItem(
                    unit_id=f"mw_{multi_word_choice}",
                    source_text=multi_word_choice,
                    bucket="CHOICE",
                ),
                short_phrases=sp,
            )
            == "ai"
        )
    assert (
        classify_hybrid_route(
            TranslationItem(unit_id="3", source_text="Victory!", bucket="BATTLE_LOG"),
            short_phrases=sp,
        )
        == "ai"
    )
    assert (
        classify_hybrid_route(
            TranslationItem(unit_id="3b", source_text=" casts %1!", bucket="BATTLE_LOG"),
            short_phrases=sp,
        )
        == "ai"
    )
    assert (
        classify_hybrid_route(
            TranslationItem(unit_id="4", source_text="Chapter One", bucket="SCROLL"),
            short_phrases=sp,
        )
        == "free"
    )
    assert (
        classify_hybrid_route(
            TranslationItem(unit_id="5", source_text="Thank you.", bucket="DIALOGUE"),
            short_phrases=sp,
        )
        == "free"
    )
    assert (
        classify_hybrid_route(
            TranslationItem(unit_id="6", source_text="Hmph...", bucket="DIALOGUE"), short_phrases=sp
        )
        == "free"
    )
    assert (
        classify_hybrid_route(
            TranslationItem(
                unit_id="7", source_text="Meet me at the old bridge before dusk.", bucket="DIALOGUE"
            ),
            short_phrases=sp,
        )
        == "ai"
    )

    mixed_units = [
        TranslationItem(unit_id="u1", source_text="Cancel", bucket="UI_MENU"),
        TranslationItem(unit_id="u2", source_text="Hmph...", bucket="DIALOGUE"),
        TranslationItem(unit_id="u3", source_text="...", bucket="DIALOGUE"),
        TranslationItem(
            unit_id="u4",
            source_text="The ancient caravan leaves at dawn.",
            bucket="DIALOGUE",
            file_name="Map001.json",
            event_id="ev1",
        ),
    ]
    hybrid_est = estimate_translation_cost(
        mixed_units,
        provider="deepseek",
        model_id="deepseek-chat",
        mode="hybrid",
        short_phrases=sp,
    )
    assert hybrid_est.mode == "hybrid"
    assert hybrid_est.ai_units == 1
    assert hybrid_est.free_units == 2
    assert hybrid_est.skipped_units == 1
    assert hybrid_est.min_usd > 0.0

    ai_only_est = estimate_translation_cost(
        mixed_units,
        provider="deepseek",
        model_id="deepseek-chat",
        mode="ai",
    )
    assert ai_only_est.mode == "ai"
    assert ai_only_est.ai_units == 3
    assert hybrid_est.input_tokens < ai_only_est.input_tokens

    free_est = estimate_translation_cost(
        mixed_units,
        provider="deepseek",
        model_id="deepseek-chat",
        mode="free",
    )
    assert free_est.mode == "free"
    assert free_est.ai_units == 0
    assert free_est.free_units == 3
    assert free_est.skipped_units == 1
    assert free_est.min_usd == 0.0
    assert free_est.max_usd == 0.0

    # context_items lets AI-routed item see surrounding Free-routed lines in sliding window.
    all_ctx = [
        TranslationItem(
            unit_id="c1",
            source_text="Hmph...",
            bucket="DIALOGUE",
            speaker="Aldric",
            file_name="Map001.json",
            event_id="ev1",
        ),
        TranslationItem(
            unit_id="c2",
            source_text="Where is the missing lantern?",
            bucket="DIALOGUE",
            speaker="Aldric",
            file_name="Map001.json",
            event_id="ev1",
        ),
        TranslationItem(
            unit_id="c3",
            source_text="Yes",
            bucket="CHOICE",
            speaker="NARRATOR",
            file_name="Map001.json",
            event_id="ev1",
        ),
    ]
    captured_prompts: list[str] = []

    def ctx_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_prompts.append(body["messages"][1]["content"])
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": json.dumps({"id": 0, "text": "Di mana lentera yang hilang?"})
                        },
                    }
                ]
            },
        )

    cfg = AIProviderConfig(
        provider="deepseek", model_id="deepseek-chat", api_key=SecretStr("sk-ctx-123")
    )

    async def run_ctx() -> BatchTranslationResult:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with AITranslator(
            cfg,
            transport=httpx.MockTransport(ctx_handler),
            sleep_fn=sleep_fn,
            clock=clock,
        ) as tr:
            return await tr.translate_batch([all_ctx[1]], context_items=all_ctx)

    ctx_res = asyncio.run(run_ctx())
    assert "Hmph..." in captured_prompts[0]
    assert "Yes" in captured_prompts[0]
    assert ctx_res.results[0].translated_text == "Di mana lentera yang hilang?"


def test_klaster6_paid_vs_free_throughput_burst_adaptive_throttle_and_micro_scene_packing() -> None:
    from lokarpg.translators.ai_client import is_paid_tier_config
    from lokarpg.translators.base import TokenBucketPacer

    assert is_paid_tier_config("deepseek", "deepseek-chat") is True
    assert is_paid_tier_config("mistral", "mistral-small-latest") is True
    assert is_paid_tier_config("openai_compat", "gpt-6-luna") is True
    assert is_paid_tier_config("openrouter", "qwen/qwen3-32b") is True
    assert is_paid_tier_config("openrouter", "qwen/qwen3-235b-a22b:free") is False
    assert is_paid_tier_config("openrouter", "openrouter/free") is False
    assert is_paid_tier_config("gemini", "gemini-3.5-flash-lite") is False
    assert is_paid_tier_config("groq", "openai/gpt-oss-20b") is False
    assert is_paid_tier_config("ollama", "gemma4:12b") is False

    ds_cfg = AIProviderConfig(provider="deepseek", model_id="deepseek-chat")
    assert ds_cfg.resolved_concurrency() == 6
    assert ds_cfg.resolved_rpm_limit() == 120

    or_free_cfg = AIProviderConfig(provider="openrouter", model_id="qwen/qwen3-235b-a22b:free")
    assert or_free_cfg.resolved_concurrency() == 3
    assert or_free_cfg.resolved_rpm_limit() == 18

    or_paid_cfg = AIProviderConfig(provider="openrouter", model_id="qwen/qwen3-32b")
    assert or_paid_cfg.resolved_concurrency() == 6
    assert or_paid_cfg.resolved_rpm_limit() == 120

    # TokenBucketPacer burst allows N concurrent acquires with 0 sleep, then throttles on 429.
    now = 0.0
    sleeps: list[float] = []

    def clock() -> float:
        return now

    async def sleep_fn(sec: float) -> None:
        nonlocal now
        sleeps.append(sec)
        now += sec

    async def run_pacer() -> None:
        pacer = TokenBucketPacer(rpm=120, rpm_burst=6, sleep_fn=sleep_fn, clock=clock)
        for _ in range(6):
            await pacer.acquire()
        assert sleeps == []
        await pacer.acquire()
        assert len(sleeps) == 1
        assert sleeps[0] == pytest.approx(0.5, abs=0.01)

        pacer.throttle_on_rate_limit()
        assert pacer.rpm == pytest.approx(60.0)
        assert pacer._rpm_capacity == pytest.approx(1.0)

    asyncio.run(run_pacer())

    # Adaptive 429 throttling on AIClient reduces pacer RPM.
    seen_429 = 0

    def handler_429_once(request: httpx.Request) -> httpx.Response:
        nonlocal seen_429
        seen_429 += 1
        if seen_429 == 1:
            return httpx.Response(429, headers={"Retry-After": "1"}, text="Too Many Requests")
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": "Oke."}}]},
        )

    async def run_adaptive() -> float | None:
        _, clk, slp = _instant_clock_and_sleep()
        async with AIClient(
            AIProviderConfig(
                provider="deepseek", model_id="deepseek-chat", api_key=SecretStr("sk-1")
            ),
            transport=httpx.MockTransport(handler_429_once),
            sleep_fn=slp,
            clock=clk,
            max_retries=2,
        ) as client:
            await client.complete(system_prompt="s", user_prompt="u", stage="translator")
            return client.pacer.rpm

    assert asyncio.run(run_adaptive()) == pytest.approx(60.0)

    # Micro-scene batch packing: 6 small 2-line events in Map001.json pack into 1 batch.
    micro_items = [
        TranslationItem(
            unit_id=f"m_{ev}_{ln}",
            file_name="Map001.json",
            event_id=f"ev{ev}",
            speaker=f"NPC{ev}",
            source_text=f"Line {ln} from villager {ev}.",
            bucket="DIALOGUE",
        )
        for ev in range(1, 7)
        for ln in range(1, 3)
    ]
    packed_prompts: list[str] = []

    def packed_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        user_msg = body["messages"][1]["content"]
        packed_prompts.append(user_msg)
        rows = [
            json.loads(line)
            for line in user_msg.split("TARGET ITEMS TO TRANSLATE:\n", 1)[1].splitlines()
            if line.strip()
        ]
        out_lines = [json.dumps({"id": r["id"], "text": f"Baris: {r['text']}"}) for r in rows]
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": "\n".join(out_lines)}}]
            },
        )

    async def run_packed() -> BatchTranslationResult:
        _, clk, slp = _instant_clock_and_sleep()
        async with AITranslator(
            AIProviderConfig(
                provider="deepseek", model_id="deepseek-chat", api_key=SecretStr("sk-pack-1")
            ),
            transport=httpx.MockTransport(packed_handler),
            sleep_fn=slp,
            clock=clk,
            max_batch_items=20,
        ) as tr:
            return await tr.translate_batch(micro_items)

    packed_res = asyncio.run(run_packed())
    assert len(packed_prompts) == 1
    assert '"scene":"Map001.json:ev1"' in packed_prompts[0]
    assert '"scene":"Map001.json:ev6"' in packed_prompts[0]
    assert "<prev_context>" not in packed_prompts[0]
    assert "<next_context>" not in packed_prompts[0]
    assert len(packed_res.results) == 12


def test_cross_file_micromap_packing_default_threshold_and_ctx_index_cache() -> None:
    cfg = AIProviderConfig(
        provider="deepseek", model_id="deepseek-chat", api_key=SecretStr("sk-micromap-1")
    )
    prompts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        user_msg = body["messages"][1]["content"]
        prompts.append(user_msg)
        rows = [
            json.loads(line)
            for line in user_msg.split("TARGET ITEMS TO TRANSLATE:\n", 1)[1].splitlines()
            if line.strip()
        ]
        out_lines = [json.dumps({"id": r["id"], "text": f"Terjemahan: {r['text']}"}) for r in rows]
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": "\n".join(out_lines)}}]
            },
        )

    # Map001 (3 items) + Map002 (4 items) + Map003 (6 items) are consecutive micro-maps (<=15).
    # Map004 has 14 + 2 = 16 items (> 15) so it must NOT pack with Map003.
    items: list[TranslationItem] = []
    for map_idx, count in ((1, 3), (2, 4), (3, 6)):
        for line in range(1, count + 1):
            items.append(
                TranslationItem(
                    unit_id=f"m{map_idx}_{line}",
                    file_name=f"Map00{map_idx}.json",
                    event_id="ev1",
                    speaker="Villager",
                    source_text=f"Map {map_idx} line {line}.",
                    bucket="DIALOGUE",
                )
            )
    for line in range(1, 15):
        items.append(
            TranslationItem(
                unit_id=f"m4_e1_{line}",
                file_name="Map004.json",
                event_id="ev1",
                speaker="Guard",
                source_text=f"Map 4 ev1 line {line}.",
                bucket="DIALOGUE",
            )
        )
    for line in range(1, 3):
        items.append(
            TranslationItem(
                unit_id=f"m4_e2_{line}",
                file_name="Map004.json",
                event_id="ev2",
                speaker="Elder",
                source_text=f"Map 4 ev2 line {line}.",
                bucket="DIALOGUE",
            )
        )

    async def run() -> tuple[BatchTranslationResult, AITranslator]:
        _, clk, slp = _instant_clock_and_sleep()
        tr = AITranslator(
            cfg,
            transport=httpx.MockTransport(handler),
            sleep_fn=slp,
            clock=clk,
            max_batch_items=20,
        )
        assert tr.micro_scene_max_items == 15
        try:
            res = await tr.translate_batch(items)
            # Verify _cached_ctx_index caches ctx_pos_by_id across repeated calls with same list.
            pending = list(range(len(items)))
            tr._build_scene_batches(items, pending, effective_max_items=20, context_items=items)
            cached_first = tr._cached_ctx_index
            assert cached_first is not None
            first_map = cached_first[4]
            tr._build_scene_batches(items, pending, effective_max_items=20, context_items=items)
            assert tr._cached_ctx_index is not None
            assert tr._cached_ctx_index[4] is first_map
            # Different context_items list refreshes cache safely.
            alt_ctx = list(reversed(items))
            tr._build_scene_batches(items, pending, effective_max_items=20, context_items=alt_ctx)
            assert tr._cached_ctx_index[4] is not first_map
            assert tr._cached_ctx_index[4][alt_ctx[0].unit_id] == 0
            return res, tr
        finally:
            await tr.aclose()

    res, _ = asyncio.run(run())
    assert len(res.results) == 29
    assert len(prompts) == 2
    assert '"scene":"Map001.json:ev1"' in prompts[0]
    assert '"scene":"Map002.json:ev1"' in prompts[0]
    assert '"scene":"Map003.json:ev1"' in prompts[0]
    assert "Map004.json" not in prompts[0]
    assert "<prev_context>" not in prompts[0]
    assert "<next_context>" not in prompts[0]
    assert '"scene":"Map004.json:ev1"' in prompts[1]
    assert '"scene":"Map004.json:ev2"' in prompts[1]


def test_translation_items_from_parsed_inverted_index_equivalence_and_speed(
    tmp_path: Path,
) -> None:
    import re
    import time

    from lokarpg.core.models import (
        FontInfo,
        LogicScanReport,
        PluginFlags,
        ProjectProfile,
    )
    from lokarpg.core.shield import (
        collect_actor_shield_terms,
        collect_safe_speaker_names,
        collect_shield_terms,
    )

    def brute_force_protected_terms(
        parsed_obj: ParsedProject,
        db_obj: DatabaseTerms,
    ) -> dict[str, tuple[str, ...]]:
        all_terms = collect_shield_terms(db_obj)
        actor_terms = collect_actor_shield_terms(db_obj)
        npc_terms = collect_safe_speaker_names(
            parsed_obj.units,
            exclude_terms=(*all_terms, *actor_terms),
        )
        t_pats = []
        for term in all_terms:
            left = r"(?<!\w)" if term[0].isalnum() or term[0] == "_" else ""
            right = r"(?!\w)" if term[-1].isalnum() or term[-1] == "_" else ""
            t_pats.append((term, re.compile(f"{left}{re.escape(term)}{right}", re.IGNORECASE)))
        a_pats = []
        for term in (*actor_terms, *npc_terms):
            left = r"(?<!\w)" if term[0].isalnum() or term[0] == "_" else ""
            right = r"(?!\w)" if term[-1].isalnum() or term[-1] == "_" else ""
            a_pats.append(
                (
                    term,
                    re.compile(f"{left}{re.escape(term)}{right}"),
                    re.compile(f"{left}{re.escape(term.upper())}{right}"),
                )
            )
        expected: dict[str, tuple[str, ...]] = {}
        for unit in parsed_obj.units:
            if unit.protected_logic or unit.unsupported:
                continue
            matched = {term for term, pat in t_pats if pat.search(unit.source_text) is not None}
            is_upper = unit.source_text.isupper()
            for term, exact_pat, upper_pat in a_pats:
                if exact_pat.search(unit.source_text) is not None or (
                    is_upper and upper_pat.search(unit.source_text) is not None
                ):
                    matched.add(term)
            expected[unit.unit_id] = tuple(sorted(matched, key=lambda t: (-len(t), t)))
        return expected

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    synthetic_items = [
        "Fire",
        "Sword",
        "Fire Sword",
        "Iron Shield",
        "HP-Up",
        "King's Blade",
        "C++",
        "++C",
        "[Key]",
        "(Secret)",
        "Dr. Vance",
        "Item #1",
        "***",
        "A_B",
        "Silver-Key",
        "Münster",
        *(f"Artifact_{i}" for i in range(250)),
        *(f"Ancient Relic {i}" for i in range(250)),
    ]
    db = DatabaseTerms(
        terms_by_table={
            "Actors": ("Aldric", "Jean-Luc", "Kael_9", "Élodie"),
            "Items": tuple(synthetic_items),
        },
        protected_terms=frozenset(synthetic_items + ["Aldric", "Jean-Luc", "Kael_9", "Élodie"]),
    )
    profile = ProjectProfile(
        project_root=tmp_path,
        app_root=tmp_path,
        data_dir=data_dir,
        game_title="Equivalence Test",
        plugins=PluginFlags(),
        font=FontInfo(),
        database=db,
    )

    edge_sentences = [
        r"\C[2]Fire Sword\C[0] beats Iron Shield and Fire!",
        r"\n<Aldric>Give King's Blade and HP-Up to Jean-Luc or Dr. Vance.",
        "HOLD ON, ALDRIC AND JEAN-LUC! USE ARTIFACT_5 NOW!",
        "aldric said lowercase should not match exact actor, only Fire sword.",
        "Try C++ and ++C with [Key], (Secret), Item #1, ***, A_B, and X_A_B!",
        "Wait at Silver-Key gate near Münster with Élodie and Kael_9.",
        "Elena: Good morning!",
        "Elena: Check the harbor for Ancient Relic 12 and Artifact_12.",
        "Look at ſword or İstanbul if unicode quirks happen.",
    ]
    units: list[TextUnit] = []
    for idx in range(2000):
        base = edge_sentences[idx % len(edge_sentences)]
        extra = f" Also check Artifact_{idx % 250} and Ancient Relic {idx % 250}."
        text = base if idx < len(edge_sentences) else f"{base}{extra}"
        units.append(
            TextUnit(
                unit_id=f"u_{idx}",
                file_name="Map001.json",
                bucket="DIALOGUE",
                source_text=text,
                speaker="Elena" if idx in (6, 7) else "NARRATOR",
                location=f"e{idx}",
            )
        )
    parsed = ParsedProject(profile=profile, logic_scan=LogicScanReport(), units=tuple(units))

    expected = brute_force_protected_terms(parsed, db)
    t0 = time.perf_counter()
    actual_items = translation_items_from_parsed(parsed)
    elapsed = time.perf_counter() - t0

    assert len(actual_items) == len(expected)
    for item in actual_items:
        assert item.protected_terms == expected[item.unit_id], f"Mismatch on {item.unit_id}"
    assert elapsed < 1.0


def test_ai_concurrent_batch_402_drains_siblings_without_cache_writer_race(
    tmp_path: Path,
) -> None:
    from lokarpg.translators.base import PauseableBackendError

    db_path = tmp_path / "concurrent_402.db"
    cfg = AIProviderConfig(
        provider="deepseek",
        model_id="deepseek-chat",
        api_key=SecretStr("sk-concurrent-402"),
    )
    items = [
        TranslationItem(
            unit_id="b1_1",
            file_name="Map001.json",
            event_id="ev1",
            speaker="Aldric",
            source_text="Batch one line.",
            bucket="DIALOGUE",
        ),
        TranslationItem(
            unit_id="b2_1",
            file_name="Map002.json",
            event_id="ev1",
            speaker="Lyra",
            source_text="Batch two line.",
            bucket="DIALOGUE",
        ),
    ]

    async def run() -> tuple[list[dict[str, Any]], bool]:
        loop = asyncio.get_running_loop()
        loop_errors: list[dict[str, Any]] = []
        orig_handler = loop.get_exception_handler()
        loop.set_exception_handler(lambda _lp, ctx: loop_errors.append(ctx))

        batch2_started = asyncio.Event()
        batch2_done = asyncio.Event()
        batch2_settled = False

        class _ConcurrentTransport(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                nonlocal batch2_settled
                body = json.loads(request.content.decode("utf-8"))
                user_msg = body["messages"][1]["content"]
                if "Batch one line." in user_msg:
                    await batch2_started.wait()
                    return httpx.Response(
                        402,
                        json={"error": {"message": "Insufficient credit"}},
                    )
                batch2_started.set()
                try:
                    await asyncio.sleep(0.03)
                    return httpx.Response(
                        200,
                        json={
                            "choices": [
                                {
                                    "finish_reason": "stop",
                                    "message": {
                                        "content": json.dumps({"id": 0, "text": "Baris dua."})
                                    },
                                }
                            ]
                        },
                    )
                finally:
                    batch2_settled = True
                    batch2_done.set()

        try:
            with TranslationCache(db_path) as cache:
                async with AITranslator(
                    cfg,
                    cache=cache,
                    transport=_ConcurrentTransport(),
                    pack_micro_scenes=False,
                    sleep_fn=lambda _sec: asyncio.sleep(0),
                ) as tr:
                    with pytest.raises(PauseableBackendError):
                        await tr.translate_batch(items)
                    settled_immediately = batch2_settled
                    await async_wait_until(
                        batch2_done.is_set,
                        timeout=10.0,
                        interval=0.01,
                        message="Sibling batch 2 did not settle after 402",
                    )
            return loop_errors, settled_immediately
        finally:
            loop.set_exception_handler(orig_handler)

    loop_errors, settled_immediately = asyncio.run(run())
    assert settled_immediately is True
    assert loop_errors == []


def test_translation_items_from_parsed_bracket_and_unicode_prefilter_speed(
    tmp_path: Path,
) -> None:
    import time

    from lokarpg.core.models import (
        DatabaseTerms,
        FontInfo,
        LogicScanReport,
        ParsedProject,
        PluginFlags,
        ProjectProfile,
        TextUnit,
    )

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    bracket_terms = [f"[Material] Alloy_{i}" for i in range(250)]
    unicode_terms = [f"Quest_{i}_Ärger" for i in range(250)]
    overlap_terms = ["[Tag] Ember", "Ember", "[Tag]"]
    all_items = [*bracket_terms, *unicode_terms, *overlap_terms]
    db = DatabaseTerms(
        terms_by_table={"Actors": ("Élodie",), "Items": tuple(all_items)},
        protected_terms=frozenset([*all_items, "Élodie"]),
    )
    profile = ProjectProfile(
        project_root=tmp_path,
        app_root=tmp_path,
        data_dir=data_dir,
        game_title="Fallback Prefilter Test",
        plugins=PluginFlags(),
        font=FontInfo(),
        database=db,
    )
    units = [
        TextUnit(
            unit_id=f"u_{idx}",
            file_name="Map001.json",
            bucket="DIALOGUE",
            source_text=(
                "Bring [Tag] Ember and [Material] Alloy_12 to Élodie!"
                if idx % 200 == 0
                else (
                    "Check Quest_7_Ärger in the town square."
                    if idx % 200 == 1
                    else f"Ordinary English dialogue line {idx} with no protected terms."
                )
            ),
            speaker="NARRATOR",
            location=f"e{idx}",
        )
        for idx in range(2000)
    ]
    parsed = ParsedProject(profile=profile, logic_scan=LogicScanReport(), units=tuple(units))

    t0 = time.perf_counter()
    built = translation_items_from_parsed(parsed)
    elapsed = time.perf_counter() - t0

    assert len(built) == 2000
    assert built[0].protected_terms == (
        "[Material] Alloy_12",
        "[Tag] Ember",
        "Élodie",
        "Ember",
        "[Tag]",
    )
    assert built[1].protected_terms == ("Quest_7_Ärger",)
    assert built[2].protected_terms == ()
    assert elapsed < 0.35


def _make_645_glossary_profile() -> GameStyleProfile:
    glossary: dict[str, GlossaryTerm] = {
        "Ash": GlossaryTerm(target="Ash", mode="keep", category="Actors"),
        "Mana Crystal": GlossaryTerm(target="Mana Crystal", mode="keep", category="Items"),
        "Fire Sword": GlossaryTerm(target="Pedang Api", mode="translate", category="Items"),
        "Élodie": GlossaryTerm(target="Élodie", mode="keep", category="Actors"),
        "Münster": GlossaryTerm(target="Münster", mode="keep", category="MapInfos"),
        "Café Royal": GlossaryTerm(target="Kafe Kerajaan", mode="translate", category="MapInfos"),
        "Quest_7_Ärger": GlossaryTerm(target="Quest_7_Ärger", mode="keep", category="Items"),
        "[Tag] Ember": GlossaryTerm(target="[Tag] Ember", mode="keep", category="Items"),
        "[Material] Alloy_12": GlossaryTerm(target="Aloi 12", mode="translate", category="Items"),
        "Dr. Vance": GlossaryTerm(target="Dr. Vance", mode="keep", category="Actors"),
        "King's Blade": GlossaryTerm(target="Pedang Raja", mode="translate", category="Items"),
        "C++": GlossaryTerm(target="C++", mode="keep", category="Skills"),
        "++C": GlossaryTerm(target="++C", mode="keep", category="Skills"),
        "HP-Up": GlossaryTerm(target="Tambah HP", mode="translate", category="Skills"),
        "***": GlossaryTerm(target="***", mode="keep", category="Items"),
        "ſword": GlossaryTerm(target="ſword", mode="keep", category="Items"),
        "Sword": GlossaryTerm(target="Sword", mode="keep", category="Items"),
        "İstanbul": GlossaryTerm(target="İstanbul", mode="keep", category="MapInfos"),
        "ẞ": GlossaryTerm(target="ẞ", mode="keep", category="Items"),
        "Σ": GlossaryTerm(target="Σ", mode="keep", category="Items"),
        "Star": GlossaryTerm(target="Star", mode="keep", category="Actors"),
        "Candy": GlossaryTerm(target="Candy", mode="keep", category="Items"),
        "HP": GlossaryTerm(target="HP", mode="keep", category="Skills"),
        "c": GlossaryTerm(target="c", mode="keep", category=""),
        "WordWrap": GlossaryTerm(target="WordWrap", mode="keep", category=""),
        "   ": GlossaryTerm(target="blank", mode="keep", category=""),
    }
    for idx in range(310):
        glossary[f"Artifact_{idx}"] = GlossaryTerm(
            target=f"Artifact_{idx}", mode="keep", category="Items"
        )
    for idx in range(309):
        glossary[f"Ancient Relic {idx}"] = GlossaryTerm(
            target=f"Relik Kuno {idx}", mode="translate", category="Items"
        )
    assert len(glossary) == 645

    pronouns = {
        f"Speaker_{idx}": PronounRule(
            self_pronoun="aku",
            other_pronoun="kamu",
            tone="casual",
            addressee_overrides={
                "King": DirectedPronounRule(
                    self_pronoun="hamba", other_pronoun="Paduka", tone="royal"
                )
            },
        )
        for idx in range(12)
    }
    return GameStyleProfile(
        game_title="Chronicles of Eldoria",
        genre_and_tone="Classic fantasy RPG",
        default_casualness_tier="tier_2_santai_natural",
        genre_guard="Avoid modern slang.",
        pronoun_matrix=pronouns,
        glossary=glossary,
    )


def _make_160_glossary_test_items() -> list[TranslationItem]:
    templates = [
        r"\C[2]\N[1] Did you hear that crash near Ash's Mana Crystal?<br><WordWrap>",
        r"\C[1]Bring Fire Sword and King's Blade to Élodie in Münster!",
        "Check [Tag] Ember, [Material] Alloy_12, and Café Royal with Dr. Vance.",
        "Use C++ and ++C for HP-Up ***, plus Quest_7_Ärger!",
        "Look at ſword, istanbul, ß, ς and check Star, Candy, and HP before leaving.",
        "HOLD ON, ASH! GRAB ANCIENT RELIC 12 AND ARTIFACT_12 NOW!",
        "Nothing special in this ordinary tavern conversation at all.",
        "Meet me at the eastern gate before sunset if(s[1]) en(v[2]) ready.",
    ]
    items: list[TranslationItem] = []
    for idx in range(160):
        base = templates[idx % len(templates)]
        extra = f" Also inspect Artifact_{idx % 310} and Ancient Relic {idx % 309}."
        text = base if idx < len(templates) else f"{base}{extra}"
        items.append(
            TranslationItem(
                unit_id=f"u_{idx}",
                file_name=f"Map{(idx // 20) + 1:03d}.json",
                event_id=f"ev{(idx // 5) + 1}",
                speaker="Speaker_0" if idx % 2 == 0 else "Villager",
                addressee="King" if idx % 10 == 0 else None,
                source_text=text,
                bucket="DIALOGUE",
                protected_terms=("Fire Sword", "Ash", "Candy", "HP"),
            )
        )
    return items


def test_filter_batch_glossary_and_effective_terms_645_equivalence_and_speed() -> None:
    import re
    import time

    from lokarpg.core.shield import (
        STAT_ACRONYMS,
        is_common_english_term,
        normalize_for_translation,
        tokenize_mv_escapes,
    )
    from lokarpg.translators.ai_translator import _effective_protected_terms

    def compile_brute_filter(
        glossary: dict[str, GlossaryTerm],
    ) -> list[tuple[str, GlossaryTerm, re.Pattern[str]]]:
        compiled: list[tuple[str, GlossaryTerm, re.Pattern[str]]] = []
        for term, entry in glossary.items():
            cleaned = term.strip()
            if not cleaned:
                continue
            left = r"(?<!\w)" if cleaned[0].isalnum() or cleaned[0] == "_" else ""
            right = r"(?!\w)" if cleaned[-1].isalnum() or cleaned[-1] == "_" else ""
            compiled.append(
                (term, entry, re.compile(f"{left}{re.escape(cleaned)}{right}", re.IGNORECASE))
            )
        return compiled

    def brute_filter(
        compiled: list[tuple[str, GlossaryTerm, re.Pattern[str]]],
        texts: list[str],
    ) -> dict[str, GlossaryTerm]:
        spans = [
            tok.raw for text in texts for tok in tokenize_mv_escapes(text) if tok.kind == "TEXT"
        ]
        if not spans:
            return {}
        haystack = "\n".join(spans)
        return {term: entry for term, entry, pat in compiled if pat.search(haystack) is not None}

    def brute_effective_terms(
        item: TranslationItem,
        profile: GameStyleProfile,
        compiled: list[tuple[str, GlossaryTerm, re.Pattern[str]]],
        normalized_body: str,
    ) -> tuple[str, ...]:
        terms = {
            t.strip()
            for t in item.protected_terms
            if t.strip()
            and t.strip().upper() not in STAT_ACRONYMS
            and not is_common_english_term(t)
        }
        lower_glossary = {k.strip().lower(): (k.strip(), v) for k, v in profile.glossary.items()}
        filtered = {
            t
            for t in terms
            if not (
                (ent := lower_glossary.get(t.lower())) is not None and ent[1].mode == "translate"
            )
        }
        active = brute_filter(compiled, [normalized_body])
        for term, entry in active.items():
            cleaned = term.strip()
            if (
                cleaned
                and entry.mode == "keep"
                and cleaned.upper() not in STAT_ACRONYMS
                and (is_exempt_keep_category(entry.category) or not is_common_english_term(cleaned))
            ):
                filtered.add(cleaned)
        return tuple(sorted(filtered, key=lambda t: (-len(t), t)))

    profile = _make_645_glossary_profile()
    brute_compiled = compile_brute_filter(profile.glossary)
    items = _make_160_glossary_test_items()
    normalized_bodies = [normalize_for_translation(it.source_text).normalized_body for it in items]

    # Equivalence checks: 0 mismatches vs brute-force across all 160 units and 8 batches.
    for item, body in zip(items, normalized_bodies):
        actual_glossary = filter_batch_glossary(profile.glossary, [body])
        expected_glossary = brute_filter(brute_compiled, [body])
        assert list(actual_glossary.keys()) == list(expected_glossary.keys())
        assert actual_glossary == expected_glossary

        actual_eff = _effective_protected_terms(item, profile, body)
        expected_eff = brute_effective_terms(item, profile, brute_compiled, body)
        assert actual_eff == expected_eff

    for start in range(0, len(normalized_bodies), 20):
        chunk = normalized_bodies[start : start + 20]
        actual_chunk = filter_batch_glossary(profile.glossary, chunk)
        expected_chunk = brute_filter(brute_compiled, chunk)
        assert list(actual_chunk.keys()) == list(expected_chunk.keys())
        assert actual_chunk == expected_chunk

    # Empty inputs, whitespace-padded keys, case collisions, and extra Unicode re.I pairs.
    assert filter_batch_glossary({}, ["Ash"]) == {}
    assert filter_batch_glossary(profile.glossary, []) == {}
    edge_glossary = {
        "  Ash  ": GlossaryTerm(target="Ash", mode="keep", category="Actors"),
        "ash": GlossaryTerm(target="Abu", mode="translate", category="Items"),
        "teﬅ": GlossaryTerm(target="teﬅ", mode="keep", category="Items"),
        "\u0390": GlossaryTerm(target="\u0390", mode="keep", category="Items"),
        "\u03b0": GlossaryTerm(target="\u03b0", mode="keep", category="Items"),
        "\u0345": GlossaryTerm(target="\u0345", mode="keep", category="Items"),
        "a\u0345": GlossaryTerm(target="a\u0345", mode="keep", category="Items"),
        "ι": GlossaryTerm(target="ι", mode="keep", category="Items"),
    }
    edge_compiled = compile_brute_filter(edge_glossary)
    for probe in [
        "Ash spoke to ash.",
        "Run teﬆ and ΐ and ΰ now.",
        "Check x\u0345 and a\u0345x and \u0345 alone.",
    ]:
        assert filter_batch_glossary(edge_glossary, [probe]) == brute_filter(edge_compiled, [probe])

    # Concurrent calls and >8 glossary LRU eviction stay thread-safe and exact.
    from concurrent.futures import ThreadPoolExecutor

    extra_glossaries = [
        {**profile.glossary, f"LruTerm_{i}": GlossaryTerm(target=f"Lru_{i}", mode="keep")}
        for i in range(12)
    ]

    def check_lru(idx: int) -> tuple[str, dict[str, GlossaryTerm]]:
        g = extra_glossaries[idx % len(extra_glossaries)]
        key = f"LruTerm_{idx % len(extra_glossaries)}"
        return key, filter_batch_glossary(g, [f"Using {key} with Mana Crystal."])

    with ThreadPoolExecutor(max_workers=4) as pool:
        for key, res in pool.map(check_lru, range(36)):
            assert key in res and "Mana Crystal" in res

    # Direct dict mutation must not return stale cached results.
    mutable_glossary = dict(profile.glossary)
    assert "ZebraRune" not in filter_batch_glossary(mutable_glossary, ["Check ZebraRune now."])
    mutable_glossary["ZebraRune"] = GlossaryTerm(target="ZebraRune", mode="keep", category="Items")
    assert "ZebraRune" in filter_batch_glossary(mutable_glossary, ["Check ZebraRune now."])
    del mutable_glossary["ZebraRune"]
    assert "ZebraRune" not in filter_batch_glossary(mutable_glossary, ["Check ZebraRune now."])

    # Performance check: 160 units x 645 glossary entries must complete in < 0.5s on Windows.
    t0 = time.perf_counter()
    for body in normalized_bodies:
        filter_batch_glossary(profile.glossary, [body])
    filter_elapsed = time.perf_counter() - t0

    t1 = time.perf_counter()
    for item, body in zip(items, normalized_bodies):
        _effective_protected_terms(item, profile, body)
    eff_elapsed = time.perf_counter() - t1

    assert filter_elapsed < 0.5, (
        f"filter_batch_glossary 160 units x 645 took {filter_elapsed:.4f}s (expected < 0.5s)"
    )
    assert eff_elapsed < 0.5, (
        f"_effective_protected_terms 160 units x 645 took {eff_elapsed:.4f}s (expected < 0.5s)"
    )


def test_style_profile_hash_memoization_and_build_key_7196_speed() -> None:
    from lokarpg.core.models import canonical_json_sha256

    profile = _make_645_glossary_profile()
    expected_glossary_h = canonical_json_sha256(
        {k: v.model_dump(mode="json") for k, v in sorted(profile.glossary.items())}
    )
    expected_pronoun_h = canonical_json_sha256(
        {k: v.model_dump(mode="json") for k, v in sorted(profile.pronoun_matrix.items())}
    )
    expected_style_h = canonical_json_sha256(
        {
            "version": profile.version,
            "game_title": profile.game_title,
            "genre_and_tone": profile.genre_and_tone,
            "genre_guard": profile.genre_guard,
        }
    )

    assert profile.glossary_hash() == expected_glossary_h
    assert profile.pronoun_matrix_hash() == expected_pronoun_h
    assert profile.style_guide_hash() == expected_style_h

    # Equality and JSON serialization must remain identical after computing hashes.
    reloaded = GameStyleProfile.from_json(profile.to_json())
    assert reloaded == profile

    # model_copy updates must invalidate memoized hashes.
    edited_glossary = profile.model_copy(
        update={
            "glossary": {
                **profile.glossary,
                "NewRelic": GlossaryTerm(target="Relik Baru", mode="translate"),
            }
        }
    )
    assert edited_glossary.glossary_hash() != profile.glossary_hash()
    assert edited_glossary.profile_hash() != profile.profile_hash()

    edited_pronouns = profile.model_copy(
        update={
            "pronoun_matrix": {
                **profile.pronoun_matrix,
                "Queen": PronounRule(self_pronoun="beta", other_pronoun="kamu", tone="regal"),
            }
        }
    )
    assert edited_pronouns.pronoun_matrix_hash() != profile.pronoun_matrix_hash()
    assert edited_pronouns.profile_hash() != profile.profile_hash()

    edited_style = profile.model_copy(update={"genre_guard": "Keep medieval diction."})
    assert edited_style.style_guide_hash() != profile.style_guide_hash()
    assert edited_style.profile_hash() != profile.profile_hash()

    cfg = AIProviderConfig(
        provider="gemini",
        model_id="gemini-2.5-flash",
        api_key=SecretStr("test-key-hash-speed"),
    )
    _, clock, sleep_fn = _instant_clock_and_sleep()
    tr_with_profile = AITranslator(cfg, style_profile=profile, sleep_fn=sleep_fn, clock=clock)
    tr_no_profile = AITranslator(cfg, style_profile=None, sleep_fn=sleep_fn, clock=clock)

    sample_items = [
        TranslationItem(
            unit_id=f"k_{i}",
            file_name="Map001.json",
            event_id="ev1",
            speaker="Speaker_0",
            addressee="King" if i % 5 == 0 else None,
            source_text=f"Dialogue line {i} with Mana Crystal.",
            bucket="DIALOGUE",
        )
        for i in range(7196)
    ]

    first_key = tr_with_profile._build_key(sample_items[0])
    assert first_key == build_cache_key(
        mode="ai_cerdas",
        provider=cfg.provider,
        model_id=cfg.model_id,
        prompt_ver=tr_with_profile.effective_prompt_ver,
        glossary_hash=expected_glossary_h,
        pronoun_matrix_hash=expected_pronoun_h,
        style_guide_hash=expected_style_h,
        speaker_id="Speaker_0->King",
        context_bucket="DIALOGUE",
        normalized_source=sample_items[0].source_text,
    )

    keys_with = [tr_with_profile._build_key(it) for it in sample_items]
    resolved_hashes = tr_with_profile._resolved_profile_hashes()
    for _ in sample_items:
        assert tr_with_profile._resolved_profile_hashes() == resolved_hashes

    keys_no = [tr_no_profile._build_key(it) for it in sample_items]
    assert len(keys_with) == len(keys_no) == 7196
    assert keys_with[0] != keys_no[0]
    assert resolved_hashes == (expected_glossary_h, expected_pronoun_h, expected_style_h)

    memo_baseline = (
        profile.glossary_hash(),
        profile.pronoun_matrix_hash(),
        profile.style_guide_hash(),
    )
    for _ in range(1000):
        assert (
            profile.glossary_hash(),
            profile.pronoun_matrix_hash(),
            profile.style_guide_hash(),
        ) == memo_baseline

    # In-place edits on profile mappings must invalidate profile hashes and translator state.
    mutable_prof = _make_645_glossary_profile()
    tr_mutable = AITranslator(cfg, style_profile=mutable_prof, sleep_fn=sleep_fn, clock=clock)
    orig_g_hash = mutable_prof.glossary_hash()
    orig_p_hash = mutable_prof.pronoun_matrix_hash()
    orig_key = tr_mutable._build_key(sample_items[0])
    mutable_prof.glossary["InPlaceRelic"] = GlossaryTerm(target="Relik", mode="translate")
    assert mutable_prof.glossary_hash() != orig_g_hash
    assert tr_mutable._build_key(sample_items[0]) != orig_key

    after_g_key = tr_mutable._build_key(sample_items[0])
    mutable_prof.pronoun_matrix["NewSpeaker"] = PronounRule(
        self_pronoun="aku", other_pronoun="kamu", tone="casual"
    )
    assert mutable_prof.pronoun_matrix_hash() != orig_p_hash
    assert tr_mutable._build_key(sample_items[0]) != after_g_key

    before_override_h = mutable_prof.pronoun_matrix_hash()
    mutable_prof.pronoun_matrix["Speaker_0"].addressee_overrides["Merchant"] = DirectedPronounRule(
        self_pronoun="saya", other_pronoun="Anda", tone="polite"
    )
    assert mutable_prof.pronoun_matrix_hash() != before_override_h

    # Weakref GC eviction must clean temporary profile entries from _PROFILE_HASH_CACHE.
    import gc

    from lokarpg.core.models import _PROFILE_HASH_CACHE

    gc.collect()
    baseline_cache_len = len(_PROFILE_HASH_CACHE)
    for i in range(50):
        tmp_prof = GameStyleProfile(genre_and_tone=f"Temp RPG {i}")
        _ = tmp_prof.glossary_hash()
        _ = tmp_prof.profile_hash()
    del tmp_prof
    gc.collect()
    assert len(_PROFILE_HASH_CACHE) <= baseline_cache_len

    # Reassigning style_profile on an existing translator must update keys.
    tr_with_profile.style_profile = edited_glossary
    assert tr_with_profile._build_key(sample_items[0]) != first_key


def test_ai_translator_translate_batch_160_units_645_glossary_end_to_end() -> None:
    import re
    import time

    profile = _make_645_glossary_profile()
    items = _make_160_glossary_test_items()
    seen_prompts: list[str] = []

    def _apply_mock_glossary(text: str) -> str:
        out = (
            text.replace("Fire Sword", "Pedang Api (Sword)")
            .replace("Café Royal", "Kafe Kerajaan")
            .replace("[Material] Alloy_12", "Aloi 12")
            .replace("King's Blade", "Pedang Raja")
            .replace("HP-Up", "Tambah HP")
        )
        return re.sub(r"(?i)Ancient Relic (\d+)", r"Relik Kuno \1", out)

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        user_msg = body["messages"][1]["content"]
        seen_prompts.append(user_msg)
        rows = [
            json.loads(line)
            for line in user_msg.split("TARGET ITEMS TO TRANSLATE:\n", 1)[1].splitlines()
            if line.strip()
        ]
        lines = [
            json.dumps(
                {"id": row["id"], "text": f"Terjemahan: {_apply_mock_glossary(row['text'])}"}
            )
            for row in rows
        ]
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": "\n".join(lines)}}]},
        )

    cfg = AIProviderConfig(
        provider="groq",
        model_id="openai/gpt-oss-20b",
        api_key=SecretStr("gsk-test-160-glossary-speed"),
    )
    _, clock, sleep_fn = _instant_clock_and_sleep()

    async def run(selected_profile: GameStyleProfile | None) -> BatchTranslationResult:
        async with AITranslator(
            cfg,
            style_profile=selected_profile,
            transport=httpx.MockTransport(handler),
            sleep_fn=sleep_fn,
            clock=clock,
        ) as translator:
            return await translator.translate_batch(items)

    t0 = time.perf_counter()
    res = asyncio.run(run(profile))
    elapsed_with = time.perf_counter() - t0

    t1 = time.perf_counter()
    baseline_res = asyncio.run(run(None))
    elapsed_without = time.perf_counter() - t1

    assert len(res.results) == len(baseline_res.results) == 160
    assert all(not r.quarantined for r in res.results)
    assert seen_prompts
    assert any('"Mana Crystal" => keep verbatim' in p for p in seen_prompts)
    assert any('"Fire Sword" => "Pedang Api"' in p for p in seen_prompts)
    assert all('"WordWrap"' not in p for p in seen_prompts)
    profile_overhead = elapsed_with - elapsed_without
    assert elapsed_with < 1.5, f"translate_batch 160 units x 645 glossary took {elapsed_with:.4f}s"
    assert profile_overhead < 0.3, (
        f"645-glossary translate_batch overhead was {profile_overhead:.4f}s"
    )


def test_ai_prompt_concrete_tags_no_wildcard_and_qa_tag_leak_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify concrete tag examples, no wildcard <N*>/<T*> hints, and qa_tag_leak QA retry."""
    import lokarpg.translators.ai_translator as ai_translator_mod
    from lokarpg.core.models import QAIssue
    from lokarpg.core.shield import normalize_for_translation, shield_text
    from lokarpg.translators.ai_translator import _QA_RETRY_CODES, _PreparedItem

    assert "qa_tag_leak" in _QA_RETRY_CODES

    cfg = AIProviderConfig(
        provider="deepseek",
        model_id="deepseek-chat",
        api_key=SecretStr("sk-tagleak-test-123456"),
    )
    translator = AITranslator(cfg, style_profile=_make_sample_profile())
    item = TranslationItem(
        unit_id="b1",
        source_text=r"\N[1] used Mana Crystal!",
        bucket="DIALOGUE",
        speaker="Aldric",
        protected_terms=("Mana Crystal",),
    )
    prep = _PreparedItem(
        index=0,
        item=item,
        state=normalize_for_translation(item.source_text),
        protected_terms=("Mana Crystal",),
    )
    payload = shield_text(
        prep.state.normalized_body,
        mode="ai",
        protected_terms=("Mana Crystal",),
        normalize=False,
    )

    for fmt in ("plain_text", "json_schema", "jsonl"):
        sys_prompt, _ = translator._build_prompts(
            [prep],
            [payload],
            fmt=fmt,
            prev_context=(),
            next_context=(),
        )
        for wildcard in ("<N*>", "<V*>", "<C*>", "<I*>", "<F*>", "<G*>", "<P*>", "<Y*>", "<T*>"):
            assert wildcard not in sys_prompt
        for concrete in ("<N1>", "<V1>", "<C1>", "<T0>"):
            assert concrete in sys_prompt
        lower_sys = sys_prompt.lower()
        assert "never alter" in lower_sys or "do not alter" in lower_sys
        assert "<...>" in sys_prompt

    # Verify qa_tag_leak triggers one QA retry with feedback when qa_retry_enabled=True.
    prompts_seen: list[str] = []
    qa_calls = 0

    def fake_check_unit_qa(
        unit: TextUnit,
        translated_text: str,
        **_kwargs: Any,
    ) -> list[QAIssue]:
        nonlocal qa_calls
        qa_calls += 1
        if qa_calls == 1:
            return [
                QAIssue.model_construct(
                    unit_id=unit.unit_id,
                    code="qa_tag_leak",
                    detail="Unexpected tag <T*Sword> leaked",
                )
            ]
        return []

    monkeypatch.setattr(ai_translator_mod, "check_unit_qa", fake_check_unit_qa)

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        user_msg = body["messages"][1]["content"]
        prompts_seen.append(user_msg)
        if len(prompts_seen) == 1:
            reply = json.dumps({"id": 0, "text": "Bawa pedang itu sekarang."})
        else:
            reply = json.dumps({"id": 0, "text": "Bawa pedangnya sekarang."})
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": reply}}]},
        )

    async def run_qa_retry() -> BatchTranslationResult:
        _, clk, slp = _instant_clock_and_sleep()
        async with AITranslator(
            cfg,
            style_profile=_make_sample_profile(),
            transport=httpx.MockTransport(handler),
            sleep_fn=slp,
            clock=clk,
            qa_retry_enabled=True,
        ) as tr:
            return await tr.translate_batch(
                [
                    TranslationItem(
                        unit_id="qa_leak_1",
                        source_text="Carry the sword now.",
                        bucket="DIALOGUE",
                    )
                ]
            )

    qa_res = asyncio.run(run_qa_retry())
    assert len(prompts_seen) == 2
    assert "[qa_tag_leak]" in prompts_seen[1]
    assert qa_res.stats["retries"] == 1
    assert qa_res.results[0].translated_text == "Bawa pedangnya sekarang."


def test_ai_prompt_preserves_currency_and_numbers() -> None:
    """Verify pragmatic rules keep currency symbols and numeric formats verbatim."""
    from lokarpg.translators.ai_translator import _INDONESIAN_PRAGMATIC_RULES

    low_rules = _INDONESIAN_PRAGMATIC_RULES.lower()
    assert "$100k -> 100 ribu dolar" not in low_rules
    assert "foreign money with currency" not in low_rules
    for symbol in ("£", "$", "€", "¥", "₩"):
        assert symbol in _INDONESIAN_PRAGMATIC_RULES
    assert "verbatim" in low_rules
    assert "poundsterling" in low_rules and "dolar" in low_rules


def test_ai_batch_speaker_pronouns_dedup_and_addressee_override() -> None:
    """Verify batch prompts emit deduplicated <speaker_pronouns> instead of per-row pronouns."""
    from lokarpg.core.shield import normalize_for_translation, shield_text
    from lokarpg.translators.ai_translator import _PreparedItem

    cfg = AIProviderConfig(
        provider="deepseek",
        model_id="deepseek-chat",
        api_key=SecretStr("sk-pronouns-test-123456"),
    )
    profile = _make_sample_profile()
    translator = AITranslator(cfg, style_profile=profile)

    raw_items = [
        TranslationItem(
            unit_id="p0",
            source_text="Let's go forward.",
            bucket="DIALOGUE",
            speaker="Aldric",
        ),
        TranslationItem(
            unit_id="p1",
            source_text="Check the stock.",
            bucket="DIALOGUE",
            speaker="Aldric",
            addressee="Merchant",
        ),
        TranslationItem(
            unit_id="p2",
            source_text="Your Majesty, report ready.",
            bucket="DIALOGUE",
            speaker="Aldric",
            addressee="King",
        ),
        TranslationItem(
            unit_id="p3",
            source_text="Awaiting orders, Majesty.",
            bucket="DIALOGUE",
            speaker="Aldric",
            addressee="King",
        ),
        TranslationItem(
            unit_id="p4",
            source_text="Welcome to the shop.",
            bucket="DIALOGUE",
            speaker="Shopkeeper",
        ),
        TranslationItem(
            unit_id="p5",
            source_text="Keep moving along.",
            bucket="DIALOGUE",
            speaker="Villager",
            speaker_style="gruff",
        ),
    ]
    preps = [
        _PreparedItem(index=i, item=it, state=normalize_for_translation(it.source_text))
        for i, it in enumerate(raw_items)
    ]
    payloads = [shield_text(p.state.normalized_body, mode="ai", normalize=False) for p in preps]

    for fmt in ("json_schema", "jsonl"):
        sys_prompt, user_prompt = translator._build_prompts(
            preps,
            payloads,
            fmt=fmt,
            prev_context=(),
            next_context=(),
        )
        assert "<speaker_pronouns>" in sys_prompt
        assert "<speaker_pronouns>\n" in user_prompt
        assert "\n</speaker_pronouns>" in user_prompt

        pronoun_block = user_prompt.split("<speaker_pronouns>\n", 1)[1].split(
            "\n</speaker_pronouns>", 1
        )[0]
        pronoun_map = json.loads(pronoun_block)
        assert set(pronoun_map.keys()) == {"Aldric", "Aldric->King", "Shopkeeper"}
        assert pronoun_map["Aldric"]["self"] == "aku"
        assert pronoun_map["Aldric->King"]["other"] == "Paduka"
        assert pronoun_map["Shopkeeper"]["self"] == "saya"

        rows = [
            json.loads(line)
            for line in user_prompt.split("TARGET ITEMS TO TRANSLATE:\n", 1)[1].splitlines()
            if line.strip()
        ]
        assert len(rows) == 6
        assert all("pronouns" not in r for r in rows)
        assert rows[5].get("style") == "gruff"
        assert all("style" not in r for r in rows[:5])

    # When no speaker resolves in pronoun_matrix, <speaker_pronouns> must be omitted.
    unmapped_prep = [preps[5]]
    unmapped_payload = [payloads[5]]
    _, unmapped_user = translator._build_prompts(
        unmapped_prep,
        unmapped_payload,
        fmt="jsonl",
        prev_context=(),
        next_context=(),
    )
    assert "<speaker_pronouns>" not in unmapped_user


def test_ai_tail_grace_absorption_and_guards() -> None:
    """Verify +3 tail-grace absorption for oversized scenes and micro-scene chains."""
    cfg = AIProviderConfig(
        provider="deepseek",
        model_id="deepseek-chat",
        api_key=SecretStr("sk-tailgrace-test-123456"),
    )
    tr = AITranslator(cfg, max_batch_tokens=2000)
    assert tr.max_batch_items == 20

    def make_scene_items(
        count: int, *, prefix: str = "s", text: str = "Short line."
    ) -> list[TranslationItem]:
        return [
            TranslationItem(
                unit_id=f"{prefix}_{i}",
                file_name="Map001.json",
                event_id="ev1",
                speaker="Aldric",
                source_text=f"{text} ({i})",
                bucket="DIALOGUE",
            )
            for i in range(count)
        ]

    # Oversized scene: 23 -> [23]; 24 -> [20, 4]; 43 -> [20, 23]; 44 -> [20, 20, 4].
    for total, expected_sizes in (
        (21, [21]),
        (23, [23]),
        (24, [20, 4]),
        (43, [20, 23]),
        (44, [20, 20, 4]),
    ):
        items = make_scene_items(total, prefix=f"t{total}")
        batches = tr._build_scene_batches(items, list(range(total)), effective_max_items=20)
        assert [len(b.indices) for b in batches] == expected_sizes

    # Token limit prevents tail-grace absorption when combined tokens exceed max_batch_tokens.
    tr_tight_tok = AITranslator(cfg, max_batch_tokens=150)
    long_tail_text = (
        "This is a deliberately longer trailing dialogue line describing the royal "
        "courtyard banner, stone lanterns, and evening patrol route across Silverbrook "
        "before midnight arrives."
    )
    tight_items = make_scene_items(20, prefix="tok_head", text="Short line.") + make_scene_items(
        3,
        prefix="tok_tail",
        text=long_tail_text,
    )
    tight_batches = tr_tight_tok._build_scene_batches(
        tight_items, list(range(23)), effective_max_items=20
    )
    assert [len(b.indices) for b in tight_batches] == [20, 3]

    # Packable micro-scene chains absorb 1-3 item tails up to +3: 12+8+2->[22], 12+8+4->[20,4].
    def make_micro(file_name: str, ev: str, count: int) -> list[TranslationItem]:
        return [
            TranslationItem(
                unit_id=f"{file_name}_{ev}_{i}",
                file_name=file_name,
                event_id=ev,
                speaker="Villager",
                source_text=f"Line {i}.",
                bucket="DIALOGUE",
            )
            for i in range(count)
        ]

    chain_absorb = (
        make_micro("Map001.json", "ev1", 12)
        + make_micro("Map001.json", "ev2", 8)
        + make_micro("Map001.json", "ev3", 2)
    )
    b_absorb = tr._build_scene_batches(
        chain_absorb, list(range(len(chain_absorb))), effective_max_items=20
    )
    assert [len(b.indices) for b in b_absorb] == [22]

    chain_no_4 = (
        make_micro("Map001.json", "ev1", 12)
        + make_micro("Map001.json", "ev2", 8)
        + make_micro("Map001.json", "ev3", 4)
    )
    b_no_4 = tr._build_scene_batches(
        chain_no_4, list(range(len(chain_no_4))), effective_max_items=20
    )
    assert [len(b.indices) for b in b_no_4] == [20, 4]

    chain_cap_23 = (
        make_micro("Map001.json", "ev1", 12)
        + make_micro("Map001.json", "ev2", 8)
        + make_micro("Map001.json", "ev3", 2)
        + make_micro("Map001.json", "ev4", 2)
    )
    b_cap_23 = tr._build_scene_batches(
        chain_cap_23, list(range(len(chain_cap_23))), effective_max_items=20
    )
    assert [len(b.indices) for b in b_cap_23] == [22, 2]

    # Cross-file micro-map chain: 12 + 8 + 3 -> [23].
    cross_maps = (
        make_micro("Map001.json", "ev1", 12)
        + make_micro("Map002.json", "ev1", 8)
        + make_micro("Map003.json", "ev1", 3)
    )
    b_cross = tr._build_scene_batches(
        cross_maps, list(range(len(cross_maps))), effective_max_items=20
    )
    assert [len(b.indices) for b in b_cross] == [23]

    # Micro-scene chain respects max_batch_tokens on tail-grace absorption.
    tight_micro = (
        make_micro("Map001.json", "ev1", 12)
        + make_micro("Map001.json", "ev2", 8)
        + [
            TranslationItem(
                unit_id=f"Map001.json_ev3_{i}",
                file_name="Map001.json",
                event_id="ev3",
                speaker="Villager",
                source_text=long_tail_text,
                bucket="DIALOGUE",
            )
            for i in range(3)
        ]
    )
    b_tight_micro = tr_tight_tok._build_scene_batches(
        tight_micro, list(range(len(tight_micro))), effective_max_items=20
    )
    assert [len(b.indices) for b in b_tight_micro] == [20, 3]

    # plain_text (effective_max_items <= 1) MUST NEVER merge.
    plain_items = make_scene_items(3, prefix="pl")
    b_plain = tr._build_scene_batches(plain_items, [0, 1, 2], effective_max_items=1)
    assert [len(b.indices) for b in b_plain] == [1, 1, 1]
    plain_micro = (
        make_micro("Map001.json", "ev1", 1)
        + make_micro("Map001.json", "ev2", 1)
        + make_micro("Map001.json", "ev3", 1)
    )
    b_plain_micro = tr._build_scene_batches(plain_micro, [0, 1, 2], effective_max_items=1)
    assert [len(b.indices) for b in b_plain_micro] == [1, 1, 1]


def test_ai_strict_thinking_allowlist_and_400_session_fallback() -> None:
    """Verify strict thinking allowlists and 1x per-model HTTP 400 auto-fallback."""
    from lokarpg.translators.ai_client import clear_thinking_param_unsupported_cache

    clear_thinking_param_unsupported_cache()
    try:
        # 1. Gemini allowlist matrix.
        gemini_expected: dict[str, dict[str, Any] | None] = {
            "gemini-2.5-flash": {"thinkingBudget": 0},
            "gemini-2.5-flash-lite": {"thinkingBudget": 0},
            "gemini-2.5-pro": None,
            "gemini-3.5-flash-lite": {"thinkingLevel": "minimal"},
            "gemini-3.1-flash-lite": {"thinkingLevel": "minimal"},
            "gemini-3.6-flash": {"thinkingLevel": "minimal"},
            "gemini-3-flash": {"thinkingLevel": "minimal"},
            "gemini-3.8-flash": {"thinkingLevel": "minimal"},
            "gemini-4.0-flash": {"thinkingLevel": "minimal"},
            "gemma-4-31b-it": None,
        }
        for model_id, expected_tc in gemini_expected.items():
            c = AIClient(
                AIProviderConfig(
                    provider="gemini", model_id=model_id, api_key=SecretStr("AIzaTest123")
                )
            )
            _, _, body = c._build_request(
                system_prompt="s",
                user_prompt="u",
                stage="translator",
                json_schema=None,
                schema_name="batch",
            )
            assert body.get("generationConfig", {}).get("thinkingConfig") == expected_tc, model_id

        # 2. OpenRouter + Groq + other OpenAI-compat allowlist matrix.
        or_expected: dict[str, tuple[str | None, dict[str, Any] | None]] = {
            "qwen/qwen3-32b": ("reasoning", {"enabled": False}),
            "qwen/qwen3-235b-a22b:free": ("reasoning", {"enabled": False}),
            "google/gemini-2.5-flash-lite": ("reasoning", {"enabled": False}),
            "google/gemini-2.5-flash": ("reasoning", {"enabled": False}),
            "google/gemini-3.5-flash-lite": ("reasoning", {"enabled": False}),
            "google/gemma-4-26b-a4b-it:free": ("reasoning", {"enabled": False}),
            "tencent/hy4-flash:free": ("reasoning", {"enabled": False}),
            "deepseek/deepseek-v4-flash-0731": ("reasoning", {"enabled": False}),
            "openrouter/free": (None, None),
            "mistralai/mistral-small-3.2-24b-instruct": (None, None),
            "google/gemini-2.5-pro": (None, None),
        }
        for model_id, (expected_key, expected_val) in or_expected.items():
            c = AIClient(
                AIProviderConfig(
                    provider="openrouter", model_id=model_id, api_key=SecretStr("sk-or-123")
                )
            )
            _, _, body = c._build_request(
                system_prompt="s",
                user_prompt="u",
                stage="translator",
                json_schema=None,
                schema_name="batch",
            )
            if expected_key is None:
                assert "reasoning" not in body and "thinking" not in body, model_id
            else:
                assert body.get(expected_key) == expected_val, model_id

        groq_expected: dict[str, tuple[str | None, str | None]] = {
            "qwen/qwen3.8-27b": ("reasoning_effort", "none"),
            "openai/gpt-oss-120b": ("reasoning_effort", "low"),
            "llama-3.3-70b-versatile": (None, None),
        }
        for model_id, (expected_key, expected_val) in groq_expected.items():
            c = AIClient(
                AIProviderConfig(
                    provider="groq", model_id=model_id, api_key=SecretStr("gsk-test-123")
                )
            )
            _, _, body = c._build_request(
                system_prompt="s",
                user_prompt="u",
                stage="translator",
                json_schema=None,
                schema_name="batch",
            )
            if expected_key is None:
                assert "reasoning_effort" not in body and "reasoning" not in body, model_id
            else:
                assert body.get(expected_key) == expected_val, model_id

        # Arbitrary openai_compat models do NOT receive generic reasoning/thinking params.
        for prov, model_id in (
            ("openai_compat", "gpt-6.1-terra"),
            ("openai_compat", "qwen/qwen3-32b"),
        ):
            c = AIClient(
                AIProviderConfig(
                    provider=prov,  # type: ignore[arg-type]
                    model_id=model_id,
                    api_key=SecretStr("sk-other-123"),
                )
            )
            _, _, body = c._build_request(
                system_prompt="s",
                user_prompt="u",
                stage="translator",
                json_schema=None,
                schema_name="batch",
            )
            assert (
                "reasoning" not in body
                and "thinking" not in body
                and "reasoning_effort" not in body
            ), (prov, model_id)

        # 3. 1x Session Auto-Fallback on HTTP 400 (Gemini thinkingConfig rejected).
        gem_seen_bodies: list[dict[str, Any]] = []

        def gem_400_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            gem_seen_bodies.append(body)
            if "thinkingConfig" in body.get("generationConfig", {}):
                return httpx.Response(
                    400,
                    json={
                        "error": {
                            "code": 400,
                            "message": 'Unknown name "thinkingConfig": Cannot find field.',
                            "status": "INVALID_ARGUMENT",
                        }
                    },
                )
            return httpx.Response(
                200,
                json={"candidates": [{"content": {"parts": [{"text": "Berhasil."}]}}]},
            )

        async def run_gem_fallback() -> tuple[str, str, set[tuple[str, str]]]:
            _, clk, slp = _instant_clock_and_sleep()
            cfg = AIProviderConfig(
                provider="gemini",
                model_id="gemini-2.5-flash",
                api_key=SecretStr("AIzaFallback123"),
            )
            async with AIClient(
                cfg,
                transport=httpx.MockTransport(gem_400_handler),
                sleep_fn=slp,
                clock=clk,
                max_retries=0,
            ) as client:
                r1 = await client.complete(system_prompt="s", user_prompt="u1", stage="translator")
                r2 = await client.complete(system_prompt="s", user_prompt="u2", stage="translator")
                return r1.text, r2.text, set(client._thinking_param_unsupported)

        t1, t2, unsupported = asyncio.run(run_gem_fallback())
        assert t1 == "Berhasil." and t2 == "Berhasil."
        assert (
            len(gem_seen_bodies) == 3
        )  # Call 1 (with thinkingConfig -> 400, then retry without) + Call 2 (omitted).
        assert "thinkingConfig" in gem_seen_bodies[0].get("generationConfig", {})
        assert "thinkingConfig" not in gem_seen_bodies[1].get("generationConfig", {})
        assert "thinkingConfig" not in gem_seen_bodies[2].get("generationConfig", {})
        assert ("gemini", "gemini-2.5-flash") in unsupported

        # 4. OpenRouter 1x fallback on reasoning 400, AND max 1x retry if 400 persists.
        or_seen_bodies: list[dict[str, Any]] = []

        def or_400_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            or_seen_bodies.append(body)
            if "reasoning" in body:
                return httpx.Response(
                    400,
                    json={"error": {"message": "Unknown parameter: 'reasoning'", "code": 400}},
                )
            return httpx.Response(
                200,
                json={"choices": [{"finish_reason": "stop", "message": {"content": "Siap."}}]},
            )

        async def run_or_fallback() -> str:
            _, clk, slp = _instant_clock_and_sleep()
            cfg = AIProviderConfig(
                provider="openrouter",
                model_id="qwen/qwen3-32b",
                api_key=SecretStr("sk-or-fallback-1"),
            )
            async with AIClient(
                cfg,
                transport=httpx.MockTransport(or_400_handler),
                sleep_fn=slp,
                clock=clk,
                max_retries=0,
            ) as client:
                res1 = await client.complete(
                    system_prompt="s", user_prompt="u1", stage="translator"
                )
                res2 = await client.complete(
                    system_prompt="s", user_prompt="u2", stage="translator"
                )
                assert ("openrouter", "qwen/qwen3-32b") in client._thinking_param_unsupported
                return f"{res1.text}|{res2.text}"

        assert asyncio.run(run_or_fallback()) == "Siap.|Siap."
        assert len(or_seen_bodies) == 3
        assert "reasoning" in or_seen_bodies[0]
        assert "reasoning" not in or_seen_bodies[1]
        assert "reasoning" not in or_seen_bodies[2]

        clear_thinking_param_unsupported_cache()

        # 5. Unrelated HTTP 400 (e.g. json_schema/response_format unsupported) must NOT be
        # intercepted.
        unrelated_calls = 0

        def unrelated_400_handler(request: httpx.Request) -> httpx.Response:
            nonlocal unrelated_calls
            unrelated_calls += 1
            return httpx.Response(
                400,
                json={
                    "error": {"message": "response_format json_schema unsupported for this model"}
                },
            )

        async def run_unrelated_400() -> set[tuple[str, str]]:
            _, clk, slp = _instant_clock_and_sleep()
            cfg = AIProviderConfig(
                provider="openrouter",
                model_id="qwen/qwen3-32b",
                api_key=SecretStr("sk-or-unrelated-1"),
            )
            async with AIClient(
                cfg,
                transport=httpx.MockTransport(unrelated_400_handler),
                sleep_fn=slp,
                clock=clk,
                max_retries=2,
            ) as client:
                with pytest.raises(TranslationBackendError) as exc_info:
                    await client.complete(
                        system_prompt="s",
                        user_prompt="u",
                        stage="translator",
                        json_schema={"type": "object", "properties": {}},
                    )
                assert exc_info.value.status_code == 400
                return set(client._thinking_param_unsupported)

        assert asyncio.run(run_unrelated_400()) == set()
        assert unrelated_calls == 1

        # 6. Persistent thinking 400 retries at most 1x (2 total calls), then raises 400.
        persistent_calls = 0

        def always_400_thinking(request: httpx.Request) -> httpx.Response:
            nonlocal persistent_calls
            persistent_calls += 1
            return httpx.Response(
                400,
                json={"error": {"message": "Unsupported reasoning parameter", "code": 400}},
            )

        async def run_persistent_400() -> None:
            _, clk, slp = _instant_clock_and_sleep()
            cfg = AIProviderConfig(
                provider="openrouter",
                model_id="google/gemini-2.5-flash-lite",
                api_key=SecretStr("sk-or-persist-1"),
            )
            async with AIClient(
                cfg,
                transport=httpx.MockTransport(always_400_thinking),
                sleep_fn=slp,
                clock=clk,
                max_retries=2,
            ) as client:
                with pytest.raises(TranslationBackendError) as exc_info:
                    await client.complete(system_prompt="s", user_prompt="u", stage="translator")
                assert exc_info.value.status_code == 400

        asyncio.run(run_persistent_400())
        assert persistent_calls == 2
    finally:
        clear_thinking_param_unsupported_cache()


def test_profiler_skips_common_english_skill_state_map_terms_keeps_classes() -> None:
    """Stage 1 profiler must filter common EN Skill/State/Map words from prompt & glossary."""
    from lokarpg.translators.profiler import _build_profiler_prompts, _parse_profiler_response

    profile = inspect_project(FIXTURE_ROOT)
    db = DatabaseTerms(
        actor_names_by_id={1: "Aldric"},
        terms_by_table={
            "Actors": ("Aldric",),
            "Classes": ("Paladin",),
            "Skills": ("Wait", "Escape", "Guard"),
            "States": ("Confusion", "Sleep"),
            "MapInfos": ("Outside", "Inside", "Exit", "Hard", "Easy", "Normal"),
        },
        protected_terms=frozenset({"Aldric", "Paladin"}),
        loaded_tables=("Actors", "Classes", "Skills", "States", "MapInfos"),
    )
    parsed = extract_project(profile).model_copy(
        update={"profile": profile.model_copy(update={"database": db})}
    )
    _, user_prompt = _build_profiler_prompts(parsed, [], {}, include_schema_shape=False)
    prompt_obj = json.loads(user_prompt)
    db_terms = prompt_obj["database_terms"]
    assert db_terms.get("Actors") == ["Aldric"]
    assert db_terms.get("Classes") == ["Paladin"]
    for table in ("Skills", "States", "MapInfos"):
        assert table not in db_terms

    raw_prof = json.dumps(
        {
            "genre_and_tone": "Fantasy RPG",
            "default_casualness_tier": "tier_2_santai_natural",
            "genre_guard": "Natural Indonesian",
            "pronoun_entries": [],
            "glossary_entries": [
                {"term": "Outside", "target": "Outside", "mode": "keep", "category": "MapInfos"},
                {"term": "Wait", "target": "Wait", "mode": "keep", "category": "Skills"},
            ],
        }
    )
    built = _parse_profiler_response(raw_prof, parsed)
    assert "Outside" not in built.glossary
    assert "Wait" not in built.glossary
    assert "Paladin" in built.glossary
    assert "Aldric" in built.glossary


def test_genre_guard_prompt_forbids_modern_term_euphemisms() -> None:
    """Both Stage 1 and Stage 2 prompts must confine genre_guard to style/slang only."""
    from lokarpg.core.shield import shield_text
    from lokarpg.translators.profiler import _build_profiler_prompts

    profile = inspect_project(FIXTURE_ROOT)
    parsed = extract_project(profile)
    prof_sys, _ = _build_profiler_prompts(parsed, [], {}, include_schema_shape=False)
    prof_low = prof_sys.lower()
    assert "genre_guard" in prof_low
    assert "style" in prof_low or "slang" in prof_low
    for modern_term in ("phone", "smartphone", "selfie", "email", "90s", "mouse", "keyboard"):
        assert modern_term in prof_low, f"Missing modern example {modern_term!r} in profiler prompt"
    assert "never" in prof_low or "forbid" in prof_low or "dilarang" in prof_low

    cfg = AIProviderConfig(
        provider="gemini",
        model_id="gemini-3.5-flash-lite",
        api_key=SecretStr("AIzaFakeGuardCheck12345"),
    )
    style_prof = _make_sample_profile().model_copy(
        update={"genre_guard": "Keep medieval diction; avoid modern slang."}
    )
    translator = AITranslator(cfg, style_profile=style_prof)
    item = TranslationItem(
        unit_id="u_modern",
        file_name="Map001.json",
        speaker="Lyra",
        source_text="Take a quick selfie with your smartphone before sending that email!",
        bucket="DIALOGUE",
    )
    from lokarpg.core.shield import normalize_for_translation
    from lokarpg.translators.ai_translator import _PreparedItem

    prep = _PreparedItem(
        index=0,
        item=item,
        state=normalize_for_translation(item.source_text),
        protected_terms=(),
    )
    payload = shield_text(prep.state.normalized_body, protected_terms=())
    trans_sys, _ = translator._build_prompts(
        [prep],
        [payload],
        fmt="json_schema",
        prev_context=(),
        next_context=(),
    )
    trans_low = trans_sys.lower()
    assert "genre guard" in trans_low
    assert "fantasy euphemism" in trans_low or "eufemisme fantasi" in trans_low
    assert "modern" in trans_low and "source" in trans_low


def test_ai_translator_preserves_eyd_v_hyphenated_acronym_and_loanword_clitics() -> None:
    """AI output must keep EYD V hyphenated clitics on acronyms and foreign words intact."""

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        sys_text = body["systemInstruction"]["parts"][0]["text"]
        assert "localization director" not in sys_text
        resp_json = {
            "translations": [
                {
                    "id": 0,
                    "text": "Ambil selfie dengan HP-mu, HP-ku, dan mouse-mu sebelum email!",
                }
            ]
        }
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": json.dumps(resp_json)}]}}]},
        )

    async def run() -> BatchTranslationResult:
        cfg = AIProviderConfig(
            provider="gemini",
            model_id="gemini-3.5-flash-lite",
            api_key=SecretStr("AIzaFakeEydVClitic99999"),
        )
        _, clk, slp = _instant_clock_and_sleep()
        async with AITranslator(
            cfg,
            style_profile=_make_sample_profile(),
            transport=httpx.MockTransport(handler),
            sleep_fn=slp,
            clock=clk,
        ) as tr:
            return await tr.translate_batch(
                [
                    TranslationItem(
                        unit_id="u_eyd",
                        file_name="Map001.json",
                        speaker="Lyra",
                        source_text="Take a selfie with your phone, my phone, and your mouse!",
                        bucket="DIALOGUE",
                    )
                ]
            )

    res = asyncio.run(run())
    out = res.results[0].translated_text
    assert "HP mu" in out
    assert "HP ku" in out
    assert "mousemu" in out


def test_cli_shares_token_bucket_pacer_between_stage1_and_stage2(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CLI AI/hybrid runs must share one TokenBucketPacer across Stage 1 and Stage 2."""
    import argparse
    import shutil

    from lokarpg import cli as lokarpg_cli
    from lokarpg.translators.base import TokenBucketPacer

    game_dir = tmp_path / "cli_pacer_game"
    shutil.copytree(FIXTURE_ROOT, game_dir)
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaFakeCliSharedPacer12345")

    seen_pacers: list[TokenBucketPacer] = []
    orig_client_init = AIClient.__init__

    def spy_client_init(self: AIClient, config: AIProviderConfig, *a: Any, **kw: Any) -> None:
        orig_client_init(self, config, *a, **kw)
        seen_pacers.append(self.pacer)

    monkeypatch.setattr(AIClient, "__init__", spy_client_init)

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        sys_text = body["systemInstruction"]["parts"][0]["text"]
        if "localization director" in sys_text:
            payload = {
                "genre_and_tone": "Fantasi Netral",
                "default_casualness_tier": "tier_2_santai_natural",
                "genre_guard": "Natural Indonesian",
                "pronoun_entries": [],
                "glossary_entries": [],
            }
            content_str = json.dumps(payload)
        else:
            user_text = body["contents"][0]["parts"][0]["text"]
            items_block = user_text.split("TARGET ITEMS TO TRANSLATE:\n", 1)[-1]
            rows = [json.loads(ln) for ln in items_block.splitlines() if ln.strip().startswith("{")]
            content_str = json.dumps(
                {
                    "translations": [
                        {"id": r["id"], "text": f"Terjemahan: {r['text']}"} for r in rows
                    ]
                }
            )
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": content_str}]}}]},
        )

    args = argparse.Namespace(
        game_dir=str(game_dir),
        mode="ai",
        provider="gemini",
        model="gemini-3.5-flash-lite",
        base_url=None,
        billing_tier="free",
        register=None,
        db=str(tmp_path / "cli_cache.db"),
        profile=str(tmp_path / "cli_profile.yaml"),
        resume=None,
        output_dir=str(tmp_path / "out_data"),
        no_system=False,
        quiet=True,
        no_auto_repair=True,
    )
    exit_code = asyncio.run(
        lokarpg_cli._run_translate_async(args, transport=httpx.MockTransport(handler))
    )
    assert exit_code == 0
    assert len(seen_pacers) == 2
    assert seen_pacers[0] is seen_pacers[1]


def test_cli_and_job_manager_wire_provider_aware_batch_sizing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import argparse
    import shutil

    import lokarpg.cli as lokarpg_cli
    from lokarpg.web.job_manager import JobManager
    from lokarpg.web.security import CredentialStore

    game_dir = tmp_path / "sizing_game"
    shutil.copytree(FIXTURE_ROOT, game_dir)
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaFakeCliSizingKey123456")

    seen_init_args: list[tuple[int, int, int]] = []
    orig_init = AITranslator.__init__

    def spy_init(self: AITranslator, config: AIProviderConfig, *a: Any, **kw: Any) -> None:
        orig_init(self, config, *a, **kw)
        seen_init_args.append(
            (self.max_batch_items, self.max_batch_tokens, self.micro_scene_max_items)
        )

    monkeypatch.setattr(AITranslator, "__init__", spy_init)

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        sys_text = body["systemInstruction"]["parts"][0]["text"]
        if "localization director" in sys_text:
            content_str = json.dumps(
                {
                    "genre_and_tone": "Fantasi Netral",
                    "default_casualness_tier": "tier_2_santai_natural",
                    "genre_guard": "Natural Indonesian",
                    "pronoun_entries": [],
                    "glossary_entries": [],
                }
            )
        else:
            user_text = body["contents"][0]["parts"][0]["text"]
            items_block = user_text.split("TARGET ITEMS TO TRANSLATE:\n", 1)[-1]
            rows = [json.loads(ln) for ln in items_block.splitlines() if ln.strip().startswith("{")]
            content_str = json.dumps(
                {
                    "translations": [
                        {"id": r["id"], "text": f"Terjemahan: {r['text']}"} for r in rows
                    ]
                }
            )
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": content_str}]}}]},
        )

    args = argparse.Namespace(
        game_dir=str(game_dir),
        mode="ai",
        provider="gemini",
        model="gemini-3.5-flash-lite",
        base_url=None,
        billing_tier="free",
        register=None,
        db=str(tmp_path / "cli_sizing.db"),
        profile=str(tmp_path / "cli_sizing_profile.yaml"),
        resume=None,
        output_dir=str(tmp_path / "cli_out_data"),
        no_system=False,
        quiet=True,
    )
    exit_code = asyncio.run(
        lokarpg_cli._run_translate_async(args, transport=httpx.MockTransport(handler))
    )
    assert exit_code == 0
    assert seen_init_args == [(35, 4000, 35)]

    store = CredentialStore(environ={"GEMINI_API_KEY": "AIzaFakeSizingKey1234567890"})
    jm = JobManager(
        credential_store=store,
        transport=httpx.MockTransport(handler),
        keepalive_interval=0.05,
    )

    async def run_jm() -> None:
        try:
            scan = await jm.register_scan(project_path=game_dir, provider="gemini")
            snap = await jm.start_job(
                scan_id=scan.scan_id,
                mode="ai",
                provider="gemini",
                model_id="gemini-3.5-flash-lite",
                profile_yaml=GameStyleProfile(genre_and_tone="Fantasi Netral").to_yaml(),
            )
            job = jm._get_job(snap.job_id)
            assert job.task is not None
            await asyncio.wait_for(job.task, timeout=10.0)
            assert jm.get_snapshot(snap.job_id).status == "completed"
        finally:
            await jm.shutdown()

    asyncio.run(run_jm())
    assert seen_init_args == [(35, 4000, 35), (35, 4000, 35)]


def test_collective_retry_batch_across_subbatches_and_poison_pill_guard(tmp_path: Path) -> None:
    db_path = tmp_path / "collective_retry.db"
    request_batches: list[list[str]] = []
    request_contexts: list[tuple[bool, bool]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        user_msg = body["messages"][1]["content"]
        tags = [
            t for t in ("A0", "A1", "A2", "A3", "B0", "B1", "B2", "B3") if f"{t} line" in user_msg
        ]
        request_batches.append(tags)
        request_contexts.append(("<prev_context>" in user_msg, "<next_context>" in user_msg))

        if tags == ["A0", "A1", "A2", "A3"]:
            # A1 and A3 fail/missing in batch 1; A0 and A2 succeed.
            content = "\n".join(
                [
                    json.dumps({"id": 0, "text": "Baris A0 aman."}),
                    "CORRUPT_A1",
                    json.dumps({"id": 2, "text": "Baris A2 aman."}),
                    json.dumps({"id": 3, "text": "Baris A3 rusak."}),
                ]
            )
        elif tags == ["B0", "B1", "B2", "B3"]:
            # B2 missing in batch 2; B0, B1, B3 succeed.
            content = "\n".join(
                [
                    json.dumps({"id": 0, "text": "Baris B0 aman."}),
                    json.dumps({"id": 1, "text": "Baris B1 aman."}),
                    json.dumps({"id": 3, "text": "Baris B3 aman."}),
                ]
            )
        else:
            # Collective repair batch gets A1, A3, B2 in ONE request!
            content = "\n".join(
                json.dumps(
                    {
                        "id": idx,
                        "text": f"Pulih {t} <N1>." if t == "A3" else f"Pulih {t}.",
                    }
                )
                for idx, t in enumerate(tags)
            )
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": content}}]},
        )

    items = [
        TranslationItem(
            unit_id="a0",
            file_name="Map001.json",
            event_id="ev1",
            source_text="A0 line.",
            bucket="DIALOGUE",
        ),
        TranslationItem(
            unit_id="a1",
            file_name="Map001.json",
            event_id="ev1",
            source_text="A1 line.",
            bucket="DIALOGUE",
        ),
        TranslationItem(
            unit_id="a2",
            file_name="Map001.json",
            event_id="ev1",
            source_text="A2 line.",
            bucket="DIALOGUE",
        ),
        TranslationItem(
            unit_id="a3",
            file_name="Map001.json",
            event_id="ev1",
            source_text=r"A3 line \N[1].",
            bucket="DIALOGUE",
        ),
        TranslationItem(
            unit_id="b0",
            file_name="Map002.json",
            event_id="ev1",
            source_text="B0 line.",
            bucket="DIALOGUE",
        ),
        TranslationItem(
            unit_id="b1",
            file_name="Map002.json",
            event_id="ev1",
            source_text="B1 line.",
            bucket="DIALOGUE",
        ),
        TranslationItem(
            unit_id="b2",
            file_name="Map002.json",
            event_id="ev1",
            source_text="B2 line.",
            bucket="DIALOGUE",
        ),
        TranslationItem(
            unit_id="b3",
            file_name="Map002.json",
            event_id="ev1",
            source_text="B3 line.",
            bucket="DIALOGUE",
        ),
    ]
    cfg = AIProviderConfig(
        provider="deepseek",
        model_id="deepseek-flash",
        api_key=SecretStr("sk-collective-test-123456"),
    )

    async def run() -> BatchTranslationResult:
        _, clk, slp = _instant_clock_and_sleep()
        with TranslationCache(db_path) as cache:
            async with AITranslator(
                cfg,
                cache=cache,
                transport=httpx.MockTransport(handler),
                sleep_fn=slp,
                clock=clk,
                max_batch_items=4,
                pack_micro_scenes=False,
            ) as tr:
                return await tr.translate_batch(items)

    res = asyncio.run(run())
    assert len(request_batches) == 3
    assert set(request_batches[2]) == {"A1", "A3", "B2"}
    assert request_contexts[2] == (False, False)
    by_id = {r.unit_id: r for r in res.results}
    assert all(not r.quarantined for r in res.results)
    assert by_id["a1"].translated_text == "Pulih A1."
    assert by_id["a3"].translated_text == r"Pulih A3 \N[1]."
    assert by_id["b2"].translated_text == "Pulih B2."

    # Poison-pill guard: hard safety refusal must NEVER enter collective repair batch.
    mixed_batches: list[list[str]] = []

    def poison_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        user_msg = body["messages"][1]["content"]
        tags = [t for t in ("Safe0", "Refuse1", "Broken2", "Safe3") if t in user_msg]
        mixed_batches.append(tags)
        if tags == ["Safe0", "Refuse1", "Broken2", "Safe3"]:
            content = "\n".join(
                [
                    json.dumps({"id": 0, "text": "Aman Safe0."}),
                    json.dumps(
                        {"id": 1, "text": "Maaf, saya tidak bisa menerjemahkan dialog ini."}
                    ),
                    "CORRUPT_BROKEN2",
                    json.dumps({"id": 3, "text": "Aman Safe3."}),
                ]
            )
        elif tags == ["Refuse1"]:
            return httpx.Response(
                200,
                json={"choices": [{"finish_reason": "content_filter", "message": {"content": ""}}]},
            )
        else:
            content = "\n".join(
                json.dumps({"id": idx, "text": f"Pulih {t}."}) for idx, t in enumerate(tags)
            )
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": content}}]},
        )

    poison_items = [
        TranslationItem(unit_id="p0", source_text="Safe0 line.", bucket="DIALOGUE"),
        TranslationItem(unit_id="p1", source_text="Refuse1 line.", bucket="DIALOGUE"),
        TranslationItem(unit_id="p2", source_text="Broken2 line.", bucket="DIALOGUE"),
        TranslationItem(unit_id="p3", source_text="Safe3 line.", bucket="DIALOGUE"),
    ]

    async def run_poison() -> BatchTranslationResult:
        _, clk, slp = _instant_clock_and_sleep()
        async with AITranslator(
            cfg,
            transport=httpx.MockTransport(poison_handler),
            sleep_fn=slp,
            clock=clk,
            max_batch_items=4,
        ) as tr:
            return await tr.translate_batch(poison_items)

    poison_res = asyncio.run(run_poison())
    for batch in mixed_batches[1:]:
        assert not ("Refuse1" in batch and "Broken2" in batch)
    p_by_id = {r.unit_id: r for r in poison_res.results}
    assert p_by_id["p1"].quarantined is True
    assert "refused_by_provider" in p_by_id["p1"].qa_flags
    assert p_by_id["p2"].quarantined is False
    assert p_by_id["p2"].translated_text == "Pulih Broken2."


def test_cross_speaker_neutral_dedup_commits_sibling_to_cache_db(tmp_path: Path) -> None:
    import shutil

    from lokarpg.core.builder import resolve_cached_translations

    game_dir = tmp_path / "neutral_dedup_game"
    shutil.copytree(FIXTURE_ROOT, game_dir)
    map_path = game_dir / "www" / "data" / "Map001.json"
    map_data = json.loads(map_path.read_text(encoding="utf-8"))
    map_data["events"] = [
        None,
        {
            "id": 1,
            "name": "EV001",
            "pages": [
                {
                    "list": [
                        {"code": 101, "indent": 0, "parameters": ["Guard", 0, 0, 2]},
                        {"code": 401, "indent": 0, "parameters": ["The eastern gate is locked."]},
                        {"code": 101, "indent": 0, "parameters": ["Merchant", 0, 0, 2]},
                        {"code": 401, "indent": 0, "parameters": ["The eastern gate is locked."]},
                        {"code": 101, "indent": 0, "parameters": ["Guard", 0, 0, 2]},
                        {"code": 401, "indent": 0, "parameters": ["I cannot open it now."]},
                        {"code": 101, "indent": 0, "parameters": ["Merchant", 0, 0, 2]},
                        {"code": 401, "indent": 0, "parameters": ["I cannot open it now."]},
                        {"code": 0, "indent": 0, "parameters": []},
                    ]
                }
            ],
        },
    ]
    map_path.write_text(json.dumps(map_data, ensure_ascii=False), encoding="utf-8")

    profile = inspect_project(game_dir)
    parsed = extract_project(profile)
    dialogue_items = [
        it
        for it in translation_items_from_parsed(parsed)
        if it.file_name == "Map001.json" and it.bucket == "DIALOGUE"
    ]
    assert len(dialogue_items) == 4

    seen_prompts: list[list[str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        user_msg = body["messages"][1]["content"]
        items_block = user_msg.split("TARGET ITEMS TO TRANSLATE:\n", 1)[-1]
        rows = [json.loads(ln) for ln in items_block.splitlines() if ln.strip().startswith("{")]
        seen_prompts.append([f"{r['speaker']}:{r['text']}" for r in rows])
        content = "\n".join(json.dumps({"id": r["id"], "text": f"ID: {r['text']}"}) for r in rows)
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": content}}]},
        )

    db_path = tmp_path / "neutral_dedup.db"
    cfg = AIProviderConfig(
        provider="deepseek",
        model_id="deepseek-flash",
        api_key=SecretStr("sk-neutral-dedup-123456"),
    )

    async def run() -> BatchTranslationResult:
        _, clk, slp = _instant_clock_and_sleep()
        with TranslationCache(db_path) as cache:
            async with AITranslator(
                cfg,
                cache=cache,
                transport=httpx.MockTransport(handler),
                sleep_fn=slp,
                clock=clk,
                max_batch_items=10,
            ) as tr:
                res = await tr.translate_batch(dialogue_items)
                # Register job units so resolve_cached_translations verifies cache_key hits.
                from lokarpg.core.models import UnitProgressRecord

                cache.create_job(
                    "job-neutral",
                    str(game_dir),
                    mode="ai_cerdas",
                    provider="deepseek",
                    model_id="deepseek-flash",
                    config=cfg.to_safe_config(),
                    total_units=len(dialogue_items),
                )
                cache.register_job_units(
                    "job-neutral",
                    [
                        UnitProgressRecord(
                            job_id="job-neutral",
                            unit_id=it.unit_id,
                            file_name=it.file_name,
                            cache_key=tr._build_key(it),
                            status="translated",
                        )
                        for it in dialogue_items
                    ],
                )
                return res

    res = asyncio.run(run())
    assert res.stats["dedup_hits"] == 1
    assert len(seen_prompts) == 1
    # Only 3 lines sent to LLM: 1 neutral line (deduped) + 2 "I cannot..." lines.
    assert len(seen_prompts[0]) == 3

    with TranslationCache(db_path) as cache:
        resolved, quarantined = resolve_cached_translations(parsed, cache, job_id="job-neutral")
        assert not quarantined
        for it in dialogue_items:
            assert it.unit_id in resolved


def test_estimate_translation_cost_rpd_and_billing_tier() -> None:
    items = [
        TranslationItem(
            unit_id=f"u{i}", source_text="Traveler checks the stone gate.", bucket="DIALOGUE"
        )
        for i in range(40)
    ]
    est_free = estimate_translation_cost(
        items,
        provider="gemini",
        model_id="gemini-3.5-flash-lite",
        billing_tier="free",
    )
    # 40 items / 35 batch_size = 2 batches + 1 profiler = 3 requests
    assert est_free.estimated_requests == 3
    assert est_free.rpd_limit == 500

    est_paid = estimate_translation_cost(
        items,
        provider="gemini",
        model_id="gemini-3.5-flash-lite",
        billing_tier="paid",
    )
    assert est_paid.estimated_requests == 3
    assert est_paid.rpd_limit is None

    est_free_mode = estimate_translation_cost(
        items,
        provider="gemini",
        model_id="gemini-3.5-flash-lite",
        mode="free",
    )
    assert est_free_mode.estimated_requests == 0


def test_collective_retry_schema_parse_failed_separates_jsonl(tmp_path: Path) -> None:
    seen_formats: list[tuple[bool, list[str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        sys_text = body["systemInstruction"]["parts"][0]["text"]
        user_text = body["contents"][0]["parts"][0]["text"]
        is_schema = "generationConfig" in body and "responseSchema" in body["generationConfig"]
        tags = [t for t in ("S0", "S1", "J0", "J1") if f"{t} line" in user_text]
        seen_formats.append((is_schema, tags))

        if is_schema and tags == ["S0", "S1"]:
            # Unparseable JSON triggers schema_parse_failed -> retry batch must use jsonl.
            text = "NOT_VALID_JSON_AT_ALL"
        elif is_schema and tags == ["J0", "J1"]:
            # Partial validation failure stays in json_schema.
            text = json.dumps({"translations": [{"id": 0, "text": "Aman J0."}]})
        elif is_schema:
            text = json.dumps(
                {"translations": [{"id": idx, "text": f"Pulih {t}."} for idx, t in enumerate(tags)]}
            )
        else:
            assert "JSON Lines" in sys_text
            text = "\n".join(
                json.dumps({"id": idx, "text": f"PulihJSONL {t}."}) for idx, t in enumerate(tags)
            )
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": text}]}}]},
        )

    items = [
        TranslationItem(
            unit_id="s0",
            file_name="Map001.json",
            event_id="ev1",
            source_text="S0 line.",
            bucket="DIALOGUE",
        ),
        TranslationItem(
            unit_id="s1",
            file_name="Map001.json",
            event_id="ev1",
            source_text="S1 line.",
            bucket="DIALOGUE",
        ),
        TranslationItem(
            unit_id="j0",
            file_name="Map002.json",
            event_id="ev1",
            source_text="J0 line.",
            bucket="DIALOGUE",
        ),
        TranslationItem(
            unit_id="j1",
            file_name="Map002.json",
            event_id="ev1",
            source_text="J1 line.",
            bucket="DIALOGUE",
        ),
    ]
    cfg = AIProviderConfig(
        provider="gemini",
        model_id="gemini-3.5-flash-lite",
        api_key=SecretStr("AIzaSchemaSplitTest123456"),
    )

    async def run() -> BatchTranslationResult:
        _, clk, slp = _instant_clock_and_sleep()
        async with AITranslator(
            cfg,
            transport=httpx.MockTransport(handler),
            sleep_fn=slp,
            clock=clk,
            max_batch_items=2,
            pack_micro_scenes=False,
        ) as tr:
            return await tr.translate_batch(items)

    res = asyncio.run(run())
    by_id = {r.unit_id: r for r in res.results}
    assert by_id["s0"].translated_text == "PulihJSONL S0."
    assert by_id["s1"].translated_text == "PulihJSONL S1."
    assert by_id["j1"].translated_text == "Pulih J1."
    # Two initial schema batches + 1 schema repair (J1) + 1 jsonl repair (S0, S1) = 4 calls.
    assert len(seen_formats) == 4
    assert (False, ["S0", "S1"]) in seen_formats
    assert (True, ["J1"]) in seen_formats


def test_collective_retry_fallback_singleton_and_quarantine_no_cache_placeholder(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "collective_fallback.db"
    calls: list[list[str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        user_msg = body["messages"][1]["content"]
        tags = [t for t in ("K0", "K1", "K2", "K3") if f"{t} line" in user_msg]
        calls.append(tags)
        if tags == ["K0", "K1", "K2", "K3"]:
            content = "\n".join(
                [
                    json.dumps({"id": 0, "text": "Aman K0."}),
                    "CORRUPT_K1",
                    "CORRUPT_K2",
                    json.dumps({"id": 3, "text": "Aman K3."}),
                ]
            )
        elif tags == ["K1", "K2"]:
            # K1 recovers in collective repair; K2 keeps failing.
            content = "\n".join([json.dumps({"id": 0, "text": "Pulih K1."}), "STILL_BAD_K2"])
        else:
            # Singleton fallback for K2 also keeps failing -> quarantine.
            content = "STILL_BAD_K2"
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": content}}]},
        )

    items = [
        TranslationItem(unit_id="k0", source_text="K0 line.", bucket="DIALOGUE"),
        TranslationItem(unit_id="k1", source_text="K1 line.", bucket="DIALOGUE"),
        TranslationItem(unit_id="k2", source_text="K2 line.", bucket="DIALOGUE"),
        TranslationItem(unit_id="k3", source_text="K3 line.", bucket="DIALOGUE"),
    ]
    cfg = AIProviderConfig(
        provider="deepseek",
        model_id="deepseek-flash",
        api_key=SecretStr("sk-fallback-test-123456"),
    )

    async def run() -> BatchTranslationResult:
        _, clk, slp = _instant_clock_and_sleep()
        with TranslationCache(db_path) as cache:
            async with AITranslator(
                cfg,
                cache=cache,
                transport=httpx.MockTransport(handler),
                sleep_fn=slp,
                clock=clk,
                max_batch_items=4,
                max_singleton_retries=1,
            ) as tr:
                return await tr.translate_batch(items)

    res = asyncio.run(run())
    # 1 initial batch + 1 collective batch (K1, K2) + 1 limited singleton retry (K2) = 3 calls.
    assert calls == [["K0", "K1", "K2", "K3"], ["K1", "K2"], ["K2"]]
    by_id = {r.unit_id: r for r in res.results}
    assert by_id["k1"].translated_text == "Pulih K1."
    assert by_id["k1"].quarantined is False
    assert by_id["k2"].quarantined is True
    assert by_id["k2"].translated_text == "K2 line."

    with TranslationCache(db_path) as cache:
        for it in items:
            key = build_cache_key(
                mode="ai_cerdas",
                provider="deepseek",
                model_id="deepseek-flash",
                prompt_ver="v1",
                glossary_hash="none",
                pronoun_matrix_hash="none",
                style_guide_hash="none",
                speaker_id=it.speaker,
                context_bucket=it.bucket,
                normalized_source=it.source_text,
            )
            cached = cache.get_translation(key)
            if it.unit_id == "k2":
                assert cached is None
            else:
                assert cached is not None


def test_collective_qa_repair_queue_merges_critical_gates_dedup_and_temperature_override(
    tmp_path: Path,
) -> None:
    """Critical QA gates route to 1 collective repair batch with temp=0.15 and fan out to dedups."""
    db_path = tmp_path / "collective_qa.db"
    seen_reqs: list[tuple[float | None, list[dict[str, Any]]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        temp = body.get("temperature")
        user_msg = body["messages"][1]["content"]
        rows = [json.loads(ln) for ln in user_msg.splitlines() if ln.strip().startswith('{"id":')]
        seen_reqs.append((temp, rows))

        if len(seen_reqs) == 1:
            # Initial batch: item 0 has Cyrillic mixed-script leak, item 1 drops number 50.
            replies = [
                {"id": 0, "text": "Dia menyer\u0441\u0438etnya pergi."},
                {"id": 1, "text": "Kamu menemukan koin emas!"},
                {"id": 2, "text": "Gerbang desa sudah terbuka."},
            ]
        else:
            # Collective repair round fixes both items in ONE request.
            replies = [
                {"id": 0, "text": "Dia menyeretnya pergi."},
                {"id": 1, "text": "Kamu menemukan 50 koin emas!"},
            ]
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": json.dumps({"translations": replies})},
                    }
                ]
            },
        )

    items = [
        TranslationItem(unit_id="q0", source_text="He dragged it away.", bucket="DIALOGUE"),
        TranslationItem(unit_id="q0_dup", source_text="He dragged it away.", bucket="DIALOGUE"),
        TranslationItem(unit_id="q1", source_text="You found 50 gold coins!", bucket="CHOICE"),
        TranslationItem(unit_id="q2", source_text="The village gate is open.", bucket="DIALOGUE"),
    ]
    cfg = AIProviderConfig(
        provider="deepseek",
        model_id="deepseek-flash",
        api_key=SecretStr("sk-collective-qa-123456"),
        temperature=0.25,
    )

    async def run() -> BatchTranslationResult:
        _, clk, slp = _instant_clock_and_sleep()
        with TranslationCache(db_path) as cache:
            async with AITranslator(
                cfg,
                cache=cache,
                transport=httpx.MockTransport(handler),
                sleep_fn=slp,
                clock=clk,
                max_batch_items=10,
                max_singleton_retries=2,
            ) as tr:
                return await tr.translate_batch(items)

    res = asyncio.run(run())
    # Exactly 2 API calls total: 1 initial + 1 collective repair (NOT 2 singletons!).
    assert len(seen_reqs) == 2
    assert seen_reqs[0][0] == pytest.approx(0.25)
    assert seen_reqs[1][0] == pytest.approx(0.15)
    assert len(seen_reqs[1][1]) == 2

    by_id = {r.unit_id: r for r in res.results}
    assert by_id["q0"].translated_text == "Dia menyeretnya pergi."
    assert by_id["q0_dup"].translated_text == "Dia menyeretnya pergi."
    assert by_id["q1"].translated_text == "Kamu menemukan 50 koin emas!"
    assert by_id["q2"].translated_text == "Gerbang desa sudah terbuka."
    assert all(not r.quarantined for r in res.results)


def test_collective_qa_repair_max_one_round_restores_fallback_on_failure_and_open_breaker(
    tmp_path: Path,
) -> None:
    """Failed collective QA repair or open breaker restores qa_fallback without quarantine."""
    db_path = tmp_path / "fallback_qa.db"
    calls = 0

    def fail_repair_handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            replies = [
                {"id": 0, "text": "Dia पहुँचा ke kota."},
                {"id": 1, "text": "Aku akan membantu Anda sekarang."},
            ]
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {"content": json.dumps({"translations": replies})},
                        }
                    ]
                },
            )
        # Collective repair round returns HTTP 500 -> must restore qa_fallback, never quarantine.
        return httpx.Response(500, text="repair failed")

    items = [
        TranslationItem(unit_id="f0", source_text="He arrived at the town.", bucket="DIALOGUE"),
        TranslationItem(unit_id="f1", source_text="I will help you now.", bucket="DIALOGUE"),
    ]
    cfg = AIProviderConfig(
        provider="deepseek",
        model_id="deepseek-flash",
        api_key=SecretStr("sk-fallback-qa-123456"),
    )

    async def run_fail() -> BatchTranslationResult:
        _, clk, slp = _instant_clock_and_sleep()
        with TranslationCache(db_path) as cache:
            async with AITranslator(
                cfg,
                cache=cache,
                transport=httpx.MockTransport(fail_repair_handler),
                sleep_fn=slp,
                clock=clk,
                max_batch_items=10,
                max_singleton_retries=2,
            ) as tr:
                return await tr.translate_batch(items)

    res = asyncio.run(run_fail())
    # Max 1 repair round (initial + 1 collective attempt = 2 calls, zero singleton retries).
    assert calls == 2
    by_id = {r.unit_id: r for r in res.results}
    assert by_id["f0"].quarantined is False
    assert by_id["f0"].translated_text == "Dia पहुँचा ke kota."
    assert by_id["f1"].quarantined is False
    assert by_id["f1"].translated_text == "Aku akan membantu Anda sekarang."

    # Verify Gemini 3/4 still omits temperature even during collective repair override.
    gem_bodies: list[dict[str, Any]] = []

    def gemini_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        gem_bodies.append(body)
        if len(gem_bodies) == 1:
            replies = [{"id": 0, "text": "Dia पहुँचा ke kota."}]
        else:
            replies = [{"id": 0, "text": "Dia tiba di kota."}]
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {"content": {"parts": [{"text": json.dumps({"translations": replies})}]}}
                ]
            },
        )

    gem_cfg = AIProviderConfig(
        provider="gemini",
        model_id="gemini-3.5-flash-lite",
        api_key=SecretStr("AIzaFakeGem3Repair99999"),
    )

    async def run_gem() -> BatchTranslationResult:
        _, clk, slp = _instant_clock_and_sleep()
        async with AITranslator(
            gem_cfg,
            transport=httpx.MockTransport(gemini_handler),
            sleep_fn=slp,
            clock=clk,
        ) as tr:
            return await tr.translate_batch([items[0]])

    gem_res = asyncio.run(run_gem())
    assert len(gem_bodies) == 2
    assert "temperature" not in gem_bodies[0].get("generationConfig", {})
    assert "temperature" not in gem_bodies[1].get("generationConfig", {})
    assert gem_res.results[0].translated_text == "Dia tiba di kota."

    # Open circuit breaker during repair_queue restores qa_fallback instead of quarantining.
    open_calls = 0

    def open_breaker_handler(request: httpx.Request) -> httpx.Response:
        nonlocal open_calls
        open_calls += 1
        replies = [{"id": 0, "text": "Dia पहुँचा ke kota."}]
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": json.dumps({"translations": replies})},
                    }
                ]
            },
        )

    async def run_open_breaker() -> BatchTranslationResult:
        _, clk, slp = _instant_clock_and_sleep()
        async with AITranslator(
            cfg,
            transport=httpx.MockTransport(open_breaker_handler),
            sleep_fn=slp,
            clock=clk,
        ) as tr:
            orig_complete = tr._client.complete

            async def complete_and_trip(*args: Any, **kwargs: Any) -> Any:
                out = await orig_complete(*args, **kwargs)
                tr._client.circuit_breaker._state = "open"
                tr._client.circuit_breaker._opened_until = clk() + 60.0
                return out

            tr._client.complete = complete_and_trip  # type: ignore[method-assign]
            return await tr.translate_batch([items[0]])

    open_res = asyncio.run(run_open_breaker())
    assert open_calls == 1
    assert open_res.results[0].quarantined is False
    assert open_res.results[0].translated_text == "Dia पहुँचा ke kota."

    # Persistent critical QA on collective repair restores original qa_fallback (max 1 round).
    persistent_calls = 0

    def persistent_qa_handler(request: httpx.Request) -> httpx.Response:
        nonlocal persistent_calls
        persistent_calls += 1
        if persistent_calls == 1:
            replies = [{"id": 0, "text": "Dia पहुँचा ke kota."}]
        else:
            replies = [{"id": 0, "text": "Dia 쌌 ke kota."}]
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": json.dumps({"translations": replies})},
                    }
                ]
            },
        )

    async def run_persistent_qa() -> BatchTranslationResult:
        _, clk, slp = _instant_clock_and_sleep()
        async with AITranslator(
            cfg,
            transport=httpx.MockTransport(persistent_qa_handler),
            sleep_fn=slp,
            clock=clk,
        ) as tr:
            return await tr.translate_batch([items[0]])

    persistent_res = asyncio.run(run_persistent_qa())
    assert persistent_calls == 2
    assert persistent_res.results[0].quarantined is False
    assert persistent_res.results[0].translated_text == "Dia पहुँचा ke kota."


def test_speaker_role_cache_locks_descriptive_roles_without_breaking_actor_names() -> None:
    profile = GameStyleProfile(
        genre_and_tone="Classic fantasy RPG",
        glossary={
            "Rollins": GlossaryTerm(target="Rollins", mode="keep", category="Actors"),
        },
    )
    cfg = AIProviderConfig(
        provider="gemini",
        model_id="gemini-3.5-flash-lite",
        api_key=SecretStr("AIzaSpeakerRoleCacheTest12345"),
        rpm_limit=0,
        tpm_limit=0,
    )

    call_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        payload = json.loads(request.content.decode("utf-8"))
        user_txt = payload["contents"][0]["parts"][0]["text"]
        rows = [json.loads(line) for line in user_txt.splitlines() if line.startswith('{"id":')]
        translations = []
        for row in rows:
            txt = row["text"]
            if "burn scar" in txt.lower():
                out = (
                    "Pria Tua Berbekas Luka Bakar" if call_count == 1 else "Kakek dengan Bekas Luka"
                )
            elif "newspaper boy" in txt.lower():
                out = "Loper Koran" if call_count == 1 else "Anak Penjual Koran"
            else:
                out = txt
            translations.append({"id": row["id"], "text": out})
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "finishReason": "STOP",
                        "content": {
                            "parts": [{"text": json.dumps({"translations": translations})}]
                        },
                    }
                ]
            },
        )

    _, clock, sleep_fn = _instant_clock_and_sleep()

    async def exercise() -> tuple[dict[str, str], dict[str, str], dict[str, str], int]:
        async with AITranslator(
            cfg,
            style_profile=profile,
            transport=httpx.MockTransport(handler),
            sleep_fn=sleep_fn,
            clock=clock,
            use_short_phrases=False,
        ) as tr:
            first_items = [
                TranslationItem(
                    unit_id="Map001:ev1:speaker",
                    bucket="UI_MENU",
                    source_text="Old Man with a Burn Scar",
                    speaker="Old Man with a Burn Scar",
                    file_name="Map001.json",
                    event_id="ev1",
                ),
                TranslationItem(
                    unit_id="Map001:ev2:speaker",
                    bucket="UI_MENU",
                    source_text="old man with a burn scar",
                    speaker="Old Man with a Burn Scar",
                    file_name="Map001.json",
                    event_id="ev2",
                ),
                TranslationItem(
                    unit_id="Map001:ev3:speaker",
                    bucket="UI_MENU",
                    source_text="Newspaper boy",
                    speaker="Newspaper boy",
                    file_name="Map001.json",
                    event_id="ev3",
                ),
                TranslationItem(
                    unit_id="Map001:ev4:speaker",
                    bucket="UI_MENU",
                    source_text="Rollins",
                    speaker="Rollins",
                    protected_terms=("Rollins",),
                    file_name="Map001.json",
                    event_id="ev4",
                ),
            ]
            res1 = await tr.translate_batch(first_items)

            second_items = [
                TranslationItem(
                    unit_id="Map002:ev5:speaker",
                    bucket="UI_MENU",
                    source_text="Old Man with a Burn Scar",
                    speaker="Old Man with a Burn Scar",
                    file_name="Map002.json",
                    event_id="ev5",
                ),
                TranslationItem(
                    unit_id="Map002:ev6:speaker",
                    bucket="UI_MENU",
                    source_text="Newspaper Boy",
                    speaker="Newspaper Boy",
                    file_name="Map002.json",
                    event_id="ev6",
                ),
            ]
            res2 = await tr.translate_batch(second_items)
            return (
                {r.unit_id: r.translated_text for r in res1.results},
                {r.unit_id: r.translated_text for r in res2.results},
                dict(tr.speaker_role_cache),
                call_count,
            )

    r1, r2, role_cache, total_calls = asyncio.run(exercise())
    assert r1["Map001:ev1:speaker"] == "Pria Tua Berbekas Luka Bakar"
    assert r1["Map001:ev2:speaker"] == "Pria Tua Berbekas Luka Bakar"
    assert r2["Map002:ev5:speaker"] == "Pria Tua Berbekas Luka Bakar"
    assert r1["Map001:ev3:speaker"] == "Loper Koran"
    assert r2["Map002:ev6:speaker"] == "Loper Koran"
    assert r1["Map001:ev4:speaker"] == "Rollins"
    assert "rollins" not in role_cache
    assert total_calls == 1


def test_custom_glossary_and_qa_rules_prompt_avoid_words_and_cache_hash(tmp_path: Path) -> None:
    from lokarpg.core.custom_rules import (
        load_custom_glossary,
        load_custom_qa_rules,
        merge_custom_glossary,
    )
    from lokarpg.core.shield import normalize_for_translation, shield_text
    from lokarpg.translators.ai_translator import _PreparedItem

    glossary_file = tmp_path / "custom_glossary.yaml"
    glossary_file.write_text("potion: ramuan\nguild: serikat\n", encoding="utf-8")

    qa_file = tmp_path / "custom_qa_rules.yaml"
    qa_file.write_text(
        "prompt_avoid_words:\n  - bahwasanya\n  - adalah merupakan\n",
        encoding="utf-8",
    )

    base_profile = GameStyleProfile(
        genre_and_tone="Fantasy adventure RPG",
        glossary={"potion": GlossaryTerm(mode="translate", target="obat")},
    )
    custom_terms = load_custom_glossary(glossary_file)
    merged_profile = merge_custom_glossary(base_profile, custom_terms)
    assert merged_profile.glossary["potion"].target == "ramuan"
    assert merged_profile.glossary["guild"].target == "serikat"
    assert merged_profile.glossary_hash() != base_profile.glossary_hash()

    qa_rules = load_custom_qa_rules(qa_file)
    profile_with_avoid = merged_profile.model_copy(
        update={"prompt_avoid_words": qa_rules.prompt_avoid_words}
    )
    assert profile_with_avoid.glossary_hash() != merged_profile.glossary_hash()

    cfg = AIProviderConfig(
        provider="gemini",
        model_id="gemini-3.5-flash-lite",
        api_key=SecretStr("AIzaPromptAvoidWordsTest12345"),
        rpm_limit=0,
        tpm_limit=0,
    )
    item = TranslationItem(
        unit_id="Map001:ev1:line0",
        bucket="DIALOGUE",
        source_text="Drink this potion at the guild.",
        speaker="Hero",
    )

    tr_base = AITranslator(cfg, style_profile=merged_profile, use_short_phrases=False)
    tr_avoid = AITranslator(
        cfg,
        style_profile=merged_profile,
        custom_qa_rules=qa_rules,
        use_short_phrases=False,
    )
    assert tr_avoid._build_key(item) != tr_base._build_key(item)

    prep = _PreparedItem(
        index=0,
        item=item,
        state=normalize_for_translation(item.source_text, bucket=item.bucket),
        protected_terms=(),
    )
    payload = shield_text(prep.state.normalized_body, protected_terms=())
    sys_base, user_base = tr_base._build_prompts(
        [prep],
        [payload],
        fmt="json_schema",
        prev_context=(),
        next_context=(),
        retry_feedback=(),
    )
    sys_avoid, user_avoid = tr_avoid._build_prompts(
        [prep],
        [payload],
        fmt="json_schema",
        prev_context=(),
        next_context=(),
        retry_feedback=(),
    )
    assert sys_avoid == sys_base
    assert "bahwasanya" not in sys_avoid
    assert "bahwasanya" in user_avoid
    assert "bahwasanya" not in user_base


def test_max_tokens_truncation_bisects_without_refusal_or_format_downgrade() -> None:
    """MAX_TOKENS / length sets truncated=True and bisects without refusal or downgrade."""
    from lokarpg.translators.ai_client import AIClient

    # Unit check _parse_response across providers.
    gem_client = AIClient(
        AIProviderConfig(
            provider="gemini",
            model_id="gemini-2.5-flash",
            api_key=SecretStr("AIzaTruncTest12345"),
        )
    )
    gem_res = gem_client._parse_response(
        {
            "candidates": [
                {
                    "finishReason": "MAX_TOKENS",
                    "content": {"parts": [{"text": '{"translations": [{"id": 0, "text": "Ha'}]},
                }
            ]
        }
    )
    assert gem_res.truncated is True
    assert gem_res.refused is False

    oai_client = AIClient(
        AIProviderConfig(
            provider="openai_compat",
            model_id="gpt-4o-mini",
            api_key=SecretStr("sk-trunc-test-12345"),
        )
    )
    oai_res = oai_client._parse_response(
        {
            "choices": [
                {
                    "finish_reason": "length",
                    "message": {"content": '{"translations": [{"id": 0'},
                }
            ]
        }
    )
    assert oai_res.truncated is True
    assert oai_res.refused is False

    anth_res = oai_client._parse_response(
        {
            "stop_reason": "max_tokens",
            "choices": [{"finish_reason": "stop", "message": {"content": "partial"}}],
        }
    )
    assert anth_res.truncated is True
    assert anth_res.refused is False

    ollama_client = AIClient(
        AIProviderConfig(
            provider="ollama",
            model_id="gemma3:4b",
        )
    )
    ollama_res = ollama_client._parse_response(
        {"done_reason": "length", "message": {"content": "partial"}}
    )
    assert ollama_res.truncated is True
    assert ollama_res.refused is False

    # End-to-end bisection test: 2-item batch hits MAX_TOKENS on first call,
    # then bisects into 2 singletons while keeping json_schema and refused == 0.
    seen_formats: list[bool] = []
    call_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        body = json.loads(request.content.decode("utf-8"))
        has_schema = "responseSchema" in body.get("generationConfig", {})
        seen_formats.append(has_schema)
        if call_count == 1:
            return httpx.Response(
                200,
                json={
                    "candidates": [
                        {
                            "finishReason": "MAX_TOKENS",
                            "content": {"parts": [{"text": '{"translations": [{"id": 0'}]},
                        }
                    ]
                },
            )
        text = "Halo dunia!" if call_count == 2 else "Sampai jumpa!"
        payload = json.dumps({"translations": [{"id": 0, "text": text}]})
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "finishReason": "STOP",
                        "content": {"parts": [{"text": payload}]},
                    }
                ]
            },
        )

    cfg = AIProviderConfig(
        provider="gemini",
        model_id="gemini-2.5-flash",
        api_key=SecretStr("AIzaTruncBisect12345"),
        output_format="json_schema",
        rpm_limit=0,
        tpm_limit=0,
    )

    async def run_bisect() -> BatchTranslationResult:
        _, clk, slp = _instant_clock_and_sleep()
        async with AITranslator(
            cfg,
            style_profile=_make_sample_profile(),
            transport=httpx.MockTransport(handler),
            sleep_fn=slp,
            clock=clk,
            use_short_phrases=False,
        ) as tr:
            return await tr.translate_batch(
                [
                    TranslationItem(
                        unit_id="tr_1",
                        source_text="Hello world!",
                        bucket="DIALOGUE",
                        speaker="Aldric",
                    ),
                    TranslationItem(
                        unit_id="tr_2",
                        source_text="See you later!",
                        bucket="DIALOGUE",
                        speaker="Aldric",
                    ),
                ]
            )

    res = asyncio.run(run_bisect())
    assert call_count == 3
    assert all(seen_formats), f"json_schema was downgraded: {seen_formats}"
    assert res.stats.get("refused", 0) == 0
    assert [r.translated_text for r in res.results] == ["Halo dunia!", "Sampai jumpa!"]
    assert all(not r.quarantined for r in res.results)


def test_t_tag_protected_term_survival_and_prompt_rule() -> None:
    """Missing <T0> replaced by unrelated noun fails Layer 1; verbatim term or intact tag passes."""
    from lokarpg.translators.ai_translator import (
        _CRITICAL_REPAIR_QA_CODES,
        _INDONESIAN_PRAGMATIC_RULES,
    )

    assert "qa_midword_truncation" in _CRITICAL_REPAIR_QA_CODES
    assert "apply <glossary> only for proper names" in _INDONESIAN_PRAGMATIC_RULES

    # Case 1: LLM replaces <T0> ("Planet Popstar") with "bantal" -> rejected & retried -> fixed.
    attempts = 0

    def handler_retry(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            reply = json.dumps({"translations": [{"id": 0, "text": "Dia tinggal di bantal."}]})
        else:
            reply = json.dumps({"translations": [{"id": 0, "text": "Dia tinggal di <T0>."}]})
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": reply}}]},
        )

    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-4o-mini",
        api_key=SecretStr("sk-ttag-test-12345"),
        output_format="json_schema",
        rpm_limit=0,
        tpm_limit=0,
    )

    async def run_case(handler_fn: Any) -> BatchTranslationResult:
        _, clk, slp = _instant_clock_and_sleep()
        async with AITranslator(
            cfg,
            style_profile=_make_sample_profile(),
            transport=httpx.MockTransport(handler_fn),
            sleep_fn=slp,
            clock=clk,
            use_short_phrases=False,
        ) as tr:
            return await tr.translate_batch(
                [
                    TranslationItem(
                        unit_id="ttag_1",
                        source_text="She lives on Planet Popstar.",
                        bucket="DIALOGUE",
                        speaker="Aldric",
                        protected_terms=("Planet Popstar",),
                    )
                ]
            )

    res_retry = asyncio.run(run_case(handler_retry))
    assert attempts == 2
    assert res_retry.results[0].translated_text == "Dia tinggal di Planet Popstar."
    assert not res_retry.results[0].quarantined

    # Case 2: LLM drops <T0> tag but writes "Planet Popstar" verbatim -> allowed without retry.
    verbatim_calls = 0

    def handler_verbatim(request: httpx.Request) -> httpx.Response:
        nonlocal verbatim_calls
        verbatim_calls += 1
        reply = json.dumps({"translations": [{"id": 0, "text": "Dia tinggal di Planet Popstar."}]})
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": reply}}]},
        )

    res_verbatim = asyncio.run(run_case(handler_verbatim))
    assert verbatim_calls == 1
    assert res_verbatim.results[0].translated_text == "Dia tinggal di Planet Popstar."
    assert not res_verbatim.results[0].quarantined


def test_hotfix_d2_prompt_rules_collective_repair_row_context_and_profiler_clause() -> None:
    """Hotfix D2: 4 prompt rules, prev/next in collective repair rows, and profiler quote clause."""
    from lokarpg.core.models import (
        DatabaseTerms,
        FontInfo,
        LogicScanReport,
        ParsedProject,
        PluginFlags,
        ProjectProfile,
    )
    from lokarpg.translators.ai_translator import (
        _INDONESIAN_PRAGMATIC_RULES,
        _QA_RETRY_CODES,
    )
    from lokarpg.translators.profiler import _build_profiler_prompts

    # qa_narrator_slang_warning must NOT be in _QA_RETRY_CODES.
    assert "qa_narrator_slang_warning" not in _QA_RETRY_CODES

    # 4 compact rules in static _INDONESIAN_PRAGMATIC_RULES.
    rules_lower = _INDONESIAN_PRAGMATIC_RULES.lower()
    assert "use neutral standard indonesian for narrator lines." in rules_lower
    assert "bodo amat" not in rules_lower
    assert "pertahanin" in rules_lower or "gitu" in rules_lower
    assert "sekali lagi" in rules_lower and "sama sekali" in rules_lower
    assert "beruang" in rules_lower

    # Profiler prompt includes quoted song/minigame title mode='keep' clause.
    parsed = ParsedProject(
        profile=ProjectProfile(
            project_root=".",
            app_root=".",
            data_dir=".",
            engine="mv",
            game_title="Test",
            plugins=PluginFlags(),
            font=FontInfo(),
            database=DatabaseTerms(),
        ),
        logic_scan=LogicScanReport(),
        units=(),
    )
    prof_sys, _ = _build_profiler_prompts(parsed, [], {})
    assert "quoted" in prof_sys.lower() and "mode='keep'" in prof_sys

    # Collective repair serializes row_prev/row_next (capped at 120 chars) into target_rows.
    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-4o-mini",
        api_key=SecretStr("sk-d2-repair-12345"),
        output_format="json_schema",
        rpm_limit=0,
        tpm_limit=0,
    )
    seen_user_prompts: list[str] = []
    call_idx = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_idx
        call_idx += 1
        body = json.loads(request.content.decode("utf-8"))
        seen_user_prompts.append(body["messages"][1]["content"])
        if call_idx == 1:
            # Trigger qa_lost_number on item 1 so it enters collective repair_queue.
            reply = json.dumps(
                {
                    "translations": [
                        {"id": 0, "text": "Selamat datang di toko."},
                        {"id": 1, "text": "Harganya murah sekali."},
                        {"id": 2, "text": "Terima kasih sudah berkunjung."},
                    ]
                }
            )
        else:
            reply = json.dumps({"translations": [{"id": 0, "text": "Harganya 500 koin."}]})
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": reply}}]},
        )

    async def run_repair() -> BatchTranslationResult:
        _, clk, slp = _instant_clock_and_sleep()
        async with AITranslator(
            cfg,
            style_profile=_make_sample_profile(),
            transport=httpx.MockTransport(handler),
            sleep_fn=slp,
            clock=clk,
            use_short_phrases=False,
        ) as tr:
            return await tr.translate_batch(
                [
                    TranslationItem(
                        unit_id="r_0",
                        source_text="Welcome to the shop. " + ("A" * 130) + ".",
                        bucket="DIALOGUE",
                        speaker="Clerk",
                    ),
                    TranslationItem(
                        unit_id="r_1",
                        source_text="It costs 500 coins.",
                        bucket="DIALOGUE",
                        speaker="Clerk",
                    ),
                    TranslationItem(
                        unit_id="r_2",
                        source_text="Thank you for visiting.",
                        bucket="DIALOGUE",
                        speaker="Clerk",
                    ),
                ]
            )

    res = asyncio.run(run_repair())
    assert call_idx == 2
    assert res.results[1].translated_text == "Harganya 500 koin."
    repair_prompt = seen_user_prompts[1]
    assert '"prev":' in repair_prompt
    assert '"next":"Thank you for visiting."' in repair_prompt
    # Verify prev was truncated to <= 120 chars.
    for line in repair_prompt.splitlines():
        if line.startswith("{") and '"prev":' in line:
            parsed_row = json.loads(line)
            assert len(parsed_row["prev"]) <= 120


def test_hotfix_d3_pause_prompt_guard_and_forbidden_format_critical_repair() -> None:
    """Hotfix D3 + Wave 1B: <Y#> pause guard and qa_glued_escape_clitic critical repair."""
    from lokarpg.translators.ai_translator import (
        _CRITICAL_REPAIR_QA_CODES,
        _UNIVERSAL_CRITICAL_QA_CODES,
    )

    assert "qa_glued_escape_clitic" in _CRITICAL_REPAIR_QA_CODES
    assert "qa_glued_escape_clitic" in _UNIVERSAL_CRITICAL_QA_CODES
    assert "qa_forbidden_format" not in _CRITICAL_REPAIR_QA_CODES

    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-4o-mini",
        api_key=SecretStr("sk-d3-repair-12345"),
        output_format="json_schema",
        rpm_limit=0,
        tpm_limit=0,
    )
    call_idx = 0
    seen_system_prompts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_idx
        call_idx += 1
        body = json.loads(request.content.decode("utf-8"))
        seen_system_prompts.append(body["messages"][0]["content"])
        if call_idx == 1:
            # First pass returns a structural glued escape clitic ("<N1>ku") -> critical repair.
            reply = json.dumps({"translations": [{"id": 0, "text": "Itu milik <N1>ku sekarang."}]})
        else:
            reply = json.dumps({"translations": [{"id": 0, "text": "Itu milik <N1> ku sekarang."}]})
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": reply}}]},
        )

    async def run() -> BatchTranslationResult:
        _, clk, slp = _instant_clock_and_sleep()
        async with AITranslator(
            cfg,
            style_profile=_make_sample_profile(),
            transport=httpx.MockTransport(handler),
            sleep_fn=slp,
            clock=clk,
            use_short_phrases=False,
        ) as tr:
            assert tr.qa_retry_enabled is False
            return await tr.translate_batch(
                [
                    TranslationItem(
                        unit_id="d3_ff_1",
                        source_text=r"That belongs to \N[1] right now.",
                        bucket="DIALOGUE",
                        speaker="Hero",
                    )
                ]
            )

    res = asyncio.run(run())
    assert call_idx == 2
    assert res.results[0].translated_text == r"Itu milik \N[1] ku sekarang."
    sys_prompt = seen_system_prompts[0]
    assert "<Y#>" in sys_prompt
    assert "pause" in sys_prompt.lower()


def test_hotfix_d4_profiler_temperature_zero_tier_guidance_and_universal_midword_gate() -> None:
    """Hotfix D4: profiler forces temperature 0.0, tightens tier_1 criteria, and gates midword."""
    from lokarpg.translators.ai_translator import _UNIVERSAL_CRITICAL_QA_CODES

    assert "qa_midword_truncation" in _UNIVERSAL_CRITICAL_QA_CODES

    seen_bodies: list[dict[str, Any]] = []
    valid_profile_json = json.dumps(
        {
            "genre_and_tone": "Cozy adventure with friendly peers",
            "default_casualness_tier": "tier_2_santai_natural",
            "genre_guard": "Keep everyday modern Indonesian natural.",
            "pronoun_entries": [],
            "glossary_entries": [],
        }
    )

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_bodies.append(body)
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": valid_profile_json}}]
            },
        )

    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-4o-mini",
        api_key=SecretStr("sk-d4-prof-12345"),
        temperature=0.7,
        output_format="json_schema",
        rpm_limit=0,
        tpm_limit=0,
    )
    parsed = extract_project(inspect_project(FIXTURE_ROOT))

    async def run_real_client() -> GameStyleProfile:
        _, clk, slp = _instant_clock_and_sleep()
        profiler = GameStyleProfiler(
            cfg,
            transport=httpx.MockTransport(handler),
            sleep_fn=slp,
            clock=clk,
        )
        return await profiler.profile_project(parsed)

    prof = asyncio.run(run_real_client())
    assert prof.default_casualness_tier == "tier_2_santai_natural"
    assert len(seen_bodies) == 1
    assert seen_bodies[0].get("temperature") == 0.0
    sys_msg = seen_bodies[0]["messages"][0]["content"]
    assert "majority" in sys_msg.lower()
    assert "tier_1_sopan_santai" in sys_msg
    assert "tier_2_santai_natural" in sys_msg

    # Custom fake client without temperature_override kwarg must still work cleanly.
    class _LegacyFakeClient:
        def __init__(self) -> None:
            self.called = False

        async def complete(
            self,
            *,
            system_prompt: str,
            user_prompt: str,
            stage: str,
            json_schema: dict[str, Any] | None = None,
            schema_name: str = "",
        ) -> Any:
            self.called = True
            return type("Res", (), {"refused": False, "text": valid_profile_json})()

    legacy = _LegacyFakeClient()
    prof_legacy = asyncio.run(GameStyleProfiler(cfg, client=legacy).profile_project(parsed))  # type: ignore[arg-type]
    assert legacy.called is True
    assert prof_legacy.default_casualness_tier == "tier_2_santai_natural"


def test_ai_retry_feedback_translates_raw_escapes_to_placeholders_and_pause_rule() -> None:
    """Retry feedback maps raw escapes to <Y#> placeholders without confusing raw backslash tags."""
    from lokarpg.core.shield import shield_text
    from lokarpg.core.validator import validate_translation
    from lokarpg.translators.ai_translator import (
        _PAUSE_PLACEHOLDER_RULE,
        _format_retry_feedback,
    )

    low_rule = _PAUSE_PLACEHOLDER_RULE.lower()
    assert "<y#>" in low_rule
    assert "pause" in low_rule
    assert "style" in low_rule or "italic" in low_rule

    payload = shield_text(r"where\fi are\fi you from?", mode="ai")
    res = validate_translation(payload.normalization.normalized_body, "kamu berasal dari mana?")
    assert not res.valid

    fb = _format_retry_feedback(False, None, res.issues, inline_map=payload.inline_map)
    joined = "\n".join(fb)
    assert "<Y1>" in joined and "<Y2>" in joined
    assert r"\fi" not in joined and r"\\fi" not in joined
    assert "backslash" in joined.lower() or "raw" in joined.lower()

    p_pause = shield_text(r"Wait,\. really?", mode="ai")
    res_pause = validate_translation(p_pause.normalization.normalized_body, r"\.Tunggu, beneran?")
    fb_pause = _format_retry_feedback(False, None, res_pause.issues, inline_map=p_pause.inline_map)
    joined_pause = "\n".join(fb_pause)
    assert "<Y1>" in joined_pause
    assert r"\." not in joined_pause

    # Legacy 3-arg call continues working unchanged.
    assert _format_retry_feedback(False, "timeout", ()) == (
        "Previous attempt failed (timeout). Return a valid translation.",
    )


def test_ai_translator_runs_fix_duplicate_negations() -> None:
    """AITranslator applies _fix_duplicate_negations so 'Jangan JANGAN ...' is deduplicated."""
    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-4o-mini",
        api_key=SecretStr("sk-dup-neg-12345"),
        output_format="json_schema",
        rpm_limit=0,
        tpm_limit=0,
    )

    def handler(_request: httpx.Request) -> httpx.Response:
        reply = json.dumps(
            {
                "translations": [
                    {"id": 0, "text": "Jangan JANGAN pergi!"},
                    {"id": 1, "text": "tidak tidak mau!"},
                    {"id": 2, "text": "Jangan jangan dia lupa."},
                ]
            }
        )
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": reply}}]},
        )

    async def run() -> BatchTranslationResult:
        _, clk, slp = _instant_clock_and_sleep()
        async with AITranslator(
            cfg,
            style_profile=_make_sample_profile(),
            transport=httpx.MockTransport(handler),
            sleep_fn=slp,
            clock=clk,
            use_short_phrases=False,
        ) as tr:
            return await tr.translate_batch(
                [
                    TranslationItem(
                        unit_id="dn_0",
                        source_text="Don't go!",
                        bucket="DIALOGUE",
                        speaker="Hero",
                    ),
                    TranslationItem(
                        unit_id="dn_1",
                        source_text="No way!",
                        bucket="DIALOGUE",
                        speaker="Hero",
                    ),
                    TranslationItem(
                        unit_id="dn_2",
                        source_text="Maybe she forgot.",
                        bucket="DIALOGUE",
                        speaker="Hero",
                    ),
                ]
            )

    res = asyncio.run(run())
    by_id = {r.unit_id: r for r in res.results}
    assert by_id["dn_0"].translated_text == "JANGAN pergi!"
    assert by_id["dn_1"].translated_text == "Tidak mau!"
    assert by_id["dn_2"].translated_text == "Jangan jangan dia lupa."


def test_ai_repair_queue_handles_glued_entity_and_untranslated_without_premature_cache(
    tmp_path: Path,
) -> None:
    """qa_glued_entity & qa_untranslated_exact trigger repair_queue without early cache commit."""
    from lokarpg.translators.ai_translator import _CRITICAL_REPAIR_QA_CODES

    assert "qa_glued_entity" in _CRITICAL_REPAIR_QA_CODES
    assert "qa_untranslated_exact" in _CRITICAL_REPAIR_QA_CODES

    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-4o-mini",
        api_key=SecretStr("sk-qa-repair-cache-12345"),
        output_format="json_schema",
        rpm_limit=0,
        tpm_limit=0,
    )
    call_idx = 0
    committed_batches: list[list[tuple[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_idx
        call_idx += 1
        body = json.loads(request.content.decode("utf-8"))
        sys_msg = body["messages"][0]["content"]
        if call_idx == 1:
            reply = json.dumps(
                {
                    "translations": [
                        {"id": 0, "text": "Awas, KaitoKaito!"},
                        {"id": 1, "text": "Please leave all your weapons at the entrance."},
                    ]
                }
            )
        else:
            assert "qa_glued_entity" in body["messages"][1]["content"]
            assert "qa_untranslated_exact" in body["messages"][1]["content"]
            assert "<Y#>" in sys_msg
            reply = json.dumps(
                {
                    "translations": [
                        {"id": 0, "text": "Awas, Kaito!"},
                        {"id": 1, "text": "Tolong tinggalkan semua senjatamu di pintu masuk."},
                    ]
                }
            )
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": reply}}]},
        )

    db_path = tmp_path / "repair_cache.db"
    items = [
        TranslationItem(
            unit_id="qr_0",
            source_text="Look out!",
            bucket="DIALOGUE",
            speaker="Aldric",
        ),
        TranslationItem(
            unit_id="qr_1",
            source_text="Please leave all your weapons at the entrance.",
            bucket="DIALOGUE",
            speaker="Guard",
        ),
    ]

    async def run() -> BatchTranslationResult:
        _, clk, slp = _instant_clock_and_sleep()
        with TranslationCache(db_path) as cache:
            async with AITranslator(
                cfg,
                style_profile=_make_sample_profile(),
                cache=cache,
                transport=httpx.MockTransport(handler),
                sleep_fn=slp,
                clock=clk,
                use_short_phrases=False,
            ) as tr:
                orig_commit = tr._commit_valid_results

                async def spy_commit(writer: Any, accepted: Any) -> None:
                    committed_batches.append(
                        [(it.unit_id, res.translated_text) for it, res in accepted]
                    )
                    await orig_commit(writer, accepted)

                tr._commit_valid_results = spy_commit  # type: ignore[method-assign]
                return await tr.translate_batch(items)

    res = asyncio.run(run())
    assert call_idx == 2
    by_id = {r.unit_id: r for r in res.results}
    assert by_id["qr_0"].translated_text == "Awas, Kaito!"
    assert by_id["qr_1"].translated_text == "Tolong tinggalkan semua senjatamu di pintu masuk."
    flat_commits = [pair for batch in committed_batches for pair in batch]
    assert ("qr_0", "Awas, KaitoKaito!") not in flat_commits
    assert ("qr_1", "Please leave all your weapons at the entrance.") not in flat_commits
    assert ("qr_0", "Awas, Kaito!") in flat_commits
    assert ("qr_1", "Tolong tinggalkan semua senjatamu di pintu masuk.") in flat_commits

    # Failed repair still restores qa_fallback cleanly without quarantining.
    fail_db = tmp_path / "repair_fallback.db"
    fail_calls = 0

    def fail_repair_handler(_request: httpx.Request) -> httpx.Response:
        nonlocal fail_calls
        fail_calls += 1
        if fail_calls == 1:
            reply = json.dumps(
                {
                    "translations": [
                        {"id": 0, "text": "Awas, KaitoKaito!"},
                    ]
                }
            )
            return httpx.Response(
                200,
                json={"choices": [{"finish_reason": "stop", "message": {"content": reply}}]},
            )
        return httpx.Response(500, json={"error": "repair backend down"})

    async def run_fail_repair() -> BatchTranslationResult:
        _, clk, slp = _instant_clock_and_sleep()
        with TranslationCache(fail_db) as cache:
            async with AITranslator(
                cfg,
                style_profile=_make_sample_profile(),
                cache=cache,
                transport=httpx.MockTransport(fail_repair_handler),
                sleep_fn=slp,
                clock=clk,
                use_short_phrases=False,
            ) as tr:
                return await tr.translate_batch([items[0]])

    fail_res = asyncio.run(run_fail_repair())
    assert fail_res.results[0].quarantined is False
    assert fail_res.results[0].translated_text == "Awas, KaitoKaito!"


def test_ai_system_prompt_preserves_v031_core_quality_rules_and_length() -> None:
    """Static json_schema system_prompt preserves core v0.3.1 rules within 3700-4200 chars."""
    from lokarpg.core.shield import shield_text
    from lokarpg.translators.ai_translator import (
        _INDONESIAN_PRAGMATIC_RULES,
        _NO_NEW_TAG_RULE,
        _PreparedItem,
    )

    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-4o-mini",
        api_key=SecretStr("sk-prompt-len-12345"),
        output_format="json_schema",
    )
    tr = AITranslator(cfg)
    item = TranslationItem(
        unit_id="p_0", source_text="Hello there.", bucket="DIALOGUE", speaker="Hero"
    )
    payload = shield_text(item.source_text, mode="ai")
    prep = _PreparedItem(index=0, item=item, state=payload.normalization)
    sys_prompt, _ = tr._build_prompts(
        [prep],
        [payload],
        fmt="json_schema",
        prev_context=(),
        next_context=(),
    )

    assert 3700 <= len(sys_prompt) <= 4200, f"system_prompt len={len(sys_prompt)}"
    low_rules = _INDONESIAN_PRAGMATIC_RULES.lower()
    assert "merge or split choppy clauses" in low_rules
    assert "100% ending punctuation parity" in low_rules
    assert "in the same sentence or speaker" in low_rules
    assert "never hyphenated after escape tags" in low_rules
    assert "never leave common english nouns untranslated" in low_rules
    assert "do not add colon labels, asterisks, or closing tags" in _NO_NEW_TAG_RULE.lower()


def test_ai_translator_subbatch_waits_breaker_cooldown_and_recovers_without_quarantine() -> None:
    calls = 0
    cooldown_events: list[tuple[float, int, int, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls <= 2:
            return httpx.Response(503, text="Service Unavailable")
        body = json.loads(request.content.decode("utf-8"))
        user_text = body["messages"][-1]["content"]
        replies = []
        for line in user_text.splitlines():
            if line.startswith('{"id":'):
                obj = json.loads(line)
                replies.append({"id": obj["id"], "text": f"Terjemahan {obj['id']}."})
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": json.dumps({"translations": replies})},
                    }
                ]
            },
        )

    sleeps, clock, sleep_fn = _instant_clock_and_sleep()
    breaker = CircuitBreaker(
        failure_threshold=1,
        cooldown_seconds=30.0,
        jitter_ratio=0.0,
        clock=clock,  # type: ignore[arg-type]
    )
    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-4o-mini",
        api_key=SecretStr("sk-cooldown-recover-1234"),
        base_url="https://api.example.invalid/v1",
        rpm_limit=0,
        tpm_limit=0,
    )
    items = [
        TranslationItem(
            unit_id=f"m13_{i}",
            source_text=f"Move ship direction {i}.",
            bucket="DIALOGUE",
            file_name="Map013.json",
        )
        for i in range(5)
    ]

    async def run() -> BatchTranslationResult:
        client = AIClient(
            cfg,
            transport=httpx.MockTransport(handler),
            circuit_breaker=breaker,
            sleep_fn=sleep_fn,  # type: ignore[arg-type]
            clock=clock,  # type: ignore[arg-type]
            rng=lambda: 0.0,
            max_retries=1,
        )
        async with AITranslator(
            cfg,
            style_profile=_make_sample_profile(),
            client=client,
            sleep_fn=sleep_fn,  # type: ignore[arg-type]
            clock=clock,  # type: ignore[arg-type]
            max_cooldown_cycles=2,
            on_cooldown_wait=lambda w, cyc, mx, rsn: cooldown_events.append((w, cyc, mx, rsn)),
        ) as translator:
            return await translator.translate_batch(items)

    res = asyncio.run(run())
    assert calls == 3
    assert all(not r.quarantined for r in res.results)
    assert res.stats["quarantined"] == 0
    assert breaker.state == "closed"
    assert any(s >= 30.0 for s in sleeps)
    assert len(cooldown_events) >= 1


def test_ai_translator_subbatch_quarantines_only_after_cooldown_cycles_exhausted() -> None:
    calls = 0

    def handler_always_503(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(503, text="Still Unavailable")

    sleeps, clock, sleep_fn = _instant_clock_and_sleep()
    breaker = CircuitBreaker(
        failure_threshold=1,
        cooldown_seconds=10.0,
        jitter_ratio=0.0,
        clock=clock,  # type: ignore[arg-type]
    )
    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-4o-mini",
        api_key=SecretStr("sk-cooldown-exhaust-1234"),
        base_url="https://api.example.invalid/v1",
        rpm_limit=0,
        tpm_limit=0,
    )
    items = [
        TranslationItem(
            unit_id=f"ex_{i}",
            source_text=f"Sail vessel north {i}.",
            bucket="DIALOGUE",
            file_name="Map014.json",
        )
        for i in range(4)
    ]

    async def run() -> BatchTranslationResult:
        client = AIClient(
            cfg,
            transport=httpx.MockTransport(handler_always_503),
            circuit_breaker=breaker,
            sleep_fn=sleep_fn,  # type: ignore[arg-type]
            clock=clock,  # type: ignore[arg-type]
            rng=lambda: 0.0,
            max_retries=1,
        )
        async with AITranslator(
            cfg,
            style_profile=_make_sample_profile(),
            client=client,
            sleep_fn=sleep_fn,  # type: ignore[arg-type]
            clock=clock,  # type: ignore[arg-type]
            max_cooldown_cycles=2,
        ) as translator:
            return await translator.translate_batch(items)

    res = asyncio.run(run())
    # 1 initial round (2 attempts) + 2 cooldown cycles (2 attempts each) = 6 HTTP calls.
    assert calls == 6
    assert sum(1 for s in sleeps if s >= 10.0) == 2
    assert all(r.quarantined and r.qa_flags == ("quarantined_fallback_en",) for r in res.results)
    assert res.stats["quarantined"] == 4


def test_ai_translator_preopened_breaker_waits_cooldown_and_respects_cancel_signal() -> None:
    import time

    def handler_ok(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        user_text = body["messages"][-1]["content"]
        replies = [
            {"id": json.loads(line)["id"], "text": "Siap berlayar."}
            for line in user_text.splitlines()
            if line.startswith('{"id":')
        ]
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": json.dumps({"translations": replies})},
                    }
                ]
            },
        )

    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-4o-mini",
        api_key=SecretStr("sk-cancel-cooldown-1234"),
        base_url="https://api.example.invalid/v1",
        rpm_limit=0,
        tpm_limit=0,
    )
    items = [TranslationItem(unit_id="c0", source_text="Board the ship.", bucket="DIALOGUE")]

    async def run_cancel() -> float:
        breaker = CircuitBreaker(failure_threshold=1, cooldown_seconds=60.0, jitter_ratio=0.0)
        breaker.record_failure()
        assert breaker.state == "open"
        cancel_ev = asyncio.Event()
        client = AIClient(
            cfg,
            transport=httpx.MockTransport(handler_ok),
            circuit_breaker=breaker,
            max_retries=1,
        )
        t0 = time.monotonic()

        async def trigger_cancel() -> None:
            await asyncio.sleep(0.05)
            cancel_ev.set()

        async with AITranslator(
            cfg,
            style_profile=_make_sample_profile(),
            client=client,
            max_cooldown_cycles=2,
            cancel_event=cancel_ev,
        ) as translator:
            canceller = asyncio.create_task(trigger_cancel())
            try:
                with pytest.raises(asyncio.CancelledError):
                    await translator.translate_batch(items)
            finally:
                await canceller
        return time.monotonic() - t0

    elapsed = asyncio.run(run_cancel())
    assert elapsed < 1.0


def test_job_manager_ai_503_cooldown_recovery_and_cancel_logs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import shutil
    import time

    import lokarpg.translators.ai_client as ai_client_mod
    from lokarpg.translators.ai_client import DEFAULT_RATE_LIMITS_BY_PROVIDER
    from lokarpg.translators.base import CircuitBreaker as RealBreaker
    from lokarpg.web.job_manager import JobManager
    from lokarpg.web.security import CredentialStore

    monkeypatch.setitem(DEFAULT_RATE_LIMITS_BY_PROVIDER, "gemini", (60000, None))
    monkeypatch.setattr(
        ai_client_mod,
        "CircuitBreaker",
        lambda **kw: RealBreaker(
            failure_threshold=1,
            cooldown_seconds=0.05,
            jitter_ratio=0.0,
            clock=kw.get("clock", RealBreaker()._clock),
            rng=lambda: 0.0,
        ),
    )
    game_root = tmp_path / "ai_503_game"
    shutil.copytree(FIXTURE_ROOT, game_root)

    # 1. Stage 1 & Stage 2 transient 503 recover without failing job or quarantining units.
    calls = 0

    def handler_recover(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        body = json.loads(request.content.decode("utf-8"))
        sys_text = body.get("systemInstruction", {}).get("parts", [{}])[0].get("text", "")
        if "localization director" in sys_text:
            if calls <= 2:
                return httpx.Response(503, headers={"Retry-After": "0.01"}, text="Busy")
            return httpx.Response(
                200,
                json={
                    "candidates": [
                        {
                            "finishReason": "STOP",
                            "content": {
                                "parts": [
                                    {
                                        "text": json.dumps(
                                            {
                                                "genre_and_tone": "Fantasy RPG",
                                                "default_casualness_tier": "tier_2_santai_natural",
                                                "genre_guard": "",
                                                "pronoun_entries": [],
                                                "glossary_entries": [],
                                            }
                                        )
                                    }
                                ]
                            },
                        }
                    ]
                },
            )
        if calls in (4, 5, 6, 7):
            return httpx.Response(503, headers={"Retry-After": "0.01"}, text="Busy Stage 2")
        user_text = body["contents"][0]["parts"][0]["text"]
        rows = []
        for line in user_text.splitlines():
            if line.startswith('{"id":'):
                obj = json.loads(line)
                rows.append({"id": obj["id"], "text": f"ID: {obj['text']}"})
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

    store = CredentialStore(keyring_backend=None, environ={})
    store.set_key("gemini", "AIzaTestStage12Recover503", persist="session")
    jm = JobManager(
        credential_store=store,
        transport=httpx.MockTransport(handler_recover),
        keepalive_interval=0.05,
    )

    async def run_recover_job() -> Any:
        try:
            scan = await jm.register_scan(project_path=game_root, provider="gemini")
            snap = await jm.start_job(scan_id=scan.scan_id, mode="ai", provider="gemini")
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                cur = jm.get_snapshot(snap.job_id)
                if cur.status in {"completed", "failed", "cancelled", "paused"}:
                    return cur
                await asyncio.sleep(0.02)
            return jm.get_snapshot(snap.job_id)
        finally:
            await jm.shutdown()

    done_snap = asyncio.run(run_recover_job())
    assert done_snap.status == "completed", (
        f"Expected completed, got {done_snap.status!r} "
        f"(pause_reason={done_snap.pause_reason!r}, error={done_snap.error!r})"
    )
    assert done_snap.quarantined_units == 0
    assert done_snap.timing_breakdown is not None
    assert done_snap.timing_breakdown.rate_limit_429_count == 0
    event_msgs = [ev.message for ev in done_snap.recent_events]
    assert any("HTTP 503" in m for m in event_msgs)
    assert all("RPM ->" not in m for m in event_msgs if "HTTP 503" in m)

    # 2. Cancelling a job during AI cooldown wait exits promptly and emits cooldown event.
    monkeypatch.setattr(
        ai_client_mod,
        "CircuitBreaker",
        lambda **kw: RealBreaker(
            failure_threshold=1,
            cooldown_seconds=30.0,
            jitter_ratio=0.0,
            clock=kw.get("clock", RealBreaker()._clock),
            rng=lambda: 0.0,
        ),
    )

    def handler_always_503(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, headers={"Retry-After": "0.01"}, text="Down")

    jm_cancel = JobManager(
        credential_store=store,
        transport=httpx.MockTransport(handler_always_503),
        keepalive_interval=0.05,
    )

    async def run_cancel_job() -> tuple[Any, float]:
        try:
            scan = await jm_cancel.register_scan(project_path=game_root, provider="gemini")
            snap = await jm_cancel.start_job(
                scan_id=scan.scan_id,
                mode="ai",
                provider="gemini",
                profile_yaml=GameStyleProfile(genre_and_tone="Fantasy RPG").to_yaml(),
            )
            cooldown_seen = False
            cooldown_deadline = time.monotonic() + 5.0
            while time.monotonic() < cooldown_deadline:
                cur = jm_cancel.get_snapshot(snap.job_id)
                if any("cooldown" in ev.message.lower() for ev in cur.recent_events):
                    cooldown_seen = True
                    break
                await asyncio.sleep(0.01)
            assert cooldown_seen, "Cooldown event was not emitted before cancel_job()"
            t0 = time.monotonic()
            jm_cancel.cancel_job(snap.job_id)
            cancel_deadline = t0 + 3.0
            while time.monotonic() < cancel_deadline:
                cur = jm_cancel.get_snapshot(snap.job_id)
                if cur.status == "cancelled":
                    return cur, time.monotonic() - t0
                await asyncio.sleep(0.01)
            return jm_cancel.get_snapshot(snap.job_id), time.monotonic() - t0
        finally:
            await jm_cancel.shutdown()

    cancel_snap, cancel_elapsed = asyncio.run(run_cancel_job())
    assert cancel_snap.status == "cancelled"
    assert cancel_elapsed < 2.0
    assert any("cooldown" in ev.message.lower() for ev in cancel_snap.recent_events)


def test_speaker_role_dedup_isolates_escapes_and_custom_rules_cache_safety(
    tmp_path: Path,
) -> None:
    """Escaped :speaker labels bypass plain role dedup; custom replacements protect escapes."""
    from lokarpg.core.custom_rules import CustomQARules

    prof_a = GameStyleProfile(genre_and_tone="Fantasy RPG", prompt_avoid_words=("bahwasanya",))
    prof_b = GameStyleProfile(genre_and_tone="Fantasy RPG", prompt_avoid_words=("senantiasa",))
    assert prof_a.profile_hash() != prof_b.profile_hash()

    seen_batches: list[list[str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        user_msg = body["messages"][1]["content"]
        rows = [json.loads(line) for line in user_msg.splitlines() if line.startswith('{"id":')]
        seen_batches.append([row["text"] for row in rows])
        items_out = []
        for row in rows:
            txt = row["text"]
            translated = txt.replace("Guard", "Penjaga").replace(" at ", " di ")
            items_out.append({"id": row["id"], "text": translated})
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": json.dumps({"translations": items_out})},
                    }
                ]
            },
        )

    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-4o-mini",
        api_key=SecretStr("sk-speaker-escape-12345"),
        output_format="json_schema",
        rpm_limit=0,
        tpm_limit=0,
    )
    rules_v1 = CustomQARules(
        replacements=({"pattern": r"\bdi\b", "replacement": "pada", "regex": True},)
    )
    rules_v2 = CustomQARules(
        replacements=({"pattern": r"\bdi\b", "replacement": "menuju", "regex": True},)
    )

    async def exercise() -> tuple[dict[str, str], str, str]:
        _, clk, slp = _instant_clock_and_sleep()
        with TranslationCache(tmp_path / "rules.db") as cache:
            async with AITranslator(
                cfg,
                style_profile=prof_a,
                cache=cache,
                transport=httpx.MockTransport(handler),
                sleep_fn=slp,
                clock=clk,
                use_short_phrases=False,
                custom_qa_rules=rules_v1,
            ) as tr1:
                items = [
                    TranslationItem(
                        unit_id="Map001:ev1:speaker",
                        bucket="UI_MENU",
                        source_text=r"\C[1]Guard\C[0] at \N[1]",
                        speaker="Guard",
                    ),
                    TranslationItem(
                        unit_id="Map001:ev2:speaker",
                        bucket="UI_MENU",
                        source_text=r"Guard at \N[1]",
                        speaker="Guard",
                    ),
                ]
                res = await tr1.translate_batch(items)
                key_v1 = tr1._build_key(items[1])
            async with AITranslator(
                cfg,
                style_profile=prof_a,
                cache=cache,
                transport=httpx.MockTransport(handler),
                sleep_fn=slp,
                clock=clk,
                use_short_phrases=False,
                custom_qa_rules=rules_v2,
            ) as tr2:
                key_v2 = tr2._build_key(items[1])
            return ({r.unit_id: r.translated_text for r in res.results}, key_v1, key_v2)

    out_map, key_v1, key_v2 = asyncio.run(exercise())
    assert out_map["Map001:ev1:speaker"] == r"\C[1]Penjaga\C[0] pada \N[1]"
    assert out_map["Map001:ev2:speaker"] == r"Penjaga pada \N[1]"
    assert key_v1 != key_v2


def test_ai_compact_io_target_rows_and_json_separators() -> None:
    """DIALOGUE rows omit bucket; non-DIALOGUE keep bucket; NARRATOR and compact JSON kept."""
    from lokarpg.core.models import GameStyleProfile, PronounRule
    from lokarpg.core.shield import shield_text
    from lokarpg.translators.ai_translator import _PreparedItem

    prof = GameStyleProfile(
        genre_and_tone="dark fantasy",
        pronoun_matrix={
            "NARRATOR": PronounRule(speaker="NARRATOR", self_pronoun="none", other_pronoun="kamu")
        },
    )
    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-4o-mini",
        api_key=SecretStr("sk-compact-io-12345"),
        output_format="json_schema",
    )
    tr = AITranslator(cfg, style_profile=prof)
    items = [
        TranslationItem(
            unit_id="u_dlg", source_text="A cold wind blows.", bucket="DIALOGUE", speaker="NARRATOR"
        ),
        TranslationItem(
            unit_id="u_chc", source_text="Enter the cave", bucket="CHOICE", speaker="NARRATOR"
        ),
        TranslationItem(unit_id="u_ui", source_text="New Game", bucket="UI_MENU", speaker="SYSTEM"),
        TranslationItem(
            unit_id="u_btl", source_text=" casts %1!", bucket="BATTLE_LOG", speaker="SYSTEM"
        ),
        TranslationItem(
            unit_id="u_scr", source_text="Long ago...", bucket="SCROLL", speaker="NARRATOR"
        ),
    ]
    payloads = [shield_text(it.source_text, mode="ai") for it in items]
    preps = [
        _PreparedItem(index=i, item=it, state=p.normalization)
        for i, (it, p) in enumerate(zip(items, payloads))
    ]
    sys_prompt, user_prompt = tr._build_prompts(
        preps,
        payloads,
        fmt="json_schema",
        prev_context=(),
        next_context=(),
    )
    assert 3700 <= len(sys_prompt) <= 4200

    pronoun_line = user_prompt.split("<speaker_pronouns>\n", 1)[1].split(
        "\n</speaker_pronouns>", 1
    )[0]
    assert '": "' not in pronoun_line
    assert '", "' not in pronoun_line

    raw_lines = [
        line
        for line in user_prompt.split("TARGET ITEMS TO TRANSLATE:\n", 1)[1].splitlines()
        if line.strip()
    ]
    assert len(raw_lines) == 5
    for line in raw_lines:
        assert '": "' not in line
        assert '", "' not in line
    rows = [json.loads(line) for line in raw_lines]
    assert "bucket" not in rows[0]
    assert rows[0]["speaker"] == "NARRATOR"
    assert rows[1]["bucket"] == "CHOICE"
    assert rows[2]["bucket"] == "UI_MENU"
    assert rows[3]["bucket"] == "BATTLE_LOG"
    assert rows[4]["bucket"] == "SCROLL"


def test_normalized_pronoun_matrix_lookup_and_hash_stability() -> None:
    """Case-insensitive & face:-prefix normalized lookup without stripping _<index>.

    Also avoids altering existing style profile hashes.
    """
    from lokarpg.core.models import DirectedPronounRule, GameStyleProfile, PronounRule

    prof = GameStyleProfile(
        genre_and_tone="Fantasy",
        pronoun_matrix={
            "Hero": PronounRule(
                speaker="Hero",
                self_pronoun="aku",
                other_pronoun="kamu",
                tone="casual",
                addressee_overrides={
                    "King": DirectedPronounRule(
                        self_pronoun="hamba", other_pronoun="Paduka", tone="formal"
                    ),
                    "face:Mentor_0": DirectedPronounRule(
                        self_pronoun="saya", other_pronoun="Guru", tone="polite"
                    ),
                },
            ),
            "Actor1_0": PronounRule(
                speaker="Actor1_0", self_pronoun="gue", other_pronoun="lo", tone="slang"
            ),
            "face:Actor2_3": PronounRule(
                speaker="face:Actor2_3", self_pronoun="saya", other_pronoun="Anda", tone="formal"
            ),
        },
    )

    assert prof.resolve_speaker_rule("hero") is not None
    assert prof.resolve_speaker_rule("face:hero") is not None
    assert prof.resolve_speaker_rule("face:Actor1_0") is not None
    assert prof.resolve_speaker_rule("Actor1_1") is None
    assert prof.resolve_speaker_rule("Actor1") is None
    assert prof.resolve_speaker_rule("Actor2_3") is not None
    assert prof.resolve_speaker_rule("actor2_3") is not None
    assert prof.resolve_speaker_rule("Actor2_0") is None

    # Directed addressee_overrides match case-insensitively and across face: prefix.
    pr_king = prof.resolve_pronouns("face:hero", "face:king")
    assert pr_king is not None and pr_king.other_pronoun == "Paduka"
    pr_mentor = prof.resolve_pronouns("hero", "mentor_0")
    assert pr_mentor is not None and pr_mentor.other_pronoun == "Guru"

    entry = prof.resolve_pronoun_entry("face:hero", "KING")
    assert entry is not None and entry[2] is True

    # Storage keys and pronoun_matrix_hash remain strictly untouched.
    assert "Hero" in prof.pronoun_matrix
    assert "face:Actor2_3" in prof.pronoun_matrix
    h1 = prof.pronoun_matrix_hash()
    assert prof.pronoun_matrix_hash() == h1


def test_profiler_two_phase_speaker_stratified_and_narrator_only_sampling() -> None:
    """Two-phase sampling guarantees recurring non-NARRATOR speakers and arc coverage.

    Also enforces NARRATOR-only sampling safety.
    """
    from lokarpg.core.models import (
        DatabaseTerms,
        ParsedProject,
        TextUnit,
    )
    from lokarpg.engines.rm_json.inspector import inspect_project
    from lokarpg.engines.rm_json.parser import extract_project
    from lokarpg.translators.profiler import build_profiler_sample

    units: list[TextUnit] = []
    # Map001..Map008: lots of 1-line NPCs and NARRATOR lines.
    for map_idx in range(1, 9):
        fname = f"Map{map_idx:03d}.json"
        for i in range(6):
            units.append(
                TextUnit(
                    unit_id=f"Map{map_idx:03d}:n{i}:p0:cmd0:101:p0",
                    file_name=fname,
                    bucket="DIALOGUE",
                    source_text=f"Narration line {i} in map {map_idx} sets the scene.",
                    speaker="NARRATOR",
                    location=f"Map{map_idx:03d}:n{i}.list[0]",
                )
            )
            units.append(
                TextUnit(
                    unit_id=f"Map{map_idx:03d}:npc{i}:p0:cmd0:101:p0",
                    file_name=fname,
                    bucket="DIALOGUE",
                    source_text=f"Random villager {map_idx}_{i} says hello.",
                    speaker=f"Villager_{map_idx}_{i}",
                    location=f"Map{map_idx:03d}:npc{i}.list[0]",
                )
            )

    # Recurring dominant speakers concentrated in mid/late maps.
    for idx, (fname, txt) in enumerate(
        [
            ("Map004.json", "Huh?"),
            ("Map004.json", "I need you to bring my enchanted lantern before dusk."),
            ("Map005.json", "We have waited for your return through the long winter."),
            ("Map006.json", "Watch out!"),
            ("Map007.json", "I swear my loyalty to the Silver Watch."),
        ]
    ):
        units.append(
            TextUnit(
                unit_id=f"Lyra:{idx}",
                file_name=fname,
                bucket="DIALOGUE",
                source_text=txt,
                speaker="Lyra",
                location=f"{fname}:lyra.list[{idx}]",
            )
        )
    for idx, (fname, txt) in enumerate(
        [
            ("Map003.json", "Yes."),
            ("Map003.json", "You should check my armor shop before entering the ruins."),
            ("Map006.json", "I forged this blade for your final battle."),
        ]
    ):
        units.append(
            TextUnit(
                unit_id=f"Garrick:{idx}",
                file_name=fname,
                bucket="DIALOGUE",
                source_text=txt,
                speaker="Garrick",
                location=f"{fname}:garrick.list[{idx}]",
            )
        )
    units.append(
        TextUnit(
            unit_id="ce:0",
            file_name="CommonEvents.json",
            bucket="DIALOGUE",
            source_text="Tutorial tip: save your progress often.",
            speaker="NARRATOR",
            location="CommonEvents:ce1.list[0]",
        )
    )

    profile = inspect_project(FIXTURE_ROOT)
    parsed = ParsedProject(
        profile=profile.model_copy(update={"database": DatabaseTerms()}),
        logic_scan=extract_project(profile).logic_scan,
        units=tuple(units),
    )

    sample = build_profiler_sample(parsed, max_samples=20)
    assert len(sample) == 20
    lyra_picked = [u for u in sample if u.speaker == "Lyra"]
    garrick_picked = [u for u in sample if u.speaker == "Garrick"]
    assert len(lyra_picked) >= 2
    assert len(garrick_picked) >= 2
    # Informative pronoun lines should be preferred over tiny 1-word exclamations ("Huh?", "Yes.").
    assert all(len(u.source_text.strip()) >= 20 for u in lyra_picked[:2])
    assert len({u.file_name for u in garrick_picked[:2]}) == 2
    # Arc coverage remains intact.
    sample_files = {u.file_name for u in sample}
    assert "Map001.json" in sample_files
    assert "CommonEvents.json" in sample_files

    # 100% NARRATOR project works cleanly without error.
    narrator_only = ParsedProject(
        profile=profile.model_copy(update={"database": DatabaseTerms()}),
        logic_scan=extract_project(profile).logic_scan,
        units=tuple(
            TextUnit(
                unit_id=f"n:{i}",
                file_name=f"Map{(i % 3) + 1:03d}.json",
                bucket="DIALOGUE",
                source_text=f"Narrator tells a long story segment number {i}.",
                speaker="NARRATOR",
                location=f"Map{(i % 3) + 1:03d}:ev1.list[{i}]",
            )
            for i in range(30)
        ),
    )
    narr_sample = build_profiler_sample(narrator_only, max_samples=12)
    assert len(narr_sample) == 12
    assert all(u.speaker == "NARRATOR" for u in narr_sample)


def test_plain_text_context_injection_bounded_and_clean() -> None:
    from lokarpg.core.shield import normalize_for_translation, shield_text
    from lokarpg.translators.ai_translator import _PreparedItem

    cfg = AIProviderConfig(provider="ollama", model_id="qwen2.5:7b")
    translator = AITranslator(cfg, max_batch_items=1, register="santai")
    item = TranslationItem(
        unit_id="u_pt",
        file_name="Map001.json",
        event_id="ev1",
        speaker="Aldric",
        source_text="Watch the eastern bridge.",
        bucket="DIALOGUE",
    )
    prep = _PreparedItem(
        index=0,
        item=item,
        state=normalize_for_translation(item.source_text),
    )
    payload = shield_text(prep.state.normalized_body, mode="ai", normalize=False)

    # Without context: no Context header emitted.
    sys_no_ctx, usr_no_ctx = translator._build_prompts(
        [prep],
        [payload],
        fmt="plain_text",
        prev_context=(),
        next_context=(),
    )
    assert (
        "Output ONLY the Indonesian translation of Text (never translate Context lines)."
        in sys_no_ctx
    )
    assert "Context (" not in usr_no_ctx
    assert usr_no_ctx.startswith("Text: Watch the eastern bridge.")

    # With context: bounded to prev[-2:] and next[:1], each line <= 120 chars, before Text:.
    long_prev_1 = "[Lyra] " + ("A" * 150)
    long_prev_2 = "[Lyra] " + ("B" * 150)
    long_prev_3 = "[Lyra] " + ("C" * 150)
    long_next_1 = "[Aldric] " + ("D" * 150)
    long_next_2 = "[Aldric] " + ("E" * 150)
    _, usr_with_ctx = translator._build_prompts(
        [prep],
        [payload],
        fmt="plain_text",
        prev_context=(long_prev_1, long_prev_2, long_prev_3),
        next_context=(long_next_1, long_next_2),
    )
    ctx_block, rest = usr_with_ctx.split("\nText: ", 1)
    assert rest.startswith("Watch the eastern bridge.")
    ctx_lines = ctx_block.splitlines()
    assert ctx_lines[0] == "Context (reference only, DO NOT translate):"
    prev_lines = [line for line in ctx_lines if line.startswith("Prev: ")]
    next_lines = [line for line in ctx_lines if line.startswith("Next: ")]
    assert len(prev_lines) == 2
    assert len(next_lines) == 1
    assert "A" * 10 not in ctx_block
    assert "E" * 10 not in ctx_block
    assert len(prev_lines[0].removeprefix("Prev: ")) == 120
    assert len(prev_lines[1].removeprefix("Prev: ")) == 120
    assert len(next_lines[0].removeprefix("Next: ")) == 120


def test_pack_micro_scenes_selective_intra_file_row_contexts() -> None:
    from lokarpg.core.shield import normalize_for_translation, shield_text
    from lokarpg.translators.ai_translator import _PreparedItem

    cfg = AIProviderConfig(
        provider="deepseek", model_id="deepseek-chat", api_key=SecretStr("sk-micro-ctx-1")
    )
    translator = AITranslator(cfg, max_batch_items=20, micro_scene_max_items=6)

    # Same-file micro-scenes: ev1 has 3 lines where line 1 is cached/excluded, leaving lines 2..3;
    # ev2 has 2 lines where line 2 is cached/excluded, leaving line 1; ev3 is intact (2 lines).
    same_file_items = [
        TranslationItem(
            unit_id="e1_0",
            file_name="Map001.json",
            event_id="ev1",
            speaker="Aldric",
            source_text="Cached line before ev1.",
            bucket="DIALOGUE",
        ),
        TranslationItem(
            unit_id="e1_1",
            file_name="Map001.json",
            event_id="ev1",
            speaker="Aldric",
            source_text="Target line ev1 first.",
            bucket="DIALOGUE",
        ),
        TranslationItem(
            unit_id="e1_2",
            file_name="Map001.json",
            event_id="ev1",
            speaker="Lyra",
            source_text="Target line ev1 second.",
            bucket="DIALOGUE",
        ),
        TranslationItem(
            unit_id="e2_0",
            file_name="Map001.json",
            event_id="ev2",
            speaker="Guard",
            source_text="Target line ev2 first.",
            bucket="DIALOGUE",
        ),
        TranslationItem(
            unit_id="e2_1",
            file_name="Map001.json",
            event_id="ev2",
            speaker="Guard",
            source_text="Cached line after ev2.",
            bucket="DIALOGUE",
        ),
        TranslationItem(
            unit_id="e3_0",
            file_name="Map001.json",
            event_id="ev3",
            speaker="Elder",
            source_text="Intact ev3 first.",
            bucket="DIALOGUE",
        ),
        TranslationItem(
            unit_id="e3_1",
            file_name="Map001.json",
            event_id="ev3",
            speaker="Elder",
            source_text="Intact ev3 second.",
            bucket="DIALOGUE",
        ),
    ]
    pending = [1, 2, 3, 5, 6]
    batches = translator._build_scene_batches(
        same_file_items,
        pending,
        effective_max_items=20,
        context_items=same_file_items,
    )
    assert len(batches) == 1
    batch = batches[0]
    assert batch.prev_context == ()
    assert batch.next_context == ()
    assert batch.row_contexts == {
        "e1_1": ("[Aldric] Cached line before ev1.", None),
        "e2_0": (None, "[Guard] Cached line after ev2."),
    }

    # Verify prompt serialization preserves no global <prev_context>/<next_context> and injects
    # row prev/next.
    prepared = [
        _PreparedItem(
            index=idx,
            item=same_file_items[idx],
            state=normalize_for_translation(same_file_items[idx].source_text),
        )
        for idx in batch.indices
    ]
    payloads = [shield_text(p.state.normalized_body, mode="ai", normalize=False) for p in prepared]
    _, user_prompt = translator._build_prompts(
        prepared,
        payloads,
        fmt="jsonl",
        prev_context=batch.prev_context,
        next_context=batch.next_context,
        row_contexts=batch.row_contexts,
    )
    assert "<prev_context>" not in user_prompt
    assert "<next_context>" not in user_prompt
    assert '"prev":"[Aldric] Cached line before ev1."' in user_prompt
    assert '"next":"[Guard] Cached line after ev2."' in user_prompt

    # Intact same-file micro-scenes produce row_contexts=None (0 token overhead).
    intact_items = [same_file_items[5], same_file_items[6], same_file_items[0], same_file_items[1]]
    intact_batches = translator._build_scene_batches(
        intact_items,
        [0, 1, 2, 3],
        effective_max_items=20,
        context_items=intact_items,
    )
    assert len(intact_batches) == 1
    assert intact_batches[0].row_contexts is None

    # Cross-file micro-map packing leaves row_contexts=None even with excluded neighbors.
    cross_file_items = [
        TranslationItem(
            unit_id="m1_0",
            file_name="Map001.json",
            event_id="ev1",
            speaker="Aldric",
            source_text="Cached line Map001.",
            bucket="DIALOGUE",
        ),
        TranslationItem(
            unit_id="m1_1",
            file_name="Map001.json",
            event_id="ev1",
            speaker="Aldric",
            source_text="Target line Map001.",
            bucket="DIALOGUE",
        ),
        TranslationItem(
            unit_id="m2_0",
            file_name="Map002.json",
            event_id="ev1",
            speaker="Lyra",
            source_text="Target line Map002.",
            bucket="DIALOGUE",
        ),
    ]
    cross_batches = translator._build_scene_batches(
        cross_file_items,
        [1, 2],
        effective_max_items=20,
        context_items=cross_file_items,
    )
    assert len(cross_batches) == 1
    assert cross_batches[0].row_contexts is None


def test_filter_batch_glossary_buckets_and_stat_ui_prompt_annotation() -> None:
    from lokarpg.core.shield import normalize_for_translation, shield_text
    from lokarpg.translators.ai_translator import _PreparedItem, filter_batch_glossary

    glossary = {
        "Reason": GlossaryTerm(
            target="Kewarasan",
            mode="translate",
            buckets=("UI_MENU", "BATTLE_LOG"),
        ),
        "Will": GlossaryTerm(target="Tekad", mode="translate"),
        "Silverbrook": GlossaryTerm(target="Silverbrook", mode="keep"),
    }
    # Bucket filtering: DIALOGUE excludes UI_MENU/BATTLE_LOG-only "Reason", keeps "Will" &
    # "Silverbrook".
    dlg_filtered = filter_batch_glossary(
        glossary,
        ["What is the reason and will in Silverbrook?"],
        buckets=("DIALOGUE",),
    )
    assert "Reason" not in dlg_filtered
    assert "Will" in dlg_filtered
    assert "Silverbrook" in dlg_filtered

    ui_filtered = filter_batch_glossary(
        glossary,
        ["Reason +10 and Will"],
        buckets=("UI_MENU",),
    )
    assert "Reason" in ui_filtered
    assert "Will" in ui_filtered

    # Prompt rendering adds "(konteks stat/UI saja)" for bucket-limited or 1-word common EN terms,
    # while keeping JSON/JSONL system_prompt byte-for-byte identical to baseline without glossary.
    cfg = AIProviderConfig(
        provider="deepseek", model_id="deepseek-chat", api_key=SecretStr("sk-glossary-buckets")
    )
    prof_with = GameStyleProfile(genre_and_tone="Dark RPG", glossary=glossary)
    prof_without = GameStyleProfile(genre_and_tone="Dark RPG", glossary={})
    tr_with = AITranslator(cfg, style_profile=prof_with)
    tr_without = AITranslator(cfg, style_profile=prof_without)

    ui_item = TranslationItem(
        unit_id="u_ui",
        file_name="Skills.json",
        event_id="Skills:1",
        speaker="NARRATOR",
        source_text="Reason and Will in Silverbrook",
        bucket="UI_MENU",
    )
    prep = _PreparedItem(
        index=0,
        item=ui_item,
        state=normalize_for_translation(ui_item.source_text),
    )
    payload = shield_text(prep.state.normalized_body, mode="ai", normalize=False)

    sys_with, usr_with = tr_with._build_prompts(
        [prep], [payload], fmt="jsonl", prev_context=(), next_context=()
    )
    sys_without, _ = tr_without._build_prompts(
        [prep], [payload], fmt="jsonl", prev_context=(), next_context=()
    )
    assert sys_with == sys_without
    assert '"Reason" => "Kewarasan" (konteks stat/UI saja)' in usr_with
    assert '"Will" => "Tekad" (konteks stat/UI saja)' in usr_with
    assert '"Silverbrook" => keep verbatim' in usr_with.splitlines()


def test_effective_protected_terms_respects_glossary_buckets() -> None:
    """_effective_protected_terms must honor GlossaryTerm.buckets for keep & translate rules."""
    from lokarpg.core.models import GlossaryTerm
    from lokarpg.translators.ai_translator import _effective_protected_terms

    profile = GameStyleProfile(
        genre_and_tone="Fantasy RPG",
        glossary={
            "Slash": GlossaryTerm(target="Slash", mode="keep", buckets=("BATTLE_LOG",)),
            "Aldric": GlossaryTerm(target="Aldrik", mode="translate", buckets=("UI_MENU",)),
        },
    )
    battle_item = TranslationItem(
        unit_id="u_b",
        file_name="Skills.json",
        speaker="NARRATOR",
        source_text="Aldric uses Slash",
        bucket="BATTLE_LOG",
        protected_terms=frozenset({"Aldric"}),
    )
    dlg_item = TranslationItem(
        unit_id="u_d",
        file_name="Map001.json",
        speaker="Villager",
        source_text="Aldric uses Slash",
        bucket="DIALOGUE",
        protected_terms=frozenset({"Aldric"}),
    )
    ui_item = TranslationItem(
        unit_id="u_u",
        file_name="System.json",
        speaker="NARRATOR",
        source_text="Aldric",
        bucket="UI_MENU",
        protected_terms=frozenset({"Aldric"}),
    )

    assert _effective_protected_terms(battle_item, profile, battle_item.source_text) == (
        "Aldric",
        "Slash",
    )
    assert _effective_protected_terms(dlg_item, profile, dlg_item.source_text) == ("Aldric",)
    assert _effective_protected_terms(ui_item, profile, ui_item.source_text) == ()


def test_ai_narrator_speaker_pronouns_injection_and_subbatch_cleanup() -> None:
    """Inject neutral NARRATOR rule into <speaker_pronouns> and clean AI output.

    Applies deterministic narrator slang cleanup.
    """
    from lokarpg.core.models import GameStyleProfile, PronounRule
    from lokarpg.core.shield import shield_text
    from lokarpg.translators.ai_translator import _PreparedItem

    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-4o-mini",
        api_key=SecretStr("sk-narrator-test-12345"),
        output_format="json_schema",
    )
    # 1. Batch with NARRATOR (default tier_2_santai_natural profile without NARRATOR override)
    #    must inject explicit neutral NARRATOR entry into <speaker_pronouns> in compact JSON.
    prof_default = GameStyleProfile(
        genre_and_tone="Modern Slice of Life",
        default_casualness_tier="tier_2_santai_natural",
    )
    tr_default = AITranslator(cfg, style_profile=prof_default)
    narr_items = [
        TranslationItem(
            unit_id="n_dlg",
            source_text="There is nothing inside.",
            bucket="DIALOGUE",
            speaker="NARRATOR",
        ),
        TranslationItem(
            unit_id="n_chc",
            source_text="Do not open it",
            bucket="CHOICE",
            speaker="NARRATOR",
        ),
        TranslationItem(
            unit_id="n_scr",
            source_text="It was not enough.",
            bucket="SCROLL",
            speaker="NARRATOR",
        ),
    ]
    preps = [
        _PreparedItem(index=i, item=it, state=shield_text(it.source_text, mode="ai").normalization)
        for i, it in enumerate(narr_items)
    ]
    payloads = [shield_text(p.state.normalized_body, mode="ai", normalize=False) for p in preps]
    sys_prompt, user_prompt = tr_default._build_prompts(
        preps, payloads, fmt="json_schema", prev_context=(), next_context=()
    )
    assert 3700 <= len(sys_prompt) <= 4200
    assert "<speaker_pronouns>\n" in user_prompt
    pronoun_line = user_prompt.split("<speaker_pronouns>\n", 1)[1].split(
        "\n</speaker_pronouns>", 1
    )[0]
    assert '": "' not in pronoun_line
    assert '", "' not in pronoun_line
    pronoun_map = json.loads(pronoun_line)
    assert "NARRATOR" in pronoun_map
    narr_guidance_txt = json.dumps(pronoun_map["NARRATOR"], ensure_ascii=False).lower()
    assert "tidak" in narr_guidance_txt
    assert "nggak" in narr_guidance_txt

    # 2. When NARRATOR is explicitly tier_3_sangat_gaul, do NOT inject neutral override.
    prof_tier3 = GameStyleProfile(
        genre_and_tone="Comedy",
        default_casualness_tier="tier_2_santai_natural",
        pronoun_matrix={
            "NARRATOR": PronounRule(
                speaker="NARRATOR",
                self_pronoun="gue",
                other_pronoun="lu",
                tone="gaul",
                casualness_tier="tier_3_sangat_gaul",
            )
        },
    )
    tr_tier3 = AITranslator(cfg, style_profile=prof_tier3)
    _, t3_user = tr_tier3._build_prompts(
        preps, payloads, fmt="json_schema", prev_context=(), next_context=()
    )
    t3_line = t3_user.split("<speaker_pronouns>\n", 1)[1].split("\n</speaker_pronouns>", 1)[0]
    t3_map = json.loads(t3_line)
    assert t3_map["NARRATOR"]["casualness_tier"] == "tier_3_sangat_gaul"

    # 3. _execute_subbatch cleans nggak/gak -> tidak on NARRATOR DIALOGUE/CHOICE/SCROLL
    #    while keeping quoted dialogue intact, and skips cleanup for tier_3_sangat_gaul.
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        user_txt = body["messages"][1]["content"]
        rows = [
            json.loads(ln)
            for ln in user_txt.split("TARGET ITEMS TO TRANSLATE:\n", 1)[1].splitlines()
            if ln.strip()
        ]
        replies = []
        for r in rows:
            if "nothing" in r["text"]:
                replies.append(
                    {
                        "id": r["id"],
                        "text": 'Gak ada apa-apa. Dia berbisik, "Aku nggak takut."',
                    }
                )
            elif "open" in r["text"]:
                replies.append({"id": r["id"], "text": "Nggak usah dibuka"})
            else:
                replies.append({"id": r["id"], "text": "Itu nggak cukup."})
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": json.dumps({"translations": replies})},
                    }
                ]
            },
        )

    async def run_cleanup() -> tuple[dict[str, str], dict[str, str]]:
        _, clk, slp = _instant_clock_and_sleep()
        async with AITranslator(
            cfg,
            style_profile=prof_default,
            transport=httpx.MockTransport(handler),
            sleep_fn=slp,
            clock=clk,
            use_short_phrases=False,
        ) as tr_a:
            res_a = await tr_a.translate_batch(narr_items)
        async with AITranslator(
            cfg,
            style_profile=prof_tier3,
            transport=httpx.MockTransport(handler),
            sleep_fn=slp,
            clock=clk,
            use_short_phrases=False,
        ) as tr_b:
            res_b = await tr_b.translate_batch(narr_items)
        return (
            {r.unit_id: r.translated_text for r in res_a.results},
            {r.unit_id: r.translated_text for r in res_b.results},
        )

    out_default, out_tier3 = asyncio.run(run_cleanup())
    assert out_default["n_dlg"] == 'Tidak ada apa-apa. Dia berbisik, "Aku nggak takut."'
    assert out_default["n_chc"] == "Tidak usah dibuka"
    assert out_default["n_scr"] == "Itu tidak cukup."
    assert out_tier3["n_dlg"] == 'Gak ada apa-apa. Dia berbisik, "Aku nggak takut."'
    assert out_tier3["n_chc"] == "Nggak usah dibuka"


def test_ai_medal_medan_guard_source_conditional() -> None:
    """Fix Medal->Medan mistranslation in AITranslator unless source has terrain words."""
    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-4o-mini",
        api_key=SecretStr("sk-medal-test-12345"),
        output_format="json_schema",
    )
    items = [
        TranslationItem(
            unit_id="m_easy",
            source_text="Easy Puzzle Medal",
            bucket="UI_MENU",
            speaker="NARRATOR",
        ),
        TranslationItem(
            unit_id="m_field",
            source_text="Battlefield Medal",
            bucket="UI_MENU",
            speaker="NARRATOR",
        ),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        user_txt = body["messages"][1]["content"]
        rows = [
            json.loads(ln)
            for ln in user_txt.split("TARGET ITEMS TO TRANSLATE:\n", 1)[1].splitlines()
            if ln.strip()
        ]
        replies = [
            {
                "id": r["id"],
                "text": "Medan Teka-teki Mudah" if "Easy" in r["text"] else "Medan Perang",
            }
            for r in rows
        ]
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": json.dumps({"translations": replies})},
                    }
                ]
            },
        )

    async def run() -> dict[str, str]:
        _, clk, slp = _instant_clock_and_sleep()
        async with AITranslator(
            cfg,
            transport=httpx.MockTransport(handler),
            sleep_fn=slp,
            clock=clk,
            use_short_phrases=False,
        ) as tr:
            res = await tr.translate_batch(items)
        return {r.unit_id: r.translated_text for r in res.results}

    out = asyncio.run(run())
    assert out["m_easy"] == "Medali Teka-teki Mudah"
    assert out["m_field"] == "Medan Perang"


def test_ai_strip_trailing_ellipsis_punct_garbage() -> None:
    """Strip stray short lowercase ASCII suffix after ..!/...!/..?/...? only when source matches."""
    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-4o-mini",
        api_key=SecretStr("sk-ellipsis-garbage-12345"),
        output_format="json_schema",
        rpm_limit=0,
        tpm_limit=0,
    )
    items = [
        TranslationItem(
            unit_id="eg_luma_iran",
            source_text="Sorry, Luma..!",
            bucket="DIALOGUE",
            speaker="Hero",
        ),
        TranslationItem(
            unit_id="eg_celeste_j",
            source_text="Celeste..!",
            bucket="DIALOGUE",
            speaker="Hero",
        ),
        TranslationItem(
            unit_id="eg_dot_var",
            source_text="Luma..!",
            bucket="DIALOGUE",
            speaker="Hero",
        ),
        TranslationItem(
            unit_id="eg_quote",
            source_text='"Luma..!"',
            bucket="DIALOGUE",
            speaker="Hero",
        ),
        TranslationItem(
            unit_id="eg_pause_escape",
            source_text=r"Luma..!\.",
            bucket="DIALOGUE",
            speaker="Hero",
        ),
        TranslationItem(
            unit_id="eg_color_escape",
            source_text=r"Luma..!\C[0]",
            bucket="DIALOGUE",
            speaker="Hero",
        ),
        TranslationItem(
            unit_id="eg_caret_escape",
            source_text=r"Sorry, Celeste..!\^",
            bucket="DIALOGUE",
            speaker="Hero",
        ),
        TranslationItem(
            unit_id="eg_valid_space",
            source_text="Run, Luma..! Let's go",
            bucket="DIALOGUE",
            speaker="Hero",
        ),
        TranslationItem(
            unit_id="eg_mid_escape",
            source_text=r"Wait..!just\C[0] kidding",
            bucket="DIALOGUE",
            speaker="Hero",
        ),
        TranslationItem(
            unit_id="eg_multiline",
            source_text="Wait..!\ngo",
            bucket="BATTLE_LOG",
            speaker="Hero",
        ),
        TranslationItem(
            unit_id="eg_no_ellipsis_src",
            source_text="Luma!",
            bucket="DIALOGUE",
            speaker="Hero",
        ),
    ]

    reply_by_prompt = {
        "Sorry, Luma..!": "M-maaf, Luma..!iran",
        "Celeste..!": "Celeste..!j",
        "Luma..!": "Luma...!j",
        '"Luma..!"': '"Luma..!j"',
        "Luma..!<Y1>": "Luma..!j<Y1>",
        "Luma..!<C1>": "Luma..!j<C1>",
        "Sorry, Celeste..!": "Maaf, Celeste..!j",
        "Run, Luma..! Let's go": "Lari, Luma..! Ayo pergi",
        "Wait..!just<C1> kidding": "Wait..!just<C1> kidding",
        "Wait..!\ngo": "Tunggu..!aku\npergi",
        "Luma!": "Luma..!j",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        user_txt = body["messages"][1]["content"]
        rows = [
            json.loads(ln)
            for ln in user_txt.split("TARGET ITEMS TO TRANSLATE:\n", 1)[1].splitlines()
            if ln.strip()
        ]
        replies = [{"id": r["id"], "text": reply_by_prompt[r["text"]]} for r in rows]
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": json.dumps({"translations": replies})},
                    }
                ]
            },
        )

    async def run() -> dict[str, str]:
        _, clk, slp = _instant_clock_and_sleep()
        async with AITranslator(
            cfg,
            transport=httpx.MockTransport(handler),
            sleep_fn=slp,
            clock=clk,
            use_short_phrases=False,
        ) as tr:
            res = await tr.translate_batch(items)
        return {r.unit_id: r.translated_text for r in res.results}

    out = asyncio.run(run())
    assert out["eg_luma_iran"] == "M-maaf, Luma..!"
    assert out["eg_celeste_j"] == "Celeste..!"
    assert out["eg_dot_var"] == "Luma...!"
    assert out["eg_quote"] == '"Luma..!"'
    assert out["eg_pause_escape"] == r"Luma..!\."
    assert out["eg_color_escape"] == r"Luma..!\C[0]"
    assert out["eg_caret_escape"] == r"Maaf, Celeste..!\^"
    assert out["eg_valid_space"] == "Lari, Luma..! Ayo pergi"
    assert out["eg_mid_escape"] == r"Wait..!just\C[0] kidding"
    assert out["eg_multiline"] == "Tunggu..!aku\npergi"
    assert out["eg_no_ellipsis_src"] == "Luma..!j"


def test_ai_prompt_en_id_sync_rules_and_style_discipline() -> None:
    """Verify EN->ID prompt syncs senantiasa ban, contextual G2 rules, clitics, and negation."""
    from lokarpg.translators.ai_translator import _INDONESIAN_PRAGMATIC_RULES

    low = _INDONESIAN_PRAGMATIC_RULES.lower()

    # 1. Senantiasa banned (-> selalu), not in allowed archaic list; new SFW bans present.
    assert "senantiasa" in low and "selalu" in low
    for term in ("peramban", "tangkapan layar", "basis data", "perangkat lunak", "kedunguan"):
        assert term in low, term

    # 2. Explicit decades vs age/price exemption.
    assert "1980-an" in low and "2000-an" in low

    # 3. Contextual G2 romantic endearments & [adj] sekali.
    assert "sayangku" in low and "kekasihku" in low
    assert "pujaan hati" in low and "belahan jiwa" in low
    assert "sekali pakai" in low

    # 5. Printing escape clitic ban vs visual color wrapper + negation anchor + avoid bakal.
    assert r"\n[1]" in low and r"\str[" in low
    assert r"\c[2]" in low
    assert "1 dominant anchor" in low and "bakal" in low and "akan" in low


def test_auto_glossary_blocks_identity_translate_and_common_descriptive_phrases() -> None:
    """Profiler and YAML loader reject identity bypasses and generic auto-glossary nouns."""
    from lokarpg.translators.profiler import _parse_profiler_response

    profile = inspect_project(FIXTURE_ROOT)
    db = DatabaseTerms(
        actor_names_by_id={1: "Velo", 2: "Heru-Isim"},
        terms_by_table={
            "Actors": ("Velo", "Heru-Isim"),
            "Items": ("Picturebook", "Easy Puzzle Medal"),
            "MapInfos": ("Planet Popstar",),
        },
        protected_terms=frozenset({"Velo", "Heru-Isim", "Planet Popstar"}),
        loaded_tables=("Actors", "Items", "MapInfos"),
    )
    parsed = extract_project(profile).model_copy(
        update={"profile": profile.model_copy(update={"database": db})}
    )

    raw_prof = json.dumps(
        {
            "genre_and_tone": "Cozy RPG",
            "default_casualness_tier": "tier_2_santai_natural",
            "genre_guard": "Natural Indonesian",
            "pronoun_entries": [],
            "glossary_entries": [
                {
                    "term": "celestial body",
                    "target": "Makhluk Langit",
                    "mode": "translate",
                    "confidence": "high",
                    "category": "Lore",
                },
                {
                    "term": "Picturebook",
                    "target": "Picturebook",
                    "mode": "keep",
                    "confidence": "high",
                    "category": "Items",
                },
                {
                    "term": "Easy Puzzle Medal",
                    "target": "Easy Puzzle Medal",
                    "mode": "translate",
                    "confidence": "high",
                    "category": "Items",
                },
                {
                    "term": "Heru-Isim",
                    "target": "Heru-Isim",
                    "mode": "keep",
                    "confidence": "high",
                    "category": "Actors",
                },
                {
                    "term": "Moon Shard",
                    "target": "Pecahan Bulan",
                    "mode": "translate",
                    "confidence": "high",
                    "category": "Lore",
                },
            ],
        }
    )
    built = _parse_profiler_response(raw_prof, parsed)
    assert "celestial body" not in built.glossary
    assert "Picturebook" not in built.glossary
    assert "Easy Puzzle Medal" not in built.glossary
    assert built.glossary["Velo"].mode == "keep"
    assert built.glossary["Heru-Isim"].mode == "keep"
    assert built.glossary["Planet Popstar"].mode == "keep"
    assert built.glossary["Moon Shard"].target == "Pecahan Bulan"

    yaml_text = (
        "version: 1\n"
        "genre_and_tone: Cozy RPG\n"
        "glossary:\n"
        "  Easy Puzzle Medal:\n"
        "    target: Easy Puzzle Medal\n"
        "    mode: translate\n"
        "    category: Items\n"
        "  Picturebook:\n"
        "    target: Picturebook\n"
        "    mode: keep\n"
        "    category: Items\n"
        "  Potion:\n"
        "    target: Ramuan\n"
        "    mode: translate\n"
        "    category: Custom\n"
        "  Velo:\n"
        "    target: Velo\n"
        "    mode: keep\n"
        "    category: Actors\n"
    )
    reloaded = GameStyleProfile.from_yaml(yaml_text)
    assert "Easy Puzzle Medal" not in reloaded.glossary
    assert "Picturebook" not in reloaded.glossary
    assert reloaded.glossary["Potion"].target == "Ramuan"
    assert reloaded.glossary["Velo"].mode == "keep"


def test_ai_auto_repairs_trailing_cutoff_dash_replaced_with_ellipsis() -> None:
    """AITranslator restores trailing -/--/em-dash when LLM replaces it with ellipsis."""
    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-4o-mini",
        api_key=SecretStr("sk-cutoff-dash-test-12345"),
        output_format="json_schema",
    )
    items = [
        TranslationItem(unit_id="d_single", source_text="I thought you said-", bucket="DIALOGUE"),
        TranslationItem(unit_id="d_double", source_text=r"Wait--\.", bucket="DIALOGUE"),
        TranslationItem(
            unit_id="d_em",
            source_text='She whispered, "Wait—"',
            bucket="DIALOGUE",
        ),
        TranslationItem(unit_id="d_ellipsis", source_text="Wait...", bucket="DIALOGUE"),
    ]
    mt_replies = {
        "I thought you said-": "Kukira kamu bilang...",
        "Wait--<Y1>": "Tunggu...<Y1>",
        'She whispered, "Wait—"': 'Dia berbisik, "Tunggu…"',
        "Wait": "Tunggu...",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        user_txt = body["messages"][1]["content"]
        rows = [
            json.loads(ln)
            for ln in user_txt.split("TARGET ITEMS TO TRANSLATE:\n", 1)[1].splitlines()
            if ln.strip()
        ]
        replies = [{"id": r["id"], "text": mt_replies[r["text"]]} for r in rows]
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": json.dumps({"translations": replies})},
                    }
                ]
            },
        )

    async def run() -> dict[str, str]:
        _, clk, slp = _instant_clock_and_sleep()
        async with AITranslator(
            cfg,
            transport=httpx.MockTransport(handler),
            sleep_fn=slp,
            clock=clk,
            use_short_phrases=False,
        ) as tr:
            res = await tr.translate_batch(items)
        return {r.unit_id: r.translated_text for r in res.results}

    out = asyncio.run(run())
    assert out["d_single"] == "Kukira kamu bilang-"
    assert out["d_double"] == r"Tunggu--\."
    assert out["d_em"] == 'Dia berbisik, "Tunggu—"'
    assert out["d_ellipsis"] == "Tunggu..."


def test_ai_repair_recovers_qa_end_punctuation_mismatch_and_dangling_color() -> None:
    """Repair gate heals .Katifei via qa_end_punctuation_mismatch and dangling <C1> via retry."""
    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-4o-mini",
        api_key=SecretStr("sk-repair-punct-color-12345"),
        output_format="json_schema",
    )
    items = [
        TranslationItem(
            unit_id="punct_stray",
            source_text=r"The next day,\| Katifei disappeared.",
            bucket="DIALOGUE",
            protected_terms=("Katifei",),
        ),
        TranslationItem(
            unit_id="color_dangling",
            source_text=r"Got \C[17]Velo's Diary!",
            bucket="DIALOGUE",
            protected_terms=("Velo",),
        ),
    ]
    seen_prompts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        user_txt = body["messages"][1]["content"]
        seen_prompts.append(user_txt)
        rows = [
            json.loads(ln)
            for ln in user_txt.split("TARGET ITEMS TO TRANSLATE:\n", 1)[1].splitlines()
            if ln.strip()
        ]
        is_repair = "<retry_feedback>" in user_txt
        replies: list[dict[str, Any]] = []
        for r in rows:
            txt = r["text"]
            if "<Y1>" in txt:
                out_txt = (
                    "Keesokan harinya,<Y1> <T0> menghilang."
                    if is_repair
                    else "Keesokan harinya,<Y1> <T0> menghilang.<T0>"
                )
            else:
                out_txt = (
                    "Mendapatkan <C1>Buku Harian <T0>!"
                    if is_repair
                    else "Mendapatkan Buku Harian <T0>! <C1>"
                )
            replies.append({"id": r["id"], "text": out_txt})
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": json.dumps({"translations": replies})},
                    }
                ]
            },
        )

    async def run() -> tuple[dict[str, str], dict[str, int]]:
        _, clk, slp = _instant_clock_and_sleep()
        async with AITranslator(
            cfg,
            transport=httpx.MockTransport(handler),
            sleep_fn=slp,
            clock=clk,
            use_short_phrases=False,
        ) as tr:
            res = await tr.translate_batch(items)
        return {r.unit_id: r.translated_text for r in res.results}, res.stats

    out, stats = asyncio.run(run())
    assert out["punct_stray"] == r"Keesokan harinya,\| Katifei menghilang."
    assert out["color_dangling"] == r"Mendapatkan \C[17]Buku Harian Velo!"
    assert stats["retries"] >= 1
    assert any("qa_end_punctuation_mismatch" in p for p in seen_prompts)
    assert any("dangling_color_tag" in p and "<C1>" in p for p in seen_prompts)


def test_ai_strip_comma_before_ellipsis_midline_and_trailing_ornaments() -> None:
    """AITranslator removes stray comma before ellipsis mid-line and across trailing ornaments."""
    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-4o-mini",
        api_key=SecretStr("sk-comma-ellipsis-test-12345"),
        output_format="json_schema",
    )
    items = [
        TranslationItem(unit_id="mid", source_text="Well... what now?", bucket="DIALOGUE"),
        TranslationItem(unit_id="trail", source_text="Wait...", bucket="DIALOGUE"),
        TranslationItem(unit_id="src_keep", source_text="Well,...", bucket="DIALOGUE"),
        TranslationItem(unit_id="pause", source_text=r"Let's see,\... wait!", bucket="DIALOGUE"),
        TranslationItem(unit_id="pause_dot", source_text=r"Let's see,\.", bucket="DIALOGUE"),
    ]
    replies_by_src = {
        "Well... what now?": "Wah,... apa sekarang?",
        "Wait": "Tunggu,",
        "Well,": "Wah,",
        "Let's see,<Y1>.. wait!": "Mari kita lihat,<Y1>.. tunggu!",
        "Let's see,<Y1>": "Mari kita lihat,<Y1>",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        user_txt = body["messages"][1]["content"]
        rows = [
            json.loads(ln)
            for ln in user_txt.split("TARGET ITEMS TO TRANSLATE:\n", 1)[1].splitlines()
            if ln.strip()
        ]
        replies = [{"id": r["id"], "text": replies_by_src[r["text"]]} for r in rows]
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": json.dumps({"translations": replies})},
                    }
                ]
            },
        )

    async def run() -> dict[str, str]:
        _, clk, slp = _instant_clock_and_sleep()
        async with AITranslator(
            cfg,
            transport=httpx.MockTransport(handler),
            sleep_fn=slp,
            clock=clk,
            use_short_phrases=False,
        ) as tr:
            res = await tr.translate_batch(items)
        return {r.unit_id: r.translated_text for r in res.results}

    out = asyncio.run(run())
    assert out["mid"] == "Wah... apa sekarang?"
    assert out["trail"] == "Tunggu..."
    assert out["src_keep"] == "Wah,..."
    assert out["pause"] == r"Mari kita lihat,\... tunggu!"
    assert out["pause_dot"] == r"Mari kita lihat,\."


def test_ai_prompt_singular_they_and_possessive_color_tag() -> None:
    """Prompt includes compact singular-they and leading <C#> D-M possessive rules."""
    from lokarpg.core.shield import normalize_for_translation, shield_text
    from lokarpg.translators.ai_translator import (
        _INDONESIAN_PRAGMATIC_RULES,
        _PreparedItem,
    )

    low = _INDONESIAN_PRAGMATIC_RULES.lower()
    assert "singular they/their" in low
    assert "dia/-nya" in low
    assert "keep <c#> before whole d-m phrase" in low
    assert "<c1>lina's diary!" in low and "<c1>buku harian lina!" in low

    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-4o-mini",
        api_key=SecretStr("sk-prompt-rules-test-12345"),
    )
    tr = AITranslator(cfg)
    it = TranslationItem(
        unit_id="u_p", file_name="Map001.json", bucket="DIALOGUE", source_text="Hi"
    )
    prep = _PreparedItem(0, it, normalize_for_translation(it.source_text))
    payload = shield_text(it.source_text, mode="ai")
    for fmt in ("plain_text", "json_schema"):
        sys_prompt, _ = tr._build_prompts(
            [prep],
            [payload],
            fmt=fmt,
            prev_context=(),
            next_context=(),
        )
        assert "singular they/their" in sys_prompt.lower()
        assert "keep <c#> before whole d-m phrase" in sys_prompt.lower()


def test_auto_glossary_blocks_fake_actors_and_legacy_yaml_common_terms() -> None:
    """Profiler rejects non-DB fake Actors common phrases; YAML drops legacy Lore common terms."""
    from lokarpg.translators.profiler import _parse_profiler_response

    profile = inspect_project(FIXTURE_ROOT)
    db = DatabaseTerms(
        actor_names_by_id={1: "Velo", 2: "Sky"},
        terms_by_table={
            "Actors": ("Velo", "Sky"),
            "Items": ("Potion",),
        },
        protected_terms=frozenset({"Velo", "Sky"}),
        loaded_tables=("Actors", "Items"),
    )
    parsed = extract_project(profile).model_copy(
        update={"profile": profile.model_copy(update={"database": db})}
    )

    raw_prof = json.dumps(
        {
            "genre_and_tone": "Cozy RPG",
            "default_casualness_tier": "tier_2_santai_natural",
            "genre_guard": "Natural Indonesian",
            "pronoun_entries": [],
            "glossary_entries": [
                {
                    "term": "celestial body",
                    "target": "Makhluk Langit",
                    "mode": "translate",
                    "confidence": "high",
                    "category": "Actors",
                },
                {
                    "term": "Sky",
                    "target": "Sky",
                    "mode": "keep",
                    "confidence": "high",
                    "category": "Actors",
                },
            ],
        }
    )
    built = _parse_profiler_response(raw_prof, parsed)
    assert "celestial body" not in built.glossary
    assert built.glossary["Velo"].mode == "keep"
    assert built.glossary["Sky"].mode == "keep"

    legacy_yaml = (
        "version: 1\n"
        "genre_and_tone: Cozy RPG\n"
        "glossary:\n"
        "  celestial body:\n"
        "    target: Makhluk Langit\n"
        "    mode: translate\n"
        "    category: Lore\n"
        "  Potion:\n"
        "    target: Ramuan\n"
        "    mode: translate\n"
        "    category: Custom\n"
        "  Velo:\n"
        "    target: Velo\n"
        "    mode: keep\n"
        "    category: Actors\n"
    )
    reloaded = GameStyleProfile.from_yaml(legacy_yaml)
    assert "celestial body" not in reloaded.glossary
    assert reloaded.glossary["Potion"].target == "Ramuan"
    assert reloaded.glossary["Velo"].mode == "keep"


def test_ai_translator_omits_face_speaker_in_contexts_and_strips_leaked_face_and_zw(
    tmp_path: Path,
) -> None:
    """Context lines omit face: speakers and leaked [face:...]/zero-width chars are cleaned."""
    cfg = AIProviderConfig(
        provider="deepseek",
        model_id="deepseek-chat",
        api_key=SecretStr("sk-face-ctx-test-123"),
    )
    translator = AITranslator(cfg, max_batch_items=20, micro_scene_max_items=6)

    ctx_items = [
        TranslationItem(
            unit_id="f0",
            file_name="Map001.json",
            event_id="ev1",
            speaker="face:Actor2_4",
            source_text="Earlier line.",
            bucket="DIALOGUE",
        ),
        TranslationItem(
            unit_id="f1",
            file_name="Map001.json",
            event_id="ev1",
            speaker="face:Actor2_4",
            source_text="Target line.",
            bucket="DIALOGUE",
        ),
        TranslationItem(
            unit_id="f2",
            file_name="Map001.json",
            event_id="ev2",
            speaker="ELENA",
            source_text="Second scene line.",
            bucket="DIALOGUE",
        ),
    ]
    batches = translator._build_scene_batches(
        ctx_items,
        [1, 2],
        effective_max_items=20,
        context_items=ctx_items,
    )
    assert len(batches) == 1
    assert batches[0].row_contexts == {"f1": ("Earlier line.", None)}

    full_batches = translator._build_scene_batches(
        ctx_items,
        [1],
        effective_max_items=20,
        context_items=ctx_items,
    )
    assert full_batches[0].prev_context == ("Earlier line.",)

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        user_msg = body["messages"][1]["content"]
        assert "[face:Actor2_4]" not in user_msg
        rows = [
            json.loads(line)
            for line in user_msg.split("TARGET ITEMS TO TRANSLATE:\n", 1)[1].splitlines()
            if line.strip()
        ]
        lines = [
            json.dumps(
                {
                    "id": row["id"],
                    "text": "[face:Actor2_4] Oh, masuk\u200b akal juga!",
                }
            )
            for row in rows
        ]
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": "\n".join(lines)}}]},
        )

    db_path = tmp_path / "ai_face_zw.db"
    target_item = TranslationItem(
        unit_id="u_face",
        file_name="Map001.json",
        event_id="ev1",
        speaker="face:Actor2_4",
        source_text="Oh, that makes sense!",
        bucket="DIALOGUE",
    )
    tight_item = TranslationItem(
        unit_id="u_tight",
        file_name="Map001.json",
        event_id="ev1",
        speaker="face:Actor2_4",
        source_text=r"\n<[ELENA]>Hello.",
        bucket="DIALOGUE",
    )
    prev_item = TranslationItem(
        unit_id="u_prev",
        file_name="Map001.json",
        event_id="ev1",
        speaker="face:Actor2_4",
        source_text="Let us check the hall.",
        bucket="DIALOGUE",
    )

    async def run() -> tuple[BatchTranslationResult, str | None]:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        with TranslationCache(db_path) as cache:
            async with AITranslator(
                cfg,
                cache=cache,
                transport=httpx.MockTransport(handler),
                sleep_fn=sleep_fn,
                clock=clock,
            ) as tr:
                res = await tr.translate_batch(
                    [target_item, tight_item],
                    context_items=[prev_item, target_item, tight_item],
                )
                cached = cache.get_translation(tr._build_key(target_item))
                return res, (cached.translated_text if cached else None)

    res, cached_text = asyncio.run(run())
    assert res.results[0].quarantined is False
    assert res.results[0].translated_text == "Oh, masuk akal juga!"
    assert cached_text == "Oh, masuk akal juga!"
    assert res.results[1].translated_text == r"\n<[ELENA]>Oh, masuk akal juga!"


def test_wave_b_repair_per_id_feedback_singleton_qa_no_bad_cache_and_anti_bleed_rule(
    tmp_path: Path,
) -> None:
    """Verify per-ID repair feedback, singleton QA, persisted qa_fallback, & prompt rule."""
    from lokarpg.core.shield import shield_text
    from lokarpg.translators.ai_translator import _INDONESIAN_PRAGMATIC_RULES, _PreparedItem

    # 1. Anti-context-bleeding rule in _INDONESIAN_PRAGMATIC_RULES & prompt length budget.
    low_rules = _INDONESIAN_PRAGMATIC_RULES.lower()
    assert "infer 1-3 word lines from context" not in low_rules
    assert "never add unstated" in low_rules

    cfg = AIProviderConfig(
        provider="deepseek",
        model_id="deepseek-chat",
        api_key=SecretStr("sk-waveb-repair-123"),
        output_format="json_schema",
    )
    probe_tr = AITranslator(cfg)
    probe_item = TranslationItem(unit_id="p", source_text="I am.", bucket="DIALOGUE")
    probe_payload = shield_text(probe_item.source_text, mode="ai")
    sys_prompt, _ = probe_tr._build_prompts(
        [_PreparedItem(index=0, item=probe_item, state=probe_payload.normalization)],
        [probe_payload],
        fmt="json_schema",
        prev_context=(),
        next_context=(),
    )
    assert 3700 <= len(sys_prompt) <= 4200, f"system_prompt len={len(sys_prompt)}"

    # 2. Collective repair feedback maps per-ID & persisted qa_fallback resolves cleanly.
    seen_prompts: list[str] = []
    call_count = 0

    def repair_handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        body = json.loads(request.content.decode("utf-8"))
        user_msg = body["messages"][1]["content"]
        seen_prompts.append(user_msg)
        if call_count == 1:
            replies = [
                {"id": 0, "text": "Ngobrol panjang lebar."},
                {"id": 1, "text": "Aku punya beberapa koin."},
            ]
        else:
            replies = [
                {"id": 0, "text": "Ada 3 percakapan berbeda."},
                {"id": 1, "text": "Aku masih punya koin."},
            ]
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": json.dumps({"translations": replies})},
                    }
                ]
            },
        )

    items = [
        TranslationItem(
            unit_id="n0",
            source_text="3 different conversations.",
            bucket="DIALOGUE",
            speaker="ELENA",
        ),
        TranslationItem(
            unit_id="n1",
            source_text="I have 5 coins.",
            bucket="DIALOGUE",
            speaker="MARCUS",
        ),
    ]
    db_path = tmp_path / "wave_b_repair.db"

    async def run_collective() -> tuple[BatchTranslationResult, str | None, str | None]:
        _, clk, slp = _instant_clock_and_sleep()
        with TranslationCache(db_path) as cache:
            async with AITranslator(
                cfg,
                cache=cache,
                transport=httpx.MockTransport(repair_handler),
                sleep_fn=slp,
                clock=clk,
            ) as tr:
                res = await tr.translate_batch(items)
                c0 = cache.get_translation(tr._build_key(items[0]))
                c1 = cache.get_translation(tr._build_key(items[1]))
                return (
                    res,
                    c0.translated_text if c0 else None,
                    c1.translated_text if c1 else None,
                )

    res_c, cached_ok, cached_fail = asyncio.run(run_collective())
    assert call_count == 2
    assert "Item id=0:" in seen_prompts[1]
    assert "Item id=1:" in seen_prompts[1]
    assert res_c.results[0].translated_text == "Ada 3 percakapan berbeda."
    assert cached_ok == "Ada 3 percakapan berbeda."
    assert res_c.results[1].translated_text == "Aku punya beberapa koin."
    assert res_c.results[1].quarantined is False
    assert "qa_lost_number" in res_c.results[1].qa_flags
    assert cached_fail == "Aku punya beberapa koin."

    # Verify persisted qa_fallback resolves cleanly via resolve_cached_translations (not pending).
    from lokarpg.core.builder import resolve_cached_translations
    from lokarpg.core.models import TextUnit, UnitProgressRecord

    synthetic_parsed = extract_project(inspect_project(FIXTURE_ROOT)).model_copy(
        update={
            "units": tuple(
                TextUnit(
                    unit_id=it.unit_id,
                    file_name="Map001.json",
                    bucket=it.bucket,
                    source_text=it.source_text,
                    speaker=it.speaker,
                    location="ev1",
                )
                for it in items
            )
        }
    )
    with TranslationCache(db_path) as cache:
        probe_tr_key = AITranslator(cfg, cache=cache)
        cache.create_job(
            "job-wave-c-fb",
            FIXTURE_ROOT,
            mode="ai_cerdas",
            provider="deepseek",
            model_id="deepseek-chat",
            config=cfg.to_safe_config(),
            total_units=len(items),
        )
        cache.register_job_units(
            "job-wave-c-fb",
            [
                UnitProgressRecord(
                    job_id="job-wave-c-fb",
                    unit_id=it.unit_id,
                    file_name="Map001.json",
                    cache_key=probe_tr_key._build_key(it),
                    status="translated",
                )
                for it in items
            ],
        )
        resolved, quarantined = resolve_cached_translations(
            synthetic_parsed, cache, job_id="job-wave-c-fb"
        )
        assert not quarantined
        assert resolved["n0"] == "Ada 3 percakapan berbeda."
        assert resolved["n1"] == "Aku punya beberapa koin."

    # 3. Singleton retry (singleton_attempt >= 1) still runs check_unit_qa for qa_lost_number.
    singleton_calls = 0

    def singleton_handler(_request: httpx.Request) -> httpx.Response:
        nonlocal singleton_calls
        singleton_calls += 1
        if singleton_calls == 1:
            # Fail Layer 1 validation so singleton retry is triggered.
            reply = json.dumps({"translations": [{"id": 0, "text": "Hilang."}]})
        elif singleton_calls == 2:
            # Pass Layer 1 validation on singleton_attempt=1, but drop number 3.
            reply = json.dumps({"translations": [{"id": 0, "text": "<N1> ngobrol panjang."}]})
        else:
            reply = json.dumps({"translations": [{"id": 0, "text": "<N1> punya 3 obrolan."}]})
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": reply}}]},
        )

    s_item = TranslationItem(
        unit_id="s0",
        source_text=r"\N[1] had 3 different conversations.",
        bucket="DIALOGUE",
        speaker="ELENA",
    )

    async def run_singleton() -> BatchTranslationResult:
        _, clk, slp = _instant_clock_and_sleep()
        async with AITranslator(
            cfg,
            transport=httpx.MockTransport(singleton_handler),
            sleep_fn=slp,
            clock=clk,
        ) as tr:
            return await tr.translate_batch([s_item])

    res_s = asyncio.run(run_singleton())
    assert singleton_calls == 3
    assert res_s.results[0].translated_text == r"\N[1] punya 3 obrolan."


def test_wave_c_qa_fallback_persists_across_failure_branches_and_emdash_ellipsis_normalized(
    tmp_path: Path,
) -> None:
    """Persist qa_fallback on repair HTTP 500/open breaker, spare human_edit, & clean —...."""
    cfg = AIProviderConfig(
        provider="deepseek",
        model_id="deepseek-chat",
        api_key=SecretStr("sk-wavec-persist-123"),
        output_format="json_schema",
    )

    # 1. HTTP 500 during collective repair + dedup sibling + human_edit protection.
    calls_500 = 0

    def handler_500(_request: httpx.Request) -> httpx.Response:
        nonlocal calls_500
        calls_500 += 1
        if calls_500 == 1:
            replies = [
                {"id": 0, "text": "Aku punya beberapa koin."},
                {"id": 1, "text": "Aku tahu kamu\u2014..."},
            ]
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {"content": json.dumps({"translations": replies})},
                        }
                    ]
                },
            )
        return httpx.Response(500, text="repair down")

    items_500 = [
        TranslationItem(
            unit_id="fb_rep",
            source_text="I have 5 coins.",
            bucket="DIALOGUE",
            speaker="ELENA",
        ),
        TranslationItem(
            unit_id="fb_sib",
            source_text="I have 5 coins.",
            bucket="DIALOGUE",
            speaker="ELENA",
        ),
        TranslationItem(
            unit_id="emdash_ok",
            source_text="I know you...",
            bucket="DIALOGUE",
            speaker="MARCUS",
        ),
    ]
    db_500 = tmp_path / "wavec_500.db"

    async def run_500() -> tuple[BatchTranslationResult, str | None, str | None]:
        _, clk, slp = _instant_clock_and_sleep()
        with TranslationCache(db_500) as cache:
            async with AITranslator(
                cfg,
                cache=cache,
                transport=httpx.MockTransport(handler_500),
                sleep_fn=slp,
                clock=clk,
                use_short_phrases=False,
            ) as tr:
                res = await tr.translate_batch(items_500)
                c_rep = cache.get_translation(tr._build_key(items_500[0]))
                c_sib = cache.get_translation(tr._build_key(items_500[1]))
                return (
                    res,
                    c_rep.translated_text if c_rep else None,
                    c_sib.translated_text if c_sib else None,
                )

    res_500, c_rep, c_sib = asyncio.run(run_500())
    by_id_500 = {r.unit_id: r for r in res_500.results}
    assert by_id_500["fb_rep"].quarantined is False
    assert "qa_lost_number" in by_id_500["fb_rep"].qa_flags
    assert c_rep == "Aku punya beberapa koin."
    assert c_sib == "Aku punya beberapa koin."
    assert by_id_500["emdash_ok"].translated_text == "Aku tahu kamu..."

    # 2. Open circuit breaker before repair_queue persists qa_fallback & guards human_edit.
    def handler_open(_request: httpx.Request) -> httpx.Response:
        replies = [{"id": 0, "text": "Aku punya beberapa koin."}]
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": json.dumps({"translations": replies})},
                    }
                ]
            },
        )

    db_open = tmp_path / "wavec_open.db"

    async def run_open() -> tuple[BatchTranslationResult, str | None]:
        _, clk, slp = _instant_clock_and_sleep()
        with TranslationCache(db_open) as cache:
            async with AITranslator(
                cfg,
                cache=cache,
                transport=httpx.MockTransport(handler_open),
                sleep_fn=slp,
                clock=clk,
                use_short_phrases=False,
            ) as tr:
                orig_complete = tr._client.complete

                async def trip(*args: Any, **kwargs: Any) -> Any:
                    out = await orig_complete(*args, **kwargs)
                    tr._client.circuit_breaker._state = "open"
                    tr._client.circuit_breaker._opened_until = clk() + 60.0
                    return out

                tr._client.complete = trip  # type: ignore[method-assign]
                res = await tr.translate_batch([items_500[0]])
                entry = cache.get_translation(tr._build_key(items_500[0]))
                return res, entry.translated_text if entry else None

    res_open, cached_open = asyncio.run(run_open())
    assert res_open.results[0].quarantined is False
    assert "qa_lost_number" in res_open.results[0].qa_flags
    assert cached_open == "Aku punya beberapa koin."

    # Guard: human_edit in SQLite must not be overwritten by qa_fallback upsert.
    from lokarpg.core.cache import CacheEntry, hash_source_text

    with TranslationCache(db_open) as cache:
        probe_tr = AITranslator(cfg, cache=cache)
        key_fb = probe_tr._build_key(items_500[0])
        cache.upsert_translations(
            [
                CacheEntry(
                    cache_key=key_fb,
                    source_hash=hash_source_text(items_500[0].source_text),
                    context_bucket=items_500[0].bucket,
                    speaker_id=items_500[0].speaker,
                    mode="ai_cerdas",
                    provider=cfg.provider,
                    model_id=cfg.model_id,
                    source_text=items_500[0].source_text,
                    translated_text="Editan manual 5 koin.",
                    origin="human_edit",
                )
            ],
            allow_overwrite_human=True,
        )

        async def verify_guard() -> str | None:
            async with cache.async_writer() as wr:
                await probe_tr._commit_valid_results(wr, [(items_500[0], res_open.results[0])])
            kept = cache.get_translation(key_fb)
            return kept.translated_text if kept else None

        assert asyncio.run(verify_guard()) == "Editan manual 5 koin."


def test_wave_d_glossary_index_filters_function_words_and_splits_conjunctions() -> None:
    """_GlossaryIndex drops function words even for Actors and splits non-custom conjunctions."""
    from lokarpg.core.models import GlossaryTerm
    from lokarpg.translators.ai_translator import _GlossaryIndex

    idx = _GlossaryIndex.from_glossary(
        {
            "All": GlossaryTerm(target="All", mode="keep", category="Actors"),
            "Elena and Marcus": GlossaryTerm(
                target="Elena and Marcus", mode="keep", category="Actors"
            ),
            "Custom A and B": GlossaryTerm(target="Custom A and B", mode="keep", category="custom"),
        }
    )
    assert "All" not in idx.protectable_keep_terms
    assert "Elena and Marcus" not in idx.protectable_keep_terms
    assert "Elena" in idx.protectable_keep_terms
    assert "Marcus" in idx.protectable_keep_terms
    assert "Custom A and B" in idx.protectable_keep_terms


def test_glossary_index_match_terms_handles_expanded_conjunction_without_keyerror() -> None:
    """Expanded conjunction subterms must be retrievable via match_terms without KeyError."""
    from lokarpg.core.models import GlossaryTerm
    from lokarpg.translators.ai_translator import _GlossaryIndex

    idx = _GlossaryIndex.from_glossary(
        {
            "Elena and Marcus": GlossaryTerm(
                target="Elena and Marcus", mode="keep", category="Actors"
            )
        }
    )
    matched = idx.match_terms(["Elena berjalan menuju desa."])
    assert "Elena" in matched
    assert matched["Elena"].mode == "keep"
    assert matched["Elena"].target == "Elena"


def test_w22_jp_punctuation_normalizer_preserves_terms_and_urls() -> None:
    """JP punctuation normalization preserves glossary terms and inline URLs."""
    from lokarpg.translators.ai_translator import _normalize_jp_punctuation_preserving_terms

    sample = "エーテル・コア…… https://example.com/a――b だよ。"
    out = _normalize_jp_punctuation_preserving_terms(sample, ("エーテル・コア",))
    assert "エーテル・コア" in out
    assert "https://example.com/a――b" in out
    assert "..." in out
    assert out.endswith(".")


def test_w22_jp_short_phrase_normalizes_punctuation_before_validation() -> None:
    """JP short_phrases path runs URL/term-safe punctuation normalization."""

    class _StubShortPhrases:
        def lookup(self, text: str, bucket: str) -> str | None:
            return "Tes……" if (text == "テスト" and bucket == "UI_MENU") else None

    cfg = AIProviderConfig(
        provider="deepseek",
        model_id="deepseek-chat",
        api_key=SecretStr("sk-w22-sp-12345"),
    )
    tr = AITranslator(cfg, source_lang="ja", use_short_phrases=True)
    tr.short_phrases = _StubShortPhrases()  # type: ignore[assignment]
    item = TranslationItem(
        unit_id="u_sp",
        source_text="テスト",
        bucket="UI_MENU",
        speaker="UI",
    )

    async def run() -> BatchTranslationResult:
        _, clk, slp = _instant_clock_and_sleep()
        tr._sleep_fn = slp
        tr._clock = clk
        return await tr.translate_batch([item])

    res = asyncio.run(run())
    assert res.results[0].translated_text == "Tes..."


def test_w22_jp_speaker_role_capitalized_only_non_battle_log() -> None:
    """JP speaker role units capitalize leading prose letter without touching BATTLE_LOG."""
    cfg = AIProviderConfig(
        provider="deepseek",
        model_id="deepseek-chat",
        api_key=SecretStr("sk-w22-cap-12345"),
        output_format="json_schema",
    )

    def handler(_request: httpx.Request) -> httpx.Response:
        replies = [
            {"id": 0, "text": "bos"},
            {"id": 1, "text": "logres"},
        ]
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": json.dumps({"translations": replies})},
                    }
                ]
            },
        )

    items = [
        TranslationItem(
            unit_id="Map001.json:ev1:speaker",
            source_text="ボス",
            bucket="UI_MENU",
            speaker="ボス",
        ),
        TranslationItem(
            unit_id="Map001.json:ev2:battle",
            source_text="ログレス",
            bucket="BATTLE_LOG",
            speaker="ログレス",
        ),
    ]

    async def run() -> BatchTranslationResult:
        _, clk, slp = _instant_clock_and_sleep()
        async with AITranslator(
            cfg,
            source_lang="ja",
            use_short_phrases=False,
            transport=httpx.MockTransport(handler),
            sleep_fn=slp,
            clock=clk,
        ) as tr:
            return await tr.translate_batch(items)

    res = asyncio.run(run())
    by_id = {r.unit_id: r.translated_text for r in res.results}
    assert by_id["Map001.json:ev1:speaker"] == "Bos"
    assert by_id["Map001.json:ev2:battle"] == "logres"


def test_w22_fallback_paths_block_foreign_script_cache_poison(tmp_path: Path) -> None:
    """All 4 fallback commit paths tag qa_script_leak and skip SQLite commit on script leaks."""
    from lokarpg.core.models import RefusedSegment, TranslatedItemResult
    from lokarpg.core.shield import normalize_for_translation
    from lokarpg.translators.ai_translator import _PreparedItem

    cfg = AIProviderConfig(
        provider="deepseek",
        model_id="deepseek-chat",
        api_key=SecretStr("sk-w22-fb-12345"),
        output_format="json_schema",
    )
    items = [
        TranslationItem(
            unit_id=f"fb_{i}",
            source_text=f"Elena said hello {i}.",
            bucket="DIALOGUE",
            speaker="ELENA",
        )
        for i in range(4)
    ]
    leaked_fb = [
        TranslatedItemResult(
            unit_id=it.unit_id,
            source_text=it.source_text,
            translated_text=f"Elena berkata Привет {i}.",
            origin="ai_cerdas",
            qa_flags=("qa_lost_number",),
        )
        for i, it in enumerate(items)
    ]
    db_path = tmp_path / "w22_fb_poison.db"
    with TranslationCache(db_path) as cache:
        _, clk, slp = _instant_clock_and_sleep()

        def handler_open_or_bad(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(500, text="boom")

        async def run_paths() -> dict[str, TranslatedItemResult]:
            results: dict[str, TranslatedItemResult] = {}
            stats: dict[str, int] = {"quarantined": 0, "retries": 0, "api_calls": 0}
            refused: dict[str, RefusedSegment] = {}
            async with (
                cache.async_writer() as wr,
                AITranslator(
                    cfg,
                    cache=cache,
                    source_lang="en",
                    use_short_phrases=False,
                    transport=httpx.MockTransport(handler_open_or_bad),
                    sleep_fn=slp,
                    clock=clk,
                ) as tr,
            ):
                # Path 1: _resolve_fallbacks_or_quarantine.
                prep0 = _PreparedItem(
                    index=0,
                    item=items[0],
                    state=normalize_for_translation(items[0].source_text, bucket=items[0].bucket),
                )
                await tr._resolve_fallbacks_or_quarantine(
                    [prep0],
                    fallback_map={items[0].unit_id: leaked_fb[0]},
                    writer=wr,
                    results_by_unit=results,
                    refused_by_unit=refused,
                    stats=stats,
                )

                # Path 2: singleton QA retry exhausted (singleton_attempt=1).
                def handler_bad_qa(_request: httpx.Request) -> httpx.Response:
                    return httpx.Response(
                        200,
                        json={
                            "choices": [
                                {
                                    "finish_reason": "stop",
                                    "message": {
                                        "content": json.dumps(
                                            {
                                                "translations": [
                                                    {"id": 0, "text": "Elena berkata Привет 1."}
                                                ]
                                            }
                                        )
                                    },
                                }
                            ]
                        },
                    )

                prep1 = _PreparedItem(
                    index=1,
                    item=items[1],
                    state=normalize_for_translation(items[1].source_text, bucket=items[1].bucket),
                )
                async with AITranslator(
                    cfg,
                    cache=cache,
                    source_lang="en",
                    qa_retry_enabled=True,
                    use_short_phrases=False,
                    transport=httpx.MockTransport(handler_bad_qa),
                    sleep_fn=slp,
                    clock=clk,
                ) as tr_qa:
                    tr_qa._client.max_retries = 0
                    await tr_qa._execute_subbatch(
                        [prep1],
                        fmt="json_schema",
                        prev_context=(),
                        next_context=(),
                        writer=wr,
                        results_by_unit=results,
                        refused_by_unit=refused,
                        stats=stats,
                        singleton_attempt=1,
                    )

                # Path 3: qa_fallback_commits when circuit breaker is open.
                prep2 = _PreparedItem(
                    index=2,
                    item=items[2],
                    state=normalize_for_translation(items[2].source_text, bucket=items[2].bucket),
                )

                def handler_trip_then_qa(_request: httpx.Request) -> httpx.Response:
                    tr_cb._client.circuit_breaker.failure_threshold = 1
                    tr_cb._client.circuit_breaker.record_failure()
                    return httpx.Response(
                        200,
                        json={
                            "choices": [
                                {
                                    "finish_reason": "stop",
                                    "message": {
                                        "content": json.dumps(
                                            {
                                                "translations": [
                                                    {"id": 0, "text": "Elena berkata Привет 2."}
                                                ]
                                            }
                                        )
                                    },
                                }
                            ]
                        },
                    )

                async with AITranslator(
                    cfg,
                    cache=cache,
                    source_lang="en",
                    qa_retry_enabled=True,
                    use_short_phrases=False,
                    transport=httpx.MockTransport(handler_trip_then_qa),
                    sleep_fn=slp,
                    clock=clk,
                ) as tr_cb:
                    tr_cb._client.max_retries = 0
                    await tr_cb._execute_subbatch(
                        [prep2],
                        fmt="json_schema",
                        prev_context=(),
                        next_context=(),
                        writer=wr,
                        results_by_unit=results,
                        refused_by_unit=refused,
                        stats=stats,
                        singleton_attempt=0,
                    )

                # Path 4: fb_failed_commits when validation fails with fallback_map.
                def handler_invalid_escape(_request: httpx.Request) -> httpx.Response:
                    return httpx.Response(
                        200,
                        json={
                            "choices": [
                                {
                                    "finish_reason": "stop",
                                    "message": {
                                        "content": json.dumps(
                                            {"translations": [{"id": 0, "text": ""}]}
                                        )
                                    },
                                }
                            ]
                        },
                    )

                prep3 = _PreparedItem(
                    index=3,
                    item=items[3],
                    state=normalize_for_translation(items[3].source_text, bucket=items[3].bucket),
                )
                async with AITranslator(
                    cfg,
                    cache=cache,
                    source_lang="en",
                    use_short_phrases=False,
                    transport=httpx.MockTransport(handler_invalid_escape),
                    sleep_fn=slp,
                    clock=clk,
                ) as tr_fail:
                    tr_fail._client.max_retries = 0
                    await tr_fail._execute_subbatch(
                        [prep3],
                        fmt="json_schema",
                        prev_context=(),
                        next_context=(),
                        writer=wr,
                        results_by_unit=results,
                        refused_by_unit=refused,
                        stats=stats,
                        qa_fallback=leaked_fb[3],
                    )
            return results

        out = asyncio.run(run_paths())
        for it in items:
            assert "qa_script_leak" in out[it.unit_id].qa_flags
            key = AITranslator(cfg, source_lang="en", use_short_phrases=False)._build_key(it)
            assert cache.get_translation(key) is None


def test_w22_shared_jp_term_replacements_reexport() -> None:
    """ai_translator re-exports the shared build_jp_term_replacements helper from core.models."""
    from lokarpg.core.models import GlossaryTerm, build_jp_term_replacements
    from lokarpg.translators.ai_translator import _build_jp_term_replacements

    assert _build_jp_term_replacements is build_jp_term_replacements
    profile = GameStyleProfile(
        version=1,
        game_title="Test",
        genre_and_tone="Fantasy",
        glossary={"村長": GlossaryTerm(target="Kepala Desa", mode="translate", category="NPCs")},
    )
    assert _build_jp_term_replacements(profile, "ja") == {"村長": "Kepala Desa"}


def test_w22_cooldown_wait_uses_half_open_pool_slot() -> None:
    """_resolve_cooldown_wait_seconds polls briefly when another pool slot is half_open."""
    from lokarpg.translators.ai_translator import _HALF_OPEN_POLL_WAIT_SECONDS

    _, clk, slp = _instant_clock_and_sleep()
    cfg = AIProviderConfig(
        provider="gemini",
        model_id="gemini-3.5-flash-lite",
        api_keys=(SecretStr("AIzaPoolKey0000001"), SecretStr("AIzaPoolKey0000002")),
    )
    tr = AITranslator(cfg, use_short_phrases=False, sleep_fn=slp, clock=clk, rng=lambda: 0.0)
    assert tr._client._key_pool is not None
    slot0, slot1 = tr._client._key_pool.slots
    tr._client._key_pool.mark_disabled(slot0, "auth_error", RuntimeError("bad"))
    slot1.circuit_breaker.failure_threshold = 1
    slot1.circuit_breaker.record_failure()
    t_now = clk()
    slot1.circuit_breaker._clock = lambda: t_now + 60.0
    assert slot1.circuit_breaker.state == "half_open"
    assert tr._resolve_cooldown_wait_seconds(0, from_open_breaker=True) == pytest.approx(
        _HALF_OPEN_POLL_WAIT_SECONDS
    )


def test_ai_cooldown_early_wakeup_settles_without_burning_cycles() -> None:
    """Coarse-clock early wakeups settle inside the same cooldown cycle without raising."""
    tick = 0.015625
    now = 100.0
    first_cooldown_woken_early = False
    sleep_calls: list[float] = []
    cooldown_events: list[tuple[float, int, int, str]] = []
    calls = 0

    def coarse_clock() -> float:
        return now

    async def coarse_sleep(seconds: float) -> None:
        nonlocal now, first_cooldown_woken_early
        sleep_calls.append(seconds)
        if not first_cooldown_woken_early and seconds >= 0.04:
            first_cooldown_woken_early = True
            now += 3 * tick
            return
        if seconds >= tick:
            steps = max(1, int((seconds + tick - 1e-9) // tick))
            now += steps * tick

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls <= 2:
            return httpx.Response(503, headers={"Retry-After": "0.01"}, text="Busy")
        body = json.loads(request.content.decode("utf-8"))
        user_text = body["messages"][-1]["content"]
        replies = []
        for line in user_text.splitlines():
            if line.startswith('{"id":'):
                obj = json.loads(line)
                replies.append({"id": obj["id"], "text": f"Terjemahan {obj['id']}."})
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": json.dumps({"translations": replies})},
                    }
                ]
            },
        )

    breaker = CircuitBreaker(
        failure_threshold=1,
        cooldown_seconds=0.05,
        jitter_ratio=0.0,
        clock=coarse_clock,
        rng=lambda: 0.0,
    )
    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-4o-mini",
        api_key=SecretStr("sk-early-wakeup-test-1234"),
        base_url="https://api.example.invalid/v1",
        rpm_limit=0,
        tpm_limit=0,
    )
    items = [
        TranslationItem(
            unit_id=f"ew_{i}",
            source_text=f"Hold the gate {i}.",
            bucket="DIALOGUE",
            file_name="Map001.json",
        )
        for i in range(3)
    ]

    async def run() -> BatchTranslationResult:
        loop = asyncio.get_running_loop()
        orig_res = getattr(loop, "_clock_resolution", 0.016)
        loop._clock_resolution = tick  # type: ignore[attr-defined]
        try:
            client = AIClient(
                cfg,
                transport=httpx.MockTransport(handler),
                circuit_breaker=breaker,
                sleep_fn=coarse_sleep,
                clock=coarse_clock,
                rng=lambda: 0.0,
                max_retries=1,
            )
            async with AITranslator(
                cfg,
                style_profile=_make_sample_profile(),
                client=client,
                sleep_fn=coarse_sleep,
                clock=coarse_clock,
                max_cooldown_cycles=2,
                raise_on_breaker_exhausted=True,
                on_cooldown_wait=lambda w, cyc, mx, rsn: cooldown_events.append((w, cyc, mx, rsn)),
            ) as translator:
                return await translator.translate_batch(items)
        finally:
            loop._clock_resolution = orig_res  # type: ignore[attr-defined]

    res = asyncio.run(run())
    assert first_cooldown_woken_early is True
    assert calls == 3
    assert len(cooldown_events) == 1
    assert cooldown_events[0][1] == 1
    assert all(not r.quarantined for r in res.results)
    assert breaker.state == "closed"
    assert any(s >= tick for s in sleep_calls[1:])


def test_w3a_dedup_sibling_blocks_cache_on_script_leak_and_commits_clean(tmp_path: Path) -> None:
    """Siblings of a qa_script_leak rep must not be cached; clean siblings must be cached."""
    cfg = AIProviderConfig(
        provider="deepseek",
        model_id="deepseek-chat",
        api_key=SecretStr("sk-w3a-dedup-12345"),
        output_format="json_schema",
    )
    leaked_items = [
        TranslationItem(unit_id="leak_0", source_text="テスト発言です。", bucket="DIALOGUE"),
        TranslationItem(unit_id="leak_1", source_text="テスト発言です。", bucket="DIALOGUE"),
    ]
    clean_items = [
        TranslationItem(unit_id="ok_0", source_text="こんにちは世界。", bucket="DIALOGUE"),
        TranslationItem(unit_id="ok_1", source_text="こんにちは世界。", bucket="DIALOGUE"),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.content.decode("utf-8")
        text = "Halo Привет dunia." if "テスト発言" in body else "Halo dunia."
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": json.dumps({"translations": [{"id": 0, "text": text}]})
                        },
                    }
                ]
            },
        )

    db_path = tmp_path / "w3a_dedup.db"
    with TranslationCache(db_path) as cache:
        _, clk, slp = _instant_clock_and_sleep()

        async def run() -> tuple[BatchTranslationResult, BatchTranslationResult]:
            async with AITranslator(
                cfg,
                cache=cache,
                source_lang="ja",
                qa_retry_enabled=True,
                use_short_phrases=False,
                transport=httpx.MockTransport(handler),
                sleep_fn=slp,
                clock=clk,
            ) as tr:
                tr._client.max_retries = 0
                r_leak = await tr.translate_batch(leaked_items)
                r_clean = await tr.translate_batch(clean_items)
                return r_leak, r_clean

        r_leak, r_clean = asyncio.run(run())
        assert "qa_script_leak" in r_leak.results[0].qa_flags
        assert "qa_script_leak" in r_leak.results[1].qa_flags
        assert r_clean.results[0].qa_flags == ()
        assert r_clean.results[1].translated_text == "Halo dunia."

        tr_key = AITranslator(cfg, cache=cache, source_lang="ja", use_short_phrases=False)
        assert cache.get_translation(tr_key._build_key(leaked_items[1])) is None
        cached_clean = cache.get_translation(tr_key._build_key(clean_items[1]))
        assert cached_clean is not None
        assert cached_clean.translated_text == "Halo dunia."


def test_w4a1_custom_tags_golden_cache_key_and_qa_rules_register(tmp_path: Path) -> None:
    from typing import Literal

    from lokarpg.core.cache import build_cache_key
    from lokarpg.core.custom_rules import parse_custom_qa_rules_text
    from lokarpg.core.qa import check_unit_qa
    from lokarpg.core.validator import validate_translation
    from lokarpg.l10n.en_id.postedit import PostEditor
    from lokarpg.translators.free_google import FreeGoogleTranslator

    cfg = AIProviderConfig(
        provider="deepseek",
        model_id="deepseek-chat",
        api_key=SecretStr("sk-w4a1-key-12345"),
        output_format="json_schema",
    )
    item = TranslationItem(unit_id="u1", source_text="Hello world.", bucket="DIALOGUE")

    # Golden cache-key check: custom_tags=() must match direct build_cache_key() byte-for-byte.
    tr_empty = AITranslator(cfg, source_lang="en", custom_tags=(), use_short_phrases=False)
    gh, ph, sh = tr_empty._resolved_profile_hashes()
    expected_ai = build_cache_key(
        mode="ai_cerdas",
        provider=cfg.provider,
        model_id=cfg.model_id,
        prompt_ver=tr_empty.effective_prompt_ver,
        glossary_hash=gh,
        pronoun_matrix_hash=ph,
        style_guide_hash=sh,
        speaker_id=tr_empty._effective_speaker_id(item),
        context_bucket=item.bucket,
        normalized_source=item.source_text,
        source_lang="en",
    )
    assert tr_empty._build_key(item) == expected_ai
    tr_tags = AITranslator(cfg, source_lang="en", custom_tags=("\\X",), use_short_phrases=False)
    assert tr_tags._build_key(item) != expected_ai

    fg_empty = FreeGoogleTranslator(source_lang="en", custom_tags=())
    expected_fg = build_cache_key(
        mode="free",
        provider=fg_empty.provider_name,
        model_id=fg_empty.model_id,
        prompt_ver=fg_empty.prompt_ver,
        glossary_hash=fg_empty.glossary_hash,
        pronoun_matrix_hash=fg_empty.pronoun_matrix_hash,
        style_guide_hash=fg_empty.style_guide_hash,
        speaker_id=item.speaker,
        context_bucket=item.bucket,
        normalized_source=item.source_text,
        source_lang="en",
    )
    assert fg_empty._build_key(item, "free") == expected_fg
    fg_tags = FreeGoogleTranslator(source_lang="en", custom_tags=("\\X",))
    assert fg_tags._build_key(item, "free") != expected_fg

    # Validator, QA, and PostEditor propagate custom_tags.
    assert not validate_translation("Halo [hl] dunia", "Halo dunia", custom_tags=("hl",)).valid
    assert validate_translation("Halo [hl] dunia", "Halo [hl] dunia", custom_tags=("hl",)).valid
    qa_unit = TextUnit(
        unit_id="q1",
        file_name="Map001.json",
        bucket="DIALOGUE",
        source_text="Halo [hl] dunia",
        location="ev1",
    )
    qa_flags = {i.code for i in check_unit_qa(qa_unit, "Halo [hl] dunia", custom_tags=("hl",))}
    assert "qa_still_english" not in qa_flags
    assert (
        PostEditor(source_lang="en").postedit(
            "Halo [hl] dunia", source_text="Hello [hl] world", custom_tags=("hl",)
        )
        == "Halo [hl] dunia"
    )

    # AI mode applies --qa-rules replacements gated by register.
    rules = parse_custom_qa_rules_text(
        "replacements:\n"
        '  - pattern: "tidak"\n'
        '    replacement: "nggak"\n'
        "    registers:\n"
        "      - santai\n",
        label="test_qa_rules.yaml",
    )

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": json.dumps(
                                {"translations": [{"id": 0, "text": "Aku tidak tahu."}]}
                            )
                        },
                    }
                ]
            },
        )

    item_npc = TranslationItem(
        unit_id="u_npc", source_text="Hello world.", bucket="DIALOGUE", speaker="ALDRIC"
    )

    async def run_reg(reg: Literal["santai", "formal"]) -> str:
        _, clk, slp = _instant_clock_and_sleep()
        async with AITranslator(
            cfg,
            source_lang="en",
            register=reg,
            custom_qa_rules=rules,
            use_short_phrases=False,
            transport=httpx.MockTransport(handler),
            sleep_fn=slp,
            clock=clk,
        ) as tr:
            res = await tr.translate_batch([item_npc])
            return res.results[0].translated_text

    assert asyncio.run(run_reg("santai")) == "Aku nggak tahu."
    assert asyncio.run(run_reg("formal")) == "Aku tidak tahu."


def test_w4a2_jp_entity_mode_prereplace_golden_cache_keys_and_integration() -> None:
    from lokarpg.core.cache import build_cache_key
    from lokarpg.core.models import GlossaryTerm, apply_jp_entity_prereplace
    from lokarpg.translators.free_google import FreeGoogleTranslator

    # 1. Helper pads CJK boundaries without double-space and leaves MV escapes intact.
    assert (
        apply_jp_entity_prereplace(
            r"\C[2]待って勇者だ\C[0]",
            {"勇者": "Kaito", "勇": "X"},
        )
        == r"\C[2]待って Kaito だ\C[0]"
    )
    assert apply_jp_entity_prereplace("待って 勇者 だ", {"勇者": "Kaito"}) == "待って Kaito だ"

    # 2. Golden cache-key checks.
    cfg = AIProviderConfig(
        provider="deepseek",
        model_id="deepseek-chat",
        api_key=SecretStr("sk-w4a2-key-12345"),
        output_format="json_schema",
    )
    profile = GameStyleProfile(
        genre_and_tone="fantasy",
        glossary={"勇者": GlossaryTerm(target="Kaito", mode="translate", category="Actors")},
    )
    ja_item = TranslationItem(unit_id="j1", source_text="勇者が来た。", bucket="DIALOGUE")
    en_item = TranslationItem(unit_id="e1", source_text="Hero arrived.", bucket="DIALOGUE")

    tr_ja_def = AITranslator(cfg, style_profile=profile, source_lang="ja", jp_entity_mode="default")
    tr_ja_pre = AITranslator(
        cfg, style_profile=profile, source_lang="ja", jp_entity_mode="prereplace"
    )
    tr_en_pre = AITranslator(
        cfg, style_profile=profile, source_lang="en", jp_entity_mode="prereplace"
    )
    assert tr_ja_def.effective_prompt_ver.endswith(":jp4")
    assert tr_ja_pre.effective_prompt_ver.endswith(":jp4:prereplace")
    assert ":prereplace" not in tr_en_pre.effective_prompt_ver
    assert tr_ja_pre._build_key(ja_item) != tr_ja_def._build_key(ja_item)

    gh, ph, sh = tr_en_pre._resolved_profile_hashes()
    assert tr_en_pre._build_key(en_item) == build_cache_key(
        mode="ai_cerdas",
        provider=cfg.provider,
        model_id=cfg.model_id,
        prompt_ver=tr_en_pre.effective_prompt_ver,
        glossary_hash=gh,
        pronoun_matrix_hash=ph,
        style_guide_hash=sh,
        speaker_id=tr_en_pre._effective_speaker_id(en_item),
        context_bucket=en_item.bucket,
        normalized_source=en_item.source_text,
        source_lang="en",
    )

    fg_ja_def = FreeGoogleTranslator(
        style_profile=profile, source_lang="ja", jp_entity_mode="default"
    )
    fg_ja_pre = FreeGoogleTranslator(
        style_profile=profile, source_lang="ja", jp_entity_mode="prereplace"
    )
    fg_ja_pre_jp2 = FreeGoogleTranslator(
        style_profile=profile, source_lang="ja", prompt_ver="v1:jp2", jp_entity_mode="prereplace"
    )
    assert fg_ja_def._build_key(ja_item, "free_html") != fg_ja_pre._build_key(ja_item, "free_html")
    assert fg_ja_pre_jp2._build_key(ja_item, "free_html") == build_cache_key(
        mode="free_html",
        provider=fg_ja_pre_jp2.provider_name,
        model_id=fg_ja_pre_jp2.model_id,
        prompt_ver="v1:jp3:prereplace",
        glossary_hash=fg_ja_pre_jp2.glossary_hash,
        pronoun_matrix_hash=fg_ja_pre_jp2.pronoun_matrix_hash,
        style_guide_hash=fg_ja_pre_jp2.style_guide_hash,
        speaker_id=ja_item.speaker,
        context_bucket=ja_item.bucket,
        normalized_source=ja_item.source_text,
        source_lang="ja",
    )

    # 3. Shield helper for Free uses term_replacements=None when prereplace is active.
    sh_payload = fg_ja_pre._shield_text_for_free(
        "待って勇者だ",
        mode="free_html",
        protected_terms=(),
        bucket="DIALOGUE",
        ignore_case=False,
    )
    assert "勇者" not in sh_payload.masked_text
    assert "Kaito" in sh_payload.name_map.values()
