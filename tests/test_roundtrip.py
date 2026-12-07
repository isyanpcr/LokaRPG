from pathlib import Path
import subprocess
import sys


def test_fixture_roundtrip_passes() -> None:
    fixture_data = Path("tests/fixtures/sample_mv_game/www/data")
    result = subprocess.run(
        [sys.executable, "scripts/spike_roundtrip.py", str(fixture_data)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
