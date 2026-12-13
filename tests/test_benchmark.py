from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType

from lokarpg.core.models import TextUnit
from lokarpg.core.qa import check_unit_qa
from lokarpg.core.validator import validate_translation
from lokarpg.engines.rm_json.parser import parse_mpp_choice_prefix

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
    from lokarpg.engines.rm_json.inspector import inspect_project
    from lokarpg.engines.rm_json.parser import extract_project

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


def test_blind_judge_pack_anonymizes_and_excludes_tool_leaks(tmp_path: Path) -> None:
    """Offline blind judge exporter builds 30 shuffled anonymous items without tool leaks."""
    judge_script = REPO_ROOT / "benchmarks" / "export_judge_pack.py"
    assert judge_script.is_file()

    spec = importlib.util.spec_from_file_location("rpgmv_export_judge_pack", judge_script)
    assert spec is not None and spec.loader is not None
    judge_mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = judge_mod
    spec.loader.exec_module(judge_mod)

    dataset = json.loads(DATASET_PATH.read_text(encoding="utf-8"))
    raw_outs = {r["id"]: f"[raw] {r['reference_id']}" for r in dataset}
    loka_outs = {r["id"]: r["reference_id"] for r in dataset}
    # Simulate partial coverage tool translating 12 lines across multiple categories.
    huch_subset = {
        "bm_001",
        "bm_015",
        "bm_021",
        "bm_037",
        "bm_044",
        "bm_051",
        "bm_054",
        "bm_061",
        "bm_067",
        "bm_071",
        "bm_074",
        "bm_079",
    }
    huch_outs = {
        r["id"]: (f"[part] {r['reference_id']}" if r["id"] in huch_subset else r["source_en"])
        for r in dataset
    }

    out_dir = tmp_path / "judge_unit"
    pack_md, key_data = judge_mod.export_blind_judge_pack(
        dataset=dataset,
        tool_outputs={
            "raw_google": raw_outs,
            "huchukato": huch_outs,
            "lokarpg": loka_outs,
        },
        output_dir=out_dir,
        seed=42,
    )

    pack_path = out_dir / "blind_judge_pack.md"
    key_path = out_dir / "blind_judge_key.json"
    assert pack_path.is_file()
    assert key_path.is_file()
    assert key_data["total_items"] == 30
    assert len(key_data["items"]) == 30

    # All 7 dataset categories & all partial-coverage lines appear in the 30 selected items.
    selected_ids = {item["id"] for item in key_data["items"]}
    assert len(selected_ids) == 30
    assert {item["category"] for item in key_data["items"]} == EXPECTED_CATEGORIES
    assert huch_subset.issubset(selected_ids)

    # Shuffling produces distinct System A/B/C assignments across items.
    first_slot_tools = {item["mapping"]["System A"] for item in key_data["items"]}
    assert len(first_slot_tools) >= 2

    # 3-way items get System A/B/C; 2-way items get System A/B only.
    for item in key_data["items"]:
        if item["id"] in huch_subset:
            assert set(item["mapping"].keys()) == {"System A", "System B", "System C"}
        else:
            assert set(item["mapping"].keys()) == {"System A", "System B"}

    # Zero leakage of real tool names into blind_judge_pack.md.
    low_md = pack_md.lower()
    for forbidden_name in (
        "lokarpg",
        "rpgmv-id",
        "mode gratis",
        "raw google",
        "raw_google",
        "clients5",
        "huchukato",
        "rpgm-translator",
        "davide97l",
        "lordofturk",
    ):
        assert forbidden_name not in low_md, forbidden_name
    assert "naturalness" in low_md and "accuracy" in low_md
    assert "System C" in pack_md

    # Verify decoder reverses blind scores accurately (wins, ties, losses, overall).
    first_two_way_id = next(item["id"] for item in key_data["items"] if len(item["mapping"]) == 2)
    mock_scores = []
    for item in key_data["items"]:
        present = list(item["mapping"].keys())
        entry: dict[str, object] = {"id": item["id"], "scores": {}}
        scores_map: dict[str, dict[str, int]] = {}
        for label, real_tool in item["mapping"].items():
            base = 9 if real_tool == "lokarpg" else (6 if real_tool == "raw_google" else 5)
            scores_map[label] = {
                "naturalness": base,
                "accuracy": base,
                "tone_register": base,
            }
        entry["scores"] = scores_map
        if len(present) == 3:
            # Two tied top labels (lokarpg & raw_google), one loser (huchukato).
            pair = [lbl for lbl, tk in item["mapping"].items() if tk in ("lokarpg", "raw_google")]
            entry["winner"] = f"Tie ({', '.join(pair)})"
        elif item["id"] == first_two_way_id:
            entry["winner"] = "Tie"
        else:
            win_lbl = next(lbl for lbl, tk in item["mapping"].items() if tk == "lokarpg")
            entry["winner"] = win_lbl
        mock_scores.append(entry)
    summary = judge_mod.decode_judge_scores({"items": mock_scores}, key_data)
    assert summary["lokarpg"]["count"] == 30
    assert summary["lokarpg"]["naturalness_avg"] == 9.0
    assert summary["lokarpg"]["overall_avg"] == 9.0
    assert summary["lokarpg"]["wins"] == 17
    assert summary["lokarpg"]["ties"] == 13
    assert summary["lokarpg"]["losses"] == 0
    assert summary["raw_google"]["naturalness_avg"] == 6.0
    assert summary["raw_google"]["overall_avg"] == 6.0
    assert summary["raw_google"]["losses"] == 17
    assert summary["huchukato"]["count"] == 12
    assert summary["huchukato"]["naturalness_avg"] == 5.0
    assert summary["huchukato"]["losses"] == 12

    # Verify checked-in live blind_judge_scores.json decodes cleanly against Round 1 key.
    real_scores_file = REPO_ROOT / "benchmarks" / "blind_judge_scores.json"
    r1_key_file = REPO_ROOT / "benchmarks" / "blind_judge_key_round1.json"
    real_key_file = (
        r1_key_file
        if r1_key_file.is_file()
        else (REPO_ROOT / "benchmarks" / "blind_judge_key.json")
    )
    if real_scores_file.is_file() and real_key_file.is_file():
        real_summary = judge_mod.decode_judge_scores(
            json.loads(real_scores_file.read_text(encoding="utf-8")),
            json.loads(real_key_file.read_text(encoding="utf-8")),
        )
        assert real_summary["lokarpg"]["count"] == 30
        assert real_summary["raw_google"]["count"] == 30
        assert real_summary["huchukato"]["count"] == 5
        for st in real_summary.values():
            assert st["wins"] + st["ties"] + st["losses"] == st["count"]

    # CLI integration with --offline --export-judge-pack produces all 4 artifacts safely.
    real_runner = REPO_ROOT / "benchmarks" / "run_real_tools_benchmark.py"
    cli_dir = tmp_path / "cli_run"
    proc = subprocess.run(
        [
            sys.executable,
            str(real_runner),
            "--offline",
            "--export-judge-pack",
            "--output-dir",
            str(cli_dir),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    assert (cli_dir / "blind_judge_pack.md").is_file()
    assert (cli_dir / "blind_judge_key.json").is_file()
