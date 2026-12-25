"""Wave 4A TDD tests: .rpgmv_id/ trust boundary, 512 KB cap, and Windows/Linux case parity."""

from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from lokarpg.core.custom_rules import load_custom_glossary, load_custom_qa_rules
from lokarpg.engines.rm_json.inspector import (
    ENIGMA_EXE_THRESHOLD_BYTES,
    NotMVProjectError,
    inspect_project,
)
from lokarpg.engines.rm_json.parser import extract_project
from lokarpg.web.job_manager import JobManager, _load_map_display_names
from lokarpg.web.security import (
    MAX_RULES_YAML_BYTES,
    UnsafeArchiveError,
    safe_extract_zip,
    validate_local_mv_project_path,
)


def _make_zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _create_dir_link(link_path: Path, target_dir: Path) -> None:
    """Create a directory junction on Windows (no admin needed) or symlink on POSIX."""
    if sys.platform == "win32":
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link_path), str(target_dir)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            pytest.skip(f"Unable to create Windows junction: {proc.stderr or proc.stdout}")
    else:
        os.symlink(target_dir, link_path, target_is_directory=True)


def _make_minimal_mv_project(root: Path, *, upper_case: bool = False) -> Path:
    www_name = "WWW" if upper_case else "www"
    data_name = "DATA" if upper_case else "data"
    js_name = "JS" if upper_case else "js"
    sys_name = "SYSTEM.JSON" if upper_case else "System.json"
    map_name = "MAP001.JSON" if upper_case else "Map001.json"
    actors_name = "ACTORS.JSON" if upper_case else "Actors.json"
    plugins_name = "Plugins.JS" if upper_case else "plugins.js"
    core_name = "RPG_CORE.JS" if upper_case else "rpg_core.js"
    map_infos_name = "MAPINFOS.JSON" if upper_case else "MapInfos.json"

    data_dir = root / www_name / data_name
    js_dir = root / www_name / js_name
    data_dir.mkdir(parents=True, exist_ok=True)
    js_dir.mkdir(parents=True, exist_ok=True)

    (data_dir / sys_name).write_text(
        json.dumps({"gameTitle": "Case Parity Quest", "locale": "en_US", "currencyUnit": "G"}),
        encoding="utf-8",
    )
    (data_dir / actors_name).write_text(
        json.dumps([None, {"id": 1, "name": "Alden", "nickname": "Knight"}]),
        encoding="utf-8",
    )
    (data_dir / map_infos_name).write_text(
        json.dumps([None, {"id": 1, "name": "Capital Square"}]),
        encoding="utf-8",
    )
    (data_dir / map_name).write_text(
        json.dumps(
            {
                "displayName": "Capital Square",
                "events": [
                    None,
                    {
                        "id": 1,
                        "name": "EV001",
                        "pages": [
                            {
                                "list": [
                                    {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                                    {"code": 401, "indent": 0, "parameters": ["Hello adventurer!"]},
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
    (js_dir / core_name).write_text("// MV core stub\n", encoding="utf-8")
    (js_dir / plugins_name).write_text(
        'var $plugins = [{"name":"YEP_MessageCore","status":true,"parameters":{}}];\n',
        encoding="utf-8",
    )
    return root


@pytest.mark.parametrize(
    "member_name",
    [
        ".rpgmv_id/cache.db",
        ".RPGMV_ID/style_profile.yaml",
        "MyGame/.Rpgmv_Id/custom_glossary.yaml",
        "MyGame/www/.rpgmv_id/custom_qa_rules.yaml",
    ],
)
def test_w4a_safe_extract_zip_rejects_rpgmv_id_case_insensitive(
    tmp_path: Path,
    member_name: str,
) -> None:
    payload = _make_zip_bytes(
        {
            "www/data/System.json": b'{"gameTitle":"Demo"}',
            member_name: b"malicious: true\n",
        }
    )
    with pytest.raises(UnsafeArchiveError, match=r"\.rpgmv_id"):
        safe_extract_zip(payload, tmp_path / "out")


def test_w4a_safe_extract_zip_case_insensitive_layout_and_collision_rejection(
    tmp_path: Path,
) -> None:
    # Single top wrapper folder with uppercase WWW/DATA/SYSTEM.JSON should unwrap cleanly.
    wrapped = _make_zip_bytes(
        {
            "GameBundle/WWW/DATA/SYSTEM.JSON": b'{"gameTitle":"Upper"}',
            "GameBundle/WWW/DATA/MAP001.JSON": b'{"events":[null]}',
        }
    )
    out1 = safe_extract_zip(wrapped, tmp_path / "wrapped")
    assert (out1 / "WWW" / "DATA" / "SYSTEM.JSON").is_file()

    # Flat archive with uppercase SYSTEM.JSON should nest under data/.
    flat = _make_zip_bytes({"SYSTEM.JSON": b'{"gameTitle":"Flat"}'})
    out2 = safe_extract_zip(flat, tmp_path / "flat")
    assert (out2 / "data" / "SYSTEM.JSON").is_file()

    # Case-collision duplicates must still be rejected.
    colliding = _make_zip_bytes(
        {
            "data/System.json": b'{"gameTitle":"A"}',
            "DATA/system.json": b'{"gameTitle":"B"}',
        }
    )
    with pytest.raises(UnsafeArchiveError, match="duplicate"):
        safe_extract_zip(colliding, tmp_path / "collide")


def test_w4a_workspace_path_guard_rejects_reparse_junction_and_oversize(
    tmp_path: Path,
) -> None:
    from lokarpg.web.security import (
        _is_reparse_or_symlink,
        assert_safe_workspace_path,
        read_bounded_workspace_text,
    )

    project_root = _make_minimal_mv_project(tmp_path / "game")
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    (outside_dir / "style_profile.yaml").write_text("genre_and_tone: leaked\n", encoding="utf-8")

    # Real junction (Windows) or symlink (POSIX) for .rpgmv_id escaping project_root.
    work_dir = project_root / ".rpgmv_id"
    _create_dir_link(work_dir, outside_dir)
    assert _is_reparse_or_symlink(work_dir) is True

    with pytest.raises(ValueError, match="symlink|junction|escapes"):
        assert_safe_workspace_path(work_dir / "style_profile.yaml", project_root)

    with pytest.raises(ValueError, match="symlink|junction|escapes"):
        read_bounded_workspace_text(work_dir / "style_profile.yaml", project_root)

    # Windows Python 3.11 fallback: no os.path.isjunction, detect via FILE_ATTRIBUTE_REPARSE_POINT.
    dummy_file = project_root / "reparse_probe"
    dummy_file.write_text("x", encoding="utf-8")
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    fake_stat = SimpleNamespace(st_file_attributes=reparse_flag)
    fake_os_path = SimpleNamespace(
        normpath=os.path.normpath,
        commonpath=os.path.commonpath,
        expanduser=os.path.expanduser,
    )
    with (
        patch(
            "lokarpg.web.security.os",
            SimpleNamespace(lstat=lambda _p: fake_stat, path=fake_os_path),
        ),
        patch.object(Path, "is_symlink", return_value=False),
    ):
        assert _is_reparse_or_symlink(dummy_file) is True


def test_w4a_map_infos_and_workspace_yaml_enforce_512kb_cap_and_symlink_escape(
    tmp_path: Path,
) -> None:
    project_root = _make_minimal_mv_project(tmp_path / "game")
    map_infos_path = project_root / "www" / "data" / "MapInfos.json"
    assert _load_map_display_names(project_root) == {"Map001.json": "Capital Square"}

    # Oversized MapInfos.json (> 512 KB) must be safely ignored (returns {}).
    oversized_name = "A" * (MAX_RULES_YAML_BYTES + 128)
    map_infos_path.write_text(
        json.dumps([None, {"id": 1, "name": oversized_name}]),
        encoding="utf-8",
    )
    assert map_infos_path.stat().st_size > MAX_RULES_YAML_BYTES
    assert _load_map_display_names(project_root) == {}

    # Junction-escaped data directory for MapInfos.json must be safely ignored.
    esc_project = tmp_path / "esc_game"
    (esc_project / "www").mkdir(parents=True)
    outside_data = tmp_path / "outside_data"
    outside_data.mkdir()
    (outside_data / "MapInfos.json").write_text(
        json.dumps([None, {"id": 1, "name": "Escaped Map"}]),
        encoding="utf-8",
    )
    _create_dir_link(esc_project / "www" / "data", outside_data)
    assert _load_map_display_names(esc_project) == {}

    # Oversized workspace YAML (> 512 KB) in .rpgmv_id/ must be rejected.
    work_dir = project_root / ".rpgmv_id"
    work_dir.mkdir(parents=True, exist_ok=True)
    big_glossary = work_dir / "custom_glossary.yaml"
    big_glossary.write_text("Hero: " + ("x" * (MAX_RULES_YAML_BYTES + 1)), encoding="utf-8")
    with pytest.raises(ValueError, match=str(MAX_RULES_YAML_BYTES)):
        load_custom_glossary(big_glossary, project_root=project_root)

    big_qa = work_dir / "custom_qa_rules.yaml"
    big_qa.write_text(
        "prompt_avoid_words:\n  - " + ("y" * (MAX_RULES_YAML_BYTES + 1)) + "\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match=str(MAX_RULES_YAML_BYTES)):
        load_custom_qa_rules(big_qa, project_root=project_root)


@pytest.mark.anyio
async def test_w4a_job_manager_rejects_escaped_rpgmv_id_dir(tmp_path: Path) -> None:
    project_root = _make_minimal_mv_project(tmp_path / "game")
    outside_dir = tmp_path / "outside_work"
    outside_dir.mkdir()
    (outside_dir / "style_profile.yaml").write_text(
        "genre_and_tone: Escape attempt\n",
        encoding="utf-8",
    )
    _create_dir_link(project_root / ".rpgmv_id", outside_dir)

    manager = JobManager()
    try:
        with pytest.raises(ValueError, match="symlink|junction|escapes"):
            await manager.register_scan(project_path=project_root)
    finally:
        await manager.shutdown()


def test_w4a_inspector_and_parser_case_insensitive_parity(tmp_path: Path) -> None:
    from lokarpg.engines.rm_json.inspector import find_child_ci

    project_root = _make_minimal_mv_project(tmp_path / "upper_game", upper_case=True)

    # find_child_ci resolves exact case or casefolded fallback deterministically.
    www_dir = find_child_ci(project_root, "www", want_dir=True)
    assert www_dir is not None and www_dir.name == "WWW"
    data_dir = find_child_ci(www_dir, "data", want_dir=True)
    assert data_dir is not None and data_dir.name == "DATA"
    sys_file = find_child_ci(data_dir, "System.json", want_dir=False)
    assert sys_file is not None and sys_file.name == "SYSTEM.JSON"

    # Full local validation, inspection, and extraction on uppercase MV structure.
    validated = validate_local_mv_project_path(str(project_root))
    assert validated == project_root.resolve()

    profile = inspect_project(project_root)
    assert profile.engine == "mv"
    assert profile.game_title == "Case Parity Quest"
    assert profile.plugins.yep_message_core is True
    assert "Actors" in profile.database.loaded_tables
    assert any(name.casefold() == "map001.json" for name in profile.data_files)

    parsed = extract_project(profile, source_lang="en")
    assert any("Hello adventurer!" in u.source_text for u in parsed.units)
    assert _load_map_display_names(project_root) == {"Map001.json": "Capital Square"}

    # Uppercase Game.EXE Enigma detection must work case-insensitively on Linux and Windows.
    enigma_dir = tmp_path / "enigma_upper"
    enigma_dir.mkdir()
    exe_file = enigma_dir / "Game.EXE"
    with exe_file.open("wb") as handle:
        handle.seek(ENIGMA_EXE_THRESHOLD_BYTES + 1)
        handle.write(b"\x00")
    with pytest.raises(NotMVProjectError) as exc_info:
        inspect_project(enigma_dir)
    assert exc_info.value.code == "enigma_bundle_detected"
