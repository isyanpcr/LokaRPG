"""Wave 10 v0.4.8 TDD tests: Set-Cover Profiler (128), Native Batch API & Dynamic TM."""

from __future__ import annotations

import asyncio
import inspect
import json
from datetime import date
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr

from lokarpg.cli import build_parser
from lokarpg.core.cache import TranslationCache
from lokarpg.core.models import (
    DatabaseTerms,
    FontInfo,
    GameStyleProfile,
    LogicScanReport,
    ParsedProject,
    PluginFlags,
    ProjectProfile,
    TextUnit,
    TranslationItem,
)
from lokarpg.translators.ai_client import AIProviderConfig, estimate_translation_cost
from lokarpg.translators.ai_translator import AITranslator
from lokarpg.translators.profiler import GameStyleProfiler, build_profiler_sample


def _make_parsed_for_profiler(tmp_path: Path, units: list[TextUnit]) -> ParsedProject:
    profile = ProjectProfile(
        project_root=tmp_path,
        app_root=tmp_path,
        data_dir=tmp_path / "data",
        game_title="Wave10 RPG",
        plugins=PluginFlags(),
        font=FontInfo(),
        database=DatabaseTerms(),
    )
    return ParsedProject(profile=profile, logic_scan=LogicScanReport(), units=tuple(units))


def test_set_cover_profiler_128_dedup_and_coverage(tmp_path: Path) -> None:
    sig_build = inspect.signature(build_profiler_sample)
    sig_prof = inspect.signature(GameStyleProfiler.profile_project)
    assert sig_build.parameters["max_samples"].default == 128
    assert sig_prof.parameters["max_samples"].default == 128

    units: list[TextUnit] = []
    # Add 20 identical duplicate lines (different whitespace/case) -> must dedup to 1.
    for i in range(20):
        units.append(
            TextUnit(
                unit_id=f"dup_{i}",
                file_name="Map001.json",
                bucket="DIALOGUE",
                speaker="Hero",
                source_text="  Please   help me find the Sword!  "
                if i % 2 == 0
                else "please help me find the sword!",
                location=f"Map001:ev1:0:{i}",
            )
        )
    # Add distinct speakers, files/arcs, choices, descriptions, and linguistic markers.
    for idx, fname in enumerate(("Map001.json", "Map005.json", "Map012.json", "CommonEvents.json")):
        units.append(
            TextUnit(
                unit_id=f"arc_{idx}",
                file_name=fname,
                bucket="DIALOGUE",
                speaker=f"Speaker{idx}",
                source_text=f"I think you should check the ancient Gate {idx} right now, dude!",
                location=f"{fname}:ev{idx}:0:0",
            )
        )
    units.append(
        TextUnit(
            unit_id="ch_1",
            file_name="Map002.json",
            bucket="CHOICE",
            speaker="NARRATOR",
            source_text="Enter the Royal Citadel",
            location="Map002:ev1:1:0",
        )
    )
    units.append(
        TextUnit(
            unit_id="desc_1",
            file_name="Items.json",
            bucket="UI_MENU",
            speaker="NARRATOR",
            source_text="Restores 50 HP immediately in battle.",
            location="Items:1:desc",
        )
    )
    parsed = _make_parsed_for_profiler(tmp_path, units)
    sample = build_profiler_sample(parsed, source_lang="en")

    norm_texts = [" ".join(u.source_text.lower().split()) for u in sample]
    assert len(norm_texts) == len(set(norm_texts))
    speakers = {u.speaker for u in sample}
    assert {"Hero", "Speaker0", "Speaker1", "Speaker2", "Speaker3"}.issubset(speakers)
    buckets = {u.bucket for u in sample}
    assert "DIALOGUE" in buckets
    assert "CHOICE" in buckets
    assert "UI_MENU" in buckets
    files = {u.file_name for u in sample}
    assert {"Map001.json", "Map005.json", "Map012.json", "CommonEvents.json"}.issubset(files)

    # Explicit max_samples=N is respected.
    assert len(build_profiler_sample(parsed, max_samples=3, source_lang="en")) == 3


def test_estimate_translation_cost_batch_50_percent_discount() -> None:
    items = [
        TranslationItem(unit_id="u1", source_text="Hello brave traveler!", bucket="DIALOGUE"),
        TranslationItem(unit_id="u2", source_text="Welcome to our village.", bucket="DIALOGUE"),
    ]
    g_std = estimate_translation_cost(
        items,
        provider="gemini",
        model_id="gemini-3.5-flash-lite",
        system_prompt_tokens=4000,
        glossary_tokens_per_batch=200,
        batch_size=1,
        as_of=date(2026, 12, 1),
        is_batch=False,
    )
    g_batch = estimate_translation_cost(
        items,
        provider="gemini",
        model_id="gemini-3.5-flash-lite",
        system_prompt_tokens=4000,
        glossary_tokens_per_batch=200,
        batch_size=1,
        as_of=date(2026, 12, 1),
        is_batch=True,
    )
    assert g_batch.min_usd == pytest.approx(g_std.min_usd * 0.5, rel=1e-4)
    assert g_batch.max_usd == pytest.approx(g_std.max_usd * 0.5, rel=1e-4)

    o_std = estimate_translation_cost(
        items,
        provider="openai_compat",
        model_id="gpt-6-luna",
        base_url="https://api.openai.com/v1",
        is_batch=False,
    )
    o_batch = estimate_translation_cost(
        items,
        provider="openai_compat",
        model_id="gpt-6-luna",
        base_url="https://api.openai.com/v1",
        is_batch=True,
    )
    assert o_batch.min_usd == pytest.approx(o_std.min_usd * 0.5, rel=1e-4)
    assert o_batch.max_usd == pytest.approx(o_std.max_usd * 0.5, rel=1e-4)

    # Non-batch provider (e.g. deepseek) is NOT discounted 50% by is_batch flag.
    ds_std = estimate_translation_cost(
        items,
        provider="deepseek",
        model_id="deepseek-flash",
        is_batch=False,
    )
    ds_batch = estimate_translation_cost(
        items,
        provider="deepseek",
        model_id="deepseek-flash",
        is_batch=True,
    )
    assert ds_batch.min_usd == pytest.approx(ds_std.min_usd, rel=1e-6)


def test_gemini_and_openai_batch_api_lifecycle_and_resume(tmp_path: Path) -> None:
    from lokarpg.translators.batch_api import BatchJobItem, NativeBatchRunner

    items = [
        BatchJobItem(custom_id="b0", system_prompt="sys", user_prompt="usr0"),
        BatchJobItem(custom_id="b1", system_prompt="sys", user_prompt="usr1"),
    ]

    # 1. Gemini lifecycle + resume without double-submit.
    g_calls: list[tuple[str, str]] = []
    g_polls = 0

    def g_handler(req: httpx.Request) -> httpx.Response:
        nonlocal g_polls
        g_calls.append((req.method, req.url.path))
        if req.method == "POST" and req.url.path.endswith(":batchGenerateContent"):
            return httpx.Response(200, json={"name": "batches/g-123"})
        if req.method == "GET" and req.url.path.endswith("/batches/g-123"):
            g_polls += 1
            if g_polls == 1:
                return httpx.Response(
                    200,
                    json={"name": "batches/g-123", "metadata": {"state": "JOB_STATE_RUNNING"}},
                )
            return httpx.Response(
                200,
                json={
                    "name": "batches/g-123",
                    "metadata": {"state": "JOB_STATE_SUCCEEDED"},
                    "response": {
                        "inlinedResponses": {
                            "inlinedResponses": [
                                {
                                    "metadata": {"key": "b0"},
                                    "response": {
                                        "candidates": [
                                            {"content": {"parts": [{"text": "hasil-0"}]}}
                                        ]
                                    },
                                },
                                {
                                    "metadata": {"key": "b1"},
                                    "response": {
                                        "candidates": [
                                            {"content": {"parts": [{"text": "hasil-1"}]}}
                                        ]
                                    },
                                },
                            ]
                        }
                    },
                },
            )
        return httpx.Response(404, json={"error": "unexpected"})

    g_work = tmp_path / "g_work"
    g_cfg = AIProviderConfig(
        provider="gemini",
        model_id="gemini-3.5-flash-lite",
        api_key=SecretStr("gk-test"),
    )
    g_runner = NativeBatchRunner(
        g_cfg,
        transport=httpx.MockTransport(g_handler),
        work_dir=g_work,
        poll_interval_s=0.0,
    )
    g_out = asyncio.run(g_runner.run_batch_job(items))
    assert g_out == {"b0": "hasil-0", "b1": "hasil-1"}
    assert sum(1 for m, _ in g_calls if m == "POST") == 1

    # Resume state test: pre-seed existing batch_job_id with matching hash/model -> ZERO POST.
    from lokarpg.translators.batch_api import _compute_items_hash

    g_resume_dir = tmp_path / "g_resume"
    g_resume_dir.mkdir()
    (g_resume_dir / "batch_api_state.json").write_text(
        json.dumps(
            {
                "provider": "gemini",
                "batch_job_id": "batches/g-123",
                "status": "submitted",
                "items_hash": _compute_items_hash(
                    items,
                    g_cfg.model_id,
                    temperature=g_cfg.temperature,
                    base_url="https://generativelanguage.googleapis.com/v1beta",
                ),
                "model_id": g_cfg.model_id,
            }
        ),
        encoding="utf-8",
    )
    g_calls.clear()
    g_polls = 1  # Next GET returns SUCCEEDED immediately.
    g_resume_runner = NativeBatchRunner(
        g_cfg,
        transport=httpx.MockTransport(g_handler),
        work_dir=g_resume_dir,
        poll_interval_s=0.0,
    )
    g_resumed = asyncio.run(g_resume_runner.run_batch_job(items))
    assert g_resumed == {"b0": "hasil-0", "b1": "hasil-1"}
    assert sum(1 for m, _ in g_calls if m == "POST") == 0

    # 2. OpenAI lifecycle.
    o_calls: list[tuple[str, str]] = []
    o_polls = 0

    def o_handler(req: httpx.Request) -> httpx.Response:
        nonlocal o_polls
        o_calls.append((req.method, req.url.path))
        if req.method == "POST" and req.url.path.endswith("/v1/files"):
            return httpx.Response(200, json={"id": "file-in-1"})
        if req.method == "POST" and req.url.path.endswith("/v1/batches"):
            body = json.loads(req.content.decode("utf-8"))
            assert body["completion_window"] == "24h"
            assert body["input_file_id"] == "file-in-1"
            return httpx.Response(200, json={"id": "batch_o_1", "status": "in_progress"})
        if req.method == "GET" and req.url.path.endswith("/v1/batches/batch_o_1"):
            o_polls += 1
            if o_polls == 1:
                return httpx.Response(200, json={"id": "batch_o_1", "status": "in_progress"})
            return httpx.Response(
                200,
                json={
                    "id": "batch_o_1",
                    "status": "completed",
                    "output_file_id": "file-out-1",
                },
            )
        if req.method == "GET" and req.url.path.endswith("/v1/files/file-out-1/content"):
            lines = [
                json.dumps(
                    {
                        "custom_id": "b0",
                        "response": {"body": {"choices": [{"message": {"content": "oai-0"}}]}},
                    }
                ),
                json.dumps(
                    {
                        "custom_id": "b1",
                        "response": {"body": {"choices": [{"message": {"content": "oai-1"}}]}},
                    }
                ),
            ]
            return httpx.Response(200, text="\n".join(lines))
        return httpx.Response(404, json={"error": "unexpected"})

    o_cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-6-luna",
        base_url="https://api.openai.com/v1",
        api_key=SecretStr("sk-test"),
    )
    o_runner = NativeBatchRunner(
        o_cfg,
        transport=httpx.MockTransport(o_handler),
        work_dir=tmp_path / "o_work",
        poll_interval_s=0.0,
    )
    o_out = asyncio.run(o_runner.run_batch_job(items))
    assert o_out == {"b0": "oai-0", "b1": "oai-1"}
    assert any(p.endswith("/v1/files") for m, p in o_calls if m == "POST")
    assert any(p.endswith("/v1/batches") for m, p in o_calls if m == "POST")

    # 3. Unsupported providers raise ValueError.
    for bad_prov, bad_model in (
        ("ollama", "qwen3:8b"),
        ("deepseek", "deepseek-flash"),
        ("openrouter", "openrouter/free"),
    ):
        bad_cfg = AIProviderConfig(
            provider=bad_prov,
            model_id=bad_model,
            api_key=None if bad_prov == "ollama" else SecretStr("k"),
        )
        with pytest.raises(ValueError):
            NativeBatchRunner(bad_cfg)


def test_ai_translator_batch_api_dispatch_and_pipeline_reuse(tmp_path: Path) -> None:
    def g_handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST" and req.url.path.endswith(":batchGenerateContent"):
            body = json.loads(req.content.decode("utf-8"))
            req_key = body["batch"]["inputConfig"]["requests"]["requests"][0]["metadata"]["key"]
            return httpx.Response(200, json={"name": f"batches/job-{req_key}"})
        if req.method == "GET" and "/batches/job-" in req.url.path:
            req_key = req.url.path.split("/batches/job-", 1)[1]
            payload = json.dumps({"id": 0, "text": "Halo pejuang!"}, ensure_ascii=False)
            return httpx.Response(
                200,
                json={
                    "name": f"batches/job-{req_key}",
                    "metadata": {"state": "JOB_STATE_SUCCEEDED"},
                    "response": {
                        "inlinedResponses": {
                            "inlinedResponses": [
                                {
                                    "metadata": {"key": req_key},
                                    "response": {
                                        "candidates": [{"content": {"parts": [{"text": payload}]}}]
                                    },
                                }
                            ]
                        }
                    },
                },
            )
        return httpx.Response(404)

    cache = TranslationCache(tmp_path / "cache.db")
    cfg = AIProviderConfig(
        provider="gemini",
        model_id="gemini-3.5-flash-lite",
        api_key=SecretStr("gk-test"),
        output_format="jsonl",
        use_batch_api=True,
    )
    translator = AITranslator(
        cfg,
        cache=cache,
        transport=httpx.MockTransport(g_handler),
        work_dir=tmp_path / "work",
        use_short_phrases=False,
    )
    items = [TranslationItem(unit_id="u1", source_text="Hello warrior!", bucket="DIALOGUE")]
    batch_res = asyncio.run(translator.translate_batch(items))
    by_id = {r.unit_id: r for r in batch_res.results}
    assert by_id["u1"].translated_text == "Halo pejuang!"
    assert not by_id["u1"].quarantined
    cache.close()


def test_cross_batch_dynamic_tm_and_prompt_cache_invariants(tmp_path: Path) -> None:
    cfg = AIProviderConfig(
        provider="gemini",
        model_id="gemini-3.5-flash-lite",
        api_key=SecretStr("gk-test"),
    )
    profile = GameStyleProfile(genre_and_tone="Fantasi RPG epik")
    translator = AITranslator(cfg, style_profile=profile, use_short_phrases=False)

    # Seed intra-job Dynamic TM as if batch 1 committed cleanly.
    translator._record_intra_job_tm(
        "The Ancient Crystal shines brightly.",
        "Kristal Kuno bersinar terang.",
    )
    matches = translator._lookup_dynamic_tm(
        ["The Ancient Crystal glows softly."],
        limit=6,
        score_cutoff=75,
    )
    assert len(matches) == 1
    assert matches[0] == ("The Ancient Crystal shines brightly.", "Kristal Kuno bersinar terang.")

    # Verify prompt ordering & cache prefix invariants.
    from lokarpg.core.shield import shield_text
    from lokarpg.translators.ai_translator import _PreparedItem

    it = TranslationItem(unit_id="u2", source_text="The Ancient Crystal glows.", bucket="DIALOGUE")
    from lokarpg.core.shield import normalize_for_translation

    st = normalize_for_translation(it.source_text, bucket=it.bucket)
    prep = _PreparedItem(index=0, item=it, state=st)
    pl = shield_text(st.normalized_body, mode="ai", bucket=it.bucket)

    sys_en, usr_en = translator._build_prompts(
        [prep],
        [pl],
        fmt="json_schema",
        prev_context=(),
        next_context=(),
        dynamic_tm_hints=matches,
    )
    assert 3700 <= len(sys_en) <= 4200
    assert usr_en.startswith("<style_profile>")
    untrusted_idx = usr_en.find("<untrusted_data_")
    dtm_idx = usr_en.find("<dynamic_tm>")
    target_idx = usr_en.find("TARGET ITEMS TO TRANSLATE:\n")
    assert untrusted_idx != -1
    assert untrusted_idx < dtm_idx < target_idx

    translator_ja = AITranslator(cfg, style_profile=profile, source_lang="ja")
    sys_ja, _ = translator_ja._build_prompts(
        [prep], [pl], fmt="json_schema", prev_context=(), next_context=()
    )
    assert len(sys_ja) <= len(sys_en)


def test_cli_batch_api_flag_wiring() -> None:
    parser = build_parser()
    args = parser.parse_args(["translate", "D:\\Games\\Sample", "--mode", "ai", "--batch-api"])
    assert args.batch_api is True
