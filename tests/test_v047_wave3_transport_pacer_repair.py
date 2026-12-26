"""Behavioral TDD tests for LokaRPG v0.4.7 Wave 3 (Transport, Pacer, Auto-Repair & Web/CLI)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from pydantic import SecretStr

from lokarpg.core.cache import TranslationCache, build_cache_key, hash_source_text
from lokarpg.core.models import (
    BatchTranslationResult,
    CacheEntry,
    DatabaseTerms,
    FontInfo,
    GameStyleProfile,
    LogicScanReport,
    ParsedProject,
    PluginFlags,
    ProjectProfile,
    TextUnit,
    TranslatedItemResult,
    TranslationItem,
    UnitProgressRecord,
    UnitRepairRecord,
)
from lokarpg.core.qa import run_qa
from lokarpg.l10n.en_id.postedit import PostEditor
from lokarpg.translators._http import PinnedDNSTransport
from lokarpg.translators.ai_client import (
    AIClient,
    AIProviderConfig,
    KeyPoolState,
    clear_thinking_param_unsupported_cache,
    resolve_thinking_suppression,
)
from lokarpg.translators.auto_repair import (
    AutoRepairConfig,
    AutoRepairSummary,
    run_auto_repair_pass,
    select_repair_candidates,
)
from lokarpg.translators.base import TokenBucketPacer

# ---------------------------------------------------------------------------
# Task 1 — Speed #5: Reservation-based TokenBucketPacer
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_w3_pacer_acquire_releases_lock_during_sleep_and_reserves_slots() -> None:
    """Concurrent acquire() calls reserve staggered waits without holding _lock during sleep."""
    now = [0.0]
    started_waits: list[float] = []
    release_sleeps = asyncio.Event()
    two_sleeping = asyncio.Event()

    async def controllable_sleep(delay: float) -> None:
        started_waits.append(delay)
        if len(started_waits) >= 2:
            two_sleeping.set()
        await release_sleeps.wait()

    pacer = TokenBucketPacer(
        rpm=60.0,
        rpm_burst=1.0,
        sleep_fn=controllable_sleep,
        clock=lambda: now[0],
    )
    # Drain initial burst token.
    assert await pacer.acquire() == pytest.approx(0.0)

    t1 = asyncio.create_task(pacer.acquire())
    t2 = asyncio.create_task(pacer.acquire())
    # Both tasks must enter sleep_fn concurrently (proving _lock was released before sleep).
    await asyncio.wait_for(two_sleeping.wait(), timeout=1.0)
    assert sorted(round(w, 3) for w in started_waits) == [1.0, 2.0]

    release_sleeps.set()
    w1, w2 = await asyncio.gather(t1, t2)
    assert sorted([round(w1, 3), round(w2, 3)]) == [1.0, 2.0]


@pytest.mark.anyio
async def test_w3_pacer_acquire_cancel_and_cancel_event_refunds_reservation() -> None:
    """Cancelling a sleeping acquire (via task.cancel or cancel_event) refunds reserved tokens."""
    now = [0.0]
    entered = asyncio.Event()
    never = asyncio.Event()

    async def blocking_sleep(_delay: float) -> None:
        entered.set()
        await never.wait()

    pacer = TokenBucketPacer(
        rpm=60.0,
        tpm=1000.0,
        rpm_burst=1.0,
        sleep_fn=blocking_sleep,
        clock=lambda: now[0],
    )
    assert await pacer.acquire(estimated_tokens=1000) == pytest.approx(0.0)
    rpm_before = pacer._rpm_tokens
    tpm_before = pacer._tpm_tokens

    # 1. Cancel via cancel_event.
    cancel_ev = asyncio.Event()
    t_ev = asyncio.create_task(pacer.acquire(estimated_tokens=500, cancel_event=cancel_ev))
    await asyncio.wait_for(entered.wait(), timeout=1.0)
    cancel_ev.set()
    with pytest.raises(asyncio.CancelledError):
        await t_ev
    assert pacer._rpm_tokens == pytest.approx(rpm_before)
    assert pacer._tpm_tokens == pytest.approx(tpm_before)

    # 2. Cancel via task.cancel().
    entered.clear()
    t_can = asyncio.create_task(pacer.acquire(estimated_tokens=400))
    await asyncio.wait_for(entered.wait(), timeout=1.0)
    t_can.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t_can
    assert pacer._rpm_tokens == pytest.approx(rpm_before)
    assert pacer._tpm_tokens == pytest.approx(tpm_before)


def test_w3_pacer_reconcile_tokens_preserves_negative_reservations() -> None:
    """reconcile_tokens must preserve negative queued reservations instead of clamping to 0."""
    pacer = TokenBucketPacer(tpm=1000.0, clock=lambda: 0.0)
    pacer._tpm_tokens = -400.0
    pacer.reconcile_tokens(-100)  # refund 100 tokens
    assert pacer._tpm_tokens == pytest.approx(-300.0)
    pacer.reconcile_tokens(50)  # debit 50 tokens
    assert pacer._tpm_tokens == pytest.approx(-350.0)
    pacer.reconcile_tokens(-2000)  # cap at tpm_capacity
    assert pacer._tpm_tokens == pytest.approx(1000.0)

    # Non-negative balance still clamps at 0.0 on over-debit.
    pacer._tpm_tokens = 100.0
    pacer.reconcile_tokens(250)
    assert pacer._tpm_tokens == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# Task 2 — Speed #2, #5, #6: AIClient & Shared PinnedDNSTransport
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_w3_thinking_suppression_gemma4_and_openrouter_free_no_global_poison() -> None:
    """gemma-4 & openrouter/free enable suppression; 400 on openrouter/free is not cached."""
    clear_thinking_param_unsupported_cache()
    try:
        assert resolve_thinking_suppression("gemini", "gemma-4-31b-it") == (
            "generationConfig.thinkingConfig",
            {"thinkingLevel": "minimal"},
        )
        assert resolve_thinking_suppression("openrouter", "openrouter/free") == (
            "reasoning",
            {"enabled": False},
        )

        seen_reasoning: list[bool] = []
        call_idx = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal call_idx
            call_idx += 1
            body = json.loads(request.content.decode("utf-8"))
            seen_reasoning.append("reasoning" in body)
            if call_idx == 1:
                return httpx.Response(
                    400,
                    json={"error": {"message": "Unsupported parameter: reasoning.enabled"}},
                )
            return httpx.Response(
                200,
                json={"choices": [{"finish_reason": "stop", "message": {"content": "Halo"}}]},
            )

        cfg = AIProviderConfig(
            provider="openrouter",
            model_id="openrouter/free",
            api_key=SecretStr("sk-or-w3-test"),
        )
        async with AIClient(cfg, transport=httpx.MockTransport(handler)) as c1:
            res1 = await c1.complete(system_prompt="s", user_prompt="u", stage="translator")
            assert res1.text == "Halo"
            # Second call on the SAME client must still attempt reasoning suppression.
            res2 = await c1.complete(system_prompt="s", user_prompt="u", stage="translator")
            assert res2.text == "Halo"

        # New client instance must also still attempt reasoning suppression (no global poison).
        async with AIClient(cfg, transport=httpx.MockTransport(handler)) as c2:
            res3 = await c2.complete(system_prompt="s", user_prompt="u", stage="translator")
            assert res3.text == "Halo"

        # Call 1 had reasoning (400), call 2 stripped retry, call 3 & 4 sent reasoning again!
        assert seen_reasoning == [True, False, True, True]
    finally:
        clear_thinking_param_unsupported_cache()


@pytest.mark.anyio
async def test_w3_max_tokens_headroom_non_profiler_only() -> None:
    """Non-profiler structured translation gets conservative max_tokens; profiler stays uncapped."""
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": "{}"}}]},
        )

    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-4o-mini",
        base_url="https://api.example.com/v1",
        api_key=SecretStr("sk-w3-headroom"),
    )
    schema = {"type": "object", "properties": {"items": {"type": "array"}}}
    prompt = "Translate the following RPG Maker dialogue lines into Indonesian.\n" * 6

    async with AIClient(cfg, transport=httpx.MockTransport(handler)) as client:
        await client.complete(
            system_prompt="sys",
            user_prompt=prompt,
            stage="translator",
            json_schema=schema,
        )
        await client.complete(
            system_prompt="sys",
            user_prompt=prompt,
            stage="profiler",
            json_schema=schema,
        )

    assert len(bodies) == 2
    assert isinstance(bodies[0].get("max_tokens"), int)
    assert 1024 <= bodies[0]["max_tokens"] <= 8192
    assert "max_tokens" not in bodies[1]


@pytest.mark.anyio
async def test_w3_max_tokens_headroom_residual_thinking_gemini() -> None:
    """Gemini thinkingLevel='minimal' models receive wider maxOutputTokens headroom."""
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": "{}"}]}}]},
        )

    cfg = AIProviderConfig(
        provider="gemini",
        model_id="gemma-4-31b-it",
        api_key=SecretStr("AIzaWave3ThinkingTest"),
    )
    schema = {"type": "object", "properties": {"items": {"type": "array"}}}
    medium_prompt = "Translate RPG Maker dialogue carefully into Indonesian.\n" * 10
    large_prompt = "Translate RPG Maker dialogue carefully into Indonesian.\n" * 240

    async with AIClient(cfg, transport=httpx.MockTransport(handler)) as client:
        await client.complete(
            system_prompt="sys",
            user_prompt=medium_prompt,
            stage="translator",
            json_schema=schema,
        )
        await client.complete(
            system_prompt="sys",
            user_prompt=large_prompt,
            stage="translator",
            json_schema=schema,
        )

    assert len(bodies) == 2
    med_cap = bodies[0]["generationConfig"]["maxOutputTokens"]
    big_cap = bodies[1]["generationConfig"]["maxOutputTokens"]
    assert 2048 <= med_cap <= 16384
    assert 8192 < big_cap <= 16384


@pytest.mark.anyio
async def test_w3_transport_exc_retry_skips_pacer_and_key_pool_opt_in_rr() -> None:
    """Transport error retry skips double pacer.acquire(); KeyPoolState RR is opt-in."""

    class _CountingPacer(TokenBucketPacer):
        def __init__(self) -> None:
            super().__init__(rpm=60.0, tpm=5000.0, clock=lambda: 0.0)
            self.acquire_calls = 0

        async def acquire(
            self,
            estimated_tokens: int = 0,
            *,
            cancel_event: asyncio.Event | None = None,
        ) -> float:
            self.acquire_calls += 1
            return await super().acquire(estimated_tokens, cancel_event=cancel_event)

    attempts = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.ConnectTimeout("timed out")
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": "OK"}}]},
        )

    pacer = _CountingPacer()
    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-4o-mini",
        base_url="https://api.example.com/v1",
        api_key=SecretStr("sk-w3-retry"),
    )

    async def no_sleep(_d: float) -> None:
        return None

    async with AIClient(
        cfg,
        transport=httpx.MockTransport(handler),
        pacer=pacer,
        sleep_fn=no_sleep,
        rng=lambda: 0.0,
    ) as client:
        res = await client.complete(system_prompt="s", user_prompt="u", stage="translator")
        assert res.text == "OK"

    assert attempts == 2
    assert pacer.acquire_calls == 1

    # KeyPoolState sticky by default, round-robin when opt-in.
    pool_cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-4o-mini",
        base_url="https://api.example.com/v1",
        api_keys=(SecretStr("k1"), SecretStr("k2"), SecretStr("k3")),
    )
    sticky_pool = KeyPoolState(pool_cfg)
    assert [sticky_pool.select_slot().index for _ in range(3)] == [0, 0, 0]

    rr_pool = KeyPoolState(pool_cfg, round_robin=True)
    assert [rr_pool.select_slot().index for _ in range(4)] == [0, 1, 2, 0]


@pytest.mark.anyio
async def test_w3_shared_pinned_dns_transport_lifecycle_ttl_timeout_and_h2_guard() -> None:
    """PinnedDNSTransport supports shared=True, TTL=300s, h2 guard, and granular timeout."""
    default_tr = PinnedDNSTransport()
    assert default_tr._dns_ttl_seconds == pytest.approx(300.0)

    with patch("lokarpg.translators._http.importlib.util.find_spec", return_value=None):
        guarded_tr = PinnedDNSTransport(http2=True)
        assert guarded_tr._http2 is False

    closed_inner = 0

    class _FakeInner(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={"choices": [{"finish_reason": "stop", "message": {"content": "OK"}}]},
            )

        async def aclose(self) -> None:
            nonlocal closed_inner
            closed_inner += 1

    async def fake_resolver(_host: str, _port: int) -> list[Any]:
        return [(2, 1, 6, "", ("93.184.216.34", 443))]

    shared_tr = PinnedDNSTransport(
        shared=True,
        resolver=fake_resolver,
        transport_factory=_FakeInner,
    )
    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-4o-mini",
        base_url="https://api.example.com/v1",
        api_key=SecretStr("sk-w3-shared"),
    )
    assert isinstance(cfg.resolved_timeout(), float)

    async with AIClient(cfg, transport=shared_tr) as client:
        assert isinstance(client._client.timeout, httpx.Timeout)
        assert client._client.timeout.read == pytest.approx(cfg.resolved_timeout())
        assert client._client.timeout.connect is not None
        assert client._client.timeout.connect <= 10.0
        res = await client.complete(system_prompt="s", user_prompt="u", stage="translator")
        assert res.text == "OK"

    # Exiting AIClient context must NOT close inner transports when shared=True.
    assert closed_inner == 0
    await shared_tr.close_shared()
    assert closed_inner == 1


# ---------------------------------------------------------------------------
# Task 3 — Speed #1, P1-5 & Wave 4.2: auto_repair.py
# ---------------------------------------------------------------------------


def _make_parsed(tmp_path: Path, units: list[TextUnit], *, engine: str = "mz") -> ParsedProject:
    data_dir = tmp_path / ("www/data" if engine == "mv" else "data")
    data_dir.mkdir(parents=True, exist_ok=True)
    profile = ProjectProfile(
        project_root=tmp_path,
        app_root=tmp_path / "www" if engine == "mv" else tmp_path,
        data_dir=data_dir,
        engine=engine,  # type: ignore[arg-type]
        game_title="Wave3 Test",
        plugins=PluginFlags(),
        font=FontInfo(),
        database=DatabaseTerms(),
    )
    return ParsedProject(profile=profile, logic_scan=LogicScanReport(), units=tuple(units))


@pytest.mark.anyio
async def test_w3_auto_repair_skips_user_rejected_honors_post_editor_and_dedups_source(
    tmp_path: Path,
) -> None:
    """auto_repair skips user_rejected, uses passed post_editor, and dedups source+bucket."""
    u_rej = TextUnit(
        unit_id="u_rej",
        file_name="Map001.json",
        location="Map001:ev1:0",
        event_id="1",
        bucket="DIALOGUE",
        source_text="Hello \\N[1], welcome back!",
    )
    u_dup1 = TextUnit(
        unit_id="u_dup1",
        file_name="Map001.json",
        location="Map001:ev2:0",
        event_id="2",
        bucket="DIALOGUE",
        source_text="Brave knight \\N[2] stepped forward!",
    )
    u_dup2 = TextUnit(
        unit_id="u_dup2",
        file_name="Map002.json",
        location="Map002:ev3:0",
        event_id="3",
        bucket="DIALOGUE",
        source_text="Brave knight \\N[2] stepped forward!",
    )
    parsed = _make_parsed(tmp_path, [u_rej, u_dup1, u_dup2])
    db_path = tmp_path / "cache.sqlite"
    with TranslationCache(db_path) as cache:
        job_id = "job-w3-repair"
        cache.create_job(
            job_id=job_id,
            project_root=tmp_path,
            mode="ai",
            provider="openai_compat",
            model_id="gpt-4o-mini",
            config={},
            total_units=3,
        )
        # All 3 units have RED glued-escape QA flag (\N[x]ku).
        bad_translations = {
            "u_rej": r"Halo \N[1]ku, selamat datang kembali!",
            "u_dup1": r"Ksatria pemberani \N[2]ku melangkah maju!",
            "u_dup2": r"Ksatria pemberani \N[2]ku melangkah maju!",
        }
        entries: list[CacheEntry] = []
        progress: list[UnitProgressRecord] = []
        for u in parsed.units:
            k = build_cache_key(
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
                source_lang="en",
            )
            entries.append(
                CacheEntry(
                    cache_key=k,
                    source_hash=hash_source_text(u.source_text),
                    context_bucket=u.bucket,
                    speaker_id=u.speaker,
                    mode="ai",
                    provider="openai_compat",
                    model_id="gpt-4o-mini",
                    source_text=u.source_text,
                    translated_text=bad_translations[u.unit_id],
                    origin="ai_cerdas",
                    source_lang="en",
                )
            )
            progress.append(
                UnitProgressRecord(
                    job_id=job_id,
                    unit_id=u.unit_id,
                    file_name=u.file_name,
                    cache_key=k,
                    status="translated",
                )
            )
        cache.upsert_translations(entries)
        cache.register_job_units(job_id, progress)
        cache.mark_unit_progress(progress)

        # Mark u_rej as explicitly rejected by user (attempts=1 < max_attempts_per_unit=2).
        cache.upsert_unit_repairs(
            [
                UnitRepairRecord(
                    job_id=job_id,
                    unit_id="u_rej",
                    source_lang="en",
                    source_hash=hash_source_text(u_rej.source_text),
                    status="rejected",
                    origin_tier="mt",
                    original_text=bad_translations["u_rej"],
                    repaired_text=None,
                    attempts=1,
                    last_error="user_rejected",
                )
            ]
        )

        # Verify select_repair_candidates skips u_rej.
        qa_rep = run_qa(parsed, bad_translations, force_no_lingua=True, source_lang="en")
        cands = select_repair_candidates(
            parsed,
            cache,
            job_id=job_id,
            source_lang="en",
            qa_report=qa_rep,
            winner_tiers={u.unit_id: "mt" for u in parsed.units},
            config=AutoRepairConfig(budget_ratio=1.0, max_attempts_per_unit=2),
        )
        assert [c.unit.unit_id for c in cands] == ["u_dup1", "u_dup2"]

        llm_calls = 0

        def handler(_req: httpx.Request) -> httpx.Response:
            nonlocal llm_calls
            llm_calls += 1
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {"content": "Ksatria pemberani \\N[2] melangkah maju!"},
                        }
                    ]
                },
            )

        cfg = AIProviderConfig(
            provider="openai_compat",
            model_id="gpt-4o-mini",
            base_url="https://api.example.com/v1",
            api_key=SecretStr("sk-w3-ar"),
        )
        custom_pe = PostEditor(
            extra_replacements=({"pattern": "Ksatria", "replacement": "Kesatria"},),
            source_lang="en",
        )
        async with AIClient(cfg, transport=httpx.MockTransport(handler)) as client:
            summary = await run_auto_repair_pass(
                parsed,
                cache,
                ai_client=client,
                job_id=job_id,
                source_lang="en",
                config=AutoRepairConfig(budget_ratio=1.0, max_attempts_per_unit=2, concurrency=2),
                force_no_lingua=True,
                post_editor=custom_pe,
            )

        assert llm_calls == 1
        assert summary.accepted == 2
        assert summary.attempted == 2
        recs = cache.get_unit_repairs_batch(
            job_id,
            "en",
            [
                ("u_dup1", hash_source_text(u_dup1.source_text)),
                ("u_dup2", hash_source_text(u_dup2.source_text)),
            ],
        )
        assert recs[("u_dup1", hash_source_text(u_dup1.source_text))].repaired_text == (
            "Kesatria pemberani \\N[2] melangkah maju!"
        )
        assert recs[("u_dup2", hash_source_text(u_dup2.source_text))].repaired_text == (
            "Kesatria pemberani \\N[2] melangkah maju!"
        )


@pytest.mark.anyio
async def test_w3_auto_repair_dedup_key_separates_different_speakers(tmp_path: Path) -> None:
    """Identical (source_text, bucket) with different speakers must trigger separate LLM calls."""
    u_raja = TextUnit(
        unit_id="u_raja",
        file_name="Map001.json",
        location="Map001:ev1:0",
        event_id="1",
        speaker="Raja",
        bucket="DIALOGUE",
        source_text="Welcome back, \\N[1]!",
    )
    u_adik = TextUnit(
        unit_id="u_adik",
        file_name="Map001.json",
        location="Map001:ev2:0",
        event_id="2",
        speaker="Adik",
        bucket="DIALOGUE",
        source_text="Welcome back, \\N[1]!",
    )
    parsed = _make_parsed(tmp_path, [u_raja, u_adik])
    db_path = tmp_path / "cache_sp.sqlite"
    with TranslationCache(db_path) as cache:
        job_id = "job-w3-repair-sp"
        cache.create_job(
            job_id=job_id,
            project_root=tmp_path,
            mode="ai",
            provider="openai_compat",
            model_id="gpt-4o-mini",
            config={},
            total_units=2,
        )
        bad_text = r"Selamat datang \N[1]ku!"
        entries: list[CacheEntry] = []
        progress: list[UnitProgressRecord] = []
        for u in (u_raja, u_adik):
            k = build_cache_key(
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
                source_lang="en",
            )
            entries.append(
                CacheEntry(
                    cache_key=k,
                    source_hash=hash_source_text(u.source_text),
                    context_bucket=u.bucket,
                    speaker_id=u.speaker,
                    mode="ai",
                    provider="openai_compat",
                    model_id="gpt-4o-mini",
                    source_text=u.source_text,
                    translated_text=bad_text,
                    origin="ai_cerdas",
                    source_lang="en",
                )
            )
            progress.append(
                UnitProgressRecord(
                    job_id=job_id,
                    unit_id=u.unit_id,
                    file_name=u.file_name,
                    cache_key=k,
                    status="translated",
                )
            )
        cache.upsert_translations(entries)
        cache.register_job_units(job_id, progress)
        cache.mark_unit_progress(progress)

        llm_calls = 0

        replies = [
            "Selamat datang, \\N[1]!",
            "Selamat datang kembali, \\N[1]!",
        ]

        def handler(_req: httpx.Request) -> httpx.Response:
            nonlocal llm_calls
            llm_calls += 1
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {"content": replies[llm_calls - 1]},
                        }
                    ]
                },
            )

        cfg = AIProviderConfig(
            provider="openai_compat",
            model_id="gpt-4o-mini",
            base_url="https://api.example.com/v1",
            api_key=SecretStr("sk-w3-ar-sp"),
        )
        async with AIClient(cfg, transport=httpx.MockTransport(handler)) as client:
            summary = await run_auto_repair_pass(
                parsed,
                cache,
                ai_client=client,
                job_id=job_id,
                source_lang="en",
                config=AutoRepairConfig(budget_ratio=1.0, max_attempts_per_unit=2, concurrency=1),
                force_no_lingua=True,
            )

        assert llm_calls == 2
        assert summary.attempted == 2
        assert summary.accepted == 2


# ---------------------------------------------------------------------------
# Task 4 — Wave 1.3: Hybrid BATTLE_LOG Fallback + Atomic key_for_item Sync
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_w3_hybrid_battle_log_fallback_web_updates_key_only_when_not_quarantined(
    tmp_path: Path,
) -> None:
    """_hybrid_ai_worker rescues quarantined BATTLE_LOG via free_tr and syncs key on success."""
    from lokarpg.web.job_manager import (
        JobManager,
        _HybridBatchSync,
        _JobProgressState,
    )
    from lokarpg.web.security import CredentialStore

    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    (tmp_path / "game.rmmzproject").write_text("RPGMZ 1.8.0", encoding="utf-8")
    (data_dir / "System.json").write_text(
        json.dumps({"gameTitle": "BLTest", "locale": "ja_JP"}), encoding="utf-8"
    )
    (data_dir / "Skills.json").write_text(
        json.dumps(
            [
                None,
                {
                    "id": 1,
                    "name": "Fire",
                    "message1": "%1は火を放った！",
                    "message2": "%1は氷を放った！",
                },
            ]
        ),
        encoding="utf-8",
    )

    mgr = JobManager(credential_store=CredentialStore(keyring_backend=None))
    scan = await mgr.register_scan(project_path=tmp_path, source_lang="ja")
    ws = mgr._get_workspace(scan.scan_id)
    item_ok = TranslationItem(
        unit_id="bl_ok",
        source_text="%1は火を放った！",
        bucket="BATTLE_LOG",
        file_name="Skills.json",
    )
    item_bad = TranslationItem(
        unit_id="bl_bad",
        source_text="%1は氷を放った！",
        bucket="BATTLE_LOG",
        file_name="Skills.json",
    )

    class _StubAI:
        async def translate_batch(
            self, chunk: list[TranslationItem], **_kw: Any
        ) -> BatchTranslationResult:
            return BatchTranslationResult(
                results=tuple(
                    TranslatedItemResult(
                        unit_id=it.unit_id,
                        source_text=it.source_text,
                        translated_text=it.source_text,
                        origin="ai_cerdas",
                        quarantined=True,
                        qa_flags=("placeholder_mismatch",),
                    )
                    for it in chunk
                ),
                stats={"cache_hits": 0},
            )

    class _StubFree:
        def _build_key(self, item: TranslationItem, mode: str) -> str:
            return f"free-key:{mode}:{item.unit_id}"

        async def translate_batch(self, chunk: list[TranslationItem]) -> BatchTranslationResult:
            out: list[TranslatedItemResult] = []
            for it in chunk:
                if it.unit_id == "bl_ok":
                    out.append(
                        TranslatedItemResult(
                            unit_id=it.unit_id,
                            source_text=it.source_text,
                            translated_text="%1 melepaskan api!",
                            origin="draft_mt",
                            quarantined=False,
                        )
                    )
                else:
                    out.append(
                        TranslatedItemResult(
                            unit_id=it.unit_id,
                            source_text=it.source_text,
                            translated_text=it.source_text,
                            origin="draft_mt",
                            quarantined=True,
                            qa_flags=("placeholder_mismatch",),
                        )
                    )
            return BatchTranslationResult(results=tuple(out), stats={})

    job_id = "job-w3-bl-web"

    from lokarpg.core.models import JobSnapshot
    from lokarpg.web.job_manager import _ManagedJob

    snap = JobSnapshot(
        job_id=job_id,
        scan_id=scan.scan_id,
        project_root=str(ws.project_root),
        mode="hybrid",
        provider="openai_compat",
        model_id="gpt-4o-mini",
        status="running",
        total_units=2,
    )
    mjob = _ManagedJob(
        snapshot=snap,
        workspace=ws,
        mode="hybrid",
        provider="openai_compat",
        model_id="gpt-4o-mini",
        register=None,
        base_url=None,
        style_profile=None,
        artifact_dir=tmp_path / "out",
        free_engine="google_free",
        resolved_source_lang="ja",
    )
    mjob.pause_event.set()
    key_for_item = {"bl_ok": "ai-key:bl_ok", "bl_bad": "ai-key:bl_bad"}
    state = _JobProgressState(
        pending_units=[item_ok, item_bad],
    )
    sync = _HybridBatchSync(progress_lock=asyncio.Lock(), stop_event=asyncio.Event())

    with TranslationCache(ws.db_path) as cache:
        cache.create_job(
            job_id,
            ws.project_root,
            mode="hybrid",
            provider="openai_compat",
            model_id="gpt-4o-mini",
            total_units=2,
        )
        cache.register_job_units(
            job_id,
            [
                UnitProgressRecord(
                    job_id=job_id,
                    unit_id=it.unit_id,
                    file_name=it.file_name,
                    cache_key=key_for_item[it.unit_id],
                    status="pending",
                )
                for it in (item_ok, item_bad)
            ],
        )
        await mgr._hybrid_ai_worker(
            mjob,
            cache,
            _StubAI(),  # type: ignore[arg-type]
            [[item_ok, item_bad]],
            [item_ok, item_bad],
            state,
            sync,
            key_for_item,
            free_tr=_StubFree(),  # type: ignore[arg-type]
        )
        prog = cache.get_unit_progress_map(job_id)

    assert key_for_item["bl_ok"] == "free-key:free_html:bl_ok"
    assert key_for_item["bl_bad"] == "ai-key:bl_bad"
    assert prog["bl_ok"].status == "translated"
    assert prog["bl_ok"].cache_key == "free-key:free_html:bl_ok"
    assert prog["bl_bad"].status == "quarantined"
    assert prog["bl_bad"].cache_key == "ai-key:bl_bad"


def test_w3_hybrid_battle_log_fallback_cli_updates_key_only_when_not_quarantined(
    tmp_path: Path,
) -> None:
    """CLI hybrid rescues quarantined BATTLE_LOG via FreeGoogleTranslator and syncs key."""
    import argparse

    from lokarpg.cli import _run_translate_async
    from lokarpg.translators.free_google import FreeGoogleTranslator

    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    (tmp_path / "game.rmmzproject").write_text("RPGMZ 1.8.0", encoding="utf-8")
    (data_dir / "System.json").write_text(
        json.dumps({"gameTitle": "CliBLTest", "locale": "ja_JP"}), encoding="utf-8"
    )
    (data_dir / "Skills.json").write_text(
        json.dumps(
            [
                None,
                {
                    "id": 1,
                    "name": "ファイア",
                    "message1": "%1は特別な炎の魔法を詠唱した！",
                    "message2": "%1は禁断の氷の魔法を詠唱した！",
                },
            ]
        ),
        encoding="utf-8",
    )

    async def fake_profile_project(self: Any, _parsed: Any) -> GameStyleProfile:
        return GameStyleProfile(game_title="Test", genre_and_tone="Fantasy RPG")

    async def fake_ai_translate_batch(
        self: Any, chunk: list[TranslationItem], **_kw: Any
    ) -> BatchTranslationResult:
        out: list[TranslatedItemResult] = []
        for it in chunk:
            if it.bucket == "BATTLE_LOG":
                out.append(
                    TranslatedItemResult(
                        unit_id=it.unit_id,
                        source_text=it.source_text,
                        translated_text=it.source_text,
                        origin="ai_cerdas",
                        quarantined=True,
                        qa_flags=("placeholder_mismatch",),
                    )
                )
            else:
                out.append(
                    TranslatedItemResult(
                        unit_id=it.unit_id,
                        source_text=it.source_text,
                        translated_text=f"AI:{it.source_text}",
                        origin="ai_cerdas",
                        quarantined=False,
                    )
                )
        return BatchTranslationResult(results=tuple(out), stats={})

    free_keys_built: dict[str, str] = {}

    async def fake_free_translate_batch(
        self: FreeGoogleTranslator, chunk: list[TranslationItem], **_kw: Any
    ) -> BatchTranslationResult:
        out: list[TranslatedItemResult] = []
        for it in chunk:
            if "炎" in it.source_text:
                free_keys_built[it.unit_id] = self._build_key(it, "free_html")
                out.append(
                    TranslatedItemResult(
                        unit_id=it.unit_id,
                        source_text=it.source_text,
                        translated_text="%1 merapal sihir api khusus!",
                        origin="draft_mt",
                        quarantined=False,
                    )
                )
            elif "氷" in it.source_text:
                out.append(
                    TranslatedItemResult(
                        unit_id=it.unit_id,
                        source_text=it.source_text,
                        translated_text=it.source_text,
                        origin="draft_mt",
                        quarantined=True,
                        qa_flags=("placeholder_mismatch",),
                    )
                )
            else:
                out.append(
                    TranslatedItemResult(
                        unit_id=it.unit_id,
                        source_text=it.source_text,
                        translated_text=f"FREE:{it.source_text}",
                        origin="draft_mt",
                        quarantined=False,
                    )
                )
        return BatchTranslationResult(results=tuple(out), stats={})

    db_path = tmp_path / ".lokarpg" / "cache.db"
    args = argparse.Namespace(
        game_dir=str(tmp_path),
        db=str(db_path),
        profile=None,
        mode="hybrid",
        provider="openai_compat",
        model="gpt-4o-mini",
        base_url="https://api.example.com/v1",
        billing_tier="free",
        register="netral",
        source="ja",
        _source_explicit=True,
        resume=None,
        output=str(tmp_path / "out"),
        yes=True,
        force_source=True,
        no_auto_repair=True,
        no_lingua=True,
        quiet=True,
        verbose=False,
        no_color=True,
        no_progress=True,
        extra_params=None,
        temperature=0.2,
        fallback=[],
        glossary=None,
        qa_rules=None,
        jp_entity_mode="default",
        no_build=True,
    )
    with (
        patch("lokarpg.cli._resolve_api_keys", return_value=(SecretStr("sk-cli-bl"),)),
        patch(
            "lokarpg.translators.profiler.GameStyleProfiler.profile_project", fake_profile_project
        ),
        patch(
            "lokarpg.translators.ai_translator.AITranslator.translate_batch",
            fake_ai_translate_batch,
        ),
        patch(
            "lokarpg.translators.free_google.FreeGoogleTranslator.translate_batch",
            fake_free_translate_batch,
        ),
    ):
        rc = asyncio.run(
            _run_translate_async(
                args, transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={}))
            )
        )

    assert rc == 0
    assert len(free_keys_built) == 1
    rescued_uid, expected_free_key = next(iter(free_keys_built.items()))
    with TranslationCache(db_path) as cache:
        rows = cache._conn.execute("SELECT job_id FROM jobs").fetchall()
        assert rows
        prog = cache.get_unit_progress_map(str(rows[0][0]))
        assert prog[rescued_uid].status == "translated"
        assert prog[rescued_uid].cache_key == expected_free_key
        # Still-quarantined BATTLE_LOG must stay quarantined (key not overwritten by free).
        quarantined_recs = [r for r in prog.values() if r.status == "quarantined"]
        assert len(quarantined_recs) == 1
        assert quarantined_recs[0].cache_key != expected_free_key


# ---------------------------------------------------------------------------
# Task 5 — P1-7: source_lang_flipped Syncs cache_key in CLI
# ---------------------------------------------------------------------------


def test_w3_cli_source_lang_flipped_syncs_unit_keys(tmp_path: Path) -> None:
    """CLI --resume with flipped source_lang syncs stale cache_keys (and rebuilds if IDs differ)."""
    from lokarpg.cli import _run_translate_async

    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    (tmp_path / "game.rmmzproject").write_text("RPGMZ 1.8.0", encoding="utf-8")
    (data_dir / "System.json").write_text(
        json.dumps({"gameTitle": "FlipTest", "locale": "en_US"}), encoding="utf-8"
    )
    (data_dir / "Map001.json").write_text(
        json.dumps(
            {
                "displayName": "村",
                "events": [
                    None,
                    {
                        "id": 1,
                        "name": "EV001",
                        "pages": [
                            {"list": [{"code": 401, "indent": 0, "parameters": ["HPを回復する。"]}]}
                        ],
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    db_path = tmp_path / ".lokarpg" / "cache.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    job_id = "job-flip-cli"
    with TranslationCache(db_path) as cache:
        cache.create_job(
            job_id=job_id,
            project_root=tmp_path,
            mode="free_html",
            provider="",
            model_id="",
            config={"mode": "free", "source_lang": "en"},
            status="paused",
            total_units=1,
        )
        cache.register_job_units(
            job_id,
            [
                UnitProgressRecord(
                    job_id=job_id,
                    unit_id="stale_old_unit_id",
                    file_name="Items.json",
                    cache_key="stale-en-key",
                    status="translated",
                )
            ],
        )

    def fake_free_handler(request: httpx.Request) -> httpx.Response:
        q = request.url.params.get("q", "")
        return httpx.Response(200, json=[[[f"Terjemahan aman {len(q)}", q, None, None, 1]]])

    import argparse

    args = argparse.Namespace(
        game_dir=str(tmp_path),
        db=str(db_path),
        profile=None,
        mode="free",
        provider=None,
        model=None,
        base_url=None,
        billing_tier=None,
        register="netral",
        source="ja",
        _source_explicit=True,
        resume=job_id,
        output=str(tmp_path / "out"),
        yes=True,
        force_source=True,
        no_auto_repair=True,
        no_lingua=True,
        quiet=True,
        verbose=False,
        no_color=True,
        no_progress=True,
        extra_params=None,
        temperature=None,
        fallback=[],
        glossary=None,
        qa_rules=None,
        jp_entity_mode="default",
        no_build=True,
    )
    rc = asyncio.run(_run_translate_async(args, transport=httpx.MockTransport(fake_free_handler)))
    assert rc == 0

    with TranslationCache(db_path) as cache:
        prog = cache.get_unit_progress_map(job_id)
        assert "stale_old_unit_id" not in prog
        assert len(prog) >= 1
        for rec in prog.values():
            assert rec.cache_key != "stale-en-key"


# ---------------------------------------------------------------------------
# Task 6 — P1-9: ChromeBridgeTranslator Wiring in JobManager
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_w3_job_manager_passes_unlocked_actors_and_jp_entity_mode_to_chrome_bridge(
    tmp_path: Path,
) -> None:
    """JobManager forwards unlocked_actor_terms & jp_entity_mode to ChromeBridgeTranslator."""
    from lokarpg.translators.chrome_bridge import ChromeBridgeTranslator
    from lokarpg.web.job_manager import JobManager
    from lokarpg.web.security import CredentialStore

    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    (tmp_path / "game.rmmzproject").write_text("RPGMZ 1.8.0", encoding="utf-8")
    (data_dir / "System.json").write_text(
        json.dumps({"gameTitle": "BridgeTest", "locale": "ja_JP"}), encoding="utf-8"
    )
    (data_dir / "Actors.json").write_text(
        json.dumps([None, {"id": 1, "name": "すずみん", "nickname": "", "profile": ""}]),
        encoding="utf-8",
    )
    (data_dir / "Items.json").write_text(
        json.dumps([None, {"id": 1, "name": "鍵", "description": "古い鍵。"}]),
        encoding="utf-8",
    )

    captured_kwargs: dict[str, Any] = {}
    orig_init = ChromeBridgeTranslator.__init__

    def spy_init(self: ChromeBridgeTranslator, *args: Any, **kwargs: Any) -> None:
        captured_kwargs.update(kwargs)
        orig_init(self, *args, **kwargs)

    async def fake_translate_batch(
        self: ChromeBridgeTranslator, items: list[TranslationItem]
    ) -> BatchTranslationResult:
        return BatchTranslationResult(
            results=tuple(
                TranslatedItemResult(
                    unit_id=it.unit_id,
                    source_text=it.source_text,
                    translated_text=f"ID:{it.source_text}",
                    origin="draft_mt",
                )
                for it in items
            ),
            stats={},
        )

    mgr = JobManager(credential_store=CredentialStore(keyring_backend=None))
    scan = await mgr.register_scan(project_path=tmp_path, source_lang="ja")
    with (
        patch.object(ChromeBridgeTranslator, "__init__", spy_init),
        patch.object(ChromeBridgeTranslator, "translate_batch", fake_translate_batch),
    ):
        snap = await mgr.start_job(
            scan_id=scan.scan_id,
            mode="free",
            free_engine="chrome_builtin",
            source_lang="ja",
            jp_entity_mode="keep_original",
            auto_repair=False,
        )
        # Wait for job completion.
        for _ in range(100):
            cur = mgr.get_snapshot(snap.job_id)
            if cur.status in ("completed", "failed", "cancelled"):
                break
            await asyncio.sleep(0.05)

    assert "unlocked_actor_terms" in captured_kwargs
    assert captured_kwargs.get("jp_entity_mode") == "keep_original"


# ---------------------------------------------------------------------------
# Task 7 — Wave 4.2 Backend: POST /api/jobs/{job_id}/units/{unit_id}/repair
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_w3_editor_reject_repair_route_and_blocks_re_repair(tmp_path: Path) -> None:
    """POST .../repair reject persists user_rejected, reverts to MT, marks dirty, blocks repair."""
    from lokarpg.web.job_manager import JobManager
    from lokarpg.web.security import CredentialStore
    from lokarpg.web.server import create_app

    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    (tmp_path / "game.rmmzproject").write_text("RPGMZ 1.8.0", encoding="utf-8")
    (data_dir / "System.json").write_text(
        json.dumps({"gameTitle": "RejectRoute", "locale": "en_US"}), encoding="utf-8"
    )
    (data_dir / "Map001.json").write_text(
        json.dumps(
            {
                "displayName": "Town",
                "events": [
                    None,
                    {
                        "id": 1,
                        "name": "EV001",
                        "pages": [
                            {
                                "list": [
                                    {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2, ""]},
                                    {
                                        "code": 401,
                                        "indent": 0,
                                        "parameters": ["Restores \\N[1] HP."],
                                    },
                                ]
                            }
                        ],
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    mgr = JobManager(credential_store=CredentialStore(keyring_backend=None))
    scan = await mgr.register_scan(project_path=tmp_path, source_lang="en")
    ws = mgr._get_workspace(scan.scan_id)
    target_unit = next(u for u in ws.parsed.units if "\\N[1]" in u.source_text)

    job_id = "job-w3-reject"
    mt_text = "Memulihkan HP."
    repaired_text = "Memulihkan HP \\N[1]."

    with TranslationCache(ws.db_path) as cache:
        cache.create_job(
            job_id,
            ws.project_root,
            mode="ai",
            provider="openai_compat",
            model_id="gpt-4o-mini",
            status="completed",
            total_units=len(ws.parsed.units),
        )
        key = build_cache_key(
            mode="ai",
            provider="openai_compat",
            model_id="gpt-4o-mini",
            prompt_ver="v1",
            glossary_hash="none",
            pronoun_matrix_hash="none",
            style_guide_hash="none",
            speaker_id=target_unit.speaker,
            context_bucket=target_unit.bucket,
            normalized_source=target_unit.source_text,
            source_lang="en",
        )
        cache.upsert_translations(
            [
                CacheEntry(
                    cache_key=key,
                    source_hash=hash_source_text(target_unit.source_text),
                    context_bucket=target_unit.bucket,
                    speaker_id=target_unit.speaker,
                    mode="ai",
                    provider="openai_compat",
                    model_id="gpt-4o-mini",
                    source_text=target_unit.source_text,
                    translated_text=mt_text,
                    origin="ai_cerdas",
                    source_lang="en",
                )
            ]
        )
        cache.register_job_units(
            job_id,
            [
                UnitProgressRecord(
                    job_id=job_id,
                    unit_id=target_unit.unit_id,
                    file_name=target_unit.file_name,
                    cache_key=key,
                    status="translated",
                )
            ],
        )
        cache.mark_unit_progress(
            [
                UnitProgressRecord(
                    job_id=job_id,
                    unit_id=target_unit.unit_id,
                    file_name=target_unit.file_name,
                    cache_key=key,
                    status="translated",
                )
            ]
        )
        cache.upsert_unit_repairs(
            [
                UnitRepairRecord(
                    job_id=job_id,
                    unit_id=target_unit.unit_id,
                    source_lang="en",
                    source_hash=hash_source_text(target_unit.source_text),
                    status="accepted",
                    origin_tier="mt",
                    original_text=mt_text,
                    repaired_text=repaired_text,
                    qa_flags_before=("placeholder_mismatch",),
                    qa_flags_after=(),
                    provider="openai_compat",
                    model="gpt-4o-mini",
                    attempts=1,
                )
            ]
        )

    from lokarpg.core.models import JobSnapshot
    from lokarpg.web.job_manager import _ManagedJob

    mjob = _ManagedJob(
        snapshot=JobSnapshot(
            job_id=job_id,
            scan_id=scan.scan_id,
            project_root=str(ws.project_root),
            mode="ai",
            provider="openai_compat",
            model_id="gpt-4o-mini",
            status="completed",
            total_units=len(ws.parsed.units),
        ),
        workspace=ws,
        mode="ai",
        provider="openai_compat",
        model_id="gpt-4o-mini",
        register=None,
        base_url=None,
        style_profile=None,
        artifact_dir=tmp_path / "out",
        resolved_source_lang="en",
    )
    mgr._jobs[job_id] = mjob

    token = "tok-w3-reject-test"
    app = create_app(job_manager=mgr, session_token=token)
    headers = {"X-Local-Token": token, "Origin": "http://127.0.0.1:18470"}
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18470") as client:
        resp = await client.post(
            f"/api/jobs/{job_id}/units/{target_unit.unit_id}/repair",
            json={"action": "reject"},
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        payload = resp.json()
        assert payload["artifacts_dirty"] is True
        assert payload["unit"]["unit_id"] == target_unit.unit_id
        assert payload["unit"]["source_tier"] == "mt"
        assert payload["unit"]["translated_text"] == mt_text

        # Second reject on already user_rejected unit must be idempotent (no DB write, no dirty).
        mjob.snapshot = mjob.snapshot.model_copy(update={"artifacts_dirty": False})
        upsert_calls = 0
        orig_upsert = TranslationCache.upsert_unit_repairs

        def _spy_upsert(self: TranslationCache, records: Any) -> int:
            nonlocal upsert_calls
            upsert_calls += 1
            return orig_upsert(self, records)

        with patch.object(TranslationCache, "upsert_unit_repairs", _spy_upsert):
            resp2 = await client.post(
                f"/api/jobs/{job_id}/units/{target_unit.unit_id}/repair",
                json={"action": "reject"},
                headers=headers,
            )
        assert resp2.status_code == 200, resp2.text
        payload2 = resp2.json()
        assert payload2["artifacts_dirty"] is False
        assert upsert_calls == 0

    with TranslationCache(ws.db_path) as cache:
        recs = cache.get_unit_repairs_batch(
            job_id, "en", [(target_unit.unit_id, hash_source_text(target_unit.source_text))]
        )
        rec = recs[(target_unit.unit_id, hash_source_text(target_unit.source_text))]
        assert rec.status == "rejected"
        assert rec.repaired_text is None
        assert rec.last_error == "user_rejected"

        # Subsequent select_repair_candidates must skip this user-rejected unit.
        qa_rep = run_qa(
            ws.parsed,
            {target_unit.unit_id: mt_text},
            force_no_lingua=True,
            source_lang="en",
        )
        cands = select_repair_candidates(
            ws.parsed,
            cache,
            job_id=job_id,
            source_lang="en",
            qa_report=qa_rep,
            winner_tiers={target_unit.unit_id: "mt"},
            config=AutoRepairConfig(max_attempts_per_unit=3),
        )
        assert all(c.unit.unit_id != target_unit.unit_id for c in cands)


# ---------------------------------------------------------------------------
# Task 7 — Speed #1 & P1-5: JobManager & CLI Auto-Repair Wiring + Shared Transport
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_w3_job_manager_wires_repair_telemetry_post_editor_and_shared_transport(
    tmp_path: Path,
) -> None:
    """JobManager wires telemetry + post_editor to Stage 3 and shares PinnedDNSTransport."""
    from lokarpg.web.job_manager import JobManager
    from lokarpg.web.security import CredentialStore

    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    (tmp_path / "game.rmmzproject").write_text("RPGMZ 1.8.0", encoding="utf-8")
    (data_dir / "System.json").write_text(
        json.dumps({"gameTitle": "SharedTr", "locale": "en_US"}), encoding="utf-8"
    )
    (data_dir / "Map001.json").write_text(
        json.dumps(
            {
                "displayName": "Armory",
                "events": [
                    None,
                    {
                        "id": 1,
                        "name": "EV001",
                        "pages": [
                            {"list": [{"code": 401, "indent": 0, "parameters": ["A sharp sword."]}]}
                        ],
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    seen_transports: list[Any] = []
    seen_repair_kwargs: dict[str, Any] = {}
    seen_repair_client_telemetry: list[Any] = []

    orig_ai_init = AIClient.__init__

    def spy_ai_init(self: AIClient, *args: Any, **kwargs: Any) -> None:
        seen_transports.append(kwargs.get("transport"))
        orig_ai_init(self, *args, **kwargs)

    async def fake_profile_project(self: Any, _parsed: Any) -> GameStyleProfile:
        return GameStyleProfile(game_title="Test", genre_and_tone="Fantasy RPG")

    async def fake_ai_translate_batch(
        self: Any, chunk: list[TranslationItem], **_kw: Any
    ) -> BatchTranslationResult:
        return BatchTranslationResult(
            results=tuple(
                TranslatedItemResult(
                    unit_id=it.unit_id,
                    source_text=it.source_text,
                    translated_text=f"ID:{it.source_text}",
                    origin="ai_cerdas",
                )
                for it in chunk
            ),
            stats={"cache_hits": 0},
        )

    async def fake_auto_repair(*args: Any, **kwargs: Any) -> AutoRepairSummary:
        seen_repair_kwargs.update(kwargs)
        repair_client = kwargs.get("ai_client")
        if repair_client is not None:
            seen_repair_client_telemetry.append(repair_client.telemetry)
        return AutoRepairSummary(enabled=True, eligible=1, budget=1, attempted=1, accepted=1)

    mgr = JobManager(credential_store=CredentialStore(keyring_backend=None))
    mgr.credential_store.set_key("openai_compat", "sk-w3-job-shared")
    scan = await mgr.register_scan(project_path=tmp_path, source_lang="en")
    rules_yaml = 'replacements:\n  - pattern: "Pedang"\n    replacement: "Bilah"\n'
    with (
        patch.object(AIClient, "__init__", spy_ai_init),
        patch(
            "lokarpg.translators.profiler.GameStyleProfiler.profile_project", fake_profile_project
        ),
        patch(
            "lokarpg.translators.ai_translator.AITranslator.translate_batch",
            fake_ai_translate_batch,
        ),
        patch("lokarpg.translators.auto_repair.run_auto_repair_pass", fake_auto_repair),
    ):
        snap = await mgr.start_job(
            scan_id=scan.scan_id,
            mode="ai",
            provider="openai_compat",
            model_id="gpt-4o-mini",
            base_url="https://api.example.com/v1",
            source_lang="en",
            register="formal",
            custom_qa_rules_yaml=rules_yaml,
            auto_repair=True,
        )
        for _ in range(100):
            cur = mgr.get_snapshot(snap.job_id)
            if cur.status in ("completed", "failed", "cancelled"):
                break
            await asyncio.sleep(0.05)

    mjob = mgr._jobs[snap.job_id]
    assert mjob.snapshot.status == "completed", mjob.snapshot.error
    # All stages (Stage 1, Stage 2, Stage 3) share one PinnedDNSTransport(shared=True).
    assert len(seen_transports) >= 2
    first_tr = seen_transports[0]
    assert isinstance(first_tr, PinnedDNSTransport)
    assert first_tr._shared is True
    assert all(tr is first_tr for tr in seen_transports)

    # Stage 3 AIClient received job telemetry; run_auto_repair_pass got configured post_editor.
    assert seen_repair_client_telemetry == [mjob.telemetry.ai_telemetry]
    pe = seen_repair_kwargs.get("post_editor")
    assert isinstance(pe, PostEditor)
    assert pe.default_register == "formal"
    assert pe.postedit("Pedang tajam", bucket="DIALOGUE") == "Bilah tajam"


def test_w3_cli_auto_repair_passes_post_editor_and_logs_summary(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """CLI captures AutoRepairSummary, passes configured post_editor, and logs non-zero summary."""
    import argparse

    from lokarpg.cli import _run_translate_async

    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    (tmp_path / "game.rmmzproject").write_text("RPGMZ 1.8.0", encoding="utf-8")
    (data_dir / "System.json").write_text(
        json.dumps({"gameTitle": "CliRepair", "locale": "en_US"}), encoding="utf-8"
    )
    (data_dir / "Map001.json").write_text(
        json.dumps(
            {
                "displayName": "Armory",
                "events": [
                    None,
                    {
                        "id": 1,
                        "name": "EV001",
                        "pages": [
                            {"list": [{"code": 401, "indent": 0, "parameters": ["A sharp sword."]}]}
                        ],
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    captured: dict[str, Any] = {}

    async def fake_profile_project(self: Any, _parsed: Any) -> GameStyleProfile:
        return GameStyleProfile(game_title="Test", genre_and_tone="Fantasy RPG")

    async def fake_ai_translate_batch(
        self: Any, chunk: list[TranslationItem], **_kw: Any
    ) -> BatchTranslationResult:
        return BatchTranslationResult(
            results=tuple(
                TranslatedItemResult(
                    unit_id=it.unit_id,
                    source_text=it.source_text,
                    translated_text=f"ID:{it.source_text}",
                    origin="ai_cerdas",
                )
                for it in chunk
            ),
            stats={"cache_hits": 0},
        )

    async def fake_auto_repair(*args: Any, **kwargs: Any) -> AutoRepairSummary:
        captured.update(kwargs)
        return AutoRepairSummary(
            enabled=True, eligible=2, budget=2, attempted=2, accepted=1, rejected=1
        )

    args = argparse.Namespace(
        game_dir=str(tmp_path),
        db=str(tmp_path / ".lokarpg" / "cache.db"),
        profile=None,
        mode="ai",
        provider="openai_compat",
        model="gpt-4o-mini",
        base_url="https://api.example.com/v1",
        billing_tier="free",
        register="formal",
        source="en",
        _source_explicit=True,
        resume=None,
        output=str(tmp_path / "out"),
        yes=True,
        force_source=True,
        no_auto_repair=False,
        no_lingua=True,
        quiet=False,
        verbose=False,
        no_color=True,
        no_progress=True,
        extra_params=None,
        temperature=0.2,
        fallback=[],
        glossary=None,
        qa_rules=None,
        jp_entity_mode="default",
        no_build=True,
    )
    with (
        patch("lokarpg.cli._resolve_api_keys", return_value=(SecretStr("sk-cli-w3"),)),
        patch(
            "lokarpg.translators.profiler.GameStyleProfiler.profile_project", fake_profile_project
        ),
        patch(
            "lokarpg.translators.ai_translator.AITranslator.translate_batch",
            fake_ai_translate_batch,
        ),
        patch("lokarpg.translators.auto_repair.run_auto_repair_pass", fake_auto_repair),
    ):
        rc = asyncio.run(
            _run_translate_async(
                args, transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={}))
            )
        )

    assert rc == 0
    pe = captured.get("post_editor")
    assert isinstance(pe, PostEditor)
    assert pe.default_register == "formal"
    out = capsys.readouterr()
    combined = out.out + out.err
    assert "Auto-repair QA: 1 diterima / 2 dicoba" in combined
