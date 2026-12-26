"""Wave 5 TDD tests: offline Hybrid JP anti-regressions (States BATTLE_LOG & displayName)."""

from __future__ import annotations

import httpx
import pytest
from pydantic import SecretStr

from lokarpg.core.models import GameStyleProfile, GlossaryTerm, TranslationItem
from lokarpg.translators.ai_client import AIProviderConfig
from lokarpg.translators.ai_translator import AITranslator, classify_hybrid_route
from lokarpg.translators.free_google import FreeGoogleTranslator


@pytest.mark.anyio
async def test_w5_hybrid_jp_states_battle_log_lines_not_lost_or_quarantined() -> None:
    """States.json JP BATTLE_LOG lines resolve cleanly via short_phrases with zero network calls."""
    items = [
        TranslationItem(
            unit_id="States:1:message4",
            source_text="の沈黙が解けた！",
            bucket="BATTLE_LOG",
            file_name="States.json",
        ),
        TranslationItem(
            unit_id="States:2:message3",
            source_text="は眠っている。",
            bucket="BATTLE_LOG",
            file_name="States.json",
        ),
        TranslationItem(
            unit_id="States:2:message4",
            source_text="は目を覚ました！",
            bucket="BATTLE_LOG",
            file_name="States.json",
        ),
        TranslationItem(
            unit_id="States:3:message4",
            source_text="%1の沈黙が解けた！",
            bucket="BATTLE_LOG",
            file_name="States.json",
        ),
    ]

    network_calls = 0

    def forbid_network(_request: httpx.Request) -> httpx.Response:
        nonlocal network_calls
        network_calls += 1
        raise AssertionError("Unexpected network call for deterministic JP States BATTLE_LOG")

    async with FreeGoogleTranslator(
        transport=httpx.MockTransport(forbid_network),
        source_lang="ja",
    ) as free_tr:
        res = await free_tr.translate_batch(items)

    assert network_calls == 0
    assert len(res.results) == len(items)
    by_id = {r.unit_id: r for r in res.results}
    for it in items:
        r = by_id[it.unit_id]
        assert r.quarantined is False, f"{it.unit_id} unexpectedly quarantined: {r.qa_flags}"
        assert r.translated_text.strip(), f"{it.unit_id} translated_text must not be empty"
        assert r.translated_text != it.source_text
    assert "%1" in by_id["States:3:message4"].translated_text


@pytest.mark.anyio
async def test_w5_hybrid_jp_display_name_routes_to_ai_and_honors_stage1_glossary() -> None:
    """JP Map displayName ('バックルーム') routes to AI and honors Stage-1 glossary ('Backroom')."""
    item = TranslationItem(
        unit_id="Map001:displayName",
        source_text="バックルーム",
        bucket="UI_MENU",
        file_name="Map001.json",
        event_id="displayName",
    )
    assert classify_hybrid_route(item, source_lang="ja") == "ai"

    profile = GameStyleProfile(
        game_title="Suzumin Backroom",
        genre_and_tone="Horror mystery RPG",
        glossary={
            "バックルーム": GlossaryTerm(
                target="Backroom",
                mode="translate",
                category="Locations",
                confidence="high",
                buckets=("UI_MENU", "DIALOGUE"),
            )
        },
    )

    network_calls = 0

    def forbid_network(_request: httpx.Request) -> httpx.Response:
        nonlocal network_calls
        network_calls += 1
        raise AssertionError("Expected deterministic Stage-1 entity lock without LLM call")

    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-4o-mini",
        base_url="https://api.example.com/v1",
        api_key=SecretStr("sk-w5-test"),
    )
    async with AITranslator(
        cfg,
        style_profile=profile,
        transport=httpx.MockTransport(forbid_network),
        source_lang="ja",
    ) as ai_tr:
        batch = await ai_tr.translate_batch([item])

    assert network_calls == 0
    assert len(batch.results) == 1
    result = batch.results[0]
    assert result.quarantined is False
    assert result.translated_text == "Backroom"
    assert "ruang belakang" not in result.translated_text.lower()
