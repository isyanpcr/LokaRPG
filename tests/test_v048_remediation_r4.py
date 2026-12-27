"""TDD tests for LokaRPG v0.4.8 Remediation Batch R4 (#26-#29, #44-#46, #50-#63)."""

from __future__ import annotations

import asyncio
import re
from datetime import datetime
from pathlib import Path

import yaml

from lokarpg.cli import _should_show_banner
from lokarpg.core.models import (
    DatabaseTerms,
    FontInfo,
    GameStyleProfile,
    GlossaryTerm,
    LogicScanReport,
    ParsedProject,
    PluginFlags,
    ProjectProfile,
    TextUnit,
)
from lokarpg.core.qa import check_unit_qa
from lokarpg.translators.ai_client import is_deepseek_peak
from lokarpg.translators.profiler import build_profiler_sample

REPO_ROOT = Path(__file__).resolve().parents[1]
QA_REPORTER = REPO_ROOT / "src" / "lokarpg" / "data" / "plugins" / "LokaRPG_QAReporter.js"
RUN_BAT = REPO_ROOT / "run.bat"
LOKA_CMD = REPO_ROOT / "packaging" / "windows" / "LokaRPG.cmd"
BUILD_PS1 = REPO_ROOT / "packaging" / "windows" / "build_portable_zip.ps1"
PUBLISH_YML = REPO_ROOT / ".github" / "workflows" / "publish.yml"
RELEASE_PLEASE_YML = REPO_ROOT / ".github" / "workflows" / "release-please.yml"
CI_YML = REPO_ROOT / ".github" / "workflows" / "ci.yml"
README_MD = REPO_ROOT / "README.md"
README_EN_MD = REPO_ROOT / "README_EN.md"
CONTRIBUTING_MD = REPO_ROOT / "CONTRIBUTING.md"
BUTLER_SHA256 = "5902c488b86bb3518ca00bf4e706d7687f229e3f0f28653cd943348ea9ec8878"


def test_r4_p1_qareporter_mv_node9_safe_and_guards() -> None:
    js = QA_REPORTER.read_text(encoding="utf-8")
    assert "mkdirSync(outDir, { recursive: true })" not in js
    assert "recursive: true" not in js
    assert "process.mainModule" in js
    assert "process.execPath" in js
    assert "event.repeat" in js
    assert "destroy()" in js
    assert "finally" in js
    assert re.search(r"function\s+runCapture\s*\(\)\s*\{\s*try\s*\{", js)
    assert r"/^https:\/\/github\.com\/[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/" in js


def test_r4_p1_launchers_and_portable_zip_isolation() -> None:
    run_bat = RUN_BAT.read_text(encoding="utf-8")
    assert all(ord(ch) <= 0x7E or ch in "\r\n" for ch in run_bat)
    assert "rapidfuzz" in run_bat
    assert "polib" in run_bat

    loka_cmd = LOKA_CMD.read_text(encoding="utf-8")
    assert 'set "PYTHONHOME="' in loka_cmd
    assert 'set "PYTHONPATH="' in loka_cmd

    ps1 = BUILD_PS1.read_text(encoding="utf-8")
    assert "$uvCache = Join-Path $stageRoot" not in ps1
    assert "$uvPyDir = Join-Path $stageRoot" not in ps1
    assert "Resolve-Path -LiteralPath" in ps1
    assert "GetUnresolvedProviderPathFromPSPath" in ps1
    assert "prevUvCache" in ps1 or "savedUvCache" in ps1
    assert "prevUvPyDir" in ps1 or "savedUvPyDir" in ps1
    assert "v0.4.8" not in ps1
    assert "--version" in ps1


def test_r4_p1_workflows_job_level_env_butler_sha256_and_node_check() -> None:
    pub_text = PUBLISH_YML.read_text(encoding="utf-8")
    pub = yaml.safe_load(pub_text)
    portable = pub["jobs"]["windows-portable-release"]
    assert "!github.event.release.prerelease" in str(portable.get("if", ""))

    portable_env = portable.get("env") or {}
    assert "HAS_BUTLER_API_KEY" in portable_env or "BUTLER_API_KEY" in portable_env
    butler_step = next(s for s in portable["steps"] if "butler" in str(s.get("run", "")).lower())
    assert "HAS_BUTLER_API_KEY" in str(butler_step.get("if", ""))
    assert BUTLER_SHA256 in str(butler_step.get("run", "")).lower()
    assert "Get-FileHash -Algorithm SHA256" in str(butler_step.get("run", ""))

    gate_runs = "\n".join(str(s.get("run", "")) for s in pub["jobs"]["pre-publish-gate"]["steps"])
    assert "node --check src/lokarpg/data/plugins/LokaRPG_QAReporter.js" in gate_runs
    assert "node --check src/lokarpg/web/static/vendor/tanstack-virtual-core.js" in gate_runs

    ci_doc = yaml.safe_load(CI_YML.read_text(encoding="utf-8"))
    ci_runs = "\n".join(str(s.get("run", "")) for s in ci_doc["jobs"]["lint-and-js"]["steps"])
    assert "node --check src/lokarpg/data/plugins/LokaRPG_QAReporter.js" in ci_runs
    assert "node --check src/lokarpg/web/static/vendor/tanstack-virtual-core.js" in ci_runs

    rp_doc = yaml.safe_load(RELEASE_PLEASE_YML.read_text(encoding="utf-8"))
    rp_job = rp_doc["jobs"]["release-please"]
    assert "HAS_RP_TOKEN" in (rp_job.get("env") or {})
    warn_step = rp_job["steps"][0]
    assert "HAS_RP_TOKEN" in str(warn_step.get("if", ""))
    assert "HAS_RP_TOKEN" not in (warn_step.get("env") or {})


def test_r4_p2_docs_parity_and_p3_polish() -> None:
    readme_id = README_MD.read_text(encoding="utf-8")
    readme_en = README_EN_MD.read_text(encoding="utf-8")
    contributing = CONTRIBUTING_MD.read_text(encoding="utf-8")

    assert "\u2014" not in readme_id
    for token in ("--batch-api", "lokarpg-mcp", "LokaBench-ID Lite", "--save-safe"):
        assert token in readme_id, f"Missing {token!r} in README.md"
        assert token in readme_en, f"Missing {token!r} in README_EN.md"
    assert "357" not in readme_id.split("## Roadmap", 1)[1]
    assert "357" not in readme_en.split("## Roadmap", 1)[1]
    assert "3.14" in contributing
    assert "LokaRPG_QAReporter.js" in contributing

    # P3: is_deepseek_peak treats naive datetime as UTC (Mon 2026-12-28 02:00 UTC is Peak).
    assert is_deepseek_peak(datetime(2026, 12, 28, 2, 0)) is True

    # P3: _should_show_banner suppresses banner on subcommand "mcp" (help keeps TTY banner
    # per existing contract tests/test_qa_builder_cli.py::test_cli_ascii_banner_tty_quiet_json).
    assert _should_show_banner(["mcp"]) is False
    assert _should_show_banner(["scan", "mcp"]) is False

    # P3: profiler sorts Map2.json before Map10.json naturally.
    units = [
        TextUnit(
            unit_id=f"m{n}",
            file_name=f"Map{n}.json",
            bucket="DIALOGUE",
            speaker=f"NPC{n}",
            source_text=f"Long dialogue text number {n} for set cover sampling.",
            location="l",
        )
        for n in (10, 2, 1, 12, 3, 20)
    ]
    parsed = ParsedProject(
        profile=ProjectProfile(
            project_root=Path("."),
            app_root=Path("."),
            data_dir=Path("data"),
            engine="mv",
            game_title="Natural Sort",
            plugins=PluginFlags(),
            font=FontInfo(),
            database=DatabaseTerms(),
        ),
        units=units,
        logic_scan=LogicScanReport(),
    )
    from lokarpg.translators import profiler as profiler_mod

    assert hasattr(profiler_mod, "_natural_map_sort_key")
    assert sorted(["Map10.json", "Map2.json"], key=profiler_mod._natural_map_sort_key) == [
        "Map2.json",
        "Map10.json",
    ]
    assert build_profiler_sample(parsed, max_samples=4)

    # P3: check_unit_qa without _qa_context applies longest-match-first span masking.
    prof = GameStyleProfile(
        genre_and_tone="",
        glossary={
            "Iron": GlossaryTerm(target="Besi", mode="translate", confidence="high"),
            "Iron Sword": GlossaryTerm(target="Pedang Baja", mode="translate", confidence="high"),
        },
    )
    unit_qa = TextUnit(
        unit_id="g1",
        file_name="Map001.json",
        bucket="DIALOGUE",
        source_text="I hold an Iron Sword.",
        location="l",
    )
    qa_issues = check_unit_qa(
        unit_qa,
        "Aku memegang Pedang Baja.",
        style_profile=prof,
        force_no_lingua=True,
    )
    assert not any(i.code == "qa_glossary_mismatch" for i in qa_issues)

    # P3: MCPServer exposes readOnlyHint=True annotations on all 5 tools.
    from lokarpg.mcp_server import create_mcp_server

    async def _get_annotations() -> dict[str, bool | None]:
        srv = create_mcp_server()
        tools = await srv.list_tools()
        return {
            t.name: (
                getattr(t.annotations, "read_only_hint", None)
                if t.annotations is not None
                else None
            )
            for t in tools
        }

    ann = asyncio.run(_get_annotations())
    assert len(ann) == 5
    assert all(v is True for v in ann.values()), ann
