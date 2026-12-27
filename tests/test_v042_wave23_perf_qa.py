from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import get_args

import httpx
import pytest
from pydantic import SecretStr

from lokarpg.cli_ui import _EXTRA_FLAG_LABELS, QA_FLAG_LABELS, humanize_qa_flag
from lokarpg.core.builder import build_coverage_report
from lokarpg.core.models import (
    CoverageReport,
    DatabaseTerms,
    EditorFileSummary,
    EditorGlobalSummary,
    EditorUnitItem,
    EditorUnitsResponse,
    FontInfo,
    LogicScanReport,
    ParsedProject,
    PluginFlags,
    ProjectProfile,
    QAFlagCode,
    QAReport,
    TextUnit,
    WebQAFlaggedItem,
)
from lokarpg.core.qa import (
    _NON_CORE_FLAG_SEVERITY,
    QA_FLAG_SEVERITY,
    classify_qa_flags_severity,
    count_qa_severities,
    get_qa_flag_severity,
)
from lokarpg.translators.ai_client import (
    AIClient,
    AIProviderConfig,
    recommended_batch_sizing,
)
from lokarpg.translators.base import CircuitBreaker, TokenBucketPacer

_EXPECTED_HIGH_FLAGS = frozenset(
    {
        "qa_empty_translation",
        "qa_tag_leak",
        "qa_choice_condition_leak",
        "qa_lost_number",
        "qa_midword_truncation",
        "qa_glued_escape_clitic",
        "qa_script_leak",
        "qa_polarity_inversion",
        "qa_untranslated_exact",
        "qa_still_english",
    }
)
_EXPECTED_MEDIUM_FLAGS = frozenset(
    {
        "qa_forbidden_format",
        "qa_cjk_punct_residual",
        "qa_csv_formula_prefix",
        "qa_high_english_overlap",
        "qa_glossary_mismatch",
        "qa_pronoun_mix",
        "qa_forbidden_word",
        "qa_repetition",
        "qa_glued_entity",
        "qa_length_ratio",
        "qa_punctuation_drift",
        "qa_end_punctuation_mismatch",
        "qa_hapax_consonant_anomaly",
    }
)
_EXPECTED_LOW_FLAGS = frozenset(
    {
        "qa_lowercase_pronoun_boundary",
        "qa_adjacent_duplicate_word",
        "qa_emoji_parity",
        "qa_adj_sekali_warning",
        "qa_stiff_dialogue_formal_words_warning",
        "qa_cek_kata_warning",
        "qa_narrator_slang_warning",
        "qa_voice_archetype_drift_warning",
        "qa_hapax_typo_warning",
    }
)


def _minimal_parsed(tmp_path: Path, unit_ids: tuple[str, ...]) -> ParsedProject:
    profile = ProjectProfile(
        project_root=tmp_path,
        app_root=tmp_path,
        data_dir=tmp_path / "data",
        game_title="Wave23 Test Game",
        plugins=PluginFlags(),
        font=FontInfo(),
        database=DatabaseTerms(),
    )
    units = tuple(
        TextUnit(
            unit_id=uid,
            file_name="Map001.json",
            bucket="DIALOGUE",
            source_text=f"Line {idx}",
            location=f"Map001:ev1:0:{idx}",
        )
        for idx, uid in enumerate(unit_ids)
    )
    return ParsedProject(profile=profile, logic_scan=LogicScanReport(), units=units)


def test_qa_flag_severity_covers_all_25_codes_and_helpers() -> None:
    all_codes = set(get_args(QAFlagCode))
    assert len(all_codes) == 32
    assert set(QA_FLAG_SEVERITY.keys()) == all_codes

    high_codes = {code for code, sev in QA_FLAG_SEVERITY.items() if sev == "high"}
    medium_codes = {code for code, sev in QA_FLAG_SEVERITY.items() if sev == "medium"}
    low_codes = {code for code, sev in QA_FLAG_SEVERITY.items() if sev == "low"}
    assert high_codes == _EXPECTED_HIGH_FLAGS
    assert medium_codes == _EXPECTED_MEDIUM_FLAGS
    assert low_codes == _EXPECTED_LOW_FLAGS
    assert len(high_codes) == 10
    assert len(medium_codes) == 13
    assert len(low_codes) == 9

    assert get_qa_flag_severity("qa_lost_number") == "high"
    assert get_qa_flag_severity("qa_glossary_mismatch") == "medium"
    assert get_qa_flag_severity("qa_cek_kata_warning") == "low"
    assert get_qa_flag_severity("editor_line_overflow") == "medium"
    assert get_qa_flag_severity("editor_unbalanced_brackets") == "medium"
    assert get_qa_flag_severity("editor_double_space") == "low"
    assert get_qa_flag_severity("qa_warning") == "low"
    assert get_qa_flag_severity("qa_future_unknown_flag") == "high"

    assert classify_qa_flags_severity(("qa_adj_sekali_warning",)) == "low"
    assert classify_qa_flags_severity(("qa_cek_kata_warning", "qa_narrator_slang_warning")) == "low"
    assert classify_qa_flags_severity(("qa_adj_sekali_warning", "editor_line_overflow")) == "medium"
    assert classify_qa_flags_severity(("qa_glossary_mismatch", "qa_lost_number")) == "high"
    assert classify_qa_flags_severity(("qa_adj_sekali_warning", "qa_lost_number")) == "high"
    assert classify_qa_flags_severity(("qa_unknown_code",)) == "high"
    assert classify_qa_flags_severity(()) == "high"

    assert count_qa_severities(
        {
            "u1": ("qa_adj_sekali_warning",),
            "u2": ("qa_cek_kata_warning", "qa_tag_leak"),
            "u3": ("qa_lost_number",),
            "u4": ("qa_glossary_mismatch", "qa_cek_kata_warning"),
        }
    ) == (2, 1, 1)


def test_cli_ui_qa_flag_labels_and_quarantine_codes() -> None:
    assert len(QA_FLAG_LABELS) == 32
    assert set(QA_FLAG_LABELS.keys()) == set(get_args(QAFlagCode))
    assert QA_FLAG_LABELS["qa_tag_leak"] == "Kode game bocor ke teks"
    assert QA_FLAG_LABELS["qa_choice_condition_leak"] == "Kode syarat pilihan ikut tampil"
    assert QA_FLAG_LABELS["qa_glued_escape_clitic"]
    assert QA_FLAG_LABELS["qa_cjk_punct_residual"]
    assert QA_FLAG_LABELS["qa_csv_formula_prefix"]
    assert QA_FLAG_LABELS["qa_forbidden_format"] == "Format penulisan tidak sesuai aturan"
    assert QA_FLAG_LABELS["qa_forbidden_word"] == "Mengandung kata yang dilarang"
    assert QA_FLAG_LABELS["qa_narrator_slang_warning"] == "Narasi terlalu santai / bahasa gaul"
    assert QA_FLAG_LABELS["qa_script_leak"] == "Aksara asing tersisa"
    assert QA_FLAG_LABELS["qa_stiff_dialogue_formal_words_warning"] == (
        "Dialog terasa agak formal/kaku"
    )
    assert "sekali" in QA_FLAG_LABELS["qa_adj_sekali_warning"]
    assert "dugaan typo" in QA_FLAG_LABELS["qa_hapax_consonant_anomaly"]

    assert humanize_qa_flag("qa_warning") == "Catatan kualitas"
    assert (
        humanize_qa_flag("quarantined_fallback_en", is_quarantine=True) == "Karantina: fallback en"
    )
    for code in (
        "internal_tag_leak",
        "unexpected_angle_tag",
        "layer1_token_mismatch",
        "choice_condition_mismatch",
        "layer2_style_mismatch",
        "midword_closing_tag",
        "dangling_color_tag",
        "caret_count_mismatch",
        "caret_not_at_end",
        "raw_newline_forbidden",
        "wait_pair_count_mismatch",
        "wait_pair_unbalanced",
        "pause_shifted_to_start",
        "pause_mid_word",
        "empty_translation_body",
        "continuation_indent_mismatch",
        "malformed_continuation_line",
        "malformed_402_parameters",
        "choice_402_label_desync",
        "command_skeleton_mismatch",
    ):
        lbl = humanize_qa_flag(code, is_quarantine=True)
        assert not lbl.startswith("Karantina: ")
        assert "_" not in lbl

    for code in (
        "fallback_per_segment",
        "fallback_free_plain",
        "short_phrase_dict",
        "nonverbal_onomatopoeia",
        "expressive_vocalization",
    ):
        lbl = humanize_qa_flag(code)
        assert not lbl.startswith("Catatan: ")
        assert "_" not in lbl

    assert humanize_qa_flag("layer1_token_mismatch; dangling_color_tag", is_quarantine=True) == (
        "Kode kendali game tidak cocok; Tag warna tidak ditutup dengan benar"
    )


def test_extra_flag_labels_and_severity_parity_with_app_js() -> None:
    app_js = (
        Path(__file__).resolve().parents[1] / "src" / "lokarpg" / "web" / "static" / "app.js"
    ).read_text(encoding="utf-8")
    for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", ".style."):
        assert forbidden not in app_js

    def _extract_js_str_map(const_name: str) -> dict[str, str]:
        match = re.search(rf"const {const_name} = \{{(.*?)\}};", app_js, re.DOTALL)
        assert match is not None, const_name
        pairs = re.findall(r'([a-z0-9_]+):\s*"((?:\\.|[^"\\])*)"', match.group(1))
        return {k: v.replace('\\"', '"') for k, v in pairs}

    js_labels = _extract_js_str_map("QA_FLAG_LABELS")
    js_extra_labels = _extract_js_str_map("EXTRA_FLAG_LABELS")
    js_severity = _extract_js_str_map("QA_FLAG_SEVERITY")

    assert QA_FLAG_LABELS == js_labels
    assert len(_EXTRA_FLAG_LABELS) == 26
    assert _EXTRA_FLAG_LABELS == js_extra_labels

    expected_py_severity = {**QA_FLAG_SEVERITY, **_NON_CORE_FLAG_SEVERITY}
    expected_js_plus_editor = {
        **js_severity,
        "editor_line_overflow": "medium",
        "editor_unbalanced_brackets": "medium",
        "editor_double_space": "low",
    }
    assert expected_py_severity == expected_js_plus_editor
    assert len(_NON_CORE_FLAG_SEVERITY) == 29
    for code, sev in js_severity.items():
        assert get_qa_flag_severity(code) == sev


def test_builder_coverage_report_and_additive_model_defaults(tmp_path: Path) -> None:
    parsed = _minimal_parsed(tmp_path, ("u1", "u2", "u3", "u4", "u5"))
    translations = {
        "u1": "Ini besar sekali.",
        "u2": "Namun aku lupa angkanya.",
        "u3": "Hilang.",
        "u4": "Istilah beda.",
        "u5": "Aman.",
    }
    qa_report = QAReport(
        unit_flags={
            "u1": ("qa_adj_sekali_warning",),
            "u2": ("qa_stiff_dialogue_formal_words_warning", "qa_lost_number"),
            "u3": ("qa_empty_translation",),
            "u4": ("qa_glossary_mismatch", "qa_cek_kata_warning"),
        },
        total_checked=5,
        total_flagged=4,
        flag_counts={
            "qa_adj_sekali_warning": 1,
            "qa_stiff_dialogue_formal_words_warning": 1,
            "qa_lost_number": 1,
            "qa_empty_translation": 1,
            "qa_glossary_mismatch": 1,
            "qa_cek_kata_warning": 1,
        },
    )

    cov = build_coverage_report(parsed, translations, qa_report=qa_report)
    assert cov.qa_flagged_count == 4
    assert cov.qa_high_count == 2
    assert cov.qa_medium_count == 1
    assert cov.qa_low_count == 1
    assert cov.qa_high_count + cov.qa_medium_count + cov.qa_low_count == cov.qa_flagged_count

    cov_empty = build_coverage_report(parsed, translations, qa_report=None)
    assert cov_empty.qa_flagged_count == 0
    assert cov_empty.qa_high_count == 0
    assert cov_empty.qa_medium_count == 0
    assert cov_empty.qa_low_count == 0

    default_cov = CoverageReport()
    assert default_cov.qa_high_count == 0
    assert default_cov.qa_medium_count == 0
    assert default_cov.qa_low_count == 0
    assert WebQAFlaggedItem(unit_id="u1").severity == "high"
    assert (
        EditorUnitItem(
            unit_id="u1",
            index=0,
            file_name="Map001.json",
            location="loc",
            bucket="DIALOGUE",
            source_text="Hi",
            translated_text="Hai",
            machine_text="Hai",
            origin="ai_cerdas",
            status="translated",
        ).severity
        is None
    )
    file_sum = EditorFileSummary(file_name="Map001.json")
    assert (
        file_sum.qa_high_count == 0 and file_sum.qa_medium_count == 0 and file_sum.qa_low_count == 0
    )
    glob_sum = EditorGlobalSummary()
    assert (
        glob_sum.qa_high_count == 0 and glob_sum.qa_medium_count == 0 and glob_sum.qa_low_count == 0
    )
    resp = EditorUnitsResponse(job_id="j1", summary=glob_sum)
    assert resp.qa_high_count == 0 and resp.qa_medium_count == 0 and resp.qa_low_count == 0


class _SpyPacer(TokenBucketPacer):
    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        self.acquire_calls = 0
        self.reconcile_deltas: list[int] = []

    async def acquire(
        self,
        est_tokens: int = 0,
        *,
        cancel_event: asyncio.Event | None = None,
    ) -> float:
        self.acquire_calls += 1
        return await super().acquire(est_tokens, cancel_event=cancel_event)

    def reconcile_tokens(self, delta: int) -> None:
        self.reconcile_deltas.append(delta)
        super().reconcile_tokens(delta)


def test_ai_client_503_retry_skips_pacer_acquire_after_backoff() -> None:
    calls = 0
    now = [10.0]
    sleeps: list[float] = []

    def clock() -> float:
        return now[0]

    async def sleep_fn(delay: float) -> None:
        sleeps.append(delay)
        now[0] += delay

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(503, headers={"Retry-After": "1.0"}, text="Busy")
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "finishReason": "STOP",
                        "content": {"parts": [{"text": "Berhasil"}]},
                    }
                ],
                "usageMetadata": {"promptTokenCount": 8, "candidatesTokenCount": 4},
            },
        )

    pacer = _SpyPacer(rpm=12.0, tpm=10_000.0, sleep_fn=sleep_fn, clock=clock)
    breaker = CircuitBreaker(failure_threshold=3, cooldown_seconds=10.0, clock=clock)
    cfg = AIProviderConfig(
        provider="gemini",
        model_id="gemini-3.5-flash-lite",
        api_key=SecretStr("AIzaTestKeyWave23Pacer"),
    )

    async def run() -> str:
        async with AIClient(
            cfg,
            transport=httpx.MockTransport(handler),
            circuit_breaker=breaker,
            pacer=pacer,
            sleep_fn=sleep_fn,
            clock=clock,
            rng=lambda: 0.0,
        ) as client:
            res = await client.complete(
                system_prompt="sys",
                user_prompt="Hello world",
                stage="profiler",
            )
            return res.text

    assert asyncio.run(run()) == "Berhasil"
    assert calls == 2
    assert sleeps == [pytest.approx(1.0)]
    assert pacer.acquire_calls == 1
    assert any(delta > 0 for delta in pacer.reconcile_deltas)
    assert any(delta < 0 for delta in pacer.reconcile_deltas)


def test_recommended_batch_sizing_source_lang_ja_gemini_only() -> None:
    gemini_flash = AIProviderConfig(provider="gemini", model_id="gemini-3.5-flash-lite")

    en_prof = recommended_batch_sizing(gemini_flash)
    assert (
        en_prof.max_batch_items,
        en_prof.max_batch_tokens,
        en_prof.micro_scene_max_items,
        en_prof.ai_chunk_items,
    ) == (35, 4000, 35, 175)

    ja_prof = recommended_batch_sizing(gemini_flash, source_lang="ja")
    assert ja_prof.max_batch_items == 50
    assert (
        ja_prof.max_batch_items,
        ja_prof.max_batch_tokens,
        ja_prof.micro_scene_max_items,
        ja_prof.ai_chunk_items,
    ) == (50, 4000, 50, 200)

    gemma_ja = recommended_batch_sizing(
        AIProviderConfig(provider="gemini", model_id="gemma-4-31b-it"),
        source_lang="ja",
    )
    assert (
        gemma_ja.max_batch_items,
        gemma_ja.max_batch_tokens,
        gemma_ja.micro_scene_max_items,
        gemma_ja.ai_chunk_items,
    ) == (20, 2000, 15, 160)

    for provider, model_id, expected in (
        ("groq", "openai/gpt-oss-20b", (20, 2000, 15, 160)),
        ("ollama", "gemma4:12b", (20, 2000, 15, 160)),
        ("deepseek", "deepseek-chat", (30, 3500, 30, 160)),
        ("openai_compat", "gpt-6-luna", (30, 3500, 30, 160)),
        ("openrouter", "openrouter/free", (30, 3500, 30, 160)),
        ("mistral", "mistral-small-latest", (30, 3500, 30, 160)),
    ):
        prof = recommended_batch_sizing(
            AIProviderConfig(provider=provider, model_id=model_id),  # type: ignore[arg-type]
            source_lang="ja",
        )
        assert (
            prof.max_batch_items,
            prof.max_batch_tokens,
            prof.micro_scene_max_items,
            prof.ai_chunk_items,
        ) == expected
