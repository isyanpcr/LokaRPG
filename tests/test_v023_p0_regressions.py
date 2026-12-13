"""Comprehensive regression tests for LokaRPG v0.2.3 P0 fixes."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from lokarpg.cli import main as cli_main
from lokarpg.core.builder import OutputBuildError, _verify_system_json_invariants, build_patch_zip
from lokarpg.core.cache import TranslationCache
from lokarpg.core.models import PluginFlags
from lokarpg.core.shield import shield_text, tokenize_mv_escapes, unshield_text
from lokarpg.core.validator import validate_translation
from lokarpg.engines.rm_json.inspector import (
    has_image_menu_plugin,
    inspect_project,
    is_asset_bound_command,
    read_mv_json,
    scan_img_asset_stems,
    write_mv_json,
)
from lokarpg.engines.rm_json.parser import extract_project, inject_project
from lokarpg.l10n.en_id.postedit import PostEditor


def _base_system_data() -> dict[str, Any]:
    return {
        "gameTitle": "Synthetic Quest",
        "locale": "en_US",
        "currencyUnit": "G",
        "switches": ["", "IntroDone"],
        "variables": ["", "GoldVar"],
        "terms": {
            "basic": ["Level", "Lv", "HP", "HP"],
            "params": ["Max HP", "Max MP", "Attack", "Defense"],
            "commands": [
                "Fight",
                "Escape",
                "Attack",
                "Guard",
                "Item",
                "Skill",
                "Equip",
                None,
                "Save",
                "Custom Action",
            ],
            "messages": {
                "alwaysDash": "Always Dash",
                "obtainGold": "%1\\G found!",
                "obtainExp": "%1 %2 received!",
                "customHint": "%1 checked the chest.",
            },
        },
    }


def _create_synthetic_mv_project(
    root: Path,
    *,
    flat: bool = False,
    plugins_entries: list[dict[str, Any]] | None = None,
    map_display_name: str = "TownName",
) -> tuple[Path, Path]:
    app_root = root if flat else root / "www"
    data_dir = app_root / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    (app_root / "js").mkdir(parents=True, exist_ok=True)

    plugins_payload = json.dumps(plugins_entries or [])
    (app_root / "js" / "plugins.js").write_text(
        f"var $plugins = {plugins_payload};\n",
        encoding="utf-8",
    )

    write_mv_json(data_dir / "System.json", _base_system_data())
    write_mv_json(
        data_dir / "Actors.json",
        [None, {"id": 1, "name": "Hero", "faceName": "Actor1", "faceIndex": 0}],
    )
    write_mv_json(
        data_dir / "MapInfos.json",
        [None, {"id": 1, "name": "Map001"}],
    )
    write_mv_json(
        data_dir / "Map001.json",
        {
            "displayName": map_display_name,
            "events": [
                None,
                {
                    "id": 1,
                    "name": "Guide",
                    "pages": [
                        {
                            "list": [
                                {"code": 101, "indent": 0, "parameters": ["Actor1", 0, 0, 2]},
                                {"code": 401, "indent": 0, "parameters": ["Welcome traveler."]},
                                {"code": 0, "indent": 0, "parameters": []},
                            ]
                        }
                    ],
                },
            ],
        },
    )
    return app_root, data_dir


def test_asset_bound_guard_protects_ui_pictures_and_failsafe_menus(tmp_path: Path) -> None:
    game_dir = tmp_path / "full_game"
    app_root, _data_dir = _create_synthetic_mv_project(game_dir)

    # Tier-1 UI assets (including nested subfolders, .rpgmvp, and strict hover affix).
    for rel in (
        "img/menus/main/commands/Item.png",
        "img/menus/main/commands/Skill.rpgmvp",
        "img/menus/main/commands/Equip_hover.png",
        "img/menus/Key%20Item.png",
        "img/characters/Guard.png",
        "img/pictures/TownName.png",
    ):
        asset_path = app_root / rel
        asset_path.parent.mkdir(parents=True, exist_ok=True)
        asset_path.write_bytes(b"PNG")

    has_img, ui_stems, pic_stems = scan_img_asset_stems(app_root)
    assert has_img is True
    assert {"item", "skill", "equip_hover", "key item"} <= ui_stems
    assert "guard" not in ui_stems
    assert "guard" not in pic_stems
    assert "townname" in pic_stems

    assert is_asset_bound_command("Item", ui_stems, pic_stems) is True
    assert is_asset_bound_command("Equip", ui_stems, pic_stems) is True
    assert is_asset_bound_command("Key Item", ui_stems, pic_stems) is True
    assert is_asset_bound_command("Guard", ui_stems, pic_stems) is False
    assert is_asset_bound_command("", ui_stems, pic_stems) is False
    assert is_asset_bound_command("TownName", frozenset(), pic_stems) is True
    assert is_asset_bound_command("Town", frozenset(), frozenset({"town_hover"})) is False
    assert is_asset_bound_command("Equip", frozenset({"equipment"}), frozenset()) is False

    profile = inspect_project(game_dir)
    assert profile.has_img_dir is True
    parsed = extract_project(profile)

    display_unit = next(u for u in parsed.units if u.unit_id == "Map001:displayName")
    assert display_unit.protected_logic is True

    out_dir = tmp_path / "out_full"
    report = inject_project(
        parsed,
        {
            "Map001:displayName": "Nama Kota",
            "Map001:ev1:p0:u0": "Selamat datang pelancong.",
        },
        output_data_dir=out_dir,
    )
    assert report is not None
    assert report.commands_skipped_asset_bound == 3  # Item, Skill, Equip
    assert report.commands_null_preserved == 1
    assert report.commands_translated > 0
    assert report.messages_translated >= 3

    patched_sys = read_mv_json(out_dir / "System.json")
    commands = patched_sys["terms"]["commands"]
    assert commands[4] == "Item"
    assert commands[5] == "Skill"
    assert commands[6] == "Equip"
    assert commands[7] is None
    assert commands[3] == "Bertahan"  # img/characters/Guard.png must NOT lock Guard
    assert commands[0] == "Bertarung"  # Fight translated
    assert patched_sys["terms"]["messages"]["alwaysDash"] == "Selalu Lari"

    # Map001 displayName was locked because img/pictures/TownName.png exists.
    assert not (out_dir / "Map001.json").is_file() or (
        read_mv_json(out_dir / "Map001.json")["displayName"] == "TownName"
    )

    # Flat ZIP upload without img/ + active MOG_SceneMenu -> fail-safe skip all commands.
    flat_mog_dir = tmp_path / "flat_mog"
    _create_synthetic_mv_project(
        flat_mog_dir,
        flat=True,
        plugins_entries=[
            {"name": "MOG_SceneMenu", "status": True, "parameters": {}},
        ],
    )
    mog_profile = inspect_project(flat_mog_dir)
    assert mog_profile.has_img_dir is False
    assert has_image_menu_plugin(mog_profile.plugins) is True
    mog_parsed = extract_project(mog_profile)
    mog_out = tmp_path / "out_flat_mog"
    mog_report = inject_project(mog_parsed, {}, output_data_dir=mog_out)
    assert mog_report is not None
    assert mog_report.commands_translated == 0
    assert mog_report.commands_skipped_asset_bound == 9
    assert mog_report.commands_null_preserved == 1
    assert mog_report.messages_translated >= 3
    mog_sys = read_mv_json(mog_out / "System.json")
    assert mog_sys["terms"]["commands"] == _base_system_data()["terms"]["commands"]
    assert mog_sys["terms"]["messages"]["alwaysDash"] == "Selalu Lari"

    # Plugin param referencing img/menus also triggers has_image_menu_plugin.
    assert has_image_menu_plugin(
        PluginFlags(
            active_plugins=("CustomMenu",),
            plugin_params={"CustomMenu": {"bgPath": "img\\menus\\bg.png"}},
        )
    )

    # Flat upload without img/ and without image-menu plugin translates commands normally.
    flat_plain_dir = tmp_path / "flat_plain"
    _create_synthetic_mv_project(flat_plain_dir, flat=True, plugins_entries=[])
    plain_profile = inspect_project(flat_plain_dir)
    assert plain_profile.has_img_dir is False
    assert has_image_menu_plugin(plain_profile.plugins) is False
    plain_out = tmp_path / "out_flat_plain"
    plain_report = inject_project(extract_project(plain_profile), {}, output_data_dir=plain_out)
    assert plain_report is not None
    assert plain_report.commands_skipped_asset_bound == 0
    assert plain_report.commands_translated == 8
    plain_sys = read_mv_json(plain_out / "System.json")
    assert plain_sys["terms"]["commands"][4] == "Barang"


def test_verify_system_json_invariants_direct_and_build_patch_zip(tmp_path: Path) -> None:
    orig_path = tmp_path / "orig_System.json"
    patched_path = tmp_path / "patched_System.json"
    orig_data = _base_system_data()
    write_mv_json(orig_path, orig_data)

    valid_patched = copy.deepcopy(orig_data)
    valid_patched["terms"]["commands"][0] = "Bertarung"
    valid_patched["terms"]["messages"]["alwaysDash"] = "Selalu Lari"
    valid_patched["terms"]["messages"]["obtainGold"] = "Menemukan %1\\g!"
    valid_patched["terms"]["messages"]["obtainExp"] = "Mendapat %2 %1!"
    write_mv_json(patched_path, valid_patched)
    _verify_system_json_invariants(orig_path, patched_path)

    bad_variants: list[dict[str, Any]] = []

    v_locale = copy.deepcopy(valid_patched)
    v_locale["locale"] = "id_ID"
    bad_variants.append(v_locale)

    v_switches = copy.deepcopy(valid_patched)
    v_switches["switches"][1] = "Diubah"
    bad_variants.append(v_switches)

    v_basic = copy.deepcopy(valid_patched)
    v_basic["terms"]["basic"][0] = "Tingkat"
    bad_variants.append(v_basic)

    v_params = copy.deepcopy(valid_patched)
    v_params["terms"]["params"][0] = "HP Maks"
    bad_variants.append(v_params)

    v_cmd_len = copy.deepcopy(valid_patched)
    v_cmd_len["terms"]["commands"].append("Extra")
    bad_variants.append(v_cmd_len)

    v_cmd_null = copy.deepcopy(valid_patched)
    v_cmd_null["terms"]["commands"][7] = "NotNullAnymore"
    bad_variants.append(v_cmd_null)

    v_msg_printf = copy.deepcopy(valid_patched)
    v_msg_printf["terms"]["messages"]["obtainExp"] = "Mendapat %1!"
    bad_variants.append(v_msg_printf)

    v_msg_gold = copy.deepcopy(valid_patched)
    v_msg_gold["terms"]["messages"]["obtainGold"] = "Menemukan %1!"
    bad_variants.append(v_msg_gold)

    for variant in bad_variants:
        write_mv_json(patched_path, variant)
        with pytest.raises(OutputBuildError):
            _verify_system_json_invariants(orig_path, patched_path)

    # build_patch_zip enforces _verify_system_json_invariants on System.json changes.
    game_dir = tmp_path / "zip_game"
    _create_synthetic_mv_project(game_dir)
    parsed = extract_project(inspect_project(game_dir))
    bad_dict_path = tmp_path / "bad_system_dict.json"
    write_mv_json(
        bad_dict_path,
        {
            "commands": {"Fight": "Bertarung"},
            "messages": {
                "obtainGold": {"en": "%1\\G found!", "id": "Menemukan %1!"},
            },
        },
    )
    with pytest.raises(OutputBuildError):
        build_patch_zip(
            parsed,
            {"Map001:ev1:p0:u0": "Selamat datang pelancong."},
            tmp_path / "patch-id.zip",
            system_dict_path=bad_dict_path,
        )


def test_cli_export_report_only_without_zip_succeeds_and_leaves_system_untouched(
    tmp_path: Path,
) -> None:
    game_dir = tmp_path / "cli_game"
    app_root, data_dir = _create_synthetic_mv_project(game_dir)
    menu_img = app_root / "img" / "menus" / "Item.png"
    menu_img.parent.mkdir(parents=True, exist_ok=True)
    menu_img.write_bytes(b"PNG")

    sys_path = data_dir / "System.json"
    sys_before = sys_path.read_bytes()

    db_path = tmp_path / "cache.db"
    with TranslationCache(db_path):
        pass

    report_path = tmp_path / "report.json"
    exit_code = cli_main(
        [
            "-q",
            "export",
            str(game_dir),
            "--db",
            str(db_path),
            "--report",
            str(report_path),
        ]
    )
    assert exit_code == 0
    assert report_path.is_file()
    assert sys_path.read_bytes() == sys_before

    report_data = json.loads(report_path.read_text(encoding="utf-8"))
    sys_report = report_data["system_report"]
    assert isinstance(sys_report, dict)
    assert sys_report["commands_skipped_asset_bound"] == 1
    assert sys_report["commands_translated"] > 0
    assert sys_report["messages_translated"] >= 3


def test_shield_yanfly_pairing_hex_colors_tight_prefixes_and_free_plain_padding() -> None:
    # 1. Paired \fi...\fr and \fb...\fr in free_html without colliding with \C[n]...\C[0].
    italic_src = r"I was a \fi little \fr sleepy."
    italic_payload = shield_text(italic_src, mode="free_html")
    assert "<i id=" in italic_payload.masked_text
    assert "</i>" in italic_payload.masked_text
    italic_mt = (
        italic_payload.masked_text.replace("little", "sedikit")
        .replace("I was a", "Aku agak")
        .replace("sleepy.", "mengantuk.")
    )
    italic_restored = unshield_text(italic_mt, italic_payload)
    assert italic_restored == r"Aku agak \fi sedikit \fr mengantuk."
    assert validate_translation(italic_src, italic_restored).valid is True

    nested_src = r"\C[2]\fbBold\fr\C[0]"
    nested_payload = shield_text(nested_src, mode="free_html")
    assert '<b id="0"><strong id="1">Bold</strong></b>' == nested_payload.masked_text
    nested_mt = '<b id="0"> <strong id="1"> Tebal </strong> </b>'
    assert unshield_text(nested_mt, nested_payload) == r"\C[2]\fbTebal\fr\C[0]"
    assert validate_translation(nested_src, r"\C[2]\fbTebal\fr\C[0]").valid is True

    # Crossing tags fall back to void tags cleanly without mismatched HTML closing order.
    cross_a = r"\C[2]Alpha \fiBeta\C[0] Gamma\fr"
    cross_a_payload = shield_text(cross_a, mode="free_html")
    assert "<b id=" in cross_a_payload.masked_text
    assert "<i id=" not in cross_a_payload.masked_text
    assert unshield_text(cross_a_payload.masked_text, cross_a_payload) == cross_a

    cross_b = r"\fiAlpha \C[2]Beta\fr Gamma\C[0]"
    cross_b_payload = shield_text(cross_b, mode="free_html")
    assert "<i id=" in cross_b_payload.masked_text
    assert "<b id=" not in cross_b_payload.masked_text
    assert unshield_text(cross_b_payload.masked_text, cross_b_payload) == cross_b

    # 2. Hex colors (\C[#FF0000], \c[#0f0], \OC[#123456]).
    hex_src = r"\C[#FF0000]Danger\C[0] and \OC[#123456]Outline"
    hex_tokens = tokenize_mv_escapes(hex_src)
    assert any(t.kind == "ESCAPE_COLOR" and t.raw == r"\C[#FF0000]" for t in hex_tokens)
    assert any(t.kind == "ESCAPE_YANFLY" and t.raw == r"\OC[#123456]" for t in hex_tokens)
    for mode in ("free_html", "free_plain", "ai"):
        hex_payload = shield_text(hex_src, mode=mode)
        assert "#FF0000" not in hex_payload.masked_text
        assert "#123456" not in hex_payload.masked_text
        assert unshield_text(hex_payload.masked_text, hex_payload) == hex_src

    # 3. Extended Yanfly bracket codes.
    yanfly_src = r"Icon \II[5] Weapon \IW[3] Name \NI[2] Actor \AC[1] Text \TA[4]"
    yanfly_tokens = [t for t in tokenize_mv_escapes(yanfly_src) if t.kind == "ESCAPE_YANFLY"]
    assert [t.raw for t in yanfly_tokens] == [
        r"\II[5]",
        r"\IW[3]",
        r"\NI[2]",
        r"\AC[1]",
        r"\TA[4]",
    ]
    for mode in ("free_html", "free_plain", "ai"):
        yp = shield_text(yanfly_src, mode=mode)
        assert unshield_text(yp.masked_text, yp) == yanfly_src
    assert validate_translation(yanfly_src, yanfly_src).valid is True

    # 4. Unpaired tight prefix escape strips MT-inserted space in free_html.
    candy_src = r"\C[17]Candy!"
    candy_payload = shield_text(candy_src, mode="free_html")
    tag_id = next(iter(candy_payload.inline_map))
    assert unshield_text(f'<x id="{tag_id}"/> Permen!', candy_payload) == r"\C[17]Permen!"
    assert unshield_text(f'<x id="{tag_id}"/> \nPermen!', candy_payload) == "\\C[17] \nPermen!"

    # 5. free_plain synthetic spacing around ZXCxx prevents glued words and roundtrips cleanly.
    fire_src = r"\C[2]Fire\C[0]"
    fire_payload = shield_text(fire_src, mode="free_plain")
    assert fire_payload.masked_text == "ZXC00 Fire ZXC01"
    assert unshield_text(fire_payload.masked_text, fire_payload) == fire_src
    assert unshield_text("ZXC00 Api ZXC01", fire_payload) == r"\C[2]Api\C[0]"


def test_postedit_zero_width_prefix_spacing_and_leading_indent_preserved() -> None:
    editor = PostEditor()
    assert editor.postedit(r"terjaga \C[1] Tuan", bucket="DIALOGUE") == r"terjaga \C[1]Tuan"
    assert editor.postedit(r"terjaga \C[1]  Tuan", bucket="DIALOGUE") == r"terjaga \C[1]Tuan"
    assert editor.postedit(r"terjaga \fi Tuan", bucket="DIALOGUE") == r"terjaga \fiTuan"
    assert editor.postedit(r"terjaga \fb Tuan", bucket="DIALOGUE") == r"terjaga \fbTuan"
    assert editor.postedit(r"terjaga \{ Tuan", bucket="DIALOGUE") == r"terjaga \{Tuan"
    assert editor.postedit(r"terjaga \fs[24] Tuan", bucket="DIALOGUE") == r"terjaga \fs[24]Tuan"
    assert editor.postedit(r"  \C[1]selamat pagi !", bucket="DIALOGUE") == r"  \C[1]Selamat pagi!"
    assert editor.postedit(r"Segmen aman \V[1] terjaga", bucket="DIALOGUE") == (
        r"Segmen aman \V[1] terjaga"
    )
    assert editor.postedit(r"Ambil \C[2]pedang\C[0] sekarang", bucket="DIALOGUE") == (
        r"Ambil \C[2]pedang\C[0] sekarang"
    )
