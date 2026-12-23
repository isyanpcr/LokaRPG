"""TDD tests for v0.4.4 Wave 2: parser JP, shield ornaments/roles/acronyms/dummies/MPP."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lokarpg.core.models import (
    DatabaseTerms,
    FontInfo,
    PluginFlags,
    ProjectProfile,
)
from lokarpg.core.shield import (
    STAT_ACRONYMS,
    _is_scroll_credit_line,
    normalize_for_translation,
    restore_normalization,
    shield_text,
    tokenize_mv_escapes,
    unshield_text,
)
from lokarpg.engines.rm_json.parser import _extract_jp_actor_units, extract_project
from lokarpg.translators.free_google import _all_dummy_names_preserved


def _make_profile(tmp_path: Path, data_dir: Path) -> ProjectProfile:
    return ProjectProfile(
        project_root=tmp_path,
        app_root=tmp_path,
        data_dir=data_dir,
        game_title="TestGame",
        plugins=PluginFlags(),
        font=FontInfo(family="GameFont", has_indonesian_diacritics=True, font_file=None),
        database=DatabaseTerms(),
    )


def test_parser_auto_rejects_fullwidth_code_speaker_labels(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "MapInfos.json").write_text(
        json.dumps([None, {"id": 1, "name": "MAP1"}]), encoding="utf-8"
    )
    (data_dir / "Map001.json").write_text(
        json.dumps(
            {
                "displayName": "",
                "events": [
                    None,
                    {
                        "id": 1,
                        "name": "EV001",
                        "pages": [
                            {
                                "list": [
                                    {
                                        "code": 101,
                                        "indent": 0,
                                        "parameters": ["", 0, 0, 2, "END１"],
                                    },
                                    {
                                        "code": 401,
                                        "indent": 0,
                                        "parameters": ["こんにちは"],
                                    },
                                    {
                                        "code": 101,
                                        "indent": 0,
                                        "parameters": ["", 0, 0, 2, "END２"],
                                    },
                                    {
                                        "code": 401,
                                        "indent": 0,
                                        "parameters": ["さようなら"],
                                    },
                                    {"code": 0, "indent": 0, "parameters": []},
                                ]
                            }
                        ],
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    profile = _make_profile(tmp_path, data_dir)
    parsed = extract_project(profile, source_lang="auto")
    speaker_units = [u for u in parsed.units if u.unit_id.endswith(":speaker")]
    assert not speaker_units, f"Unexpected END1/END2 speaker units: {speaker_units}"


def test_parser_jp_actors_skips_unused_and_underscore_id_suffix(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    actors = [
        None,
        {"id": 1, "name": "未使用", "nickname": "未使用"},
        {"id": 2, "name": "キャラ_1", "nickname": ""},
        {"id": 3, "name": "勇者", "nickname": "旅人_2"},
    ]
    (data_dir / "Actors.json").write_text(json.dumps(actors, ensure_ascii=False), encoding="utf-8")
    profile = _make_profile(tmp_path, data_dir)
    units_out: list = []
    _extract_jp_actor_units(data_dir, profile, frozenset(), units_out, source_lang="ja")
    texts = [u.source_text for u in units_out]
    assert "未使用" not in texts
    assert "キャラ_1" not in texts
    assert "旅人_2" not in texts
    assert "勇者" in texts


def test_leading_fullwidth_asterisk_ornament_preserved() -> None:
    src = "＊「こんにちは」"
    state = normalize_for_translation(src, bucket="DIALOGUE", source_lang="ja")
    assert state.leading_ornaments.startswith("＊")
    assert restore_normalization("「Halo」", state) == "＊「Halo」"


def test_jp_inline_speaker_role_prefix_translated_preserving_quote_balance() -> None:
    src = r"王「期待しているぞ \N[1] ！」"
    state = normalize_for_translation(src, bucket="DIALOGUE", source_lang="ja")
    assert state.leading_speaker_prefix == "Raja: "
    assert state.normalized_body.startswith("「")
    restored = restore_normalization(r"「Aku menantikannya \N[1] !」", state)
    assert restored == r"Raja: 「Aku menantikannya \N[1] !」"

    # Must NOT match inside ordinary words without immediate 「.
    for untouched in ("王様は優しい", "王国の秘密"):
        st_u = normalize_for_translation(untouched, bucket="DIALOGUE", source_lang="ja")
        assert st_u.leading_speaker_prefix == ""
        assert st_u.normalized_body == untouched

    # EN dialogue must remain untouched.
    en_st = normalize_for_translation("King: Hello.", bucket="DIALOGUE", source_lang="en")
    assert en_st.leading_speaker_prefix == "King: "


def test_jp_free_auto_shields_stat_acronyms_without_affecting_en() -> None:
    assert "MP" in STAT_ACRONYMS
    payload_ja = shield_text("最大MPが回復した", mode="free_html", source_lang="ja")
    assert "MP" not in payload_ja.masked_text
    assert unshield_text(payload_ja.masked_text, payload_ja) == "最大MPが回復した"

    # EN path remains untouched (MP not auto-shielded in EN free mode).
    payload_en = shield_text("Restore MP now", mode="free_html", source_lang="en")
    assert "MP" in payload_en.masked_text
    assert unshield_text(payload_en.masked_text, payload_en) == "Restore MP now"


def test_dummy_name_padded_next_to_ascii_alnum_in_ja_and_count_preserved() -> None:
    payload = shield_text(
        "ルカBGM1を再生する",
        mode="free_html",
        protected_terms=("ルカ",),
        source_lang="ja",
    )
    assert "AlexBGM1" not in payload.masked_text
    assert "Alex BGM1" in payload.masked_text
    assert unshield_text("Alex BGM1 diputar", payload) == "ルカ BGM1 diputar"

    # EN punctuation/spacing stays untouched.
    en_payload = shield_text(
        "Elena, it's Elena.",
        mode="free_html",
        protected_terms=("Elena",),
        source_lang="en",
    )
    assert unshield_text(en_payload.masked_text, en_payload) == "Elena, it's Elena."

    # _all_dummy_names_preserved detects missing duplicate occurrence when source_masked provided.
    src_masked = "Alex berbicara dengan Alex."
    name_map = {"Alex": "ルカ"}
    assert _all_dummy_names_preserved("Alex berbicara dengan Alex.", name_map, src_masked) is True
    assert _all_dummy_names_preserved("Alex berbicara dengannya.", name_map, src_masked) is False
    # Backward compatibility when source_masked is omitted.
    assert _all_dummy_names_preserved("Alex berbicara dengannya.", name_map) is True


def test_mpp_messageex_fullwidth_yen_escape_and_currency_safe() -> None:
    toks_escape = tokenize_mv_escapes("￥N[1]と￥RB[漢字,かな]")
    assert any(t.kind != "TEXT" and "N[1]" in t.raw for t in toks_escape)
    assert any(t.kind != "TEXT" and "RB[漢字,かな]" in t.raw for t in toks_escape)

    payload_esc = shield_text("￥N[1]は￥C[2]強い￥C[0]", mode="free_html", source_lang="ja")
    assert "￥N[1]" not in payload_esc.masked_text
    assert "￥C[2]" not in payload_esc.masked_text

    # Currency must remain plain TEXT.
    toks_curr = tokenize_mv_escapes("値段は￥100です")
    assert all(t.kind == "TEXT" for t in toks_curr)


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("甘茶の音楽工房様", True),
        ("企画：テスト", True),
        ("制作 チーム", True),
        ("音楽", True),
        ("効果音", True),
        ("素材", True),
        ("協力", True),
        ("スペシャルサンクス", True),
        ("ありがとうございます様。", False),
        ("お帰りなさいませ、ご主人様。", False),
    ],
)
def test_jp_scroll_credit_line_detection(line: str, expected: bool) -> None:
    assert _is_scroll_credit_line(line) is expected
