"""TDD tests for LokaRPG v0.4.9 Batch 4.9-A (CI/CD, Packaging, Batch API, CLI, MCP)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import subprocess
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Self
from unittest.mock import patch

import httpx
import pytest
import yaml
from pydantic import SecretStr

from lokarpg import cli as cli_mod
from lokarpg.cli import build_parser
from lokarpg.core.cache import TranslationCache
from lokarpg.core.models import (
    BatchTranslationResult,
    GameStyleProfile,
    GlossaryTerm,
    TranslatedItemResult,
    TranslationItem,
    UnitProgressRecord,
)
from lokarpg.mcp_server import (
    _load_style_profile_readonly,
    mcp_check_qa_unit,
    mcp_estimate_cost,
    mcp_list_units,
)
from lokarpg.translators.ai_client import AIProviderConfig
from lokarpg.translators.ai_translator import AITranslator
from lokarpg.translators.base import TranslationBackendError
from lokarpg.translators.batch_api import BatchJobItem, NativeBatchRunner

REPO_ROOT = Path(__file__).resolve().parents[1]
PUBLISH_YML = REPO_ROOT / ".github" / "workflows" / "publish.yml"
BUILD_PS1 = REPO_ROOT / "packaging" / "windows" / "build_portable_zip.ps1"
SHA_PIN_RE = re.compile(r"^[^/\s]+/[^@\s]+@[0-9a-f]{40}$")


def _make_mini_mz_game(root: Path, *, with_scroll: bool = False) -> Path:
    data_dir = root / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    (root / "package.json").write_text('{"name":"batch-a-test"}', encoding="utf-8")
    (data_dir / "System.json").write_text(
        json.dumps({"gameTitle": "BatchATest", "locale": "en_US", "currencyUnit": "G"}),
        encoding="utf-8",
    )
    (data_dir / "MapInfos.json").write_text(
        json.dumps([None, {"id": 1, "name": "Map 1"}]),
        encoding="utf-8",
    )
    cmds = [
        {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2, "Hero"]},
        {"code": 401, "indent": 0, "parameters": ["Hello brave adventurer!"]},
    ]
    if with_scroll:
        cmds.extend(
            [
                {"code": 105, "indent": 0, "parameters": [2, False]},
                {"code": 405, "indent": 0, "parameters": ["Long ago in a quiet valley."]},
            ]
        )
    cmds.append({"code": 0, "indent": 0, "parameters": []})
    (data_dir / "Map001.json").write_text(
        json.dumps(
            {
                "displayName": "Start",
                "events": [None, {"id": 1, "name": "EV1", "pages": [{"list": cmds}]}],
            }
        ),
        encoding="utf-8",
    )
    for name in (
        "Actors.json",
        "Classes.json",
        "Skills.json",
        "Items.json",
        "Weapons.json",
        "Armors.json",
        "Enemies.json",
        "Troops.json",
        "States.json",
        "CommonEvents.json",
    ):
        (data_dir / name).write_text("[null]", encoding="utf-8")
    return root


# ── Task 1: publish.yml DAG split & deterministic SBOM serialNumber ──────────


def test_publish_yml_portable_split_and_pins() -> None:
    text = PUBLISH_YML.read_text(encoding="utf-8")
    for match in re.finditer(r"^\s*-?\s*uses:\s*([^\s#]+)", text, re.MULTILINE):
        assert SHA_PIN_RE.match(match.group(1)), f"Unpinned action: {match.group(1)}"

    doc = yaml.safe_load(text)
    jobs = doc["jobs"]
    assert "windows-portable-build" in jobs
    assert "windows-portable-release" in jobs

    p_build = jobs["windows-portable-build"]
    assert set(p_build["needs"]) == {"pre-publish-gate", "build"}
    assert p_build["runs-on"] == "windows-latest"
    assert p_build["timeout-minutes"] == 20
    assert p_build["permissions"] == {"contents": "read"}
    p_build_if = str(p_build.get("if", ""))
    assert "!github.event.release.prerelease" in p_build_if
    assert "workflow_dispatch" in p_build_if
    assert "!contains(github.ref, '-')" in p_build_if

    p_build_runs = "\n".join(str(s.get("run", "")) for s in p_build["steps"])
    assert "build_portable_zip.ps1" in p_build_runs
    assert "pip-audit" in p_build_runs
    assert "CVE-2026-137940" in p_build_runs
    assert "review-by: 2027-02-01" in p_build_runs

    up_steps = [
        s for s in p_build["steps"] if str(s.get("uses", "")).startswith("actions/upload-artifact@")
    ]
    assert any(
        s.get("with", {}).get("name") == "portable-windows"
        and s.get("with", {}).get("path") == "dist-portable/LokaRPG-windows-portable.zip"
        and s.get("with", {}).get("retention-days") == 14
        for s in up_steps
    )

    p_rel = jobs["windows-portable-release"]
    assert p_rel["needs"] == ["windows-portable-build"]
    assert p_rel["runs-on"] == "windows-latest"
    assert p_rel["timeout-minutes"] == 15
    assert p_rel["permissions"] == {"contents": "write"}
    p_rel_if = str(p_rel.get("if", ""))
    assert "github.event_name == 'release'" in p_rel_if
    assert "!github.event.release.prerelease" in p_rel_if
    assert "workflow_dispatch" not in p_rel_if
    assert any(
        str(s.get("uses", "")).startswith("actions/download-artifact@")
        and s.get("with", {}).get("name") == "portable-windows"
        and s.get("with", {}).get("path") == "dist-portable/"
        for s in p_rel["steps"]
    )
    assert any(
        str(s.get("uses", "")).startswith("softprops/action-gh-release@") for s in p_rel["steps"]
    )
    assert not any("build_portable_zip.ps1" in str(s.get("run", "")) for s in p_rel["steps"])

    assert set(jobs["attest-build"]["needs"]) == {"pre-publish-gate", "build"}
    assert set(jobs["pypi-publish"]["needs"]) == {
        "pre-publish-gate",
        "build",
        "windows-wheel-smoke",
        "windows-portable-build",
    }


def test_publish_yml_sbom_serial_number_injection_idempotent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doc = yaml.safe_load(PUBLISH_YML.read_text(encoding="utf-8"))
    build_steps = doc["jobs"]["build"]["steps"]
    inject_idx = next(
        (
            i
            for i, s in enumerate(build_steps)
            if "serialNumber" in str(s.get("run", "")) and "uuid5" in str(s.get("run", ""))
        ),
        None,
    )
    assert inject_idx is not None, "Missing SBOM serialNumber injection step"
    first_upload_idx = next(
        i
        for i, s in enumerate(build_steps)
        if str(s.get("uses", "")).startswith("actions/upload-artifact@")
    )
    assert inject_idx < first_upload_idx

    run_script = str(build_steps[inject_idx]["run"])
    match = re.search(r"<<'PY'\r?\n(.*?)\r?\nPY", run_script, re.DOTALL)
    assert match is not None, "Expected Python heredoc in SBOM serialNumber step"
    py_snippet = match.group(1)

    sbom_path = tmp_path / "sbom.cdx.json"
    base_sbom = {
        "bomFormat": "CycloneDX",
        "specVersion": "1.6",
        "serialNumber": "urn:uuid:11111111-1111-1111-1111-111111111111",
        "components": [{"name": "pydantic", "version": "2.11.0"}],
    }
    sbom_path.write_text(json.dumps(base_sbom), encoding="utf-8")

    monkeypatch.chdir(tmp_path)
    exec(compile(py_snippet, "<sbom-serial-inject>", "exec"), {})  # noqa: S102
    first_bytes = sbom_path.read_bytes()
    first_doc = json.loads(first_bytes.decode("utf-8"))

    exec(compile(py_snippet, "<sbom-serial-inject>", "exec"), {})  # noqa: S102
    second_bytes = sbom_path.read_bytes()
    assert second_bytes == first_bytes

    stripped = dict(base_sbom)
    stripped.pop("serialNumber", None)
    canonical = json.dumps(stripped, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    ns = uuid.uuid5(uuid.NAMESPACE_URL, "https://github.com/isyanpcr/LokaRPG/sbom")
    assert first_doc["serialNumber"] == f"urn:uuid:{uuid.uuid5(ns, digest)}"


# ── Task 2: build_portable_zip.ps1 atomic ZIP & validation ───────────────────


def test_build_portable_zip_ps1_contracts_and_ast_parse() -> None:
    ps1 = BUILD_PS1.read_text(encoding="utf-8")
    assert "--break-system-packages --no-compile-bytecode" in ps1
    assert "--no-compile" in ps1
    assert ".LokaRPG." in ps1 and ".tmp.zip" in ps1
    assert "GetDirectoryName($outputFullPath)" in ps1
    assert "Add-Type -AssemblyName System.IO.Compression.FileSystem" in ps1
    assert "[System.IO.Compression.ZipFile]::OpenRead($tmpZip)" in ps1
    assert "$zip.Dispose()" in ps1
    assert "lokarpg.cmd" in ps1.lower()
    assert "cara_pakai_portable.txt" in ps1.lower()
    assert "python/python.exe" in ps1.lower()
    assert "python/lib/site-packages/lokarpg/" in ps1.lower()
    assert "[System.IO.File]::Replace($tmpZip, $outputFullPath, $null)" in ps1
    assert "[System.IO.File]::Move($tmpZip, $outputFullPath)" in ps1
    assert "Test-Path -Path " not in ps1
    assert "Copy-Item -Path " not in ps1
    assert "Remove-Item -Path " not in ps1
    assert "Remove-Item -LiteralPath $tmpZip -Force -ErrorAction SilentlyContinue" in ps1

    ps_exe = shutil.which("powershell") or shutil.which("pwsh")
    if os.name == "nt":
        assert ps_exe is not None, "PowerShell executable not found on Windows"
    if ps_exe is not None:
        ps1_escaped = str(BUILD_PS1).replace("'", "''")
        cmd = (
            "$errors = $null; "
            f"[System.Management.Automation.Language.Parser]::ParseFile('{ps1_escaped}', "
            "[ref]$null, [ref]$errors) | Out-Null; "
            "if ($errors) { $errors | ForEach-Object { $_.Message }; exit 1 } "
            "else { Write-Output 'PS1_PARSE_OK' }"
        )
        proc = subprocess.run(
            [ps_exe, "-NoProfile", "-Command", cmd],
            check=False,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "PS1_PARSE_OK" in proc.stdout


# ── Task 3: batch_api.py & ai_translator.py ──────────────────────────────────


def test_batch_api_manifest_v2_fsync_deterministic_cid_and_resume_zero_post(
    tmp_path: Path,
) -> None:
    from lokarpg.translators import batch_api as batch_mod

    cid_a = batch_mod.deterministic_batch_custom_id("job-123", ["u1", "u2"], "fp1")
    cid_b = batch_mod.deterministic_batch_custom_id("job-123", ["u1", "u2"], "fp1")
    cid_c = batch_mod.deterministic_batch_custom_id("job-123", ["u1", "u3"], "fp1")
    assert cid_a == cid_b
    assert cid_a != cid_c
    assert re.fullmatch(r"b-[0-9a-f]{16}", cid_a)

    fsync_calls: list[int] = []
    orig_fsync = batch_mod.os.fsync

    def _spy_fsync(fd: int) -> None:
        fsync_calls.append(fd)
        orig_fsync(fd)

    posts = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal posts
        if req.method == "POST":
            posts += 1
            return httpx.Response(200, json={"name": "batches/v2-job"})
        if req.method == "GET" and req.url.path.endswith("/batches/v2-job"):
            return httpx.Response(
                200,
                json={
                    "name": "batches/v2-job",
                    "metadata": {"state": "JOB_STATE_SUCCEEDED"},
                    "response": {
                        "inlinedResponses": {
                            "inlinedResponses": [
                                {
                                    "metadata": {"key": cid_a},
                                    "response": {
                                        "candidates": [{"content": {"parts": [{"text": "ok"}]}}]
                                    },
                                }
                            ]
                        }
                    },
                },
            )
        return httpx.Response(404)

    cfg = AIProviderConfig(provider="gemini", model_id="gemini-2.5-flash", api_key=SecretStr("k"))
    items = [BatchJobItem(custom_id=cid_a, system_prompt="s", user_prompt="u")]
    with patch.object(batch_mod.os, "fsync", side_effect=_spy_fsync):
        runner = NativeBatchRunner(
            cfg,
            transport=httpx.MockTransport(handler),
            work_dir=tmp_path,
            job_id="job-123",
            poll_interval_s=0.0,
        )
        out = asyncio.run(runner.run_batch_job(items, custom_id_units={cid_a: ["u1", "u2"]}))
    assert out == {cid_a: "ok"}
    assert posts == 1
    assert fsync_calls
    assert not (tmp_path / "batch_api_state.json").exists()

    manifests = list((tmp_path / "batch_states").glob("job-123.gemini.*.json"))
    assert len(manifests) == 1
    manifest = json.loads(manifests[0].read_text(encoding="utf-8"))
    assert manifest["version"] == 2
    assert manifest["job_id"] == "job-123"
    assert manifest["provider"] == "gemini"
    assert manifest["batch_job_id"] == "batches/v2-job"
    assert manifest["status"] == "completed"
    assert manifest["custom_id_units"] == {cid_a: ["u1", "u2"]}

    # Simulate interrupted submitted state -> resume performs 0 POST.
    manifest["status"] = "submitted"
    manifests[0].write_text(json.dumps(manifest), encoding="utf-8")
    posts = 0
    resumed = NativeBatchRunner(
        cfg,
        transport=httpx.MockTransport(handler),
        work_dir=tmp_path,
        job_id="job-123",
        poll_interval_s=0.0,
    )
    assert asyncio.run(resumed.run_batch_job(items, custom_id_units={cid_a: ["u1", "u2"]})) == {
        cid_a: "ok"
    }
    assert posts == 0


def test_batch_api_reconcile_other_submitted_states_terminal_and_active(tmp_path: Path) -> None:
    cfg = AIProviderConfig(provider="gemini", model_id="gemini-2.5-flash", api_key=SecretStr("k"))
    state_dir = tmp_path / "batch_states"
    state_dir.mkdir(parents=True)
    old_manifest_path = state_dir / "job-rec.gemini.000000000000.json"
    old_manifest_path.write_text(
        json.dumps(
            {
                "version": 2,
                "job_id": "job-rec",
                "provider": "gemini",
                "batch_job_id": "batches/old-active",
                "status": "submitted",
                "items_hash": "0" * 64,
                "model_id": "gemini-2.5-flash",
            }
        ),
        encoding="utf-8",
    )

    items = [BatchJobItem(custom_id="b-0001000200030004", system_prompt="s", user_prompt="u")]
    old_state = "JOB_STATE_RUNNING"
    posts = 0
    gets: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal posts
        if req.method == "GET" and req.url.path.endswith("/batches/old-active"):
            gets.append(req.url.path)
            return httpx.Response(
                200,
                json={"name": "batches/old-active", "metadata": {"state": old_state}},
            )
        if req.method == "POST":
            posts += 1
            return httpx.Response(200, json={"name": "batches/new-ok"})
        if req.method == "GET" and req.url.path.endswith("/batches/new-ok"):
            return httpx.Response(
                200,
                json={
                    "name": "batches/new-ok",
                    "metadata": {"state": "JOB_STATE_SUCCEEDED"},
                    "response": {
                        "inlinedResponses": {
                            "inlinedResponses": [
                                {
                                    "metadata": {"key": "b-0001000200030004"},
                                    "response": {
                                        "candidates": [{"content": {"parts": [{"text": "ok"}]}}]
                                    },
                                }
                            ]
                        }
                    },
                },
            )
        return httpx.Response(404)

    runner = NativeBatchRunner(
        cfg,
        transport=httpx.MockTransport(handler),
        work_dir=tmp_path,
        job_id="job-rec",
        poll_interval_s=0.0,
    )
    with pytest.raises(TranslationBackendError, match="batches/old-active"):
        asyncio.run(runner.run_batch_job(items))
    assert posts == 0
    assert gets

    # Once old job is terminal, runner updates old manifest and proceeds to submit.
    old_state = "JOB_STATE_FAILED"
    out = asyncio.run(runner.run_batch_job(items))
    assert out == {"b-0001000200030004": "ok"}
    assert posts == 1
    updated_old = json.loads(old_manifest_path.read_text(encoding="utf-8"))
    assert updated_old["status"] == "JOB_STATE_FAILED"


def test_batch_api_caps_streaming_download_failed_and_resume_download_only(
    tmp_path: Path,
) -> None:
    from lokarpg.translators import batch_api as batch_mod

    assert batch_mod._MAX_BATCH_META_BYTES == 2 * 1024 * 1024
    assert batch_mod._MAX_GEMINI_BATCH_RESULT_BYTES == 64 * 1024 * 1024
    assert batch_mod._MAX_OPENAI_BATCH_RESULT_BYTES == 128 * 1024 * 1024
    assert batch_mod._MAX_OPENAI_JSONL_LINE_BYTES == 8 * 1024 * 1024
    assert batch_mod._MAX_BATCH_TOKEN_VALUE == 1_000_000_000

    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-4o-mini",
        base_url="https://api.openai.com/v1",
        api_key=SecretStr("sk-test"),
    )
    cid = "b-abcdef0123456789"
    items = [BatchJobItem(custom_id=cid, system_prompt="s", user_prompt="u")]

    calls: list[tuple[str, str]] = []
    dl_mode = "oversized_line"

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append((req.method, req.url.path))
        if req.method == "POST" and req.url.path.endswith("/v1/files"):
            return httpx.Response(200, json={"id": "file-in-1"})
        if req.method == "POST" and req.url.path.endswith("/v1/batches"):
            return httpx.Response(200, json={"id": "batch_dl1", "status": "in_progress"})
        if req.method == "GET" and req.url.path.endswith("/v1/batches/batch_dl1"):
            return httpx.Response(
                200,
                json={"id": "batch_dl1", "status": "completed", "output_file_id": "file-out-9"},
            )
        if req.method == "GET" and req.url.path.endswith("/v1/files/file-out-9/content"):
            if dl_mode == "oversized_line":
                return httpx.Response(200, content=b"x" * 2048)
            line = json.dumps(
                {
                    "custom_id": cid,
                    "response": {
                        "status_code": 200,
                        "body": {
                            "choices": [{"message": {"content": "halo"}}],
                            "usage": {"prompt_tokens": 0, "input_tokens": 99, "output_tokens": 12},
                        },
                    },
                }
            )
            return httpx.Response(200, content=(line + "\n").encode("utf-8"))
        return httpx.Response(404)

    runner = NativeBatchRunner(
        cfg,
        transport=httpx.MockTransport(handler),
        work_dir=tmp_path,
        job_id="job-dl",
        poll_interval_s=0.0,
    )
    with (
        patch.object(batch_mod, "_MAX_OPENAI_JSONL_LINE_BYTES", 512),
        pytest.raises(TranslationBackendError),
    ):
        asyncio.run(runner.run_batch_job(items))

    manifest_path = next((tmp_path / "batch_states").glob("job-dl.openai_compat.*.json"))
    saved = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert saved["status"] == "download_failed"
    assert saved["batch_job_id"] == "batch_dl1"
    assert saved["output_file_id"] == "file-out-9"

    # Resume from download_failed: 0 POST, 0 poll GET, directly downloads output_file_id.
    calls.clear()
    dl_mode = "ok"
    resumed = NativeBatchRunner(
        cfg,
        transport=httpx.MockTransport(handler),
        work_dir=tmp_path,
        job_id="job-dl",
        poll_interval_s=0.0,
    )
    out = asyncio.run(resumed.run_batch_job(items))
    assert out == {cid: "halo"}
    assert calls == [("GET", "/v1/files/file-out-9/content")]
    assert resumed.last_batch_usage["input_tokens"] == 0
    assert resumed.last_batch_usage["output_tokens"] == 12
    assert resumed.last_batch_status == "completed"
    assert resumed.last_missing_cids == ()


def test_batch_api_completed_partial_and_usage_token_clamping(tmp_path: Path) -> None:
    cfg = AIProviderConfig(provider="gemini", model_id="gemini-2.5-flash", api_key=SecretStr("k"))
    items = [
        BatchJobItem(custom_id="b-1", system_prompt="s", user_prompt="u1"),
        BatchJobItem(custom_id="b-2", system_prompt="s", user_prompt="u2"),
    ]

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST":
            return httpx.Response(200, json={"name": "batches/partial-1"})
        return httpx.Response(
            200,
            json={
                "name": "batches/partial-1",
                "metadata": {"state": "JOB_STATE_SUCCEEDED"},
                "response": {
                    "inlinedResponses": {
                        "inlinedResponses": [
                            {
                                "metadata": {"key": "b-1"},
                                "response": {
                                    "usageMetadata": {
                                        "promptTokenCount": 9_999_999_999,
                                        "candidatesTokenCount": 100,
                                        "thoughtsTokenCount": 25,
                                    },
                                    "candidates": [{"content": {"parts": [{"text": "ok-1"}]}}],
                                },
                            }
                        ]
                    }
                },
            },
        )

    runner = NativeBatchRunner(
        cfg,
        transport=httpx.MockTransport(handler),
        work_dir=tmp_path,
        job_id="job-partial",
        poll_interval_s=0.0,
    )
    out = asyncio.run(runner.run_batch_job(items))
    assert out == {"b-1": "ok-1"}
    assert runner.last_batch_status == "completed_partial"
    assert runner.last_missing_cids == ("b-2",)
    assert runner.last_batch_usage["input_tokens"] == 1_000_000_000
    assert runner.last_batch_usage["output_tokens"] == 125

    manifest_path = next((tmp_path / "batch_states").glob("job-partial.gemini.*.json"))
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["status"] == "completed_partial"


def test_ai_translator_batch_api_forwards_job_id_and_deterministic_cid(tmp_path: Path) -> None:
    seen_keys: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST":
            body = json.loads(req.content.decode("utf-8"))
            req_key = body["batch"]["inputConfig"]["requests"]["requests"][0]["metadata"]["key"]
            seen_keys.append(req_key)
            return httpx.Response(200, json={"name": "batches/tr-1"})
        payload = json.dumps({"id": 0, "text": "Halo kesatria!"}, ensure_ascii=False)
        return httpx.Response(
            200,
            json={
                "name": "batches/tr-1",
                "metadata": {"state": "JOB_STATE_SUCCEEDED"},
                "response": {
                    "inlinedResponses": {
                        "inlinedResponses": [
                            {
                                "metadata": {"key": seen_keys[0]},
                                "response": {
                                    "candidates": [{"content": {"parts": [{"text": payload}]}}]
                                },
                            }
                        ]
                    }
                },
            },
        )

    cfg = AIProviderConfig(
        provider="gemini",
        model_id="gemini-2.5-flash",
        api_key=SecretStr("k"),
        output_format="jsonl",
        use_batch_api=True,
    )
    tr = AITranslator(
        cfg,
        transport=httpx.MockTransport(handler),
        work_dir=tmp_path,
        job_id="job-tr-9",
        use_short_phrases=False,
    )
    res = asyncio.run(
        tr.translate_batch([TranslationItem(unit_id="u1", bucket="DIALOGUE", source_text="Hello!")])
    )
    assert res.results[0].translated_text == "Halo kesatria!"
    assert len(seen_keys) == 1
    assert re.fullmatch(r"b-[0-9a-f]{16}", seen_keys[0])
    manifest_path = next((tmp_path / "batch_states").glob("job-tr-9.gemini.*.json"))
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["custom_id_units"] == {seen_keys[0]: ["u1"]}


# ── Task 4: ai_client.py & cli.py ────────────────────────────────────────────


def test_ai_provider_config_to_safe_config_includes_use_batch_api() -> None:
    c_false = AIProviderConfig(provider="gemini", model_id="gemini-2.5-flash", use_batch_api=False)
    c_true = AIProviderConfig(provider="gemini", model_id="gemini-2.5-flash", use_batch_api=True)
    assert c_false.to_safe_config()["use_batch_api"] is False
    assert c_true.to_safe_config()["use_batch_api"] is True


def test_cli_batch_api_three_state_resume_precedence_and_translator_forwarding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parser = build_parser()
    assert parser.parse_args(["translate", "g", "--mode", "ai"]).batch_api is None
    assert parser.parse_args(["translate", "g", "--mode", "ai", "--batch-api"]).batch_api is True
    assert (
        parser.parse_args(["translate", "g", "--mode", "ai", "--no-batch-api"]).batch_api is False
    )

    game_dir = _make_mini_mz_game(tmp_path / "cli_batch")
    from lokarpg.engines.rm_json.inspector import inspect_project
    from lokarpg.engines.rm_json.parser import extract_project
    from lokarpg.translators.ai_translator import translation_items_from_parsed

    prof = inspect_project(game_dir, source_lang="en")
    parsed_items = translation_items_from_parsed(
        extract_project(prof, source_lang="en"), source_lang="en"
    )
    assert parsed_items
    db_path = game_dir / ".lokarpg" / "cache.db"

    def _seed_pending(job_id: str, *, use_batch_api: bool) -> None:
        with TranslationCache(db_path) as cache:
            cache.create_job(
                job_id,
                game_dir,
                mode="ai_cerdas",
                provider="gemini",
                model_id="gemini-2.5-flash",
                config={"mode": "ai", "source_lang": "en", "use_batch_api": use_batch_api},
                status="paused",
                total_units=len(parsed_items),
            )
            cache.register_job_units(
                job_id,
                [
                    UnitProgressRecord(
                        job_id=job_id,
                        unit_id=it.unit_id,
                        file_name=it.file_name,
                        cache_key=f"pending:{it.unit_id}",
                        status="pending",
                    )
                    for it in parsed_items
                ],
            )

    _seed_pending("job-bapi-inherit", use_batch_api=True)
    _seed_pending("job-bapi-off", use_batch_api=True)
    _seed_pending("job-bapi-on", use_batch_api=False)

    captured_calls: list[tuple[bool, Path | None, str | None]] = []

    class _FakeAITranslator:
        def __init__(self, cfg: AIProviderConfig, **kwargs: object) -> None:
            captured_calls.append(
                (cfg.use_batch_api, kwargs.get("work_dir"), kwargs.get("job_id"))  # type: ignore[arg-type]
            )
            self.config = cfg

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

        def _build_key(self, it: TranslationItem) -> str:
            return f"k:{it.unit_id}"

        async def translate_batch(
            self, items: list[TranslationItem], **_kw: object
        ) -> BatchTranslationResult:
            return BatchTranslationResult(
                results=tuple(
                    TranslatedItemResult(
                        unit_id=it.unit_id,
                        source_text=it.source_text,
                        translated_text="Halo",
                        origin="ai_cerdas",
                    )
                    for it in items
                ),
                stats={},
            )

    monkeypatch.setenv("GEMINI_API_KEY", "test-fake-key-123456")
    with (
        patch("lokarpg.translators.ai_translator.AITranslator", _FakeAITranslator),
        patch("lokarpg.translators.profiler.GameStyleProfiler.profile_project") as mock_prof,
    ):
        mock_prof.return_value = GameStyleProfile(game_title="T", genre_and_tone="Fantasy")
        # 1. Resume inherits use_batch_api=True from prev_cfg.
        args_inherit = parser.parse_args(
            [
                "translate",
                str(game_dir),
                "--resume",
                "job-bapi-inherit",
                "--no-auto-repair",
                "--quiet",
            ]
        )
        assert asyncio.run(cli_mod._run_translate_async_impl(args_inherit)) == 0
        assert captured_calls[-1] == (True, game_dir / ".lokarpg", "job-bapi-inherit")

        # 2. CLI --no-batch-api overrides prev_cfg=True.
        args_override = parser.parse_args(
            [
                "translate",
                str(game_dir),
                "--resume",
                "job-bapi-off",
                "--no-batch-api",
                "--no-auto-repair",
                "--quiet",
            ]
        )
        assert asyncio.run(cli_mod._run_translate_async_impl(args_override)) == 0
        assert captured_calls[-1] == (False, game_dir / ".lokarpg", "job-bapi-off")

        # 3. CLI --batch-api overrides prev_cfg=False.
        args_force_on = parser.parse_args(
            [
                "translate",
                str(game_dir),
                "--resume",
                "job-bapi-on",
                "--batch-api",
                "--no-auto-repair",
                "--quiet",
            ]
        )
        assert asyncio.run(cli_mod._run_translate_async_impl(args_force_on)) == 0
        assert captured_calls[-1] == (True, game_dir / ".lokarpg", "job-bapi-on")


def test_cli_source_lang_sites_and_resume_reextract_explicit_lang(tmp_path: Path) -> None:
    cli_src = (REPO_ROOT / "src" / "lokarpg" / "cli.py").read_text(encoding="utf-8")
    assert 'extract_project(profile, source_lang="auto")' not in cli_src
    assert 'extract_project(project_profile, source_lang="auto")' not in cli_src
    assert 'extract_project(_cached_project_profile, source_lang="auto")' not in cli_src

    game_dir = _make_mini_mz_game(tmp_path / "cli_reextract")
    db_path = game_dir / ".lokarpg" / "cache.db"
    with TranslationCache(db_path) as cache:
        cache.create_job(
            "job-ja",
            game_dir,
            mode="free_html",
            provider="google_free",
            model_id="gtx",
            config={"mode": "free", "source_lang": "ja"},
            status="paused",
            total_units=0,
        )

    extract_langs: list[str] = []
    import lokarpg.engines.rm_json.parser as parser_mod

    orig_extract = parser_mod.extract_project

    def _spy_extract(profile: object, *, source_lang: str = "en", **kw: object) -> object:
        extract_langs.append(source_lang)
        return orig_extract(profile, source_lang=source_lang, **kw)  # type: ignore[arg-type]

    parser = build_parser()
    args = parser.parse_args(["translate", str(game_dir), "--resume", "job-ja", "--yes", "--quiet"])
    args._source_explicit = False
    with patch("lokarpg.engines.rm_json.parser.extract_project", side_effect=_spy_extract):
        rc = asyncio.run(cli_mod._run_translate_async_impl(args))
    assert rc == 0
    assert extract_langs == ["auto", "ja"]


def test_cli_translate_layout_profile_and_save_safe_noop_warning(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    game_dir = _make_mini_mz_game(tmp_path / "cli_noop")
    parser = build_parser()
    args = parser.parse_args(
        [
            "translate",
            str(game_dir),
            "--mode",
            "free",
            "--layout-profile",
            "joiplay-safe",
            "--save-safe",
            "--quiet",
        ]
    )

    class _FakeFree:
        provider_name = "google_free"
        model_id = "gtx"

        def __init__(self, **_kw: object) -> None:
            pass

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

        def _build_key(self, it: TranslationItem, _mode: str = "free_html") -> str:
            return f"fk:{it.unit_id}"

        async def translate_batch(
            self, items: list[TranslationItem], **_kw: object
        ) -> BatchTranslationResult:
            return BatchTranslationResult(
                results=tuple(
                    TranslatedItemResult(
                        unit_id=it.unit_id,
                        source_text=it.source_text,
                        translated_text="Halo",
                        origin="draft_mt",
                    )
                    for it in items
                ),
                stats={},
            )

    with patch("lokarpg.translators.free_google.FreeGoogleTranslator", _FakeFree):
        assert asyncio.run(cli_mod._run_translate_async_impl(args)) == 0
    err = capsys.readouterr().err
    assert "lokarpg export" in err


def test_cli_run_free_lane_cancel_propagation_and_non_cancel_quarantine(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    game_dir = _make_mini_mz_game(tmp_path / "cli_hybrid")
    # Add a UI_MENU entry via Actors.json so hybrid sends one item to free lane and one to AI lane.
    (game_dir / "data" / "Actors.json").write_text(
        json.dumps([None, {"id": 1, "name": "New Game", "nickname": "", "profile": ""}]),
        encoding="utf-8",
    )
    parser = build_parser()
    monkeypatch.setenv("GEMINI_API_KEY", "test-fake-key-123456")

    class _FailFree:
        provider_name = "google_free"
        model_id = "gtx"

        def __init__(self, **_kw: object) -> None:
            pass

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

        def _build_key(self, it: TranslationItem, _mode: str = "free_html") -> str:
            return f"fk:{it.unit_id}"

        async def translate_batch(self, items: list[TranslationItem], **_kw: object) -> object:
            raise RuntimeError("free backend boom")

    class _OkAI:
        def __init__(self, cfg: AIProviderConfig, **_kw: object) -> None:
            self.config = cfg

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

        def _build_key(self, it: TranslationItem) -> str:
            return f"ak:{it.unit_id}"

        async def translate_batch(
            self, items: list[TranslationItem], **_kw: object
        ) -> BatchTranslationResult:
            return BatchTranslationResult(
                results=tuple(
                    TranslatedItemResult(
                        unit_id=it.unit_id,
                        source_text=it.source_text,
                        translated_text="Halo pahlawan!",
                        origin="ai_cerdas",
                    )
                    for it in items
                ),
                stats={},
            )

    args = parser.parse_args(
        ["translate", str(game_dir), "--mode", "hybrid", "--no-auto-repair", "--quiet"]
    )
    with (
        patch("lokarpg.translators.free_google.FreeGoogleTranslator", _FailFree),
        patch("lokarpg.translators.ai_translator.AITranslator", _OkAI),
        patch("lokarpg.translators.profiler.GameStyleProfiler.profile_project") as mock_prof,
    ):
        mock_prof.return_value = GameStyleProfile(game_title="T", genre_and_tone="Fantasy")
        assert asyncio.run(cli_mod._run_translate_async_impl(args)) == 0

    with TranslationCache(game_dir / ".lokarpg" / "cache.db") as cache:
        latest = cache.get_latest_job_for_project(game_dir)
        assert latest is not None
        rows = cache.list_job_progress(latest.job_id)
        assert any(
            r.status == "quarantined" and "free_lane_error" in (r.error_detail or "") for r in rows
        )
        assert any(r.status == "translated" for r in rows)

    # Cancelled event in hybrid lane propagates CancelledError -> KeyboardInterrupt in CLI.
    ev = asyncio.Event()
    ev.set()
    args_cancel = parser.parse_args(
        ["translate", str(game_dir), "--mode", "hybrid", "--no-auto-repair", "--quiet"]
    )
    with (
        patch("lokarpg.translators.free_google.FreeGoogleTranslator", _FailFree),
        patch("lokarpg.translators.ai_translator.AITranslator", _OkAI),
        patch("lokarpg.translators.profiler.GameStyleProfiler.profile_project") as mock_prof,
        pytest.raises(KeyboardInterrupt),
    ):
        mock_prof.return_value = GameStyleProfile(game_title="T", genre_and_tone="Fantasy")
        asyncio.run(cli_mod._run_translate_async_impl(args_cancel, cancel_event=ev))


def test_cli_export_glossary_template_with_po_does_not_exit_early(tmp_path: Path) -> None:
    game_dir = _make_mini_mz_game(tmp_path / "cli_po")
    tpl_path = tmp_path / "out_tpl.yaml"
    po_path = tmp_path / "out.po"
    args = SimpleNamespace(
        game_dir=str(game_dir),
        db=None,
        profile=None,
        qa_rules=None,
        export_glossary_template=str(tpl_path),
        source="en",
        zip=None,
        delta=None,
        xlsx=None,
        report=None,
        mtool=None,
        po=str(po_path),
        font=None,
        force_fallback_font=True,
        layout_profile="default",
        save_safe=False,
        collapsed_review=False,
        no_color=True,
        quiet=True,
        verbose=False,
        no_progress=True,
    )
    assert cli_mod._cmd_export(args) == 0  # type: ignore[arg-type]
    assert tpl_path.is_file()
    assert po_path.is_file()


# ── Task 5: mcp_server.py ────────────────────────────────────────────────────


def test_mcp_load_style_profile_readonly_missing_empty_corrupt_and_alias(tmp_path: Path) -> None:
    game_dir = _make_mini_mz_game(tmp_path / "mcp_prof")
    assert _load_style_profile_readonly(game_dir) is None

    prof_path = game_dir / ".lokarpg" / "style_profile.yaml"
    prof_path.parent.mkdir(parents=True, exist_ok=True)
    prof_path.write_text("   \n\t\n", encoding="utf-8")
    assert _load_style_profile_readonly(game_dir) is None

    # Valid profile parses cleanly.
    GameStyleProfile(
        game_title="BatchATest",
        genre_and_tone="Fantasy",
        glossary={"Dragon": GlossaryTerm(source="Dragon", target="Naga", category="Lore")},
    ).save_yaml(prof_path)
    loaded = _load_style_profile_readonly(game_dir)
    assert loaded is not None and "Dragon" in loaded.glossary

    # Malformed YAML, non-mapping root, and YAML alias bomb all raise ValueError.
    for bad_yaml in (
        "game_title: [unterminated",
        "- just\n- a\n- list\n",
        "a: &a [1, 2]\nb: *a\n",
    ):
        prof_path.write_text(bad_yaml, encoding="utf-8")
        with pytest.raises(ValueError, match="style_profile.yaml"):
            _load_style_profile_readonly(game_dir)


def test_mcp_scroll_bucket_model_id_bounds_and_text_char_limit(tmp_path: Path) -> None:
    game_dir = _make_mini_mz_game(tmp_path / "mcp_scroll", with_scroll=True)
    units = mcp_list_units(str(game_dir), bucket="SCROLL")
    assert units["total"] >= 1
    assert all(u["bucket"] == "SCROLL" for u in units["units"])

    qa_scroll = mcp_check_qa_unit("Long ago.", "Dahulu kala.", bucket="SCROLL", source_lang="en")
    assert qa_scroll["valid"] is True

    # Max text chars = 65_536 passes; 65_537 rejected.
    ok_text = "a" * 65_536
    assert mcp_check_qa_unit(ok_text, ok_text, bucket="SCROLL", source_lang="en")["valid"] is True
    with pytest.raises(ValueError, match="65536|65_536|length"):
        mcp_check_qa_unit("a" * 65_537, "ok", bucket="SCROLL", source_lang="en")
    with pytest.raises(ValueError, match="65536|65_536|length"):
        mcp_check_qa_unit("ok", "a" * 65_537, bucket="SCROLL", source_lang="en")

    # model_id stripped; blank/whitespace or >256 chars rejected.
    est = mcp_estimate_cost(str(game_dir), provider="gemini", model_id="  gemini-2.5-flash  ")
    assert est["model_id"] == "gemini-2.5-flash"
    with pytest.raises(ValueError, match="model_id"):
        mcp_estimate_cost(str(game_dir), provider="gemini", model_id="   ")
    with pytest.raises(ValueError, match="model_id"):
        mcp_estimate_cost(str(game_dir), provider="gemini", model_id="m" * 257)
