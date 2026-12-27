"""Regression suite for v0.4.1 Wave 6 translators, cache, AI client, CLI, and security."""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import sqlite3
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from pydantic import SecretStr

from lokarpg.core.cache import TranslationCache, build_cache_key, hash_source_text
from lokarpg.core.models import (
    CacheEntry,
    GameStyleProfile,
    JobSnapshot,
    TranslationItem,
)
from lokarpg.translators.ai_client import AIClient, AIProviderConfig, count_tokens_estimate
from lokarpg.translators.ai_translator import AITranslator
from lokarpg.translators.base import BatchTranslationResult, CircuitBreaker
from lokarpg.translators.free_google import FreeGoogleTranslator
from lokarpg.web.job_manager import JobManager, _JobTelemetry
from lokarpg.web.security import UnsafeArchiveError, _validate_zip_member_path


def _instant_clock_and_sleep() -> tuple[list[float], Any, Any]:
    now = 0.0
    sleeps: list[float] = []

    def clock() -> float:
        return now

    async def sleep_fn(delay: float) -> None:
        nonlocal now
        sleeps.append(delay)
        now += max(0.0, delay)

    return sleeps, clock, sleep_fn


def test_en3_connect_error_opens_circuit_breaker_without_gtx_fallback() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        host = "clients5" if request.url.host == "clients5.google.com" else "gtx"
        calls.append(host)
        raise httpx.ConnectError("network down", request=request)

    _, clock, sleep_fn = _instant_clock_and_sleep()
    breaker = CircuitBreaker(
        failure_threshold=1,
        cooldown_seconds=30.0,
        jitter_ratio=0.0,
        clock=clock,
        rng=lambda: 0.0,
    )
    items = [
        TranslationItem(unit_id=f"u{i}", source_text=f"Sentence {i}.", bucket="DIALOGUE")
        for i in range(5)
    ]

    async def run() -> BatchTranslationResult:
        async with FreeGoogleTranslator(
            transport=httpx.MockTransport(handler),
            circuit_breaker=breaker,
            sleep_fn=sleep_fn,
            clock=clock,
            max_batch_items=5,
        ) as tr:
            return await tr.translate_batch(items)

    res = asyncio.run(run())
    assert breaker.state == "open"
    assert "gtx" not in calls
    assert all(r.quarantined is True for r in res.results)


def test_en4_human_edit_tm_beats_exact_key_non_human_cache(tmp_path: Path) -> None:
    db_path = tmp_path / "en4.db"
    cache = TranslationCache(db_path)
    src = "Follow me into the forest."
    src_hash = hash_source_text(src)

    # Human edit saved under another speaker/run (TM hit).
    cache.upsert_translations(
        [
            CacheEntry(
                cache_key="human-other-run",
                source_hash=src_hash,
                context_bucket="DIALOGUE",
                speaker_id="OtherSpeaker",
                mode="free",
                provider="google_free",
                model_id="clients5+gtx",
                source_text=src,
                translated_text="Ikuti aku ke hutan (human).",
                origin="human_edit",
            )
        ]
    )

    def free_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=["Ikuti saya ke hutan (mt)."])

    # Exact-key draft_mt exists for FreeGoogleTranslator.
    item = TranslationItem(unit_id="u1", source_text=src, bucket="DIALOGUE", speaker="Hero")
    free_exact_key = build_cache_key(
        mode="free",
        provider="google_free",
        model_id="clients5+gtx",
        prompt_ver="v1",
        glossary_hash="none",
        pronoun_matrix_hash="none",
        style_guide_hash="none",
        speaker_id="Hero",
        context_bucket="DIALOGUE",
        normalized_source=src,
    )
    cache.upsert_translations(
        [
            CacheEntry(
                cache_key=free_exact_key,
                source_hash=src_hash,
                context_bucket="DIALOGUE",
                speaker_id="Hero",
                mode="free",
                provider="google_free",
                model_id="clients5+gtx",
                source_text=src,
                translated_text="Draf MT lama.",
                origin="draft_mt",
            )
        ]
    )

    async def run_free() -> BatchTranslationResult:
        async with FreeGoogleTranslator(
            transport=httpx.MockTransport(free_handler), cache=cache
        ) as tr:
            return await tr.translate_batch([item])

    free_res = asyncio.run(run_free())
    assert free_res.results[0].origin == "human_edit"
    assert free_res.results[0].translated_text == "Ikuti aku ke hutan (human)."

    # Exact-key ai_cerdas exists for AITranslator.
    style = GameStyleProfile(genre_and_tone="Fantasy")
    cfg = AIProviderConfig(
        provider="openrouter",
        model_id="google/gemini-2.5-flash-lite",
        api_key=SecretStr("sk-or-test-key-0123456789"),
        output_format="json_schema",
    )
    ai_exact_key = build_cache_key(
        mode="ai_cerdas",
        provider="openrouter",
        model_id="google/gemini-2.5-flash-lite",
        prompt_ver="v1",
        glossary_hash=style.glossary_hash(),
        pronoun_matrix_hash=style.pronoun_matrix_hash(),
        style_guide_hash=style.style_guide_hash(),
        speaker_id="Hero",
        context_bucket="DIALOGUE",
        normalized_source=src,
    )
    cache.upsert_translations(
        [
            CacheEntry(
                cache_key=ai_exact_key,
                source_hash=src_hash,
                context_bucket="DIALOGUE",
                speaker_id="Hero",
                mode="ai_cerdas",
                provider="openrouter",
                model_id="google/gemini-2.5-flash-lite",
                source_text=src,
                translated_text="Draf AI lama.",
                origin="ai_cerdas",
            )
        ]
    )

    def ai_handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("HTTP should not be called on TM/cache hit")

    async def run_ai() -> BatchTranslationResult:
        async with AITranslator(
            cfg,
            style_profile=style,
            cache=cache,
            transport=httpx.MockTransport(ai_handler),
        ) as tr:
            return await tr.translate_batch([item])

    ai_res = asyncio.run(run_ai())
    assert ai_res.results[0].origin == "human_edit"
    assert ai_res.results[0].translated_text == "Ikuti aku ke hutan (human)."
    cache.close()


def test_en6_free_google_dedups_tier2_and_tier3_requests() -> None:
    tier2_queries: list[str] = []
    tier3_queries: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        fmt = request.url.params.get("format", "html")
        form = parse_qs(request.content.decode("utf-8"))
        queries = form["q"]
        if fmt == "html":
            # Corrupt tag so Tier 1 fails validation and forces Tier 2 fallback.
            return httpx.Response(200, json=["Halo dunia tanpa tag" for _ in queries])
        # Plain text: distinguish Tier 2 vs Tier 3 segment calls.
        if any("ZXC" in q or "00" in q for q in queries):
            tier2_queries.extend(queries)
            return httpx.Response(200, json=[q.replace("Hello", "Halo") for q in queries])
        tier3_queries.extend(queries)
        return httpx.Response(200, json=[q.replace("Hello", "Halo") for q in queries])

    items = [
        TranslationItem(
            unit_id=f"u{i}",
            source_text=r"\C[2]Hello\C[0] friend!" if i < 2 else r"  \C[2]Hello\C[0] friend!  ",
            bucket="DIALOGUE",
            speaker="Hero",
        )
        for i in range(4)
    ]

    async def run() -> BatchTranslationResult:
        async with FreeGoogleTranslator(
            transport=httpx.MockTransport(handler), max_batch_items=8
        ) as tr:
            return await tr.translate_batch(items)

    res = asyncio.run(run())
    # All 4 units share 1 dedup group (normalized body `\C[2]Hello\C[0] friend!`):
    # only 1 Tier 2 query.
    assert len(tier2_queries) == 1
    assert all(not r.quarantined for r in res.results)
    assert res.results[0].translated_text.startswith(r"\C[2]")
    assert res.results[2].translated_text.startswith("  ")
    assert res.results[2].translated_text.endswith("  ")

    # Force Tier 3 across 4 duplicate-body items and assert 1 call per segment, not 4x.
    t3_seen: list[str] = []

    def t3_handler(request: httpx.Request) -> httpx.Response:
        fmt = request.url.params.get("format", "html")
        form = parse_qs(request.content.decode("utf-8"))
        queries = form["q"]
        if fmt == "html":
            return httpx.Response(200, json=["rusak tanpa tag" for _ in queries])
        if any("ZXC" in q or "00" in q for q in queries):
            return httpx.Response(200, json=["rusak tanpa token" for _ in queries])
        t3_seen.extend(queries)
        return httpx.Response(
            200,
            json=[q.replace("Hello", "Halo").replace("friend", "teman") for q in queries],
        )

    async def run_t3() -> BatchTranslationResult:
        async with FreeGoogleTranslator(
            transport=httpx.MockTransport(t3_handler), max_batch_items=8
        ) as tr:
            return await tr.translate_batch(items)

    t3_res = asyncio.run(run_t3())
    assert len(t3_seen) == 2  # ['Hello', 'friend!'] once for the shared dedup group
    assert all(not r.quarantined for r in t3_res.results)
    assert t3_res.results[2].translated_text.startswith("  ")
    assert t3_res.results[2].translated_text.endswith("  ")


def test_jp7_cache_migrates_source_lang_isolates_tm_and_keeps_query_plans(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy_cache.db"
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        conn.executescript(
            """
            CREATE TABLE translations (
                cache_key TEXT PRIMARY KEY,
                source_hash TEXT NOT NULL,
                context_bucket TEXT NOT NULL,
                speaker_id TEXT NOT NULL,
                mode TEXT NOT NULL,
                provider TEXT NOT NULL,
                model_id TEXT NOT NULL,
                source_text TEXT NOT NULL,
                translated_text TEXT NOT NULL,
                origin TEXT NOT NULL CHECK(origin IN ('draft_mt', 'ai_cerdas', 'human_edit')),
                qa_flags TEXT NOT NULL DEFAULT '[]',
                updated_at TEXT NOT NULL
            );
            CREATE INDEX idx_translations_tm
                ON translations (source_hash, context_bucket, origin);
            CREATE INDEX idx_translations_non_human
                ON translations (origin, source_hash, context_bucket, translated_text)
                WHERE origin != 'human_edit';
            INSERT INTO translations VALUES (
                'old-en-key', 'h_light', 'UI_MENU', 'NARRATOR', 'free', 'google_free',
                'clients5+gtx', 'Light', 'Cahaya', 'human_edit', '[]', '2026-01-01T00:00:00Z'
            );
            """
        )
        conn.commit()

    cache = TranslationCache(db_path)
    cols = {row[1] for row in cache._conn.execute("PRAGMA table_info(translations)").fetchall()}
    assert "source_lang" in cols

    en_hash = hash_source_text("Light")
    cache.upsert_translations(
        [
            CacheEntry(
                cache_key="en-light",
                source_hash=en_hash,
                context_bucket="UI_MENU",
                speaker_id="NARRATOR",
                mode="free",
                provider="google_free",
                model_id="clients5+gtx",
                source_text="Light",
                translated_text="Cahaya EN",
                origin="human_edit",
                source_lang="en",
            )
        ]
    )
    hit = cache.lookup_human_tm(en_hash, "UI_MENU", source_lang="en")
    assert hit is not None
    assert hit.translated_text == "Cahaya EN"
    assert cache.lookup_human_tm(en_hash, "UI_MENU", source_lang="ja") is None
    assert cache.lookup_human_tm_batch([(en_hash, "UI_MENU")], source_lang="ja") == {}
    assert cache.get_human_edits_by_source_and_bucket(source_lang="ja") == {}

    p_batch = " | ".join(
        str(r[3])
        for r in cache._conn.execute(
            "EXPLAIN QUERY PLAN SELECT source_hash, context_bucket, translated_text "
            "FROM translations WHERE source_hash IN (?, ?) AND +origin = 'human_edit' "
            "AND source_lang = 'en'",
            (en_hash, "other_hash"),
        ).fetchall()
    )
    p_human = " | ".join(
        str(r[3])
        for r in cache._conn.execute(
            "EXPLAIN QUERY PLAN SELECT * FROM translations WHERE origin = 'human_edit' "
            "ORDER BY updated_at ASC, rowid ASC"
        ).fetchall()
    )
    p_non = " | ".join(
        str(r[3])
        for r in cache._conn.execute(
            "EXPLAIN QUERY PLAN SELECT source_hash, context_bucket, translated_text "
            "FROM translations WHERE origin != 'human_edit'"
        ).fetchall()
    )
    assert "SCAN translations" not in p_batch
    assert "SCAN translations" not in p_human
    assert "USE TEMP B-TREE" not in p_human
    indexes = {
        row[0]
        for row in cache._conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index';"
        ).fetchall()
    }
    assert "idx_translations_non_human" not in indexes
    assert "idx_translations_human_edits" in indexes
    assert p_non  # Table scan expected after Wave 7 dropped redundant idx_translations_non_human.
    cache.close()


def test_jp8_free_google_rejects_raw_jp_echo_but_keeps_shielded_keep_term(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        form = parse_qs(request.content.decode("utf-8"))
        queries = form["q"]
        out: list[str] = []
        for q in queries:
            if "こんにちは" in q:
                out.append(q)
            else:
                out.append(q.replace("を手に入れた！", " berhasil didapatkan!"))
        return httpx.Response(200, json=out)

    cache = TranslationCache(tmp_path / "jp8.db")
    items = [
        TranslationItem(unit_id="echo", source_text="こんにちは！", bucket="DIALOGUE"),
        TranslationItem(
            unit_id="keep",
            source_text="エクスカリバーを手に入れた！",
            bucket="DIALOGUE",
        ),
    ]

    async def run() -> BatchTranslationResult:
        async with FreeGoogleTranslator(
            transport=httpx.MockTransport(handler),
            cache=cache,
            source_lang="ja",
            glossary_keep_terms=("エクスカリバー",),
        ) as tr:
            return await tr.translate_batch(items)

    res = asyncio.run(run())
    by_id = {r.unit_id: r for r in res.results}
    assert by_id["echo"].quarantined is True
    assert by_id["keep"].quarantined is False
    assert "エクスカリバー" in by_id["keep"].translated_text
    assert "berhasil didapatkan" in by_id["keep"].translated_text
    cache.close()


def test_jp9_count_tokens_estimate_weights_cjk_without_changing_en() -> None:
    jp_text = (
        "勇者は静かな森の奥で古い遺跡を見つけた。そこに眠る伝説の剣を探しに来たのだ。さあ進もう！！"
    )[:45]
    assert len(jp_text) == 45
    jp_tokens, backend = count_tokens_estimate(jp_text, use_tiktoken=False)
    assert backend == "heuristic"
    assert jp_tokens >= 28

    en_text = "Hello hero, welcome to the quiet village square!"
    en_tokens, _ = count_tokens_estimate(en_text, use_tiktoken=False)
    assert en_tokens == max(1, math.ceil(len(en_text) / 3.8))


def test_en14_ai_client_redacts_secondary_pool_keys_in_http_400() -> None:
    primary = "AIzaPrimaryKeyAlpha0001"
    secondary = "custom-secondary-secret-9988"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"error": {"message": f"bad request leaking {primary} and {secondary}"}},
        )

    cfg = AIProviderConfig(
        provider="gemini",
        model_id="gemini-2.5-flash",
        api_keys=(SecretStr(primary), SecretStr(secondary)),
    )
    safe_cfg = cfg.to_safe_config() if hasattr(cfg, "to_safe_config") else {}
    assert secondary not in json.dumps(safe_cfg)

    async def run() -> None:
        async with AIClient(cfg, transport=httpx.MockTransport(handler)) as client:
            await client.complete(system_prompt="s", user_prompt="u", stage="translator")

    with pytest.raises(Exception) as exc_info:
        asyncio.run(run())
    err_msg = str(exc_info.value)
    assert primary not in err_msg
    assert secondary not in err_msg


def test_en13_resume_job_restores_pause_event_without_waking_error_pause() -> None:
    jm = JobManager(transport=httpx.MockTransport(lambda req: httpx.Response(200, json=["halo"])))
    snap = JobSnapshot(
        job_id="job-1",
        scan_id="scan-1",
        status="running",
        mode="free",
        provider="google_free",
        model_id="clients5+gtx",
        artifacts_ready=False,
        artifacts_dirty=False,
    )
    job = SimpleNamespace(
        snapshot=snap,
        telemetry=_JobTelemetry(),
        pause_event=threading.Event(),
        _error_pause_pending=False,
        subscribers=set(),
        backend_dirty=False,
        pending_resume_config=None,
    )
    job.pause_event.set()
    jm._jobs["job-1"] = job  # type: ignore[assignment]

    jm.pause_job("job-1")
    assert not job.pause_event.is_set()
    assert job.snapshot.phase_detail

    resumed = jm.resume_job("job-1")
    assert job.pause_event.is_set()
    assert resumed.phase_detail == ""

    # Error-pause pending window must NOT wake pause_event.
    job.pause_event.clear()
    job._error_pause_pending = True
    jm.resume_job("job-1")
    assert not job.pause_event.is_set()


def test_jp13_cli_and_job_manager_preserve_common_keep_terms_for_ja() -> None:
    repo = Path(__file__).resolve().parents[1]
    cli_src = (repo / "src" / "lokarpg" / "cli.py").read_text(encoding="utf-8")
    jm_src = (repo / "src" / "lokarpg" / "web" / "job_manager.py").read_text(encoding="utf-8")
    for var_name in ("free_keep_terms", "hybrid_keep_terms"):
        idx = cli_src.index(f"{var_name} = (")
        block = cli_src[idx : idx + 600]
        assert 'resolved_source_lang == "ja"' in block, f"{var_name} missing ja guard in cli.py"

    jm_idx = jm_src.index("free_keep_terms = (")
    jm_block = jm_src[jm_idx : jm_idx + 600]
    assert 'job.resolved_source_lang == "ja"' in jm_block


def test_en15_validate_zip_member_path_blocks_colons_and_trailing_dot_space() -> None:
    for bad in ("data/System.json:ads", "data/CON:ads", "data/foo.", "data/foo "):
        with pytest.raises(UnsafeArchiveError):
            _validate_zip_member_path(bad)

    with pytest.raises(UnsafeArchiveError, match="reserved"):
        _validate_zip_member_path("data/CON.json")

    assert str(_validate_zip_member_path(".gitignore")) == ".gitignore"
    assert _validate_zip_member_path("data/") is None
    assert str(_validate_zip_member_path("data/Map001.json")) == "data/Map001.json"


def test_wave6_review_regressions() -> None:
    from lokarpg.core.models import TextUnit
    from lokarpg.translators.ai_client import sanitize_error_text
    from lokarpg.web.job_manager import _build_editor_cache_entry

    # Important #1: shorter primary prefix must not expose longer secondary suffix.
    short_key = "sk-abc"
    long_key = "sk-abc123456"
    redacted = sanitize_error_text(f"leaked {long_key}", short_key, extra_secrets=[long_key])
    assert "123456" not in redacted
    assert long_key not in redacted

    # Important #2: to_safe_config sanitizes credentials in base_url.
    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="custom-model",
        base_url="http://user:supersecret@localhost:11434/v1?api_key=querysecret99",
        api_key=SecretStr("sk-primary-0001"),
    )
    safe = cfg.to_safe_config()
    assert "supersecret" not in safe["base_url"]
    assert "querysecret99" not in safe["base_url"]

    # Important #3: editor cache entry records JA source_lang.
    unit = TextUnit(
        unit_id="u1",
        file_name="Map001.json",
        bucket="DIALOGUE",
        source_text="こんにちは",
        location="Map001.events[1].pages[0].list[0]",
    )
    entry = _build_editor_cache_entry(unit, "manual-key", "Halo", source_lang="ja")
    assert entry.source_lang == "ja"
