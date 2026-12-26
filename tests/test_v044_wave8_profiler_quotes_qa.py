"""TDD tests for v0.4.4 Wave 8: profiler Maps, actor note filter, quote repair, JP numbers."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lokarpg.core.models import (
    DatabaseTerms,
    FontInfo,
    LogicScanReport,
    ParsedProject,
    PluginFlags,
    ProjectProfile,
    TextUnit,
)
from lokarpg.core.qa import check_unit_qa
from lokarpg.engines.rm_json.inspector import inspect_project
from lokarpg.translators.ai_client import AIProviderConfig
from lokarpg.translators.ai_translator import AITranslator
from lokarpg.translators.profiler import _build_profiler_prompts


def _make_parsed(tmp_path: Path, units: tuple[TextUnit, ...]) -> ParsedProject:
    profile = ProjectProfile(
        project_root=tmp_path,
        app_root=tmp_path,
        data_dir=tmp_path / "data",
        game_title="TestGame",
        plugins=PluginFlags(),
        font=FontInfo(family="GameFont", has_indonesian_diacritics=True, font_file=None),
        database=DatabaseTerms(),
    )
    return ParsedProject(profile=profile, logic_scan=LogicScanReport(), units=units)


def _make_ai_cfg() -> AIProviderConfig:
    return AIProviderConfig(
        provider="openai_compat",
        model_id="test-model",
        api_key="test-token",
        base_url="https://example.invalid/v1",
    )


def test_profiler_includes_unique_map_display_names_ja_only(tmp_path: Path) -> None:
    units = tuple(
        [
            TextUnit(
                unit_id=f"map_{i}",
                file_name=f"Map{i:03d}.json",
                location="displayName",
                bucket="UI_MENU",
                speaker="NARRATOR",
                source_text=f"ダンジョン{i % 32}" if i < 34 else "ダンジョン0",
            )
            for i in range(36)
        ]
        + [
            TextUnit(
                unit_id="dlg_1",
                file_name="Map001.json",
                location="e1",
                bucket="DIALOGUE",
                speaker="Hero",
                source_text="こんにちは",
            )
        ]
    )
    parsed = _make_parsed(tmp_path, units)
    sys_ja, usr_ja = _build_profiler_prompts(parsed, list(units[:1]), {}, source_lang="ja")
    payload_ja = json.loads(usr_ja)
    maps = payload_ja["database_terms"]["Maps"]
    assert len(maps) == 30
    assert maps[0] == "ダンジョン0"
    assert maps[1] == "ダンジョン1"
    assert len(maps) == len(set(maps))
    assert "katakana" in sys_ja.lower()
    assert "Maps" in sys_ja

    _sys_en, usr_en = _build_profiler_prompts(parsed, list(units[:1]), {}, source_lang="en")
    payload_en = json.loads(usr_en)
    assert "Maps" not in payload_en["database_terms"]


def test_inspector_filters_developer_slot_notes_and_keeps_valid_actors(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "System.json").write_text(
        json.dumps({"gameTitle": "TestGame", "currencyUnit": "G"}), encoding="utf-8"
    )
    (data_dir / "Actors.json").write_text(
        json.dumps(
            [
                None,
                {"id": 1, "name": "150まで使用できる", "nickname": ""},
                {"id": 2, "name": "テスト用キャラ", "nickname": ""},
                {"id": 3, "name": "未使用", "nickname": ""},
                {"id": 4, "name": "Actor_01", "nickname": ""},
                {"id": 5, "name": "2B", "nickname": ""},
                {"id": 6, "name": "9S", "nickname": ""},
                {"id": 7, "name": "スズミン", "nickname": ""},
                {"id": 8, "name": "夜川涼巳", "nickname": ""},
                {"id": 9, "name": "よんねこ1_1", "nickname": ""},
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    profile = inspect_project(tmp_path)
    actors = profile.database.terms_by_table.get("Actors", ())
    for bad in ("150まで使用できる", "テスト用キャラ", "未使用", "Actor_01", "よんねこ1_1"):
        assert bad not in actors
    for good in ("2B", "9S", "スズミン", "夜川涼巳"):
        assert good in actors


def test_repair_unclosed_jp_quote_and_jp4_prompt_ver() -> None:
    from lokarpg.l10n.en_id.postedit import repair_unclosed_jp_quote

    assert repair_unclosed_jp_quote('Pa: "Isi kalimat,', "パ「文の内容」") == 'Pa: "Isi kalimat,"'
    assert repair_unclosed_jp_quote('Pa: "Isi kalimat."', "パ「文の内容」") == 'Pa: "Isi kalimat."'
    # Separate 2-box dialogue without closing 」 must NOT be altered.
    assert (
        repair_unclosed_jp_quote('＊"Skill memiliki kecocokan', "＊「スキルには相性がある")
        == '＊"Skill memiliki kecocokan'
    )

    tr_ja = AITranslator(_make_ai_cfg(), source_lang="ja")
    tr_ja_pre = AITranslator(_make_ai_cfg(), source_lang="ja", jp_entity_mode="prereplace")
    tr_en = AITranslator(_make_ai_cfg(), source_lang="en")
    assert tr_ja.effective_prompt_ver.endswith(":jp4")
    assert tr_ja_pre.effective_prompt_ver.endswith(":jp4:prereplace")
    assert ":jp4" not in tr_en.effective_prompt_ver


@pytest.mark.parametrize(
    ("src", "dst"),
    [
        ("1回戦突破！", "Lolos babak pertama!"),
        ("2回戦突破！", "Lolos babak kedua!"),
        ("2026年の5月中旬", "pertengahan Mei 2026"),
        ("6月末まで", "hingga akhir Juni"),
        ("1年計画", "rencana satu tahun"),
        ("1匹目に対して2匹目", "monster kedua ke monster pertama"),
    ],
)
def test_qa_reconcile_jp_months_and_indonesian_ordinals(src: str, dst: str) -> None:
    unit = TextUnit(
        unit_id="u_num",
        file_name="Map001.json",
        location="e1",
        bucket="DIALOGUE",
        speaker="Hero",
        source_text=src,
    )
    codes = {
        i.code
        for i in check_unit_qa(
            unit, dst, source_lang="ja", only_codes=frozenset({"qa_lost_number"})
        )
    }
    assert "qa_lost_number" not in codes


@pytest.mark.parametrize(
    ("src", "dst"),
    [
        ("2026年の5月中旬", "pertengahan Mei"),
        ("HPを300回復", "Memulihkan HP"),
    ],
)
def test_qa_reconcile_jp_numbers_still_flags_missing_digits(src: str, dst: str) -> None:
    unit = TextUnit(
        unit_id="u_num_bad",
        file_name="Map001.json",
        location="e1",
        bucket="DIALOGUE",
        speaker="Hero",
        source_text=src,
    )
    codes = {
        i.code
        for i in check_unit_qa(
            unit, dst, source_lang="ja", only_codes=frozenset({"qa_lost_number"})
        )
    }
    assert "qa_lost_number" in codes
