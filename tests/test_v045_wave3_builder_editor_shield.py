"""Wave 3 v0.4.5 tests: streaming builder ZIP, editor DOM/Abort, and MZ shielding."""

from __future__ import annotations

import shutil
import zipfile
from pathlib import Path

import pytest

from lokarpg.core import builder as builder_mod
from lokarpg.core.builder import OutputBuildError, build_patch_zip
from lokarpg.core.shield import shield_text, tokenize_mv_escapes, unshield_text
from lokarpg.engines.rm_json.inspector import inspect_project
from lokarpg.engines.rm_json.parser import extract_project

ROOT = Path(__file__).resolve().parent.parent
FIXTURE_MV = ROOT / "tests" / "fixtures" / "sample_mv_game"
EDITOR_JS = ROOT / "src" / "lokarpg" / "web" / "static" / "editor.js"


def test_build_patch_zip_streams_atomically_and_cleans_temp_on_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    game_dir = tmp_path / "game"
    shutil.copytree(FIXTURE_MV, game_dir)
    parsed = extract_project(inspect_project(game_dir))
    first_unit = next(u for u in parsed.units if u.file_name == "Map001.json")
    translations = {first_unit.unit_id: "Halo dari pengujian streaming!"}

    out_zip = tmp_path / "out" / "patch-id.zip"
    zip_path, manifest = build_patch_zip(parsed, translations, out_zip, translate_system=False)
    assert zip_path.is_file()
    assert not list(out_zip.parent.glob("*.zip.tmp"))
    with zipfile.ZipFile(zip_path) as zf:
        names = set(zf.namelist())
        assert "manifest.json" in names
        assert "CARA_PASANG.txt" in names
        assert any(n.endswith("Map001.json") for n in names)
    assert manifest["files"]

    # Simulate an invariant failure mid-build: no partial ZIP or .zip.tmp may remain.
    bad_zip = tmp_path / "out_fail" / "patch-id.zip"

    def _boom(*_args: object, **_kwargs: object) -> None:
        raise OutputBuildError("simulated invariant failure")

    monkeypatch.setattr(builder_mod, "_verify_event_data_invariants", _boom)
    with pytest.raises(OutputBuildError, match="simulated invariant failure"):
        build_patch_zip(parsed, translations, bad_zip, translate_system=False)
    assert not bad_zip.exists()
    assert not list(bad_zip.parent.glob("*.zip.tmp"))

    # Also confirm staged_payloads accumulator is gone from build_patch_zip.
    builder_src = (ROOT / "src" / "lokarpg" / "core" / "builder.py").read_text(encoding="utf-8")
    assert "staged_payloads" not in builder_src


def test_editor_js_uses_targeted_row_patch_and_abort_controller() -> None:
    js = EDITOR_JS.read_text(encoding="utf-8")
    assert "let activeSaveController = null;" in js
    assert "function patchUnitRowInDom(" in js
    assert "saveSeq" in js
    assert "signal: controller ? controller.signal : undefined" in js
    assert "activeSaveController.abort()" in js
    assert 'err.name === "AbortError"' in js


def test_shield_supports_mpp_rgb_rgba_pop_and_js_template_with_currency_guard() -> None:
    # Multi-arg RGB/RGBA color codes, fullwidth prefix, and pop offset round-trip safely.
    samples = [
        r"\C[255,128,0]Warning!\C[0]",
        r"\OC[0,0,0,128]Shadowed text",
        r"\RC[255,0,0,255]Reset color",
        "￥C[255,128,0]Fullwidth color￥C[0]",
        r"\pop[0,-40]Floating popup",
        "Value is ${$gameVariables.value(1)} now.",
        "Hello ${actor.name()}!",
        "Sum: ${a + b} gold",
    ]
    for text in samples:
        tokens = tokenize_mv_escapes(text)
        non_text = [t for t in tokens if t.kind != "TEXT"]
        assert non_text, f"Expected escape token(s) in {text!r}, got {tokens}"
        shielded = shield_text(text)
        assert unshield_text(shielded.masked_text, shielded) == text

    # Classification check: oc/rc/pop must NOT pollute ESCAPE_COLOR pairing.
    assert tokenize_mv_escapes(r"\OC[0,0,0,128]")[0].kind == "ESCAPE_YANFLY"
    assert tokenize_mv_escapes(r"\RC[255,0,0,255]")[0].kind == "ESCAPE_YANFLY"
    assert tokenize_mv_escapes(r"\pop[0,-40]")[0].kind == "ESCAPE_YANFLY"
    assert tokenize_mv_escapes(r"\C[255,128,0]")[0].kind == "ESCAPE_COLOR"

    # Strict currency / non-JS guard: plain text only.
    for plain in ("Price is $100 today.", "Cost: ${100}", "Total ${1,000.50}", "Mystery ${???}"):
        tokens = tokenize_mv_escapes(plain)
        assert all(t.kind == "TEXT" for t in tokens), (
            f"Should stay plain TEXT: {plain!r} -> {tokens}"
        )
