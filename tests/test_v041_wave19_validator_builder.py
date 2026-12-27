from __future__ import annotations

import json
import zipfile
from pathlib import Path
from typing import Any

import pytest

from lokarpg.core.builder import (
    _DATABASE_MESSAGE_ALLOWED_FIELDS,
    OutputBuildError,
    _verify_database_messages_data_invariants,
    build_patch_zip,
)
from lokarpg.core.validator import (
    collect_command_skeleton,
    verify_structure_invariant,
)
from lokarpg.engines.rm_json.inspector import inspect_project
from lokarpg.engines.rm_json.parser import extract_project


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _make_jp_mz_project(root: Path, actors: list[Any]) -> Path:
    data_dir = root / "data"
    _write_json(
        data_dir / "System.json",
        {
            "gameTitle": "Wave 19 Test",
            "versionId": 1,
            "terms": {"commands": ["戦う"], "messages": {}},
        },
    )
    _write_json(data_dir / "Actors.json", actors)
    _write_json(data_dir / "Classes.json", [None])
    _write_json(data_dir / "Skills.json", [None])
    _write_json(data_dir / "States.json", [None])
    _write_json(data_dir / "Items.json", [None])
    _write_json(data_dir / "Weapons.json", [None])
    _write_json(data_dir / "Armors.json", [None])
    _write_json(data_dir / "Enemies.json", [None])
    _write_json(
        data_dir / "MapInfos.json",
        [None, {"id": 1, "name": "村", "parentId": 0, "order": 1}],
    )
    _write_json(
        data_dir / "Map001.json",
        {
            "displayName": "村",
            "events": [
                None,
                {
                    "id": 1,
                    "name": "EV001",
                    "pages": [
                        {
                            "conditions": {},
                            "list": [
                                {"code": 320, "indent": 0, "parameters": [1, "デルカ"]},
                                {"code": 324, "indent": 0, "parameters": [1, "蒼き刃"]},
                                {"code": 0, "indent": 0, "parameters": []},
                            ],
                        }
                    ],
                },
            ],
        },
    )
    _write_json(
        data_dir / "CommonEvents.json",
        [
            None,
            {
                "id": 1,
                "name": "CE1",
                "list": [
                    {"code": 320, "indent": 0, "parameters": [2, "ヴァイス"]},
                    {"code": 324, "indent": 0, "parameters": [2, "白狼"]},
                    {"code": 0, "indent": 0, "parameters": []},
                ],
            },
        ],
    )
    _write_json(
        data_dir / "Troops.json",
        [
            None,
            {
                "id": 1,
                "name": "TR1",
                "pages": [
                    {
                        "conditions": {},
                        "list": [
                            {"code": 320, "indent": 0, "parameters": [1, "カルド"]},
                            {"code": 0, "indent": 0, "parameters": []},
                        ],
                    }
                ],
            },
        ],
    )
    return root


@pytest.mark.parametrize("code", [320, 324])
def test_structure_invariant_allows_str_param1_change_for_320_324(code: int) -> None:
    orig = [
        {"code": code, "indent": 0, "parameters": [1, "デルカ"]},
        {"code": 0, "indent": 0, "parameters": []},
    ]
    patched = [
        {"code": code, "indent": 0, "parameters": [1, "Deruka"]},
        {"code": 0, "indent": 0, "parameters": []},
    ]
    result = verify_structure_invariant(orig, patched)
    assert result.valid is True
    assert result.issues == ()


@pytest.mark.parametrize("code", [320, 324])
def test_structure_invariant_rejects_actor_id_and_extra_param_changes_for_320_324(
    code: int,
) -> None:
    orig = [
        {"code": code, "indent": 0, "parameters": [1, "デルカ", "keep"]},
        {"code": 0, "indent": 0, "parameters": []},
    ]
    changed_id = [
        {"code": code, "indent": 0, "parameters": [2, "Deruka", "keep"]},
        {"code": 0, "indent": 0, "parameters": []},
    ]
    changed_tail = [
        {"code": code, "indent": 0, "parameters": [1, "Deruka", "mutated"]},
        {"code": 0, "indent": 0, "parameters": []},
    ]
    changed_len = [
        {"code": code, "indent": 0, "parameters": [1, "Deruka"]},
        {"code": 0, "indent": 0, "parameters": []},
    ]
    changed_type = [
        {"code": code, "indent": 0, "parameters": [1, 99, "keep"]},
        {"code": 0, "indent": 0, "parameters": []},
    ]

    for mutated in (changed_id, changed_tail, changed_len, changed_type):
        result = verify_structure_invariant(orig, mutated)
        assert result.valid is False
        assert any(i.code == "command_skeleton_mismatch" for i in result.issues)


@pytest.mark.parametrize("code", [320, 324])
def test_collect_command_skeleton_keeps_non_str_param1_frozen_for_320_324(code: int) -> None:
    cmds_int = [{"code": code, "indent": 0, "parameters": [1, 42]}]
    skel_int, _ = collect_command_skeleton(cmds_int, "orig")
    assert skel_int == [("CMD", code, 0, ("list", (("int", 1), ("int", 42))))]

    cmds_str = [{"code": code, "indent": 0, "parameters": [1, "デルカ"]}]
    skel_str, _ = collect_command_skeleton(cmds_str, "orig")
    assert skel_str != skel_int
    assert skel_str[0][0:3] == ("CMD", code, 0)
    assert skel_str[0][3][0] == "list"
    assert skel_str[0][3][1][0] == ("int", 1)
    assert skel_str[0][3][1][1] != ("str", "デルカ")


@pytest.mark.parametrize("code", [122, 321, 325])
def test_other_event_codes_keep_param1_frozen(code: int) -> None:
    orig = [
        {"code": code, "indent": 0, "parameters": [1, "orig_val"]},
        {"code": 0, "indent": 0, "parameters": []},
    ]
    patched = [
        {"code": code, "indent": 0, "parameters": [1, "changed_val"]},
        {"code": 0, "indent": 0, "parameters": []},
    ]
    skel, _ = collect_command_skeleton(orig, "orig")
    assert skel[0] == (
        "CMD",
        code,
        0,
        ("list", (("int", 1), ("str", "orig_val"))),
    )
    result = verify_structure_invariant(orig, patched)
    assert result.valid is False
    assert any(i.code == "command_skeleton_mismatch" for i in result.issues)


def test_actors_json_registered_in_database_message_allowed_fields() -> None:
    assert _DATABASE_MESSAGE_ALLOWED_FIELDS["Actors.json"] == frozenset(
        {"name", "nickname", "profile", "note"}
    )


def test_actors_json_invariants_allow_name_nickname_and_reject_structural_drift() -> None:
    orig = [
        None,
        {
            "id": 1,
            "name": "デルカ",
            "nickname": "蒼き刃",
            "profile": "騎士",
            "battlerName": "Actor1_1",
        },
    ]
    allowed = _DATABASE_MESSAGE_ALLOWED_FIELDS["Actors.json"]

    valid_patched = [
        None,
        {
            "id": 1,
            "name": "Deruka",
            "nickname": "Bilah Biru",
            "profile": "騎士",
            "battlerName": "Actor1_1",
        },
    ]
    _verify_database_messages_data_invariants(orig, valid_patched, "Actors.json", allowed)

    bad_id = [
        None,
        {**orig[1], "id": 2},
    ]
    bad_len = [*orig, {"id": 2, "name": "X", "nickname": "", "profile": "", "battlerName": ""}]
    bad_null = [
        {"id": 0, "name": "", "nickname": "", "profile": "", "battlerName": ""},
        orig[1],
    ]
    bad_battler = [
        None,
        {**orig[1], "battlerName": "Actor1_2"},
    ]

    for bad_data in (bad_id, bad_len, bad_null, bad_battler):
        with pytest.raises(OutputBuildError):
            _verify_database_messages_data_invariants(orig, bad_data, "Actors.json", allowed)


def test_build_patch_zip_allows_jp_actor_and_320_324_translations(tmp_path: Path) -> None:
    actors = [
        None,
        {
            "id": 1,
            "name": "デルカ",
            "nickname": "蒼き刃",
            "profile": "騎士",
            "battlerName": "Actor1_1",
        },
        {
            "id": 2,
            "name": "ヴァイス",
            "nickname": "白狼",
            "profile": "傭兵",
            "battlerName": "Actor1_2",
        },
    ]
    game_dir = _make_jp_mz_project(tmp_path / "game", actors)
    profile = inspect_project(game_dir)
    parsed = extract_project(profile, source_lang="ja")

    mapping = {
        "デルカ": "Deruka",
        "蒼き刃": "Bilah Biru",
        "ヴァイス": "Weiss",
        "白狼": "Serigala Putih",
        "カルド": "Cardo",
    }
    translations = {
        u.unit_id: mapping[u.source_text] for u in parsed.units if u.source_text in mapping
    }

    zip_path, _manifest = build_patch_zip(
        parsed,
        translations,
        tmp_path / "patch-id.zip",
        translate_system=False,
        source_lang="ja",
    )
    with zipfile.ZipFile(zip_path) as zf:
        patched_actors = json.loads(zf.read("data/Actors.json").decode("utf-8"))
        patched_map = json.loads(zf.read("data/Map001.json").decode("utf-8"))
        patched_common = json.loads(zf.read("data/CommonEvents.json").decode("utf-8"))
        patched_troops = json.loads(zf.read("data/Troops.json").decode("utf-8"))

    # Actor 1 name is locked by cross_ref_lock:320 (Map001/Troops code 320 references actor 1).
    assert patched_actors[1]["name"] == "デルカ"
    assert patched_actors[1]["nickname"] == "Bilah Biru"
    assert patched_actors[1]["profile"] == "騎士"
    assert patched_actors[1]["battlerName"] == "Actor1_1"
    cmds_map = patched_map["events"][1]["pages"][0]["list"]
    assert cmds_map[0]["parameters"] == [1, "Deruka"]
    assert cmds_map[1]["parameters"] == [1, "Bilah Biru"]
    cmds_common = patched_common[1]["list"]
    assert cmds_common[0]["parameters"] == [2, "Weiss"]
    assert cmds_common[1]["parameters"] == [2, "Serigala Putih"]
    cmds_troop = patched_troops[1]["pages"][0]["list"]
    assert cmds_troop[0]["parameters"] == [1, "Cardo"]


def test_build_patch_zip_rejects_320_actor_id_mutation_and_actor_forbidden_field(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import lokarpg.core.builder as builder_mod

    actors = [
        None,
        {
            "id": 1,
            "name": "デルカ",
            "nickname": "蒼き刃",
            "profile": "騎士",
            "battlerName": "Actor1_1",
        },
    ]
    game_dir = _make_jp_mz_project(tmp_path / "game_bad", actors)
    profile = inspect_project(game_dir)
    parsed = extract_project(profile, source_lang="ja")
    real_inject = builder_mod.inject_project

    def _inject_mutated_320_id(*args: Any, **kwargs: Any) -> Any:
        out_dir = Path(kwargs["output_data_dir"])
        result = real_inject(*args, **kwargs)
        data = json.loads((game_dir / "data" / "Map001.json").read_text(encoding="utf-8"))
        data["events"][1]["pages"][0]["list"][0]["parameters"] = [99, "Deruka"]
        _write_json(out_dir / "Map001.json", data)
        captured = kwargs.get("capture_injected")
        if isinstance(captured, dict):
            captured.pop("Map001.json", None)
        return result

    monkeypatch.setattr(builder_mod, "inject_project", _inject_mutated_320_id)
    with pytest.raises(OutputBuildError, match="Structure check failed"):
        build_patch_zip(
            parsed,
            {},
            tmp_path / "bad-320.zip",
            translate_system=False,
            source_lang="ja",
        )

    def _inject_mutated_actor_battler(*args: Any, **kwargs: Any) -> Any:
        out_dir = Path(kwargs["output_data_dir"])
        result = real_inject(*args, **kwargs)
        data = json.loads((game_dir / "data" / "Actors.json").read_text(encoding="utf-8"))
        data[1]["battlerName"] = "Tampered"
        _write_json(out_dir / "Actors.json", data)
        captured = kwargs.get("capture_injected")
        if isinstance(captured, dict):
            captured.pop("Actors.json", None)
        return result

    monkeypatch.setattr(builder_mod, "inject_project", _inject_mutated_actor_battler)
    with pytest.raises(OutputBuildError, match=r"Non-message field changed in Actors\.json"):
        build_patch_zip(
            parsed,
            {},
            tmp_path / "bad-actors.zip",
            translate_system=False,
            source_lang="ja",
        )
