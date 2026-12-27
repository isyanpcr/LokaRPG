"""Regression tests for v0.4.8 Batch R6 (Web UI, Virtual Scroll, WYSIWYG, Mobile, MCP, Docs)."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest
from conftest import require_node

REPO_ROOT = Path(__file__).resolve().parents[1]
STATIC_DIR = REPO_ROOT / "src" / "lokarpg" / "web" / "static"
INDEX_HTML = REPO_ROOT / "src" / "lokarpg" / "web" / "templates" / "index.html"
EDITOR_JS = STATIC_DIR / "editor.js"
APP_JS = STATIC_DIR / "app.js"
STYLES_CSS = STATIC_DIR / "styles.css"
QA_REPORTER = REPO_ROOT / "src" / "lokarpg" / "data" / "plugins" / "LokaRPG_QAReporter.js"
README_MD = REPO_ROOT / "README.md"
README_EN_MD = REPO_ROOT / "README_EN.md"


def _extract_media_640(css: str) -> str:
    blocks = re.findall(r"@media\s*\(\s*max-width:\s*640px\s*\)\s*\{(.*?)\n\}", css, re.DOTALL)
    assert len(blocks) == 1, f"Expected 1 @media (max-width: 640px) block, got {len(blocks)}"
    return blocks[0]


# ── [P1-4 & P2] Virtual Scroll data-index, getItemKey, re-measure & cleanup ──


def test_r6_virtual_scroll_data_index_item_key_remeasure_and_cleanup() -> None:
    src = EDITOR_JS.read_text(encoding="utf-8")

    # buildUnitRowNode accepts index and sets data-index attribute for TanStack Virtualizer.
    assert re.search(r"function\s+buildUnitRowNode\s*\(\s*unit\s*,\s*\w+\s*\)", src)
    assert "card.dataset.index" in src

    # getItemKey configured on virtualizer options.
    assert "getItemKey:" in src

    # patchUnitRowInDom re-measures updated row when virtualizer is active.
    patch_m = re.search(r"function\s+patchUnitRowInDom\(unitId\)\s*\{(.*?)\n  \}", src, re.DOTALL)
    assert patch_m is not None
    patch_body = patch_m.group(1)
    assert "measureElement" in patch_body

    # Duplicate manual scroll listener calling renderUnitList must be removed.
    assert "ensureVirtualScrollListener" not in src

    # Reuse mounted rows via renderKey to avoid DOM thrashing on scroll.
    assert "renderKey" in src

    # closeForNavigation cleans up virtualizer, WYSIWYG modal, and activeComposingUnitId.
    close_m = re.search(r"function\s+closeForNavigation\(\)\s*\{(.*?)\n  \}", src, re.DOTALL)
    assert close_m is not None
    close_body = close_m.group(1)
    assert "destroyVirtualizer()" in close_body
    assert "closeWysiwygPreview()" in close_body
    assert "activeComposingUnitId = null" in close_body


# ── [P2] WYSIWYG Modal return-focus, Tab trap & Proof Card clipping/namebox ──


def test_r6_wysiwyg_return_unit_id_tab_trap_and_proof_card_hardening() -> None:
    src = EDITOR_JS.read_text(encoding="utf-8")

    # Return-focus stores unit id fallback for virtualized detached buttons.
    assert "wysiwygReturnUnitId" in src
    assert "isConnected" in src

    # Tab / Shift+Tab focus trap while #wysiwyg-preview-modal is visible.
    assert 'e.key === "Tab"' in src
    assert "shiftKey" in src

    # Keep R1 contract: wysiwyg-preview-modal appears after e.key !== "Escape".
    esc_pos = src.find('e.key !== "Escape"')
    assert esc_pos != -1
    assert "wysiwyg-preview-modal" in src[esc_pos:]

    # #btn-export-proof-card disabled when lastPreviewData === null.
    open_m = re.search(
        r"async function openWysiwygPreview\(unit, draftText\)\s*\{(.*?)\n  \}",
        src,
        re.DOTALL,
    )
    assert open_m is not None
    assert "exportProofBtn" in open_m.group(1) or "btn-export-proof-card" in open_m.group(1)
    assert ".disabled = true" in open_m.group(1)
    assert ".disabled = false" in open_m.group(1)

    # exportProofCardPng clips text regions, draws speaker namebox, and scales dynamically.
    proof_m = re.search(r"function\s+exportProofCardPng\(\)\s*\{(.*?)\n  \}", src, re.DOTALL)
    assert proof_m is not None
    proof_body = proof_m.group(1)
    assert "ctx.clip()" in proof_body
    assert "drawSpeakerNamebox" in proof_body
    assert "Math.min(1," in proof_body or "ctx.scale(" in proof_body


# ── [P2] Mobile 390x844 touch targets >= 44px inside single @media 640px ─────


def test_r6_mobile_640px_touch_targets_cover_missing_controls() -> None:
    css = STYLES_CSS.read_text(encoding="utf-8")
    html = INDEX_HTML.read_text(encoding="utf-8")
    m640_body = _extract_media_640(css)

    for selector in (
        "#editor-file-search",
        "#editor-text-search",
        "#input-import-xlsx",
        ".loka-select-option",
        'input[type="text"]',
        'input[type="password"]',
        'input[type="number"]',
        "select",
        ".editor-target-preview",
    ):
        assert selector in m640_body, f"Missing {selector!r} in @media (max-width: 640px)"

    # Ensure zero inline style or handler attributes in index.html.
    assert not re.search(r"<[a-z][^>]*\sstyle\s*=", html, re.IGNORECASE)
    assert not re.search(r"\son[a-z]+\s*=", html, re.IGNORECASE)


# ── [P2] DeepSeek Off-Peak badge scoped strictly to main provider dropdown ───


def test_r6_deepseek_offpeak_badge_scoped_to_main_provider_only() -> None:
    src = APP_JS.read_text(encoding="utf-8")

    # applyProviderPresetsTo must gate badge update behind targets.offPeakBadgeEl.
    fn_m = re.search(
        r"function applyProviderPresetsTo\(provider, targets\)\s*\{(.*?)\n  \}",
        src,
        re.DOTALL,
    )
    assert fn_m is not None
    fn_body = fn_m.group(1)
    assert "targets.offPeakBadgeEl" in fn_body
    assert 'byId("deepseek-offpeak-badge")' not in fn_body

    main_m = re.search(r"function applyProviderPresets\(provider\)\s*\{(.*?)\n  \}", src, re.DOTALL)
    fb_m = re.search(
        r"function applyFallbackProviderPresets\(provider\)\s*\{(.*?)\n  \}",
        src,
        re.DOTALL,
    )
    res_m = re.search(
        r"function applyResumeProviderPresets\(provider\)\s*\{(.*?)\n  \}",
        src,
        re.DOTALL,
    )
    assert main_m is not None and fb_m is not None and res_m is not None
    assert 'offPeakBadgeEl: byId("deepseek-offpeak-badge")' in main_m.group(1)
    assert "offPeakBadgeEl" not in fb_m.group(1)
    assert "offPeakBadgeEl" not in res_m.group(1)


# ── [P2] LokaRPG_QAReporter.js strict GitHub HTTPS repoUrl validation ────────


@pytest.mark.node
def test_r6_qareporter_strict_github_https_repo_url(tmp_path: Path) -> None:
    js = QA_REPORTER.read_text(encoding="utf-8")
    assert r"/^https:\/\/github\.com\/[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/" in js
    assert "recursive: true" not in js
    assert "?." not in js and "??" not in js

    node_bin = require_node()

    probe = tmp_path / "qa_url_probe.js"
    probe.write_text(
        f"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");
const code = fs.readFileSync({json.dumps(str(QA_REPORTER))}, "utf8");

function testRepoUrl(rawUrl) {{
  let opened = "";
  const sandbox = {{
    console,
    Date,
    Buffer,
    Array,
    Object,
    String,
    encodeURIComponent,
    PluginManager: {{ parameters: () => ({{ repoUrl: rawUrl, hotkey: "F7" }}) }},
    Utils: {{ RPGMAKER_NAME: "MV", isNwjs: () => false }},
    SceneManager: {{
      snap: () => ({{
        canvas: {{ toDataURL: () => "data:image/png;base64,AA==" }},
        destroy: () => {{}},
      }}),
    }},
    document: {{
      _cb: null,
      addEventListener: (ev, cb) => {{ if (ev === "keydown") sandbox.document._cb = cb; }},
      createElement: () => ({{
        click: () => {{}},
        set href(v) {{}},
        set download(v) {{}},
        set rel(v) {{}},
      }}),
      body: {{ appendChild: () => {{}}, removeChild: () => {{}} }},
    }},
    window: {{ open: (u) => {{ opened = u; }} }},
  }};
  vm.runInNewContext(code, sandbox, {{ filename: "LokaRPG_QAReporter.js" }});
  sandbox.document._cb({{ key: "F7", keyCode: 118, repeat: false }});
  return opened;
}}

assert.ok(testRepoUrl("https://github.com/my-org/my.game_repo/").startsWith("https://github.com/my-org/my.game_repo/issues/new?"));
for (const bad of [
  "http://github.com/owner/repo",
  "https://evil.example/owner/repo",
  "https://github.com@evil.example/owner/repo",
  "https://github.com/owner/repo?x=1",
  "https://github.com/owner/repo#frag",
  "https://github.com/owner/repo extra",
]) {{
  const res = testRepoUrl(bad);
  const exp = "https://github.com/isyanpcr/LokaRPG/issues/new?";
  assert.ok(res.startsWith(exp), "Failed to reject: " + bad);
}}
console.log("QA_URL_OK");
""",
        encoding="utf-8",
    )
    proc = subprocess.run([node_bin, str(probe)], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
    assert "QA_URL_OK" in proc.stdout


# ── [P2] MCP server mixed-slash, symlink/UNC, source_lang & provider norm ────


def test_r6_mcp_server_path_guards_source_lang_and_provider_norm(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lokarpg import mcp_server

    # Mixed-slash device-namespace path must be rejected before resolve().
    with pytest.raises(ValueError, match="UNC|device-namespace"):
        mcp_server._validate_project_dir(r"\??/C:/Windows")

    # Symlink / reparse point check before resolve().
    fake_dir = tmp_path / "link_proj"
    fake_dir.mkdir()
    monkeypatch.setattr(mcp_server, "is_reparse_or_symlink", lambda p: Path(p) == fake_dir)
    with pytest.raises(ValueError, match="[Ss]ymlink|reparse|UNC"):
        mcp_server._validate_project_dir(str(fake_dir))

    # Post-resolve UNC check catches resolved UNC path.
    monkeypatch.setattr(mcp_server, "is_reparse_or_symlink", lambda _p: False)
    real_dir = tmp_path / "real_proj"
    real_dir.mkdir()
    orig_resolve = Path.resolve

    def fake_resolve(self: Path, *args: object, **kwargs: object) -> Path:
        if self == real_dir:
            return Path(r"\\evil-server\share\game")
        return orig_resolve(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "resolve", fake_resolve)
    with pytest.raises(ValueError, match="UNC|device-namespace"):
        mcp_server._validate_project_dir(str(real_dir))
    monkeypatch.setattr(Path, "resolve", orig_resolve)

    # source_lang forwarded to extract_project and provider normalized in mcp_estimate_cost.
    data_dir = tmp_path / "mz" / "data"
    data_dir.mkdir(parents=True)
    (tmp_path / "mz" / "package.json").write_text('{"name":"r6"}', encoding="utf-8")
    (data_dir / "System.json").write_text(
        json.dumps({"gameTitle": "R6", "currencyUnit": "G"}),
        encoding="utf-8",
    )
    (data_dir / "MapInfos.json").write_text(
        json.dumps([None, {"id": 1, "name": "M1"}]),
        encoding="utf-8",
    )
    (data_dir / "Map001.json").write_text(
        json.dumps({"displayName": "M1", "events": [None]}),
        encoding="utf-8",
    )
    for fname in (
        "Actors.json",
        "Classes.json",
        "Skills.json",
        "Items.json",
        "Weapons.json",
        "Armors.json",
        "Enemies.json",
        "Troops.json",
        "States.json",
        "CommonEvents.json",
    ):
        (data_dir / fname).write_text("[null]", encoding="utf-8")

    seen_langs: list[str] = []
    orig_extract = mcp_server.extract_project

    def spy_extract(profile: object, *, source_lang: str = "en", **kwargs: object) -> object:
        seen_langs.append(source_lang)
        return orig_extract(profile, source_lang=source_lang, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(mcp_server, "extract_project", spy_extract)
    proj = str(tmp_path / "mz")
    mcp_server.mcp_scan_project(proj, source_lang="ja")
    mcp_server.mcp_list_units(proj, source_lang="en")
    est = mcp_server.mcp_estimate_cost(proj, provider="  GEMINI  ", source_lang="ja")
    assert est["provider"] == "gemini"
    mcp_server.mcp_get_glossary_template(proj, source_lang="en")
    assert seen_langs == ["ja", "en", "ja", "en"]


# ── [P2] Docs parity: README_EN.md free of internal sprint labels ────────────


def test_r6_readme_en_no_internal_wave_jargon_and_zero_em_dash() -> None:
    readme_id = README_MD.read_text(encoding="utf-8")
    readme_en = README_EN_MD.read_text(encoding="utf-8")
    assert "\u2014" not in readme_id
    assert "\u2014" not in readme_en
    assert not re.search(r"\bWave\s+\d+\b", readme_en, re.IGNORECASE)
    assert "LokaBench-ID Lite" in readme_en
    assert "v0.4.8" in readme_en
