"""Wave 8 v0.4.8 TDD tests: SSOT QA, Preset Cards, Hidden Gems, Mobile 390x844 & hygiene."""

from __future__ import annotations

import re
from pathlib import Path
from typing import get_args

import httpx
import pytest

from lokarpg.cli_ui import _EXTRA_FLAG_LABELS, QA_FLAG_LABELS
from lokarpg.core.models import GameStyleProfile, QAFlagCode
from lokarpg.core.qa import _NON_CORE_FLAG_SEVERITY, QA_FLAG_SEVERITY
from lokarpg.web.job_manager import JobManager
from lokarpg.web.security import CredentialStore
from lokarpg.web.server import create_app

REPO_ROOT = Path(__file__).resolve().parents[1]
APP_JS = REPO_ROOT / "src" / "lokarpg" / "web" / "static" / "app.js"
EDITOR_JS = REPO_ROOT / "src" / "lokarpg" / "web" / "static" / "editor.js"
STYLES_CSS = REPO_ROOT / "src" / "lokarpg" / "web" / "static" / "styles.css"
INDEX_HTML = REPO_ROOT / "src" / "lokarpg" / "web" / "templates" / "index.html"
HEADERS = {"X-Local-Token": "w8-tok", "Origin": "http://127.0.0.1:18470"}


def _make_app() -> httpx.ASGITransport:
    store = CredentialStore(environ={})
    jm = JobManager(credential_store=store)
    app = create_app(port=18470, session_token="w8-tok", credential_store=store, job_manager=jm)
    return httpx.ASGITransport(app=app)


def _extract_js_str_map(src: str, const_name: str) -> dict[str, str]:
    match = re.search(rf"const {const_name} = \{{(.*?)\}};", src, re.DOTALL)
    assert match is not None, const_name
    pairs = re.findall(r'([a-z0-9_]+):\s*"((?:\\.|[^"\\])*)"', match.group(1))
    return {k: v.replace('\\"', '"') for k, v in pairs}


@pytest.mark.anyio
async def test_w8_api_meta_ssot_qa_metadata_and_parity() -> None:
    transport = _make_app()
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://127.0.0.1:18470",
    ) as client:
        resp = await client.get("/api/meta", headers=HEADERS)
        assert resp.status_code == 200
        data = resp.json()

    all_codes = set(get_args(QAFlagCode))
    assert len(all_codes) == 32
    assert data["qa_flags"] == QA_FLAG_SEVERITY
    assert data["qa_flags"]["qa_voice_archetype_drift_warning"] == "low"
    assert data["qa_flags"]["qa_hapax_typo_warning"] == "low"
    assert data["non_core_flags"] == _NON_CORE_FLAG_SEVERITY
    assert data["labels"] == QA_FLAG_LABELS
    assert data["extra_labels"] == _EXTRA_FLAG_LABELS

    # Parity across cli_ui.py, qa.py, and app.js fallback maps.
    assert set(QA_FLAG_LABELS.keys()) == all_codes
    assert QA_FLAG_LABELS["qa_voice_archetype_drift_warning"]
    assert QA_FLAG_LABELS["qa_hapax_typo_warning"]

    app_src = APP_JS.read_text(encoding="utf-8")
    js_labels = _extract_js_str_map(app_src, "QA_FLAG_LABELS")
    js_extra = _extract_js_str_map(app_src, "EXTRA_FLAG_LABELS")
    js_sev = _extract_js_str_map(app_src, "QA_FLAG_SEVERITY")
    assert js_labels == QA_FLAG_LABELS
    assert js_extra == _EXTRA_FLAG_LABELS
    assert js_sev["qa_voice_archetype_drift_warning"] == "low"
    assert js_sev["qa_hapax_typo_warning"] == "low"
    assert {**QA_FLAG_SEVERITY, **_NON_CORE_FLAG_SEVERITY} == {
        **js_sev,
        "editor_line_overflow": "medium",
        "editor_unbalanced_brackets": "medium",
        "editor_double_space": "low",
    }
    assert "/api/meta" in app_src


@pytest.mark.anyio
async def test_w8_serialize_glossary_preserves_and_updates_wave6_fields() -> None:
    base_profile = GameStyleProfile(
        version=1,
        game_title="Test RPG",
        genre_and_tone="Fantasi ringan",
        sfx_mode="keep",
        formal_speakers=("Raja",),
        slang_allowlist=("bro", "gas"),
    )
    base_yaml = base_profile.to_yaml()

    transport = _make_app()
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://127.0.0.1:18470",
    ) as client:
        # 1. Editing a glossary term preserves sfx_mode, formal_speakers, and slang_allowlist.
        r_keep = await client.post(
            "/api/glossary/serialize",
            headers=HEADERS,
            json={
                "target": "profile",
                "base_yaml": base_yaml,
                "glossary": [
                    {
                        "source": "Mana",
                        "target": "Mana",
                        "mode": "keep",
                        "origin": "profile",
                        "edited": True,
                    }
                ],
                "dirty": True,
            },
        )
        assert r_keep.status_code == 200
        parsed_keep = GameStyleProfile.from_yaml(r_keep.json()["yaml"])
        assert parsed_keep.sfx_mode == "keep"
        assert parsed_keep.formal_speakers == ("Raja",)
        assert parsed_keep.slang_allowlist == ("bro", "gas")

        # 2. Explicit meta.sfx_mode override updates sfx_mode while preserving other fields.
        r_upd = await client.post(
            "/api/glossary/serialize",
            headers=HEADERS,
            json={
                "target": "profile",
                "base_yaml": base_yaml,
                "glossary": [],
                "meta": {"sfx_mode": "hybrid"},
                "dirty": True,
            },
        )
        assert r_upd.status_code == 200
        parsed_upd = GameStyleProfile.from_yaml(r_upd.json()["yaml"])
        assert parsed_upd.sfx_mode == "hybrid"
        assert parsed_upd.formal_speakers == ("Raja",)
        assert parsed_upd.slang_allowlist == ("bro", "gas")


def test_w8_hidden_gems_markup_and_payload_wiring() -> None:
    html = INDEX_HTML.read_text(encoding="utf-8")
    app_src = APP_JS.read_text(encoding="utf-8")

    # Controls live inside #advanced-settings-disclosure.
    adv_match = re.search(
        r'<details id="advanced-settings-disclosure"[^>]*>(.*?)</fieldset>',
        html,
        re.DOTALL,
    )
    assert adv_match is not None
    adv_html = adv_match.group(1)
    assert 'id="compat-options-disclosure"' in adv_html
    assert 'id="select-layout-profile"' in adv_html
    assert 'value="joiplay-safe"' in adv_html
    assert 'id="chk-save-safe"' in adv_html
    assert 'id="select-sfx-mode"' in adv_html
    for opt in ("localize", "keep", "hybrid"):
        assert f'value="{opt}"' in adv_html

    # Retry quarantined controls in resume panel and Step 4.
    assert 'id="chk-retry-quarantined"' in html
    assert 'id="btn-retry-quarantined"' in html

    # app.js forwards layout_profile, save_safe, and retry_quarantined.
    assert "body.layout_profile" in app_src
    assert "body.save_safe" in app_src
    assert "retry_quarantined" in app_src
    assert "select-sfx-mode" in app_src


def test_w8_preset_cards_markup_order_and_chrome_user_gesture() -> None:
    html = INDEX_HTML.read_text(encoding="utf-8")
    app_src = APP_JS.read_text(encoding="utf-8")

    preset_idx = html.find('id="quickstart-preset-grid"')
    switcher_idx = html.find('class="mode-switcher"')
    assert preset_idx != -1
    assert switcher_idx != -1
    assert preset_idx < switcher_idx

    preset_block = html[preset_idx:switcher_idx]
    for preset_id in ("free", "local", "value", "quality"):
        assert f'data-preset="{preset_id}"' in preset_block

    # Preserve existing #panel-mode-free -> #panel-mode-ai -> #advanced-settings-disclosure order.
    assert re.search(
        r'<div id="panel-mode-free"[^>]*>.*?</div>\s*<div id="panel-mode-ai"',
        html,
        re.DOTALL,
    )

    # Chrome Built-in gesture MUST run before any async confirmation modal inside startJob.
    start_job_match = re.search(
        r"async function startJob\(mode\)\s*\{(.*?)\n  \}", app_src, re.DOTALL
    )
    assert start_job_match is not None
    start_body = start_job_match.group(1)
    chrome_call = start_body.find("prepareChromeTranslatorForGesture")
    confirm_call = start_body.find("openConfirmModal")
    assert chrome_call != -1
    assert confirm_call != -1
    assert chrome_call < confirm_call

    # Preset card labels & badge helper stay free of raw token pricing jargon.
    assert "deepseek-preset-status" in html
    assert "Sedang Jam Hemat" in app_src


def test_w8_mobile_390_css_csp_and_app_js_hygiene() -> None:
    css = STYLES_CSS.read_text(encoding="utf-8")
    html = INDEX_HTML.read_text(encoding="utf-8")
    app_src = APP_JS.read_text(encoding="utf-8")
    ed_src = EDITOR_JS.read_text(encoding="utf-8")

    # Single consolidated @media (max-width: 640px) block + dedicated <= 420px block.
    assert len(re.findall(r"@media\s*\(\s*max-width:\s*640px\s*\)", css)) == 1
    assert re.search(r"@media\s*\(\s*max-width:\s*420px\s*\)", css) is not None

    # Touch target >= 44px for .btn and .btn-link on mobile.
    m640 = re.search(r"@media\s*\(\s*max-width:\s*640px\s*\)\s*\{(.*?)\n\}", css, re.DOTALL)
    assert m640 is not None
    m640_body = m640.group(1)
    assert ".btn" in m640_body
    assert ".btn-link" in m640_body
    assert "min-height: 44px" in m640_body

    # Skipped inspector wraps long unspaced strings safely.
    skip_css = re.search(r"\.skipped-inspector-panel\s*\{([^}]*)\}", css)
    assert skip_css is not None
    assert "overflow-wrap: anywhere" in skip_css.group(1)
    assert "editor-replace-sample" in ed_src[ed_src.find("skipped-inspector-list") :]

    # Preset grid collapses to 1 column on mobile.
    assert ".preset-grid" in css
    assert ".preset-grid" in m640_body

    # Error alert helper routes raw err.message through localizeErrorMessage.
    assert "function showErrorAlert(" in app_src
    assert "showAlert(err.message)" not in app_src

    # Strict CSP and zero DOM sinks.
    assert not re.search(r"<[a-z][^>]*\sstyle\s*=", html, re.IGNORECASE)
    assert not re.search(r"\son[a-z]+\s*=", html, re.IGNORECASE)
    for name, src in (("app.js", app_src), ("editor.js", ed_src)):
        for sink in (
            "innerHTML",
            "outerHTML",
            "insertAdjacentHTML",
            "document.write",
            "eval(",
            "new Function",
            ".style.",
            "cssText",
            "setAttribute('on",
            'setAttribute("on',
            "javascript:",
        ):
            assert sink not in src, f"{sink!r} found in {name}"
