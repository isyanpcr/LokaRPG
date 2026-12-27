"""Batch R7 TDD regression tests covering P0, 6 P1, and P2/P3 audit findings."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import polib
import pytest
from pydantic import SecretStr

from lokarpg.core.builder import import_gettext_po
from lokarpg.core.cache import TranslationCache
from lokarpg.core.models import (
    DatabaseTerms,
    FontInfo,
    GameStyleProfile,
    JobSnapshot,
    LogicScanReport,
    ParsedProject,
    PluginFlags,
    ProjectProfile,
    PronounRule,
    TextUnit,
    TranslatedItemResult,
    TranslationItem,
    UnitProgressRecord,
)
from lokarpg.core.shield import extract_executable_syntax_tokens, shield_text
from lokarpg.core.validator import validate_translation
from lokarpg.engines.rm_json.logic_scanner import _scan_synthesis_ingredients
from lokarpg.engines.rm_json.parser import inject_project
from lokarpg.engines.rm_json.plugins_parser import extract_mz_357_units, patch_mz_357_args
from lokarpg.mcp_server import _validate_project_dir, mcp_check_qa_unit, mcp_list_units
from lokarpg.translators.ai_client import (
    AIChatResult,
    AIProviderConfig,
    is_openai_reasoning_model,
)
from lokarpg.translators.ai_translator import (
    AITranslator,
    _neutralize_untrusted_text,
    _PreparedItem,
    _SceneBatch,
    normalize_for_translation,
)
from lokarpg.translators.batch_api import (
    BatchJobItem,
    NativeBatchRunner,
    _normalize_openai_batch_base_url,
    supports_native_batch_api,
)
from lokarpg.web.job_manager import (
    JobConflictError,
    JobManager,
    _ManagedJob,
    _WorkspaceEntry,
)


def _make_minimal_profile(tmp_path: Path, engine: str = "mv") -> ProjectProfile:
    data_dir = tmp_path / "www" / "data" if engine == "mv" else tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    return ProjectProfile(
        project_root=tmp_path,
        app_root=data_dir.parent,
        data_dir=data_dir,
        engine=engine,  # type: ignore[arg-type]
        game_title="R7Test",
        plugins=PluginFlags(),
        font=FontInfo(),
        database=DatabaseTerms(),
    )


def _make_simple_job(
    tmp_path: Path,
    *,
    job_id: str = "job-r7",
    status: str = "paused",
    quarantined_units: int = 0,
    completed_units: int = 0,
    mode: str = "free",
    provider: str = "gemini",
) -> tuple[JobManager, _ManagedJob, TranslationCache]:
    profile = _make_minimal_profile(tmp_path)
    work_dir = tmp_path / ".lokarpg"
    work_dir.mkdir(parents=True, exist_ok=True)
    db_path = work_dir / "cache.sqlite"
    unit = TextUnit(
        unit_id="Map001:ev1:p0:cmd0:101:p0",
        file_name="Map001.json",
        bucket="DIALOGUE",
        speaker="Hero",
        source_text="Hello hero!",
        location="Map001:ev1:p0.list[0]",
    )
    parsed = ParsedProject(profile=profile, units=(unit,), logic_scan=LogicScanReport())
    item = TranslationItem(
        unit_id=unit.unit_id,
        file_name=unit.file_name,
        bucket=unit.bucket,
        speaker=unit.speaker,
        source_text=unit.source_text,
        location=unit.location,
    )
    cache = TranslationCache(db_path)
    ws = _WorkspaceEntry(
        scan_id="scan-r7",
        project_root=tmp_path,
        work_dir=work_dir,
        db_path=db_path,
        style_profile_path=work_dir / "style_profile.yaml",
        profile=profile,
        parsed=parsed,
        items=(item,),
        summary=SimpleNamespace(detected_source_lang="en", source_lang_counts={"en": 1}),  # type: ignore[arg-type]
    )
    snap = JobSnapshot(
        job_id=job_id,
        scan_id=ws.scan_id,
        mode=mode,  # type: ignore[arg-type]
        provider=provider,  # type: ignore[arg-type]
        model_id="clients5+gtx" if mode == "free" else "gemini-3.5-flash-lite",
        status=status,  # type: ignore[arg-type]
        total_units=1,
        completed_units=completed_units,
        quarantined_units=quarantined_units,
    )
    jm = JobManager()
    job = _ManagedJob(
        snapshot=snap,
        workspace=ws,
        mode=mode,  # type: ignore[arg-type]
        free_engine="google_free",
        provider=provider,  # type: ignore[arg-type]
        model_id=snap.model_id,
        base_url=None,
        billing_tier="free",
        register=None,
        temperature=0.2,
        extra_params={},
        source_lang="en",
        resolved_source_lang="en",
        style_profile=None,
        artifact_dir=work_dir,
        pause_event=asyncio.Event() if _has_running_loop() else SimpleNamespace(set=lambda: None),  # type: ignore[arg-type]
        cancel_event=asyncio.Event()
        if _has_running_loop()
        else SimpleNamespace(is_set=lambda: False),  # type: ignore[arg-type]
        cancel_flag=threading.Event(),
    )
    jm._jobs[job_id] = job
    return jm, job, cache


def _has_running_loop() -> bool:
    try:
        asyncio.get_running_loop()
        return True
    except RuntimeError:
        return False


# ── [P0] shield.py U+00A5 yen sign PatternError ──────────────────────────────


@pytest.mark.parametrize("sample", ["¥500", "Hello ¥ world", "¥eval[1]", "¥evalText<1+1>"])
def test_r7_p0_shield_yen_sign_no_pattern_error(sample: str) -> None:
    toks = extract_executable_syntax_tokens(sample)
    if "eval" in sample.lower():
        assert toks, f"Expected exec token for {sample!r}"
    else:
        assert toks == []
    res = validate_translation(sample, sample, bucket="DIALOGUE", source_lang="ja")
    assert res.valid is True


# ── [P1-1] shield.py differential eval gate bypasses ─────────────────────────


@pytest.mark.parametrize(
    ("src", "dst"),
    [
        (r"\eval[/*]*/1]", r"\eval[/*]*/evil()]"),
        ("\\eval[//]\n1]", "\\eval[//]\nevil()]"),
        (r"\eval[/]/.test(a)]", r"\eval[/]/.test(evil())]"),
        ("<eval>a<eval>b</eval>c</eval>", "<eval>a<eval>b</eval>evil()</eval>"),
        ("${/*}*/1}", "${/*}*/evil()}"),
        ("<eval><!-- </eval> -->1</eval>", "<eval><!-- </eval> -->evil()</eval>"),
    ],
)
def test_r7_p1_1_shield_differential_eval_bypasses_blocked(src: str, dst: str) -> None:
    res = validate_translation(src, dst, bucket="DIALOGUE", source_lang="en")
    assert res.valid is False, f"Bypass allowed: {src!r} -> {dst!r}"


# ── [P2/P3 #11] shield.py linear scan & evasion normalization ────────────────


def test_r7_11_shield_angle_delim_linear_120kb() -> None:
    samples = [
        r"\evalText<<" + " >> " * 10 + "a" * 120_000,
        r"\evalText<<" + " >>> " * 10 + "a" * 120_000,
        r"\evalText<" + " > " * 10 + "a" * 120_000,
    ]
    for s in samples:
        # Warm once then measure median of 5 runs to avoid 2-vCPU CI jitter.
        extract_executable_syntax_tokens(s)
        times_ms = []
        for _ in range(5):
            t0 = time.perf_counter()
            extract_executable_syntax_tokens(s)
            times_ms.append((time.perf_counter() - t0) * 1000.0)
        times_ms.sort()
        assert times_ms[2] < 250.0, (
            f"Expected <250ms median for 120KB angle scan, got {times_ms[2]:.2f}ms"
        )


@pytest.mark.parametrize(
    "payload",
    [
        "\u20a9eval[alert(1)]",
        "\\ev\u200bal[alert(1)]",
        "\\ev\u00adal[alert(1)]",
        r"\eval\[alert(1)]",
    ],
)
def test_r7_11_shield_evasion_chars_detected(payload: str) -> None:
    res = validate_translation("Safe text", f"Safe {payload}", bucket="DIALOGUE", source_lang="en")
    assert res.valid is False, f"Evasion bypassed gate: {payload!r}"


# ── [P1-2 & #8] batch_api.py + ai_client.py ──────────────────────────────────


def test_r7_p1_2_batch_api_content_filter_and_truncation() -> None:
    jsonl = "\n".join(
        [
            json.dumps(
                {
                    "custom_id": "cf_empty",
                    "response": {
                        "status_code": 200,
                        "body": {
                            "choices": [
                                {"finish_reason": "content_filter", "message": {"content": None}}
                            ]
                        },
                    },
                }
            ),
            json.dumps(
                {
                    "custom_id": "cf_partial",
                    "response": {
                        "status_code": 200,
                        "body": {
                            "choices": [
                                {
                                    "finish_reason": "content_filter",
                                    "message": {"content": "partial leaked"},
                                }
                            ]
                        },
                    },
                }
            ),
            json.dumps(
                {
                    "custom_id": "trunc",
                    "response": {
                        "status_code": 200,
                        "body": {
                            "choices": [{"finish_reason": "length", "message": {"content": "cut"}}]
                        },
                    },
                }
            ),
            json.dumps(
                {
                    "custom_id": None,
                    "response": {
                        "status_code": 200,
                        "body": {"choices": [{"message": {"content": "null cid"}}]},
                    },
                }
            ),
        ]
    )
    out, refusals, _usage = NativeBatchRunner._extract_openai_results_detailed(jsonl)
    assert out == {}
    assert refusals["cf_empty"][0] == "openai_content_filter"
    assert refusals["cf_partial"][0] == "openai_content_filter"
    assert "trunc" not in out
    assert "None" not in out

    gem_data = {
        "response": {
            "inlinedResponses": {
                "inlinedResponses": [
                    {
                        "metadata": {"key": "k_trunc"},
                        "response": {
                            "candidates": [
                                {
                                    "finishReason": "MAX_TOKENS",
                                    "content": {"parts": [{"text": "partial"}]},
                                }
                            ]
                        },
                    },
                    {
                        "metadata": {"key": None},
                        "response": {
                            "candidates": [
                                {
                                    "finishReason": "STOP",
                                    "content": {"parts": [{"text": "oops"}]},
                                }
                            ]
                        },
                    },
                ]
            }
        }
    }
    gem_out, gem_ref, gem_trunc, _gem_usage = NativeBatchRunner._extract_gemini_results_full(
        gem_data
    )
    assert "k_trunc" not in gem_out
    assert gem_trunc["k_trunc"][0] == "gemini_max_tokens"
    assert "None" not in gem_out
    assert "None" not in gem_ref


def test_r7_8_openai_reasoning_and_batch_base_url() -> None:
    assert is_openai_reasoning_model("a/b/o3-mini") is True
    assert is_openai_reasoning_model("openai/gpt-5-mini") is True

    assert supports_native_batch_api("openai_compat", "https://api.openai.com/v1") is True
    assert supports_native_batch_api("openai_compat", "https://api.openai.com/v1?foo=bar") is False
    assert supports_native_batch_api("openai_compat", "https://api.openai.com/v1#frag") is False
    assert (
        supports_native_batch_api("openai_compat", "https://api.openai.com/v1/chat/completions")
        is False
    )
    with pytest.raises(ValueError, match="Unsupported OpenAI batch base URL path"):
        _normalize_openai_batch_base_url("https://api.openai.com/v2")
    with pytest.raises(ValueError):
        _normalize_openai_batch_base_url("https://api.openai.com/v1?foo=bar")
    with pytest.raises(ValueError):
        _normalize_openai_batch_base_url("https://api.openai.com/v1#frag")
    with pytest.raises(ValueError):
        _normalize_openai_batch_base_url("https://api.openai.com/v1/chat/completions")


@pytest.mark.anyio
async def test_r7_8_openai_batch_thinking_suppression_and_invalid_output_file(
    tmp_path: Path,
) -> None:
    uploaded_bodies: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/files") and request.method == "POST":
            raw = request.content.decode("utf-8", errors="ignore")
            for ln in raw.splitlines():
                if '"custom_id"' in ln:
                    uploaded_bodies.append(json.loads(ln)["body"])
            return httpx.Response(200, json={"id": "file-in123"})
        if request.url.path.endswith("/batches") and request.method == "POST":
            return httpx.Response(200, json={"id": "batch_badout"})
        if request.url.path.endswith("/batches/batch_badout"):
            return httpx.Response(
                200,
                json={"id": "batch_badout", "status": "completed", "output_file_id": "../secret"},
            )
        return httpx.Response(404)

    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-6-luna",
        api_key=SecretStr("k"),
        temperature=0.2,
        use_batch_api=True,
    )
    runner = NativeBatchRunner(
        cfg,
        transport=httpx.MockTransport(handler),
        work_dir=tmp_path,
        poll_interval_s=0.0,
    )
    with pytest.raises(ValueError):
        await runner.run_batch_job(
            [BatchJobItem(custom_id="b0", system_prompt="s", user_prompt="u")]
        )
    assert uploaded_bodies
    assert uploaded_bodies[0].get("reasoning_effort") == "none"
    assert "temperature" not in uploaded_bodies[0]

    saved = json.loads((tmp_path / "batch_api_state.json").read_text(encoding="utf-8"))
    assert saved["status"] != "submitted"


@pytest.mark.anyio
async def test_r7_8_gemini_batch_validates_model_and_lro_error(tmp_path: Path) -> None:
    bad_cfg = AIProviderConfig(
        provider="gemini",
        model_id="gemini-2.5-flash?alt=json#",
        api_key=SecretStr("k"),
        use_batch_api=True,
    )
    bad_runner = NativeBatchRunner(
        bad_cfg,
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={})),
        work_dir=tmp_path / "bad",
        poll_interval_s=0.0,
    )
    with pytest.raises(ValueError):
        await bad_runner.run_batch_job(
            [BatchJobItem(custom_id="b0", system_prompt="s", user_prompt="u")]
        )

    for case_name, poll_json in [
        ("empty_error_dict", {"name": "batches/e1", "done": True, "error": {}}),
        (
            "succeeded_with_error",
            {
                "name": "batches/e2",
                "metadata": {"state": "BATCH_STATE_SUCCEEDED"},
                "error": {"code": 13, "message": "internal"},
            },
        ),
    ]:

        def _handler(request: httpx.Request, _pj: dict[str, object] = poll_json) -> httpx.Response:
            if request.method == "POST":
                return httpx.Response(200, json={"name": _pj["name"]})
            return httpx.Response(200, json=_pj)

        cfg = AIProviderConfig(
            provider="gemini",
            model_id="gemini-2.5-flash",
            api_key=SecretStr("k"),
            use_batch_api=True,
        )
        runner = NativeBatchRunner(
            cfg,
            transport=httpx.MockTransport(_handler),
            work_dir=tmp_path / case_name,
            poll_interval_s=0.0,
        )
        with pytest.raises(RuntimeError):
            await runner.run_batch_job(
                [BatchJobItem(custom_id="b0", system_prompt="s", user_prompt="u")]
            )


# ── [P1-3, P1-4, #9] ai_translator.py ────────────────────────────────────────


@pytest.mark.anyio
async def test_r7_p1_3_subbatch_repair_dangling_battle_log_quarantined() -> None:
    cfg = AIProviderConfig(
        provider="gemini", model_id="gemini-3.5-flash-lite", api_key=SecretStr("k")
    )
    tr = AITranslator(
        cfg, source_lang="ja", transport=httpx.MockTransport(lambda _r: httpx.Response(500))
    )
    item = TranslationItem(
        unit_id="bl:1",
        file_name="System.json",
        bucket="BATTLE_LOG",
        source_text="を攻撃した！",
        speaker="NARRATOR",
    )
    st = normalize_for_translation(item.source_text, bucket=item.bucket, source_lang="ja")
    prep = _PreparedItem(index=0, item=item, state=st)
    fb = TranslatedItemResult(
        unit_id="bl:1",
        source_text=item.source_text,
        translated_text=" menyerang!",
        origin="ai_cerdas",
        qa_flags=(),
        quarantined=False,
    )

    async def _fake_chat(*_a: object, **_kw: object) -> AIChatResult:
        return AIChatResult(
            text=json.dumps({"translations": [{"id": 0, "text": " Slime memberikan!"}]})
        )

    results: dict[str, TranslatedItemResult] = {}
    stats: dict[str, int] = {}
    with patch.object(tr._client, "complete", side_effect=_fake_chat):
        await tr._execute_subbatch(
            [prep],
            fmt="json_schema",
            prev_context=(),
            next_context=(),
            writer=None,
            results_by_unit=results,
            refused_by_unit={},
            stats=stats,
            qa_fallbacks={"bl:1": fb},
            collective_repair_mode=True,
        )
    assert results["bl:1"].quarantined is True
    assert "qa_midword_truncation" in results["bl:1"].qa_flags


@pytest.mark.anyio
async def test_r7_p1_4_collective_repair_no_fallback_runs_qa_and_script_leak() -> None:
    cfg = AIProviderConfig(
        provider="gemini", model_id="gemini-3.5-flash-lite", api_key=SecretStr("k")
    )
    tr = AITranslator(
        cfg, source_lang="en", transport=httpx.MockTransport(lambda _r: httpx.Response(500))
    )
    item = TranslationItem(
        unit_id="cr:1",
        file_name="Map001.json",
        bucket="DIALOGUE",
        source_text="Hello hero!",
        speaker="Hero",
    )
    st = normalize_for_translation(item.source_text, bucket=item.bucket, source_lang="en")
    prep = _PreparedItem(index=0, item=item, state=st)

    async def _fake_chat(*_a: object, **_kw: object) -> AIChatResult:
        return AIChatResult(
            text=json.dumps({"translations": [{"id": 0, "text": "Привет pahlawan!"}]})
        )

    results: dict[str, TranslatedItemResult] = {}
    stats: dict[str, int] = {}
    with patch.object(tr._client, "complete", side_effect=_fake_chat):
        await tr._execute_subbatch(
            [prep],
            fmt="json_schema",
            prev_context=(),
            next_context=(),
            writer=None,
            results_by_unit=results,
            refused_by_unit={},
            stats=stats,
            qa_fallbacks={},
            collective_repair_mode=True,
        )
    assert results["cr:1"].quarantined is True
    assert "qa_script_leak" in results["cr:1"].qa_flags


@pytest.mark.anyio
async def test_r7_9_native_batch_blocks_qa_role_and_forwards_usage(tmp_path: Path) -> None:
    captured_req: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            captured_req.update(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"name": "batches/r7-1"})
        return httpx.Response(
            200,
            json={
                "name": "batches/r7-1",
                "metadata": {"state": "BATCH_STATE_SUCCEEDED"},
                "response": {
                    "inlinedResponses": {
                        "inlinedResponses": [
                            {
                                "metadata": {"key": "batch-0"},
                                "response": {
                                    "usageMetadata": {
                                        "promptTokenCount": 77,
                                        "candidatesTokenCount": 23,
                                    },
                                    "candidates": [
                                        {
                                            "finishReason": "STOP",
                                            "content": {
                                                "parts": [
                                                    {
                                                        "text": json.dumps(
                                                            {
                                                                "translations": [
                                                                    {"id": 0, "text": "Penjaga"}
                                                                ]
                                                            }
                                                        )
                                                    }
                                                ]
                                            },
                                        }
                                    ],
                                },
                            }
                        ]
                    }
                },
            },
        )

    cfg = AIProviderConfig(
        provider="gemini",
        model_id="gemini-3.5-flash-lite",
        api_key=SecretStr("k"),
        use_batch_api=True,
    )
    tr = AITranslator(
        cfg,
        source_lang="en",
        transport=httpx.MockTransport(handler),
        work_dir=tmp_path,
        batch_poll_interval_s=0.0,
    )
    item = TranslationItem(
        unit_id="m1:0:speaker",
        file_name="Map001.json",
        bucket="UI_MENU",
        source_text="Guard 5",
        speaker="NARRATOR",
    )
    st = normalize_for_translation(item.source_text, bucket=item.bucket, source_lang="en")
    prep = _PreparedItem(index=0, item=item, state=st)
    results: dict[str, TranslatedItemResult] = {}
    stats: dict[str, int] = {}
    done_counts: list[int] = []
    await tr._execute_native_batch_api(
        [_SceneBatch(indices=(0,), prev_context=(), next_context=())],
        prepared_by_index={0: prep},
        fmt="json_schema",
        writer=None,
        results_by_unit=results,
        stats=stats,
        on_subbatch_done=lambda n, _f: done_counts.append(n),
    )
    assert "qa_lost_number" in results["m1:0:speaker"].qa_flags
    assert "guard 5" not in tr.speaker_role_cache
    assert tr.telemetry.input_tokens == 77
    assert tr.telemetry.output_tokens == 23
    assert done_counts == [1]


def test_r7_9_register_resolution_and_spotlighting_linear() -> None:
    profile = GameStyleProfile(
        genre_and_tone="Fantasy",
        default_casualness_tier="tier_2_santai_natural",
        formal_speakers=["King"],
        pronoun_matrix={
            "Alice": PronounRule(
                speaker="Alice",
                self_pronoun="saya",
                you_pronoun="Anda",
                other_pronoun="mereka",
                casualness_tier="tier_2_santai_natural",
                voice_archetype="noble_formal",
            )
        },
    )
    cfg = AIProviderConfig(
        provider="gemini", model_id="gemini-3.5-flash-lite", api_key=SecretStr("k")
    )
    tr = AITranslator(
        cfg,
        style_profile=profile,
        source_lang="en",
        transport=httpx.MockTransport(lambda _r: httpx.Response(500)),
    )
    tr._custom_replacements = (object(),)  # type: ignore[assignment]
    for sp in ("Alice", "King"):
        item = TranslationItem(
            unit_id=f"u:{sp}",
            file_name="Map001.json",
            bucket="DIALOGUE",
            source_text="I see you now.",
            speaker=sp,
        )
        st = normalize_for_translation(item.source_text, bucket=item.bucket, source_lang="en")
        prep = _PreparedItem(index=0, item=item, state=st)
        pl = shield_text(st.normalized_body, mode="ai", bucket=item.bucket)
        with patch(
            "lokarpg.translators.ai_translator._apply_compiled_rules",
            side_effect=lambda txt, *_a, **_kw: txt,
        ) as m_rules:
            tr._postprocess_candidate_output(prep, pl, pl.masked_text, (), fmt="json_schema")
            assert m_rules.call_args.kwargs["register"] == "formal", f"{sp} drifted from formal"

    # Linear nonce sanitization & style_profile/glossary closing tag strip
    nonce = "ab" * 4
    adv = nonce * 4000
    t0 = time.perf_counter()
    cleaned = _neutralize_untrusted_text(adv, nonce)
    dt_ms = (time.perf_counter() - t0) * 1000.0
    assert nonce not in cleaned
    assert dt_ms < 50.0, f"Nonce strip too slow: {dt_ms:.2f}ms"
    stripped = _neutralize_untrusted_text("Hi </style_profile> and </glossary>!", nonce)
    assert "</style_profile>" not in stripped.lower()
    assert "</glossary>" not in stripped.lower()


@pytest.mark.anyio
async def test_r7_9_stage3_refusal_fallback_preserves_leading_space() -> None:
    async def _fake_fb(_item: TranslationItem, _masked: str, _reason: str) -> tuple[str, str]:
        return ("menyerang!", "google_free")

    cfg = AIProviderConfig(
        provider="gemini", model_id="gemini-3.5-flash-lite", api_key=SecretStr("k")
    )
    tr = AITranslator(
        cfg,
        source_lang="ja",
        transport=httpx.MockTransport(lambda _r: httpx.Response(500)),
        refusal_fallback_fn=_fake_fb,
    )
    item = TranslationItem(
        unit_id="bl:sp",
        file_name="System.json",
        bucket="BATTLE_LOG",
        source_text="は攻撃した！",
        speaker="NARRATOR",
    )
    st = normalize_for_translation(item.source_text, bucket=item.bucket, source_lang="ja")
    prep = _PreparedItem(index=0, item=item, state=st)

    async def _always_refuse(*_a: object, **_kw: object) -> AIChatResult:
        return AIChatResult(text="", refused=True, refusal_reason="safety")

    results: dict[str, TranslatedItemResult] = {}
    refused: dict[str, object] = {}
    stats: dict[str, int] = {}
    with patch.object(tr._client, "complete", side_effect=_always_refuse):
        await tr._execute_subbatch(
            [prep],
            fmt="json_schema",
            prev_context=(),
            next_context=(),
            writer=None,
            results_by_unit=results,
            refused_by_unit=refused,  # type: ignore[arg-type]
            stats=stats,
        )
    assert results["bl:sp"].translated_text == " menyerang!"


# ── [P1-5, P1-6, #10] job_manager.py ─────────────────────────────────────────


def test_r7_p1_5_retry_quarantined_no_premature_sqlite_mutation(tmp_path: Path) -> None:
    jm, job, cache = _make_simple_job(
        tmp_path, job_id="job-term", status="completed", quarantined_units=1
    )
    try:
        cache.create_job(
            job.snapshot.job_id,
            tmp_path,
            job.mode,
            job.provider,
            job.model_id,
            status="completed",
            total_units=1,
        )
        cache.mark_unit_progress(
            [
                UnitProgressRecord(
                    job_id=job.snapshot.job_id,
                    unit_id=job.workspace.items[0].unit_id,
                    file_name="Map001.json",
                    cache_key="k1",
                    status="quarantined",
                )
            ]
        )
        # No running event loop -> must fail BEFORE mutating SQLite or snapshot!
        with pytest.raises(JobConflictError):
            jm.resume_job("job-term", retry_quarantined=True)
        pmap = cache.get_unit_progress_map("job-term")
        assert pmap[job.workspace.items[0].unit_id].status == "quarantined"
        assert job.snapshot.status == "completed"
        assert job.snapshot.quarantined_units == 1
    finally:
        cache.close()


@pytest.mark.anyio
async def test_r7_p1_6_and_10_update_editor_unit_failure_and_cas(tmp_path: Path) -> None:
    jm, job, cache = _make_simple_job(tmp_path, job_id="job-ed", status="completed")
    try:
        uid = job.workspace.items[0].unit_id
        cache.create_job(
            job.snapshot.job_id,
            tmp_path,
            job.mode,
            job.provider,
            job.model_id,
            status="completed",
            total_units=1,
        )
        cache.mark_unit_progress(
            [
                UnitProgressRecord(
                    job_id=job.snapshot.job_id,
                    unit_id=uid,
                    file_name="Map001.json",
                    cache_key="k0",
                    status="translated",
                )
            ]
        )
        # Prime editor_unit_index so update takes incremental index sync branch.
        await jm.list_editor_units("job-ed", limit=10, offset=0)
        assert job.editor_index_rev >= 0

        # P1-6: failure in upsert_editor_unit_index_row after upsert_translations commits
        with (
            patch.object(
                TranslationCache,
                "upsert_editor_unit_index_row",
                side_effect=RuntimeError("disk full"),
            ),
            pytest.raises(RuntimeError, match="disk full"),
        ):
            await jm.update_editor_unit("job-ed", uid, "Halo dunia")
        assert job.editor_index_rev == -1
        assert job.snapshot.artifacts_dirty is True
        page = await jm.list_editor_units("job-ed", limit=10, offset=0)
        assert page.units[0].translated_text == "Halo dunia"

        # #10 CAS: concurrent bump during update_editor_unit invalidates editor_index_rev
        orig_upsert = TranslationCache.upsert_editor_unit_index_row

        def _bump_then_upsert(self_c: TranslationCache, jid: str, row: dict[str, object]) -> None:
            jm._bump_artifact_rev(job)
            orig_upsert(self_c, jid, row)

        with patch.object(TranslationCache, "upsert_editor_unit_index_row", _bump_then_upsert):
            await jm.update_editor_unit("job-ed", uid, "Halo dunia kedua")
        assert job.editor_index_rev == -1
    finally:
        cache.close()


# ── [#12] logic_scanner.py ReDoS & quantity suffix ───────────────────────────


def test_r7_12_synthesis_qty_suffix_linear_and_accuracy() -> None:
    adv = "<Synthesis Ingredients>\na" + " " * 20_000 + "b\n</Synthesis Ingredients>"
    t0 = time.perf_counter()
    _scan_synthesis_ingredients(adv, {}, {})
    dt_ms = (time.perf_counter() - t0) * 1000.0
    assert dt_ms < 50.0, f"Synthesis qty scan too slow: {dt_ms:.2f}ms"

    names: dict[str, str] = {}
    note = (
        "<Synthesis Ingredients>\n"
        "Quest X 2\n"
        "Tier: 2\n"
        "Potion：3\n"
        "Elixir * 3\n"
        "Herb x 2\n"
        "</Synthesis Ingredients>"
    )
    _scan_synthesis_ingredients(note, {}, names)
    assert "quest x 2" in names
    assert "tier: 2" in names
    assert "potion" in names
    assert "elixir" in names
    assert "herb" in names


# ── [#13] mcp_server.py ancestor reparse, source_lang, bucket ────────────────


def test_r7_13_mcp_validation_checks(tmp_path: Path) -> None:
    # Ancestor symlink/reparse check
    target_dir = tmp_path / "real" / "child"
    target_dir.mkdir(parents=True)
    parent = tmp_path / "link_parent"
    child_via_parent = parent / "child"
    with (
        patch("lokarpg.mcp_server.is_reparse_or_symlink", side_effect=lambda p: p == parent),
        patch.object(Path, "exists", return_value=True),
        patch.object(Path, "is_dir", return_value=True),
        pytest.raises(ValueError, match="Symlink|reparse"),
    ):
        _validate_project_dir(str(child_via_parent))

    # mcp_check_qa_unit normalizes source_lang
    res_ja = mcp_check_qa_unit(
        r"\r[漢字,かんじ] こんにちは",
        "Halo",
        source_lang="JA",
    )
    assert res_ja["valid"] is True
    with pytest.raises(ValueError, match="source_lang"):
        mcp_check_qa_unit("Hello", "Halo", source_lang="invalid")

    # mcp_list_units validates bucket
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "System.json").write_text(
        json.dumps({"gameTitle": "T", "locale": "en_US", "terms": {}}), encoding="utf-8"
    )
    with pytest.raises(ValueError, match="bucket"):
        mcp_list_units(str(tmp_path), bucket="BOGUS")


# ── [#14] parser.py Actors.profile, builder.py PO, plugins_parser.py 357 ─────


def test_r7_14_parser_validates_full_db_display_fields(tmp_path: Path) -> None:
    profile = _make_minimal_profile(tmp_path)
    (profile.data_dir / "System.json").write_text(
        json.dumps({"gameTitle": "R7Test", "locale": "en_US", "terms": {}}),
        encoding="utf-8",
    )
    (profile.data_dir / "Actors.json").write_text(
        json.dumps(
            [
                None,
                {
                    "id": 1,
                    "name": "Harold",
                    "nickname": "Hero",
                    "profile": "Brave knight",
                },
            ]
        ),
        encoding="utf-8",
    )
    u_prof = TextUnit(
        unit_id="Actors:1:profile",
        file_name="Actors.json",
        bucket="UI_MENU",
        source_text="Brave knight",
        speaker="NARRATOR",
        location="Actors[1].profile",
    )
    parsed = ParsedProject(profile=profile, units=(u_prof,), logic_scan=LogicScanReport())
    out_dir = tmp_path / "out"
    inject_project(parsed, {"Actors:1:profile": r"Brave\eval[alert(1)]"}, out_dir)
    out_json = out_dir / "www" / "data" / "Actors.json"
    if out_json.exists():
        actors = json.loads(out_json.read_text(encoding="utf-8"))
        assert actors[1]["profile"] == "Brave knight"


def test_r7_14_builder_po_skip_fuzzy_empty_keeps_later_valid(tmp_path: Path) -> None:
    profile = _make_minimal_profile(tmp_path)
    unit = TextUnit(
        unit_id="Map001:ev1:p0:cmd0:101:p0",
        file_name="Map001.json",
        bucket="DIALOGUE",
        speaker="Hero",
        source_text="Hello!",
        location="Map001:ev1:p0.list[0]",
    )
    parsed = ParsedProject(profile=profile, units=(unit,), logic_scan=LogicScanReport())
    po = polib.POFile()
    po.append(polib.POEntry(msgctxt=unit.unit_id, msgid="Hello!", msgstr="Bad", flags=["fuzzy"]))
    po.append(polib.POEntry(msgctxt=unit.unit_id, msgid="Hello!", msgstr=""))
    po.append(polib.POEntry(msgctxt=unit.unit_id, msgid="Hello!", msgstr="Halo!"))
    po_path = tmp_path / "in.po"
    po.save(str(po_path))
    cache = TranslationCache(tmp_path / "cache.sqlite")
    try:
        imported = import_gettext_po(parsed, po_path, cache, source_lang="en")
        assert imported.get(unit.unit_id) == "Halo!"
    finally:
        cache.close()


def test_r7_14_plugins_parser_no_flat_vs_nested_key_collision() -> None:
    args = {"text.label": "First label", "text": {"label": "Second label"}}
    units: list[TextUnit] = []
    extract_mz_357_units(
        ["Plug", "Cmd", "Desc", args],
        file_name="Map001.json",
        unit_prefix="Map001:ev1:p0:cmd0",
        loc_prefix="ev[1]",
        protected_literals=frozenset(),
        out=units,
    )
    assert len(units) == 2
    assert len({u.unit_id for u in units}) == 2
    trans = {u.unit_id: f"ID:{u.source_text}" for u in units}
    patched, changed = patch_mz_357_args(args, unit_prefix="Map001:ev1:p0:cmd0", translations=trans)
    assert changed is True
    assert patched["text.label"] == "ID:First label"
    assert patched["text"]["label"] == "ID:Second label"
