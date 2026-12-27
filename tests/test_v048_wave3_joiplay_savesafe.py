"""Wave 3 v0.4.8 TDD tests: JoiPlay Android/Linux case-safety and Mode Save-Safe 401/405."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from lokarpg.cli import build_parser
from lokarpg.core.builder import _cara_pasang_text, build_patch_zip
from lokarpg.core.layout import apply_layout, resolve_layout_config
from lokarpg.core.models import (
    ExternalLocalizationInfo,
    LayoutConfig,
    LayoutProfile,
)
from lokarpg.engines.rm_json import inspector
from lokarpg.engines.rm_json.inspector import find_child_ci, inspect_project, iter_json_files_ci
from lokarpg.engines.rm_json.parser import extract_project, inject_project
from lokarpg.web.server import _StartJobBody


def _make_lowercase_mz_game(root: Path, *, long_dialogue: bool = False) -> Path:
    """Create a minimal MZ project with lowercase filenames (`data/system.json`, `map001.json`)."""
    data_dir = root / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    system = {
        "gameTitle": "JoiPlay Test",
        "currencyUnit": "G",
        "versionId": 123,
        "encryptionKey": "00" * 16,
        "advanced": {"screenWidth": 816, "uiAreaWidth": 816, "fontSize": 26},
        "terms": {
            "basic": ["Level"],
            "commands": ["Fight"],
            "params": ["Max HP"],
            "messages": {"touchUI": "Touch UI"},
        },
    }
    (data_dir / "system.json").write_text(json.dumps(system), encoding="utf-8")
    (data_dir / "MapInfos.json").write_text(
        json.dumps([None, {"id": 1, "name": "Town"}]), encoding="utf-8"
    )
    if long_dialogue:
        events_list = [
            {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2, ""]},
            {"code": 401, "indent": 0, "parameters": ["First line."]},
            {"code": 401, "indent": 0, "parameters": ["Second line."]},
            {"code": 105, "indent": 0, "parameters": [2, False]},
            {"code": 405, "indent": 0, "parameters": ["Scroll one."]},
            {"code": 405, "indent": 0, "parameters": ["Scroll two."]},
            {"code": 0, "indent": 0, "parameters": []},
        ]
    else:
        events_list = [
            {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2, ""]},
            {"code": 401, "indent": 0, "parameters": ["Hello brave hero!"]},
            {"code": 0, "indent": 0, "parameters": []},
        ]
    map_data = {
        "displayName": "Town",
        "events": [
            None,
            {
                "id": 1,
                "name": "EV001",
                "pages": [{"list": events_list}],
            },
        ],
    }
    (data_dir / "map001.json").write_text(json.dumps(map_data), encoding="utf-8")
    return root


# 1. Case-sensitivity for JoiPlay / Android / Linux ----------------------------------------------


def test_w3_inspector_uses_os_listdir_and_preserves_exact_case(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "system.json").write_text("{}", encoding="utf-8")
    (data_dir / "map001.json").write_text("{}", encoding="utf-8")

    with patch("lokarpg.engines.rm_json.inspector.os.listdir", wraps=__import__("os").listdir) as m:
        found = find_child_ci(data_dir, "System.json", want_dir=False)
        files = iter_json_files_ci(data_dir)
    assert m.call_count >= 2
    assert found is not None and found.name == "system.json"
    assert [p.name for p in files] == ["map001.json", "system.json"]


def test_w3_inject_project_and_build_patch_zip_preserve_source_filename_case(
    tmp_path: Path,
) -> None:
    game_root = _make_lowercase_mz_game(tmp_path / "game_ci")
    profile = inspector.inspect_project(game_root)
    parsed = extract_project(profile)
    dlg_unit = next(u for u in parsed.units if "Hello brave hero!" in u.source_text)
    translations = {dlg_unit.unit_id: "Halo pahlawan pemberani!"}

    # Direct inject_project preserves exact case of both map001.json and system.json.
    out_dir = tmp_path / "injected"
    out_dir.mkdir()
    inject_project(parsed, translations, output_data_dir=out_dir, translate_system=True)
    out_names = sorted(__import__("os").listdir(out_dir))
    assert "map001.json" in out_names
    assert "system.json" in out_names
    assert "Map001.json" not in out_names
    assert "System.json" not in out_names

    # build_patch_zip preserves exact source filenames inside ZipFile.namelist() & manifest.
    out_zip = tmp_path / "patch.zip"
    _, manifest = build_patch_zip(parsed, translations, out_zip, translate_system=True)
    with zipfile.ZipFile(out_zip, "r") as zf:
        names = set(zf.namelist())
    assert "data/map001.json" in names
    assert "data/system.json" in names
    assert "data/Map001.json" not in names
    assert "data/System.json" not in names
    manifest_files = {f["file_name"] for f in manifest["files"]}
    assert "map001.json" in manifest_files
    assert "system.json" in manifest_files


# 2. --layout-profile joiplay-safe ---------------------------------------------------------------


def test_w3_layout_profile_joiplay_safe_tightens_margins_and_keeps_4_rows(
    tmp_path: Path,
) -> None:
    game_root = _make_lowercase_mz_game(tmp_path / "game_jp")
    profile = inspect_project(game_root)

    cfg_default = resolve_layout_config(profile, layout_profile="default")
    cfg_joiplay = resolve_layout_config(profile, layout_profile="joiplay-safe")
    assert cfg_default.layout_profile == "default"
    assert cfg_joiplay.layout_profile == "joiplay-safe"
    assert cfg_joiplay.safety_margin <= 0.78
    assert cfg_joiplay.safety_margin < cfg_default.safety_margin
    assert cfg_joiplay.choice_max_width < cfg_default.choice_max_width
    assert cfg_joiplay.default_rows == 4

    # Check LayoutConfig accepts joiplay-safe & rejects invalid profile values.
    assert LayoutConfig(layout_profile="joiplay-safe").layout_profile == "joiplay-safe"
    assert LayoutProfile is not None
    with pytest.raises(ValidationError):
        LayoutConfig(layout_profile="unknown-profile")  # type: ignore[arg-type]

    # build_patch_zip records layout_profile in manifest.json.
    parsed = extract_project(profile)
    out_zip = tmp_path / "jp_patch.zip"
    _, manifest = build_patch_zip(parsed, {}, out_zip, layout_profile="joiplay-safe")
    assert manifest["layout_profile"] == "joiplay-safe"


def test_w3_cli_and_api_accept_layout_profile_and_save_safe() -> None:
    parser = build_parser()
    args_default = parser.parse_args(["translate", "dummy"])
    assert args_default.layout_profile == "default"
    assert args_default.save_safe is False

    args_custom = parser.parse_args(
        ["translate", "dummy", "--layout-profile", "joiplay-safe", "--save-safe"]
    )
    assert args_custom.layout_profile == "joiplay-safe"
    assert args_custom.save_safe is True

    body_default = _StartJobBody(scan_id="s1", mode="free")
    assert body_default.layout_profile == "default"
    assert body_default.save_safe is False
    body_custom = _StartJobBody(
        scan_id="s1", mode="free", layout_profile="joiplay-safe", save_safe=True
    )
    assert body_custom.layout_profile == "joiplay-safe"
    assert body_custom.save_safe is True
    with pytest.raises(ValidationError):
        _StartJobBody(scan_id="s1", mode="free", layout_profile="bad-profile")  # type: ignore[arg-type]


# 3. JoiPlay guide in CARA_PASANG.txt ------------------------------------------------------------


def test_w3_cara_pasang_includes_joiplay_and_zarchiver_guide() -> None:
    std_guide = _cara_pasang_text("My Game", "data", engine="mz")
    for token in ("JoiPlay", ".file_list", ".path_cache", "ZArchiver"):
        assert token in std_guide

    ext = ExternalLocalizationInfo(
        plugin_name="Hendrix_Localization",
        adapter_kind="hendrix_csv",
        file_rel_path="game_messages.csv",
        available_languages=("en", "id"),
        default_language="en",
        selected_source_language="en",
    )
    ext_guide = _cara_pasang_text("My Game", "data", engine="mz", external_localization=ext)
    for token in ("JoiPlay", ".file_list", ".path_cache", "ZArchiver"):
        assert token in ext_guide


# 4. Mode Save-Safe 401 & 405 --------------------------------------------------------------------


def test_w3_save_safe_locks_command_count_for_401_and_405(tmp_path: Path) -> None:
    game_root = _make_lowercase_mz_game(tmp_path / "game_ss", long_dialogue=True)
    profile = inspect_project(game_root)
    parsed = extract_project(profile)

    orig_map = json.loads((game_root / "data" / "map001.json").read_text(encoding="utf-8"))
    orig_list = orig_map["events"][1]["pages"][0]["list"]

    dlg_unit = next(u for u in parsed.units if "First line." in u.source_text)
    scr_unit = next(u for u in parsed.units if "Scroll one." in u.source_text)

    # Overflow case (> orig_slot_count): 5 lines into 2 slots for 401 and 4 lines into 2 for 405.
    overflow_tr = {
        dlg_unit.unit_id: "Baris satu.\nBaris dua.\nBaris tiga.\nBaris empat.\nBaris lima.",
        scr_unit.unit_id: "Gulir satu.\nGulir dua.\nGulir tiga.\nGulir empat.",
    }
    plan = apply_layout(parsed, overflow_tr, save_safe=True)
    assert plan.paginated_blocks == {}
    assert any(w.code == "pagination_disabled" for w in plan.report.warnings)

    out_dir = tmp_path / "ss_overflow"
    out_dir.mkdir()
    inject_project(
        parsed,
        plan.translations,
        output_data_dir=out_dir,
        paginated_blocks=plan.paginated_blocks,
        translate_system=False,
        save_safe=True,
    )
    patched_map = json.loads((out_dir / "map001.json").read_text(encoding="utf-8"))
    patched_list = patched_map["events"][1]["pages"][0]["list"]
    assert len(patched_list) == len(orig_list)
    assert [c["code"] for c in patched_list] == [c["code"] for c in orig_list]
    assert "\n" in patched_list[2]["parameters"][0]
    assert "Baris lima." in patched_list[2]["parameters"][0]
    assert "\n" in patched_list[5]["parameters"][0]
    assert "Gulir empat." in patched_list[5]["parameters"][0]

    # Underflow case (< orig_slot_count): 1 line into 2 slots pads with "".
    underflow_tr = {
        dlg_unit.unit_id: "Satu baris saja.",
        scr_unit.unit_id: "Satu gulir saja.",
    }
    out_dir2 = tmp_path / "ss_underflow"
    out_dir2.mkdir()
    inject_project(
        parsed,
        underflow_tr,
        output_data_dir=out_dir2,
        translate_system=False,
        save_safe=True,
    )
    patched_list2 = json.loads((out_dir2 / "map001.json").read_text(encoding="utf-8"))["events"][1][
        "pages"
    ][0]["list"]
    assert len(patched_list2) == len(orig_list)
    assert [c["code"] for c in patched_list2] == [c["code"] for c in orig_list]
    assert patched_list2[1]["parameters"][0] == "Satu baris saja."
    assert patched_list2[2]["parameters"][0] == ""
    assert patched_list2[4]["parameters"][0] == "Satu gulir saja."
    assert patched_list2[5]["parameters"][0] == ""

    # build_patch_zip passes save_safe invariant checks and records flag in manifest.json.
    out_zip = tmp_path / "ss_patch.zip"
    _, manifest = build_patch_zip(
        parsed,
        overflow_tr,
        out_zip,
        save_safe=True,
        translate_system=False,
    )
    assert manifest["save_safe"] is True
