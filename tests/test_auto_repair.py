"""Behavioral TDD tests for Wave 2B auto_repair pass, monotonic gate, and CLI/Web wiring."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import openpyxl
import pytest
from pydantic import SecretStr

from lokarpg.core.builder import export_review_xlsx, resolve_cached_translations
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
    UnitProgressRecord,
    UnitRepairRecord,
    ValidationResult,
)
from lokarpg.core.qa import run_qa
from lokarpg.translators.ai_client import AIClient, AIProviderConfig


def _make_parsed(tmp_path: Path, units: list[TextUnit], *, engine: str = "mz") -> ParsedProject:
    data_dir = tmp_path / ("www/data" if engine == "mv" else "data")
    data_dir.mkdir(parents=True, exist_ok=True)
    profile = ProjectProfile(
        project_root=tmp_path,
        app_root=tmp_path / "www" if engine == "mv" else tmp_path,
        data_dir=data_dir,
        engine=engine,  # type: ignore[arg-type]
        game_title="AutoRepair Test",
        plugins=PluginFlags(),
        font=FontInfo(),
        database=DatabaseTerms(),
    )
    return ParsedProject(profile=profile, logic_scan=LogicScanReport(), units=tuple(units))


def _seed_mt_job(
    cache: TranslationCache,
    job_id: str,
    parsed: ParsedProject,
    translations: dict[str, str],
    *,
    source_lang: str = "en",
) -> dict[str, str]:
    cache.create_job(
        job_id=job_id,
        project_root=parsed.profile.project_root,
        mode="ai",
        provider="openai_compat",
        model_id="gpt-4o-mini",
        config={},
        total_units=len(parsed.units),
    )
    entries: list[CacheEntry] = []
    progress: list[UnitProgressRecord] = []
    keys: dict[str, str] = {}
    for u in parsed.units:
        key = build_cache_key(
            mode="ai",
            provider="openai_compat",
            model_id="gpt-4o-mini",
            prompt_ver="v1",
            glossary_hash="none",
            pronoun_matrix_hash="none",
            style_guide_hash="none",
            speaker_id=u.speaker,
            context_bucket=u.bucket,
            normalized_source=u.source_text,
            source_lang=source_lang,
        )
        keys[u.unit_id] = key
        entries.append(
            CacheEntry(
                cache_key=key,
                source_hash=hash_source_text(u.source_text),
                context_bucket=u.bucket,
                speaker_id=u.speaker,
                mode="ai",
                provider="openai_compat",
                model_id="gpt-4o-mini",
                source_text=u.source_text,
                translated_text=translations[u.unit_id],
                origin="ai_cerdas",
                source_lang=source_lang,
            )
        )
        progress.append(
            UnitProgressRecord(
                job_id=job_id,
                unit_id=u.unit_id,
                file_name=u.file_name,
                cache_key=key,
                status="translated",
            )
        )
    cache.upsert_translations(entries)
    cache.register_job_units(job_id, progress)
    return keys


def _oai_cfg() -> AIProviderConfig:
    return AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-4o-mini",
        base_url="https://api.example.com/v1",
        api_keys=(SecretStr("sk-auto-repair-test-001"),),
    )


def test_budget_and_selection_only_mt_red_units(tmp_path: Path) -> None:
    from lokarpg.translators.auto_repair import (
        AutoRepairConfig,
        compute_repair_budget,
        select_repair_candidates,
    )

    assert compute_repair_budget(0) == 0
    assert compute_repair_budget(5) == 1
    assert compute_repair_budget(50) == 5
    assert compute_repair_budget(10_000) == 250

    units = [
        TextUnit(
            unit_id="u_mt_red",
            file_name="Map001.json",
            bucket="DIALOGUE",
            source_text=r"That belongs to \N[1] right now.",
            location="Map001:ev1:0",
        ),
        TextUnit(
            unit_id="u_mt_med",
            file_name="Map001.json",
            bucket="DIALOGUE",
            source_text="Walk slowly together with friends.",
            location="Map001:ev1:1",
        ),
        TextUnit(
            unit_id="u_human_red",
            file_name="Map001.json",
            bucket="DIALOGUE",
            source_text=r"Give it to \N[1] right now.",
            location="Map001:ev1:2",
        ),
        TextUnit(
            unit_id="u_accepted_already",
            file_name="Map001.json",
            bucket="DIALOGUE",
            source_text=r"Return to \N[1] right now.",
            location="Map001:ev1:3",
        ),
        TextUnit(
            unit_id="u_max_attempts",
            file_name="Map001.json",
            bucket="DIALOGUE",
            source_text=r"Speak with \N[1] right now.",
            location="Map001:ev1:4",
        ),
    ]
    parsed = _make_parsed(tmp_path, units)
    translations = {
        "u_mt_red": r"Itu milik \N[1]ku sekarang.",
        "u_mt_med": "Kamu memakai make-up tebal.",
        "u_human_red": r"Berikan pada \N[1]ku sekarang.",
        "u_accepted_already": r"Kembali ke \N[1]ku sekarang.",
        "u_max_attempts": r"Bicara dengan \N[1]ku sekarang.",
    }
    db_path = tmp_path / "sel.db"
    with TranslationCache(db_path) as cache:
        _seed_mt_job(cache, "job-sel", parsed, translations)
        # Mark u_accepted_already as accepted and u_max_attempts as attempts=2.
        cache.upsert_unit_repairs(
            [
                UnitRepairRecord(
                    job_id="job-sel",
                    unit_id="u_accepted_already",
                    source_lang="en",
                    source_hash=hash_source_text(units[3].source_text),
                    status="accepted",
                    repaired_text=r"Kembali ke \N[1] ku sekarang.",
                    attempts=1,
                ),
                UnitRepairRecord(
                    job_id="job-sel",
                    unit_id="u_max_attempts",
                    source_lang="en",
                    source_hash=hash_source_text(units[4].source_text),
                    status="rejected",
                    attempts=2,
                ),
            ]
        )
        # Winner tier marks u_human_red as human (must never be touched).
        winner_tiers = {
            "u_mt_red": "mt",
            "u_mt_med": "mt",
            "u_human_red": "human",
            "u_accepted_already": "mt",
            "u_max_attempts": "mt",
        }
        qa = run_qa(parsed, translations, force_no_lingua=True, source_lang="en")
        cands = select_repair_candidates(
            parsed,
            cache,
            job_id="job-sel",
            source_lang="en",
            qa_report=qa,
            winner_tiers=winner_tiers,
            config=AutoRepairConfig(budget_ratio=1.0),
        )
        assert [c.unit.unit_id for c in cands] == ["u_mt_red"]


def test_monotonic_gate_and_refusal_detection(tmp_path: Path) -> None:
    from lokarpg.translators.auto_repair import (
        _looks_like_refusal_or_meta_talk,
        evaluate_monotonic_gate,
    )

    # Refusal / meta-talk / <think> / injected code fence checks.
    for bad in (
        "As an AI, I cannot translate this line.",
        "Here is the translation: Halo dunia.",
        "Sebagai model bahasa AI, saya menolak.",
        "Maaf, saya tidak dapat menerjemahkan kalimat itu.",
        "Berikut terjemahannya: Halo dunia.",
        "<think>Let me analyze</think>Halo dunia.",
        "```text\nHalo dunia\n```",
    ):
        assert _looks_like_refusal_or_meta_talk(bad, source_text="Hello world.") is True, bad
    assert _looks_like_refusal_or_meta_talk("Halo dunia.", source_text="Hello world.") is False
    # Source already containing ``` must not false-positive.
    assert _looks_like_refusal_or_meta_talk("```Kode```", source_text="```Code```") is False

    u = TextUnit(
        unit_id="u1",
        file_name="Map001.json",
        bucket="DIALOGUE",
        source_text=r"That belongs to \N[1] right now.",
        location="Map001:ev1:0",
    )
    ok_val = ValidationResult(valid=True)
    bad_val = ValidationResult(valid=False)

    # Clean reduction from RED -> 0 accepted.
    ok, _ = evaluate_monotonic_gate(
        u.source_text,
        r"Itu milik \N[1]ku sekarang.",
        r"Itu milik \N[1] ku sekarang.",
        flags_before=("qa_glued_escape_clitic",),
        flags_after=(),
        validation=ok_val,
        refused=False,
    )
    assert ok is True

    # New RED introduced -> rejected.
    ok_new_red, _ = evaluate_monotonic_gate(
        u.source_text,
        r"Itu milik \N[1]ku sekarang.",
        r"Itu milik \N[1] ku sekarang.",
        flags_before=("qa_glued_escape_clitic",),
        flags_after=("qa_lost_number",),
        validation=ok_val,
        refused=False,
    )
    assert ok_new_red is False

    # Placeholder mismatch -> rejected.
    ok_ph, _ = evaluate_monotonic_gate(
        u.source_text,
        r"Itu milik \N[1]ku sekarang.",
        "Itu milik sekarang.",
        flags_before=("qa_glued_escape_clitic",),
        flags_after=(),
        validation=bad_val,
        refused=False,
    )
    assert ok_ph is False

    # YELLOW increase > +2 -> rejected; == +2 accepted.
    ok_y3, _ = evaluate_monotonic_gate(
        u.source_text,
        r"Itu milik \N[1]ku sekarang.",
        r"Itu milik \N[1] ku sekarang.",
        flags_before=("qa_glued_escape_clitic",),
        flags_after=("qa_forbidden_format", "qa_length_ratio", "qa_punctuation_drift"),
        validation=ok_val,
        refused=False,
        max_yellow_increase=2,
    )
    assert ok_y3 is False
    ok_y2, _ = evaluate_monotonic_gate(
        u.source_text,
        r"Itu milik \N[1]ku sekarang.",
        r"Itu milik \N[1] ku sekarang.",
        flags_before=("qa_glued_escape_clitic",),
        flags_after=("qa_forbidden_format", "qa_length_ratio"),
        validation=ok_val,
        refused=False,
        max_yellow_increase=2,
    )
    assert ok_y2 is True


def test_run_auto_repair_accepts_without_overwriting_mt_cache_and_human_wins(
    tmp_path: Path,
) -> None:
    from lokarpg.translators.auto_repair import AutoRepairConfig, run_auto_repair_pass

    units = [
        TextUnit(
            unit_id="u_fix",
            file_name="Map001.json",
            bucket="DIALOGUE",
            source_text=r"That belongs to \N[1] right now.",
            location="Map001:ev1:0",
        ),
        TextUnit(
            unit_id="u_rej",
            file_name="Map001.json",
            bucket="DIALOGUE",
            source_text=r"Give it to \N[1] right now.",
            location="Map001:ev1:1",
        ),
    ]
    parsed = _make_parsed(tmp_path, units)
    orig_tr = {
        "u_fix": r"Itu milik \N[1]ku sekarang.",
        "u_rej": r"Berikan pada \N[1]ku sekarang.",
    }
    db_path = tmp_path / "run_rep.db"

    seen_stages: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_stages.append(body)
        if "Give it to" in body["messages"][-1]["content"]:
            # Return refusal/meta-talk -> rejected.
            reply = "As an AI, I cannot translate this line."
        else:
            reply = r"Itu milik \N[1] ku sekarang."
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": reply}}]},
        )

    async def _run() -> Any:
        with TranslationCache(db_path) as cache:
            mt_keys = _seed_mt_job(cache, "job-r1", parsed, orig_tr)
            async with AIClient(_oai_cfg(), transport=httpx.MockTransport(handler)) as client:
                summary = await run_auto_repair_pass(
                    parsed,
                    cache,
                    ai_client=client,
                    job_id="job-r1",
                    source_lang="en",
                    config=AutoRepairConfig(budget_ratio=1.0),
                    force_no_lingua=True,
                )
            # Original MT cache row MUST remain untouched.
            mt_row = cache.get_translation(mt_keys["u_fix"])
            assert mt_row is not None
            assert mt_row.translated_text == r"Itu milik \N[1]ku sekarang."

            # resolve_cached_translations serves accepted repair over MT.
            tiers: dict[str, str] = {}
            resolved, _ = resolve_cached_translations(
                parsed,
                cache,
                job_id="job-r1",
                source_lang="en",
                out_winner_tiers=tiers,
            )
            assert resolved["u_fix"] == r"Itu milik \N[1] ku sekarang."
            assert tiers["u_fix"] == "repair"
            assert resolved["u_rej"] == r"Berikan pada \N[1]ku sekarang."
            assert tiers["u_rej"] == "mt"

            # Human edit always beats accepted repair.
            h_key = build_cache_key(
                mode="human",
                provider="manual",
                model_id="xlsx",
                prompt_ver="v1",
                glossary_hash="none",
                pronoun_matrix_hash="none",
                style_guide_hash="none",
                speaker_id=units[0].speaker,
                context_bucket=units[0].bucket,
                normalized_source=units[0].source_text,
                source_lang="en",
            )
            cache.upsert_translations(
                [
                    CacheEntry(
                        cache_key=h_key,
                        source_hash=hash_source_text(units[0].source_text),
                        context_bucket=units[0].bucket,
                        speaker_id=units[0].speaker,
                        mode="human",
                        provider="manual",
                        model_id="xlsx",
                        source_text=units[0].source_text,
                        translated_text=r"Punya \N[1] dong!",
                        origin="human_edit",
                        source_lang="en",
                    )
                ]
            )
            tiers_h: dict[str, str] = {}
            resolved_h, _ = resolve_cached_translations(
                parsed,
                cache,
                job_id="job-r1",
                source_lang="en",
                out_winner_tiers=tiers_h,
            )
            assert resolved_h["u_fix"] == r"Punya \N[1] dong!"
            assert tiers_h["u_fix"] == "human"
            return summary

    summary = asyncio.run(_run())
    assert summary.attempted == 2
    assert summary.accepted == 1
    assert summary.rejected == 1
    assert summary.failed == 0
    assert all(b["max_tokens"] <= 512 for b in seen_stages)

    # Confirm summary round-trips through review.xlsx custom_doc_props.
    xlsx_path = tmp_path / "review.xlsx"
    export_review_xlsx(parsed, orig_tr, xlsx_path, repair_summary=summary)
    wb = openpyxl.load_workbook(xlsx_path, read_only=True)
    try:
        props = {p.name: p.value for p in wb.custom_doc_props.props}
    finally:
        wb.close()
    assert props["lokarpg_repair_accepted"] == 1
    assert props["lokarpg_repair_rejected"] == 1


def test_run_auto_repair_breaker_5_transient_fast_fail_4xx_and_cancel(tmp_path: Path) -> None:
    from lokarpg.translators.auto_repair import AutoRepairConfig, run_auto_repair_pass

    units = [
        TextUnit(
            unit_id=f"u_{i}",
            file_name="Map001.json",
            bucket="DIALOGUE",
            source_text=rf"Item number {i} belongs to \N[1] right now.",
            location=f"Map001:ev1:{i}",
        )
        for i in range(8)
    ]
    parsed = _make_parsed(tmp_path, units)
    orig_tr = {u.unit_id: rf"Barang nomor {i} milik \N[1]ku sekarang." for i, u in enumerate(units)}
    cfg = AutoRepairConfig(budget_ratio=1.0, consecutive_transient_limit=5, concurrency=1)

    # 1. 5x consecutive 500 -> transient_breaker_open (stops at attempt 5, not 8).
    db_500 = tmp_path / "b500.db"
    calls_500 = 0

    def h_500(_req: httpx.Request) -> httpx.Response:
        nonlocal calls_500
        calls_500 += 1
        return httpx.Response(500, json={"error": {"message": "server error"}})

    async def _run_500() -> Any:
        with TranslationCache(db_500) as cache:
            _seed_mt_job(cache, "j500", parsed, orig_tr)
            async with AIClient(_oai_cfg(), transport=httpx.MockTransport(h_500)) as client:
                return await run_auto_repair_pass(
                    parsed,
                    cache,
                    ai_client=client,
                    job_id="j500",
                    source_lang="en",
                    config=cfg,
                    force_no_lingua=True,
                )

    s500 = asyncio.run(_run_500())
    assert calls_500 == 5
    assert s500.failed == 5
    assert s500.aborted_reason == "transient_breaker_open"

    # 2. Fast-fail on HTTP 401 -> stops after 1 call.
    db_401 = tmp_path / "b401.db"
    calls_401 = 0

    def h_401(_req: httpx.Request) -> httpx.Response:
        nonlocal calls_401
        calls_401 += 1
        return httpx.Response(401, json={"error": {"message": "unauthorized"}})

    async def _run_401() -> Any:
        with TranslationCache(db_401) as cache:
            _seed_mt_job(cache, "j401", parsed, orig_tr)
            async with AIClient(_oai_cfg(), transport=httpx.MockTransport(h_401)) as client:
                return await run_auto_repair_pass(
                    parsed,
                    cache,
                    ai_client=client,
                    job_id="j401",
                    source_lang="en",
                    config=cfg,
                    force_no_lingua=True,
                )

    s401 = asyncio.run(_run_401())
    assert calls_401 == 1
    assert s401.aborted_reason == "http_401"

    # 3. cancel_event set before unit 2 -> stops cleanly with aborted_reason="cancelled".
    db_cancel = tmp_path / "bcancel.db"
    calls_cancel = 0
    cancel_ev = asyncio.Event()

    def h_cancel(_req: httpx.Request) -> httpx.Response:
        nonlocal calls_cancel
        calls_cancel += 1
        cancel_ev.set()
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": r"Barang nomor 0 milik \N[1] ku sekarang."},
                    }
                ]
            },
        )

    async def _run_cancel() -> Any:
        with TranslationCache(db_cancel) as cache:
            _seed_mt_job(cache, "jcancel", parsed, orig_tr)
            async with AIClient(_oai_cfg(), transport=httpx.MockTransport(h_cancel)) as client:
                return await run_auto_repair_pass(
                    parsed,
                    cache,
                    ai_client=client,
                    job_id="jcancel",
                    source_lang="en",
                    config=cfg,
                    cancel_event=cancel_ev,
                    force_no_lingua=True,
                )

    sc = asyncio.run(_run_cancel())
    assert calls_cancel == 1
    assert sc.aborted_reason == "cancelled"


def test_w5a_auto_repair_sanitizes_error_preserves_battle_log_ws_and_blocks_truncation_meta(
    tmp_path: Path,
) -> None:
    from lokarpg.core.qa import check_unit_qa
    from lokarpg.core.validator import validate_translation
    from lokarpg.translators.auto_repair import (
        AutoRepairConfig,
        evaluate_monotonic_gate,
        run_auto_repair_pass,
    )

    secret_val = "sk-repair-secret-leak-987654"
    # 1. BATTLE_LOG leading space preserved; truncation and meta-talk rejected.
    long_src = (
        "I have waited ten long years for this moment to finally reclaim "
        "the throne of Eldoria from the usurper."
    )
    u_long = TextUnit(
        unit_id="u_long",
        file_name="Map001.json",
        bucket="DIALOGUE",
        source_text=long_src,
        location="Map001:ev1:0",
    )
    ok_trunc, reason_trunc = evaluate_monotonic_gate(
        long_src,
        "Aku telah menunggu sepuluh tahun.",
        "Ya.",
        flags_before=("qa_still_english",),
        flags_after=(),
        validation=validate_translation(long_src, "Ya."),
        refused=False,
        source_lang="en",
    )
    assert ok_trunc is False
    assert reason_trunc == "truncated_translation"

    ok_meta, reason_meta = evaluate_monotonic_gate(
        "Hello there!",
        "Hello there!",
        "Sure! Here is the Indonesian line: Halo di sana!",
        flags_before=("qa_still_english",),
        flags_after=(),
        validation=validate_translation("Hello there!", "Halo di sana!"),
        refused=False,
        source_lang="en",
    )
    assert ok_meta is False
    assert reason_meta == "refusal_or_meta_talk"

    ok_meta_id, _ = evaluate_monotonic_gate(
        "Hello there!",
        "Hello there!",
        "Tentu, berikut terjemahannya: Halo di sana!",
        flags_before=("qa_still_english",),
        flags_after=(),
        validation=validate_translation("Hello there!", "Halo di sana!"),
        refused=False,
        source_lang="en",
    )
    assert ok_meta_id is False

    # 2. BATTLE_LOG leading space + secret redaction in unit_repairs.last_error.
    u_bat = TextUnit(
        unit_id="u_bat",
        file_name="Skills.json",
        bucket="BATTLE_LOG",
        source_text=r" casts %1 at \N[1] right now!",
        location="Skills[1].message1",
    )
    u_err = TextUnit(
        unit_id="u_err",
        file_name="Map001.json",
        bucket="DIALOGUE",
        source_text=r"Give it to \N[1] right now.",
        location="Map001:ev1:1",
    )
    parsed = _make_parsed(tmp_path, [u_bat, u_err])
    orig_tr = {
        "u_bat": r" merapal %1 ke \N[1]ku sekarang!",
        "u_err": r"Berikan pada \N[1]ku sekarang.",
    }
    assert check_unit_qa(u_bat, orig_tr["u_bat"], force_no_lingua=True)

    def _handler(req: httpx.Request) -> httpx.Response:
        content = json.loads(req.content.decode("utf-8"))["messages"][-1]["content"]
        if "casts %1 at" in content:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {"content": r" merapal %1 ke \N[1] ku sekarang!"},
                        }
                    ]
                },
            )
        return httpx.Response(
            500,
            json={"error": {"message": f"upstream leak {secret_val}"}},
        )

    async def _run() -> None:
        with TranslationCache(tmp_path / "w5a_rep.db") as cache:
            _seed_mt_job(cache, "j-w5a", parsed, orig_tr)
            from pydantic import SecretStr

            async with AIClient(
                _oai_cfg().model_copy(update={"api_key": SecretStr(secret_val)}),
                transport=httpx.MockTransport(_handler),
            ) as client:
                await run_auto_repair_pass(
                    parsed,
                    cache,
                    ai_client=client,
                    job_id="j-w5a",
                    source_lang="en",
                    config=AutoRepairConfig(budget_ratio=1.0, concurrency=1),
                    force_no_lingua=True,
                )
            recs = cache.list_unit_repairs("j-w5a", source_lang="en")
            by_uid = {r.unit_id: r for r in recs}
            assert by_uid["u_bat"].status == "accepted"
            assert by_uid["u_bat"].repaired_text == r" merapal %1 ke \N[1] ku sekarang!"
            assert by_uid["u_err"].status == "failed"
            assert secret_val not in (by_uid["u_err"].last_error or "")

    del u_long
    asyncio.run(_run())


def test_w5a_auto_repair_bounded_concurrency_and_batch_upsert(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lokarpg.translators.auto_repair import AutoRepairConfig, run_auto_repair_pass

    units = [
        TextUnit(
            unit_id=f"u_{i}",
            file_name="Map001.json",
            bucket="DIALOGUE",
            source_text=rf"Item {i} belongs to \N[1] right now.",
            location=f"Map001:ev1:{i}",
        )
        for i in range(6)
    ]
    parsed = _make_parsed(tmp_path, units)
    orig_tr = {u.unit_id: rf"Barang {i} milik \N[1]ku sekarang." for i, u in enumerate(units)}

    in_flight = 0
    max_in_flight = 0
    barrier_reached = asyncio.Event()

    class _ConcurrentTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            nonlocal in_flight, max_in_flight
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            if in_flight >= 3:
                barrier_reached.set()
            try:
                try:
                    await asyncio.wait_for(barrier_reached.wait(), timeout=0.25)
                except TimeoutError:
                    pass
                text = json.loads(request.content.decode("utf-8"))["messages"][-1]["content"]
                idx = next(i for i in range(6) if f"Item {i} " in text)
                return httpx.Response(
                    200,
                    json={
                        "choices": [
                            {
                                "finish_reason": "stop",
                                "message": {"content": rf"Barang {idx} milik \N[1] ku sekarang."},
                            }
                        ]
                    },
                )
            finally:
                in_flight -= 1

    upsert_calls = 0
    orig_upsert = TranslationCache.upsert_unit_repairs

    def _spy_upsert(self: TranslationCache, records: Any) -> int:
        nonlocal upsert_calls
        upsert_calls += 1
        return orig_upsert(self, records)

    monkeypatch.setattr(TranslationCache, "upsert_unit_repairs", _spy_upsert)

    async def _run() -> Any:
        with TranslationCache(tmp_path / "w5a_conc.db") as cache:
            _seed_mt_job(cache, "j-conc", parsed, orig_tr)
            async with AIClient(_oai_cfg(), transport=_ConcurrentTransport()) as client:
                return await run_auto_repair_pass(
                    parsed,
                    cache,
                    ai_client=client,
                    job_id="j-conc",
                    source_lang="en",
                    config=AutoRepairConfig(budget_ratio=1.0, concurrency=4),
                    force_no_lingua=True,
                )

    summary = asyncio.run(_run())
    assert summary.accepted == 6
    assert 2 <= max_in_flight <= 4
    assert upsert_calls < 6


def test_w5a_auto_repair_propagates_cancelled_error(tmp_path: Path) -> None:
    import pytest

    from lokarpg.translators.auto_repair import AutoRepairConfig, run_auto_repair_pass

    u = TextUnit(
        unit_id="u_c",
        file_name="Map001.json",
        bucket="DIALOGUE",
        source_text=r"Item belongs to \N[1] right now.",
        location="Map001:ev1:0",
    )
    parsed = _make_parsed(tmp_path, [u])
    orig_tr = {"u_c": r"Barang milik \N[1]ku sekarang."}

    class _SlowTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, _request: httpx.Request) -> httpx.Response:
            await asyncio.sleep(10.0)
            raise AssertionError("unreachable")

    async def _run() -> None:
        with TranslationCache(tmp_path / "w5a_cancel_prop.db") as cache:
            _seed_mt_job(cache, "j-cp", parsed, orig_tr)
            async with AIClient(_oai_cfg(), transport=_SlowTransport()) as client:
                task = asyncio.create_task(
                    run_auto_repair_pass(
                        parsed,
                        cache,
                        ai_client=client,
                        job_id="j-cp",
                        source_lang="en",
                        config=AutoRepairConfig(budget_ratio=1.0, concurrency=1),
                        force_no_lingua=True,
                    )
                )
                await asyncio.sleep(0.05)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task

    asyncio.run(_run())


def test_w5a_auto_repair_ja_qa_context_and_editor_exempt_terms(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both auto_repair and JobManager._get_editor_qa_context exclude translated glossary Actors."""
    import lokarpg.translators.auto_repair as ar_mod
    from lokarpg.core.models import (
        DatabaseTerms,
        GameStyleProfile,
        GlossaryTerm,
        PluginFlags,
        ProjectProfile,
    )
    from lokarpg.core.qa import build_script_leak_exempt_terms
    from lokarpg.web.job_manager import JobManager

    u_ja = TextUnit(
        unit_id="u_ja",
        file_name="Map001.json",
        bucket="DIALOGUE",
        source_text="勇者よ、行け。",
        location="Map001:ev1:0",
    )
    db = DatabaseTerms(terms_by_table={"Actors": ("勇者", "アリス")})
    profile = ProjectProfile(
        project_root=tmp_path,
        app_root=tmp_path,
        data_dir=tmp_path / "data",
        engine="mv",
        game_title="JATest",
        plugins=PluginFlags(),
        font=FontInfo(),
        database=db,
    )
    parsed = ParsedProject(profile=profile, units=(u_ja,), logic_scan=LogicScanReport())
    style = GameStyleProfile(
        genre_and_tone="Fantasy",
        glossary={
            "勇者": GlossaryTerm(target="Pahlawan", mode="translate", category="Actors"),
            "アリス": GlossaryTerm(target="アリス", mode="keep", category="Actors"),
        },
    )
    expected_exempt = build_script_leak_exempt_terms(db.terms_by_table, style, "ja")
    assert expected_exempt == ("アリス",)

    # 1. JobManager._get_editor_qa_context must exclude translated glossary Actor '勇者'.
    fake_job = type(
        "_FakeJob",
        (),
        {
            "workspace": type("_WS", (), {"profile": profile})(),
            "resolved_source_lang": "ja",
            "style_profile": style,
            "qa_context_cache": None,
        },
    )()
    qa_ctx, _ = JobManager._get_editor_qa_context(fake_job)  # type: ignore[arg-type]
    assert "勇者" not in (qa_ctx._script_leak_ordered_phrases or ())

    # 2. run_auto_repair_pass must pass a shared _QAContext (not None) to check_unit_qa.
    seen_ctx: list[object] = []
    orig_check = ar_mod.check_unit_qa

    def _spy_check(*args: Any, **kwargs: Any) -> Any:
        seen_ctx.append(kwargs.get("_qa_context"))
        return orig_check(*args, **kwargs)

    monkeypatch.setattr(ar_mod, "check_unit_qa", _spy_check)

    def _h_ja(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": "勇者!"}}]},
        )

    async def _run_ja() -> None:
        with TranslationCache(tmp_path / "w5a_ja.db") as cache:
            _seed_mt_job(cache, "j-ja", parsed, {"u_ja": "勇者よ、行け。"})
            async with AIClient(_oai_cfg(), transport=httpx.MockTransport(_h_ja)) as client:
                await ar_mod.run_auto_repair_pass(
                    parsed,
                    cache,
                    ai_client=client,
                    job_id="j-ja",
                    source_lang="ja",
                    style_profile=style,
                    config=ar_mod.AutoRepairConfig(budget_ratio=1.0, concurrency=1),
                    force_no_lingua=True,
                )

    asyncio.run(_run_ja())
    assert seen_ctx and seen_ctx[0] is not None
    assert "勇者" not in (seen_ctx[0]._script_leak_ordered_phrases or ())  # type: ignore[attr-defined]
