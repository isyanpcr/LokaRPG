"""Wave 4D/5D TDD tests: run.bat security floor checks and offline upgrade resilience."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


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


def test_w5d_run_bat_edge_cases() -> None:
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
