import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_fixture_roundtrip_passes() -> None:
    fixture_data = REPO_ROOT / "tests" / "fixtures" / "sample_mv_game" / "www" / "data"
    script_path = REPO_ROOT / "scripts" / "spike_roundtrip.py"
    env = os.environ.copy()
    src_dir = str(REPO_ROOT / "src")
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{existing_pp}" if existing_pp else src_dir

    result = subprocess.run(
        [sys.executable, str(script_path), str(fixture_data)],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
