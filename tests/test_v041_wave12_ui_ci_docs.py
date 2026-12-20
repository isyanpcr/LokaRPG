from __future__ import annotations

import re
import tomllib
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
APP_JS = ROOT / "src" / "lokarpg" / "web" / "static" / "app.js"
EDITOR_JS = ROOT / "src" / "lokarpg" / "web" / "static" / "editor.js"
STYLES_CSS = ROOT / "src" / "lokarpg" / "web" / "static" / "styles.css"
INDEX_HTML = ROOT / "src" / "lokarpg" / "web" / "templates" / "index.html"
PUBLISH_YML = ROOT / ".github" / "workflows" / "publish.yml"
CI_YML = ROOT / ".github" / "workflows" / "ci.yml"
PYPROJECT = ROOT / "pyproject.toml"
README = ROOT / "README.md"
CONTRIBUTING = ROOT / "CONTRIBUTING.md"
AGENTS = ROOT / "AGENTS.md"
PR_TEMPLATE = ROOT / ".github" / "PULL_REQUEST_TEMPLATE.md"
BUG_REPORT = ROOT / ".github" / "ISSUE_TEMPLATE" / "bug_report.yml"


def _fn_body(text: str, start_marker: str, length: int = 2400) -> str:
    idx = text.index(start_marker)
    return text[idx : idx + length]


def test_c1_c1_sse_reconnect_backoff_watchdog_and_safe_json_parse() -> None:
    src = APP_JS.read_text(encoding="utf-8")
    body = _fn_body(src, "async function connectJobStream(", 5500)
    assert "sseReconnectTimer" in body
    assert "clearTimeout(" in body
    assert "Math.random(" in body
    assert "Sambung Ulang" in body
    assert "idle" in body.lower() or "watchdog" in body.lower()
    assert "try {" in body and "JSON.parse(" in body
    assert "innerHTML" not in src
    assert ".style." not in src


def test_c1_h8_h9_h12_app_js_guards() -> None:
    src = APP_JS.read_text(encoding="utf-8")
    pick_idx = src.index('byId("btn-pick-folder").addEventListener')
    pick_body = src[pick_idx : pick_idx + 1200]
    assert "state.isScanning = true" in pick_body
    assert "applyUiLockState()" in pick_body

    clear_body = _fn_body(src, "function clearCustomRules(", 900)
    assert "customRulesAbort[" in clear_body
    assert ".abort()" in clear_body
    assert "customRulesSeq[" in clear_body

    dl_body = _fn_body(src, "function downloadCustomRulesTemplate(", 900)
    assert "setTimeout(" in dl_body and "revokeObjectURL(" in dl_body


def test_c1_m30_m32_low_app_js_a11y_and_resilience() -> None:
    src = APP_JS.read_text(encoding="utf-8")
    assert 'setAttribute("role", kind === "info" ? "status" : "alert")' in src or (
        '"status"' in _fn_body(src, "function showAlert(", 1000)
    )
    assert "getSourceLang" in _fn_body(src, "window.__LOKARPG_EDITOR_BRIDGE__", 1000)
    assert "attachJobSeq" in src
    assert "disc.open" in _fn_body(src, "function renderTelemetryPanel(", 3500)
    assert '.value = ""' in _fn_body(src, 'byId("btn-import-xlsx").addEventListener', 1800)
    api_body = _fn_body(src, "async function apiFetch(", 1800)
    assert "Server terputus" in api_body
    assert "resp.ok" in api_body


def test_c1_h6_editor_all_seven_draft_paths_guarded() -> None:
    src = EDITOR_JS.read_text(encoding="utf-8")
    assert "innerHTML" not in src
    assert ".style." not in src
    for marker in (
        "function openResetConfirm(",
        "async function handleReplaceApply(",
        "async function handleUndoBatch(",
    ):
        assert "confirmDiscardDraftIfNeeded()" in _fn_body(src, marker, 500), marker
    assert src.count("confirmDiscardDraftIfNeeded()") >= 16


def test_c1_h7_m30_low_editor_rebuild_labels_and_rows() -> None:
    src = EDITOR_JS.read_text(encoding="utf-8")
    rebuild = _fn_body(src, "async function handleRebuildAndDownload(", 1200)
    assert "isSaving" in rebuild
    assert "isBatchBusy" in rebuild
    assert "isLoading" in rebuild
    assert "hasDirtyTextareaDraft" in rebuild
    assert "Asli (JP)" in src
    assert "textarea.rows = 3" in src
    assert "Escape" in _fn_body(src, 'if (e.key === "Escape")', 1600)
    assert "e.stopPropagation()" in _fn_body(src, 'if (e.key === "Escape")', 220)


def test_c1_h10_m29_m31_low_styles_css_and_index_html() -> None:
    css = STYLES_CSS.read_text(encoding="utf-8")
    html = INDEX_HTML.read_text(encoding="utf-8")

    # C1-H10: reduced-motion block keeps scroll-behavior & closing brace at col 0.
    rm_match = re.search(r"@media \(prefers-reduced-motion: reduce\) \{(.+?)\n\}", css, re.DOTALL)
    assert rm_match is not None
    rm_block = rm_match.group(1)
    assert "scroll-behavior: auto !important" in rm_block
    assert ".scan-progress-bar" in rm_block

    # C1-M29: updated WCAG border tokens in light & both dark blocks.
    assert "#A67525" in css
    assert css.count("#558867") >= 2
    assert css.count("#B85850") >= 2
    assert "#ffffff" not in css.lower()

    # C1-M31: mobile 44px touch targets & wrap.
    mob_match = re.search(r"@media \(max-width: 640px\) \{(.+?)\n\}", css, re.DOTALL)
    assert mob_match is not None
    mob_block = mob_match.group(1)
    for sel in (
        ".btn-theme-toggle",
        ".btn-icon",
        ".btn-cancel-scan",
        ".disclosure > summary",
        ".checkbox-inline",
        ".model-preset-row",
        ".editor-pagination",
    ):
        assert sel in mob_block, sel

    # C1-Low: sr-only clip-path.
    assert "clip-path: inset(50%)" in _fn_body(css, ".sr-only {", 400)

    # C1-M30: dynamic header IDs in index.html.
    assert (
        "preview-src-header" in html
        or "preview-compare-heading" in html
        or ('id="preview-' in html)
    )


def test_c2_h9_m17_workflows_hardened() -> None:
    pub_text = PUBLISH_YML.read_text(encoding="utf-8")
    pub = yaml.safe_load(pub_text)
    assert pub["permissions"] == {"contents": "read"}
    assert "actions/checkout@v7" in pub_text
    assert "actions/setup-python@v7" in pub_text
    assert "actions/upload-artifact@v7" in pub_text
    assert "actions/download-artifact@v8" in pub_text
    assert "refs/tags/v" in str(pub["jobs"]["pypi-publish"].get("if", ""))
    assert "data/ja_id/" in pub_text
    assert "data/en_id/" in pub_text
    assert "editor.js" in pub_text
    assert "timeout-minutes" in pub_text

    ci_text = CI_YML.read_text(encoding="utf-8")
    ci = yaml.safe_load(ci_text)
    assert ci["permissions"] == {"contents": "read"}
    assert "concurrency" in ci
    assert "timeout-minutes" in ci_text
    assert "persist-credentials: false" in ci_text


def test_c2_m3_pyproject_pep639_and_version_guard() -> None:
    raw = PYPROJECT.read_text(encoding="utf-8")
    data = tomllib.loads(raw)
    assert "setuptools>=77.0.3" in data["build-system"]["requires"]
    assert data["project"]["license"] == "MIT"
    assert data["project"]["license-files"] == ["LICENSE"]
    classifiers = data["project"].get("classifiers", [])
    assert classifiers
    assert not any(c.startswith("License ::") for c in classifiers)

    init_text = (ROOT / "src" / "lokarpg" / "__init__.py").read_text(encoding="utf-8")
    assert 'parents[1].name == "src"' in init_text


def test_c2_m4_low1_low8_docs_and_community_files() -> None:
    readme = README.read_text(encoding="utf-8")
    assert "\u2014" not in readme
    assert "633+" not in readme

    for path in (CONTRIBUTING, AGENTS, PR_TEMPLATE, BUG_REPORT):
        txt = path.read_text(encoding="utf-8")
        assert "postedit_id.py" not in txt, str(path)

    for doc in (ROOT / "SECURITY.md", ROOT / "CODE_OF_CONDUCT.md"):
        assert doc.is_file() and doc.read_text(encoding="utf-8").strip()
