"""TDD tests for v0.4.4 Wave 4: JP BATTLE_LOG dangling verb repair, prompt, and :jp3 bump."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from lokarpg.core.models import TranslationItem
from lokarpg.translators.ai_client import AIProviderConfig
from lokarpg.translators.ai_translator import _JA_ID_PRAGMATIC_RULES, AITranslator


def _make_cfg() -> AIProviderConfig:
    return AIProviderConfig(
        provider="openai_compat",
        model_id="test-model",
        api_key="test-token",
        base_url="https://example.invalid/v1",
    )


def _make_battle_log_item(source_text: str, unit_id: str = "bl_1") -> TranslationItem:
    return TranslationItem(
        unit_id=unit_id,
        file_name="States.json",
        bucket="BATTLE_LOG",
        speaker="NARRATOR",
        source_text=source_text,
    )


def _json_response(rows: list[dict[str, object]]) -> httpx.Response:
    lines = [json.dumps(row, ensure_ascii=False) for row in rows]
    return httpx.Response(
        200,
        json={
            "choices": [
                {
                    "message": {"content": "\n".join(lines)},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 20, "completion_tokens": 10},
        },
    )


@pytest.mark.parametrize(
    ("src", "candidate", "expected"),
    [
        ("を激昂させた！", "membuat ", True),
        ("を暗闇に閉ざした！", "menyelimuti ", True),
        ("を毒状態にした！", "meracuni", True),
        ("に眠りをもたらした！", "menidurkan!", True),
        ("は眠ってしまった！", "tertidur!", False),
        ("は攻撃した！", "menyerang!", False),
        ("を激昂させた！", " menjadi mengamuk!", False),
        ("を毒状態にした！", " terkena racun!", False),
    ],
)
def test_is_dangling_jp_battle_log_verb(src: str, candidate: str, expected: bool) -> None:
    from lokarpg.translators.ai_translator import _is_dangling_jp_battle_log_verb

    assert _is_dangling_jp_battle_log_verb(src, candidate) is expected


def test_battle_log_dangling_verb_repairs_once_and_accepts_complete() -> None:
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return _json_response([{"id": 0, "text": "membuat "}])
        return _json_response([{"id": 0, "text": " membatu!"}])

    async def _run():
        async with AITranslator(
            _make_cfg(),
            transport=httpx.MockTransport(handler),
            source_lang="ja",
            qa_retry_enabled=True,
        ) as tr:
            return await tr.translate_batch([_make_battle_log_item("を石化させた！")])

    batch = asyncio.run(_run())
    assert calls == 2
    res = batch.results[0]
    assert res.translated_text.strip() == "membatu!"
    assert "qa_midword_truncation" not in res.qa_flags


def test_battle_log_dangling_verb_stops_after_one_repair_and_flags() -> None:
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return _json_response([{"id": 0, "text": "membuat "}])

    async def _run():
        async with AITranslator(
            _make_cfg(),
            transport=httpx.MockTransport(handler),
            source_lang="ja",
            qa_retry_enabled=True,
        ) as tr:
            return await tr.translate_batch([_make_battle_log_item("を石化させた！")])

    batch = asyncio.run(_run())
    assert calls == 2
    res = batch.results[0]
    assert "qa_midword_truncation" in res.qa_flags


def test_battle_log_complete_short_output_triggers_no_retry() -> None:
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return _json_response([{"id": 0, "text": "tertidur!"}, {"id": 1, "text": "menyerang!"}])

    async def _run():
        async with AITranslator(
            _make_cfg(),
            transport=httpx.MockTransport(handler),
            source_lang="ja",
            qa_retry_enabled=True,
        ) as tr:
            return await tr.translate_batch(
                [
                    _make_battle_log_item("は眠ってしまった！", unit_id="bl_sleep"),
                    _make_battle_log_item("は攻撃した！", unit_id="bl_atk"),
                ]
            )

    batch = asyncio.run(_run())
    assert calls == 1
    assert all("qa_midword_truncation" not in r.qa_flags for r in batch.results)


def test_jp_pragmatic_rules_include_battle_log_guidance_and_en_unchanged() -> None:
    assert "BATTLE_LOG" in _JA_ID_PRAGMATIC_RULES
    assert "States.message" in _JA_ID_PRAGMATIC_RULES

    # EN translator prompt must not contain JP BATTLE_LOG rules.
    captured_en_system = ""

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal captured_en_system
        body = json.loads(request.content.decode("utf-8"))
        captured_en_system = body["messages"][0]["content"]
        return _json_response([{"id": 0, "text": "Halo!"}])

    async def _run():
        async with AITranslator(
            _make_cfg(),
            transport=httpx.MockTransport(handler),
            source_lang="en",
        ) as tr:
            await tr.translate_batch([_make_battle_log_item(" attacked!", unit_id="en_1")])

    asyncio.run(_run())
    assert "States.message" not in captured_en_system


def test_effective_prompt_ver_bumps_ja_to_jp3_en_unchanged() -> None:
    tr_ja = AITranslator(_make_cfg(), source_lang="ja")
    tr_ja_pre = AITranslator(_make_cfg(), source_lang="ja", jp_entity_mode="prereplace")
    tr_en = AITranslator(_make_cfg(), source_lang="en")

    assert tr_ja.effective_prompt_ver.endswith(":jp4")
    assert tr_ja_pre.effective_prompt_ver.endswith(":jp4:prereplace")
    assert ":jp4" not in tr_en.effective_prompt_ver
    assert ":jp3" not in tr_en.effective_prompt_ver
    assert ":jp2" not in tr_en.effective_prompt_ver
