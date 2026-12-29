"""Consolidated CI workflow, packaging, Renovate, and verify_dist_assets contract tests."""

from __future__ import annotations

import importlib.util
import io
import json
import re
import tarfile
import tomllib
import zipfile
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
PYPROJECT = REPO_ROOT / "pyproject.toml"
VERIFY_SCRIPT = REPO_ROOT / "scripts" / "verify_dist_assets.py"

SHA_PIN_RE = re.compile(r"^[^/\s]+/[^@\s]+@[0-9a-f]{40}$")


def _workflow_triggers(doc: dict) -> dict:
    return doc[True] if True in doc else doc["on"]


def _load_verify_script():
    spec = importlib.util.spec_from_file_location("verify_dist_assets", VERIFY_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _build_fake_dist(dist_dir: Path, assets: tuple[str, ...]) -> None:
    dist_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dist_dir / "lokarpg-0.4.6-py3-none-any.whl", "w") as zf:
        for asset in assets:
            zf.writestr(asset, b"ok")
    with tarfile.open(dist_dir / "lokarpg-0.4.6.tar.gz", "w:gz") as tf:
        for asset in assets:
            data = b"ok"
            info = tarfile.TarInfo(name=f"lokarpg-0.4.6/src/{asset}")
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))


def _build_fake_installed_pkg(pkg_root: Path, assets: tuple[str, ...]) -> None:
    for asset in assets:
        rel = asset.removeprefix("lokarpg/")
        target = pkg_root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"ok")


def test_verify_dist_assets_dist_mode_accepts_complete_and_rejects_missing(tmp_path: Path) -> None:
    mod = _load_verify_script()
    assert len(mod.REQUIRED_ASSETS) == 22

    good_dir = tmp_path / "good"
    _build_fake_dist(good_dir, mod.REQUIRED_ASSETS)
    assert mod.main([str(good_dir)]) == 0

    bad_dir = tmp_path / "bad"
    _build_fake_dist(bad_dir, mod.REQUIRED_ASSETS[:-1])
    with pytest.raises(SystemExit, match="Wheel is missing required package data"):
        mod.verify_dist_dir(bad_dir)


def test_verify_dist_assets_installed_mode_accepts_complete_and_rejects_missing(
    tmp_path: Path,
) -> None:
    mod = _load_verify_script()

    # Live installed editable package in this environment contains all 22 required assets.
    assert mod.main(["--installed"]) == 0

    good_pkg = tmp_path / "good_pkg"
    _build_fake_installed_pkg(good_pkg, mod.REQUIRED_ASSETS)
    assert mod.find_missing_installed_assets(good_pkg) == []
    mod.verify_installed_assets(good_pkg)

    bad_pkg = tmp_path / "bad_pkg"
    _build_fake_installed_pkg(bad_pkg, mod.REQUIRED_ASSETS[:-1])
    missing = mod.find_missing_installed_assets(bad_pkg)
    assert missing == [mod.REQUIRED_ASSETS[-1]]
    with pytest.raises(SystemExit, match="Installed package is missing required package data"):
        mod.verify_installed_assets(bad_pkg)


def test_all_github_workflows_valid_yaml_and_sha40_pinned() -> None:
    workflow_files = sorted(WORKFLOWS_DIR.glob("*.yml"))
    assert workflow_files, "Expected GitHub Actions workflow files"

    for wf in workflow_files:
        text = wf.read_text(encoding="utf-8")
        loaded = yaml.safe_load(text)
        assert isinstance(loaded, dict), f"Workflow {wf.name} must parse to a YAML mapping"

        for match in re.finditer(r"^\s*-?\s*uses:\s*([^\s#]+)", text, re.MULTILINE):
            ref = match.group(1)
            if ref.startswith("./"):
                continue
            assert SHA_PIN_RE.match(ref), f"Unpinned action in {wf.name}: {ref}"


def test_pyproject_dev_deps_pytest_options_and_metadata_contracts() -> None:
    pyproject_text = PYPROJECT.read_text(encoding="utf-8")
    data = tomllib.loads(pyproject_text)
    project = data["project"]

    assert "Programming Language :: Python :: 3.14" in project["classifiers"]
    assert "lingua-language-detector>=2.0" in project["dependencies"]
    assert "pillow>=13.0.0" in project["dependencies"]
    assert "python-multipart>=0.0.31" in project["dependencies"]
    assert "CVE-2026-137940" in pyproject_text
    assert "Brotli" in pyproject_text or "CVE-2026-111497" not in pyproject_text

    dev_deps = project["optional-dependencies"]["dev"]
    for required_dep in (
        "pytest>=8.0",
        "pytest-xdist>=3.6",
        "pytest-timeout>=2.3",
        "ruff>=0.17.1,<0.18",
    ):
        assert required_dep in dev_deps

    pytest_opts = data["tool"]["pytest"]["ini_options"]
    assert "--strict-markers" in pytest_opts["addopts"]
    assert "--strict-config" in pytest_opts["addopts"]
    marker_names = {entry.split(":", 1)[0].strip() for entry in pytest_opts["markers"]}
    assert {"slow", "node", "real_pacing"}.issubset(marker_names)

    assert "E501" in data["tool"]["ruff"]["lint"]["extend-select"]


def test_ci_workflow_split_jobs_concurrency_matrix_and_smoke() -> None:
    ci_text = (WORKFLOWS_DIR / "ci.yml").read_text(encoding="utf-8")
    ci = yaml.safe_load(ci_text)
    jobs = ci["jobs"]

    assert ci["concurrency"]["cancel-in-progress"] == "${{ github.ref != 'refs/heads/main' }}"
    assert "--upgrade pip" not in ci_text
    assert "--ignore-vuln CVE-2026-137940" in ci_text

    # Dedicated fast lint-and-js job on a single runner.
    lint_job = jobs["lint-and-js"]
    assert lint_job["runs-on"] == "ubuntu-latest"
    assert lint_job["timeout-minutes"] == 10
    lint_py = next(
        s for s in lint_job["steps"] if str(s.get("uses", "")).startswith("actions/setup-python@")
    )
    assert str(lint_py["with"]["python-version"]) == "3.12"
    assert lint_py["with"].get("cache") == "pip"
    assert any(str(s.get("uses", "")).startswith("actions/setup-node@") for s in lint_job["steps"])
    lint_runs = "\n".join(str(s.get("run", "")) for s in lint_job["steps"])
    for cmd in (
        'pip install -e ".[dev,mcp,bench]"',
        "ruff check .",
        "ruff format --check .",
        "node --check src/lokarpg/web/static/app.js",
        "node --check src/lokarpg/web/static/editor.js",
        "pytest -m node -q",
    ):
        assert cmd in lint_runs

    # Matrix job keeps ID `test-and-lint` (OS x Python 3.11-3.14) and runs xdist without Node.
    matrix_job = jobs["test-and-lint"]
    matrix = matrix_job["strategy"]["matrix"]
    assert matrix["os"] == ["ubuntu-latest", "windows-latest"]
    assert ["3.11", "3.12", "3.13", "3.14"] == [str(v) for v in matrix["python-version"]]
    matrix_py = next(
        s for s in matrix_job["steps"] if str(s.get("uses", "")).startswith("actions/setup-python@")
    )
    assert matrix_py["with"].get("cache") == "pip"
    assert not any(
        str(s.get("uses", "")).startswith("actions/setup-node@") for s in matrix_job["steps"]
    )
    matrix_runs = "\n".join(str(s.get("run", "")) for s in matrix_job["steps"])
    assert "ruff " not in matrix_runs
    assert "node --check" not in matrix_runs
    assert 'pytest -n auto --dist worksteal -m "not node" -q' in matrix_runs

    # Packaging job validates dist archives and installed wheel via single-source script.
    pkg_runs = "\n".join(str(s.get("run", "")) for s in jobs["packaging-and-audit"]["steps"])
    assert "python scripts/verify_dist_assets.py dist" in pkg_runs
    assert "scripts/verify_dist_assets.py --installed" in pkg_runs
    assert "from lokarpg import _paths" not in pkg_runs

    # Non-blocking Python 3.15 smoke job.
    smoke = jobs["python-315-smoke"]
    assert smoke.get("continue-on-error") is True
    assert smoke.get("timeout-minutes") == 15
    assert any(step.get("continue-on-error") is True for step in smoke.get("steps", []))
    smoke_py = next(
        s for s in smoke["steps"] if str(s.get("uses", "")).startswith("actions/setup-python@")
    )
    assert str(smoke_py["with"]["python-version"]) == "3.15"
    assert smoke_py["with"].get("allow-prereleases") is True
    assert smoke_py["with"].get("cache") == "pip"
    smoke_runs = "\n".join(str(s.get("run", "")) for s in smoke["steps"])
    assert '-m "not node"' in smoke_runs


def test_autofix_workflow_concurrency_cache_and_ruff_sync_with_pyproject() -> None:
    autofix_text = (WORKFLOWS_DIR / "autofix.yml").read_text(encoding="utf-8")
    autofix = yaml.safe_load(autofix_text)

    assert autofix["concurrency"]["group"] == "autofix-${{ github.ref }}"
    assert autofix["concurrency"]["cancel-in-progress"] is True
    assert '"3.13"' in autofix_text
    assert '"3.15"' not in autofix_text

    py_step = next(
        s
        for s in autofix["jobs"]["autofix"]["steps"]
        if str(s.get("uses", "")).startswith("actions/setup-python@")
    )
    assert py_step["with"].get("cache") == "pip"

    pyproject = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    dev_deps = pyproject["project"]["optional-dependencies"]["dev"]
    ruff_spec = next(dep for dep in dev_deps if dep.startswith("ruff"))
    assert f'pip install "{ruff_spec}"' in autofix_text


def test_publish_and_release_please_pep740_contracts() -> None:
    rp_text = (WORKFLOWS_DIR / "release-please.yml").read_text(encoding="utf-8")
    rp = yaml.safe_load(rp_text)
    assert "publish" not in rp["jobs"], (
        "release-please.yml must not invoke publish.yml via workflow_call (PEP 740)"
    )
    assert "workflow_call" not in rp_text
    assert "./.github/workflows/publish.yml" not in rp_text
    assert "${{ secrets.RELEASE_PLEASE_TOKEN || secrets.GITHUB_TOKEN }}" in rp_text
    assert "::warning::" in rp_text
    assert "RELEASE_PLEASE_TOKEN" in (REPO_ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")

    rp_step = next(
        s
        for s in rp["jobs"]["release-please"]["steps"]
        if "googleapis/release-please-action@" in str(s.get("uses", ""))
    )
    assert (
        rp_step["with"].get("token")
        == "${{ secrets.RELEASE_PLEASE_TOKEN || secrets.GITHUB_TOKEN }}"
    )

    pub_text = (WORKFLOWS_DIR / "publish.yml").read_text(encoding="utf-8")
    assert "github.event_name == 'workflow_call'" not in pub_text
    assert 'event_name == "workflow_call"' not in pub_text
    assert "--upgrade pip" not in pub_text
    assert "--ignore-vuln CVE-2026-137940" in pub_text
    assert "$ErrorActionPreference = 'Stop'" in pub_text
    assert "$PSNativeCommandUseErrorActionPreference = $true" in pub_text

    pub = yaml.safe_load(pub_text)
    triggers = _workflow_triggers(pub)
    assert "workflow_call" not in triggers
    assert triggers.get("release", {}).get("types") == ["published"]
    assert "workflow_dispatch" in triggers

    jobs = pub["jobs"]
    assert {"pre-publish-gate", "build", "windows-wheel-smoke", "pypi-publish"}.issubset(jobs)

    gate_runs = "\n".join(str(s.get("run", "")) for s in jobs["pre-publish-gate"]["steps"])
    for cmd in (
        "pytest -q",
        "ruff check .",
        "ruff format --check .",
        "node --check src/lokarpg/web/static/app.js",
        "node --check src/lokarpg/web/static/editor.js",
    ):
        assert cmd in gate_runs

    build_steps = jobs["build"]["steps"]
    assert build_steps[0]["with"]["ref"] == "${{ github.ref }}"
    build_py = next(
        s for s in build_steps if str(s.get("uses", "")).startswith("actions/setup-python@")
    )
    assert build_py["with"].get("cache") == "pip"
    verify_if = build_steps[2]["if"]
    assert "github.event_name == 'release'" in verify_if
    assert "startsWith(github.ref, 'refs/tags/')" in verify_if

    build_runs = "\n".join(str(s.get("run", "")) for s in build_steps)
    for token in (
        "python -m build",
        "twine check --strict",
        "python scripts/verify_dist_assets.py dist",
        "scripts/verify_dist_assets.py --installed",
        "pip-audit",
    ):
        assert token in build_runs
    assert "from lokarpg import _paths" not in build_runs

    win_job = jobs["windows-wheel-smoke"]
    assert win_job["runs-on"] == "windows-latest"
    win_py = next(
        s for s in win_job["steps"] if str(s.get("uses", "")).startswith("actions/setup-python@")
    )
    assert win_py["with"].get("cache") == "pip"
    win_runs = "\n".join(str(s.get("run", "")) for s in win_job["steps"])
    assert "scripts/verify_dist_assets.py --installed" in win_runs

    pypi_job = jobs["pypi-publish"]
    assert set(pypi_job["needs"]) == {
        "pre-publish-gate",
        "build",
        "windows-wheel-smoke",
        "windows-portable-build",
    }
    pypi_if = str(pypi_job.get("if", ""))
    assert "github.event_name == 'release' && !github.event.release.prerelease" in pypi_if
    assert "startsWith(github.ref, 'refs/tags/v')" in pypi_if
    assert "github.event_name == 'workflow_dispatch'" in pypi_if


def test_renovate_caps_github_actions_python_below_3_15() -> None:
    renovate_path = REPO_ROOT / "renovate.json"
    cfg = json.loads(renovate_path.read_text(encoding="utf-8"))
    rules = cfg.get("packageRules", [])
    assert isinstance(rules, list) and rules, "Expected packageRules in renovate.json"

    matched = [
        rule
        for rule in rules
        if isinstance(rule, dict)
        and "github-actions" in (rule.get("matchManagers") or [])
        and "python-version" in (rule.get("matchDatasources") or [])
        and "python" in (rule.get("matchDepNames") or [])
        and rule.get("allowedVersions") == "<3.15"
    ]
    assert matched, (
        "Expected a Renovate packageRule capping github-actions python to allowedVersions='<3.15'"
    )
    assert "helpers:pinGitHubActionDigests" in (cfg.get("extends") or [])
    grouped = [
        rule
        for rule in rules
        if isinstance(rule, dict)
        and "github-actions" in (rule.get("matchManagers") or [])
        and rule.get("groupName") == "github-actions"
    ]
    assert grouped, "Expected a Renovate packageRule grouping github-actions updates"


def test_wave1_v048_timeout_permissions_pillow_sbom_and_supply_chain_workflows() -> None:
    # 1. pytest-timeout configuration in pyproject.toml.
    pyproject = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    pytest_opts = pyproject["tool"]["pytest"]["ini_options"]
    assert pytest_opts.get("timeout") == 60
    assert pytest_opts.get("timeout_method") == "thread"

    # 2. release-please.yml top-level contents: read and job-level write permissions.
    rp_text = (WORKFLOWS_DIR / "release-please.yml").read_text(encoding="utf-8")
    rp = yaml.safe_load(rp_text)
    assert rp.get("permissions") == {"contents": "read"}
    rp_job_perms = rp["jobs"]["release-please"].get("permissions")
    assert rp_job_perms == {"contents": "write", "pull-requests": "write"}

    # 3. Pillow CVE-2026-137940 comment parity across ci.yml and publish.yml.
    ci_text = (WORKFLOWS_DIR / "ci.yml").read_text(encoding="utf-8")
    pub_text = (WORKFLOWS_DIR / "publish.yml").read_text(encoding="utf-8")
    assert "(>=13.1.0)" in ci_text
    assert "(>13.1.0)" not in ci_text
    assert "(>=13.1.0)" in pub_text
    assert "(>13.1.0)" not in pub_text
    assert "# renovate: ignore" in ci_text

    # 4. publish.yml reproducible build, CycloneDX SBOM, and separate attest-build job.
    pub = yaml.safe_load(pub_text)
    build_runs = "\n".join(str(s.get("run", "")) for s in pub["jobs"]["build"]["steps"])
    assert "SOURCE_DATE_EPOCH=" in build_runs
    assert "git log -1 --pretty=%ct" in build_runs
    assert "cyclonedx-bom" in build_runs
    assert (
        "cyclonedx-py requirements /tmp/wheel-reqs.txt --spec-version 1.6 "
        "--output-format JSON --output-file sbom.cdx.json --output-reproducible"
    ) in build_runs

    upload_steps = [
        s
        for s in pub["jobs"]["build"]["steps"]
        if str(s.get("uses", "")).startswith("actions/upload-artifact@")
    ]
    assert any(
        s.get("with", {}).get("name") == "sbom" and s.get("with", {}).get("path") == "sbom.cdx.json"
        for s in upload_steps
    )
    assert any(
        s.get("with", {}).get("name") == "dist" and s.get("with", {}).get("path") == "dist/"
        for s in upload_steps
    )

    attest_job = pub["jobs"]["attest-build"]
    assert set(attest_job["needs"]) == {"pre-publish-gate", "build"}
    assert attest_job["runs-on"] == "ubuntu-latest"
    assert attest_job["permissions"] == {
        "attestations": "write",
        "id-token": "write",
        "contents": "read",
    }
    attest_step = next(
        s
        for s in attest_job["steps"]
        if str(s.get("uses", "")).startswith(
            "actions/attest@1e69f48acb82d1966a394da916b4c1698aa569d6"
        )
    )
    assert attest_step["with"]["subject-path"] == "dist/*"
    assert attest_step["with"]["sbom-path"] == "sbom/sbom.cdx.json"

    # Existing pypi-publish contract must remain untouched.
    assert pub["jobs"]["pypi-publish"]["permissions"] == {
        "id-token": "write",
        "contents": "read",
    }
    assert set(pub["jobs"]["pypi-publish"]["needs"]) == {
        "pre-publish-gate",
        "build",
        "windows-wheel-smoke",
        "windows-portable-build",
    }

    # 5. codeql.yml and scorecard.yml exist, valid YAML, pinned SHA-40, least privilege.
    codeql_path = WORKFLOWS_DIR / "codeql.yml"
    scorecard_path = WORKFLOWS_DIR / "scorecard.yml"
    assert codeql_path.is_file()
    assert scorecard_path.is_file()

    codeql_text = codeql_path.read_text(encoding="utf-8")
    codeql = yaml.safe_load(codeql_text)
    assert codeql["permissions"] == {"contents": "read"}
    assert codeql["concurrency"]["cancel-in-progress"] == "${{ github.ref != 'refs/heads/main' }}"
    cql_triggers = _workflow_triggers(codeql)
    assert cql_triggers["push"]["branches"] == ["main"]
    assert cql_triggers["pull_request"]["branches"] == ["main"]
    assert cql_triggers["schedule"] == [{"cron": "30 1 * * 1"}]
    cql_job = codeql["jobs"]["analyze"]
    assert cql_job["runs-on"] == "ubuntu-latest"
    assert cql_job["timeout-minutes"] == 30
    assert cql_job["strategy"]["fail-fast"] is False
    assert cql_job["strategy"]["matrix"]["language"] == ["python", "javascript-typescript"]
    assert cql_job["permissions"] == {
        "security-events": "write",
        "actions": "read",
        "contents": "read",
    }
    assert "github/codeql-action/init@536ab0cf61cdc964bbc218ac93b5274e7c297b2c" in codeql_text
    assert "github/codeql-action/analyze@536ab0cf61cdc964bbc218ac93b5274e7c297b2c" in codeql_text

    sc_text = scorecard_path.read_text(encoding="utf-8")
    sc = yaml.safe_load(sc_text)
    assert sc["permissions"] == {"contents": "read"}
    sc_triggers = _workflow_triggers(sc)
    assert "branch_protection_rule" in sc_triggers
    assert sc_triggers["push"]["branches"] == ["main"]
    assert sc_triggers["schedule"] == [{"cron": "45 1 * * 1"}]
    sc_job = sc["jobs"]["analysis"]
    assert sc_job["runs-on"] == "ubuntu-latest"
    assert sc_job["timeout-minutes"] == 15
    assert sc_job["permissions"] == {
        "security-events": "write",
        "id-token": "write",
        "contents": "read",
    }
    assert "ossf/scorecard-action@23f22cd43608bae7a1f1fa2603d7314dee9538a5" in sc_text
    assert "github/codeql-action/upload-sarif@536ab0cf61cdc964bbc218ac93b5274e7c297b2c" in sc_text
