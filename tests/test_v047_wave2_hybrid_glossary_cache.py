"""Wave 2 v0.4.7 TDD tests: BATTLE_LOG, JP displayName, glossary/furigana, cache, repair, tail."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path

import httpx
from pydantic import SecretStr

from lokarpg.core.cache import AsyncCacheWriter, TranslationCache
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
    UnitProgressRecord,
    UnitRepairRecord,
    apply_jp_entity_prereplace,
)
from lokarpg.core.shield import normalize_for_translation, restore_normalization
from lokarpg.translators.ai_client import AIProviderConfig
from lokarpg.translators.ai_translator import (
    AITranslator,
    TranslationItem,
    classify_hybrid_route,
)
from lokarpg.translators.chrome_bridge import ChromeBridgeTranslator
from lokarpg.translators.free_google import ShortPhraseDict
from lokarpg.translators.profiler import _parse_profiler_response


def _make_parsed_ja(
    tmp_path: Path,
    *,
    units: tuple[TextUnit, ...] = (),
    terms_by_table: dict[str, tuple[str, ...]] | None = None,
) -> ParsedProject:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    profile = ProjectProfile(
        project_root=tmp_path,
        app_root=tmp_path,
        data_dir=data_dir,
        engine="mz",
        game_title="Wave2JP",
        plugins=PluginFlags(),
        font=FontInfo(),
        database=DatabaseTerms(terms_by_table=terms_by_table or {}),
    )
    return ParsedProject(profile=profile, units=units, logic_scan=LogicScanReport())


# ---------------------------------------------------------------------------
# 1. Wave 1.1: States.json message3/4 + MZ Skills.json %2 + custom_tags
# ---------------------------------------------------------------------------


def test_w2_1_ja_short_phrases_battle_log_states_and_mz_percent2_and_custom_tags() -> None:
    sp = ShortPhraseDict(source_lang="ja")
    expected_entries = (
        "は毒に苦しんでいる！",
        "の毒が消えた！",
        "は暗闇の中にいる…",
        "の暗闇が晴れた！",
        "は沈黙している…",
        "の沈黙が解けた！",
        "は激昂している！",
        "は正気に戻った！",
        "は混乱している！",
        "は魅了されている！",
        "は眠っている。",
        "は目を覚ました！",
        "は立ち上がった！",
        "は%2を唱えた！",
        "は%2を使った！",
        "は%2を放った！",
        "は%2を繰り出した！",
        "は%1を放った！",
        "は%1を繰り出した！",
    )
    for phrase in expected_entries:
        hit = sp.lookup(phrase, "BATTLE_LOG")
        assert hit is not None and hit.strip(), f"Missing BATTLE_LOG entry for {phrase!r}"

    # Verify %1 outer-tag peeling + MZ %2 + Wave 1 no double leading space.
    mz_hit = sp.lookup("%1は%2を唱えた！", "BATTLE_LOG")
    assert mz_hit is not None
    assert mz_hit.startswith("%1 ") and "%2" in mz_hit and "  " not in mz_hit

    st_state = normalize_for_translation(
        " は毒に苦しんでいる！", bucket="BATTLE_LOG", source_lang="ja"
    )
    state_hit = sp.lookup(st_state.normalized_body, "BATTLE_LOG")
    assert state_hit is not None
    restored = restore_normalization(state_hit, st_state)
    assert not restored.startswith("  ")

    # AITranslator short_phrases lookup must pass custom_tags so outer custom tag peels cleanly.
    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="test-model",
        base_url="http://127.0.0.1:1234/v1",
        api_key=SecretStr("sk-test-123456"),
    )
    api_calls = 0

    def handler(_req: httpx.Request) -> httpx.Response:
        nonlocal api_calls
        api_calls += 1
        return httpx.Response(500, json={"error": "should not call API"})

    async def run() -> None:
        tr = AITranslator(
            cfg,
            transport=httpx.MockTransport(handler),
            source_lang="ja",
            custom_tags=("fx",),
        )
        try:
            res = await tr.translate_batch(
                [
                    TranslationItem(
                        unit_id="u_custom_bl",
                        source_text="<fx>は%2を唱えた！",
                        bucket="BATTLE_LOG",
                        speaker="",
                        file_name="Skills.json",
                    )
                ]
            )
            assert api_calls == 0
            assert res.stats["short_phrase_hits"] == 1
            assert res.results[0].translated_text.startswith("<fx>")
            assert "%2" in res.results[0].translated_text
        finally:
            await tr.aclose()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 2. Wave 1.2: JP displayName routes to AI after skip_translation check
# ---------------------------------------------------------------------------


def test_w2_2_classify_hybrid_route_jp_display_name_ai_and_skip_guard() -> None:
    jp_map_title = TranslationItem(
        unit_id="Map001.json:displayName",
        source_text="裏路地の図書館",
        bucket="UI_MENU",
        speaker="",
        file_name="Map001.json",
        event_id="displayName",
    )
    assert classify_hybrid_route(jp_map_title, source_lang="ja") == "ai"

    # Non-translatable JP displayName must still short-circuit to "free" (skip_translation).
    jp_numeric_title = TranslationItem(
        unit_id="Map002.json:displayName",
        source_text="--- 101 ---",
        bucket="UI_MENU",
        speaker="",
        file_name="Map002.json",
        event_id="displayName",
    )
    assert classify_hybrid_route(jp_numeric_title, source_lang="ja") == "free"

    # English displayName stays on "free" (no regression for EN Hybrid tests).
    en_map_title = TranslationItem(
        unit_id="Map001.json:displayName",
        source_text="Quiet Crossroads",
        bucket="UI_MENU",
        speaker="",
        file_name="Map001.json",
        event_id="displayName",
    )
    assert classify_hybrid_route(en_map_title, source_lang="en") == "free"


# ---------------------------------------------------------------------------
# 3. Wave 1.4 & P1-10: Latin-only coercion, katakana boundary, furigana filter
# ---------------------------------------------------------------------------


def test_w2_3_profiler_latin_coercion_katakana_boundary_and_furigana_actor_filter(
    tmp_path: Path,
) -> None:
    # (a) Katakana boundary guard in apply_jp_entity_prereplace.
    replaced = apply_jp_entity_prereplace(
        "ルナはルナティックと戦った。",
        {"ルナ": "Luna"},
    )
    assert "Luna" in replaced
    assert "ルナティック" in replaced, f"Katakana substring corrupted longer word: {replaced!r}"

    # (b) Profiler Latin-only coercion & P1-10 furigana actor/speaker filtering.
    parsed = _make_parsed_ja(
        tmp_path,
        units=(
            TextUnit(
                unit_id="u1",
                file_name="Map001.json",
                location="e1",
                bucket="DIALOGUE",
                speaker="夜川涼巳",
                source_text=(
                    "夜川涼巳（よるかわ すずみ）は図書館（としょかん）で魔法（まほう）を使った。"
                ),
            ),
            TextUnit(
                unit_id="u2",
                file_name="Map001.json",
                location="e2",
                bucket="DIALOGUE",
                speaker="NARRATOR",
                source_text="異世界（いせかい）の扉が開いた。",
            ),
        ),
        terms_by_table={"Actors": ("夜川涼巳",)},
    )
    raw = json.dumps(
        {
            "genre_and_tone": "JRPG",
            "glossary": {
                # Valid Latin target on mode="keep" katakana term -> coerced to mode="translate".
                "バックルーム": {
                    "target": "Backroom",
                    "mode": "keep",
                    "confidence": "high",
                    "category": "locations",
                },
                # Non-Latin target on mode="keep" -> still dropped.
                "ダンジョン": {
                    "target": "ダンジョン",
                    "mode": "keep",
                    "confidence": "high",
                    "category": "locations",
                },
                # Non-Latin target on mode="translate" -> dropped.
                "スライム": {
                    "target": "スライム",
                    "mode": "translate",
                    "confidence": "high",
                    "category": "Enemies",
                },
            },
        }
    )
    profile = _parse_profiler_response(raw, parsed, source_lang="ja")
    assert "バックルーム" in profile.glossary
    assert profile.glossary["バックルーム"].mode == "translate"
    assert profile.glossary["バックルーム"].target == "Backroom"
    assert "ダンジョン" not in profile.glossary
    assert "スライム" not in profile.glossary

    # P1-10: Actor furigana promoted; common-noun furigana must NOT become category="Actors".
    assert "夜川涼巳" in profile.glossary
    assert profile.glossary["夜川涼巳"].target == "Yorukawa Suzumi"
    assert "図書館" not in profile.glossary
    assert "魔法" not in profile.glossary
    assert "異世界" not in profile.glossary


# ---------------------------------------------------------------------------
# 4. Wave 1.5 Ringan: Deterministic short-unit / entity lock in AITranslator
# ---------------------------------------------------------------------------


def test_w2_4_ai_translator_deterministic_short_unit_entity_lock() -> None:
    style = GameStyleProfile(
        genre_and_tone="Mystery",
        glossary={
            "夜川涼巳": GlossaryTerm(
                target="Yorukawa Suzumi",
                mode="translate",
                confidence="high",
                category="Actors",
            ),
            "バックルーム": GlossaryTerm(
                target="Backroom",
                mode="translate",
                confidence="high",
                category="Maps",
            ),
            "怪しい部屋": GlossaryTerm(
                target="Ruang Mencurigakan",
                mode="translate",
                confidence="low",
                category="Maps",
            ),
        },
    )
    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="test-model",
        base_url="http://127.0.0.1:1234/v1",
        api_key=SecretStr("sk-test-123456"),
        output_format="jsonl",
    )
    seen_prompts: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        user_content = body["messages"][-1]["content"]
        seen_prompts.append(user_content)
        reply = "<T0>" if "<T0>" in user_content else "Ruangan Aneh"
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps({"id": 0, "text": reply}) + "\n",
                        },
                        "finish_reason": "stop",
                    }
                ]
            },
        )

    async def run() -> None:
        tr = AITranslator(
            cfg,
            style_profile=style,
            transport=httpx.MockTransport(handler),
            source_lang="ja",
        )
        try:
            res = await tr.translate_batch(
                [
                    TranslationItem(
                        unit_id="Map001.json:displayName",
                        source_text="バックルーム",
                        bucket="UI_MENU",
                        speaker="",
                        file_name="Map001.json",
                        event_id="displayName",
                    ),
                    TranslationItem(
                        unit_id="Map001.json:ev1:p0:0:speaker",
                        source_text="夜川涼巳",
                        bucket="DIALOGUE",
                        speaker="",
                        file_name="Map001.json",
                        event_id="ev1",
                    ),
                    # Low-confidence glossary entry must still go to LLM.
                    TranslationItem(
                        unit_id="Map002.json:displayName",
                        source_text="怪しい部屋",
                        bucket="UI_MENU",
                        speaker="",
                        file_name="Map002.json",
                        event_id="displayName",
                    ),
                ]
            )
            by_id = {r.unit_id: r.translated_text for r in res.results}
            assert by_id["Map001.json:displayName"] == "Backroom"
            assert by_id["Map001.json:ev1:p0:0:speaker"] == "Yorukawa Suzumi"
            assert by_id["Map002.json:displayName"] == "Ruang Mencurigakan"
            assert len(seen_prompts) == 1
            assert "バックルーム" not in seen_prompts[0]
            assert "夜川涼巳" not in seen_prompts[0]
        finally:
            await tr.aclose()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 5. P1-9: ChromeBridgeTranslator JP parity & per-batch source_lang
# ---------------------------------------------------------------------------


def test_w2_5_chrome_bridge_accepts_jp_entity_params_and_batch_source_lang() -> None:
    bridge = ChromeBridgeTranslator(
        source_lang="ja",
        unlocked_actor_terms=("スズミ",),
        jp_entity_mode="keep_katakana",
    )
    assert bridge.jp_entity_mode == "keep_katakana"
    assert "スズミ".casefold() in bridge._free_unlocked_terms_cf

    async def run() -> None:
        task = asyncio.create_task(
            bridge._translate_texts(["テスト"], fmt="text", stats={"api_calls": 0})
        )
        claimed = await bridge.claim_next_batch(timeout=2.0)
        assert claimed is not None
        assert claimed["source_lang"] == "ja"
        batch_obj = bridge._active_batches[claimed["batch_id"]]
        assert batch_obj.source_lang == "ja"
        await bridge.submit_batch_result(claimed["batch_id"], translations=["Tes"])
        out = await task
        assert out == ["Tes"]
        await bridge.aclose()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 6. Wave 3.1, S7 & P1-7: Cache fast-path, async close, reset_job_progress unit_keys
# ---------------------------------------------------------------------------


def test_w2_6_cache_fast_path_preserves_rejected_repairs_and_reset_syncs_keys(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "wave2_cache.db"
    with TranslationCache(db_path) as cache:
        cache.create_job("j1", tmp_path, mode="ai_cerdas", provider="gemini", model_id="m")
        cache.register_job_units(
            "j1",
            [
                UnitProgressRecord(
                    job_id="j1",
                    unit_id="u1",
                    file_name="Map001.json",
                    cache_key="old_en_key",
                    status="translated",
                )
            ],
        )
        # Empty human_edit & unit_repairs: snapshot fast-path returns empty dicts cleanly.
        snap_empty = cache.load_resolution_snapshot(
            "j1",
            ["old_en_key"],
            tm_keys=[("h1", "DIALOGUE")],
            repair_keys=[("u1", "h1")],
            source_lang="ja",
        )
        assert snap_empty.human_tm == {}
        assert snap_empty.repairs == {}

        # Rejected repair row MUST still be returned by load_resolution_snapshot (no status filter).
        cache.upsert_unit_repairs(
            [
                UnitRepairRecord(
                    job_id="j1",
                    unit_id="u1",
                    source_lang="ja",
                    source_hash="h1",
                    status="rejected",
                    origin_tier="mt",
                    original_text="Draft",
                    repaired_text=None,
                    attempts=1,
                    last_error="user_rejected",
                )
            ]
        )
        snap_rej = cache.load_resolution_snapshot(
            "j1",
            ["old_en_key"],
            tm_keys=[("h1", "DIALOGUE")],
            repair_keys=[("u1", "h1")],
            source_lang="ja",
        )
        assert ("u1", "h1") in snap_rej.repairs
        assert snap_rej.repairs[("u1", "h1")].status == "rejected"
        assert snap_rej.repairs[("u1", "h1")].last_error == "user_rejected"

        # P1-7: reset_job_progress with unit_keys updates cache_key atomically.
        cache.reset_job_progress("j1", unit_keys={"u1": "new_ja_key"})
        prog = cache.get_unit_progress_map("j1")["u1"]
        assert prog.status == "pending"
        assert prog.cache_key == "new_ja_key"


def test_w2_6_async_cache_writer_close_does_not_block_event_loop(tmp_path: Path) -> None:
    async def run() -> None:
        with TranslationCache(tmp_path / "async_close.db") as cache:
            writer = AsyncCacheWriter(cache)
            await writer.__aenter__()
            ev = threading.Event()
            writer._in_flight_done = ev
            ticks = 0

            async def heartbeat() -> None:
                nonlocal ticks
                while True:
                    await asyncio.sleep(0.02)
                    ticks += 1

            def release_later() -> None:
                time.sleep(0.35)
                ev.set()

            hb = asyncio.create_task(heartbeat())
            await asyncio.sleep(0)
            t = threading.Thread(target=release_later, daemon=True)
            t.start()
            await writer.close()
            ticks_during_close = ticks
            hb.cancel()
            await asyncio.gather(hb, return_exceptions=True)
            t.join(timeout=2.0)
            # If close() blocked the event loop synchronously, heartbeat could not tick during wait.
            assert ticks_during_close >= 2

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 7. Speed #3: Parallel repair_chunks via gather_or_cancel
# ---------------------------------------------------------------------------


def test_w2_7_parallel_repair_chunks_run_concurrently() -> None:
    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="test-model",
        base_url="http://127.0.0.1:1234/v1",
        api_key=SecretStr("sk-test-123456"),
        concurrency=3,
    )
    in_flight_repair = 0
    max_in_flight_repair = 0

    async def handler(req: httpx.Request) -> httpx.Response:
        nonlocal in_flight_repair, max_in_flight_repair
        body = json.loads(req.content.decode("utf-8"))
        user_msg = body["messages"][-1]["content"]
        is_repair = "Item id=" in user_msg
        if is_repair:
            in_flight_repair += 1
            max_in_flight_repair = max(max_in_flight_repair, in_flight_repair)
            await asyncio.sleep(0.08)
            in_flight_repair -= 1
            lines = [
                json.dumps({"id": idx, "text": f"Terjemahan benar {idx}."})
                for idx in range(user_msg.count('"id":'))
            ]
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": "\n".join(lines)}, "finish_reason": "stop"}]
                },
            )
        # Initial batch returns JP leak so all 20 items enter repair_queue (>=2 chunks of 15 + 5).
        count = user_msg.count('"id":')
        lines = [json.dumps({"id": idx, "text": f"テスト残り {idx}"}) for idx in range(count)]
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "\n".join(lines)}, "finish_reason": "stop"}]},
        )

    async def run() -> None:
        tr = AITranslator(
            cfg,
            transport=httpx.MockTransport(handler),
            source_lang="ja",
            max_batch_items=20,
        )
        try:
            items = [
                TranslationItem(
                    unit_id=f"u_{i}",
                    source_text=f"これはテストの文{i}です。",
                    bucket="DIALOGUE",
                    speaker="Hero",
                    file_name="Map001.json",
                    event_id="ev1",
                )
                for i in range(20)
            ]
            res = await tr.translate_batch(items)
            assert len(res.results) == 20
            assert max_in_flight_repair >= 2, (
                f"Expected repair chunks concurrently, got max_in_flight={max_in_flight_repair}"
            )
        finally:
            await tr.aclose()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 8. Speed #4: Dynamic tail grace for large batches & intra-file oversized tail packing
# ---------------------------------------------------------------------------


def test_w2_8_dynamic_tail_grace_and_intra_file_oversized_tail_packing() -> None:
    cfg = AIProviderConfig(
        provider="gemini",
        model_id="gemini-3.5-flash-lite",
        api_key=SecretStr("AIzaWave2TailPackingTest12345"),
    )
    tr = AITranslator(cfg, max_batch_items=50, max_batch_tokens=4000, micro_scene_max_items=50)

    # Dynamic grace at eff=50: 50 // 6 = 8 -> 57 items in one scene absorb into single batch [57].
    big_scene = [
        TranslationItem(
            unit_id=f"big_{i}",
            file_name="Map001.json",
            event_id="ev1",
            speaker="Hero",
            source_text=f"Short line {i}.",
            bucket="DIALOGUE",
        )
        for i in range(57)
    ]
    batches_57 = tr._build_scene_batches(big_scene, list(range(57)), effective_max_items=50)
    assert [len(b.indices) for b in batches_57] == [57]

    # Oversized scene (60 -> [50, 10]) followed by same-file micro-scene (12) packs tail: [50, 22].
    ev1_items = [
        TranslationItem(
            unit_id=f"ev1_{i}",
            file_name="Map001.json",
            event_id="ev1",
            speaker="Hero",
            source_text=f"Dialogue {i}.",
            bucket="DIALOGUE",
        )
        for i in range(60)
    ]
    ev2_items = [
        TranslationItem(
            unit_id=f"ev2_{i}",
            file_name="Map001.json",
            event_id="ev2",
            speaker="Mage",
            source_text=f"Reply {i}.",
            bucket="DIALOGUE",
        )
        for i in range(12)
    ]
    combined = ev1_items + ev2_items
    batches_pack = tr._build_scene_batches(
        combined, list(range(len(combined))), effective_max_items=50
    )
    assert [len(b.indices) for b in batches_pack] == [50, 22]

    # Cross-file micro-scene must NOT pack onto the oversized scene's tail (intra-file only).
    other_file_items = [
        TranslationItem(
            unit_id=f"m2_{i}",
            file_name="Map002.json",
            event_id="ev1",
            speaker="NPC",
            source_text=f"Other map {i}.",
            bucket="DIALOGUE",
        )
        for i in range(5)
    ]
    cross = ev1_items + other_file_items
    batches_cross = tr._build_scene_batches(cross, list(range(len(cross))), effective_max_items=50)
    assert [len(b.indices) for b in batches_cross] == [50, 10, 5]
