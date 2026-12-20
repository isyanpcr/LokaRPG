"""Regression checks for beginner onboarding docs and Windows launcher copy."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def _extract_section(markdown: str, heading: str) -> str:
    """Return content from `heading` until the next heading of same or higher level."""
    level = len(heading) - len(heading.lstrip("#"))
    lines = markdown.splitlines()
    start_idx: int | None = None
    for idx, line in enumerate(lines):
        if line.strip() == heading:
            start_idx = idx + 1
            break
    assert start_idx is not None, f"Missing heading: {heading}"

    collected: list[str] = []
    heading_re = re.compile(rf"^#{{1,{level}}}\s+\S")
    in_fence = False
    for line in lines[start_idx:]:
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
        elif not in_fence and heading_re.match(line):
            break
        collected.append(line)
    return "\n".join(collected)


def test_run_bat_banner_ascii_and_internet_messages(tmp_path: Path) -> None:
    """Ensure run.bat stays pure ASCII, mentions MV & MZ, and notes internet requirement."""
    run_bat_path = REPO_ROOT / "run.bat"
    raw_bytes = run_bat_path.read_bytes()
    run_bat = raw_bytes.decode("utf-8")

    # Preserve pure ASCII batch encoding and required startup tokens.
    assert all(ord(ch) <= 0x7E or ch in "\r\n" for ch in run_bat)
    for token in (
        'set "PYTHONUTF8=1"',
        'pushd "%~dp0"',
        "popd",
        "sys.version_info >= (3, 11)",
        "py -3",
        ".venv\\Scripts\\python.exe",
        "import lokarpg, fastapi, uvicorn, python_multipart, keyring",
        "-m pip install -e .",
        "LOKARPG_NO_BANNER=1",
        "-m lokarpg.cli web",
    ):
        assert token in run_bat

    lines = run_bat.splitlines()
    banner_line = "echo   LokaRPG - RPG Maker MV ^& MZ (EN/JP -^> ID) Localizer"
    assert banner_line in lines

    pip_idx = next(i for i, line in enumerate(lines) if "-m pip install -e ." in line)
    pre_pip_echo = lines[pip_idx - 1].lower()
    assert "echo " in pre_pip_echo
    assert "pertama kali" in pre_pip_echo
    assert "koneksi internet" in pre_pip_echo

    err_lines = [line for line in lines if "[ERROR] Gagal menginstal dependensi proyek." in line]
    assert len(err_lines) == 1
    assert "periksa koneksi internet" in err_lines[0].lower()

    # Verify echo lines inside parenthesized `if (...)` blocks escape `)` so cmd.exe never breaks.
    block_depth = 0
    for line_no, line in enumerate(lines, start=1):
        stripped = line.strip()
        if stripped.startswith("if ") and stripped.endswith("("):
            block_depth += 1
            continue
        if stripped in (")", ") else ("):
            block_depth = max(0, block_depth - (1 if stripped == ")" else 0))
            continue
        if block_depth > 0 and stripped.lower().startswith("echo "):
            # Remove properly escaped `^(` and `^)` before checking raw parentheses.
            unescaped = stripped.replace("^(", "").replace("^)", "")
            assert ")" not in unescaped, f"Unescaped ')' in batch if-block on line {line_no}"

    if sys.platform == "win32":
        snippet = "\r\n".join(
            [
                "@echo off",
                banner_line,
                "if 1 equ 1 (",
                f"    {lines[pip_idx - 1].strip()}",
                "    if 1 equ 1 (",
                f"        {err_lines[0].strip()}",
                "    )",
                ")",
            ]
        )
        bat_test = tmp_path / "check_echo.bat"
        bat_test.write_bytes(snippet.encode("ascii"))
        res = subprocess.run(
            ["cmd", "/c", str(bat_test)],
            check=False,
            capture_output=True,
            text=True,
        )
        assert res.returncode == 0, res.stderr
        assert "LokaRPG - RPG Maker MV & MZ (EN/JP -> ID) Localizer" in res.stdout
        assert "membutuhkan koneksi internet" in res.stdout
        assert "Periksa koneksi internet" in res.stdout


def test_readme_clarifies_online_vs_ollama_offline() -> None:
    """Verify README avoids implying Mode Gratis/install work offline without Ollama."""
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")

    # Keep README free of em-dash AI tells while preserving core nav anchors.
    assert "\u2014" not in readme
    assert "[Fitur](#kenapa-lokarpg) · [Cara Pakai](#cara-pakai)" in readme

    webui_bullets = [
        line for line in readme.splitlines() if "Tinggal klik lewat Web UI lokal" in line
    ]
    assert len(webui_bullets) == 1
    assert "berjalan offline" not in webui_bullets[0].lower()

    cara_pakai = _extract_section(readme, "## Cara Pakai")
    lower_cara = cara_pakai.lower()
    assert "pip install" in lower_cara
    assert "run.bat" in lower_cara
    assert "mode gratis" in lower_cara
    assert "internet" in lower_cara
    assert "ollama" in lower_cara
    assert "100% offline" in lower_cara


def test_readme_has_ollama_offline_subsection_and_storage_estimate() -> None:
    """Verify Mode Offline (Ollama) subsection covers download, pull commands, and disk size."""
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    cara_pakai = _extract_section(readme, "## Cara Pakai")
    assert readme.count("### Mode Offline (Ollama)") == 1
    assert "### Mode Offline (Ollama)" in cara_pakai

    ollama_sec = _extract_section(cara_pakai, "### Mode Offline (Ollama)")
    assert "https://ollama.com/download" in ollama_sec
    assert re.search(r"ollama pull (?:gemma4:12b|qwen3:8b)", ollama_sec)
    assert "~1 GB" in ollama_sec
    assert re.search(r"10.{1,3}15\s*GB", ollama_sec)
