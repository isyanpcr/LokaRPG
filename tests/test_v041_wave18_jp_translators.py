"""Wave 18 TDD tests for surgical JP->ID fixes across translators, CLI, and JobManager."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

import httpx
from pydantic import SecretStr

from lokarpg.core.cache import TranslationCache
from lokarpg.core.models import (
    DatabaseTerms,
    FontInfo,
    GameStyleProfile,
    GlossaryTerm,
    LogicScanReport,
    ParsedProject,
    PluginFlags,
    ProjectProfile,
    TextUnit,
    TranslatedItemResult,
    TranslationItem,
)
from lokarpg.core.shield import normalize_for_translation
from lokarpg.translators.ai_client import AIClient, AIProviderConfig
from lokarpg.translators.ai_translator import (
    AITranslator,
    _restore_missing_ellipsis_terminal_punct,
    translation_items_from_parsed,
)
from lokarpg.translators.ai_translator import (
    _build_jp_term_replacements as _ai_build_jp_term_replacements,
)
from lokarpg.translators.base import CircuitBreaker, CircuitBreakerOpenError
from lokarpg.translators.free_google import (
    FreeGoogleTranslator,
    _recover_free_mt_terminal_punctuation,
)
from lokarpg.translators.free_google import (
    _build_jp_term_replacements as _free_build_jp_term_replacements,
)


def _make_unit(
    unit_id: str,
    text: str,
    *,
    bucket: str = "DIALOGUE",
    speaker: str = "NARRATOR",
) -> TextUnit:
    return TextUnit(
        unit_id=unit_id,
        file_name="Map001.json",
        location=f"events/1/pages/0/list/{unit_id}",
        bucket=bucket,  # type: ignore[arg-type]
        source_text=text,
        speaker=speaker,
    )


def _make_parsed(units: list[TextUnit], db_terms: dict[str, tuple[str, ...]]) -> ParsedProject:
    db = DatabaseTerms(terms_by_table=db_terms)
    profile = ProjectProfile(
        project_root=Path("/tmp/game"),
        app_root=Path("/tmp/game/www"),
        data_dir=Path("/tmp/game/www/data"),
        game_title="テストRPG",
        plugins=PluginFlags(),
        font=FontInfo(),
        database=db,
    )
    return ParsedProject(profile=profile, logic_scan=LogicScanReport(), units=units)


def _make_jp_ai_config(provider: str = "openai_compat") -> AIProviderConfig:
    return AIProviderConfig(
        provider=provider,  # type: ignore[arg-type]
        model_id="gpt-4o-mini",
        api_key=SecretStr("sk-wave18-test-12345"),
        base_url="https://api.example.invalid/v1",
        rpm_limit=0,
        tpm_limit=0,
    )


def test_translation_items_from_parsed_ja_locks_only_actor_terms() -> None:
    db_terms = {
        "Actors": ("アリス", "蒼井海斗"),
        "Items": ("鉄鉱石",),
        "Enemies": ("ギャング",),
        "Classes": ("戦士",),
        "MapInfos": ("デルカの部屋",),
    }
    unit = _make_unit("u1", "アリスと蒼井海斗はデルカの部屋で鉄鉱石を持ち、ギャングと戦う戦士だ。")
    parsed = _make_parsed([unit], db_terms)

    ja_items = translation_items_from_parsed(
        parsed, database=parsed.profile.database, source_lang="ja"
    )
    assert len(ja_items) == 1
    assert "アリス" in ja_items[0].protected_terms
    assert "蒼井海斗" in ja_items[0].protected_terms
    assert "鉄鉱石" not in ja_items[0].protected_terms
    assert "ギャング" not in ja_items[0].protected_terms
    assert "戦士" not in ja_items[0].protected_terms
    assert "デルカの部屋" not in ja_items[0].protected_terms

    # With style_profile, translated Actors leave identity protected_terms for term_replacements.
    profile = GameStyleProfile(
        game_title="TestJP",
        genre_and_tone="RPG",
        glossary={
            "アリス": GlossaryTerm(target="Arisu", mode="translate", category="Actors"),
            "蒼井海斗": GlossaryTerm(target="蒼井海斗", mode="keep", category="Actors"),
            "鉄鉱石": GlossaryTerm(target="Bijih Besi", mode="translate", category="Items"),
        },
    )
    ja_prof_items = translation_items_from_parsed(
        parsed,
        database=parsed.profile.database,
        source_lang="ja",
        style_profile=profile,
    )
    assert "アリス" not in ja_prof_items[0].protected_terms
    assert "蒼井海斗" in ja_prof_items[0].protected_terms
    assert _ai_build_jp_term_replacements(profile, "ja") == {"アリス": "Arisu"}

    # Default source_lang='en' preserves legacy locking of non-actor database tables.
    en_items = translation_items_from_parsed(parsed, database=parsed.profile.database)
    assert "アリス" in en_items[0].protected_terms
    assert "鉄鉱石" in en_items[0].protected_terms
    assert "ギャング" in en_items[0].protected_terms
    assert "デルカの部屋" in en_items[0].protected_terms


def test_ai_finalization_normalizes_jp_ellipsis_and_collapses_six_dots() -> None:
    src = "おいおい・・・・・・"
    outputs = ["Dih, ampun deh......", "Dih, ampun deh・・・・・・", "Dih, ampun deh……"]
    idx_box = [0]

    def handler(_request: httpx.Request) -> httpx.Response:
        text = outputs[idx_box[0]]
        payload = {"translations": [{"id": 0, "text": text}]}
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(payload)}}]
            },
        )

    cfg = _make_jp_ai_config()

    async def _run() -> list[str]:
        got: list[str] = []
        async with AITranslator(
            cfg,
            source_lang="ja",
            client=AIClient(cfg, transport=httpx.MockTransport(handler), max_retries=0),
            qa_retry_enabled=False,
        ) as tr:
            for idx in range(3):
                idx_box[0] = idx
                res = await tr.translate_batch(
                    [TranslationItem(unit_id=f"jp_el_{idx}", source_text=src, bucket="DIALOGUE")]
                )
                got.append(res.results[0].translated_text)
        return got

    assert asyncio.run(_run()) == [
        "Dih, ampun deh...",
        "Dih, ampun deh...",
        "Dih, ampun deh...",
    ]


def test_restore_missing_ellipsis_terminal_punct_normalizes_jp() -> None:
    assert _restore_missing_ellipsis_terminal_punct(
        "Tunggu...", "待って……！", normalize_jp=True
    ) == ("Tunggu...!")
    assert _restore_missing_ellipsis_terminal_punct(
        "Tunggu...", "待って……？", normalize_jp=True
    ) == ("Tunggu...?")


def test_ai_repair_failure_does_not_cache_foreign_script_fallback(tmp_path: Path) -> None:
    db_path = tmp_path / "wave18_foreign.db"
    hangul_fb_text = "ヴァイス입니다.以後お見知りおきを"
    cyrillic_fb_text = "Привет dunia ini rusak."

    items = [
        TranslationItem(
            unit_id="u_kr", source_text="ヴァイスです。以後お見知りおきを。", bucket="DIALOGUE"
        ),
        TranslationItem(unit_id="u_ru", source_text="こんにちは、世界。", bucket="DIALOGUE"),
    ]
    call_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        body = json.loads(request.content.decode("utf-8"))
        user_msg = body["messages"][-1]["content"]
        replies = []
        for line in user_msg.splitlines():
            if not line.startswith('{"id":'):
                continue
            obj = json.loads(line)
            if obj["id"] == 0:
                replies.append({"id": 0, "text": "ヴァイス입니다.以後お見知りおきを"})
            else:
                replies.append({"id": 1, "text": "Привет dunia ini rusak."})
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

    cfg = _make_jp_ai_config()

    async def _run() -> list[TranslatedItemResult]:
        with TranslationCache(db_path) as cache:
            async with AITranslator(
                cfg,
                source_lang="ja",
                cache=cache,
                client=AIClient(cfg, transport=httpx.MockTransport(handler), max_retries=0),
                qa_retry_enabled=True,
            ) as tr:
                res = await tr.translate_batch(items)
                for item in items:
                    key = tr._build_key(item)
                    assert cache.get_translation(key) is None, (
                        f"Foreign-script output leaked into cache for {item.unit_id}"
                    )
            return list(res.results)

    results = asyncio.run(_run())
    assert len(results) == 2
    by_id = {r.unit_id: r for r in results}
    assert "qa_script_leak" in by_id["u_kr"].qa_flags
    assert "qa_script_leak" in by_id["u_ru"].qa_flags
    assert by_id["u_kr"].translated_text in (hangul_fb_text, items[0].source_text)
    assert by_id["u_ru"].translated_text in (cyrillic_fb_text, items[1].source_text)


def test_circuit_breaker_half_open_and_zero_remaining_polls_briefly_without_burning_cycle() -> None:
    now = 100.0
    sleeps: list[float] = []
    cooldown_events: list[tuple[float, int, int, str]] = []

    def clock() -> float:
        return now

    async def sleep_fn(seconds: float) -> None:
        nonlocal now
        sleeps.append(seconds)
        now += seconds

    breaker = CircuitBreaker(
        failure_threshold=1, cooldown_seconds=30.0, jitter_ratio=0.0, clock=clock
    )
    breaker.record_failure()
    now += 30.0
    assert breaker.state == "half_open"
    assert breaker.try_acquire_half_open_probe() is True
    assert breaker.remaining_cooldown_seconds() == 0.0

    cfg = _make_jp_ai_config()

    async def _run_direct() -> float:
        async with AITranslator(
            cfg,
            client=AIClient(
                cfg,
                circuit_breaker=breaker,
                sleep_fn=sleep_fn,
                clock=clock,
                rng=lambda: 0.0,
                max_retries=0,
            ),
            sleep_fn=sleep_fn,
            clock=clock,
            max_cooldown_cycles=1,
        ) as tr:
            return tr._resolve_cooldown_wait_seconds(0, from_open_breaker=True, min_seconds=30.0)

    wait_sec = asyncio.run(_run_direct())
    assert 1.0 <= wait_sec <= 2.0

    # Verify subbatch loop does not burn cooldown_cycle while a half-open probe is in flight.
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        body = json.loads(request.content.decode("utf-8"))
        user_msg = body["messages"][-1]["content"]
        replies = [
            {"id": json.loads(line)["id"], "text": "Berhasil."}
            for line in user_msg.splitlines()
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

    async def _run_subbatch() -> list[TranslatedItemResult]:
        class _ProbeOnceClient(AIClient):
            async def complete(self, *args, **kwargs):  # type: ignore[no-untyped-def]
                if len(sleeps) == 0:
                    raise CircuitBreakerOpenError(30.0)
                breaker.release_half_open_probe()
                return await super().complete(*args, **kwargs)

        client = _ProbeOnceClient(
            cfg,
            transport=httpx.MockTransport(handler),
            circuit_breaker=breaker,
            sleep_fn=sleep_fn,
            clock=clock,
            rng=lambda: 0.0,
            max_retries=0,
        )
        async with AITranslator(
            cfg,
            client=client,
            sleep_fn=sleep_fn,
            clock=clock,
            max_cooldown_cycles=1,
            on_cooldown_wait=lambda w, cyc, mx, rsn: cooldown_events.append((w, cyc, mx, rsn)),
        ) as tr:
            client.max_retries = 1
            res = await tr.translate_batch(
                [TranslationItem(unit_id="h0", source_text="Go.", bucket="DIALOGUE")]
            )
            return list(res.results)

    results = asyncio.run(_run_subbatch())
    assert calls == 1
    assert not results[0].quarantined
    assert len(sleeps) == 1
    assert 1.0 <= sleeps[0] <= 2.0
    assert cooldown_events[0][1] == 0


def test_free_google_effective_protected_terms_honors_translate_override() -> None:
    profile = GameStyleProfile(
        game_title="TestJP",
        genre_and_tone="RPG",
        glossary={
            "鉄鉱石": GlossaryTerm(target="Bijih Besi", mode="translate"),
            "アリス": GlossaryTerm(target="アリス", mode="keep"),
            "ポーション": GlossaryTerm(target="Ramuan", mode="translate", buckets=("UI_MENU",)),
        },
    )
    tr = FreeGoogleTranslator(
        source_lang="ja",
        style_profile=profile,
        glossary_keep_terms=("鉄鉱石", "アリス", "ポーション"),
    )
    try:
        ui_item = TranslationItem(
            unit_id="u1",
            source_text="鉄鉱石とアリスとポーション",
            bucket="UI_MENU",
            protected_terms=("鉄鉱石", "アリス", "ポーション"),
        )
        dlg_item = TranslationItem(
            unit_id="u2",
            source_text="鉄鉱石とアリスとポーション",
            bucket="DIALOGUE",
            protected_terms=("鉄鉱石", "アリス", "ポーション"),
        )
        assert tr._effective_protected_terms(ui_item) == ("アリス",)
        assert tr._effective_protected_terms(dlg_item) == ("アリス", "ポーション")
    finally:
        asyncio.run(tr.aclose())


def test_recover_free_mt_terminal_punctuation_normalizes_ellipsis_to_ascii() -> None:
    assert (
        _recover_free_mt_terminal_punctuation(
            "待って…", "Tunggu", bucket="DIALOGUE", source_lang="ja"
        )
        == "Tunggu..."
    )
    assert (
        _recover_free_mt_terminal_punctuation(
            "おいおい・・・・・・", "Dih, ampun deh", bucket="DIALOGUE", source_lang="ja"
        )
        == "Dih, ampun deh..."
    )
    assert (
        _recover_free_mt_terminal_punctuation(
            "Wait…", "Tunggu", bucket="DIALOGUE", source_lang="en"
        )
        == "Tunggu..."
    )


def test_free_google_tier3_protects_urls_before_translating() -> None:
    seen_inputs: list[str] = []

    class _StubFreeTranslator(FreeGoogleTranslator):
        async def _translate_texts(self, texts, *, fmt, stats, failed_5xx_indices=None):  # type: ignore[no-untyped-def]
            seen_inputs.extend(texts)
            return [f"terjemahan_{i}" for i in range(len(texts))]

    async def _run() -> tuple[str | None, tuple]:
        tr = _StubFreeTranslator(source_lang="ja")
        try:
            item = TranslationItem(
                unit_id="url1",
                source_text="素材はこちら https://sozaino.site/archives/18311 です。",
                bucket="DIALOGUE",
            )
            state = normalize_for_translation(item.source_text, bucket="DIALOGUE", source_lang="ja")
            return await tr._translate_tier3_body(item, state, {})
        finally:
            await tr.aclose()

    body, issues = asyncio.run(_run())
    assert issues == ()
    assert body is not None
    assert "https://sozaino.site/archives/18311" in body
    assert all("sozaino.site" not in seg for seg in seen_inputs)


def test_cli_and_job_manager_pass_resolved_source_lang_to_translation_items() -> None:
    cli_src = re.sub(r"\s+", " ", Path("src/lokarpg/cli.py").read_text(encoding="utf-8"))
    jm_src = re.sub(r"\s+", " ", Path("src/lokarpg/web/job_manager.py").read_text(encoding="utf-8"))
    assert "translation_items_from_parsed(parsed, source_lang=resolved_source_lang)" in cli_src
    assert (
        "translation_items_from_parsed( ws.parsed, source_lang=job.resolved_source_lang )" in jm_src
        or "translation_items_from_parsed(ws.parsed, source_lang=job.resolved_source_lang)"
        in jm_src
    )


def test_circuit_breaker_closed_state_honors_retry_after_and_max_cycles_zero_fails_fast() -> None:
    now = 100.0
    sleeps: list[float] = []

    def clock() -> float:
        return now

    async def sleep_fn(seconds: float) -> None:
        nonlocal now
        sleeps.append(seconds)
        now += seconds

    cfg = _make_jp_ai_config()
    closed_breaker = CircuitBreaker(
        failure_threshold=1, cooldown_seconds=30.0, jitter_ratio=0.0, clock=clock
    )
    assert closed_breaker.state == "closed"
    assert closed_breaker.remaining_cooldown_seconds() == 0.0

    async def _run_closed() -> float:
        async with AITranslator(
            cfg,
            client=AIClient(
                cfg,
                circuit_breaker=closed_breaker,
                sleep_fn=sleep_fn,
                clock=clock,
                rng=lambda: 0.0,
                max_retries=1,
            ),
            sleep_fn=sleep_fn,
            clock=clock,
            max_cooldown_cycles=1,
        ) as tr:
            return tr._resolve_cooldown_wait_seconds(0, from_open_breaker=True, min_seconds=30.0)

    assert asyncio.run(_run_closed()) == 30.0

    half_open_breaker = CircuitBreaker(
        failure_threshold=1, cooldown_seconds=30.0, jitter_ratio=0.0, clock=clock
    )
    half_open_breaker.record_failure()
    now += 30.0
    assert half_open_breaker.state == "half_open"
    assert half_open_breaker.try_acquire_half_open_probe() is True

    async def _run_fail_fast() -> list[TranslatedItemResult]:
        class _AlwaysOpenClient(AIClient):
            async def complete(self, *args, **kwargs):  # type: ignore[no-untyped-def]
                raise CircuitBreakerOpenError(30.0)

        client = _AlwaysOpenClient(
            cfg,
            circuit_breaker=half_open_breaker,
            sleep_fn=sleep_fn,
            clock=clock,
            rng=lambda: 0.0,
            max_retries=0,
        )
        async with AITranslator(
            cfg,
            client=client,
            sleep_fn=sleep_fn,
            clock=clock,
            max_cooldown_cycles=1,
        ) as tr:
            res = await tr.translate_batch(
                [TranslationItem(unit_id="ff0", source_text="Go.", bucket="DIALOGUE")]
            )
            return list(res.results)

    results = asyncio.run(_run_fail_fast())
    assert results[0].quarantined is True
    assert sleeps == []


def test_has_unexpected_foreign_script_reuses_qa_ranges() -> None:
    from lokarpg.translators.ai_translator import _has_unexpected_foreign_script

    for sample in ("\u1f00", "\u0995", "\u0b85", "\u1780", "\ua8e0"):
        assert _has_unexpected_foreign_script(sample, "こんにちは", source_lang="ja") is True
    assert _has_unexpected_foreign_script("ありがとう", "こんにちは", source_lang="ja") is False
    assert _has_unexpected_foreign_script("ありがとう", "Hello", source_lang="en") is True


def test_build_jp_term_replacements_longest_match_first_and_en_empty() -> None:
    from lokarpg.core.models import build_jp_term_replacements, release_jp_compound_terms

    profile = GameStyleProfile(
        game_title="TestJP",
        genre_and_tone="RPG",
        glossary={
            "デルカ": GlossaryTerm(target="Deruka", mode="translate", category="Actors"),
            "デルカ・ヴァイス": GlossaryTerm(
                target="Deruka Vaisu", mode="translate", category="Actors"
            ),
            "ミレイ": GlossaryTerm(target="Mirei", mode="translate", category="NPCs"),
            "村長": GlossaryTerm(target="Kepala Desa", mode="translate", category="Speakers"),
            "王都ルミナ": GlossaryTerm(target="Lumina", mode="translate", category="Custom"),
            "蒼井海斗": GlossaryTerm(target="蒼井海斗", mode="keep", category="Actors"),
            "カイト": GlossaryTerm(target="カイト", mode="translate", category="Actors"),
            "空ターゲット": GlossaryTerm(target="   ", mode="translate", category="Actors"),
            "鉄鉱石": GlossaryTerm(target="Bijih Besi", mode="translate", category="Items"),
        },
    )
    expected = [
        ("デルカ・ヴァイス", "Deruka Vaisu"),
        ("王都ルミナ", "Lumina"),
        ("デルカ", "Deruka"),
        ("ミレイ", "Mirei"),
        ("村長", "Kepala Desa"),
    ]
    for builder in (
        build_jp_term_replacements,
        _ai_build_jp_term_replacements,
        _free_build_jp_term_replacements,
    ):
        got_ja = builder(profile, "ja")
        assert list(got_ja.items()) == expected
        assert builder(profile, "en") == {}
        assert builder(None, "ja") == {}

    keep_compound_profile = GameStyleProfile(
        game_title="TestJP",
        genre_and_tone="RPG",
        glossary={
            "デルカ": GlossaryTerm(target="Deruka", mode="translate", category="Actors"),
            "蒼井・海斗": GlossaryTerm(target="蒼井・海斗", mode="keep", category="Actors"),
        },
    )
    assert release_jp_compound_terms(
        ("デルカ・ヴァイス", "蒼井・海斗", "ミレイ・ラン"),
        keep_compound_profile,
        source_lang="ja",
        bucket="DIALOGUE",
    ) == ("蒼井・海斗", "ミレイ・ラン")


def test_ai_translator_is_protected_actor_label_releases_translate_mode_actors() -> None:
    profile = GameStyleProfile(
        game_title="TestJP",
        genre_and_tone="RPG",
        glossary={
            "デルカ": GlossaryTerm(target="Deruka", mode="translate", category="Actors"),
            "蒼井海斗": GlossaryTerm(target="蒼井海斗", mode="keep", category="Actors"),
        },
    )
    cfg = _make_jp_ai_config()

    async def _run() -> tuple[bool, bool, bool]:
        async with AITranslator(cfg, source_lang="ja", style_profile=profile) as tr:
            item = TranslationItem(
                unit_id="ev1:speaker",
                source_text="デルカ",
                bucket="DIALOGUE",
                protected_terms=("デルカ",),
            )
            keep_item = TranslationItem(
                unit_id="ev2:speaker",
                source_text="蒼井海斗",
                bucket="DIALOGUE",
            )
            other_item = TranslationItem(
                unit_id="ev3:speaker",
                source_text="村人",
                bucket="DIALOGUE",
            )
            return (
                tr._is_protected_actor_label("デルカ", item),
                tr._is_protected_actor_label("蒼井海斗", keep_item),
                tr._is_protected_actor_label("村人", other_item),
            )

    assert asyncio.run(_run()) == (False, True, False)


def test_ai_translator_masks_jp_actors_to_latin_and_passes_source_lang(monkeypatch) -> None:
    from lokarpg.translators import ai_translator as ai_mod

    seen_shield_kwargs: list[dict[str, object]] = []
    orig_shield = ai_mod.shield_text

    def spy_shield(*args, **kwargs):  # type: ignore[no-untyped-def]
        seen_shield_kwargs.append(dict(kwargs))
        return orig_shield(*args, **kwargs)

    monkeypatch.setattr(ai_mod, "shield_text", spy_shield)

    profile = GameStyleProfile(
        game_title="TestJP",
        genre_and_tone="RPG",
        glossary={
            "デルカ": GlossaryTerm(target="Deruka", mode="translate", category="Actors"),
            "デルカ・ヴァイス": GlossaryTerm(
                target="Deruka Vaisu", mode="translate", category="Actors"
            ),
        },
    )
    captured_prompts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_prompts.append(body["messages"][-1]["content"])
        payload = {"translations": [{"id": 0, "text": "<T1> menunggu di kamar <T0>."}]}
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(payload)}}]
            },
        )

    cfg = _make_jp_ai_config()

    async def _run() -> TranslatedItemResult:
        async with AITranslator(
            cfg,
            source_lang="ja",
            style_profile=profile,
            client=AIClient(cfg, transport=httpx.MockTransport(handler), max_retries=0),
            qa_retry_enabled=False,
        ) as tr:
            item = TranslationItem(
                unit_id="u_actor",
                source_text="デルカ・ヴァイスの部屋でデルカが待つ。",
                bucket="DIALOGUE",
                protected_terms=("デルカ・ヴァイス", "デルカ"),
            )
            res = await tr.translate_batch([item])
            return res.results[0]

    result = asyncio.run(_run())
    assert seen_shield_kwargs
    assert all(kw.get("source_lang") == "ja" for kw in seen_shield_kwargs)
    assert list(seen_shield_kwargs[0]["term_replacements"].items()) == [  # type: ignore[union-attr]
        ("デルカ・ヴァイス", "Deruka Vaisu"),
        ("デルカ", "Deruka"),
    ]
    item_line = next(line for line in captured_prompts[0].splitlines() if line.startswith('{"id":'))
    item_payload = json.loads(item_line)
    assert "デルカ・ヴァイス" not in item_payload["text"]
    assert "デルカ" not in item_payload["text"]
    assert "<T0>" in item_payload["text"]
    assert "<T1>" in item_payload["text"]
    assert item_payload["tags"] == {"<T0>": "Deruka Vaisu", "<T1>": "Deruka"}
    assert result.translated_text == "Deruka menunggu di kamar Deruka Vaisu."


def test_free_google_term_replacements_tier1_tier2_tier3_and_source_lang(monkeypatch) -> None:
    from lokarpg.translators import free_google as fg_mod

    seen_shield_kwargs: list[dict[str, object]] = []
    orig_shield = fg_mod.shield_text

    def spy_shield(*args, **kwargs):  # type: ignore[no-untyped-def]
        seen_shield_kwargs.append(dict(kwargs))
        return orig_shield(*args, **kwargs)

    monkeypatch.setattr(fg_mod, "shield_text", spy_shield)

    profile = GameStyleProfile(
        game_title="TestJP",
        genre_and_tone="RPG",
        glossary={
            "デルカ": GlossaryTerm(target="Deruka", mode="translate", category="Actors"),
            "デルカ・ヴァイス": GlossaryTerm(
                target="Deruka Vaisu", mode="translate", category="Actors"
            ),
        },
    )

    # Tier 1 -> Tier 2 fallback (single line & multiline) both pass source_lang & replacements.
    class _Tier1And2Stub(FreeGoogleTranslator):
        def __init__(self, *args, **kwargs) -> None:  # type: ignore[no-untyped-def]
            super().__init__(*args, **kwargs)
            self.calls = 0

        async def _translate_texts(  # type: ignore[no-untyped-def]
            self,
            texts,
            *,
            fmt,
            stats,
            failed_5xx_indices=None,
            on_chunk_done=None,
        ):
            self.calls += 1
            if fmt == "html":
                return [None for _ in texts]
            return [t.replace("が待っている。", " sedang menunggu.") for t in texts]

    async def _run_t1_t2() -> list[str]:
        tr = _Tier1And2Stub(source_lang="ja", style_profile=profile)
        try:
            items = [
                TranslationItem(
                    unit_id="fg_s",
                    source_text="デルカ・ヴァイスが待っている。",
                    bucket="DIALOGUE",
                    protected_terms=("デルカ・ヴァイス", "デルカ"),
                ),
                TranslationItem(
                    unit_id="fg_m",
                    source_text="デルカが待っている。\nデルカ・ヴァイスが待っている。",
                    bucket="DIALOGUE",
                    protected_terms=("デルカ・ヴァイス", "デルカ"),
                ),
            ]
            res = await tr.translate_batch(items)
            return [r.translated_text for r in res.results]
        finally:
            await tr.aclose()

    t12_texts = asyncio.run(_run_t1_t2())
    assert len(seen_shield_kwargs) >= 4
    assert all(kw.get("source_lang") == "ja" for kw in seen_shield_kwargs)
    assert all(
        list(kw["term_replacements"].items())  # type: ignore[union-attr]
        == [("デルカ・ヴァイス", "Deruka Vaisu"), ("デルカ", "Deruka")]
        for kw in seen_shield_kwargs
    )
    assert "Deruka Vaisu" in t12_texts[0]
    assert "デルカ" not in t12_texts[0]
    assert "Deruka" in t12_texts[1]
    assert "Deruka Vaisu" in t12_texts[1]
    assert "デルカ" not in t12_texts[1]

    # Tier 3 uses split_text_with_terms directly and restores Latin replacements.
    seen_t3_inputs: list[str] = []

    class _Tier3Stub(FreeGoogleTranslator):
        async def _translate_texts(self, texts, *, fmt, stats, failed_5xx_indices=None):  # type: ignore[no-untyped-def]
            seen_t3_inputs.extend(texts)
            return ["menunggu" for _ in texts]

    async def _run_t3() -> tuple[str | None, tuple]:
        tr = _Tier3Stub(source_lang="ja", style_profile=profile)
        try:
            item = TranslationItem(
                unit_id="fg_t3",
                source_text="デルカ・ヴァイスとデルカが待っている。",
                bucket="DIALOGUE",
                protected_terms=("デルカ・ヴァイス", "デルカ"),
            )
            state = normalize_for_translation(item.source_text, bucket="DIALOGUE", source_lang="ja")
            return await tr._translate_tier3_body(item, state, {})
        finally:
            await tr.aclose()

    body, issues = asyncio.run(_run_t3())
    assert issues == ()
    assert body is not None
    assert "Deruka Vaisu" in body
    assert "Deruka" in body
    assert "デルカ" not in body
    assert all("デルカ" not in seg for seg in seen_t3_inputs)


def test_ai_effective_protected_terms_releases_unkept_jp_compound_actor_only() -> None:
    from lokarpg.translators.ai_translator import _effective_protected_terms

    base_profile = GameStyleProfile(
        game_title="TestJP",
        genre_and_tone="RPG",
        glossary={
            "デルカ": GlossaryTerm(target="Deruka", mode="translate", category="Actors"),
            "蒼井海斗": GlossaryTerm(target="蒼井海斗", mode="keep", category="Actors"),
        },
    )
    item = TranslationItem(
        unit_id="u_cmp",
        source_text="デルカ・ヴァイスとデルカと蒼井海斗",
        bucket="DIALOGUE",
        protected_terms=("デルカ・ヴァイス", "デルカ", "蒼井海斗"),
    )
    assert _effective_protected_terms(item, base_profile, item.source_text, source_lang="ja") == (
        "蒼井海斗",
    )
    assert _effective_protected_terms(item, base_profile, item.source_text, source_lang="en") == (
        "デルカ・ヴァイス",
        "蒼井海斗",
    )

    keep_compound_profile = GameStyleProfile(
        game_title="TestJP",
        genre_and_tone="RPG",
        glossary={
            "デルカ": GlossaryTerm(target="Deruka", mode="translate", category="Actors"),
            "デルカ・ヴァイス": GlossaryTerm(
                target="デルカ・ヴァイス", mode="keep", category="Actors"
            ),
            "蒼井海斗": GlossaryTerm(target="蒼井海斗", mode="keep", category="Actors"),
        },
    )
    assert _effective_protected_terms(
        item, keep_compound_profile, item.source_text, source_lang="ja"
    ) == ("デルカ・ヴァイス", "蒼井海斗")

    scoped_profile = GameStyleProfile(
        game_title="TestJP",
        genre_and_tone="RPG",
        glossary={
            "デルカ": GlossaryTerm(
                target="Deruka", mode="translate", category="Actors", buckets=("UI_MENU",)
            ),
        },
    )
    dlg_item = item.model_copy(update={"protected_terms": ("デルカ・ヴァイス", "デルカ")})
    ui_item = dlg_item.model_copy(update={"bucket": "UI_MENU"})
    assert _effective_protected_terms(
        dlg_item, scoped_profile, dlg_item.source_text, source_lang="ja"
    ) == ("デルカ・ヴァイス", "デルカ")
    assert (
        _effective_protected_terms(ui_item, scoped_profile, ui_item.source_text, source_lang="ja")
        == ()
    )


def test_ai_subbatch_passes_eff_terms_to_postedit_and_qa(monkeypatch) -> None:
    from lokarpg.translators import ai_translator as ai_mod

    seen_protected: dict[str, list[tuple[str, ...]]] = {
        "cleanup_narrator": [],
        "fix_medal": [],
        "ellipsis": [],
        "strip_comma": [],
        "strip_dash": [],
        "qa": [],
    }
    orig_cleanup = ai_mod.cleanup_narrator_slang_in_text
    orig_medal = ai_mod.fix_medal_medan_in_text
    orig_ellipsis = ai_mod._normalize_jp_ellipsis_runs
    orig_comma = ai_mod.strip_comma_before_ellipsis
    orig_dash = ai_mod.strip_dash_before_ellipsis
    orig_qa = ai_mod.check_unit_qa

    def spy_cleanup(text, **kwargs):  # type: ignore[no-untyped-def]
        seen_protected["cleanup_narrator"].append(tuple(kwargs.get("protected_terms") or ()))
        return orig_cleanup(text, **kwargs)

    def spy_medal(text, **kwargs):  # type: ignore[no-untyped-def]
        seen_protected["fix_medal"].append(tuple(kwargs.get("protected_terms") or ()))
        return orig_medal(text, **kwargs)

    def spy_ellipsis(text, protected_terms=()):  # type: ignore[no-untyped-def]
        seen_protected["ellipsis"].append(tuple(protected_terms))
        return orig_ellipsis(text, protected_terms)

    def spy_comma(text, src, **kwargs):  # type: ignore[no-untyped-def]
        seen_protected["strip_comma"].append(tuple(kwargs.get("protected_terms") or ()))
        return orig_comma(text, src, **kwargs)

    def spy_dash(text, src, **kwargs):  # type: ignore[no-untyped-def]
        seen_protected["strip_dash"].append(tuple(kwargs.get("protected_terms") or ()))
        return orig_dash(text, src, **kwargs)

    def spy_qa(*args, **kwargs):  # type: ignore[no-untyped-def]
        seen_protected["qa"].append(tuple(kwargs.get("protected_terms") or ()))
        return orig_qa(*args, **kwargs)

    monkeypatch.setattr(ai_mod, "cleanup_narrator_slang_in_text", spy_cleanup)
    monkeypatch.setattr(ai_mod, "fix_medal_medan_in_text", spy_medal)
    monkeypatch.setattr(ai_mod, "_normalize_jp_ellipsis_runs", spy_ellipsis)
    monkeypatch.setattr(ai_mod, "strip_comma_before_ellipsis", spy_comma)
    monkeypatch.setattr(ai_mod, "strip_dash_before_ellipsis", spy_dash)
    monkeypatch.setattr(ai_mod, "check_unit_qa", spy_qa)

    from lokarpg.core.custom_rules import CustomQARules

    profile = GameStyleProfile(
        game_title="TestJP",
        genre_and_tone="RPG",
        glossary={
            "デルカ・ヴァイス": GlossaryTerm(
                target="Deruka Vaisu", mode="translate", category="Actors"
            ),
            "デルカ": GlossaryTerm(target="Deruka", mode="translate", category="Actors"),
            "蒼井海斗": GlossaryTerm(target="蒼井海斗", mode="keep", category="Actors"),
        },
    )
    custom_rules = CustomQARules(
        replacements=({"pattern": "デルカ・ヴァイス", "replacement": "Derka Weiss"},)
    )
    captured_prompts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_prompts.append(body["messages"][-1]["content"])
        payload = {
            "translations": [{"id": 0, "text": "デルカ・ヴァイス dan <T0> serta <T1> juga <T2>."}]
        }
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(payload)}}]
            },
        )

    cfg = _make_jp_ai_config()

    async def _run() -> tuple[TranslatedItemResult, TranslatedItemResult]:
        async with AITranslator(
            cfg,
            source_lang="ja",
            style_profile=profile,
            custom_qa_rules=custom_rules,
            client=AIClient(cfg, transport=httpx.MockTransport(handler), max_retries=0),
            qa_retry_enabled=False,
        ) as tr:
            item = TranslationItem(
                unit_id="u_eff",
                source_text="デルカ・ヴァイスとデルカと蒼井海斗。",
                bucket="DIALOGUE",
                protected_terms=("デルカ・ヴァイス", "デルカ", "蒼井海斗"),
            )
            res = await tr.translate_batch([item])
            from lokarpg.core.shield import normalize_for_translation
            from lokarpg.translators.ai_translator import _PreparedItem

            fb_item = item.model_copy(update={"unit_id": "u_eff_fb"})
            prep = _PreparedItem(
                index=0,
                item=fb_item,
                state=normalize_for_translation(
                    fb_item.source_text, bucket=fb_item.bucket, source_lang="ja"
                ),
                protected_terms=("蒼井海斗",),
            )
            fb_res = TranslatedItemResult(
                unit_id="u_eff_fb",
                source_text=fb_item.source_text,
                translated_text="fallback",
                origin="ai_cerdas",
                quarantined=True,
            )
            out_map: dict[str, TranslatedItemResult] = {}
            await tr._execute_subbatch(
                [prep],
                fmt="json_schema",
                prev_context=(),
                next_context=(),
                writer=None,
                results_by_unit=out_map,
                refused_by_unit={},
                stats={},
                qa_fallback=fb_res,
            )
            return res.results[0], out_map["u_eff_fb"]

    main_res, _fb_res = asyncio.run(_run())
    item_line = next(line for line in captured_prompts[0].splitlines() if line.startswith('{"id":'))
    item_payload = json.loads(item_line)
    assert item_payload["tags"] == {
        "<T0>": "Deruka Vaisu",
        "<T1>": "Deruka",
        "<T2>": "蒼井海斗",
    }
    # custom_replacements should fire because デルカ・ヴァイス is released from eff_terms.
    assert main_res.translated_text == "Derka Weiss dan Deruka Vaisu serta Deruka juga 蒼井海斗."
    for key, calls in seen_protected.items():
        assert calls, f"Expected calls for {key}"
        assert all(c == ("蒼井海斗",) for c in calls), f"{key} got raw terms: {calls}"


def test_free_google_effective_protected_terms_releases_jp_compound_via_shared_helper() -> None:
    from lokarpg.translators.free_google import FreeGoogleTranslator

    profile = GameStyleProfile(
        game_title="TestJP",
        genre_and_tone="RPG",
        glossary={
            "デルカ": GlossaryTerm(target="Deruka", mode="translate", category="Actors"),
            "蒼井・海斗": GlossaryTerm(target="蒼井・海斗", mode="keep", category="Actors"),
        },
    )
    tr = FreeGoogleTranslator(source_lang="ja", style_profile=profile)
    item = TranslationItem(
        unit_id="u1",
        source_text="デルカ・ヴァイスと蒼井・海斗。",
        bucket="DIALOGUE",
        protected_terms=("デルカ・ヴァイス", "デルカ", "蒼井・海斗"),
    )
    assert tr._effective_protected_terms(item) == ("蒼井・海斗",)


def test_active_keep_filter_releases_low_confidence_ja_actors_npcs_across_ai_and_free() -> None:
    from lokarpg.core.models import is_active_keep_glossary_term
    from lokarpg.translators.ai_translator import _effective_protected_terms
    from lokarpg.translators.free_google import FreeGoogleTranslator

    low_actor = GlossaryTerm(target="蒼井海斗", mode="keep", confidence="low", category="Actors")
    low_npc = GlossaryTerm(target="構成員", mode="keep", confidence="low", category="NPCs")
    high_actor = GlossaryTerm(target="黒木", mode="keep", confidence="high", category="Actors")
    low_custom = GlossaryTerm(target="特別語", mode="keep", confidence="low", category="Custom")
    tr_term = GlossaryTerm(target="Deruka", mode="translate", confidence="high", category="Actors")

    assert is_active_keep_glossary_term(low_actor, "ja") is False
    assert is_active_keep_glossary_term(low_npc, "ja") is False
    assert is_active_keep_glossary_term(high_actor, "ja") is True
    assert is_active_keep_glossary_term(low_custom, "ja") is True
    assert is_active_keep_glossary_term(tr_term, "ja") is False
    # EN->ID keeps all mode="keep" entries active regardless of confidence.
    assert is_active_keep_glossary_term(low_actor, "en") is True
    assert is_active_keep_glossary_term(low_npc, "en") is True

    profile = GameStyleProfile(
        game_title="TestJP",
        genre_and_tone="RPG",
        glossary={
            "蒼井海斗": low_actor,
            "構成員": low_npc,
            "黒木": high_actor,
            "特別語": low_custom,
        },
    )
    item = TranslationItem(
        unit_id="u_sp",
        source_text="蒼井海斗と構成員と黒木と特別語。",
        bucket="DIALOGUE",
        protected_terms=(),
    )
    assert _effective_protected_terms(item, profile, item.source_text, source_lang="ja") == (
        "特別語",
        "黒木",
    )
    assert _effective_protected_terms(item, profile, item.source_text, source_lang="en") == (
        "蒼井海斗",
        "構成員",
        "特別語",
        "黒木",
    )

    cfg = _make_jp_ai_config()
    ai_tr = AITranslator(cfg, source_lang="ja", style_profile=profile)
    assert ai_tr._is_protected_actor_label("蒼井海斗", item) is False
    assert ai_tr._is_protected_actor_label("黒木", item) is True

    free_tr = FreeGoogleTranslator(
        source_lang="ja",
        style_profile=profile,
        glossary_keep_terms=("蒼井海斗", "構成員", "黒木", "特別語"),
    )
    assert free_tr._glossary_keep_terms == ("黒木", "特別語")
    assert "蒼井海斗" not in free_tr._explicit_keep_terms_cf
    assert "構成員" not in free_tr._explicit_keep_terms_cf
    assert "黒木" in free_tr._explicit_keep_terms_cf
    assert "特別語" in free_tr._explicit_keep_terms_cf


def test_ai_translator_normalizes_jp_middle_dot_ornaments_after_restore_and_role_cache() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        user_content = body["messages"][-1]["content"]
        translations: list[dict[str, object]] = []
        for line in user_content.splitlines():
            if not line.startswith('{"id":'):
                continue
            row = json.loads(line)
            rid = row["id"]
            src = row["text"]
            if "これ話す" in src:
                out = "Ceritanya ini bakal panjang, nggak apa-apa?"
            elif "待って" in src:
                out = "Tunggu・・・・・・"
            elif "アリス・ボブ" in src:
                out = "アリス・ボブ"
            elif "こんにちは" in src:
                out = "Halo (´・ω・｀)"
            elif "役割" in src:
                out = "Peran"
            elif "見て" in src:
                out = src.replace("見て", "Cek") + " ya"
            else:
                out = src
            translations.append({"id": rid, "text": out})
        payload = {"translations": translations}
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(payload)}}]
            },
        )

    cfg = _make_jp_ai_config()

    async def _run() -> dict[str, str]:
        async with AITranslator(
            cfg,
            source_lang="ja",
            client=AIClient(cfg, transport=httpx.MockTransport(handler), max_retries=0),
            qa_retry_enabled=False,
        ) as tr:
            tr.speaker_role_cache["役割"] = "Peran"
            items = [
                TranslationItem(
                    unit_id="u_lead",
                    source_text="・・・・・・これ話すの長くなるけどいい？",
                    bucket="DIALOGUE",
                ),
                TranslationItem(
                    unit_id="u_trail",
                    source_text="待って・・・・・・",
                    bucket="DIALOGUE",
                ),
                TranslationItem(
                    unit_id="u_mid",
                    source_text="アリス・ボブ",
                    bucket="DIALOGUE",
                ),
                TranslationItem(
                    unit_id="u_kao",
                    source_text="こんにちは (´・ω・｀)",
                    bucket="DIALOGUE",
                ),
                TranslationItem(
                    unit_id="u_url",
                    source_text="見て https://example.com/a・・・・・・b",
                    bucket="DIALOGUE",
                ),
                TranslationItem(
                    unit_id="Map001:ev1:p0:cmd0:101:speaker",
                    source_text="・・・・・・役割",
                    bucket="UI_MENU",
                ),
            ]
            res = await tr.translate_batch(items)
            return {r.unit_id: r.translated_text for r in res.results}

    out = asyncio.run(_run())
    assert out["u_lead"] == "...Ceritanya ini bakal panjang, tidak apa-apa?"
    assert out["u_trail"] == "Tunggu..."
    assert out["u_mid"] == "アリス・ボブ"
    assert out["u_kao"] == "Halo (´・ω・｀)"
    assert out["u_url"] == "Cek https://example.com/a・・・・・・b ya"
    assert out["Map001:ev1:p0:cmd0:101:speaker"] == "...Peran"

    async def _run_en() -> str:
        en_cfg = _make_jp_ai_config()

        def en_handler(request: httpx.Request) -> httpx.Response:
            payload = {"translations": [{"id": 0, "text": "Hello"}]}
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {"finish_reason": "stop", "message": {"content": json.dumps(payload)}}
                    ]
                },
            )

        async with AITranslator(
            en_cfg,
            source_lang="en",
            client=AIClient(en_cfg, transport=httpx.MockTransport(en_handler), max_retries=0),
            qa_retry_enabled=False,
        ) as tr:
            res = await tr.translate_batch(
                [
                    TranslationItem(
                        unit_id="u_en", source_text="・・・・・・Hello", bucket="DIALOGUE"
                    )
                ]
            )
            return res.results[0].translated_text

    assert asyncio.run(_run_en()) == "・・・・・・Hello"
