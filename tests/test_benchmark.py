from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType

from rpgmv_id.models import TextUnit
from rpgmv_id.parser import parse_mpp_choice_prefix
from rpgmv_id.qa import check_unit_qa
from rpgmv_id.validator import validate_translation

REPO_ROOT = Path(__file__).resolve().parent.parent
DATASET_PATH = REPO_ROOT / "benchmarks" / "dataset_en_id_mv.json"
RUNNER_PATH = REPO_ROOT / "benchmarks" / "run_benchmark.py"

EXPECTED_CATEGORIES = {
    "escape_codes",
    "mpp_choice_ex",
    "layout_long_wrapping",
    "indonesian_possessives_casual",
    "loanword_tech_traps",
    "punctuation_emoji_parity",
    "rpg_short_ui",
}


def _load_runner_module() -> ModuleType:
    if not RUNNER_PATH.is_file():
        raise FileNotFoundError(f"Missing benchmark runner: {RUNNER_PATH}")
    spec = importlib.util.spec_from_file_location("rpgmv_benchmark_runner", RUNNER_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_benchmark_dataset_schema_and_reference_quality() -> None:
    """Ensure the 80-line benchmark dataset has valid schema, categories, and clean ID refs."""
    items = json.loads(DATASET_PATH.read_text(encoding="utf-8"))
    assert isinstance(items, list)
    assert len(items) == 80

    seen_ids: set[str] = set()
    seen_cats: set[str] = set()
    for row in items:
        assert {
            "id",
            "source_en",
            "reference_id",
            "bucket",
            "speaker",
            "has_face",
            "category",
        }.issubset(row.keys())
        assert row["id"] not in seen_ids
        seen_ids.add(row["id"])
        seen_cats.add(row["category"])
        assert isinstance(row["has_face"], bool)
        assert row["bucket"] in {"DIALOGUE", "CHOICE", "UI_MENU", "BATTLE_LOG"}

        src_prefix, src_vis, ok_src = parse_mpp_choice_prefix(row["source_en"])
        ref_prefix, ref_vis, ok_ref = parse_mpp_choice_prefix(row["reference_id"])
        assert ok_src and ok_ref
        assert src_prefix == ref_prefix

        val = validate_translation(src_vis, ref_vis, bucket=row["bucket"])
        assert val.valid, f"Reference failed validator for {row['id']}: {val.issues}"

        unit = TextUnit(
            unit_id=row["id"],
            file_name="Map001.json",
            bucket=row["bucket"],
            source_text=src_vis,
            speaker=row["speaker"],
            location=row["id"],
            choice_prefix=src_prefix,
        )
        qa_codes = {iss.code for iss in check_unit_qa(unit, ref_vis, force_no_lingua=True)}
        strict_bad = qa_codes & {
            "qa_forbidden_word",
            "qa_forbidden_format",
            "qa_end_punctuation_mismatch",
            "qa_emoji_parity",
        }
        assert not strict_bad, f"Reference failed strict QA for {row['id']}: {strict_bad}"

    assert seen_cats == EXPECTED_CATEGORIES


def test_compute_chrf_scores_meaningfully() -> None:
    """Verify pure-Python chrF score handles exact match, layout newlines, and degradation."""
    mod = _load_runner_module()
    assert mod.compute_chrf("Aku sedang belajar.", "Aku sedang belajar.") == 100.0
    assert mod.compute_chrf("", "Aku sedang belajar.") == 0.0
    wrapped_score = mod.compute_chrf(
        "Aku sedang\nbelajar sekarang.",
        "Aku sedang belajar sekarang.",
    )
    assert wrapped_score == 100.0
    good = mod.compute_chrf("Aku mau menyelesaikan tugasku!", "Aku harus menyelesaikan tugasku!")
    weak = mod.compute_chrf(
        "Tugas saya perlu diselesaikan oleh Anda.",
        "Aku harus menyelesaikan tugasku!",
    )
    assert good > weak


def test_offline_benchmark_runner_and_cli_artifacts(tmp_path: Path) -> None:
    """Verify offline benchmark executes all 3 pipelines cleanly and outputs valid JSON/MD."""
    _load_runner_module()
    proc = subprocess.run(
        [
            sys.executable,
            str(RUNNER_PATH),
            "--offline",
            "--output-dir",
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"

    results_file = tmp_path / "results.json"
    report_file = tmp_path / "REPORT.md"
    assert results_file.is_file()
    assert report_file.is_file()

    payload = json.loads(results_file.read_text(encoding="utf-8"))
    assert payload["mode"] == "offline"
    assert payload["total_items"] == 80
    pipelines = {p["key"]: p for p in payload["pipelines"]}
    assert set(pipelines.keys()) == {"raw_google", "regex_shield", "lokarpg"}

    loka = pipelines["lokarpg"]
    regex = pipelines["regex_shield"]
    raw = pipelines["raw_google"]

    for p in pipelines.values():
        assert 0.0 <= p["escape_preservation_pct"] <= 100.0
        assert 0.0 <= p["layout_safety_pct"] <= 100.0
        assert 0.0 <= p["forbidden_free_pct"] <= 100.0
        assert 0.0 <= p["parity_pct"] <= 100.0
        assert 0.0 <= p["chrf"] <= 100.0
        assert p["throughput_lps"] > 0.0
        assert p["api_cost_usd"] == 0.0

    assert loka["escape_preservation_pct"] == 100.0
    assert loka["layout_safety_pct"] == 100.0
    assert loka["forbidden_free_pct"] == 100.0
    assert loka["parity_pct"] == 100.0
    assert loka["escape_preservation_pct"] > raw["escape_preservation_pct"]
    assert loka["layout_safety_pct"] > regex["layout_safety_pct"]
    assert loka["forbidden_free_pct"] > regex["forbidden_free_pct"]
    assert loka["chrf"] > raw["chrf"]

    report_txt = report_file.read_text(encoding="utf-8")
    assert "benchmarks/run_benchmark.py" in report_txt
    assert "LokaRPG" in report_txt
    assert "Side-by-Side" in report_txt or "Perbandingan" in report_txt
    # Sample cells containing <...> tags must be safely wrapped in inline code backticks.
    escape_row = next(ln for ln in report_txt.splitlines() if ln.startswith("| `escape_codes` |"))
    assert escape_row.count("`") >= 8
    assert r" `<Raka>" not in escape_row
    assert r"\n<Raka>" in escape_row


def test_mv_bench_game_fixture_and_real_tool_evaluator_offline(tmp_path: Path) -> None:
    """Verify mv_bench_game fixture & offline real-tool evaluator metrics and safety gates."""
    from rpgmv_id.inspector import inspect_project
    from rpgmv_id.parser import extract_project

    game_dir = REPO_ROOT / "benchmarks" / "mv_bench_game"
    assert (game_dir / "www" / "data" / "Map001.json").is_file()
    assert (game_dir / "www" / "data" / "CommonEvents.json").is_file()
    assert (game_dir / "www" / "data" / "MapInfos.json").is_file()
    assert (game_dir / "www" / "js" / "plugins.js").is_file()
    assert (game_dir / "www" / "fonts" / "gamefont.css").is_file()

    profile = inspect_project(game_dir)
    parsed = extract_project(profile)
    assert profile.plugins.mpp_choice_ex is True
    assert parsed.logic_scan.occurrences

    real_runner = REPO_ROOT / "benchmarks" / "run_real_tools_benchmark.py"
    if not real_runner.is_file():
        raise FileNotFoundError(f"Missing real-tool benchmark runner: {real_runner}")

    proc = subprocess.run(
        [
            sys.executable,
            str(real_runner),
            "--offline",
            "--output-dir",
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    payload = json.loads((tmp_path / "results.json").read_text(encoding="utf-8"))
    assert payload["mode"] == "offline"
    tools = {t["key"]: t for t in payload["tools"]}
    assert "lokarpg" in tools
    loka_m = tools["lokarpg"]["metrics"]
    assert loka_m["logic_safety_pct"] == 100.0
    assert loka_m["escape_preservation_pct"] == 100.0
    assert loka_m["layout_safety_pct"] == 100.0
    assert loka_m["forbidden_free_pct"] == 100.0
    assert loka_m["coverage_pct"] == 100.0
    base_m = tools["unsafe_baseline"]["metrics"]
    assert base_m["logic_safety_pct"] < 100.0
    assert base_m["forbidden_free_pct"] < 100.0
    assert (tmp_path / "REPORT.md").is_file()

    # Verify _rmtree_force deletes read-only .git pack-style artifacts cleanly on Windows.
    spec = importlib.util.spec_from_file_location("rpgmv_real_bench_runner", real_runner)
    assert spec is not None and spec.loader is not None
    real_mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = real_mod
    spec.loader.exec_module(real_mod)

    ro_root = tmp_path / "ro_clone"
    pack_dir = ro_root / ".git" / "objects" / "pack"
    pack_dir.mkdir(parents=True)
    ro_file = pack_dir / "pack-test.pack"
    ro_file.write_bytes(b"PACK")
    ro_file.chmod(0o444)
    real_mod._rmtree_force(ro_root)
    assert not ro_root.exists()
