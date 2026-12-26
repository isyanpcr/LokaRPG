"""Unit tests for Phase 1 JP -> ID foundation contracts (v0.4.1)."""

from __future__ import annotations

import json
import time
from pathlib import Path

from lokarpg._paths import EN_ID_DATA_DIR, JA_ID_DATA_DIR, get_data_dir
from lokarpg.core.cache import build_cache_key
from lokarpg.core.models import TranslationItem
from lokarpg.core.script_detect import detect_project_source_lang, has_translatable_script
from lokarpg.core.shield import (
    _match_bracket_code,
    is_neutral_cross_speaker_dialogue,
    normalize_for_translation,
    strip_ruby_tags,
    tokenize_mv_escapes,
)
from lokarpg.core.validator import validate_translation
from lokarpg.engines.rm_json.parser import translate_system_json
from lokarpg.translators.ai_translator import classify_hybrid_route


def test_get_data_dir_defaults_to_en_id() -> None:
    assert get_data_dir() == EN_ID_DATA_DIR
    assert get_data_dir("en") == EN_ID_DATA_DIR
    assert get_data_dir("ja") == JA_ID_DATA_DIR


def test_has_translatable_script_and_auto_detect() -> None:
    assert not has_translatable_script("攻撃", "en")
    assert has_translatable_script("攻撃", "ja")
    assert has_translatable_script("こんにちは", "ja")
    assert has_translatable_script("Hello", "en")
    assert has_translatable_script("HP回復", "ja")
    assert not has_translatable_script("12345!!!", "ja")

    lang, counts = detect_project_source_lang(
        ["こんにちは", "勇者は剣を振るった。", "次の街へ行こう。", "attack", "HP"]
    )
    assert lang == "ja"
    assert counts["ja_kana"] == 3

    lang_en, _ = detect_project_source_lang(["Hello world!", "Good morning.", "Open the door."])
    assert lang_en == "en"


def test_normalize_for_translation_preserves_jp_and_fullwidth_space() -> None:
    state = normalize_for_translation("\u3000こんにちは世界！\u3000", source_lang="ja")
    assert state.skip_translation is False
    assert state.normalized_body == "\u3000こんにちは世界！\u3000"


def test_bracket_scanner_nested_ruby_namebox_and_redos() -> None:
    hit_nested = _match_bracket_code(r"\N[\V[\V[4]]]", 0)
    assert hit_nested is not None
    assert hit_nested[1] == r"\N[\V[\V[4]]]"

    hit_nw = _match_bracket_code(r"\NW[勇者]", 0)
    assert hit_nw is not None
    assert hit_nw[1] == r"\NW[勇者]"

    hit_set = _match_bracket_code(r"\SET[1]", 0)
    assert hit_set is not None
    assert hit_set[1] == r"\SET[1]"

    assert strip_ruby_tags(r"\RB[漢字,かんじ]と\r[魔法,まほう]") == "漢字と魔法"

    nl_tokens = tokenize_mv_escapes(r"\nl<ハルカ>こんにちは")
    assert any(t.raw == r"\nl<ハルカ>" for t in nl_tokens)

    # Anti-ReDoS: deeply unclosed brackets must stay linear (< 250 ms CPU time).
    evil = "[" * 5000
    t0 = time.process_time()
    assert _match_bracket_code(evil, 0) is None
    elapsed_ms = (time.process_time() - t0) * 1000
    assert elapsed_ms < 250.0


def test_jp_cross_speaker_pronoun_guard() -> None:
    assert not is_neutral_cross_speaker_dialogue(
        "俺に任せろ", speaker="A", speaker_style=None, source_lang="ja"
    )
    assert not is_neutral_cross_speaker_dialogue(
        "私が行きます", speaker="A", speaker_style=None, source_lang="ja"
    )
    assert not is_neutral_cross_speaker_dialogue(
        "行くんだぜ！", speaker="A", speaker_style=None, source_lang="ja"
    )
    # Anti-false-positive guards
    assert is_neutral_cross_speaker_dialogue(
        "私立の学校だ", speaker="A", speaker_style=None, source_lang="ja"
    )
    assert is_neutral_cross_speaker_dialogue(
        "問題じゃない", speaker="A", speaker_style=None, source_lang="ja"
    )


def test_translate_system_json_ja_variants(tmp_path: Path) -> None:
    sys_file = tmp_path / "System.json"
    out_file = tmp_path / "System_out.json"
    sys_data = {
        "terms": {
            "commands": ["戦う", "全て外す", None],
            "messages": {
                "bgmVolume": "BGM音量",
                "touchUI": "タッチUI",
                "autosave": "オートセーブ",
                "criticalToActor": "会心の一撃！！",
            },
        }
    }
    sys_file.write_text(json.dumps(sys_data, ensure_ascii=False), encoding="utf-8")

    report = translate_system_json(sys_file, output_path=out_file, source_lang="ja")
    assert report.commands_translated == 2
    assert report.commands_null_preserved == 1
    assert report.messages_translated == 4

    out = json.loads(out_file.read_text(encoding="utf-8"))
    assert out["terms"]["commands"] == ["Bertarung", "Kosongkan", None]
    assert out["terms"]["messages"]["bgmVolume"] == "Volume BGM"
    assert out["terms"]["messages"]["touchUI"] == "UI Sentuh"
    assert out["terms"]["messages"]["autosave"] == "Simpan Otomatis"


def test_build_cache_key_backward_compatible_and_separated() -> None:
    k_default = build_cache_key("free", "g", "m", "p", "gl", "pr", "st", "sp", "DIALOGUE", "Hi")
    k_en = build_cache_key(
        "free", "g", "m", "p", "gl", "pr", "st", "sp", "DIALOGUE", "Hi", source_lang="en"
    )
    k_ja = build_cache_key(
        "free", "g", "m", "p", "gl", "pr", "st", "sp", "DIALOGUE", "Hi", source_lang="ja"
    )
    assert k_default == k_en
    assert k_ja != k_en


def test_validator_flags_empty_body_for_jp_source() -> None:
    res = validate_translation("こんにちは", "。。。", bucket="DIALOGUE")
    assert not res.valid
    assert any(issue.code == "empty_translation_body" for issue in res.issues)


def test_classify_hybrid_route_jp_choice() -> None:
    item = TranslationItem(
        unit_id="m1:c1",
        bucket="CHOICE",
        source_text="村の入口へ向かう",
        speaker="NARRATOR",
    )
    assert classify_hybrid_route(item, source_lang="ja") == "ai"


def test_mpp_choice_ex_jp_directives() -> None:
    from lokarpg.engines.rm_json.parser import parse_mpp_choice_affixes

    prefix, visible, suffix, balanced = parse_mpp_choice_affixes("戦う if(s[1]) en(v[2]>0)")
    assert balanced is True
    assert prefix == ""
    assert visible == "戦う"
    assert suffix == " if(s[1]) en(v[2]>0)"

    tokens = tokenize_mv_escapes("戦う if(s[1]) en(v[2]>0)")
    assert any(t.kind == "ESCAPE_CHOICE_COND" and t.raw == "if(s[1])" for t in tokens)
    assert any(t.kind == "ESCAPE_CHOICE_COND" and t.raw == "en(v[2]>0)" for t in tokens)


def test_builder_manual_xlsx_key_isolated_by_source_lang() -> None:
    from lokarpg.core.builder import _build_unit_manual_xlsx_key

    k_en = _build_unit_manual_xlsx_key("u1", "NARRATOR", "DIALOGUE", "Hi", source_lang="en")
    k_ja = _build_unit_manual_xlsx_key("u1", "NARRATOR", "DIALOGUE", "Hi", source_lang="ja")
    assert k_en != k_ja


def test_cli_source_flag_parsing() -> None:
    from lokarpg.cli import build_parser

    parser = build_parser()
    args_default = parser.parse_args(["scan", "D:\\Dummy"])
    assert args_default.source == "auto"

    args_ja = parser.parse_args(["scan", "D:\\Dummy", "--source", "ja"])
    assert args_ja.source == "ja"

    args_en = parser.parse_args(["scan", "D:\\Dummy", "--source", "en"])
    assert args_en.source == "en"


def test_mini_e2e_jp_mz_project(tmp_path: Path) -> None:
    import asyncio

    import httpx

    from lokarpg.engines.rm_json.inspector import inspect_project
    from lokarpg.engines.rm_json.parser import extract_project
    from lokarpg.translators.free_google import FreeGoogleTranslator

    proj = tmp_path / "MiniJP"
    data = proj / "data"
    js = proj / "js"
    data.mkdir(parents=True)
    js.mkdir(parents=True)
    (js / "rmmz_core.js").write_text("// mz", encoding="utf-8")
    (js / "plugins.js").write_text(
        'var $plugins = [{"name":"MPP_ChoiceEX","status":true,"parameters":{}}];',
        encoding="utf-8",
    )
    sys_data = {
        "gameTitle": "冒険テスト",
        "battleSystem": 0,
        "optAutosave": True,
        "itemCategories": [True, True, True, True],
        "titleCommandWindow": {"background": 0},
        "terms": {
            "basic": ["Lv", "Lv", "HP", "HP", "MP", "MP", "TP", "TP", "経験値", "EXP"],
            "commands": ["戦う", "逃げる", "攻撃", "防御", None],
            "params": [
                "最大HP",
                "最大MP",
                "攻撃力",
                "防御力",
                "魔法力",
                "魔法防御",
                "敏捷性",
                "運",
            ],
            "messages": {"touchUI": "タッチUI", "autosave": "オートセーブ"},
        },
        "currencyUnit": "G",
        "switches": [None, "テストスイッチ"],
        "variables": [None, "変数1"],
    }
    (data / "System.json").write_text(json.dumps(sys_data, ensure_ascii=False), encoding="utf-8")
    for tbl in ("Actors", "Items", "Skills", "Weapons", "Armors", "Enemies", "Classes", "States"):
        (data / f"{tbl}.json").write_text("[]", encoding="utf-8")
    (data / "MapInfos.json").write_text(
        json.dumps([None, {"id": 1, "name": "村", "parentId": 0, "order": 1}], ensure_ascii=False),
        encoding="utf-8",
    )
    map_data = {
        "displayName": "始まりの村",
        "events": [
            None,
            {
                "id": 1,
                "name": "EV001",
                "pages": [
                    {
                        "list": [
                            {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2, "ハルカ"]},
                            {
                                "code": 401,
                                "indent": 0,
                                "parameters": [r"\RB[魔法,まほう]を使おう！"],
                            },
                            {
                                "code": 102,
                                "indent": 0,
                                "parameters": [["戦う if(s[1])"], -1, 0, 2, 0],
                            },
                            {"code": 402, "indent": 0, "parameters": [0, "戦う if(s[1])"]},
                            {"code": 404, "indent": 0, "parameters": []},
                            {"code": 0, "indent": 0, "parameters": []},
                        ]
                    }
                ],
            },
        ],
    }
    (data / "Map001.json").write_text(json.dumps(map_data, ensure_ascii=False), encoding="utf-8")

    profile = inspect_project(proj)
    parsed = extract_project(profile, source_lang="ja")
    texts = [u.source_text for u in parsed.units]
    lang, _ = detect_project_source_lang(texts)
    assert lang == "ja"
    assert any(u.source_text == "ハルカ" for u in parsed.units)
    assert any(r"\RB[魔法,まほう]" in u.source_text for u in parsed.units)
    assert (
        normalize_for_translation(r"\RB[魔法,まほう]を使おう！", source_lang="ja").skip_translation
        is False
    )

    out_sys = tmp_path / "System_out.json"
    sys_report = translate_system_json(data / "System.json", output_path=out_sys, source_lang="ja")
    assert sys_report.commands_translated == 4
    assert sys_report.messages_translated == 2

    captured_sl: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_sl.append(request.url.params.get("sl", ""))
        return httpx.Response(200, json=["Ayo gunakan sihir!"])

    async def _run() -> None:
        async with FreeGoogleTranslator(
            source_lang="ja",
            transport=httpx.MockTransport(handler),
        ) as tr:
            item = TranslationItem(
                unit_id="u1",
                bucket="DIALOGUE",
                source_text="魔法を使おう！",
                speaker="ハルカ",
            )
            res = await tr.translate_batch([item])
            assert res
            k_ja = tr._build_key(item, "draft_mt")
            tr.source_lang = "en"
            k_en = tr._build_key(item, "draft_mt")
            assert k_ja != k_en

    asyncio.run(_run())
    assert captured_sl and captured_sl[0] == "ja"
