from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_fixture_roundtrip_passes(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fixture_data = REPO_ROOT / "tests" / "fixtures" / "sample_mv_game" / "www" / "data"
    script_path = REPO_ROOT / "scripts" / "spike_roundtrip.py"
    spec = importlib.util.spec_from_file_location("lokarpg_spike_roundtrip", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, mod)
    spec.loader.exec_module(mod)

    rc = mod.run_roundtrip(fixture_data)
    captured = capsys.readouterr()
    assert rc == 0, captured.out + captured.err
    expected_count = len(list(fixture_data.glob("*.json")))
    assert expected_count > 0
    assert f"SUKSES: {expected_count} file JSON lolos round-trip identik." in captured.out
