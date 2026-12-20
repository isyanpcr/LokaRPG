"""TDD RED/GREEN regression tests for v0.4.1 Wave 7 (core engine, shield, layout, QA, post-edit)."""

from __future__ import annotations

import json
import unicodedata
from pathlib import Path

import pytest

from lokarpg.core.custom_rules import _validate_regex_safety, parse_custom_qa_rules_text
from lokarpg.core.layout import (
    LayoutConfig,
    TextWidthMeasurer,
    _build_wordwrap_raw_pages,
    _split_plain_oversized_word,
    apply_layout,
)
from lokarpg.core.models import (
    DatabaseTerms,
    ExternalLocalizationInfo,
    FontInfo,
    PluginFlags,
    ProjectProfile,
    TextUnit,
)
from lokarpg.core.qa import check_unit_qa
from lokarpg.core.script_detect import detect_project_source_lang, has_translatable_script
from lokarpg.core.shield import (
    _LEADING_NAMEBOX_RE,
    _compile_terms_regex,
    _restore_name_map,
    tokenize_mv_escapes,
)
from lokarpg.engines.rm_json.external_l10n import (
    _detect_csv_format,
    detect_hendrix_localization,
    inject_hendrix_csv,
)
from lokarpg.engines.rm_json.inspector import inspect_project
from lokarpg.engines.rm_json.logic_scanner import scan_project_logic
from lokarpg.engines.rm_json.parser import (
    _canonicalize_mz_speaker_name,
    _group_dialogue_lines,
    extract_project,
)
from lokarpg.l10n.en_id.postedit import (
    PostEditor,
    _normalize_cross_letter_stutters,
    recover_hybrid_fantasy_words,
)


def _make_unit(
    source: str,
    *,
    bucket: str = "DIALOGUE",
    speaker: str = "Hero",
    unit_id: str = "w7:u1",
) -> TextUnit:
    return TextUnit(
        unit_id=unit_id,
        file_name="Map001.json",
        bucket=bucket,  # type: ignore[arg-type]
        source_text=source,
        speaker=speaker,
        location="Map001:ev1:p1",
    )


def _make_profile(tmp_path: Path, **kwargs: object) -> ProjectProfile:
    data_dir = tmp_path / "data"
    defaults: dict[str, object] = {
        "project_root": tmp_path,
        "app_root": tmp_path,
        "data_dir": data_dir,
        "engine": "mv",
        "game_title": "Wave7Test",
        "plugins": PluginFlags(),
        "font": FontInfo(),
        "database": DatabaseTerms(),
    }
    defaults.update(kwargs)
    return ProjectProfile(**defaults)  # type: ignore[arg-type]


# --- EN-H1: custom_rules.py ReDoS + replacement bomb ---


@pytest.mark.parametrize(
    "evil_pattern",
    [
        r".*a.*b",
        r"a+ba+",
        r"(?:a+?)b(?:c+?)",
    ],
)
def test_en_h1_rejects_two_unbounded_repeats(evil_pattern: str) -> None:
    with pytest.raises(ValueError):
        _validate_regex_safety(evil_pattern, label="w7_redos")


def test_en_h1_rejects_replacement_bomb() -> None:
    raw = """
replacements:
  - pattern: "([a-z]+)"
    replacement: "\\1\\1\\1\\1\\1\\1\\1\\1\\1\\1\\1\\1\\1\\1\\1\\1\\1\\1\\1\\1"
    regex: true
"""
    with pytest.raises(ValueError):
        parse_custom_qa_rules_text(raw, label="w7_bomb")


# --- EN-H2: qa_forbidden_words buckets/registers scoping ---


def test_en_h2_qa_forbidden_words_respects_buckets_and_registers() -> None:
    raw = """
qa_forbidden_words:
  - pattern: "gue"
    buckets: ["DIALOGUE"]
    registers: ["formal"]
"""
    rules = parse_custom_qa_rules_text(raw, label="w7_scoped")
    ui_unit = _make_unit("I know.", bucket="UI_MENU")
    issues_ui = check_unit_qa(
        ui_unit,
        "Gue tahu.",
        extra_forbidden_words=rules.qa_forbidden_words,
        register="formal",
        only_codes=frozenset({"qa_forbidden_word"}),
    )
    assert "qa_forbidden_word" not in {iss.code for iss in issues_ui}

    dlg_unit = _make_unit("I know.", bucket="DIALOGUE")
    issues_santai = check_unit_qa(
        dlg_unit,
        "Gue tahu.",
        extra_forbidden_words=rules.qa_forbidden_words,
        register="santai",
        only_codes=frozenset({"qa_forbidden_word"}),
    )
    assert "qa_forbidden_word" not in {iss.code for iss in issues_santai}

    issues_match = check_unit_qa(
        dlg_unit,
        "Gue tahu.",
        extra_forbidden_words=rules.qa_forbidden_words,
        register="formal",
        only_codes=frozenset({"qa_forbidden_word"}),
    )
    assert "qa_forbidden_word" in {iss.code for iss in issues_match}


# --- EN-H8: MZ 357 enum args must not lock CHOICE/DIALOGUE ---


def test_en_h8_mz_357_enum_args_do_not_protect_dialogue_or_choice(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True)
    (data_dir / "System.json").write_text(
        json.dumps({"gameTitle": "MZEnum", "switches": [""], "variables": [""]}),
        encoding="utf-8",
    )
    cmd_357 = {
        "code": 357,
        "indent": 0,
        "parameters": [
            "SomePlugin",
            "Toggle",
            "Toggle UI",
            {"choice": "Yes", "other": "No", "state": "Open", "side": "left", "mode": "normal"},
        ],
    }
    orig_snapshot = json.dumps(cmd_357, sort_keys=True)
    (data_dir / "CommonEvents.json").write_text(
        json.dumps([None, {"id": 1, "name": "EV1", "list": [cmd_357, {"code": 0, "indent": 0}]}]),
        encoding="utf-8",
    )
    profile = _make_profile(tmp_path, engine="mz", game_title="MZEnum")
    report = scan_project_logic(profile)
    for word in ("Yes", "No", "Open", "left", "normal"):
        assert word not in report.protected_literals
    assert json.dumps(cmd_357, sort_keys=True) == orig_snapshot


# --- EN-H9 & JP-H1: Hendrix JP CSV + WordWrap + pause + quoted LF >4KB + CP932 ---


@pytest.mark.parametrize("ja_col", ["ja", "ja_JP", "jp"])
def test_jp_h1_detect_hendrix_localization_selects_jp_column(tmp_path: Path, ja_col: str) -> None:
    csv_path = tmp_path / "game_messages.csv"
    csv_path.write_text(
        f"Change,Excluded,Original,{ja_col},ko\n,,こんにちは,こんにちは,안녕\n",
        encoding="utf-8",
    )
    plugins = PluginFlags(hendrix_localization=True)
    info = detect_hendrix_localization(
        tmp_path,
        tmp_path,
        plugins,
        preferred_source_lang="ja",
    )
    assert info is not None
    assert info.selected_source_language == ja_col


def test_en_h9_detect_csv_format_handles_quoted_lf_over_4kb(tmp_path: Path) -> None:
    padded = "a" * 5000
    crlf_path = tmp_path / "big_crlf.csv"
    crlf_path.write_bytes(f'"line1\n{padded}",en\r\n"only_lf_tail",world\r\n'.encode())
    _enc, terminator = _detect_csv_format(crlf_path)
    assert terminator == "\r\n"

    lf_only_path = tmp_path / "big_lf_quoted_crlf.csv"
    lf_only_path.write_bytes(f'"line1\n{padded}\r\nline2",en\nhello,world\n'.encode())
    _enc2, terminator2 = _detect_csv_format(lf_only_path)
    assert terminator2 == "\n"

    single_quoted_crlf = tmp_path / "single_quoted_crlf.csv"
    single_quoted_crlf.write_bytes(b'"header\r\nwith_crlf",en')
    _enc3, terminator3 = _detect_csv_format(single_quoted_crlf)
    assert terminator3 == "\n"


def test_en_h9_inject_hendrix_csv_respects_wordwrap_and_ui_menu(tmp_path: Path) -> None:
    csv_path = tmp_path / "game_messages.csv"
    long_ui = "Start New Adventure Mode Now"
    long_ww = "<WordWrap>Hello brave adventurer welcome to the dark forest cavern of legends."
    csv_path.write_text(
        f"Original,en\n{long_ui},{long_ui}\n{long_ww},{long_ww}\n",
        encoding="utf-8",
    )
    info = ExternalLocalizationInfo(
        plugin_name="Hendrix_Localization",
        adapter_kind="hendrix_csv",
        file_rel_path="game_messages.csv",
        available_languages=("en",),
        default_language="en",
        selected_source_language="en",
        delimiter=",",
    )
    profile = _make_profile(tmp_path, external_localization=info)
    out_csv = tmp_path / "out.csv"
    long_tr = " ".join(["kata"] * 60)
    inject_hendrix_csv(
        profile,
        {
            "ext_csv:game_messages.csv:r2": "Mulai",
            "ext_csv:game_messages.csv:r3": f"<WordWrap>{long_tr}",
        },
        out_csv,
        layout_config=LayoutConfig(),
    )
    text = out_csv.read_text(encoding="utf-8")
    assert "\\!" not in text.splitlines()[1]
    assert "<WordWrap>" in text


# --- EN-H10: Namebox & <br>/<line break> & ruby alignment ---


@pytest.mark.parametrize(
    "nb",
    [
        r"\nd<Hero>",
        r"\ndl<Hero>",
        r"\nt<Hero>",
        r"\ntl<Hero>",
        r"\nb<Hero>",
        r"\n1<Hero>",
        r"\n5<Hero>",
    ],
)
def test_en_h10_namebox_variants_recognized(nb: str) -> None:
    from lokarpg.core.layout import _STANDALONE_NAMEBOX_RE as LAYOUT_NAMEBOX_RE
    from lokarpg.l10n.en_id.postedit import _LEADING_NAMEBOX_RE as POSTEDIT_NAMEBOX_RE

    assert _LEADING_NAMEBOX_RE.match(nb) is not None
    assert LAYOUT_NAMEBOX_RE.match(nb) is not None
    assert POSTEDIT_NAMEBOX_RE.match(nb) is not None


def test_en_h10_ruby_token_recognized_in_shield() -> None:
    tokens = tokenize_mv_escapes(r"\ruby[勇者,ゆうしゃ]だ")
    assert any(tok.kind != "TEXT" and "ruby" in tok.raw.lower() for tok in tokens)


# --- JP-H2 & JP-H4: layout.py literal \n pagination, oversized escape split, ruby width ---


def test_jp_h2_build_wordwrap_raw_pages_respects_literal_newlines(tmp_path: Path) -> None:
    profile = _make_profile(tmp_path)
    measurer = TextWidthMeasurer(profile, config=LayoutConfig())
    pages = _build_wordwrap_raw_pages(
        ["<WordWrap>a\nb\nc\nd\ne"],
        max_rows=4,
        max_width=600.0,
        measurer=measurer,
    )
    assert len(pages) >= 2


def test_jp_h2_split_plain_oversized_word_handles_inline_escape(tmp_path: Path) -> None:
    profile = _make_profile(tmp_path)
    measurer = TextWidthMeasurer(profile, config=LayoutConfig())
    chunk = ("あ" * 20) + r"\c[1]" + ("い" * 20)
    parts = _split_plain_oversized_word(chunk, max_width=200.0, measurer=measurer, font_size=28)
    assert len(parts) >= 2
    assert r"\c[1]" in "".join(parts)


def test_jp_h4_ruby_width_uses_base_text(tmp_path: Path) -> None:
    profile = _make_profile(tmp_path)
    measurer = TextWidthMeasurer(profile, config=LayoutConfig())
    base_only = measurer.measure_line("勇者")
    assert measurer.measure_line(r"\r[勇者,ゆうしゃ]") == pytest.approx(base_only)
    assert measurer.measure_line(r"\rb[勇者,ゆうしゃ]") == pytest.approx(base_only)
    assert measurer.measure_line(r"\ruby[勇者,ゆうしゃ]") == pytest.approx(base_only)


def test_jp_h2_nowordwrap_preserved_in_apply_layout(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    js_dir = tmp_path / "js"
    data_dir.mkdir(parents=True)
    js_dir.mkdir(parents=True)
    (tmp_path / "Game.rpgproject").write_text("RPGMV 1.6.1", encoding="utf-8")
    (data_dir / "System.json").write_text(
        json.dumps({"gameTitle": "NoWW", "switches": [""], "variables": [""]}),
        encoding="utf-8",
    )
    (js_dir / "plugins.js").write_text(
        "var $plugins = "
        + json.dumps(
            [
                {
                    "name": "YEP_MessageCore",
                    "status": True,
                    "parameters": {"Default Rows": "4", "Word Wrap": "true"},
                }
            ]
        )
        + ";",
        encoding="utf-8",
    )
    raw_text = "<NoWordWrap>" + ("kata " * 40).strip()
    (data_dir / "Map001.json").write_text(
        json.dumps(
            {
                "displayName": "Test",
                "events": [
                    None,
                    {
                        "id": 1,
                        "name": "EV1",
                        "pages": [
                            {
                                "list": [
                                    {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                                    {"code": 401, "indent": 0, "parameters": [raw_text]},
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
    parsed = extract_project(inspect_project(tmp_path))
    plan = apply_layout(
        parsed,
        {u.unit_id: raw_text for u in parsed.units},
        force_fallback_font=True,
    )
    assert any("<NoWordWrap>" in val for val in plan.translations.values())


# --- JP-H3 & JP-H5 / JP-M2: script_detect.py & shield.py katakana class ---


def test_jp_h3_kanji_only_and_fullwidth_ascii_detection() -> None:
    lang, _counts = detect_project_source_lang(["攻撃", "防御", "回復", "魔法", "装備"])
    assert lang == "ja"
    assert has_translatable_script("ＡＢＣ", "ja") is True


def test_jp_h5_shield_terms_regex_treats_nakaguro_as_boundary() -> None:
    pat = _compile_terms_regex(("アリス", "ボブ"), ignore_case=False)
    matches = [m.group(0) for m in pat.finditer("アリス・ボブが来た")]
    assert matches == ["アリス", "ボブ"]


# --- JP-H7: qa_length_ratio ja upper bound ---


def test_jp_h7_qa_length_ratio_allows_natural_expansion_within_bound() -> None:
    # 12 chars -> 45 chars = 3.75x (was flagged under old 3.5x cap)
    unit = _make_unit("あいうえおかきくけこさし")
    dst = "a" * 45
    issues = check_unit_qa(
        unit,
        dst,
        source_lang="ja",
        only_codes=frozenset({"qa_length_ratio"}),
    )
    assert "qa_length_ratio" not in {iss.code for iss in issues}


# --- JP-M6: parser.py CJK join & MZ 101[4] ruby speaker ---


def test_jp_m6_cjk_dialogue_join_omits_ascii_space() -> None:
    _segs, units = _group_dialogue_lines(
        ["こんにちは。", "いい天気だね。"],
        "Map001:ev1",
        "Map001:ev1",
        "Map001.json",
        "Hero",
        False,
        frozenset(),
    )
    assert units[0].source_text == "こんにちは。いい天気だね。"


def test_jp_m6_mz_speaker_strips_ruby_reading() -> None:
    speaker = _canonicalize_mz_speaker_name(r"\r[勇者,ゆうしゃ]", {})
    assert speaker == "勇者"


# --- JP-M9: layout.py east_asian_width ---


def test_jp_m9_measurer_treats_cjk_wide_via_east_asian_width(tmp_path: Path) -> None:
    profile = _make_profile(tmp_path)
    measurer = TextWidthMeasurer(profile, config=LayoutConfig())
    assert unicodedata.east_asian_width("あ") == "W"
    assert measurer.measure_line("あ") > measurer.measure_line("a")
    assert measurer.measure_line("・") < measurer.measure_line("あ")


# --- EN-M1: _restore_name_map & _compile_terms_regex accented Latin ---


def test_en_m1_restore_name_map_preserves_indonesian_maya_and_accented_latin() -> None:
    assert _restore_name_map("Ini dunia maya.", {"Maya": "Aldric"}) == "Ini dunia maya."
    assert _restore_name_map("Mayanya hilang.", {"Maya": "Aldric"}) == "Mayanya hilang."
    assert _restore_name_map("Di café itu.", {"café": "warung"}) == "Di warung itu."


def test_en_m1_compile_terms_regex_handles_accented_latin_boundary() -> None:
    pat = _compile_terms_regex(("café",), ignore_case=True)
    assert pat.search("Di café ini") is not None
    assert pat.search("decafé") is None
    assert pat.search("écafé") is None
    assert pat.search("caféé") is None


# --- EN-M2: recover_hybrid_fantasy_words ---


def test_en_m2_recover_hybrid_fantasy_words_spares_native_indonesian() -> None:
    src = "Use the Starwell and Stormland safely."
    dst = "Selamat datang di pelarian yang terburu bagi seniman."
    assert recover_hybrid_fantasy_words(dst, src) == dst


# --- EN-M3: _normalize_cross_letter_stutters ---


@pytest.mark.parametrize(
    "term",
    [
        "H-scene",
        "H-game",
        "X-files",
        "A-plus",
        "S-link",
        "i-phone",
        "a-rpg",
        "z-index",
        "b-plan",
    ],
)
def test_en_m3_cross_letter_stutters_preserves_valid_compounds(term: str) -> None:
    assert _normalize_cross_letter_stutters(term) == term


# --- EN-M4: short_phrases_id.json & postedit rules ---


def test_en_m4_amazing_moved_to_dialogue_bucket() -> None:
    data = json.loads(
        Path("src/lokarpg/data/en_id/short_phrases_id.json").read_text(encoding="utf-8")
    )
    assert "Amazing!" not in data["shared"]
    assert data["by_bucket"]["DIALOGUE"]["Amazing!"] == "Keren banget!"


def test_en_m4_dapat_modal_with_clitic_and_noun_guard() -> None:
    editor = PostEditor()
    assert "bisa melihatmu" in editor.postedit("Aku dapat melihatmu.", bucket="DIALOGUE")


# --- EN-Medium: qa_untranslated_exact all-caps acronyms in EN ---


def test_en_medium_qa_untranslated_exact_spares_all_caps_acronyms() -> None:
    unit = _make_unit("HP MP SP", bucket="UI_MENU")
    issues = check_unit_qa(
        unit,
        "HP MP SP",
        source_lang="en",
        only_codes=frozenset({"qa_untranslated_exact"}),
    )
    assert "qa_untranslated_exact" not in {iss.code for iss in issues}


# --- JP-Low: qa_lost_number kanji numbers & postedit JP punctuation ---


def test_jp_low_qa_lost_number_accepts_kanji_number_conversion() -> None:
    unit = _make_unit("三つの鍵がある。")
    issues = check_unit_qa(
        unit,
        "Ada 3 kunci.",
        source_lang="ja",
        only_codes=frozenset({"qa_lost_number"}),
    )
    assert "qa_lost_number" not in {iss.code for iss in issues}


def test_jp_low_postedit_normalizes_fullwidth_punct() -> None:
    editor = PostEditor(source_lang="ja")
    out = editor.postedit("こんにちは，世界．元気！？", bucket="DIALOGUE")
    assert "，" not in out
    assert "．" not in out
