"""Wave 4D TDD tests: PEP 740 release/publish workflows, Python 3.15 smoke, Ruff & run.bat floor."""

from __future__ import annotations

import re
import subprocess
import sys
import tomllib
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"


def _workflow_triggers(doc: dict) -> dict:
    return doc[True] if True in doc else doc["on"]


def test_w4d_release_please_no_workflow_call_and_supports_release_token() -> None:
    rp_text = (WORKFLOWS / "release-please.yml").read_text(encoding="utf-8")
    rp = yaml.safe_load(rp_text)
    assert "publish" not in rp["jobs"], (
        "release-please.yml must not invoke publish.yml via workflow_call (PEP 740)"
    )
    assert "workflow_call" not in rp_text
    assert "./.github/workflows/publish.yml" not in rp_text

    steps = rp["jobs"]["release-please"]["steps"]
    rp_step = next(
        s for s in steps if "googleapis/release-please-action@" in str(s.get("uses", ""))
    )
    assert (
        rp_step["with"].get("token")
        == "${{ secrets.RELEASE_PLEASE_TOKEN || secrets.GITHUB_TOKEN }}"
    )


def test_w4d_publish_workflow_pep740_gates_and_windows_wheel_smoke() -> None:
    pub_text = (WORKFLOWS / "publish.yml").read_text(encoding="utf-8")
    pub = yaml.safe_load(pub_text)
    triggers = _workflow_triggers(pub)
    assert "workflow_call" not in triggers
    assert triggers.get("release", {}).get("types") == ["published"]
    assert "workflow_dispatch" in triggers

    jobs = pub["jobs"]
    assert "pre-publish-gate" in jobs
    assert "build" in jobs
    assert "windows-wheel-smoke" in jobs
    assert "pypi-publish" in jobs

    gate_text = yaml.safe_dump(jobs["pre-publish-gate"])
    for cmd in (
        "pytest -q",
        "ruff check .",
        "ruff format --check .",
        "node --check src/lokarpg/web/static/app.js",
        "node --check src/lokarpg/web/static/editor.js",
    ):
        assert cmd in gate_text

    build_text = yaml.safe_dump(jobs["build"])
    for token in (
        "python -m build",
        "twine check --strict",
        "verify_dist_assets.py",
        "pip-audit",
    ):
        assert token in build_text

    win_job = jobs["windows-wheel-smoke"]
    assert win_job["runs-on"] == "windows-latest"

    pypi_job = jobs["pypi-publish"]
    assert set(pypi_job["needs"]) == {"pre-publish-gate", "build", "windows-wheel-smoke"}
    assert "startsWith(github.ref, 'refs/tags/v')" in str(pypi_job.get("if", ""))

    # Every external action reference must remain SHA-40 pinned
    sha_pin_re = re.compile(r"^[^/\s]+/[^@\s]+@[0-9a-f]{40}$")
    for match in re.finditer(r"^\s*-?\s*uses:\s*([^\s#]+)", pub_text, re.MULTILINE):
        ref = match.group(1)
        assert sha_pin_re.match(ref), f"Unpinned action in publish.yml: {ref}"


def test_w4d_ci_has_non_blocking_python_315_smoke() -> None:
    ci = yaml.safe_load((WORKFLOWS / "ci.yml").read_text(encoding="utf-8"))
    job = ci["jobs"].get("python-315-smoke")
    assert isinstance(job, dict)
    assert job.get("continue-on-error") is True
    assert job.get("timeout-minutes") == 15
    py_step = next(
        s for s in job["steps"] if str(s.get("uses", "")).startswith("actions/setup-python@")
    )
    assert str(py_step["with"]["python-version"]) == "3.15"
    assert py_step["with"].get("allow-prereleases") is True


def test_w4d_ruff_version_aligned_between_autofix_and_pyproject() -> None:
    autofix_text = (WORKFLOWS / "autofix.yml").read_text(encoding="utf-8")
    m = re.search(r"ruff==(\d+\.\d+\.\d+)", autofix_text)
    assert m is not None
    pinned = m.group(1)
    major_minor = ".".join(pinned.split(".")[:2])
    next_minor = f"{pinned.split('.')[0]}.{int(pinned.split('.')[1]) + 1}"

    pyproject_text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    data = tomllib.loads(pyproject_text)
    dev_deps = data["project"]["optional-dependencies"]["dev"]
    assert any(
        dep == f"ruff>={pinned},<{next_minor}" or dep.startswith(f"ruff>={major_minor}")
        for dep in dev_deps
    ), f"Expected pyproject.toml dev ruff floor aligned with autofix ruff=={pinned}, got {dev_deps}"
    assert "pillow>=13.0.0" in data["project"]["dependencies"]
    assert "CVE-2026-137940" in pyproject_text


def test_w4d_run_bat_checks_security_floors_without_packaging() -> None:
    run_bat = (ROOT / "run.bat").read_text(encoding="utf-8")
    assert all(ord(ch) <= 0x7E or ch in "\r\n" for ch in run_bat)
    assert "starlette" in run_bat and "(0,49,1)" in run_bat.replace(" ", "")
    assert "python-multipart" in run_bat and "(0,0,31)" in run_bat.replace(" ", "")
    assert "pillow" in run_bat and "(13,0,0)" in run_bat.replace(" ", "")
    assert "importlib.metadata" in run_bat
    assert "packaging" not in run_bat
    assert ":upgrade_deps" in run_bat
    assert "pip install --upgrade -e ." in run_bat

    # Execute the exact security-floor python snippet in the current venv to verify exit code 0.
    floor_line = next(
        line
        for line in run_bat.splitlines()
        if "starlette" in line and "importlib.metadata" in line
    )
    m = re.search(r'-c\s+"([^"]+)"', floor_line)
    assert m is not None
    proc = subprocess.run(
        [sys.executable, "-c", m.group(1)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_w5d_publish_release_cve_comment_and_run_bat_edge_cases() -> None:
    pub_text = (WORKFLOWS / "publish.yml").read_text(encoding="utf-8")
    assert "$ErrorActionPreference = 'Stop'" in pub_text
    assert "$PSNativeCommandUseErrorActionPreference = $true" in pub_text

    rp_text = (WORKFLOWS / "release-please.yml").read_text(encoding="utf-8")
    assert "${{ secrets.RELEASE_PLEASE_TOKEN || secrets.GITHUB_TOKEN }}" in rp_text
    assert "::warning::" in rp_text
    assert "RELEASE_PLEASE_TOKEN" in (ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")

    pyproject_text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert "CVE-2026-137940" in pyproject_text
    assert "Brotli" in pyproject_text or "CVE-2026-111497" not in pyproject_text

    run_bat = (ROOT / "run.bat").read_text(encoding="utf-8")
    # Existing .venv\Scripts\python.exe must be checked before global python / py -3 lookup.
    assert run_bat.index('if exist ".venv\\Scripts\\python.exe"') < run_bat.index('set "PY_CMD="')
    # Upgrade deps warns & continues offline if core imports already succeeded.
    upgrade_block = run_bat[run_bat.index("\n:upgrade_deps") : run_bat.index("\n:refresh_meta")]
    assert "goto :install_failed" not in upgrade_block
    assert "PERINGATAN" in upgrade_block

    # Security floor snippet rejects 13.0.0a1, accepts 13.0, and catches PackageNotFoundError.
    floor_line = next(
        line
        for line in run_bat.splitlines()
        if "starlette" in line and "importlib.metadata" in line
    )
    m = re.search(r'-c\s+"([^"]+)"', floor_line)
    assert m is not None
    snippet = m.group(1)

    for fake_ver, expected_rc in (
        ("13.0.0a1", 1),
        ("13.0.0rc1", 1),
        ("13.0", 0),
        ("13.0.0", 0),
        ("MISSING", 1),
    ):
        harness = (
            "import importlib.metadata as m\n"
            f"_fake = {fake_ver!r}\n"
            "_orig = m.version\n"
            "def _v(n):\n"
            "  if n == 'pillow':\n"
            "    if _fake == 'MISSING': raise m.PackageNotFoundError(n)\n"
            "    return _fake\n"
            "  return _orig(n)\n"
            "m.version = _v\n" + snippet
        )
        proc = subprocess.run(
            [sys.executable, "-c", harness],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == expected_rc, (fake_ver, proc.returncode, proc.stderr)
