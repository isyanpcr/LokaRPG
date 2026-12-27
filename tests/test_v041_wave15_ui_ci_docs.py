"""Wave 15 TDD regression tests for frontend UI/UX/A11y, CI/CD, packaging, run.bat, and docs."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP_JS = ROOT / "src" / "lokarpg" / "web" / "static" / "app.js"
EDITOR_JS = ROOT / "src" / "lokarpg" / "web" / "static" / "editor.js"
INDEX_HTML = ROOT / "src" / "lokarpg" / "web" / "templates" / "index.html"
STYLES_CSS = ROOT / "src" / "lokarpg" / "web" / "static" / "styles.css"
PUBLISH_YML = ROOT / ".github" / "workflows" / "publish.yml"
AUTOFIX_YML = ROOT / ".github" / "workflows" / "autofix.yml"
PYPROJECT = ROOT / "pyproject.toml"
RUN_BAT = ROOT / "run.bat"
AGENTS_MD = ROOT / "AGENTS.md"
README_MD = ROOT / "README.md"


def _fn_body(text: str, marker: str, length: int = 4000) -> str:
    idx = text.find(marker)
    assert idx != -1, f"Marker not found: {marker!r}"
    return text[idx : idx + length]


def test_w15_r1_telemetry_populates_closed_timeline() -> None:
    app = APP_JS.read_text(encoding="utf-8")
    body = _fn_body(app, "function renderTelemetryPanel(", 3500)
    # R1: timeline lists must still be populated even when the disclosure is closed.
    assert re.search(r"if\s*\(\s*disc\s*&&\s*!disc\.open\s*\)\s*return\s*;", body) is None


def test_w15_9_step1_jp_choice_survives_first_scan() -> None:
    app = APP_JS.read_text(encoding="utf-8")
    block = _fn_body(app, "const isDifferentScan =", 900)
    # Preserve explicit choice before first scan, reset when switching to a different game.
    assert "if (!state.sourceLangTouched || isDifferentScan)" in block


def test_w15_15_ai_api_key_has_programmatic_label() -> None:
    html = INDEX_HTML.read_text(encoding="utf-8")
    assert 'for="ai-api-key"' in html
    assert 'id="ai-api-key"' in html


def test_w15_25_qa_script_leak_label_and_structural_set() -> None:
    app = APP_JS.read_text(encoding="utf-8")
    assert 'qa_script_leak: "Aksara asing tersisa"' in app
    struct_block = _fn_body(app, "const QA_STRUCTURAL_FLAGS = new Set([", 400)
    assert '"qa_script_leak"' not in struct_block.split("]);")[0]
    fn_block = _fn_body(app, "function isStructuralQaFlags(", 800)
    assert "script_leak" not in fn_block


def test_w15_35_profile_yaml_client_utf8_byte_cap() -> None:
    app = APP_JS.read_text(encoding="utf-8")
    assert "profile-yaml" in app
    assert re.search(r"TextEncoder\(\)\.encode\([^)]*profile", app) is not None


def test_w15_38_resume_guard_uses_source_lang_and_editor_jp_label() -> None:
    app = APP_JS.read_text(encoding="utf-8")
    editor = EDITOR_JS.read_text(encoding="utf-8")
    assert "lastJobSnap.source_lang" in app
    assert "Asli (JP)" in editor


def test_w15_39_40_editor_ime_guard_and_select_escape_stop_propagation() -> None:
    editor = EDITOR_JS.read_text(encoding="utf-8")
    app = APP_JS.read_text(encoding="utf-8")
    search_block = _fn_body(editor, "editor-text-search", 1200)
    assert "isComposing" in search_block
    esc_block = _fn_body(app, 'ev.key === "Escape" && openCustomSelectEntry', 400)
    assert "stopPropagation()" in esc_block


def test_w15_42_consume_frames_guards_aborted_and_job_id() -> None:
    app = APP_JS.read_text(encoding="utf-8")
    block = _fn_body(app, "consumeFrames", 2200)
    assert "ctrl.signal.aborted" in block
    assert "state.sseController !== ctrl" in block
    assert "state.jobId !== jobId" in block


def test_w15_43_step2_presets_and_ai_scope_accessibility() -> None:
    html = INDEX_HTML.read_text(encoding="utf-8")
    step2_match = re.search(r'<section id="step-2"[^>]*>(.*?)</section>', html, re.DOTALL)
    assert step2_match is not None
    step2_html = step2_match.group(1)

    assert "mode-switcher" not in step2_html
    assert 'role="tablist"' not in step2_html
    assert 'role="tabpanel"' not in step2_html
    assert 'aria-labelledby="tab-mode-' not in step2_html

    preset_html = _fn_body(step2_html, 'id="quickstart-preset-grid"', 1500)
    assert 'role="group"' in preset_html
    assert preset_html.count("data-preset=") == 4
    assert preset_html.count("aria-pressed=") == 4

    scope_html = _fn_body(step2_html, 'id="ai-scope-group"', 1000)
    assert 'role="group"' in scope_html
    assert 'data-ai-scope="hybrid"' in scope_html
    assert 'data-ai-scope="ai"' in scope_html
    assert scope_html.count("aria-pressed=") == 2


def test_w15_41_and_low_css_contrast_touch_wrap_and_no_white() -> None:
    css = STYLES_CSS.read_text(encoding="utf-8")
    assert "#ffffff" not in css.lower()
    # .custom-rule-actions wraps on zoom/narrow screens
    cra_block = _fn_body(css, ".custom-rule-actions {", 400)
    assert "flex-wrap: wrap" in cra_block
    # Mobile 44px touch targets
    mob_match = re.search(r"@media \(max-width: 640px\) \{(.+?)\n\}", css, re.DOTALL)
    assert mob_match is not None
    mob_block = mob_match.group(1)
    for sel in (".step-pill", "#input-project-path", "#btn-scan-path", "#btn-scan-zip"):
        assert sel in mob_block, f"Missing mobile >=44px rule for {sel}"
    # Dark mode border contrast >= 3.0:1 for .editor-tag-chip & ::file-selector-button
    chip_block = _fn_body(css, ".editor-tag-chip {", 500)
    file_block = _fn_body(css, "::file-selector-button", 500)
    assert "border-color:" in chip_block or "border:" in chip_block
    assert "var(--border-input)" not in chip_block or "#9A8268" in css or "#A0886E" in css
    assert "var(--border-strong)" in chip_block and "var(--border-strong)" in file_block


def test_w15_low_alert_copy_lokasi_folder() -> None:
    app = APP_JS.read_text(encoding="utf-8")
    assert "Masukkan path folder game terlebih dahulu." not in app
    assert "lokasi folder game" in app.lower()


def test_w15_49_ci_packaging_runbat_and_docs() -> None:
    pyproject = PYPROJECT.read_text(encoding="utf-8")
    assert "python-multipart>=0.0.31" in pyproject

    pub = PUBLISH_YML.read_text(encoding="utf-8")
    assert "@release/v1" not in pub
    assert "prerelease" in pub
    assert "!contains(github.ref, '-')" in pub
    verify_script = (ROOT / "scripts" / "verify_dist_assets.py").read_text(encoding="utf-8")
    assert "python scripts/verify_dist_assets.py dist" in pub
    assert "fonts/" in verify_script
    assert "img/" in verify_script
    assert ".tar.gz" in verify_script

    autofix = AUTOFIX_YML.read_text(encoding="utf-8")
    assert '"3.13"' in autofix
    assert '"3.15"' not in autofix

    bat = RUN_BAT.read_text(encoding="utf-8")
    assert "chcp 65001" in bat.lower()
    assert "LokaRPG - RPG Maker MV ^& MZ (EN/JP -^> ID) Localizer" in bat

    agents = AGENTS_MD.read_text(encoding="utf-8")
    readme = README_MD.read_text(encoding="utf-8")
    assert 'extend-select = ["E501"]' in pyproject
    assert "ruff check ." in agents
    assert "ruff check ." in readme
    assert "—" not in readme
