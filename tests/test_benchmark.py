from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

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


def _load_script_module(
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    script_path: Path,
) -> ModuleType:
    if not script_path.is_file():
        raise FileNotFoundError(f"Missing benchmark script: {script_path}")
    spec = importlib.util.spec_from_file_location(name, script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, mod)
    spec.loader.exec_module(mod)
    return mod


def _load_runner_module(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    return _load_script_module(monkeypatch, "rpgmv_benchmark_runner", RUNNER_PATH)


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


def test_compute_chrf_scores_meaningfully(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify pure-Python chrF score handles exact match, layout newlines, and degradation."""
    mod = _load_runner_module(monkeypatch)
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


def test_offline_benchmark_runner_and_cli_artifacts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify offline benchmark executes all 3 pipelines cleanly and outputs valid JSON/MD."""
    mod = _load_runner_module(monkeypatch)
    rc = mod.main(["--offline", "--output-dir", str(tmp_path)])
    captured = capsys.readouterr()
    assert rc == 0, f"stderr={captured.err}\nstdout={captured.out}"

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

    for key, p in pipelines.items():
        assert 0.0 <= p["escape_preservation_pct"] <= 100.0
        if key == "raw_google":
            assert p["layout_safety_pct"] is None
        else:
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


def test_mv_bench_game_fixture_and_real_tool_evaluator_offline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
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

    real_mod = _load_real_bench_module(monkeypatch, name="rpgmv_real_bench_runner")
    rc = real_mod.main(["--offline", "--output-dir", str(tmp_path)])
    captured = capsys.readouterr()
    assert rc == 0, f"stderr={captured.err}\nstdout={captured.out}"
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
    ro_root = tmp_path / "ro_clone"
    pack_dir = ro_root / ".git" / "objects" / "pack"
    pack_dir.mkdir(parents=True)
    ro_file = pack_dir / "pack-test.pack"
    ro_file.write_bytes(b"PACK")
    ro_file.chmod(0o444)
    real_mod._rmtree_force(ro_root)
    assert not ro_root.exists()


def test_blind_judge_pack_anonymizes_and_excludes_tool_leaks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Offline blind judge exporter builds 30 shuffled anonymous items without tool leaks."""
    judge_script = REPO_ROOT / "benchmarks" / "export_judge_pack.py"
    assert judge_script.is_file()
    judge_mod = _load_script_module(monkeypatch, "rpgmv_export_judge_pack", judge_script)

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
    cli_dir = tmp_path / "cli_run"
    real_mod = _load_real_bench_module(monkeypatch, name="rpgmv_real_bench_judge")
    rc = real_mod.main(["--offline", "--export-judge-pack", "--output-dir", str(cli_dir)])
    captured = capsys.readouterr()
    assert rc == 0, f"stderr={captured.err}\nstdout={captured.out}"
    assert (cli_dir / "blind_judge_pack.md").is_file()
    assert (cli_dir / "blind_judge_key.json").is_file()


def _load_real_bench_module(
    monkeypatch: pytest.MonkeyPatch,
    *,
    name: str = "rpgmv_real_bench_v030",
) -> ModuleType:
    real_runner = REPO_ROOT / "benchmarks" / "run_real_tools_benchmark.py"
    return _load_script_module(monkeypatch, name, real_runner)


def test_v030_benchmark_raw_ai_mode_and_stored_competitors_offline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--modes with raw_ai runs unshielded 1-2 batch Gemini baseline & keeps stored OSS rows."""
    from lokarpg.translators.ai_client import AIProviderConfig

    monkeypatch.setattr(AIProviderConfig, "resolved_rpm_limit", lambda self: None)
    mod = _load_real_bench_module(monkeypatch)
    out_dir = tmp_path / "v030_out"
    payload = mod.run_v030_benchmark(
        modes=("hybrid", "ai", "raw_ai"),
        offline=True,
        output_dir=out_dir,
    )
    tools = {t["key"]: t for t in payload["tools"]}
    assert "lokarpg_v030_hybrid" in tools
    assert "lokarpg_v030_ai" in tools
    assert "raw_ai" in tools

    # Stored baselines from benchmarks/results.json must all appear alongside raw_google.
    for stored_key in ("raw_google", "huchukato", "lordofturk", "davide97l"):
        assert stored_key in tools, f"Missing stored baseline {stored_key!r}"
        assert tools[stored_key].get("stored_baseline") is True

    raw_ai = tools["raw_ai"]
    assert raw_ai["status"] == "ok"
    assert 1 <= raw_ai["ai_requests"] <= 2
    assert raw_ai["metrics"]["coverage_pct"] == 100.0
    assert raw_ai["metrics"]["logic_safety_pct"] is None

    for mode_key in ("lokarpg_v030_hybrid", "lokarpg_v030_ai", "raw_ai"):
        rs = tools[mode_key]["run_stats"]
        for stat_key in ("rate_limit_429_count", "retry_count", "batch_retries"):
            assert stat_key in rs and isinstance(rs[stat_key], int)

    report_txt = (out_dir / "REPORT.md").read_text(encoding="utf-8")
    for expected_name in (
        "huchukato/RPGM-Translator-Tool",
        "Lord0fTurk/RPGMLocalizer",
        "davide97l/rpgmaker-mv-translator",
        "Raw Google Translate",
        "Raw Gemini",
    ):
        assert expected_name in report_txt

    judge_md = (out_dir / "blind_judge_30.md").read_text(encoding="utf-8")
    judge_key = json.loads((out_dir / "blind_judge_key.json").read_text(encoding="utf-8"))
    assert "raw_ai" in judge_key["tool_names"]
    assert "lokarpg" not in judge_md.lower()
    assert "raw_ai" not in judge_md.lower()


def test_v030_benchmark_shares_pacer_and_records_rate_limit_stats(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Benchmark AI mode must share one TokenBucketPacer across Stage 1/2 and log 429 retries."""
    import asyncio

    import httpx
    from pydantic import SecretStr

    from lokarpg.translators.ai_client import AIClient, AIProviderConfig
    from lokarpg.translators.base import TokenBucketPacer

    mod = _load_real_bench_module(monkeypatch)
    base_transport = mod._create_offline_benchmark_transport()
    calls = {"count": 0}

    async def rate_limit_once(request: httpx.Request) -> httpx.Response:
        if request.url.host not in {"clients5.google.com", "translate.googleapis.com"}:
            calls["count"] += 1
            if calls["count"] == 2:
                return httpx.Response(429, headers={"Retry-After": "0"}, json={"error": "429"})
        return await base_transport.handle_async_request(request)

    seen_pacers: list[TokenBucketPacer] = []
    orig_client_init = AIClient.__init__

    def spy_client_init(self: AIClient, config: AIProviderConfig, *a: Any, **kw: Any) -> None:
        orig_client_init(self, config, *a, **kw)
        seen_pacers.append(self.pacer)

    monkeypatch.setattr(AIClient, "__init__", spy_client_init)
    monkeypatch.setattr(
        mod,
        "_create_offline_benchmark_transport",
        lambda: httpx.MockTransport(rate_limit_once),
    )

    import shutil

    work_game = tmp_path / "bench_game"
    shutil.copytree(mod.DEFAULT_MV_BENCH_GAME, work_game)
    _, run_stats = asyncio.run(
        mod._run_lokarpg_v030_mode(
            work_game,
            mode="ai",
            cache_db_path=tmp_path / "cache.db",
            profile_path=tmp_path / "style.yaml",
            provider="gemini",
            model_id="gemini-3.5-flash-lite",
            api_key=SecretStr("AIzaFakeBenchPacer12345"),
            register=None,
            offline=True,
        )
    )
    assert len(seen_pacers) == 2
    assert seen_pacers[0] is seen_pacers[1]
    assert run_stats["rate_limit_429_count"] == 1
    assert run_stats["retry_count"] == 1
    # Offline mock emits synthetic aku+Anda lines; collective QA repair uses at most 1 batch retry.
    assert run_stats["batch_retries"] <= 1


def _load_real_collector_module(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    collector_path = REPO_ROOT / "benchmarks" / "collect_real_benchmark.py"
    return _load_script_module(monkeypatch, "lokarpg_collect_real_bench", collector_path)


def test_collect_real_benchmark_anonymizes_and_renders_markdown(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Collector strips game_title and quarantined_items while keeping aggregate metrics."""
    mod = _load_real_collector_module(monkeypatch)
    export_dir = tmp_path / "web_exports" / "job-1"
    export_dir.mkdir(parents=True)

    coverage = {
        "game_title": "Secret Commercial RPG",
        "engine": "mz",
        "engine_display_name": "RPG Maker MZ",
        "total_units": 1200,
        "translated_units": 1188,
        "translated_percent": 99.0,
        "quarantined_count": 2,
        "quarantined_items": [
            {
                "unit_id": "u_secret_1",
                "file_name": "Map042.json",
                "location": "Event 99",
                "reason": "Secret dialogue leak",
            }
        ],
        "qa_flagged_count": 7,
        "qa_flag_counts": {"qa_untranslated_exact": 5, "qa_anda_remnant": 2},
        "system_report": {"messages_translated": 40, "commands_translated": 12},
        "layout_report": {
            "total_units": 1200,
            "paginated_blocks_count": 15,
            "extra_pages_added": 18,
            "used_fallback_font": False,
            "warnings": [{"detail": "Secret layout line detail", "measured_px": 500.0}],
        },
        "mapinfos_untouched": True,
        "untouched_logic_counts": {"355": 11},
        "untouched_logic_total": 11,
    }
    telemetry = {
        "lokarpg_version": "0.3.9",
        "timestamp_utc": "2026-12-18T12:00:00+00:00",
        "mode": "hybrid",
        "free_engine": "google_free",
        "provider": "gemini",
        "model_id": "gemini-3.5-flash-lite",
        "billing_tier": "free",
        "cache_hits": 120,
        "elapsed_seconds": 84.5,
        "paused_seconds": 0.0,
        "units_per_minute": 843.5,
        "ai_units": 900,
        "free_units": 300,
        "timing_breakdown": {
            "requests_ai": 18,
            "requests_free": 6,
            "rate_limit_429_count": 1,
            "retry_count": 1,
            "api_network_seconds": 40.2,
            "pacer_wait_seconds": 12.1,
            "retry_backoff_seconds": 2.0,
            "local_cpu_db_seconds": 4.5,
            "effective_rpm": 14.5,
        },
        "phase_steps": [{"id": "ai_translate", "status": "done", "elapsed_seconds": 70.0}],
    }
    (export_dir / "coverage_report.json").write_text(json.dumps(coverage), encoding="utf-8")
    (export_dir / "benchmark_telemetry.json").write_text(json.dumps(telemetry), encoding="utf-8")

    out_json = tmp_path / "real_games_results.json"
    rc = mod.main(
        [
            "--export-dir",
            str(export_dir),
            "--profile-id",
            "Game-A",
            "--profile-label",
            "RPG Maker MZ · 54 map · VisuMZ",
            "--map-count",
            "54",
            "--cost-usd",
            "0.0125",
            "--peak-ram-gb",
            "0.42",
            "--notes",
            "Clean run",
            "--out",
            str(out_json),
        ]
    )
    assert rc == 0
    md_out = capsys.readouterr().out
    raw_json_text = out_json.read_text(encoding="utf-8")

    for forbidden in (
        "Secret Commercial RPG",
        "u_secret_1",
        "Map042.json",
        "Secret dialogue leak",
        "Secret layout line detail",
        "quarantined_items",
    ):
        assert forbidden not in raw_json_text
        assert forbidden not in md_out

    store = json.loads(raw_json_text)
    assert len(store["entries"]) == 1
    entry = store["entries"][0]
    assert entry["profile_id"] == "Game-A"
    assert len(entry["corpus_fingerprint"]) == 64
    assert entry["total_units"] == 1200
    assert entry["translated_units"] == 1188
    assert entry["translated_percent"] == 99.0
    assert entry["quarantined_count"] == 2
    assert entry["qa_flagged_count"] == 7
    assert entry["mapinfos_untouched"] is True
    assert entry["untouched_logic_total"] == 11
    assert entry["elapsed_seconds"] == 84.5
    assert entry["units_per_minute"] == 843.5
    assert entry["timing_breakdown"]["requests_ai"] == 18
    assert entry["timing_breakdown"]["requests_free"] == 6
    assert entry["cost_usd"] == 0.0125
    assert entry["peak_ram_gb"] == 0.42
    assert "`Game-A` (RPG Maker MZ · 54 map · VisuMZ)" in md_out
    assert "99.00%" in md_out
    assert "18 / 6" in md_out

    rc_render = mod.main(["--render-markdown", str(out_json)])
    assert rc_render == 0
    assert capsys.readouterr().out == md_out


def test_collect_real_benchmark_upsert_replaces_same_run_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Re-running collector with identical run key updates entry without duplication."""
    mod = _load_real_collector_module(monkeypatch)
    export_dir = tmp_path / "web_exports" / "job-upsert"
    export_dir.mkdir(parents=True)
    out_json = tmp_path / "real_games_results.json"

    cov_first = {
        "game_title": "Hidden Game",
        "engine": "mv",
        "engine_display_name": "RPG Maker MV",
        "total_units": 500,
        "translated_units": 490,
        "translated_percent": 98.0,
        "quarantined_count": 10,
        "qa_flagged_count": 5,
        "mapinfos_untouched": True,
        "untouched_logic_total": 4,
    }
    tel_first = {
        "lokarpg_version": "0.3.9",
        "mode": "ai",
        "free_engine": "google_free",
        "provider": "gemini",
        "model_id": "gemini-3.5-flash-lite",
        "elapsed_seconds": 50.0,
        "timing_breakdown": {"requests_ai": 10, "requests_free": 0},
    }
    (export_dir / "coverage_report.json").write_text(json.dumps(cov_first), encoding="utf-8")
    (export_dir / "benchmark_telemetry.json").write_text(json.dumps(tel_first), encoding="utf-8")

    mod.collect_real_benchmark(
        export_dir,
        profile_id="Game-B",
        map_count=20,
        out_path=out_json,
    )

    cov_second = {**cov_first, "translated_units": 500, "translated_percent": 100.0}
    tel_second = {**tel_first, "elapsed_seconds": 42.5}
    (export_dir / "coverage_report.json").write_text(json.dumps(cov_second), encoding="utf-8")
    (export_dir / "benchmark_telemetry.json").write_text(json.dumps(tel_second), encoding="utf-8")

    store, _ = mod.collect_real_benchmark(
        export_dir,
        profile_id="Game-B",
        map_count=20,
        notes="Re-run updated",
        out_path=out_json,
    )
    assert len(store["entries"]) == 1
    assert store["entries"][0]["translated_units"] == 500
    assert store["entries"][0]["translated_percent"] == 100.0
    assert store["entries"][0]["elapsed_seconds"] == 42.5
    assert store["entries"][0]["notes"] == "Re-run updated"


@pytest.mark.real_pacing
def test_offline_benchmarks_bypass_real_sleeps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Offline benchmark helpers must not invoke real wall-clock sleeps even with real_pacing."""
    import asyncio
    import shutil

    import httpx
    from pydantic import SecretStr

    from lokarpg.translators.base import TokenBucketPacer

    bench_mod = _load_runner_module(monkeypatch)
    real_mod = _load_real_bench_module(monkeypatch)

    real_sleep_calls: list[float] = []
    orig_sleep = asyncio.sleep

    async def spy_sleep(delay: float, *a: Any, **kw: Any) -> None:
        if delay > 0:
            real_sleep_calls.append(delay)
        await orig_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", spy_sleep)

    # Offline clients5 chunk retry must not wait on wall-clock backoff.
    attempts = {"n": 0}

    def retry_once(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        if attempts["n"] == 1:
            return httpx.Response(429, text="rate limited")
        return httpx.Response(200, json=["Halo"])

    async def exercise_chunks() -> list[str]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(retry_once)) as client:
            return await bench_mod._post_clients5_text_chunks(client, ["Hello"], offline=True)

    assert asyncio.run(exercise_chunks()) == ["Halo"]
    assert real_sleep_calls == []

    # Offline v0.3.0 AI mode uses virtual pacer time so wait stats remain accurate without sleeping.
    seen_pacers: list[TokenBucketPacer] = []
    orig_acquire = TokenBucketPacer.acquire

    async def spy_acquire(self: TokenBucketPacer, *a: Any, **kw: Any) -> float:
        seen_pacers.append(self)
        return await orig_acquire(self, *a, **kw)

    monkeypatch.setattr(TokenBucketPacer, "acquire", spy_acquire)

    work_game = tmp_path / "offline_v030_game"
    shutil.copytree(real_mod.DEFAULT_MV_BENCH_GAME, work_game)
    asyncio.run(
        real_mod._run_lokarpg_v030_mode(
            work_game,
            mode="ai",
            cache_db_path=tmp_path / "cache.db",
            profile_path=tmp_path / "style.yaml",
            provider="gemini",
            model_id="gemini-3.5-flash-lite",
            api_key=SecretStr("AIzaFakeOfflineBench12345"),
            register=None,
            offline=True,
        )
    )
    assert seen_pacers
    assert seen_pacers[0].total_wait_seconds > 0.0
    assert real_sleep_calls == []
