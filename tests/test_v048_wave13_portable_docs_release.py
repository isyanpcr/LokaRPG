"""Wave 13 v0.4.8 TDD tests: sequential auto-port, portable Windows ZIP, release CI, docs."""

from __future__ import annotations

import re
import socket
from pathlib import Path

import yaml

from lokarpg.web.security import find_available_port

REPO_ROOT = Path(__file__).resolve().parents[1]
LAUNCHER_PATH = REPO_ROOT / "packaging" / "windows" / "LokaRPG.cmd"
BUILD_SCRIPT_PATH = REPO_ROOT / "packaging" / "windows" / "build_portable_zip.ps1"
PUBLISH_YML_PATH = REPO_ROOT / ".github" / "workflows" / "publish.yml"
README_ID_PATH = REPO_ROOT / "README.md"
README_EN_PATH = REPO_ROOT / "README_EN.md"

SHA_PIN_RE = re.compile(r"^[^/\s]+/[^@\s]+@[0-9a-f]{40}$")
EXPECTED_GH_RELEASE_REF = "softprops/action-gh-release@4b16ca36ffa01f3b44351ceb81325d21f48602d5"


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def test_find_available_port_sequential_scan_from_18470() -> None:
    # Reserve two contiguous ports if available, else test against p -> p + 1.
    chosen_base = None
    occupied = None
    for _ in range(10):
        candidate = _pick_free_port()
        if candidate >= 65520:
            continue
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind(("127.0.0.1", candidate))
            sock.listen(1)
            # Confirm candidate + 1 is currently free before testing sequential scan.
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as nxt:
                nxt.bind(("127.0.0.1", candidate + 1))
            chosen_base = candidate
            occupied = sock
            break
        except OSError:
            sock.close()
    assert occupied is not None and chosen_base is not None
    try:
        found = find_available_port("127.0.0.1", preferred=chosen_base)
        assert found == chosen_base + 1
    finally:
        occupied.close()

    ephemeral = find_available_port("127.0.0.1", preferred=0)
    assert 1 <= ephemeral <= 65535


def test_portable_windows_launcher_and_build_script_contracts() -> None:
    assert LAUNCHER_PATH.is_file(), f"Missing launcher: {LAUNCHER_PATH}"
    launcher = LAUNCHER_PATH.read_text(encoding="utf-8")
    assert "PYTHONUTF8=1" in launcher
    assert "PYTHONNOUSERSITE=1" in launcher
    assert "lokarpg.cli web --port 18470" in launcher
    assert "pause" in launcher.lower()

    assert BUILD_SCRIPT_PATH.is_file(), f"Missing build script: {BUILD_SCRIPT_PATH}"
    script = BUILD_SCRIPT_PATH.read_text(encoding="utf-8")
    assert "$ErrorActionPreference = 'Stop'" in script
    assert "$PSNativeCommandUseErrorActionPreference = $true" in script
    assert "uv" in script
    assert "python-build-standalone" in script
    assert "LokaRPG.cmd" in script
    assert "SmartScreen" in script
    assert "LokaRPG-windows-portable.zip" in script


def test_publish_workflow_portable_release_and_butler_contracts() -> None:
    text = PUBLISH_YML_PATH.read_text(encoding="utf-8")
    assert "--upgrade pip" not in text

    for match in re.finditer(r"^\s*-?\s*uses:\s*([^\s#]+)", text, re.MULTILINE):
        ref = match.group(1)
        assert SHA_PIN_RE.match(ref), f"Unpinned action in publish.yml: {ref}"

    doc = yaml.safe_load(text)
    jobs = doc["jobs"]
    assert "windows-portable-build" in jobs
    assert "windows-portable-release" in jobs

    portable_build = jobs["windows-portable-build"]
    assert {"pre-publish-gate", "build"}.issubset(set(portable_build["needs"]))
    assert portable_build["runs-on"] == "windows-latest"

    portable = jobs["windows-portable-release"]
    assert portable["needs"] == ["windows-portable-build"]
    assert portable["permissions"] == {"contents": "write"}
    assert portable["runs-on"] == "windows-latest"

    steps = portable["steps"]
    assert any(str(s.get("uses", "")) == EXPECTED_GH_RELEASE_REF for s in steps)

    butler_steps = [
        s
        for s in steps
        if "butler" in str(s.get("run", "")).lower() and "15.32.0" in str(s.get("run", ""))
    ]
    assert butler_steps, "Expected itch.io butler 15.32.0 upload step"
    butler_step = butler_steps[0]
    assert "isyanpcr/lokarpg:windows" in str(butler_step.get("run", ""))
    assert "BUTLER_API_KEY" in str(butler_step.get("if", ""))
    assert "secrets.BUTLER_API_KEY" in str(butler_step.get("env", {}).get("BUTLER_API_KEY", ""))

    # Existing pypi-publish contract must remain untouched.
    pypi_job = jobs["pypi-publish"]
    assert set(pypi_job["needs"]) == {
        "pre-publish-gate",
        "build",
        "windows-wheel-smoke",
        "windows-portable-build",
    }
    assert pypi_job["permissions"] == {"id-token": "write", "contents": "read"}


def test_bilingual_readme_and_language_switcher() -> None:
    assert README_ID_PATH.is_file()
    assert README_EN_PATH.is_file(), f"Missing English README: {README_EN_PATH}"

    readme_id = README_ID_PATH.read_text(encoding="utf-8")
    readme_en = README_EN_PATH.read_text(encoding="utf-8")

    assert "README_EN.md" in readme_id
    assert "README.md" in readme_en

    required_tokens = (
        "v0.4.8",
        "LokaRPG.cmd",
        "LokaRPG-windows-portable.zip",
        "JoiPlay",
        "Save-Safe",
        "WYSIWYG",
        "MCP",
        ".po",
        "LokaRPG_QAReporter.js",
    )
    for token in required_tokens:
        assert token in readme_id, f"Missing {token!r} in README.md"
        assert token in readme_en, f"Missing {token!r} in README_EN.md"
