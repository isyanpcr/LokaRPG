"""Wave 12 v0.4.8 TDD tests: Gettext .po, MCPServer v2, QAReporter plugin, LokaBench-ID Lite."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import tomllib
from pathlib import Path
from types import ModuleType

import pytest

from lokarpg.cli import build_parser
from lokarpg.core.cache import TranslationCache
from lokarpg.core.models import ParsedProject, TextUnit
from lokarpg.core.precedence import build_unit_manual_xlsx_key
from lokarpg.engines.rm_json.inspector import inspect_project
from lokarpg.engines.rm_json.parser import extract_project

REPO_ROOT = Path(__file__).resolve().parents[1]
PYPROJECT_PATH = REPO_ROOT / "pyproject.toml"
VERIFY_ASSETS_PATH = REPO_ROOT / "scripts" / "verify_dist_assets.py"
QA_REPORTER_PATH = REPO_ROOT / "src" / "lokarpg" / "data" / "plugins" / "LokaRPG_QAReporter.js"
LOKABENCH_DATASET_PATH = REPO_ROOT / "benchmarks" / "lokabench_id_lite.json"
LOKABENCH_RUNNER_PATH = REPO_ROOT / "benchmarks" / "run_lokabench_lite.py"


def _write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _make_mini_mz_project(root: Path) -> Path:
    data_dir = root / "data"
    _write_json(
        data_dir / "System.json",
        {
            "gameTitle": "Wave12 Mini MZ",
            "currencyUnit": "G",
            "advanced": {"screenWidth": 816, "screenHeight": 624},
            "terms": {
                "basic": ["Level", "Lv", "HP", "HP", "MP", "MP", "TP", "TP", "EXP", "EXP"],
                "commands": ["Fight", "Escape", "Attack", "Guard", "Item"],
                "params": ["Max HP", "Max MP", "ATK", "DEF", "MAT", "MDF", "AGI", "LUK"],
                "messages": {},
            },
        },
    )
    _write_json(
        data_dir / "MapInfos.json",
        [None, {"id": 1, "name": "Town Square", "order": 1, "parentId": 0}],
    )
    _write_json(
        data_dir / "Map001.json",
        {
            "events": [
                None,
                {
                    "id": 1,
                    "name": "Elder",
                    "pages": [
                        {
                            "list": [
                                {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2, "Elder"]},
                                {
                                    "code": 401,
                                    "indent": 0,
                                    "parameters": [r"Take this \C[2]Potion\C[0], \N[1]!"],
                                },
                                {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2, "Hero"]},
                                {
                                    "code": 401,
                                    "indent": 0,
                                    "parameters": ["Thank you so much!"],
                                },
                                {"code": 0, "indent": 0, "parameters": []},
                            ]
                        }
                    ],
                },
            ]
        },
    )
    _write_json(data_dir / "Actors.json", [None, {"id": 1, "name": "Raka", "nickname": ""}])
    _write_json(
        data_dir / "Items.json",
        [None, {"id": 1, "name": "Potion", "description": "Restores HP."}],
    )
    _write_json(data_dir / "CommonEvents.json", [None])
    return root


def _load_script_module(name: str, path: Path) -> ModuleType:
    assert path.is_file(), f"Missing script: {path}"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_gettext_po_roundtrip_and_cli_wiring(tmp_path: Path) -> None:
    import polib

    from lokarpg.core.builder import export_gettext_po, import_gettext_po

    project_dir = _make_mini_mz_project(tmp_path / "mz_game")
    profile = inspect_project(project_dir, source_lang="en")
    base_parsed = extract_project(profile, source_lang="en")

    eligible = [u for u in base_parsed.units if not u.protected_logic and not u.unsupported]
    first_unit = next(u for u in eligible if r"\C[2]" in u.source_text)
    second_unit = next(u for u in eligible if "Thank you" in u.source_text)

    protected_unit = TextUnit(
        unit_id="prot:script:1",
        file_name="Map001.json",
        bucket="DIALOGUE",
        source_text="$gameSwitches.setValue(1, true);",
        speaker="SYSTEM",
        location="Map001.json:ev1",
        protected_logic=True,
    )
    unsupported_unit = TextUnit(
        unit_id="unsup:raw:1",
        file_name="Map001.json",
        bucket="DIALOGUE",
        source_text="Unsupported raw chunk",
        speaker="SYSTEM",
        location="Map001.json:ev1",
        unsupported=True,
    )
    parsed = ParsedProject(
        profile=base_parsed.profile,
        units=(*base_parsed.units, protected_unit, unsupported_unit),
        dialogue_blocks=base_parsed.dialogue_blocks,
        choice_groups=base_parsed.choice_groups,
        scroll_blocks=base_parsed.scroll_blocks,
        logic_scan=base_parsed.logic_scan,
    )

    translations = {
        first_unit.unit_id: r"Ambil \C[2]Ramuan\C[0] ini, \N[1]!",
        second_unit.unit_id: "Terima kasih banyak!",
        protected_unit.unit_id: "JANGAN EKSPOR",
        unsupported_unit.unit_id: "JANGAN EKSPOR 2",
    }

    po_path = tmp_path / "out" / "game_id.po"
    written = export_gettext_po(
        parsed,
        translations,
        po_path,
        source_lang="en",
        qa_flags_by_unit={first_unit.unit_id: ("qa_test_note",)},
    )
    assert written == po_path
    assert po_path.is_file()

    po = polib.pofile(str(po_path), encoding="utf-8")
    assert po.metadata.get("Language") == "id"
    assert "charset=UTF-8" in po.metadata.get("Content-Type", "")

    by_ctx = {entry.msgctxt: entry for entry in po}
    assert protected_unit.unit_id not in by_ctx
    assert unsupported_unit.unit_id not in by_ctx

    e1 = by_ctx[first_unit.unit_id]
    assert e1.msgid == first_unit.source_text
    assert e1.msgstr == translations[first_unit.unit_id]
    assert first_unit.speaker in e1.comment
    assert first_unit.location in e1.comment
    assert "qa_test_note" in e1.comment

    # Edit first unit with valid text, and corrupt second unit by injecting executable syntax.
    e1.msgstr = r"Silakan ambil \C[2]Ramuan\C[0] ini, \N[1]!"
    e2 = by_ctx[second_unit.unit_id]
    e2.msgstr = r"Halo \eval[process.exit(1)]!"
    po.save(str(po_path))

    db_path = tmp_path / "cache.db"
    with TranslationCache(db_path) as cache:
        imported = import_gettext_po(
            parsed,
            po_path,
            cache,
            source_lang="en",
            allow_overwrite_human=False,
        )
        assert first_unit.unit_id in imported
        assert second_unit.unit_id not in imported
        assert imported[first_unit.unit_id] == r"Silakan ambil \C[2]Ramuan\C[0] ini, \N[1]!"

        t1_key = build_unit_manual_xlsx_key(
            first_unit.unit_id,
            first_unit.speaker,
            first_unit.bucket,
            first_unit.source_text,
            source_lang="en",
        )
        entry = cache.get_translation(t1_key)
        assert entry is not None
        assert entry.origin == "human_edit"
        assert entry.translated_text == r"Silakan ambil \C[2]Ramuan\C[0] ini, \N[1]!"

        # When allow_overwrite_human=False, a second edit must not overwrite human_edit.
        e1.msgstr = r"Ubah ulang \C[2]Ramuan\C[0] ini, \N[1]!"
        po.save(str(po_path))
        skipped = import_gettext_po(
            parsed,
            po_path,
            cache,
            source_lang="en",
            allow_overwrite_human=False,
        )
        assert first_unit.unit_id not in skipped
        assert cache.get_translation(t1_key).translated_text == (
            r"Silakan ambil \C[2]Ramuan\C[0] ini, \N[1]!"
        )

    parser = build_parser()
    exp_args = parser.parse_args(["export", str(project_dir), "--po", str(po_path)])
    assert exp_args.command == "export"
    assert exp_args.po == str(po_path)

    imp_args = parser.parse_args(["import-po", str(project_dir), str(po_path)])
    assert imp_args.command == "import-po"
    assert imp_args.po_path == str(po_path)


def test_mcp_server_v2_readonly_tools(tmp_path: Path) -> None:
    from mcp.server import MCPServer

    from lokarpg.mcp_server import (
        create_mcp_server,
        mcp_check_qa_unit,
        mcp_estimate_cost,
        mcp_get_glossary_template,
        mcp_list_units,
        mcp_scan_project,
    )

    server = create_mcp_server()
    assert isinstance(server, MCPServer)

    async def _get_tool_names() -> set[str]:
        tools = await server.list_tools()
        return {t.name for t in tools}

    tool_names = asyncio.run(_get_tool_names())
    assert {
        "scan_project",
        "list_units",
        "check_qa_unit",
        "estimate_cost",
        "get_glossary_template",
    }.issubset(tool_names)

    project_dir = _make_mini_mz_project(tmp_path / "mcp_mz")
    snapshot_before = {
        p.relative_to(project_dir).as_posix(): p.read_bytes()
        for p in sorted(project_dir.rglob("*"))
        if p.is_file()
    }

    scan_res = mcp_scan_project(str(project_dir))
    assert scan_res["engine"] == "mz"
    assert isinstance(scan_res["unit_counts"], dict)
    assert scan_res["unit_counts"]["translatable"] >= 2

    units_res = mcp_list_units(str(project_dir), limit=10)
    assert isinstance(units_res["units"], list)
    assert len(units_res["units"]) >= 2
    first = units_res["units"][0]
    assert {"unit_id", "source_text", "bucket", "speaker", "location"}.issubset(first.keys())

    qa_res = mcp_check_qa_unit(
        source_text="Thank you very much!",
        translated_text="Terima kasih banyak!",
        bucket="DIALOGUE",
        source_lang="en",
    )
    assert isinstance(qa_res["qa_flags"], list)
    assert qa_res["valid"] is True

    qa_bad = mcp_check_qa_unit(
        source_text=r"Take \N[1]!",
        translated_text="Ambil!",
        bucket="DIALOGUE",
        source_lang="en",
    )
    assert qa_bad["valid"] is False
    assert qa_bad["qa_flags"] or qa_bad["validation_issues"]

    cost_res = mcp_estimate_cost(str(project_dir), provider="gemini", mode="hybrid")
    assert "min_usd" in cost_res and "max_usd" in cost_res
    assert cost_res["min_usd"] >= 0.0
    assert cost_res["max_usd"] >= cost_res["min_usd"]

    gloss_res = mcp_get_glossary_template(str(project_dir))
    assert isinstance(gloss_res["yaml"], str)
    assert "LokaRPG Custom Glossary Template" in gloss_res["yaml"]

    # Reject invalid / non-existent paths safely.
    with pytest.raises((FileNotFoundError, ValueError)):
        mcp_scan_project(str(tmp_path / "does_not_exist"))
    with pytest.raises((FileNotFoundError, ValueError)):
        mcp_list_units("")

    # Strictly read-only: zero project mutations.
    snapshot_after = {
        p.relative_to(project_dir).as_posix(): p.read_bytes()
        for p in sorted(project_dir.rglob("*"))
        if p.is_file()
    }
    assert snapshot_after == snapshot_before

    # CLI wiring and pyproject contracts.
    parser = build_parser()
    mcp_args = parser.parse_args(["mcp"])
    assert mcp_args.command == "mcp"

    pyproject = tomllib.loads(PYPROJECT_PATH.read_text(encoding="utf-8"))
    project = pyproject["project"]
    assert "polib>=1.2.0" in project["dependencies"]
    assert project["optional-dependencies"]["mcp"] == ["mcp>=2,<3"]
    assert project["optional-dependencies"]["bench"] == ["sacrebleu>=2.6.0"]
    assert project["scripts"]["lokarpg-mcp"] == "lokarpg.mcp_server:main"


def test_qar_eporter_plugin_contract_and_dist_assets() -> None:
    assert QA_REPORTER_PATH.is_file(), f"Missing plugin: {QA_REPORTER_PATH}"
    js_src = QA_REPORTER_PATH.read_text(encoding="utf-8")

    assert "/*:" in js_src
    assert "@plugindesc" in js_src
    assert "@param repoUrl" in js_src
    assert "@param hotkey" in js_src
    assert "F7" in js_src
    assert "SceneManager.snap()" in js_src
    assert 'toDataURL("image/png")' in js_src or "toDataURL('image/png')" in js_src
    assert "Utils.isNwjs()" in js_src
    assert "qa_reports" in js_src
    assert 'require("fs")' in js_src or "require('fs')" in js_src
    assert "/issues/new" in js_src
    assert "download" in js_src

    # Ensure GitHub Issue URL builder never embeds base64 PNG data URLs into query params.
    issue_lines = [ln for ln in js_src.splitlines() if "/issues/new" in ln or "body=" in ln]
    assert issue_lines
    assert all("toDataURL" not in ln and "data:image" not in ln for ln in issue_lines)

    verify_mod = _load_script_module("wave12_verify_dist_assets", VERIFY_ASSETS_PATH)
    assert "lokarpg/data/plugins/LokaRPG_QAReporter.js" in verify_mod.REQUIRED_ASSETS
    assert len(verify_mod.REQUIRED_ASSETS) == 22


def test_lokabench_id_lite_dataset_and_chrfpp_runner() -> None:
    assert LOKABENCH_DATASET_PATH.is_file(), f"Missing dataset: {LOKABENCH_DATASET_PATH}"
    dataset = json.loads(LOKABENCH_DATASET_PATH.read_text(encoding="utf-8"))
    assert isinstance(dataset, list)
    assert len(dataset) == 40

    en_items = [row for row in dataset if row["source_lang"] == "en"]
    ja_items = [row for row in dataset if row["source_lang"] == "ja"]
    assert len(en_items) == 25
    assert len(ja_items) == 15

    expected_categories = {
        "pronouns",
        "calques",
        "sfx",
        "escape_codes",
        "layout_wrap",
        "register_formal_casual",
        "rpg_ui",
    }
    seen_ids: set[str] = set()
    seen_cats: set[str] = set()
    required_keys = {
        "id",
        "source_lang",
        "source_text",
        "reference_id",
        "bucket",
        "speaker",
        "category",
        "register",
    }
    for row in dataset:
        assert required_keys.issubset(row.keys())
        assert row["id"] not in seen_ids
        seen_ids.add(row["id"])
        seen_cats.add(row["category"])
        assert isinstance(row["reference_id"], str) and row["reference_id"].strip()
        assert row["bucket"] in {"DIALOGUE", "CHOICE", "UI_MENU", "BATTLE_LOG"}
    assert seen_cats == expected_categories

    runner_mod = _load_script_module("wave12_lokabench_lite", LOKABENCH_RUNNER_PATH)

    exact_preds = {row["id"]: row["reference_id"] for row in dataset}
    exact_report = runner_mod.evaluate_lokabench_lite(LOKABENCH_DATASET_PATH, exact_preds)
    assert exact_report["chrf_pp"] >= 99.0
    assert exact_report["total_items"] == 40
    assert set(exact_report["by_lang"].keys()) == {"en", "ja"}
    assert expected_categories.issubset(exact_report["by_category"].keys())
    assert exact_report["qa_pass_rate"] == 100.0

    broken_preds = dict(exact_preds)
    # Break an escape code & introduce forbidden/calque wording on two entries.
    esc_row = next(row for row in dataset if row["category"] == "escape_codes")
    broken_preds[esc_row["id"]] = "Teks rusak tanpa kode."
    pron_row = next(row for row in dataset if row["category"] == "pronouns")
    broken_preds[pron_row["id"]] = "Anda tidak perlu khawatir, aku di sini."

    broken_report = runner_mod.evaluate_lokabench_lite(LOKABENCH_DATASET_PATH, broken_preds)
    assert broken_report["chrf_pp"] < exact_report["chrf_pp"]
    assert broken_report["qa_pass_rate"] < exact_report["qa_pass_rate"]
    assert broken_report["qa_flagged_count"] >= 1
