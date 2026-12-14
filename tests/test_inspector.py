from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from lokarpg.core.models import (
    EncryptedOrCorruptDataError,
    FontInfo,
    NotMVProjectError,
    PluginFlags,
)
from lokarpg.engines.rm_json.inspector import (
    assert_strict_json_equal,
    inspect_project,
    load_database_terms,
    parse_gamefont_css,
    parse_plugins_js,
    read_mv_json,
    resolve_mv_layout,
    write_mv_json,
)

FIXTURE_ROOT = Path(__file__).parent / "fixtures" / "sample_mv_game"


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


def _minimal_system(title: str = "Test Quest") -> dict[str, Any]:
    return {
        "gameTitle": title,
        "currencyUnit": "G",
        "locale": "en_US",
        "terms": {"basic": [], "commands": [], "params": [], "messages": {}},
    }


def _create_mv_tree(base_app_root: Path, title: str = "Test Quest") -> Path:
    data_dir = base_app_root / "data"
    _write_json(data_dir / "System.json", _minimal_system(title))
    return data_dir


def test_inspect_sample_mv_fixture() -> None:
    profile = inspect_project(FIXTURE_ROOT)

    assert profile.project_root == FIXTURE_ROOT.resolve()
    assert profile.app_root == (FIXTURE_ROOT / "www").resolve()
    assert profile.data_dir == (FIXTURE_ROOT / "www" / "data").resolve()
    assert profile.game_title == "Chronicles of Silverbrook"
    assert profile.locale == "en_US"
    assert profile.currency_unit == "G"

    assert profile.plugins.yep_core_engine is True
    assert profile.plugins.yep_message_core is True
    assert profile.plugins.mpp_choice_ex is True
    assert profile.plugins.galv_message_styles is False
    assert profile.plugins.galv_message_busts is False
    assert profile.plugins.hime_large_choices is False
    assert profile.plugins.mog_plugins == ()
    assert profile.plugins.active_plugins == ("YEP_CoreEngine", "YEP_MessageCore", "MPP_ChoiceEX")
    assert profile.plugins.plugin_params["YEP_MessageCore"]["Face Indent"] == "168"

    assert profile.font.css_path == (FIXTURE_ROOT / "www" / "fonts" / "gamefont.css").resolve()
    assert profile.font.font_filename == "mplus-1m-regular.ttf"
    assert profile.font.font_path is None

    assert profile.database.actor_names_by_id == {1: "Aldric", 2: "Lyra"}
    assert profile.database.actor_names_by_face == {
        ("Actor1", 0): "Aldric",
        ("Actor1", 1): "Lyra",
    }
    assert profile.database.ambiguous_faces == ()
    assert profile.database.loaded_tables == ("Actors", "Items", "Skills", "States", "MapInfos")
    assert {
        "Aldric",
        "Lyra",
        "Red Potion",
        "Fireball",
        "Knockout",
        "Silverbrook Village",
    }.issubset(profile.database.protected_terms)
    assert "Attack" not in profile.database.protected_terms
    assert "Poison" not in profile.database.protected_terms
    assert profile.data_files == (
        "Actors.json",
        "CommonEvents.json",
        "Items.json",
        "Map001.json",
        "MapInfos.json",
        "Skills.json",
        "States.json",
        "System.json",
        "Troops.json",
    )


def test_resolve_mv_layout_supports_www_direct_and_macos_bundle(tmp_path: Path) -> None:
    www_root = tmp_path / "www_game"
    _create_mv_tree(www_root / "www")
    app_root, data_dir = resolve_mv_layout(www_root)
    assert app_root == (www_root / "www").resolve()
    assert data_dir == (www_root / "www" / "data").resolve()

    direct_root = tmp_path / "direct_game"
    _create_mv_tree(direct_root)
    app_root, data_dir = resolve_mv_layout(direct_root)
    assert app_root == direct_root.resolve()
    assert data_dir == (direct_root / "data").resolve()

    mac_root = tmp_path / "Game.app"
    _create_mv_tree(mac_root / "Contents" / "Resources" / "app.nw")
    app_root, data_dir = resolve_mv_layout(mac_root)
    assert app_root == (mac_root / "Contents" / "Resources" / "app.nw").resolve()
    assert data_dir == (mac_root / "Contents" / "Resources" / "app.nw" / "data").resolve()


def test_preflight_rejects_missing_or_non_directory_root(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist"
    with pytest.raises(NotMVProjectError):
        inspect_project(missing)

    file_path = tmp_path / "not_a_dir.txt"
    file_path.write_text("hi", encoding="utf-8")
    with pytest.raises(NotMVProjectError):
        inspect_project(file_path)


@pytest.mark.parametrize(
    ("app_rel", "js_rel"),
    [
        ("", "js/rmmz_core.js"),
        ("www", "www/js/rmmz_core.js"),
        ("Contents/Resources/app.nw", "Contents/Resources/app.nw/js/rmmz_core.js"),
    ],
)
def test_preflight_detects_rpg_maker_mz(tmp_path: Path, app_rel: str, js_rel: str) -> None:
    app_dir = tmp_path / app_rel if app_rel else tmp_path
    _create_mv_tree(app_dir, title="MZ Quest")
    core_js = tmp_path / js_rel
    core_js.parent.mkdir(parents=True, exist_ok=True)
    core_js.write_text("// RMMZ core", encoding="utf-8")

    profile = inspect_project(tmp_path)
    assert profile.engine == "mz"
    assert profile.engine_display_name == "RPG Maker MZ"
    assert profile.app_root == app_dir.resolve()
    assert profile.data_dir == (app_dir / "data").resolve()


def test_preflight_rejects_enigma_virtual_box_without_data_dir(tmp_path: Path) -> None:
    exe_path = tmp_path / "Game.exe"
    with exe_path.open("wb") as fh:
        fh.seek(50 * 1024 * 1024 + 1)
        fh.write(b"\x00")

    with pytest.raises(NotMVProjectError, match="Enigma") as exc_info:
        inspect_project(tmp_path)
    assert exc_info.value.code == "enigma_bundle_detected"


def test_preflight_allows_small_exe_when_data_dir_exists(tmp_path: Path) -> None:
    _create_mv_tree(tmp_path / "www", title="Valid With Exe")
    (tmp_path / "Game.exe").write_bytes(b"MZ" + b"\x00" * 1024)

    profile = inspect_project(tmp_path)
    assert profile.game_title == "Valid With Exe"


def test_preflight_rejects_missing_and_non_utf8_or_corrupt_system_json(tmp_path: Path) -> None:
    empty_data_game = tmp_path / "missing_system"
    (empty_data_game / "www" / "data").mkdir(parents=True)
    with pytest.raises(EncryptedOrCorruptDataError) as exc_info:
        inspect_project(empty_data_game)
    assert exc_info.value.code == "missing_json_file"

    encrypted_game = tmp_path / "encrypted_system"
    sys_path = encrypted_game / "www" / "data" / "System.json"
    sys_path.parent.mkdir(parents=True)
    sys_path.write_bytes(b"\x80\xff\xfe\x00RPGMV_ENCRYPTED")
    with pytest.raises(EncryptedOrCorruptDataError) as exc_info:
        inspect_project(encrypted_game)
    assert exc_info.value.code == "non_utf8_json"

    syntax_bad_game = tmp_path / "syntax_bad_system"
    syntax_path = syntax_bad_game / "www" / "data" / "System.json"
    syntax_path.parent.mkdir(parents=True)
    syntax_path.write_text('{"gameTitle": ', encoding="utf-8")
    with pytest.raises(EncryptedOrCorruptDataError) as exc_info:
        inspect_project(syntax_bad_game)
    assert exc_info.value.code == "invalid_json"

    malformed_game = tmp_path / "malformed_system"
    bad_path = malformed_game / "www" / "data" / "System.json"
    bad_path.parent.mkdir(parents=True)
    bad_path.write_text("[]", encoding="utf-8")
    with pytest.raises(EncryptedOrCorruptDataError) as exc_info:
        inspect_project(malformed_game)
    assert exc_info.value.code == "invalid_system_json"


def test_parse_plugins_js_filters_disabled_and_detects_target_plugins(tmp_path: Path) -> None:
    missing_flags = parse_plugins_js(tmp_path)
    assert missing_flags == PluginFlags()

    js_dir = tmp_path / "js"
    js_dir.mkdir(parents=True)
    (js_dir / "plugins.js").write_text(
        """// Example header mentioning var $plugins = [{"name":"Fake","status":true}];
/* multi-line $plugins = []
   header comment */
var my_$plugins = [{"name":"Fake","status":true}];
var $plugins = /* comment before array */
[
{"name":"YEP_CoreEngine","status":false,"description":"","parameters":{"Font Size":"32"}},
{"name":"YEP_MessageCore","status":1,"description":"","parameters":{}},
{"name":"GALV_MessageStyles","status":true,"description":"","parameters":{"Padding":"10","Url":"http://x"}},
{"name":"GALV_MessageBusts","status":true,"description":"","parameters":{}},
{"name":"MPP_ChoiceEX","status":false,"description":"","parameters":{}},
{"name":"HIME_LargeChoices","status":true,"description":"","parameters":{}},
{"name":"MOG_TitlePictureCom","status":true,"description":"","parameters":{}},
{"name":"MOG_BattleHud","status":true,"description":"","parameters":{}},
{"name":"MOG_DisabledOne","status":false,"description":"","parameters":{}}
];
// trailing comment
""",
        encoding="utf-8-sig",
    )

    flags = parse_plugins_js(tmp_path)
    assert flags.yep_core_engine is False
    assert flags.yep_message_core is False
    assert flags.galv_message_styles is True
    assert flags.galv_message_busts is True
    assert flags.mpp_choice_ex is False
    assert flags.hime_large_choices is True
    assert flags.mog_plugins == ("MOG_TitlePictureCom", "MOG_BattleHud")
    assert flags.active_plugins == (
        "GALV_MessageStyles",
        "GALV_MessageBusts",
        "HIME_LargeChoices",
        "MOG_TitlePictureCom",
        "MOG_BattleHud",
    )
    assert flags.plugin_params == {
        "GALV_MessageStyles": {"Padding": "10", "Url": "http://x"},
        "GALV_MessageBusts": {},
        "HIME_LargeChoices": {},
        "MOG_TitlePictureCom": {},
        "MOG_BattleHud": {},
    }


def test_parse_plugins_js_rejects_non_array_expression_or_corrupt_bytes(tmp_path: Path) -> None:
    js_dir = tmp_path / "js"
    js_dir.mkdir(parents=True)
    (js_dir / "plugins.js").write_text(
        "var $plugins = getPlugins(); // [1]\n",
        encoding="utf-8",
    )
    with pytest.raises(EncryptedOrCorruptDataError) as exc_info:
        parse_plugins_js(tmp_path)
    assert exc_info.value.code == "invalid_plugins_js"

    (js_dir / "plugins.js").write_bytes(b"\x80\xff")
    with pytest.raises(EncryptedOrCorruptDataError) as exc_info:
        parse_plugins_js(tmp_path)
    assert exc_info.value.code == "non_utf8_plugins_js"


@pytest.mark.parametrize(
    ("css_text", "create_font_file", "expected_name", "expect_path"),
    [
        (
            '/* comment */\n@font-face { font-family: GameFont; src: url("custom.ttf"); }',
            True,
            "custom.ttf",
            True,
        ),
        (
            (
                "@font-face {\n  font-family: 'OtherFont';\n  src: url('other.woff');\n}\n"
                "@font-face {\n  font-family: \"GameFont\";\n  src: url('mplus.otf?v=2#main');\n}"
            ),
            False,
            "mplus.otf",
            False,
        ),
        (
            (
                "/* @font-face { font-family: GameFont; src: url(ignored.ttf); } */\n"
                "@font-face { font-family: GameFont; src: url(unquoted-font.woff2); }"
            ),
            True,
            "unquoted-font.woff2",
            True,
        ),
    ],
)
def test_parse_gamefont_css_variants(
    tmp_path: Path,
    css_text: str,
    create_font_file: bool,
    expected_name: str,
    expect_path: bool,
) -> None:
    fonts_dir = tmp_path / "fonts"
    fonts_dir.mkdir(parents=True)
    css_path = fonts_dir / "gamefont.css"
    css_path.write_text(css_text, encoding="utf-8")
    if create_font_file:
        (fonts_dir / expected_name).write_bytes(b"TTF")

    info = parse_gamefont_css(tmp_path)
    assert info.css_path == css_path.resolve()
    assert info.font_filename == expected_name
    if expect_path:
        assert info.font_path == (fonts_dir / expected_name).resolve()
    else:
        assert info.font_path is None


def test_parse_gamefont_css_when_missing_or_untrusted(tmp_path: Path) -> None:
    assert parse_gamefont_css(tmp_path) == FontInfo()

    outside_font = tmp_path / "outside.ttf"
    outside_font.write_bytes(b"TTF")
    app_root = tmp_path / "game"
    fonts_dir = app_root / "fonts"
    fonts_dir.mkdir(parents=True)
    css_path = fonts_dir / "gamefont.css"

    css_path.write_text(
        "@font-face { font-family: 'GameFont-Bold'; src: url('bold.ttf'); }\n"
        "@font-face { font-family: GameFont; src: url('regular.ttf'); }",
        encoding="utf-8",
    )
    assert parse_gamefont_css(app_root).font_filename == "regular.ttf"

    css_path.write_text(
        '@font-face { font-family: GameFont; src: url("../../outside.ttf"); }',
        encoding="utf-8",
    )
    traversal_info = parse_gamefont_css(app_root)
    assert traversal_info.font_filename is None
    assert traversal_info.font_path is None

    css_path.write_text(
        '@font-face { font-family: GameFont; src: url("data:font/ttf;base64,AAAA"); }',
        encoding="utf-8",
    )
    data_uri_info = parse_gamefont_css(app_root)
    assert data_uri_info.font_filename is None
    assert data_uri_info.font_path is None

    css_path.write_bytes(b"\x80\xff")
    with pytest.raises(EncryptedOrCorruptDataError) as exc_info:
        parse_gamefont_css(app_root)
    assert exc_info.value.code == "non_utf8_gamefont_css"


def test_load_database_terms_handles_all_tables_nulls_and_ambiguous_faces(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    _write_json(
        data_dir / "Actors.json",
        [
            None,
            {"id": 1, "name": "Aldric", "faceName": "Actor1", "faceIndex": 0},
            None,
            {"id": 3, "name": "Doppelganger", "faceName": "Actor1", "faceIndex": 0},
            {"id": 4, "name": "Faceless", "faceName": "", "faceIndex": 0},
            {"id": 5, "name": "Lyra", "faceName": "Actor1", "faceIndex": 1},
            {"id": 7, "name": "Lyra", "faceName": "Actor1", "faceIndex": 1},
            {"id": True, "name": "BoolActor", "faceName": "Actor2", "faceIndex": True},
            {"id": 6, "name": "   ", "faceName": "Actor2", "faceIndex": 0},
        ],
    )
    _write_json(data_dir / "Items.json", [None, {"id": 1, "name": "Ether"}, {"id": 2, "name": ""}])
    _write_json(data_dir / "Skills.json", [None, {"id": 1, "name": "Slash"}])
    _write_json(data_dir / "Weapons.json", [None, {"id": 1, "name": "Iron Sword"}])
    _write_json(data_dir / "Armors.json", [None, {"id": 1, "name": "Leather Shield"}])
    _write_json(data_dir / "Enemies.json", [None, {"id": 1, "name": "Goblin"}])
    _write_json(data_dir / "Classes.json", [None, {"id": 1, "name": "Paladin"}])
    _write_json(data_dir / "States.json", [None, {"id": 1, "name": "Burn"}])
    _write_json(data_dir / "MapInfos.json", [None, None, {"id": 2, "name": "Crystal Cave"}])

    terms = load_database_terms(data_dir)
    assert terms.actor_names_by_id == {
        1: "Aldric",
        3: "Doppelganger",
        4: "Faceless",
        5: "Lyra",
        7: "Lyra",
    }
    assert terms.ambiguous_faces == (("Actor1", 0),)
    assert terms.actor_names_by_face == {("Actor1", 1): "Lyra"}
    assert terms.loaded_tables == (
        "Actors",
        "Items",
        "Skills",
        "Weapons",
        "Armors",
        "Enemies",
        "Classes",
        "States",
        "MapInfos",
    )
    assert terms.terms_by_table["Weapons"] == ("Iron Sword",)
    assert terms.terms_by_table["Armors"] == ("Leather Shield",)
    assert terms.terms_by_table["Enemies"] == ("Goblin",)
    assert terms.terms_by_table["Classes"] == ("Paladin",)
    assert terms.protected_terms == frozenset(
        {
            "Aldric",
            "Doppelganger",
            "Faceless",
            "Lyra",
            "BoolActor",
            "Ether",
            "Slash",
            "Iron Sword",
            "Leather Shield",
            "Goblin",
            "Paladin",
            "Crystal Cave",
        }
    )
    assert "Burn" not in terms.protected_terms


def test_load_database_terms_rejects_non_list_table(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    _write_json(data_dir / "Actors.json", {"id": 1, "name": "NotAList"})
    with pytest.raises(EncryptedOrCorruptDataError) as exc_info:
        load_database_terms(data_dir)
    assert exc_info.value.code == "invalid_database_table"


def test_strict_json_roundtrip_strips_bom_and_preserves_types(tmp_path: Path) -> None:
    payload = [
        None,
        {
            "id": 1,
            "rate": 1.5,
            "exact": 1.0,
            "flag": True,
            "text": "Halt! \\N[1]… Pedang Ksatria 日本語",
        },
    ]
    bom_source = tmp_path / "bom_input.json"
    raw_with_bom = b"\xef\xbb\xbf" + json.dumps(payload, ensure_ascii=False, indent=2).encode(
        "utf-8"
    )
    bom_source.write_bytes(raw_with_bom)

    parsed = read_mv_json(bom_source)
    out_path = tmp_path / "compact_out.json"
    written_bytes = write_mv_json(out_path, parsed)

    assert not written_bytes.startswith(b"\xef\xbb\xbf")
    assert b"\n" not in written_bytes
    assert b"\\u" not in written_bytes
    reparsed = read_mv_json(out_path)
    assert_strict_json_equal(parsed, reparsed)


def test_assert_strict_json_equal_detects_type_and_key_order_drift() -> None:
    with pytest.raises(AssertionError, match="Type mismatch"):
        assert_strict_json_equal({"v": 1}, {"v": 1.0})

    with pytest.raises(AssertionError, match="Type mismatch"):
        assert_strict_json_equal({"v": True}, {"v": 1})

    with pytest.raises(AssertionError, match="Key order"):
        assert_strict_json_equal({"a": 1, "b": 2}, {"b": 2, "a": 1})


def test_strict_json_rejects_non_standard_nan_constants(tmp_path: Path) -> None:
    nan_path = tmp_path / "nan.json"
    nan_path.write_text('{"x": NaN}', encoding="utf-8")
    with pytest.raises(EncryptedOrCorruptDataError) as exc_info:
        read_mv_json(nan_path)
    assert exc_info.value.code == "invalid_json"

    with pytest.raises(ValueError):
        write_mv_json(tmp_path / "out.json", {"x": float("nan")})


def test_check_json_nesting_depth_edge_cases_and_speed(tmp_path: Path) -> None:
    import time

    from lokarpg.engines.rm_json.inspector import (
        MAX_JSON_NESTING_DEPTH,
        _check_json_nesting_depth,
    )

    # 1. Exact boundary: MAX_JSON_NESTING_DEPTH passes; +1 fails deterministically.
    ok_depth = "[" * MAX_JSON_NESTING_DEPTH + "1" + "]" * MAX_JSON_NESTING_DEPTH
    _check_json_nesting_depth(ok_depth, path="ok.json")

    too_deep = "[" * (MAX_JSON_NESTING_DEPTH + 1) + "1" + "]" * (MAX_JSON_NESTING_DEPTH + 1)
    with pytest.raises(EncryptedOrCorruptDataError) as exc_info:
        _check_json_nesting_depth(too_deep, path="deep.json")
    assert exc_info.value.code == "json_too_deep"

    # 2. Escaped quote \" inside string must NOT close the string prematurely.
    escaped_quote_json = json.dumps({"s": 'before " ' + "[" * 200 + ' " after'})
    _check_json_nesting_depth(escaped_quote_json, path="esc_quote.json")

    # 3. Escaped backslash \\ immediately before closing quote DOES close the string.
    depth = MAX_JSON_NESTING_DEPTH + 5
    escaped_bs_then_deep = '{"k": "ends\\\\", "v": ' + "[" * depth + "1" + "]" * depth + "}"
    with pytest.raises(EncryptedOrCorruptDataError) as bs_exc:
        _check_json_nesting_depth(escaped_bs_then_deep, path="esc_bs.json")
    assert bs_exc.value.code == "json_too_deep"

    # 4. Unclosed string containing deep brackets must not false-trigger json_too_deep;
    #    read_mv_json reports invalid_json instead.
    unclosed = '{"broken": "' + "[" * 200
    _check_json_nesting_depth(unclosed, path="unclosed.json")
    unclosed_path = tmp_path / "unclosed.json"
    unclosed_path.write_text(unclosed, encoding="utf-8")
    with pytest.raises(EncryptedOrCorruptDataError) as unclosed_exc:
        read_mv_json(unclosed_path)
    assert unclosed_exc.value.code == "invalid_json"

    # 5. Non-ASCII content outside strings exercises the non-ASCII bracket strip path.
    non_ascii_deep = '{"nama": "Ksatria 日本語", "x": ' + "[" * depth + "1" + "]" * depth + "}"
    with pytest.raises(EncryptedOrCorruptDataError) as na_exc:
        _check_json_nesting_depth(non_ascii_deep, path="non_ascii.json")
    assert na_exc.value.code == "json_too_deep"

    non_ascii_ok = json.dumps(
        [{"nama": "Ksatria 日本語 " + "[" * 5, "v": [1, 2, 3]}] * 100,
        ensure_ascii=False,
    )
    _check_json_nesting_depth(non_ascii_ok, path="non_ascii_ok.json")

    # 6. C-engine possessive-quantifier check handles large string-heavy JSON quickly (no ReDoS).
    large_payload = json.dumps(
        [{"code": 401, "parameters": [r"Hello \"[world]\\" + "x" * 60]} for _ in range(5000)],
        ensure_ascii=False,
    )
    t0 = time.perf_counter()
    _check_json_nesting_depth(large_payload, path="large.json")
    assert (time.perf_counter() - t0) < 1.0
