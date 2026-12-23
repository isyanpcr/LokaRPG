"""TDD RED/GREEN regression tests for v0.4.1 Wave 8 (cache, translators, AI client, profiler)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import urllib.parse
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr

from lokarpg.core.cache import CacheSecurityError, TranslationCache, assert_no_secrets
from lokarpg.core.models import (
    DatabaseTerms,
    FontInfo,
    GameStyleProfile,
    LogicScanReport,
    ParsedProject,
    PluginFlags,
    ProjectProfile,
    TranslationItem,
)
from lokarpg.translators.ai_client import (
    AIClient,
    AIProviderConfig,
    _validate_provider_base_url,
    sanitize_error_text,
)
from lokarpg.translators.ai_client import (
    test_provider_api_key as probe_provider_api_key,
)
from lokarpg.translators.ai_translator import AITranslator
from lokarpg.translators.base import CircuitBreaker, TranslationBackendError
from lokarpg.translators.chrome_bridge import ChromeBridgeTranslator
from lokarpg.translators.free_google import (
    FreeGoogleTranslator,
    ShortPhraseDict,
    _split_ja_gtx_text,
)
from lokarpg.translators.profiler import (
    _PROFILER_JA_PRONOUN_RE,
    _build_profiler_prompts,
    _parse_profiler_response,
)


def _make_parsed(tmp_path: Path, terms_by_table: dict[str, tuple[str, ...]]) -> ParsedProject:
    profile = ProjectProfile(
        project_root=tmp_path,
        app_root=tmp_path,
        data_dir=tmp_path / "data",
        engine="mv",
        game_title="Wave8Test",
        plugins=PluginFlags(),
        font=FontInfo(),
        database=DatabaseTerms(
            terms_by_table=terms_by_table,
            protected_terms=frozenset(t for vals in terms_by_table.values() for t in vals),
        ),
    )
    return ParsedProject(
        profile=profile,
        logic_scan=LogicScanReport(),
        units=(),
    )


# --- JP-M1: cache.py lookup_human_tm uses idx_translations_tm ---


def test_jp_m1_lookup_human_tm_uses_tm_index(tmp_path: Path) -> None:
    cache = TranslationCache(tmp_path / "cache.sqlite")
    try:
        conn: sqlite3.Connection = cache._conn
        plan_no_lang = conn.execute(
            """
            EXPLAIN QUERY PLAN
            SELECT * FROM translations
            WHERE source_hash = ? AND context_bucket = ? AND +origin = 'human_edit'
            ORDER BY updated_at DESC, rowid DESC
            LIMIT 1;
            """,
            ("h1", "DIALOGUE"),
        ).fetchall()
        plan_with_lang = conn.execute(
            """
            EXPLAIN QUERY PLAN
            SELECT * FROM translations
            WHERE source_hash = ? AND context_bucket = ? AND +origin = 'human_edit'
              AND source_lang = ?
            ORDER BY updated_at DESC, rowid DESC
            LIMIT 1;
            """,
            ("h1", "DIALOGUE", "ja"),
        ).fetchall()
        assert any("idx_translations_tm" in str(tuple(row)) for row in plan_no_lang)
        assert any("idx_translations_tm" in str(tuple(row)) for row in plan_with_lang)

        # Verify actual SQL inside lookup_human_tm avoids idx_translations_human_edits scan.
        captured_plans: list[str] = []
        orig_conn = cache._conn

        class _PlanSpy:
            def execute(self, sql: str, params: tuple[object, ...] = ()):
                if "FROM translations" in sql and "source_hash" in sql:
                    rows = orig_conn.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()
                    captured_plans.append(" | ".join(str(tuple(r)) for r in rows))
                return orig_conn.execute(sql, params)

        cache._conn = _PlanSpy()  # type: ignore[assignment]
        try:
            assert cache.lookup_human_tm("h1", "DIALOGUE") is None
            assert cache.lookup_human_tm("h1", "DIALOGUE", source_lang="ja") is None
        finally:
            cache._conn = orig_conn
        assert len(captured_plans) == 2
        assert all("idx_translations_tm" in p for p in captured_plans)
        assert all("idx_translations_human_edits" not in p for p in captured_plans)
    finally:
        cache.close()


# --- EN-H3: cache.py <-> ai_client.py [REDACTED] idempotency & encoded secret detection ---


def test_en_h3_safe_config_and_redaction_idempotent() -> None:
    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="custom-model",
        base_url="http://user:supersecret@localhost:11434/v1?api_key=querysecret99#frag",
        api_key=SecretStr("sk-primary-0001"),
    )
    safe = cfg.to_safe_config()
    assert "supersecret" not in safe["base_url"]
    assert "querysecret99" not in safe["base_url"]
    assert_no_secrets(safe)

    once = sanitize_error_text(
        "Authorization: Bearer sk-abc123456 x-api-key: MYSECRET123 ?api_key=q123&x=1",
        "MYSECRET123",
        extra_secrets=["sk-abc123456"],
    )
    twice = sanitize_error_text(once, "MYSECRET123", extra_secrets=["sk-abc123456"])
    assert "[REDACTED]]" not in once
    assert once == twice
    assert_no_secrets({"msg": once})
    assert sanitize_error_text("Authorization: Bearer [REDACTED]") == (
        "Authorization: Bearer [REDACTED]"
    )
    assert sanitize_error_text("x-goog-api-key: [REDACTED]foo") == "x-goog-api-key: [REDACTED]"
    assert sanitize_error_text("https://example.com/v1?api_key=abc&x=1") == (
        "https://example.com/v1?api_key=[REDACTED]&x=1"
    )
    assert_no_secrets({"url": sanitize_error_text("https://example.com/v1?api_key=abc&x=1")})


@pytest.mark.parametrize(
    "safe_val",
    [
        {"msg": "Authorization: [REDACTED]"},
        {"msg": "x-api-key: [REDACTED]"},
        {"url": "https://example.com/v1?key=[REDACTED]"},
        {"url": "https://user:[REDACTED]@example.com/v1"},
        {"max_tokens": 100, "prompt_tokens": 50, "tokenizer": "cl100k"},
    ],
)
def test_en_h3_assert_no_secrets_allows_redacted_and_safe_keys(safe_val: dict[str, object]) -> None:
    assert_no_secrets(safe_val)


@pytest.mark.parametrize(
    "bad_val",
    [
        {"url": "https://example.com/v1?client_secret=supersecret"},
        {"url": "https://example.com/v1%3Fapi_key%3Dsupersecret"},
        {"url": "https://example.com/v1%26key%3Dsupersecret"},
        {"my_api_tokens": "abc"},
    ],
)
def test_en_h3_assert_no_secrets_blocks_encoded_and_client_secret(
    bad_val: dict[str, object],
) -> None:
    with pytest.raises(CacheSecurityError):
        assert_no_secrets(bad_val)


# --- EN-H4: multi-key pool circuit breaker awareness ---


def test_en_h4_multikey_pool_healthy_slot_not_blocked_by_open_slot() -> None:
    now = 100.0
    cfg = AIProviderConfig(
        provider="gemini",
        model_id="gemini-2.5-flash",
        api_keys=(SecretStr("AIzaKeyOne00000001"), SecretStr("AIzaKeyTwo00000002")),
    )

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [{"text": json.dumps([{"unit_id": "u1", "text": "Halo!"}])}]
                        }
                    }
                ],
                "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 3},
            },
        )

    async def _run() -> None:
        async with AIClient(
            cfg,
            transport=httpx.MockTransport(handler),
            clock=lambda: now,
            rng=lambda: 0.0,
        ) as client:
            assert client._key_pool is not None
            client._key_pool.slots[0].circuit_breaker._state = "open"
            client._key_pool.slots[0].circuit_breaker._opened_until = now + 60.0
            assert client.is_circuit_open() is False
            assert client.remaining_cooldown_seconds() == 0.0

            tr = AITranslator(cfg, client=client, source_lang="en")
            assert tr._is_circuit_open() is False

    asyncio.run(_run())


def test_en_h4_single_key_circuit_breaker_attr_still_detected_open() -> None:
    now = 100.0
    cfg = AIProviderConfig(
        provider="gemini",
        model_id="gemini-2.5-flash",
        api_key=SecretStr("AIzaSingleKey00001"),
    )
    client = AIClient(cfg, clock=lambda: now, rng=lambda: 0.0)
    client.circuit_breaker._state = "open"
    client.circuit_breaker._opened_until = now + 45.0
    assert client.is_circuit_open() is True
    assert client.remaining_cooldown_seconds() == pytest.approx(45.0)
    tr = AITranslator(cfg, client=client, source_lang="en")
    assert tr._is_circuit_open() is True


# --- EN-H5: FreeGoogleTranslator records 5xx on the right breaker ---


def test_en_h5_free_google_5xx_uses_separate_breakers() -> None:
    def clients5_500(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="server error")

    async def _run() -> None:
        tr = FreeGoogleTranslator(
            transport=httpx.MockTransport(clients5_500),
            circuit_breaker=CircuitBreaker(failure_threshold=2),
            sleep_fn=lambda _s: asyncio.sleep(0),
            rng=lambda: 0.0,
        )
        tr._gtx_circuit_breaker = CircuitBreaker(failure_threshold=2)
        try:
            with pytest.raises(TranslationBackendError):
                await tr._post_clients5(["Hello"], fmt="text", stats={})
            with pytest.raises(TranslationBackendError):
                await tr._post_clients5(["Hello"], fmt="text", stats={})
            assert tr.circuit_breaker.state == "open"
            assert tr._gtx_circuit_breaker.state == "closed"

            tr2 = FreeGoogleTranslator(
                transport=httpx.MockTransport(clients5_500),
                circuit_breaker=CircuitBreaker(failure_threshold=2),
                sleep_fn=lambda _s: asyncio.sleep(0),
                rng=lambda: 0.0,
            )
            tr2._gtx_circuit_breaker = CircuitBreaker(failure_threshold=2)
            try:
                with pytest.raises(TranslationBackendError):
                    await tr2._get_gtx_singleton("Hello", fmt="text", stats={})
                with pytest.raises(TranslationBackendError):
                    await tr2._get_gtx_singleton("Hello", fmt="text", stats={})
                assert tr2._gtx_circuit_breaker.state == "open"
                assert tr2.circuit_breaker.state == "closed"
            finally:
                await tr2.aclose()
        finally:
            await tr.aclose()

        # Mixed 429 + 500 streak must NOT enable 5xx-only gtx bypass.
        mixed_statuses = iter([429, 500])

        def mixed_handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(next(mixed_statuses), text="err")

        tr_mix = FreeGoogleTranslator(
            transport=httpx.MockTransport(mixed_handler),
            circuit_breaker=CircuitBreaker(failure_threshold=2),
            sleep_fn=lambda _s: asyncio.sleep(0),
            max_rate_limit_retries=0,
            rng=lambda: 0.0,
        )
        try:
            with pytest.raises(TranslationBackendError):
                await tr_mix._post_clients5(["a"], fmt="text", stats={})
            with pytest.raises(TranslationBackendError):
                await tr_mix._post_clients5(["a"], fmt="text", stats={})
            assert tr_mix.circuit_breaker.state == "open"
            assert tr_mix._clients5_open_via_5xx is False
        finally:
            await tr_mix.aclose()

        # When clients5 opened purely via 5xx, _fallback_chunk_to_gtx isolates bad items.
        def isolate_handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "clients5.google.com":
                return httpx.Response(500, text="c5 down")
            q = request.url.params.get("q", "")
            if q == "bad":
                return httpx.Response(500, text="gtx bad")
            return httpx.Response(200, json=[[["baik", "good"]]])

        tr_iso = FreeGoogleTranslator(
            transport=httpx.MockTransport(isolate_handler),
            circuit_breaker=CircuitBreaker(failure_threshold=1),
            sleep_fn=lambda _s: asyncio.sleep(0),
            max_rate_limit_retries=0,
            rng=lambda: 0.0,
        )
        tr_iso._gtx_circuit_breaker = CircuitBreaker(failure_threshold=3)
        try:
            res_iso = await tr_iso._translate_chunk(["bad", "good"], fmt="text", stats={})
            assert res_iso == [None, "baik"]
            assert tr_iso._clients5_open_via_5xx is True
        finally:
            await tr_iso.aclose()

    asyncio.run(_run())


# --- EN-M6 & EN-Low: trailing dot metadata SSRF, non-numeric usage, probe stream cap ---


def test_en_m6_rejects_metadata_hostname_with_trailing_dot() -> None:
    with pytest.raises(ValueError):
        _validate_provider_base_url("https://metadata.google.internal./v1", "openai_compat")


def test_en_low_parse_response_handles_non_numeric_usage() -> None:
    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="local-model",
        base_url="http://localhost:8000/v1",
        api_key=SecretStr("sk-local"),
    )
    client = AIClient(cfg)
    raw = {
        "choices": [{"message": {"content": "Halo"}}],
        "usage": {"prompt_tokens": "bad", "completion_tokens": True},
    }
    resp = client._parse_response(raw)
    assert resp.input_tokens == 0
    assert resp.output_tokens == 0

    cfg_g = AIProviderConfig(
        provider="gemini",
        model_id="gemini-2.5-flash",
        api_key=SecretStr("AIzaKey0000000001"),
    )
    client_g = AIClient(cfg_g)
    raw_g = {
        "candidates": [{"content": {"parts": [{"text": "Halo"}]}}],
        "usageMetadata": {
            "promptTokenCount": None,
            "thoughtsTokenCount": "oops",
            "candidatesTokenCount": False,
        },
    }
    resp_g = client_g._parse_response(raw_g)
    assert resp_g.input_tokens == 0
    assert resp_g.output_tokens == 0


def test_en_low_test_provider_api_key_caps_body_read() -> None:
    bytes_read = 0

    class _LargeStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            nonlocal bytes_read
            for _ in range(20):
                chunk = b"X" * 16384
                bytes_read += len(chunk)
                yield chunk

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, stream=_LargeStream())

    async def _run() -> None:
        res = await probe_provider_api_key(
            "openai_compat",
            "sk-test-0001",
            base_url="http://localhost:11434/v1",
            transport=httpx.MockTransport(handler),
        )
        assert res["valid"] is False
        assert bytes_read <= 64 * 1024 + 16384

    asyncio.run(_run())


# --- EN-M7: Tier 1 dedup_groups shields per-member was_all_caps ---


def test_en_m7_tier1_dedup_shields_per_member_was_all_caps() -> None:
    seen_queries: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        items = urllib.parse.parse_qs(request.content.decode("utf-8"))["q"]
        seen_queries.extend(items)
        return httpx.Response(200, json=items)

    async def _run() -> None:
        tr = FreeGoogleTranslator(
            transport=httpx.MockTransport(handler),
            sleep_fn=lambda _s: asyncio.sleep(0),
            rng=lambda: 0.0,
        )
        try:
            items = [
                TranslationItem(unit_id="u1", source_text="Hurry forward!", bucket="DIALOGUE"),
                TranslationItem(
                    unit_id="u2",
                    source_text=r"\n<Lyra>HURRY FORWARD!\^",
                    bucket="DIALOGUE",
                ),
            ]
            await tr.translate_batch(items)
            # Identical masked text across mixed/all-caps must still share one outbound request.
            assert len(seen_queries) == 1
        finally:
            await tr.aclose()

    asyncio.run(_run())


# --- JP-H6: AITranslator script_leak_exempt_terms ---


def test_jp_h6_ai_translator_passes_script_leak_exempt_terms_and_defaults_empty() -> None:
    cfg = AIProviderConfig(
        provider="gemini",
        model_id="gemini-2.5-flash",
        api_key=SecretStr("AIzaKey0000000001"),
    )
    client = AIClient(cfg)
    prof = GameStyleProfile(genre_and_tone="JRPG")

    tr_default = AITranslator(cfg, client=client, source_lang="ja", style_profile=prof)
    ctx_default = tr_default._resolved_qa_context()
    assert ctx_default._script_leak_ordered_phrases == ()
    assert tr_default._cached_qa_context is not None
    assert tr_default._cached_qa_context[4] == ()

    tr_actors = AITranslator(
        cfg,
        client=client,
        source_lang="ja",
        style_profile=prof,
        script_leak_exempt_terms=("クロノ",),
    )
    ctx_actors = tr_actors._resolved_qa_context()
    assert ctx_actors._script_leak_ordered_phrases == ("クロノ",)
    assert tr_actors._cached_qa_context is not None
    assert tr_actors._cached_qa_context[4] == ("クロノ",)
    assert tr_actors._cached_qa_context[3]._script_leak_ordered_phrases == ("クロノ",)


# --- JP-H8: _split_ja_gtx_text keeps dummy name intact & splits on encoded URL budget ---


def test_jp_h8_split_ja_gtx_text_preserves_dummy_name_and_respects_url_budget() -> None:
    text = ("あ" * 178) + "Alex" + ("い" * 10)
    parts = _split_ja_gtx_text(text, limit=180)
    assert all("Alex" in p for p in parts if ("Al" in p or "ex" in p))
    assert "".join(parts) == text

    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        q = request.url.params.get("q", "")
        return httpx.Response(200, json=[[[q, q]]])

    async def _run() -> None:
        tr = FreeGoogleTranslator(
            source_lang="ja",
            transport=httpx.MockTransport(handler),
            sleep_fn=lambda _s: asyncio.sleep(0),
            rng=lambda: 0.0,
        )
        try:
            # 190 chars of 3-byte JP -> >1800 encoded bytes, trigger URL-length split.
            jp_long = "あ" * 190
            outs = await tr._fallback_chunk_to_gtx([jp_long], fmt="text", stats={})
            assert outs == [jp_long]
            assert len(seen_urls) >= 1
            for url in seen_urls:
                assert len(url) <= 2000 or len(urllib.parse.quote(jp_long)) > 1900
        finally:
            await tr.aclose()

    asyncio.run(_run())


# --- JP-H9 & _PROFILER_JA_PRONOUN_RE ---


def test_jp_h9_profiler_filters_non_actor_db_keep_and_preserves_custom_and_npc(
    tmp_path: Path,
) -> None:
    parsed = _make_parsed(
        tmp_path,
        terms_by_table={
            "Actors": ("クロノ", "蒼井海斗", "デルカ・ヴァイスさん", "アーク・蒼井"),
            "Items": ("ポーション", "薬草"),
        },
    )
    raw = json.dumps(
        {
            "genre_and_tone": "JRPG",
            "glossary": {
                "クロノ": {"target": "クロノ", "mode": "keep", "category": "Actors"},
                "ポーション": {"target": "ポーション", "mode": "keep", "category": "Items"},
                "薬草": {"target": "薬草", "mode": "keep", "category": "Items"},
                "王都ルミナ": {"target": "王都ルミナ", "mode": "keep", "category": "custom"},
                "ミレイユ": {"target": "ミレイユ", "mode": "keep", "category": "NPC"},
                "魔法": {"target": "Sihir", "mode": "translate", "category": "Skills"},
            },
        }
    )
    profile = _parse_profiler_response(raw, parsed, source_lang="ja")
    assert profile.glossary["クロノ"].mode == "translate"
    assert profile.glossary["クロノ"].target == "Kurono"
    assert profile.glossary["クロノ"].confidence == "high"
    assert profile.glossary["クロノ"].category == "Actors"
    assert profile.glossary["蒼井海斗"].mode == "keep"
    assert profile.glossary["蒼井海斗"].target == "蒼井海斗"
    assert profile.glossary["蒼井海斗"].confidence == "low"
    assert profile.glossary["蒼井海斗"].category == "Actors"
    assert profile.glossary["デルカ・ヴァイス"].target == "Deruka Vaisu"
    assert profile.glossary["デルカ・ヴァイス"].mode == "translate"
    assert profile.glossary["デルカ・ヴァイス"].confidence == "high"
    assert profile.glossary["デルカ"].target == "Deruka"
    assert profile.glossary["ヴァイス"].target == "Vaisu"
    assert "デルカ・ヴァイスさん" not in profile.glossary
    assert profile.glossary["アーク・蒼井"].mode == "keep"
    assert profile.glossary["アーク・蒼井"].confidence == "low"
    assert profile.glossary["アーク"].target == "Aaku"
    assert profile.glossary["アーク"].mode == "translate"
    assert profile.glossary["蒼井"].mode == "keep"
    assert profile.glossary["蒼井"].confidence == "low"
    assert "ポーション" not in profile.glossary
    assert "薬草" not in profile.glossary
    # LLM Stage 1 cannot inject category="custom"; non-DB JP mode="keep" entries are dropped.
    assert "王都ルミナ" not in profile.glossary
    assert "ミレイユ" not in profile.glossary
    assert profile.glossary["魔法"].mode == "translate"


def test_w19_profiler_ja_accepts_llm_latin_actor_targets_and_updates_prompt(
    tmp_path: Path,
) -> None:
    parsed = _make_parsed(
        tmp_path,
        terms_by_table={"Actors": ("クロノ", "蒼井海斗", "カイト")},
    )
    sys_prompt, _ = _build_profiler_prompts(parsed, [], {}, source_lang="ja")
    assert "romanization" in sys_prompt.lower()
    assert "蒼井海斗" in sys_prompt
    assert "Aoi Kaito" in sys_prompt
    assert "mode='translate'" in sys_prompt

    raw = json.dumps(
        {
            "genre_and_tone": "JRPG",
            "glossary": {
                "クロノ": {
                    "target": "Chrono",
                    "mode": "translate",
                    "confidence": "low",
                    "category": "Actors",
                },
                "蒼井海斗": {
                    "target": "Aoi Kaito",
                    "mode": "translate",
                    "confidence": "low",
                    "category": "Actors",
                },
                "カイト": {
                    "target": "Kaito",
                    "mode": "keep",
                    "confidence": "low",
                    "category": "Actors",
                },
            },
        }
    )
    profile = _parse_profiler_response(raw, parsed, source_lang="ja")
    assert profile.glossary["クロノ"].target == "Chrono"
    assert profile.glossary["クロノ"].mode == "translate"
    assert profile.glossary["クロノ"].confidence == "high"
    assert profile.glossary["クロノ"].category == "Actors"
    assert profile.glossary["蒼井海斗"].target == "Aoi Kaito"
    assert profile.glossary["蒼井海斗"].mode == "translate"
    assert profile.glossary["蒼井海斗"].confidence == "high"
    assert profile.glossary["蒼井海斗"].category == "Actors"
    assert profile.glossary["カイト"].target == "Kaito"
    assert profile.glossary["カイト"].mode == "translate"
    assert profile.glossary["カイト"].confidence == "high"
    assert profile.glossary["カイト"].category == "Actors"


def test_w19_profiler_ja_preserves_latin_actor_and_custom_keep_and_invalid_llm_fallback(
    tmp_path: Path,
) -> None:
    parsed = _make_parsed(
        tmp_path,
        terms_by_table={"Actors": ("マイリ", "蒼井海斗", "Alice")},
    )
    raw = json.dumps(
        {
            "genre_and_tone": "JRPG",
            "glossary": {
                "マイリ": {
                    "target": "マイリ",
                    "mode": "translate",
                    "confidence": "high",
                    "category": "Actors",
                },
                "蒼井海斗": {
                    "target": "蒼井海斗",
                    "mode": "translate",
                    "confidence": "high",
                    "category": "Actors",
                },
                "聖剣アルカ": {
                    "target": "聖剣アルカ",
                    "mode": "keep",
                    "confidence": "high",
                    "category": "custom",
                },
            },
        }
    )
    profile = _parse_profiler_response(raw, parsed, source_lang="ja")
    assert profile.glossary["マイリ"].target == "Mairi"
    assert profile.glossary["マイリ"].mode == "translate"
    assert profile.glossary["マイリ"].confidence == "high"
    assert profile.glossary["蒼井海斗"].target == "蒼井海斗"
    assert profile.glossary["蒼井海斗"].mode == "keep"
    assert profile.glossary["蒼井海斗"].confidence == "low"
    assert profile.glossary["Alice"].target == "Alice"
    assert profile.glossary["Alice"].mode == "keep"
    assert profile.glossary["Alice"].confidence == "high"
    # LLM Stage 1 output cannot inject category="custom"; non-DB JP keep is dropped.
    assert "聖剣アルカ" not in profile.glossary


@pytest.mark.parametrize("pronoun", ["ぼく", "おれ", "きみ", "おまえ", "わたくし", "てめえ"])
def test_jp_low_profiler_ja_pronoun_re_covers_missing_pronouns(pronoun: str) -> None:
    assert _PROFILER_JA_PRONOUN_RE.search(pronoun) is not None


# --- JP-M3 & JP-Low#4 ---


def test_jp_m3_short_phrase_dict_peels_fullwidth_space() -> None:
    res = ShortPhraseDict._peel_outer_tags("\\n<勇者>\u3000こんにちは\u3000\\^")
    assert res is not None
    lead, core, trail = res
    assert core == "こんにちは"
    assert lead == "\\n<勇者>\u3000"
    assert trail == "\u3000\\^"


def test_jp_low4_chrome_bridge_defaults_by_source_lang() -> None:
    ja_bridge = ChromeBridgeTranslator(source_lang="ja")
    en_bridge = ChromeBridgeTranslator(source_lang="en")
    assert ja_bridge.max_batch_chars == 650
    assert ja_bridge.max_batch_items == 15
    assert en_bridge.max_batch_chars == 2000
    assert en_bridge.max_batch_items == 20


def test_w22_collect_safe_ja_speaker_names_and_profiler_seeds_npcs(tmp_path: Path) -> None:
    from lokarpg.core.models import CommandLocation, DialogueBlock, TextUnit
    from lokarpg.core.shield import JA_GENERIC_SPEAKER_ROLES, collect_safe_ja_speaker_names

    assert "村人" in JA_GENERIC_SPEAKER_ROLES
    assert "ナレーター" in JA_GENERIC_SPEAKER_ROLES
    assert "ボス" in JA_GENERIC_SPEAKER_ROLES

    loc = CommandLocation(file_name="Map001.json", container_kind="map_event", owner_id=1)

    def _mz_block(idx: int, speaker: str) -> DialogueBlock:
        return DialogueBlock(
            block_id=f"b{idx}",
            location=loc,
            header_index=idx,
            indent=0,
            header_parameters=("", 0, 0, 2, speaker),
            line_start_index=idx + 1,
            line_end_index=idx + 1,
            speaker=speaker,
            has_choices_after=False,
            segments=(),
            paragraphs=("こんにちは。",),
            unit_ids=(f"u_b{idx}",),
            speaker_name_unit_id=f"u_b{idx}:speaker",
            speaker_name_source=speaker,
        )

    blocks = (
        _mz_block(1, "ミレイ"),
        _mz_block(2, "ミレイ"),
        _mz_block(3, "影山"),
        _mz_block(4, "影山"),
        _mz_block(5, "一回のみ"),
        _mz_block(6, "村人"),
        _mz_block(7, "村人"),
        _mz_block(8, "ボス"),
        _mz_block(9, "ボス"),
        _mz_block(10, "デルカ"),
        _mz_block(11, "デルカ"),
    )
    units = (
        TextUnit(
            unit_id="mv1",
            file_name="Map001.json",
            bucket="DIALOGUE",
            source_text=r"\n<クララ>おはよう",
            location="ev1",
        ),
        TextUnit(
            unit_id="mv2",
            file_name="Map001.json",
            bucket="DIALOGUE",
            source_text=r"\n<クララ>またね",
            location="ev1",
        ),
        TextUnit(
            unit_id="mv3",
            file_name="Map001.json",
            bucket="DIALOGUE",
            source_text=r"\n<メイド>いらっしゃいませ",
            location="ev1",
        ),
        TextUnit(
            unit_id="mv4",
            file_name="Map001.json",
            bucket="DIALOGUE",
            source_text=r"\n<メイド>どうぞ",
            location="ev1",
        ),
        TextUnit(
            unit_id="mv5",
            file_name="Map001.json",
            bucket="DIALOGUE",
            source_text=r"\n<アーク>行くぞ",
            location="ev1",
        ),
        TextUnit(
            unit_id="mv6",
            file_name="Map001.json",
            bucket="DIALOGUE",
            source_text=r"\n<アーク>待て",
            location="ev1",
        ),
        # Should not double-count block 5's single occurrence via its :speaker unit.
        TextUnit(
            unit_id="u_b5:speaker",
            file_name="Map001.json",
            bucket="UI_MENU",
            source_text="一回のみ",
            location="ev1",
        ),
    )
    base = _make_parsed(tmp_path, terms_by_table={"Actors": ("デルカ・ヴァイス", "アーク")})
    parsed = base.model_copy(update={"dialogue_blocks": blocks, "units": units})

    assert collect_safe_ja_speaker_names(parsed, min_count=2) == ("クララ", "ミレイ", "影山")

    raw = json.dumps({"genre_and_tone": "JRPG", "glossary": {}})
    profile = _parse_profiler_response(raw, parsed, source_lang="ja")
    assert profile.glossary["ミレイ"].target == "Mirei"
    assert profile.glossary["ミレイ"].mode == "translate"
    assert profile.glossary["ミレイ"].confidence == "high"
    assert profile.glossary["ミレイ"].category == "NPCs"
    assert profile.glossary["クララ"].target == "Kurara"
    assert profile.glossary["クララ"].mode == "translate"
    assert profile.glossary["クララ"].confidence == "high"
    assert profile.glossary["クララ"].category == "NPCs"
    assert profile.glossary["影山"].target == "影山"
    assert profile.glossary["影山"].mode == "keep"
    assert profile.glossary["影山"].confidence == "low"
    assert profile.glossary["影山"].category == "NPCs"
    for excluded_name in ("村人", "ボス", "メイド", "一回のみ"):
        assert excluded_name not in profile.glossary


def test_ja_generic_speaker_roles_excludes_syndicate_and_group_labels(tmp_path: Path) -> None:
    from lokarpg.core.models import CommandLocation, DialogueBlock
    from lokarpg.core.shield import JA_GENERIC_SPEAKER_ROLES, collect_safe_ja_speaker_names

    for role in ("構成員", "一同", "若頭"):
        assert role in JA_GENERIC_SPEAKER_ROLES

    loc = CommandLocation(file_name="Map001.json", container_kind="map_event", owner_id=1)

    def _mz_block(idx: int, speaker: str) -> DialogueBlock:
        return DialogueBlock(
            block_id=f"r{idx}",
            location=loc,
            header_index=idx,
            indent=0,
            header_parameters=("", 0, 0, 2, speaker),
            line_start_index=idx + 1,
            line_end_index=idx + 1,
            speaker=speaker,
            has_choices_after=False,
            segments=(),
            paragraphs=("おい。",),
            unit_ids=(f"u_r{idx}",),
            speaker_name_unit_id=f"u_r{idx}:speaker",
            speaker_name_source=speaker,
        )

    blocks = (
        _mz_block(1, "構成員"),
        _mz_block(2, "構成員"),
        _mz_block(3, "一同"),
        _mz_block(4, "一同"),
        _mz_block(5, "若頭"),
        _mz_block(6, "若頭"),
        _mz_block(7, "影山"),
        _mz_block(8, "影山"),
    )
    base = _make_parsed(tmp_path, terms_by_table={"Actors": ()})
    parsed = base.model_copy(update={"dialogue_blocks": blocks, "units": ()})
    assert collect_safe_ja_speaker_names(parsed, min_count=2) == ("影山",)
