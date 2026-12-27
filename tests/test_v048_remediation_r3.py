"""TDD tests for LokaRPG v0.4.8 Remediation Batch R3 (#15-#21, #34-#41)."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from pydantic import SecretStr

from lokarpg.core.layout import TextWidthMeasurer, _hard_wrap_text, _split_plain_oversized_word
from lokarpg.core.models import (
    DatabaseTerms,
    FontInfo,
    GameStyleProfile,
    LayoutConfig,
    LogicScanReport,
    ParsedProject,
    PluginFlags,
    ProjectProfile,
    TextUnit,
    TranslationItem,
)
from lokarpg.core.qa import _detect_pronoun_mix, audit_hapax_legomena, split_match_jp
from lokarpg.core.shield import normalize_for_translation, shield_text
from lokarpg.l10n.en_id.postedit import PostEditor
from lokarpg.translators.ai_client import AIChatResult, AIProviderConfig, TranslationBackendError
from lokarpg.translators.ai_translator import AITranslator, _PreparedItem
from lokarpg.translators.batch_api import BatchJobItem, NativeBatchRunner, supports_native_batch_api
from lokarpg.translators.profiler import (
    _PROFILER_SCHEMA,
    _build_profiler_prompts,
    _parse_profiler_response,
    build_profiler_sample,
    collect_speaker_roster,
)


def _dummy_parsed(units: list[TextUnit], *, title: str = "R3 Test") -> ParsedProject:
    profile = ProjectProfile(
        project_root=Path("."),
        app_root=Path("."),
        data_dir=Path("data"),
        engine="mv",
        game_title=title,
        plugins=PluginFlags(),
        font=FontInfo(),
        database=DatabaseTerms(),
    )
    return ParsedProject(profile=profile, units=units, logic_scan=LogicScanReport())


def _make_translator(
    *,
    provider: str = "gemini",
    model_id: str = "gemini-2.5-flash",
    source_lang: str = "en",
    use_batch_api: bool = False,
    transport: httpx.AsyncBaseTransport | None = None,
    work_dir: Path | None = None,
    max_cooldown_cycles: int = 2,
    client: object | None = None,
) -> AITranslator:
    cfg = AIProviderConfig(
        provider=provider,  # type: ignore[arg-type]
        model_id=model_id,
        api_key=SecretStr("test-key"),
        use_batch_api=use_batch_api,
        max_retries=0,
    )
    return AITranslator(
        cfg,
        source_lang=source_lang,  # type: ignore[arg-type]
        transport=transport,
        work_dir=work_dir,
        batch_poll_interval_s=0.0,
        max_cooldown_cycles=max_cooldown_cycles,
        client=client,  # type: ignore[arg-type]
    )


def test_r3_p1_batch_api_postprocess_resume_safety_and_url_guards(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # #15: _execute_native_batch_api must restore prep.state, catch textual refusal,
    # and pass current_file (str | None) instead of int 0 to on_subbatch_done.
    batch_posts = 0

    def gemini_postprocess_handler(req: httpx.Request) -> httpx.Response:
        nonlocal batch_posts
        if req.method == "POST" and req.url.path.endswith(":batchGenerateContent"):
            batch_posts += 1
            return httpx.Response(200, json={"name": "batches/g-r3-post"})
        if req.method == "GET" and req.url.path.endswith("/batches/g-r3-post"):
            payload_text = json.dumps(
                {
                    "translations": [
                        {"id": 0, "text": "Halo pahlawan!"},
                        {
                            "id": 1,
                            "text": "I'm sorry, but I cannot fulfill this request.",
                        },
                    ]
                }
            )
            return httpx.Response(
                200,
                json={
                    "name": "batches/g-r3-post",
                    "metadata": {"state": "JOB_STATE_SUCCEEDED"},
                    "response": {
                        "inlinedResponses": {
                            "inlinedResponses": [
                                {
                                    "metadata": {"key": "batch-0"},
                                    "response": {
                                        "candidates": [
                                            {"content": {"parts": [{"text": payload_text}]}}
                                        ]
                                    },
                                }
                            ]
                        }
                    },
                },
            )
        return httpx.Response(404)

    translator = _make_translator(
        use_batch_api=True,
        transport=httpx.MockTransport(gemini_postprocess_handler),
        work_dir=tmp_path / "batch_post",
    )
    items = [
        TranslationItem(
            unit_id="u0",
            bucket="DIALOGUE",
            source_text="\nHello hero!",
            file_name="Map001.json",
        ),
        TranslationItem(
            unit_id="u1",
            bucket="DIALOGUE",
            source_text="Tell me a dark secret.",
            file_name="Map001.json",
        ),
    ]
    callback_args: list[tuple[int, object]] = []

    def _cb(count: int, current_file: object) -> None:
        callback_args.append((count, current_file))

    out = asyncio.run(translator.translate_batch(items, on_subbatch_done=_cb))
    by_id = {r.unit_id: r for r in out.results}
    assert by_id["u0"].translated_text.startswith("\n")
    assert by_id["u0"].quarantined is False
    assert by_id["u1"].quarantined is True
    assert any(seg.unit_id == "u1" for seg in out.refused_segments)
    assert callback_args and isinstance(callback_args[0][1], str)
    assert callback_args[0][1] == "Map001.json"

    # #16: Terminal failed state & mismatched items_hash/model_id must NOT reuse dead batch id.
    g_items = [BatchJobItem(custom_id="b0", system_prompt="sys", user_prompt="usr")]
    g_cfg = AIProviderConfig(provider="gemini", model_id="gemini-2.5-flash", api_key=SecretStr("k"))

    def make_submit_handler(submit_counter: list[int]):
        def handler(req: httpx.Request) -> httpx.Response:
            if req.method == "POST" and req.url.path.endswith(":batchGenerateContent"):
                submit_counter[0] += 1
                return httpx.Response(200, json={"name": f"batches/new-{submit_counter[0]}"})
            if req.method == "GET" and "/batches/new-" in req.url.path:
                return httpx.Response(
                    200,
                    json={
                        "name": "batches/new-1",
                        "metadata": {"state": "JOB_STATE_SUCCEEDED"},
                        "response": {
                            "inlinedResponses": {
                                "inlinedResponses": [
                                    {
                                        "metadata": {"key": "b0"},
                                        "response": {
                                            "candidates": [{"content": {"parts": [{"text": "ok"}]}}]
                                        },
                                    }
                                ]
                            }
                        },
                    },
                )
            return httpx.Response(404)

        return handler

    failed_dir = tmp_path / "resume_failed"
    failed_dir.mkdir()
    (failed_dir / "batch_api_state.json").write_text(
        json.dumps(
            {
                "provider": "gemini",
                "batch_job_id": "batches/dead-1",
                "status": "JOB_STATE_FAILED",
            }
        ),
        encoding="utf-8",
    )
    submits_failed = [0]
    runner_failed = NativeBatchRunner(
        g_cfg,
        transport=httpx.MockTransport(make_submit_handler(submits_failed)),
        work_dir=failed_dir,
        poll_interval_s=0.0,
    )
    assert asyncio.run(runner_failed.run_batch_job(g_items)) == {"b0": "ok"}
    assert submits_failed[0] == 1

    mismatch_dir = tmp_path / "resume_mismatch"
    mismatch_dir.mkdir()
    (mismatch_dir / "batch_api_state.json").write_text(
        json.dumps(
            {
                "provider": "gemini",
                "batch_job_id": "batches/stale-1",
                "status": "submitted",
                "items_hash": "0" * 64,
                "model_id": "gemini-other",
            }
        ),
        encoding="utf-8",
    )
    submits_mismatch = [0]
    runner_mismatch = NativeBatchRunner(
        g_cfg,
        transport=httpx.MockTransport(make_submit_handler(submits_mismatch)),
        work_dir=mismatch_dir,
        poll_interval_s=0.0,
    )
    assert asyncio.run(runner_mismatch.run_batch_job(g_items)) == {"b0": "ok"}
    assert submits_mismatch[0] == 1

    # #17: HTTPS enforcement, strict URL ID regex validation, and error logging.
    assert supports_native_batch_api("openai_compat", "http://api.openai.com/v1") is False
    assert supports_native_batch_api("openai_compat", "https://api.openai.com/v1") is True

    def bad_gemini_name_handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST":
            return httpx.Response(200, json={"name": "batches/../evil"})
        return httpx.Response(404)

    bad_g_runner = NativeBatchRunner(
        g_cfg,
        transport=httpx.MockTransport(bad_gemini_name_handler),
        poll_interval_s=0.0,
    )
    with pytest.raises(ValueError, match="batch"):
        asyncio.run(bad_g_runner.run_batch_job(g_items))

    o_cfg = AIProviderConfig(
        provider="openai_compat", model_id="gpt-4o-mini", api_key=SecretStr("k")
    )

    def bad_oai_file_handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST" and req.url.path.endswith("/v1/files"):
            return httpx.Response(200, json={"id": "file-in-1"})
        if req.method == "POST" and req.url.path.endswith("/v1/batches"):
            return httpx.Response(200, json={"id": "batch_ok1", "status": "in_progress"})
        if req.method == "GET" and req.url.path.endswith("/v1/batches/batch_ok1"):
            return httpx.Response(
                200,
                json={
                    "id": "batch_ok1",
                    "status": "completed",
                    "output_file_id": "file-bad/../x",
                    "error_file_id": "file-err-99",
                },
            )
        return httpx.Response(404)

    bad_o_runner = NativeBatchRunner(
        o_cfg,
        transport=httpx.MockTransport(bad_oai_file_handler),
        poll_interval_s=0.0,
    )
    with caplog.at_level(logging.WARNING), pytest.raises(ValueError, match="file"):
        asyncio.run(bad_o_runner.run_batch_job(g_items))
    assert any("file-err-99" in rec.message for rec in caplog.records)

    caplog.clear()
    with caplog.at_level(logging.WARNING):
        g_extracted = NativeBatchRunner._extract_gemini_results(
            {
                "response": {
                    "inlinedResponses": {
                        "inlinedResponses": [
                            {
                                "metadata": {"key": "b-err"},
                                "error": {"code": 400, "message": "bad item"},
                            }
                        ]
                    }
                }
            }
        )
    assert g_extracted == {}
    assert any("b-err" in rec.message for rec in caplog.records)


def test_r3_p1_cloud_read_timeout_bisects_before_circuit_breaker() -> None:
    calls: list[int] = []
    waits: list[float] = []

    class _TimeoutOnBatchClient:
        max_retries = 2
        telemetry = None
        _sleep_fn = staticmethod(asyncio.sleep)
        circuit_breaker = SimpleNamespace(
            state="closed",
            cooldown_seconds=5.0,
            ensure_closed=lambda: None,
        )

        def remaining_cooldown_seconds(self) -> float:
            return 0.0

        def is_any_half_open(self) -> bool:
            return False

        async def complete(self, *, user_prompt: str, **_: object) -> AIChatResult:
            count = user_prompt.count('"id":')
            calls.append(count)
            if count > 1:
                raise TranslationBackendError(
                    "ReadTimeout after 60s",
                    status_code=None,
                    retryable=True,
                    is_timeout=True,
                )
            return AIChatResult(
                text=json.dumps({"translations": [{"id": 0, "text": "Halo."}]}),
                input_tokens=10,
                output_tokens=10,
            )

        async def aclose(self) -> None:
            return None

    translator = _make_translator(
        provider="deepseek",
        model_id="deepseek-chat",
        max_cooldown_cycles=2,
        client=_TimeoutOnBatchClient(),
    )
    items = [
        TranslationItem(unit_id="t0", bucket="DIALOGUE", source_text="Hello there."),
        TranslationItem(unit_id="t1", bucket="DIALOGUE", source_text="Good morning."),
    ]

    async def _no_wait(wait_sec: float, **_: object) -> None:
        waits.append(wait_sec)

    with patch.object(translator, "_wait_cooldown_cancellable", side_effect=_no_wait):
        out = asyncio.run(translator.translate_batch(items))

    assert len(waits) == 0
    assert calls[0] == 2
    assert calls.count(2) == 1
    assert all(not r.quarantined for r in out.results)


def test_r3_p1_layout_preserves_newlines_and_no_escape_only_kinsoku_line() -> None:
    measurer = TextWidthMeasurer(
        _dummy_parsed([]).profile,
        config=LayoutConfig(font_size=28),
        force_fallback=True,
    )

    # #19: Existing newlines must NEVER remain hidden inside wrapped lines.
    lines, _ = _hard_wrap_text(
        "Hi\nThis is a long sentence that should definitely wrap cleanly across lines.",
        max_width=260.0,
        measurer=measurer,
        initial_font_size=28,
    )
    assert all("\n" not in ln for ln in lines)
    assert lines[0] == "Hi"

    # #40: Kinsoku carry-back must NOT emit an escape-only blank line like "\C[2]".
    pieces = _split_plain_oversized_word(
        r"\C[2]あ。あいうえおかきくけこ",
        max_width=40.0,
        measurer=measurer,
        font_size=28,
    )
    assert pieces
    assert r"\C[2]" not in pieces


def test_r3_p1_qa_split_match_jp_hapax_dup_severity_pronoun_mix_and_postedit_register() -> None:
    # #20: Nakaguro (・, U+30FB) and U+30A0 are katakana separators, not katakana word chars.
    assert split_match_jp("アリス・ボブが来た", ["アリス", "ボブ"]) == ["アリス", "ボブ"]

    # #21 & #41: Duplicate pairs still increment corpus_counts; hapax severity is "warning".
    units = [
        TextUnit(
            unit_id="h1",
            file_name="Map001.json",
            bucket="DIALOGUE",
            source_text="Go home now",
            location="l1",
        ),
        TextUnit(
            unit_id="h2",
            file_name="Map001.json",
            bucket="DIALOGUE",
            source_text="Go home now",
            location="l2",
        ),
        TextUnit(
            unit_id="h3",
            file_name="Map001.json",
            bucket="DIALOGUE",
            source_text="Go home now",
            location="l3",
        ),
        TextUnit(
            unit_id="h4",
            file_name="Map001.json",
            bucket="DIALOGUE",
            source_text="Go away now",
            location="l4",
        ),
    ]
    translations = {
        "h1": "Pergi ke veloria sekarang",
        "h2": "Pergi ke veloria sekarang",
        "h3": "Pergi ke veloria sekarang",
        "h4": "Pergi ke velorio sekarang",
    }
    hapax_issues = audit_hapax_legomena(units, translations)
    flagged_ids = {i.unit_id for i in hapax_issues if i.code == "qa_hapax_typo_warning"}
    assert "h4" in flagged_ids
    assert {"h1", "h2", "h3"}.isdisjoint(flagged_ids)
    for issue in hapax_issues:
        if issue.code == "qa_hapax_typo_warning":
            assert issue.severity == "warning"

    # #38: Hard-tier pronoun collisions (saya+kamu/-mu stays allowed per
    # tests/test_qa_builder_cli.py::test_qa_pronoun_mix_hard_collisions_vs_quotes_and_saya_kamu).
    assert _detect_pronoun_mix("Saya pikir aku salah.") is not None
    assert _detect_pronoun_mix("Lu harus dengar kata Anda.") is not None

    # #39: PostEditor.resolve_register honors JP honorific suffixes & style_profile.formal_speakers.
    editor = PostEditor()
    assert editor.resolve_register("アリス様") == "formal"
    assert (
        editor.resolve_register(
            "Aria",
            style_profile=GameStyleProfile(genre_and_tone="", formal_speakers=("Aria",)),
        )
        == "formal"
    )


def test_r3_p2_system_prompt_all_4_budgets_profiler_wave6_schema_and_lru_tm() -> None:
    # #34: All 4 combinations within 3700..4200 and len(ja) <= len(en).
    lengths: dict[tuple[str, str], int] = {}
    for lang in ("en", "ja"):
        tr = _make_translator(source_lang=lang)
        sample_src = "Hello!" if lang == "en" else "こんにちは！"
        item = TranslationItem(unit_id="s0", bucket="DIALOGUE", source_text=sample_src)
        st = normalize_for_translation(sample_src, bucket=item.bucket)
        prep = _PreparedItem(index=0, item=item, state=st)
        pl = shield_text(prep.state.normalized_body, mode="ai", source_lang=lang)
        for fmt in ("json_schema", "jsonl"):
            sys_p, _ = tr._build_prompts([prep], [pl], fmt=fmt, prev_context=(), next_context=())
            lengths[(lang, fmt)] = len(sys_p)
            assert 3700 <= len(sys_p) <= 4200, f"{lang}/{fmt} length={len(sys_p)}"
    assert lengths[("ja", "json_schema")] <= lengths[("en", "json_schema")]
    assert lengths[("ja", "jsonl")] <= lengths[("en", "jsonl")]

    # #35: Profiler schema & prompt & parser support Wave 6 fields.
    root_props = _PROFILER_SCHEMA["properties"]
    pe_props = root_props["pronoun_entries"]["items"]["properties"]
    assert "voice_archetype" in pe_props
    assert "formal_speakers" in root_props
    assert "sfx_mode" in root_props
    assert "slang_allowlist" in root_props

    parsed_empty = _dummy_parsed([])
    raw_prof = json.dumps(
        {
            "genre_and_tone": "Modern RPG",
            "default_casualness_tier": "tier_2_santai_natural",
            "genre_guard": "",
            "pronoun_entries": [
                {
                    "speaker_id": "Rina",
                    "self_pronoun": "aku",
                    "other_pronoun": "kamu",
                    "tone": "ceria",
                    "casualness_tier": "tier_2_santai_natural",
                    "voice_archetype": "casual_buddy",
                    "emotional_style_shifts": "",
                    "addressee_overrides": [],
                }
            ],
            "glossary_entries": [],
            "formal_speakers": ["King"],
            "sfx_mode": "keep",
            "slang_allowlist": ["gaskeun", "santuy"],
        }
    )
    prof = _parse_profiler_response(raw_prof, parsed_empty)
    assert prof.slang_allowlist == ("gaskeun", "santuy")
    assert prof.sfx_mode == "keep"
    assert prof.formal_speakers == ("King",)
    assert prof.pronoun_matrix["Rina"].voice_archetype == "casual_buddy"

    # #36: Empty speaker ignored in Phase A & collect_speaker_roster; prompt caps sample size.
    long_units = [
        TextUnit(
            unit_id=f"u{i}",
            file_name=f"Map{i % 3 + 1:03d}.json",
            bucket="DIALOGUE",
            speaker="" if i < 20 else f"NPC_{i % 4}",
            source_text=("A" * 500) + f"_{i}",
            location=f"loc_{i}",
        )
        for i in range(128)
    ]
    parsed_long = _dummy_parsed(long_units)
    roster = collect_speaker_roster(parsed_long)
    assert "" not in roster
    sample = build_profiler_sample(parsed_long, max_samples=128)
    sys_prof, usr_prof = _build_profiler_prompts(
        parsed_long, sample, roster, include_schema_shape=True
    )
    for key in ("voice_archetype", "formal_speakers", "sfx_mode", "slang_allowlist"):
        assert key in sys_prof
    usr_obj = json.loads(usr_prof)
    sample_texts = [entry["text"] for entry in usr_obj["dialogue_sample"]]
    assert all(len(t) <= 320 for t in sample_texts)
    assert sum(len(t) for t in sample_texts) <= 24_000

    # #37: _intra_job_tm is LRU-bounded to <= 1500 entries.
    tr_tm = _make_translator()
    for idx in range(2000):
        tr_tm._record_intra_job_tm(f"Source sentence number {idx:04d}", f"Target {idx:04d}")
    assert len(tr_tm._intra_job_tm) <= 1500
    assert "Source sentence number 0000" not in tr_tm._intra_job_tm
    assert "Source sentence number 1999" in tr_tm._intra_job_tm
