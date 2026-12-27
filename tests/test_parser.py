from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

from lokarpg.core.models import (
    ChoiceGroup,
    DialogueBlock,
    LogicScanReport,
    ParsedProject,
    ScrollBlock,
    TextUnit,
)
from lokarpg.engines.rm_json.inspector import (
    assert_strict_json_equal,
    inspect_project,
    read_mv_json,
)
from lokarpg.engines.rm_json.logic_scanner import scan_project_logic
from lokarpg.engines.rm_json.parser import (
    extract_project,
    inject_project,
    parse_mpp_choice_affixes,
    parse_mpp_choice_prefix,
    translate_system_json,
)

FIXTURE_ROOT = Path(__file__).resolve().parent / "fixtures" / "sample_mv_game"


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


def _make_minimal_project(
    root: Path,
    *,
    plugins: list[dict[str, Any]] | None = None,
    actors: list[Any] | None = None,
    system_overrides: dict[str, Any] | None = None,
) -> Path:
    www = root / "www"
    data_dir = www / "data"
    system: dict[str, Any] = {
        "gameTitle": "Parser Test",
        "currencyUnit": "G",
        "locale": "en_US",
        "switches": ["", "FlagA"],
        "variables": ["", "VarA"],
        "terms": {
            "basic": ["Level", "Lv", "HP", "HP", "MP", "MP", "TP", "TP", "EXP", "EXP"],
            "commands": [
                "Fight",
                "Escape",
                "Attack",
                "Guard",
                "Item",
                "Skill",
                "Equip",
                "Status",
                "Formation",
                "Save",
                "Game End",
                "Options",
                "Weapon",
                "Armor",
                "Key Item",
                "Equip",
                "Optimize",
                "Clear",
                "New Game",
                "Continue",
                None,
                "To Title",
                "Cancel",
                None,
                "Buy",
                "Sell",
            ],
            "params": ["Max HP"],
            "messages": {
                "alwaysDash": "Always Dash",
                "obtainGold": "%1\\G found!",
                "actorDamage": "%1 took %2 damage!",
                "actionFailure": "There was no effect on %1!",
            },
        },
    }
    if system_overrides:
        system.update(system_overrides)

    _write_json(data_dir / "System.json", system)
    _write_json(
        data_dir / "Actors.json",
        actors
        if actors is not None
        else [
            None,
            {"id": 1, "name": "Aldric", "faceName": "Actor1", "faceIndex": 0},
            {"id": 2, "name": "Lyra", "faceName": "Actor1", "faceIndex": 1},
        ],
    )
    js_dir = www / "js"
    js_dir.mkdir(parents=True, exist_ok=True)
    plugin_entries = plugins if plugins is not None else []
    (js_dir / "plugins.js").write_text(
        f"var $plugins =\n{json.dumps(plugin_entries, ensure_ascii=False)};\n",
        encoding="utf-8",
    )
    return root


def test_extract_sample_mv_fixture_covers_maps_common_events_and_troops() -> None:
    profile = inspect_project(FIXTURE_ROOT)
    parsed = extract_project(profile)

    assert isinstance(parsed, ParsedProject)
    assert isinstance(parsed.logic_scan, LogicScanReport)
    assert all(isinstance(u, TextUnit) for u in parsed.units)
    assert all(isinstance(b, DialogueBlock) for b in parsed.dialogue_blocks)
    assert all(isinstance(g, ChoiceGroup) for g in parsed.choice_groups)
    assert all(isinstance(s, ScrollBlock) for s in parsed.scroll_blocks)

    touched_files = {u.file_name for u in parsed.units}
    assert touched_files == {
        "Map001.json",
        "CommonEvents.json",
        "Troops.json",
        "Actors.json",
        "Items.json",
        "Skills.json",
        "States.json",
    }
    assert "MapInfos.json" not in touched_files
    assert not any(u.source_text == "Slime*2" for u in parsed.units)

    display_units = [
        u for u in parsed.units if u.bucket == "UI_MENU" and u.file_name == "Map001.json"
    ]
    assert len(display_units) == 1
    assert display_units[0].source_text == "Silverbrook Village"

    dialogue_units = [u for u in parsed.units if u.bucket == "DIALOGUE"]
    assert dialogue_units[0].speaker == "Aldric"
    assert dialogue_units[0].has_choices_after is True
    assert (
        "\\n<Aldric>Halt! Are you carrying the \\C[2]Red Potion\\C[0]"
        in dialogue_units[0].source_text
    )
    assert "that \\N[2] asked for? We only have \\V[1]\\G left!" in dialogue_units[0].source_text

    speakers = [u.speaker for u in dialogue_units]
    assert speakers == ["Aldric", "Lyra", "NARRATOR", "Aldric", "NARRATOR"]

    choice_units = [u for u in parsed.units if u.bucket == "CHOICE"]
    assert [(u.choice_prefix, u.source_text) for u in choice_units] == [
        ("", "Yes, take it."),
        ("", "No, I need it."),
        ("if($gameSwitches.value(2))", "Show Secret Key"),
    ]

    scroll_units = [u for u in parsed.units if u.bucket == "SCROLL"]
    assert [u.source_text for u in scroll_units] == [
        "Long ago, the kingdom of Silverbrook stood in peace.",
        "Until the shadow fell upon the eastern tower.",
    ]


def test_target_files_strictly_match_map_nnn_and_skip_null_slots(tmp_path: Path) -> None:
    root = _make_minimal_project(tmp_path)
    data_dir = root / "www" / "data"
    _write_json(data_dir / "MapInfos.json", [None, {"id": 1, "name": "Secret Admin Map"}])
    _write_json(
        data_dir / "Map12.json",
        {"displayName": "Not Three Digits", "events": []},
    )
    _write_json(
        data_dir / "Map002.json",
        {
            "displayName": "Harbor",
            "events": [
                None,
                None,
                {
                    "id": 2,
                    "name": "Sailor",
                    "pages": [
                        {
                            "list": [
                                {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                                {"code": 401, "indent": 0, "parameters": ["Ahoy!"]},
                                {"code": 0, "indent": 0, "parameters": []},
                            ]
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
            None,
            {
                "id": 2,
                "name": "CE2",
                "list": [
                    {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                    {"code": 401, "indent": 0, "parameters": ["Common hello"]},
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
                "name": "Dragon*1",
                "pages": [
                    {
                        "list": [
                            {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                            {"code": 401, "indent": 0, "parameters": ["Roar!"]},
                            {"code": 0, "indent": 0, "parameters": []},
                        ]
                    }
                ],
            },
        ],
    )

    parsed = extract_project(inspect_project(root))
    sources = [u.source_text for u in parsed.units if u.file_name != "Actors.json"]
    assert sources == ["Harbor", "Ahoy!", "Common hello", "Roar!"]


def test_dialogue_101_preserves_extended_params_paragraphs_face_only_and_speakers(
    tmp_path: Path,
) -> None:
    root = _make_minimal_project(
        tmp_path,
        actors=[
            None,
            {"id": 1, "name": "Aldric", "faceName": "Actor1", "faceIndex": 0},
            {"id": 2, "name": "TwinsA", "faceName": "SharedFace", "faceIndex": 3},
            {"id": 3, "name": "TwinsB", "faceName": "SharedFace", "faceIndex": 3},
        ],
    )
    data_dir = root / "www" / "data"
    extended_101_params = ["Actor1", 0, 0, 2, "ExtraPluginArg", 99]
    _write_json(
        data_dir / "Map001.json",
        {
            "displayName": "",
            "events": [
                None,
                {
                    "id": 1,
                    "name": "SpeakerCases",
                    "pages": [
                        {
                            "list": [
                                {"code": 101, "indent": 0, "parameters": extended_101_params},
                                {"code": 401, "indent": 0, "parameters": ["First line"]},
                                {"code": 401, "indent": 0, "parameters": ["second line."]},
                                {"code": 401, "indent": 0, "parameters": [""]},
                                {"code": 401, "indent": 0, "parameters": ["Second paragraph."]},
                                {
                                    "code": 101,
                                    "indent": 0,
                                    "parameters": ["SharedFace", 3, 0, 2],
                                },
                                {
                                    "code": 401,
                                    "indent": 0,
                                    "parameters": ["\\nr<Shopkeep>Welcome!"],
                                },
                                {
                                    "code": 101,
                                    "indent": 0,
                                    "parameters": ["SharedFace", 3, 0, 2],
                                },
                                {
                                    "code": 401,
                                    "indent": 0,
                                    "parameters": ["Ambiguous face speaker."],
                                },
                                {"code": 101, "indent": 0, "parameters": ["Actor1", 0, 0, 2]},
                                {"code": 103, "indent": 0, "parameters": [1, 2]},
                                {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                                {"code": 401, "indent": 0, "parameters": ["Pick an item."]},
                                {"code": 104, "indent": 0, "parameters": [2, 1]},
                                {"code": 0, "indent": 0, "parameters": []},
                            ]
                        }
                    ],
                },
            ],
        },
    )

    parsed = extract_project(inspect_project(root))
    assert len(parsed.dialogue_blocks) == 4
    assert parsed.dialogue_blocks[0].header_parameters == tuple(extended_101_params)

    dialogue_units = [u for u in parsed.units if u.bucket == "DIALOGUE"]
    assert [(u.speaker, u.source_text, u.has_choices_after) for u in dialogue_units] == [
        ("Aldric", "First line second line.", False),
        ("Aldric", "Second paragraph.", False),
        ("Shopkeep", "\\nr<Shopkeep>Welcome!", False),
        ("face:SharedFace_3", "Ambiguous face speaker.", False),
        ("NARRATOR", "Pick an item.", True),
    ]

    translations = {
        dialogue_units[0].unit_id: "Baris satu\nbaris dua.",
        dialogue_units[1].unit_id: "Paragraf kedua.",
    }
    inject_project(parsed, translations, translate_system=False)

    reloaded = read_mv_json(data_dir / "Map001.json")
    cmd_list = reloaded["events"][1]["pages"][0]["list"]
    assert cmd_list[0]["parameters"] == extended_101_params
    assert [c["parameters"][0] for c in cmd_list[1:5]] == [
        "Baris satu",
        "baris dua.",
        "",
        "Paragraf kedua.",
    ]
    face_only_idx = next(i for i, c in enumerate(cmd_list) if c["code"] == 103)
    assert cmd_list[face_only_idx - 1] == {
        "code": 101,
        "indent": 0,
        "parameters": ["Actor1", 0, 0, 2],
    }


def test_choice_102_402_nested_choices_and_atomic_injection(tmp_path: Path) -> None:
    root = _make_minimal_project(tmp_path)
    data_dir = root / "www" / "data"
    _write_json(
        data_dir / "Map001.json",
        {
            "displayName": "",
            "events": [
                None,
                {
                    "id": 1,
                    "name": "NestedChoices",
                    "pages": [
                        {
                            "list": [
                                {
                                    "code": 102,
                                    "indent": 0,
                                    "parameters": [["Enter", "Leave"], 1, 0, 2, 0],
                                },
                                {"code": 402, "indent": 0, "parameters": [0, "Enter"]},
                                {
                                    "code": 102,
                                    "indent": 1,
                                    "parameters": [["Left", "Right"], 1, 0, 2, 0],
                                },
                                {"code": 402, "indent": 1, "parameters": [1, "Right"]},
                                {"code": 0, "indent": 2, "parameters": []},
                                {"code": 402, "indent": 1, "parameters": [0, "Left"]},
                                {"code": 0, "indent": 2, "parameters": []},
                                {"code": 403, "indent": 1, "parameters": []},
                                {"code": 0, "indent": 2, "parameters": []},
                                {"code": 404, "indent": 1, "parameters": []},
                                {"code": 0, "indent": 1, "parameters": []},
                                {"code": 402, "indent": 0, "parameters": [1, "Leave"]},
                                {"code": 0, "indent": 1, "parameters": []},
                                {"code": 403, "indent": 0, "parameters": []},
                                {"code": 0, "indent": 1, "parameters": []},
                                {"code": 404, "indent": 0, "parameters": []},
                                {"code": 0, "indent": 0, "parameters": []},
                            ]
                        }
                    ],
                },
            ],
        },
    )

    parsed = extract_project(inspect_project(root))
    assert len(parsed.choice_groups) == 2
    choice_units = [u for u in parsed.units if u.bucket == "CHOICE"]
    assert [u.source_text for u in choice_units] == ["Enter", "Leave", "Left", "Right"]

    translations = {
        choice_units[0].unit_id: "Masuk",
        choice_units[1].unit_id: "Pergi",
        choice_units[2].unit_id: "Kiri",
        choice_units[3].unit_id: "Kanan",
    }
    inject_project(parsed, translations, translate_system=False)

    cmd_list = read_mv_json(data_dir / "Map001.json")["events"][1]["pages"][0]["list"]
    assert cmd_list[0]["parameters"][0] == ["Masuk", "Pergi"]
    assert cmd_list[1]["parameters"] == [0, "Masuk"]
    assert cmd_list[2]["parameters"][0] == ["Kiri", "Kanan"]
    assert cmd_list[3]["parameters"] == [1, "Kanan"]
    assert cmd_list[5]["parameters"] == [0, "Kiri"]
    assert cmd_list[7] == {"code": 403, "indent": 1, "parameters": []}
    assert cmd_list[9] == {"code": 404, "indent": 1, "parameters": []}
    assert cmd_list[11]["parameters"] == [1, "Pergi"]
    assert cmd_list[13] == {"code": 403, "indent": 0, "parameters": []}
    assert cmd_list[15] == {"code": 404, "indent": 0, "parameters": []}


def test_mpp_choice_ex_nested_parentheses_and_unknown_patterns(tmp_path: Path) -> None:
    expr = (
        'if($gameSwitches.value(2) && (fn("(x)") || $gameVariables.value(1) > 0))'
        "en($gameSwitches.value(3))"
    )
    prefix, visible, ok = parse_mpp_choice_prefix(f"{expr}Open Vault")
    assert ok is True
    assert prefix == expr
    assert visible == "Open Vault"

    _, _, unbalanced_ok = parse_mpp_choice_prefix("if($gameSwitches.value(2)Broken")
    assert unbalanced_ok is False

    root = _make_minimal_project(
        tmp_path,
        plugins=[{"name": "MPP_ChoiceEX", "status": True, "description": "", "parameters": {}}],
    )
    data_dir = root / "www" / "data"
    _write_json(
        data_dir / "Map001.json",
        {
            "displayName": "",
            "events": [
                None,
                {
                    "id": 1,
                    "name": "ChoiceDirectives",
                    "pages": [
                        {
                            "list": [
                                {
                                    "code": 102,
                                    "indent": 0,
                                    "parameters": [
                                        [
                                            f" {expr}Open Vault",
                                            "hide($gameSwitches.value(1))Hidden Opt",
                                            "if($gameSwitches.value(2)Unbalanced",
                                            "if($gameSwitches.value(2))hide($gameSwitches.value(1))Mix",
                                            "Item(s)",
                                            "Potion(s) x2",
                                        ],
                                        1,
                                        0,
                                        2,
                                        0,
                                    ],
                                },
                                {
                                    "code": 402,
                                    "indent": 0,
                                    "parameters": [0, f" {expr}Open Vault"],
                                },
                                {"code": 0, "indent": 1, "parameters": []},
                                {
                                    "code": 402,
                                    "indent": 0,
                                    "parameters": [1, "hide($gameSwitches.value(1))Hidden Opt"],
                                },
                                {"code": 0, "indent": 1, "parameters": []},
                                {
                                    "code": 402,
                                    "indent": 0,
                                    "parameters": [2, "if($gameSwitches.value(2)Unbalanced"],
                                },
                                {"code": 0, "indent": 1, "parameters": []},
                                {
                                    "code": 402,
                                    "indent": 0,
                                    "parameters": [
                                        3,
                                        "if($gameSwitches.value(2))hide($gameSwitches.value(1))Mix",
                                    ],
                                },
                                {"code": 0, "indent": 1, "parameters": []},
                                {"code": 402, "indent": 0, "parameters": [4, "Item(s)"]},
                                {"code": 0, "indent": 1, "parameters": []},
                                {"code": 402, "indent": 0, "parameters": [5, "Potion(s) x2"]},
                                {"code": 0, "indent": 1, "parameters": []},
                                {"code": 404, "indent": 0, "parameters": []},
                                {"code": 0, "indent": 0, "parameters": []},
                            ]
                        }
                    ],
                },
            ],
        },
    )

    parsed = extract_project(inspect_project(root))
    choice_units = [u for u in parsed.units if u.bucket == "CHOICE"]
    assert len(choice_units) == 6
    assert choice_units[0].unsupported is False
    assert choice_units[0].choice_prefix == f" {expr}"
    assert choice_units[0].source_text == "Open Vault"
    assert choice_units[1].unsupported is True
    assert choice_units[2].unsupported is True
    assert choice_units[3].unsupported is True
    assert choice_units[4].unsupported is False
    assert choice_units[4].source_text == "Item(s)"
    assert choice_units[5].unsupported is False
    assert choice_units[5].source_text == "Potion(s) x2"

    translations = {
        choice_units[0].unit_id: "Buka Brankas",
        choice_units[1].unit_id: "MUST_BE_SKIPPED",
        choice_units[2].unit_id: "MUST_BE_SKIPPED",
        choice_units[3].unit_id: "MUST_BE_SKIPPED",
        choice_units[4].unit_id: "Barang",
        choice_units[5].unit_id: "Ramuan x2",
    }
    inject_project(parsed, translations, translate_system=False)

    cmd_list = read_mv_json(data_dir / "Map001.json")["events"][1]["pages"][0]["list"]
    expected_first = f" {expr}Buka Brankas"
    assert cmd_list[0]["parameters"][0] == [
        expected_first,
        "hide($gameSwitches.value(1))Hidden Opt",
        "if($gameSwitches.value(2)Unbalanced",
        "if($gameSwitches.value(2))hide($gameSwitches.value(1))Mix",
        "Barang",
        "Ramuan x2",
    ]
    assert cmd_list[1]["parameters"] == [0, expected_first]
    assert cmd_list[3]["parameters"] == [1, "hide($gameSwitches.value(1))Hidden Opt"]
    assert cmd_list[5]["parameters"] == [2, "if($gameSwitches.value(2)Unbalanced"]
    assert cmd_list[7]["parameters"] == [
        3,
        "if($gameSwitches.value(2))hide($gameSwitches.value(1))Mix",
    ]
    assert cmd_list[9]["parameters"] == [4, "Barang"]
    assert cmd_list[11]["parameters"] == [5, "Ramuan x2"]


def test_mpp_choice_prefix_marked_unsupported_when_plugin_disabled(tmp_path: Path) -> None:
    root = _make_minimal_project(
        tmp_path,
        plugins=[{"name": "MPP_ChoiceEX", "status": False, "description": "", "parameters": {}}],
    )
    data_dir = root / "www" / "data"
    _write_json(
        data_dir / "Map001.json",
        {
            "displayName": "",
            "events": [
                None,
                {
                    "id": 1,
                    "name": "NoMPP",
                    "pages": [
                        {
                            "list": [
                                {
                                    "code": 102,
                                    "indent": 0,
                                    "parameters": [
                                        [" if($gameSwitches.value(1))Hidden"],
                                        1,
                                        0,
                                        2,
                                        0,
                                    ],
                                },
                                {
                                    "code": 402,
                                    "indent": 0,
                                    "parameters": [0, " if($gameSwitches.value(1))Hidden"],
                                },
                                {"code": 404, "indent": 0, "parameters": []},
                                {"code": 0, "indent": 0, "parameters": []},
                            ]
                        }
                    ],
                },
            ],
        },
    )
    parsed = extract_project(inspect_project(root))
    choice_units = [u for u in parsed.units if u.bucket == "CHOICE"]
    assert len(choice_units) == 1
    assert choice_units[0].unsupported is True
    assert choice_units[0].unsupported_reason == "choice_condition_without_mpp_choice_ex"


def test_scroll_105_405_preserves_spacers_and_short_poem_credit_lines(tmp_path: Path) -> None:
    root = _make_minimal_project(tmp_path)
    data_dir = root / "www" / "data"
    _write_json(
        data_dir / "Map001.json",
        {
            "displayName": "",
            "events": [
                None,
                {
                    "id": 1,
                    "name": "CreditsAndLore",
                    "pages": [
                        {
                            "list": [
                                {"code": 105, "indent": 0, "parameters": [2, False]},
                                {
                                    "code": 405,
                                    "indent": 0,
                                    "parameters": ["Long ago, the kingdom of Silverbrook"],
                                },
                                {"code": 405, "indent": 0, "parameters": ["stood in peace."]},
                                {"code": 405, "indent": 0, "parameters": [""]},
                                {"code": 405, "indent": 0, "parameters": ["Directed by"]},
                                {"code": 405, "indent": 0, "parameters": ["Aldric Studio"]},
                                {
                                    "code": 405,
                                    "indent": 0,
                                    "parameters": ["Beneath the silver moon,"],
                                },
                                {
                                    "code": 405,
                                    "indent": 0,
                                    "parameters": ["Toward the sleeping sea."],
                                },
                                {"code": 0, "indent": 0, "parameters": []},
                            ]
                        }
                    ],
                },
            ],
        },
    )

    parsed = extract_project(inspect_project(root))
    scroll_units = [u for u in parsed.units if u.bucket == "SCROLL"]
    assert [u.source_text for u in scroll_units] == [
        "Long ago, the kingdom of Silverbrook stood in peace.",
        "Directed by",
        "Aldric Studio",
        "Beneath the silver moon,",
        "Toward the sleeping sea.",
    ]

    translations = {
        scroll_units[0].unit_id: "Dahulu kala, kerajaan Silverbrook\nhidup dalam damai.",
        scroll_units[1].unit_id: "Disutradarai oleh",
        scroll_units[2].unit_id: "Aldric Studio",
        scroll_units[3].unit_id: "Di bawah rembulan perak,",
        scroll_units[4].unit_id: "Menuju lautan terlelap.",
    }
    inject_project(parsed, translations, translate_system=False)

    cmd_list = read_mv_json(data_dir / "Map001.json")["events"][1]["pages"][0]["list"]
    assert [c["parameters"][0] for c in cmd_list[1:-1]] == [
        "Dahulu kala, kerajaan Silverbrook",
        "hidup dalam damai.",
        "",
        "Disutradarai oleh",
        "Aldric Studio",
        "Di bawah rembulan perak,",
        "Menuju lautan terlelap.",
    ]


def test_logic_scanner_protects_script_note_and_plugin_literals(tmp_path: Path) -> None:
    root = _make_minimal_project(
        tmp_path,
        plugins=[
            {
                "name": "CustomQuestPlugin",
                "status": True,
                "description": "",
                "parameters": {
                    "SecretPhrase": "Open Sesame",
                    "WindowColor": "#ffffff",
                    "IconFile": "icon.png",
                },
            },
            {
                "name": "DisabledPlugin",
                "status": False,
                "description": "",
                "parameters": {"IgnoredPhrase": "Should Not Protect"},
            },
        ],
    )
    data_dir = root / "www" / "data"
    _write_json(
        data_dir / "Items.json",
        [None, {"id": 1, "name": "Key", "note": '<ScriptTag: "GoldenApple">'}],
    )
    _write_json(
        data_dir / "Map001.json",
        {
            "displayName": "Open Sesame",
            "events": [
                None,
                {
                    "id": 1,
                    "name": "Puzzle",
                    "note": "<Trigger: 'Moonlight'>",
                    "pages": [
                        {
                            "list": [
                                {
                                    "code": 111,
                                    "indent": 0,
                                    "parameters": [12, '$gameVariables.value(1) === "Starlight"'],
                                },
                                {"code": 355, "indent": 1, "parameters": ["var msg = 'Dawn' +"]},
                                {
                                    "code": 655,
                                    "indent": 1,
                                    "parameters": ["  'Break'; // 'CommentIgnored'"],
                                },
                                {"code": 655, "indent": 1, "parameters": ["check('Crimson Key');"]},
                                {"code": 0, "indent": 1, "parameters": []},
                                {"code": 412, "indent": 0, "parameters": []},
                                {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                                {"code": 401, "indent": 0, "parameters": ["Crimson Key"]},
                                {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                                {"code": 401, "indent": 0, "parameters": ["Should Not Protect"]},
                                {
                                    "code": 102,
                                    "indent": 0,
                                    "parameters": [["Starlight", "Run Away"], 1, 0, 2, 0],
                                },
                                {"code": 402, "indent": 0, "parameters": [0, "Starlight"]},
                                {"code": 0, "indent": 1, "parameters": []},
                                {"code": 402, "indent": 0, "parameters": [1, "Run Away"]},
                                {"code": 0, "indent": 1, "parameters": []},
                                {"code": 404, "indent": 0, "parameters": []},
                                {"code": 0, "indent": 0, "parameters": []},
                            ]
                        }
                    ],
                },
            ],
        },
    )

    profile = inspect_project(root)
    report = scan_project_logic(profile)
    assert {"Open Sesame", "GoldenApple", "Moonlight", "Starlight", "Crimson Key"}.issubset(
        report.protected_literals
    )
    assert "Should Not Protect" not in report.protected_literals
    assert "CommentIgnored" not in report.protected_literals
    assert report.untouched_english_like_total >= 4

    parsed = extract_project(profile, logic_scan=report)
    by_text = {u.source_text: u for u in parsed.units}
    assert by_text["Open Sesame"].protected_logic is True
    assert by_text["Crimson Key"].protected_logic is True
    assert by_text["Starlight"].protected_logic is True
    assert by_text["Should Not Protect"].protected_logic is False
    assert by_text["Run Away"].protected_logic is False

    translations = {u.unit_id: "OVERWRITTEN" for u in parsed.units}
    inject_project(parsed, translations, translate_system=False)

    map_after = read_mv_json(data_dir / "Map001.json")
    assert map_after["displayName"] == "Open Sesame"
    cmds = map_after["events"][1]["pages"][0]["list"]
    assert cmds[7]["parameters"][0] == "Crimson Key"
    assert cmds[9]["parameters"][0] == "OVERWRITTEN"
    assert cmds[10]["parameters"][0] == ["Starlight", "OVERWRITTEN"]


def test_system_json_zero_token_exact_match_and_custom_preservation(tmp_path: Path) -> None:
    root = _make_minimal_project(
        tmp_path,
        system_overrides={
            "terms": {
                "basic": ["Level", "Lv", "HP", "HP", "MP", "MP", "TP", "TP", "EXP", "EXP"],
                "commands": [
                    "Fight",
                    "Custom Run",
                    None,
                    "Equip",
                    "Cancel",
                ],
                "params": ["Max HP"],
                "messages": {
                    "alwaysDash": "Always Dash",
                    "obtainGold": "%1\\G found!",
                    "actorDamage": "%1 took %2 damage!",
                    "victory": "%1 crushed every foe!",
                },
            }
        },
    )
    sys_path = root / "www" / "data" / "System.json"
    before = read_mv_json(sys_path)

    report = translate_system_json(sys_path)
    after = read_mv_json(sys_path)

    assert report.messages_translated == 3
    assert report.messages_skipped_custom == 1
    assert report.commands_translated == 3
    assert report.commands_skipped_custom == 1
    assert report.commands_null_preserved == 1

    assert after["locale"] == before["locale"]
    assert after["switches"] == before["switches"]
    assert after["variables"] == before["variables"]
    assert after["terms"]["basic"] == before["terms"]["basic"]
    assert after["terms"]["params"] == before["terms"]["params"]

    assert after["terms"]["commands"][1] == "Custom Run"
    assert after["terms"]["commands"][2] is None
    assert after["terms"]["commands"][0] != "Fight"
    assert after["terms"]["commands"][3] != "Equip"
    assert after["terms"]["commands"][4] != "Cancel"

    assert after["terms"]["messages"]["victory"] == "%1 crushed every foe!"
    assert "%1" in after["terms"]["messages"]["obtainGold"]
    assert "\\G" in after["terms"]["messages"]["obtainGold"]
    assert "%1" in after["terms"]["messages"]["actorDamage"]
    assert "%2" in after["terms"]["messages"]["actorDamage"]


def test_full_inject_roundtrip_on_fixture_copy_leaves_mapinfos_and_troop_name_untouched(
    tmp_path: Path,
) -> None:
    game_copy = tmp_path / "sample_mv_game"
    shutil.copytree(FIXTURE_ROOT, game_copy)
    data_dir = game_copy / "www" / "data"

    map_infos_before = (data_dir / "MapInfos.json").read_bytes()
    actors_before = (data_dir / "Actors.json").read_bytes()
    troops_before = read_mv_json(data_dir / "Troops.json")

    profile = inspect_project(game_copy)
    parsed = extract_project(profile)
    identity_translations = {
        u.unit_id: u.source_text
        for u in parsed.units
        if not u.protected_logic and not u.unsupported
    }
    sys_report = inject_project(parsed, identity_translations, translate_system=True)
    assert sys_report is not None
    assert sys_report.messages_translated == 10

    assert (data_dir / "MapInfos.json").read_bytes() == map_infos_before
    assert (data_dir / "Actors.json").read_bytes() == actors_before
    troops_after = read_mv_json(data_dir / "Troops.json")
    assert troops_after[1]["name"] == troops_before[1]["name"]

    for json_file in sorted(data_dir.glob("*.json")):
        raw = json_file.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf")
        assert b"\n" not in raw

    map_before = read_mv_json(FIXTURE_ROOT / "www" / "data" / "Map001.json")
    map_after = read_mv_json(data_dir / "Map001.json")
    assert map_after["displayName"] == map_before["displayName"]
    # Troops.json has no line-count-changing edits, so strict AST/types stay identical.
    assert_strict_json_equal(troops_before, troops_after)


def test_logic_scanner_111_actor_name_apostrophes_common_troops_tilesets_and_json_params(
    tmp_path: Path,
) -> None:
    struct_param = json.dumps([{"label": "GuildHall"}, {"title": "You can't pass"}])
    root = _make_minimal_project(
        tmp_path,
        plugins=[
            {
                "name": "StructPlugin",
                "status": True,
                "description": "",
                "parameters": {
                    "Prose": "You can't go; it's locked.",
                    "MenuItems": struct_param,
                },
            }
        ],
    )
    data_dir = root / "www" / "data"
    _write_json(
        data_dir / "Tilesets.json",
        [None, {"id": 1, "name": "Overworld", "note": '<Terrain: "LavaTile">'}],
    )
    _write_json(
        data_dir / "CommonEvents.json",
        [
            None,
            {
                "id": 1,
                "name": "CE",
                "list": [
                    {"code": 111, "indent": 0, "parameters": [4, 1, 1, "HeroCheck"]},
                    {"code": 111, "indent": 0, "parameters": [4, 1, 5, 42]},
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
                "name": "Boss",
                "pages": [
                    {
                        "list": [
                            {"code": 355, "indent": 0, "parameters": ["triggerPhase('PhaseTwo');"]},
                            {"code": 0, "indent": 0, "parameters": []},
                        ]
                    }
                ],
            },
        ],
    )
    _write_json(
        data_dir / "Map001.json",
        {
            "displayName": "GuildHall",
            "note": '<MapHelp: Player\'s guide>\n<Eval: check("MapSecret")>',
            "events": [
                None,
                {
                    "id": 1,
                    "name": "Ev",
                    "pages": [
                        {
                            "list": [
                                {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                                {"code": 401, "indent": 0, "parameters": ["HeroCheck"]},
                                {"code": 401, "indent": 0, "parameters": [""]},
                                {"code": 401, "indent": 0, "parameters": ["LavaTile"]},
                                {"code": 0, "indent": 0, "parameters": []},
                            ]
                        }
                    ],
                },
            ],
        },
    )

    profile = inspect_project(root)
    report = scan_project_logic(profile)
    assert {
        "HeroCheck",
        "LavaTile",
        "PhaseTwo",
        "MapSecret",
        "GuildHall",
        "You can't go; it's locked.",
        "You can't pass",
    }.issubset(report.protected_literals)
    assert "t go; it" not in report.protected_literals
    assert "42" not in report.protected_literals

    parsed = extract_project(profile, logic_scan=report)
    by_text = {u.source_text: u for u in parsed.units}
    assert by_text["HeroCheck"].protected_logic is True
    assert by_text["LavaTile"].protected_logic is True
    assert by_text["GuildHall"].protected_logic is True


def test_multiline_slice_expansion_shrinking_partial_protection_and_output_dir(
    tmp_path: Path,
) -> None:
    root = _make_minimal_project(tmp_path)
    data_dir = root / "www" / "data"
    out_dir = tmp_path / "patched_out"
    _write_json(
        data_dir / "Map001.json",
        {
            "displayName": "Town",
            "events": [
                None,
                {
                    "id": 1,
                    "name": "MultiBlock",
                    "pages": [
                        {
                            "list": [
                                {"code": 111, "indent": 0, "parameters": [4, 1, 1, "ProtectedP1"]},
                                {"code": 412, "indent": 0, "parameters": []},
                                {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                                {"code": 401, "indent": 0, "parameters": ["ProtectedP1"]},
                                {"code": 401, "indent": 0, "parameters": [""]},
                                {"code": 401, "indent": 0, "parameters": ["TranslateP2"]},
                                {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                                {"code": 401, "indent": 0, "parameters": ["   "]},
                                {"code": 105, "indent": 0, "parameters": [2, False]},
                                {
                                    "code": 405,
                                    "indent": 0,
                                    "parameters": ["This long opening line wraps across"],
                                },
                                {
                                    "code": 405,
                                    "indent": 0,
                                    "parameters": ["multiple lines in the original scroll"],
                                },
                                {
                                    "code": 405,
                                    "indent": 0,
                                    "parameters": ["before reaching the period at end."],
                                },
                                {"code": 0, "indent": 0, "parameters": []},
                            ]
                        }
                    ],
                },
            ],
        },
    )

    parsed = extract_project(inspect_project(root))
    assert [u.source_text for u in parsed.units if u.file_name != "Actors.json"] == [
        "Town",
        "ProtectedP1",
        "TranslateP2",
        (
            "This long opening line wraps across "
            "multiple lines in the original scroll "
            "before reaching the period at end."
        ),
    ]
    assert parsed.units[1].protected_logic is True
    assert parsed.units[2].protected_logic is False

    translations = {
        parsed.units[0].unit_id: "Kota",
        parsed.units[1].unit_id: "SHOULD_NOT_APPLY",
        parsed.units[2].unit_id: "Baris A\nBaris B\nBaris C",
        parsed.units[3].unit_id: "Satu baris ringkas.",
    }
    inject_project(parsed, translations, output_data_dir=out_dir, translate_system=True)

    # Source Map001.json must remain untouched when output_data_dir is provided.
    src_cmds = read_mv_json(data_dir / "Map001.json")["events"][1]["pages"][0]["list"]
    assert len(src_cmds) == 13

    out_map = read_mv_json(out_dir / "Map001.json")
    assert out_map["displayName"] == "Kota"
    out_cmds = out_map["events"][1]["pages"][0]["list"]
    assert [c["code"] for c in out_cmds] == [
        111,
        412,
        101,
        401,
        401,
        401,
        401,
        401,
        101,
        401,
        105,
        405,
        0,
    ]
    assert [c["parameters"][0] for c in out_cmds[3:8]] == [
        "ProtectedP1",
        "",
        "Baris A",
        "Baris B",
        "Baris C",
    ]
    assert out_cmds[11]["parameters"] == ["Satu baris ringkas."]
    assert (out_dir / "System.json").is_file()


def test_mpp_choice_trailing_glued_and_chained_affixes_roundtrip(tmp_path: Path) -> None:
    assert parse_mpp_choice_affixes("Staffif(s[483])") == ("", "Staff", "if(s[483])", True)
    assert parse_mpp_choice_affixes("Enter en(s[1])") == ("", "Enter", " en(s[1])", True)
    assert parse_mpp_choice_affixes("Enter if(s[1]) en(v[2]>=3)") == (
        "",
        "Enter",
        " if(s[1]) en(v[2]>=3)",
        True,
    )
    assert parse_mpp_choice_affixes("if(s[1])Open Vault en(s[2])") == (
        "if(s[1])",
        "Open Vault",
        " en(s[2])",
        True,
    )
    assert parse_mpp_choice_affixes("Staffif(s[483]") == ("", "Staffif(s[483]", "", False)
    assert parse_mpp_choice_affixes("open(s)") == ("", "open(s)", "", True)
    assert parse_mpp_choice_affixes("green(s)") == ("", "green(s)", "", True)
    assert parse_mpp_choice_affixes("motif(s)") == ("", "motif(s)", "", True)

    # Backward-compatible parse_mpp_choice_prefix wrapper preserves leading-only behavior.
    assert parse_mpp_choice_prefix("if(s[1])Enter en(s[2])") == (
        "if(s[1])",
        "Enter en(s[2])",
        True,
    )

    root = _make_minimal_project(
        tmp_path,
        plugins=[{"name": "MPP_ChoiceEX", "status": True, "description": "", "parameters": {}}],
    )
    data_dir = root / "www" / "data"
    raw_choices = [
        "Staffif(s[483])",
        "Enter en(s[1])",
        "if(s[1])Check Vault if(s[2])en(v[3]>0)",
        "Staffif(s[483]",
    ]
    _write_json(
        data_dir / "Map001.json",
        {
            "displayName": "",
            "events": [
                None,
                {
                    "id": 1,
                    "name": "TrailingChoiceDirectives",
                    "pages": [
                        {
                            "list": [
                                {"code": 102, "indent": 0, "parameters": [raw_choices, 1, 0, 2, 0]},
                                {"code": 402, "indent": 0, "parameters": [0, raw_choices[0]]},
                                {"code": 0, "indent": 1, "parameters": []},
                                {"code": 402, "indent": 0, "parameters": [1, raw_choices[1]]},
                                {"code": 0, "indent": 1, "parameters": []},
                                {"code": 402, "indent": 0, "parameters": [2, raw_choices[2]]},
                                {"code": 0, "indent": 1, "parameters": []},
                                {"code": 402, "indent": 0, "parameters": [3, raw_choices[3]]},
                                {"code": 0, "indent": 1, "parameters": []},
                                {"code": 404, "indent": 0, "parameters": []},
                                {"code": 0, "indent": 0, "parameters": []},
                            ]
                        }
                    ],
                },
            ],
        },
    )

    parsed = extract_project(inspect_project(root))
    choice_units = [u for u in parsed.units if u.bucket == "CHOICE"]
    assert [
        (u.choice_prefix, u.source_text, u.choice_suffix, u.unsupported, u.unsupported_reason)
        for u in choice_units
    ] == [
        ("", "Staff", "if(s[483])", False, None),
        ("", "Enter", " en(s[1])", False, None),
        ("if(s[1])", "Check Vault", " if(s[2])en(v[3]>0)", False, None),
        ("", "Staffif(s[483]", "", True, "unbalanced_mpp_choice_condition"),
    ]
    assert [it.suffix for it in parsed.choice_groups[0].items] == [
        "if(s[483])",
        " en(s[1])",
        " if(s[2])en(v[3]>0)",
        "",
    ]

    translations = {
        choice_units[0].unit_id: "Tongkat",
        choice_units[1].unit_id: "Masuk",
        choice_units[2].unit_id: "Periksa Brankas",
        choice_units[3].unit_id: "MUST_SKIP",
    }
    inject_project(parsed, translations, translate_system=False)

    cmds = read_mv_json(data_dir / "Map001.json")["events"][1]["pages"][0]["list"]
    expected = [
        "Tongkatif(s[483])",
        "Masuk en(s[1])",
        "if(s[1])Periksa Brankas if(s[2])en(v[3]>0)",
        "Staffif(s[483]",
    ]
    assert cmds[0]["parameters"][0] == expected
    assert cmds[1]["parameters"] == [0, expected[0]]
    assert cmds[3]["parameters"] == [1, expected[1]]
    assert cmds[5]["parameters"] == [2, expected[2]]
    assert cmds[7]["parameters"] == [3, expected[3]]


def test_mpp_trailing_choice_marked_unsupported_when_plugin_disabled(tmp_path: Path) -> None:
    root = _make_minimal_project(tmp_path, plugins=[])
    data_dir = root / "www" / "data"
    _write_json(
        data_dir / "Map001.json",
        {
            "displayName": "",
            "events": [
                None,
                {
                    "id": 1,
                    "name": "NoMPPTrailing",
                    "pages": [
                        {
                            "list": [
                                {
                                    "code": 102,
                                    "indent": 0,
                                    "parameters": [["Staffif(s[483])", "Enter en(s[1])"], 1],
                                },
                                {"code": 402, "indent": 0, "parameters": [0, "Staffif(s[483])"]},
                                {"code": 402, "indent": 0, "parameters": [1, "Enter en(s[1])"]},
                                {"code": 404, "indent": 0, "parameters": []},
                                {"code": 0, "indent": 0, "parameters": []},
                            ]
                        }
                    ],
                },
            ],
        },
    )

    parsed = extract_project(inspect_project(root))
    choice_units = [u for u in parsed.units if u.bucket == "CHOICE"]
    assert all(u.unsupported is True for u in choice_units)
    assert all(
        u.unsupported_reason == "choice_condition_without_mpp_choice_ex" for u in choice_units
    )


def test_resolve_speaker_inline_mv_speaker_fallback(tmp_path: Path) -> None:
    root = _make_minimal_project(tmp_path)
    data_dir = root / "www" / "data"
    _write_json(
        data_dir / "Map001.json",
        {
            "displayName": "",
            "events": [
                None,
                {
                    "id": 1,
                    "name": "InlineSpeakers",
                    "pages": [
                        {
                            "list": [
                                {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                                {"code": 401, "indent": 0, "parameters": ["Elder Rowan: Welcome."]},
                                {"code": 101, "indent": 0, "parameters": ["People1", 2, 0, 2]},
                                {
                                    "code": 401,
                                    "indent": 0,
                                    "parameters": [r"\c[1]Guard:\c[0] Halt!"],
                                },
                                {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                                {"code": 401, "indent": 0, "parameters": [r"\n[1]: Ready!"]},
                                {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                                {"code": 401, "indent": 0, "parameters": ["Note: Press Z."]},
                                {"code": 0, "indent": 0, "parameters": []},
                            ]
                        }
                    ],
                },
            ],
        },
    )

    parsed = extract_project(inspect_project(root))
    dlg_units = [u for u in parsed.units if u.bucket == "DIALOGUE"]
    assert [u.speaker for u in dlg_units] == ["Elder Rowan", "Guard", "Aldric", "NARRATOR"]


def test_extract_and_inject_skills_and_states_battle_log_roundtrip(tmp_path: Path) -> None:
    root = _make_minimal_project(tmp_path)
    data_dir = root / "www" / "data"
    _write_json(
        data_dir / "Skills.json",
        [
            None,
            {
                "id": 1,
                "name": "Slash",
                "description": "Deals physical damage.",
                "message1": " attacks!",
                "message2": "",
                "note": "<SkillNote>",
            },
            {
                "id": 2,
                "name": "Ignis",
                "description": "Casts fire.",
                "message1": " casts %1!",
                "message2": "   ",
                "note": "<NoTouch>",
            },
        ],
    )
    _write_json(
        data_dir / "States.json",
        [
            None,
            {
                "id": 1,
                "name": "Poison",
                "message1": "%1 is poisoned!",
                "message2": " is still poisoned!",
                "message3": "",
                "message4": " recovers from poison!",
                "note": "<StateNote>",
            },
        ],
    )

    parsed = extract_project(inspect_project(root))
    db_units = [
        u
        for u in parsed.units
        if u.file_name in ("Skills.json", "States.json") and u.bucket == "BATTLE_LOG"
    ]
    assert [(u.unit_id, u.bucket, u.speaker, u.location, u.source_text) for u in db_units] == [
        ("Skills:1:message1", "BATTLE_LOG", "NARRATOR", "Skills[1].message1", " attacks!"),
        ("Skills:2:message1", "BATTLE_LOG", "NARRATOR", "Skills[2].message1", " casts %1!"),
        ("States:1:message1", "BATTLE_LOG", "NARRATOR", "States[1].message1", "%1 is poisoned!"),
        (
            "States:1:message2",
            "BATTLE_LOG",
            "NARRATOR",
            "States[1].message2",
            " is still poisoned!",
        ),
        (
            "States:1:message4",
            "BATTLE_LOG",
            "NARRATOR",
            "States[1].message4",
            " recovers from poison!",
        ),
    ]
    assert len(parsed.database_messages) == 5

    translations = {
        "Skills:1:message1": " menyerang!",
        "Skills:2:message1": " merapal %1!",
        "States:1:message1": "%1 keracunan!",
        "States:1:message2": " masih keracunan!",
        "States:1:message4": " sembuh dari racun!",
    }
    inject_project(parsed, translations, translate_system=False)

    skills_after = read_mv_json(data_dir / "Skills.json")
    assert skills_after[0] is None
    assert skills_after[1]["message1"] == " menyerang!"
    assert skills_after[1]["name"] == "Slash"
    assert skills_after[1]["description"] == "Deals physical damage."
    assert skills_after[1]["note"] == "<SkillNote>"
    assert skills_after[2]["message1"] == " merapal %1!"
    assert skills_after[2]["message2"] == "   "
    assert skills_after[2]["note"] == "<NoTouch>"

    states_after = read_mv_json(data_dir / "States.json")
    assert states_after[0] is None
    assert states_after[1]["name"] == "Poison"
    assert states_after[1]["note"] == "<StateNote>"
    assert states_after[1]["message1"] == "%1 keracunan!"
    assert states_after[1]["message2"] == " masih keracunan!"
    assert states_after[1]["message3"] == ""
    assert states_after[1]["message4"] == " sembuh dari racun!"


def test_resolve_speaker_extracts_bracket_speaker_before_face_fallback(tmp_path: Path) -> None:
    """Resolve [ NAME ] speaker before face: fallback while skipping [ ??? ] and [ SYSTEM ]."""
    root = _make_minimal_project(tmp_path)
    data_dir = root / "www" / "data"
    _write_json(
        data_dir / "Map001.json",
        {
            "displayName": "Hall",
            "events": [
                None,
                {
                    "id": 1,
                    "name": "BracketSpeakerEvent",
                    "pages": [
                        {
                            "list": [
                                {"code": 101, "indent": 0, "parameters": ["Actor2", 4, 0, 2]},
                                {
                                    "code": 401,
                                    "indent": 0,
                                    "parameters": ["[ MARCUS ] Hello there."],
                                },
                                {"code": 101, "indent": 0, "parameters": ["Actor2", 4, 0, 2]},
                                {"code": 401, "indent": 0, "parameters": ["[ ??? ] Who is there?"]},
                                {"code": 101, "indent": 0, "parameters": ["Actor2", 4, 0, 2]},
                                {"code": 401, "indent": 0, "parameters": ["[ SYSTEM ] Saving..."]},
                                {"code": 0, "indent": 0, "parameters": []},
                            ]
                        }
                    ],
                },
            ],
        },
    )

    parsed = extract_project(inspect_project(root))
    dialogue_units = [u for u in parsed.units if u.bucket == "DIALOGUE"]
    assert [(u.speaker, u.source_text) for u in dialogue_units] == [
        ("MARCUS", "[ MARCUS ] Hello there."),
        ("face:Actor2_4", "[ ??? ] Who is there?"),
        ("face:Actor2_4", "[ SYSTEM ] Saving..."),
    ]


def test_dialogue_preserves_standalone_namebox_whitespace_spacer_and_structured_lines(
    tmp_path: Path,
) -> None:
    root = _make_minimal_project(tmp_path)
    data_dir = root / "www" / "data"
    _write_json(
        data_dir / "Map001.json",
        {
            "displayName": "Test",
            "events": [
                None,
                {
                    "id": 1,
                    "name": "LayoutEdgeCases",
                    "pages": [
                        {
                            "list": [
                                {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                                {"code": 401, "indent": 0, "parameters": ["\\n<[ ??? ]> "]},
                                {
                                    "code": 401,
                                    "indent": 0,
                                    "parameters": ["What's the room number?"],
                                },
                                {"code": 401, "indent": 0, "parameters": ["   "]},
                                {"code": 401, "indent": 0, "parameters": ["Wait here."]},
                                {"code": 101, "indent": 0, "parameters": ["", 1, 0, 2]},
                                {"code": 401, "indent": 0, "parameters": ["\\n<[ SYSTEM ]> "]},
                                {
                                    "code": 401,
                                    "indent": 0,
                                    "parameters": ["\\C[6]- Use arrow keys -"],
                                },
                                {
                                    "code": 401,
                                    "indent": 0,
                                    "parameters": ["- [Z] for actions -"],
                                },
                                {"code": 101, "indent": 0, "parameters": ["", 0, 2, 2]},
                                {"code": 401, "indent": 0, "parameters": ["<CENTER>Book 8:32"]},
                                {
                                    "code": 401,
                                    "indent": 0,
                                    "parameters": ["The truth sets you free."],
                                },
                                {"code": 101, "indent": 0, "parameters": ["", 0, 2, 2]},
                                {
                                    "code": 401,
                                    "indent": 0,
                                    "parameters": ["28 SEPTEMBER, 15:00"],
                                },
                                {"code": 401, "indent": 0, "parameters": ["APARTMENT"]},
                                {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                                {"code": 401, "indent": 0, "parameters": ["- Wait a second,"]},
                                {
                                    "code": 401,
                                    "indent": 0,
                                    "parameters": ["I need to tell you something."],
                                },
                                {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                                {"code": 401, "indent": 0, "parameters": ["WAIT!"]},
                                {"code": 401, "indent": 0, "parameters": ["Come back here!"]},
                                {"code": 0, "indent": 0, "parameters": []},
                            ]
                        }
                    ],
                },
            ],
        },
    )

    parsed = extract_project(inspect_project(root))
    blocks = parsed.dialogue_blocks
    assert len(blocks) == 6

    b0 = blocks[0]
    assert b0.segments[0].is_spacer is True
    assert b0.segments[0].original_lines == ("\\n<[ ??? ]> ",)
    assert b0.segments[1].is_spacer is False
    assert b0.segments[1].text == "What's the room number?"
    assert b0.segments[2].is_spacer is True
    assert b0.segments[2].original_lines == ("   ",)
    assert b0.segments[3].text == "Wait here."
    u_map = {u.unit_id: u for u in parsed.units}
    assert u_map[b0.segments[1].unit_id].speaker == "[ ??? ]"

    assert [s.text for s in blocks[1].segments if not s.is_spacer] == [
        "\\C[6]- Use arrow keys -",
        "- [Z] for actions -",
    ]
    assert [s.text for s in blocks[2].segments if not s.is_spacer] == [
        "<CENTER>Book 8:32",
        "The truth sets you free.",
    ]
    assert [s.text for s in blocks[3].segments if not s.is_spacer] == [
        "28 SEPTEMBER, 15:00",
        "APARTMENT",
    ]
    assert [s.text for s in blocks[4].segments if not s.is_spacer] == [
        "- Wait a second, I need to tell you something."
    ]
    assert [s.text for s in blocks[5].segments if not s.is_spacer] == ["WAIT! Come back here!"]


def test_inject_preserves_standalone_namebox_and_spacer_verbatim(tmp_path: Path) -> None:
    root = _make_minimal_project(tmp_path)
    data_dir = root / "www" / "data"
    _write_json(
        data_dir / "Map001.json",
        {
            "displayName": "Test",
            "events": [
                None,
                {
                    "id": 1,
                    "name": "VerbatimNamebox",
                    "pages": [
                        {
                            "list": [
                                {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                                {"code": 401, "indent": 0, "parameters": ["\\n<[ ??? ]> "]},
                                {
                                    "code": 401,
                                    "indent": 0,
                                    "parameters": ["What's the room number?"],
                                },
                                {"code": 401, "indent": 0, "parameters": ["   "]},
                                {"code": 0, "indent": 0, "parameters": []},
                            ]
                        }
                    ],
                },
            ],
        },
    )

    parsed = extract_project(inspect_project(root))
    uid = next(u.unit_id for u in parsed.units if u.bucket == "DIALOGUE")
    out_dir = tmp_path / "out"
    inject_project(parsed, {uid: "Berapa nomor kamarnya?"}, output_data_dir=out_dir)

    cmds = read_mv_json(out_dir / "Map001.json")["events"][1]["pages"][0]["list"]
    lines_401 = [c["parameters"][0] for c in cmds if c["code"] == 401]
    assert lines_401 == ["\\n<[ ??? ]> ", "Berapa nomor kamarnya?", "   "]


def test_dialogue_hard_boundaries_and_357_356_layout_state_tracking(tmp_path: Path) -> None:
    """Split 401 groups across block/alignment/<br> boundaries and track 357/356 state."""
    root = _make_minimal_project(tmp_path)
    data_dir = root / "www" / "data"
    _write_json(
        data_dir / "Map001.json",
        {
            "displayName": "Test",
            "events": [
                None,
                {
                    "id": 1,
                    "name": "BoundaryAndLayoutState",
                    "pages": [
                        {
                            "list": [
                                {
                                    "code": 357,
                                    "indent": 0,
                                    "parameters": [
                                        "VisuMZ_1_MessageCore",
                                        "MessageWindowProperties",
                                        "Message: Properties",
                                        {
                                            "Rows:num": "10",
                                            "Width:num": "752",
                                            "WordWrap:str": "No Change",
                                        },
                                    ],
                                },
                                {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                                {
                                    "code": 401,
                                    "indent": 0,
                                    "parameters": [
                                        (
                                            "<Position: 64, 64, 800, 344>"
                                            "<Center><hl>Notice Title<rhl></Center>"
                                        )
                                    ],
                                },
                                {
                                    "code": 401,
                                    "indent": 0,
                                    "parameters": ["First line of notice from "],
                                },
                                {
                                    "code": 401,
                                    "indent": 0,
                                    "parameters": ["<hl>example.org<rhl> ends here.<br>"],
                                },
                                {
                                    "code": 401,
                                    "indent": 0,
                                    "parameters": ["Please confirm this notice."],
                                },
                                {
                                    "code": 357,
                                    "indent": 0,
                                    "parameters": [
                                        "VisuMZ_1_MessageCore",
                                        "MessageWindowProperties",
                                        "Message: Properties",
                                        {
                                            "Rows:num": "3",
                                            "Width:num": "640",
                                            "WordWrap:str": "true",
                                        },
                                    ],
                                },
                                {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                                {"code": 401, "indent": 0, "parameters": ["Second block text."]},
                                {"code": 356, "indent": 0, "parameters": ["MessageRows 6"]},
                                {"code": 356, "indent": 0, "parameters": ["MessageWidth 700"]},
                                {"code": 356, "indent": 0, "parameters": ["DisableWordWrap"]},
                                {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                                {"code": 401, "indent": 0, "parameters": [r"\TA[1]Aligned line"]},
                                {"code": 401, "indent": 0, "parameters": ["Normal prose line."]},
                                {"code": 356, "indent": 0, "parameters": ["ResetMessageRows"]},
                                {"code": 356, "indent": 0, "parameters": ["ResetMessageWidth"]},
                                {"code": 356, "indent": 0, "parameters": ["EnableWordWrap"]},
                                {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                                {"code": 401, "indent": 0, "parameters": ["Final block text."]},
                                {"code": 0, "indent": 0, "parameters": []},
                            ]
                        }
                    ],
                },
            ],
        },
    )

    parsed = extract_project(inspect_project(root))
    blocks = parsed.dialogue_blocks
    assert len(blocks) == 4

    b0, b1, b2, b3 = blocks
    assert [s.text for s in b0.segments if not s.is_spacer] == [
        "<Position: 64, 64, 800, 344><Center><hl>Notice Title<rhl></Center>",
        "First line of notice from <hl>example.org<rhl> ends here.<br>",
        "Please confirm this notice.",
    ]
    assert b0.layout_rows == 10
    assert b0.layout_width == 752
    assert b0.layout_word_wrap is None

    assert b1.layout_rows == 3
    assert b1.layout_width == 640
    assert b1.layout_word_wrap is True

    assert [s.text for s in b2.segments if not s.is_spacer] == [
        r"\TA[1]Aligned line",
        "Normal prose line.",
    ]
    assert b2.layout_rows == 6
    assert b2.layout_width == 700
    assert b2.layout_word_wrap is False

    assert b3.layout_rows is None
    assert b3.layout_width is None
    assert b3.layout_word_wrap is True


def test_mz_custom_tag_only_speaker_skipped_and_common_ui_plugin_labels_not_protected(
    tmp_path: Path,
) -> None:
    """MZ speaker containing only a custom tag is skipped, and UI plugin labels stay unblocked."""
    root = tmp_path / "mz_speaker_and_ui_choice"
    data_dir = root / "data"
    js_dir = root / "js"
    js_dir.mkdir(parents=True)
    _write_json(
        data_dir / "System.json",
        {
            "gameTitle": "MZ Synth",
            "locale": "en_US",
            "currencyUnit": "G",
            "advanced": {"screenWidth": 816, "uiAreaWidth": 816, "fontSize": 26},
            "terms": {"commands": ["Fight"], "messages": {}},
        },
    )
    for tbl in ("Actors", "Items", "Skills", "Weapons", "Armors", "Enemies", "Classes", "States"):
        _write_json(data_dir / f"{tbl}.json", [None])
    _write_json(data_dir / "MapInfos.json", [None])
    (js_dir / "plugins.js").write_text(
        "var $plugins = "
        + json.dumps(
            [
                {
                    "name": "VisuMZ_1_MessageCore",
                    "status": True,
                    "parameters": {
                        "TextMacros:arraystruct": json.dumps(
                            [json.dumps({"Match:str": "rhl", "TextStr:str": r"\c[0]"})]
                        )
                    },
                },
                {
                    "name": "VisuMZ_1_OptionsCore",
                    "status": True,
                    "parameters": {
                        "Rebind:struct": json.dumps({"ok:str": "Confirm", "cancel:str": "Cancel"}),
                        "StatusWindow:struct": json.dumps({"Consumable:str": "Yes"}),
                    },
                },
            ]
        )
        + ";",
        encoding="utf-8",
    )
    _write_json(
        data_dir / "Map001.json",
        {
            "displayName": "Square",
            "events": [
                None,
                {
                    "id": 1,
                    "name": "TownNPC",
                    "pages": [
                        {
                            "list": [
                                {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2, "<rhl>"]},
                                {"code": 401, "indent": 0, "parameters": ["Hello traveler!"]},
                                {
                                    "code": 102,
                                    "indent": 0,
                                    "parameters": [["Confirm", "Yes", "Exit"], -1, 0, 1, 0],
                                },
                                {"code": 404, "indent": 0, "parameters": []},
                                {"code": 0, "indent": 0, "parameters": []},
                            ]
                        }
                    ],
                },
            ],
        },
    )

    profile = inspect_project(root)
    assert "rhl" in profile.plugins.custom_text_macros
    scan = scan_project_logic(profile)
    assert "Confirm" not in scan.protected_literals
    assert "Yes" not in scan.protected_literals

    parsed = extract_project(profile, logic_scan=scan)
    assert not any(u.unit_id.endswith(":speaker") for u in parsed.units)
    choice_units = {u.source_text: u for u in parsed.units if u.bucket == "CHOICE"}
    assert choice_units["Confirm"].protected_logic is False
    assert choice_units["Yes"].protected_logic is False


def test_position_inheritance_stops_on_next_page_357_choice_and_row_budget(
    tmp_path: Path,
) -> None:
    """Stop inheriting <Position:...> width on <Next Page>, 357, 102, or reaching layout_rows."""
    root = tmp_path / "mz_pos_stop"
    data_dir = root / "data"
    js_dir = root / "js"
    js_dir.mkdir(parents=True)
    _write_json(
        data_dir / "System.json",
        {"gameTitle": "Stop Test", "locale": "en_US", "currencyUnit": "G"},
    )
    for tbl in ("Actors", "Items", "Skills", "Weapons", "Armors", "Enemies", "Classes", "States"):
        _write_json(data_dir / f"{tbl}.json", [None])
    _write_json(data_dir / "MapInfos.json", [None])
    (js_dir / "plugins.js").write_text(
        "var $plugins = "
        + json.dumps([{"name": "VisuMZ_1_MessageCore", "status": True, "parameters": {}}])
        + ";",
        encoding="utf-8",
    )
    _write_json(
        data_dir / "Map001.json",
        {
            "displayName": "Test",
            "events": [
                None,
                {
                    "id": 1,
                    "name": "Boundaries",
                    "pages": [
                        {
                            "list": [
                                {
                                    "code": 357,
                                    "indent": 0,
                                    "parameters": [
                                        "VisuMZ_1_MessageCore",
                                        "MessageWindowProperties",
                                        "Message: Properties",
                                        {
                                            "Rows:num": "6",
                                            "Width:num": "700",
                                            "WordWrap:str": "true",
                                        },
                                    ],
                                },
                                {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2, ""]},
                                {
                                    "code": 401,
                                    "indent": 0,
                                    "parameters": ["<Position: 10, 10, 820, 300>First<Next Page>"],
                                },
                                {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2, ""]},
                                {"code": 401, "indent": 0, "parameters": ["After Next Page."]},
                                {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2, ""]},
                                {
                                    "code": 401,
                                    "indent": 0,
                                    "parameters": ["<Position: 10, 10, 820, 300>Line A"],
                                },
                                {"code": 401, "indent": 0, "parameters": ["Line B"]},
                                {"code": 401, "indent": 0, "parameters": ["Line C"]},
                                {"code": 401, "indent": 0, "parameters": ["Line D"]},
                                {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2, ""]},
                                {"code": 401, "indent": 0, "parameters": ["Line E"]},
                                {"code": 401, "indent": 0, "parameters": ["Line F"]},
                                {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2, ""]},
                                {"code": 401, "indent": 0, "parameters": ["Overflow box line."]},
                                {"code": 0, "indent": 0, "parameters": []},
                            ]
                        }
                    ],
                },
            ],
        },
    )

    parsed = extract_project(inspect_project(root))
    _b0, b1, b2, b3, b4 = parsed.dialogue_blocks
    assert b1.layout_width == 700
    assert b1.layout_word_wrap is True
    assert b2.layout_width == 700
    assert b3.layout_width == 820
    assert b3.layout_word_wrap is False
    # Total rows used reached layout_rows (4 + 2 == 6), so b4 stops inheriting.
    assert b4.layout_width == 700
    assert b4.layout_word_wrap is True
