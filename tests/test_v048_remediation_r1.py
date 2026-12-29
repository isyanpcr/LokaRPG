"""TDD regression tests for LokaRPG v0.4.8 Remediation Batch R1.

Covers:
- P0 #1: vendor/tanstack-virtual-core.js process.env browser crash
- P0 #2: retry_quarantined resuming completed job spawns worker & UI wiring
- P0 #3: Gemini :batchGenerateContent payload nesting under batch.inputConfig.requests.requests
- P0 #4: _execute_native_batch_api partial failure quarantines missing items (no KeyError)
- P1 #22: Editor Virtual Scroll lifecycle (_didMount/_willUpdate, scroll container, focus kept)
- P1 #23: WYSIWYG Face Portrait uses bridge.apiFetch + FileReader data URL (CSP + X-Local-Token)
- P1 #24: sfx_mode preserves existing profile glossary & forwards on /api/jobs without profile_yaml
- P1 #25: preset === "local" activates "ai" mode (100% offline Ollama, no Google Translate leak)
- P2 #47: build_preview_layout expands \\N[n], \\P[n], \\V[n], \\G, \\R[base,ruby] (layout parity)
- P2 #48: WYSIWYG modal Escape close, lastPreviewData reset, DPR scaling, max-height/scroll/wrap CSS
- P2 #49: Mobile <=640px >=44px touch targets & zero DOM sinks / inline styles
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from conftest import wait_until
from fastapi.testclient import TestClient
from pydantic import SecretStr

from lokarpg.core.cache import TranslationCache
from lokarpg.core.layout import TextWidthMeasurer
from lokarpg.core.models import (
    DatabaseTerms,
    FontInfo,
    GameStyleProfile,
    GlossaryTerm,
    LayoutConfig,
    PluginFlags,
    ProjectProfile,
    TranslationItem,
    UnitProgressRecord,
)
from lokarpg.core.preview_assets import build_preview_layout
from lokarpg.core.shield import tokenize_mv_escapes
from lokarpg.translators.ai_client import AIProviderConfig
from lokarpg.translators.ai_translator import AITranslator
from lokarpg.translators.batch_api import BatchJobItem, NativeBatchRunner
from lokarpg.web.job_manager import JobManager
from lokarpg.web.security import CredentialStore
from lokarpg.web.server import create_app

REPO_ROOT = Path(__file__).resolve().parents[1]
WEB_DIR = REPO_ROOT / "src" / "lokarpg" / "web"
STATIC_DIR = WEB_DIR / "static"
VENDOR_VC = STATIC_DIR / "vendor" / "tanstack-virtual-core.js"
APP_JS = STATIC_DIR / "app.js"
EDITOR_JS = STATIC_DIR / "editor.js"
STYLES_CSS = STATIC_DIR / "styles.css"
INDEX_HTML = WEB_DIR / "templates" / "index.html"
HEADERS = {"X-Local-Token": "r1-tok", "Origin": "http://127.0.0.1:18470"}


def _make_minimal_mz_project(root: Path) -> Path:
    data_dir = root / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    (root / "package.json").write_text('{"name":"r1"}', encoding="utf-8")
    (data_dir / "System.json").write_text(
        json.dumps(
            {
                "gameTitle": "R1 Test Game",
                "locale": "en_US",
                "currencyUnit": "GP",
                "advanced": {"fontSize": 26, "uiAreaWidth": 816},
            }
        ),
        encoding="utf-8",
    )
    (data_dir / "Actors.json").write_text(
        json.dumps([None, {"id": 1, "name": "Alden"}, {"id": 2, "name": "Lyra"}]),
        encoding="utf-8",
    )
    (data_dir / "MapInfos.json").write_text(
        json.dumps([None, {"id": 1, "name": "Town"}]),
        encoding="utf-8",
    )
    (data_dir / "Map001.json").write_text(
        json.dumps(
            {
                "displayName": "Town",
                "events": [
                    None,
                    {
                        "id": 1,
                        "name": "EV001",
                        "pages": [
                            {
                                "list": [
                                    {
                                        "code": 101,
                                        "indent": 0,
                                        "parameters": ["Actor1", 0, 0, 2, "Alden"],
                                    },
                                    {
                                        "code": 401,
                                        "indent": 0,
                                        "parameters": ["Hello traveler!"],
                                    },
                                    {
                                        "code": 401,
                                        "indent": 0,
                                        "parameters": ["Safe journey ahead."],
                                    },
                                    {"code": 0, "indent": 0, "parameters": []},
                                ]
                            }
                        ],
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    for fname in (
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
    return root


def _make_profile_for_preview(tmp_path: Path) -> ProjectProfile:
    return ProjectProfile(
        project_root=tmp_path,
        app_root=tmp_path,
        data_dir=tmp_path / "data",
        game_title="Preview Parity",
        engine="mz",
        currency_unit="GP",
        database=DatabaseTerms(
            terms_by_table={"Actors": ("Alden", "Alexandria")},
            actor_names_by_id={1: "Alden", 2: "Alexandria"},
        ),
        font=FontInfo(),
        plugins=PluginFlags(),
    )


def _extract_media_640(css: str) -> str:
    blocks = re.findall(r"@media\s*\(\s*max-width:\s*640px\s*\)\s*\{(.*?)\n\}", css, re.DOTALL)
    assert len(blocks) == 1, (
        f"Expected exactly 1 @media (max-width: 640px) block, got {len(blocks)}"
    )
    return blocks[0]


def test_r1_p0_tanstack_virtual_no_process_env_and_virtual_scroll_lifecycle() -> None:
    vendor_src = VENDOR_VC.read_text(encoding="utf-8")
    editor_src = EDITOR_JS.read_text(encoding="utf-8")
    css = STYLES_CSS.read_text(encoding="utf-8")

    # P0 #1: no unbundled process.env reference anywhere in vendored browser IIFE.
    assert "process.env" not in vendor_src

    # Verify in Node with `process` absent (simulates real Chromium browser global).
    node_bin = shutil.which("node")
    if node_bin:
        with tempfile.TemporaryDirectory() as td:
            probe = Path(td) / "browser_sim.js"
            probe.write_text(
                f"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");
const code = fs.readFileSync({json.dumps(str(VENDOR_VC))}, "utf8");
const sandbox = {{
  console,
  Date,
  Math,
  Set,
  Map,
  WeakMap,
  Array,
  Object,
  Number,
  String,
  Boolean,
  JSON,
  Promise,
  setTimeout,
  clearTimeout,
  requestAnimationFrame: (cb) => setTimeout(cb, 0),
  cancelAnimationFrame: (id) => clearTimeout(id),
}};
sandbox.globalThis = sandbox;
sandbox.window = sandbox;
vm.runInNewContext(code, sandbox, {{ filename: "tanstack-virtual-core.js" }});
const vc = sandbox.TanStackVirtualCore;
assert.ok(vc && typeof vc.Virtualizer === "function");
const v = new vc.Virtualizer({{
  count: 50,
  getScrollElement: () => null,
  estimateSize: () => 132,
  overscan: 4,
  scrollToFn: vc.elementScroll,
  observeElementOffset: vc.observeElementOffset,
  observeElementRect: vc.observeElementRect,
  onChange: () => {{}},
}});
const unmount = v._didMount();
v._willUpdate();
assert.strictEqual(v.getTotalSize(), 50 * 132);
unmount();
console.log("BROWSER_VC_OK");
""",
                encoding="utf-8",
            )
            proc = subprocess.run(
                [node_bin, str(probe)], capture_output=True, text=True, check=False
            )
            assert proc.returncode == 0, proc.stderr
            assert "BROWSER_VC_OK" in proc.stdout

    # P1 #22: editor.js mounts/updates TanStack Virtualizer and preserves focused textarea node.
    assert "._didMount()" in editor_src
    assert "._willUpdate()" in editor_src
    assert "activeElement" in editor_src or "focusedRow" in editor_src

    # .editor-unit-list must be a bounded scrollable container.
    list_css = re.search(r"\.editor-unit-list\s*\{([^}]*)\}", css)
    assert list_css is not None
    list_body = list_css.group(1)
    assert "overflow-y: auto" in list_body
    assert "max-height:" in list_body


@pytest.mark.anyio
async def test_r1_p0_retry_quarantined_resumes_completed_job_and_spawns_worker(
    tmp_path: Path,
) -> None:
    game_root = _make_minimal_mz_project(tmp_path / "game")
    store = CredentialStore(environ={})
    jm = JobManager(credential_store=store)
    scan = await jm.register_scan(project_path=game_root, source_lang="en")

    # Seed a completed job with 1 translated + 1 quarantined unit in SQLite.
    snap = await jm.start_job(scan_id=scan.scan_id, mode="free")
    job_id = snap.job_id
    job = jm._get_job(job_id)
    assert job.task is not None
    await job.task
    assert job.snapshot.status == "completed"
    old_task = job.task

    items = list(job.workspace.items)
    assert len(items) >= 2
    q_item = items[0]
    with jm._open_workspace_cache(job.workspace) as cache:
        existing_prog = {r.unit_id: r for r in cache.list_job_progress(job_id)}
        q_rec = existing_prog[q_item.unit_id]
        cache.mark_unit_progress(
            [
                UnitProgressRecord(
                    job_id=job_id,
                    unit_id=q_rec.unit_id,
                    file_name=q_rec.file_name,
                    cache_key=q_rec.cache_key,
                    status="quarantined",
                    error_detail="simulated_failure",
                )
            ]
        )
    jm._update_snapshot(
        job,
        status="completed",
        quarantined_units=1,
        translated_units=max(0, job.snapshot.translated_units - 1),
    )

    spawned_flags: list[bool] = []
    orig_run_job = jm._run_job

    async def spy_run_job(target_job: Any) -> None:
        spawned_flags.append(True)
        assert target_job.resume_existing_db is True
        await orig_run_job(target_job)

    jm._run_job = spy_run_job  # type: ignore[method-assign]
    resumed = await jm.resume_job_async(job_id, retry_quarantined=True)
    assert resumed.status == "running"
    assert job.task is not None
    assert job.task is not old_task

    await asyncio.wait_for(job.task, timeout=10.0)
    assert spawned_flags == [True]
    assert job.snapshot.status == "completed"
    assert jm.has_running_job() is None

    # Verify UI wiring in app.js for Step 4 retry_quarantined button.
    app_src = APP_JS.read_text(encoding="utf-8")
    busy_match = re.search(r"function setResumeBusy\(busy\)\s*\{(.*?)\n  \}", app_src, re.DOTALL)
    assert busy_match is not None
    assert "btn-retry-quarantined" in busy_match.group(1)

    exec_match = re.search(
        r"async function executeResume\(payload\)\s*\{(.*?)\n    \}",
        app_src,
        re.DOTALL,
    )
    assert exec_match is not None
    assert "goToStep(3)" in exec_match.group(1)


def test_r1_p0_gemini_batch_schema_and_partial_failure_quarantine(tmp_path: Path) -> None:
    # P0 #3: Gemini :batchGenerateContent nests requests inside batch.inputConfig.requests.requests.
    captured_bodies: list[dict[str, Any]] = []

    def g_schema_handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST" and req.url.path.endswith(":batchGenerateContent"):
            body = json.loads(req.content.decode("utf-8"))
            captured_bodies.append(body)
            return httpx.Response(200, json={"name": "batches/r1-123"})
        if req.method == "GET" and req.url.path.endswith("/batches/r1-123"):
            return httpx.Response(
                200,
                json={
                    "name": "batches/r1-123",
                    "metadata": {"state": "JOB_STATE_SUCCEEDED"},
                    "response": {
                        "inlinedResponses": {
                            "inlinedResponses": [
                                {
                                    "metadata": {"key": "b0"},
                                    "response": {
                                        "candidates": [{"content": {"parts": [{"text": "ok-0"}]}}]
                                    },
                                }
                            ]
                        }
                    },
                },
            )
        return httpx.Response(404)

    cfg = AIProviderConfig(
        provider="gemini",
        model_id="gemini-3.5-flash-lite",
        api_key=SecretStr("gk-r1"),
        output_format="jsonl",
        use_batch_api=True,
    )
    runner = NativeBatchRunner(
        cfg,
        transport=httpx.MockTransport(g_schema_handler),
        work_dir=tmp_path / "runner_work",
        poll_interval_s=0.0,
    )
    out = asyncio.run(
        runner.run_batch_job(
            [BatchJobItem(custom_id="b0", system_prompt="sys", user_prompt="usr0")]
        )
    )
    assert out == {"b0": "ok-0"}
    assert len(captured_bodies) == 1
    sent = captured_bodies[0]
    assert "requests" not in sent
    nested = sent["batch"]["inputConfig"]["requests"]["requests"]
    assert isinstance(nested, list) and len(nested) == 1
    assert nested[0]["metadata"]["key"] == "b0"

    # P0 #4: partial failure (item 1 omitted) quarantines item 1 instead of raising KeyError.
    def g_partial_handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST" and req.url.path.endswith(":batchGenerateContent"):
            body = json.loads(req.content.decode("utf-8"))
            req_key = body["batch"]["inputConfig"]["requests"]["requests"][0]["metadata"]["key"]
            return httpx.Response(200, json={"name": f"batches/p-{req_key}"})
        if req.method == "GET" and "/batches/p-" in req.url.path:
            req_key = req.url.path.split("/batches/p-", 1)[1]
            # Only return row id=0; omit row id=1 to simulate partial failure.
            payload = json.dumps({"id": 0, "text": "Halo kesatria!"}, ensure_ascii=False)
            return httpx.Response(
                200,
                json={
                    "name": f"batches/p-{req_key}",
                    "metadata": {"state": "JOB_STATE_SUCCEEDED"},
                    "response": {
                        "inlinedResponses": {
                            "inlinedResponses": [
                                {
                                    "metadata": {"key": req_key},
                                    "response": {
                                        "candidates": [{"content": {"parts": [{"text": payload}]}}]
                                    },
                                }
                            ]
                        }
                    },
                },
            )
        return httpx.Response(404)

    cache = TranslationCache(tmp_path / "partial.db")
    try:
        translator = AITranslator(
            cfg,
            cache=cache,
            transport=httpx.MockTransport(g_partial_handler),
            work_dir=tmp_path / "partial_work",
            use_short_phrases=False,
        )
        items = [
            TranslationItem(unit_id="u1", source_text="Hello knight!", bucket="DIALOGUE"),
            TranslationItem(unit_id="u2", source_text="Guard the gate!", bucket="DIALOGUE"),
        ]
        batch_res = asyncio.run(translator.translate_batch(items))
        by_id = {r.unit_id: r for r in batch_res.results}
        assert set(by_id.keys()) == {"u1", "u2"}
        assert by_id["u1"].translated_text == "Halo kesatria!"
        assert by_id["u1"].quarantined is False
        assert by_id["u2"].quarantined is True
        assert by_id["u2"].translated_text == "Guard the gate!"
    finally:
        cache.close()


def test_r1_p1_wysiwyg_face_apifetch_data_url_escape_expansion_and_modal_a11y(
    tmp_path: Path,
) -> None:
    editor_src = EDITOR_JS.read_text(encoding="utf-8")

    # P1 #23: loadFaceImage uses bridge.apiFetch + FileReader.readAsDataURL (no bare img.src).
    load_face_match = re.search(
        r"function loadFaceImage\(faceUrl\)\s*\{(.*?)\n  \}",
        editor_src,
        re.DOTALL,
    )
    assert load_face_match is not None
    load_face_body = load_face_match.group(1)
    assert "apiFetch" in load_face_body
    assert "FileReader" in load_face_body
    assert "readAsDataURL" in load_face_body
    assert "img.src = faceUrl" not in load_face_body

    # P2 #48: openWysiwygPreview clears stale lastPreviewData, DPR scaling & Escape close.
    open_match = re.search(
        r"async function openWysiwygPreview\(unit, draftText\)\s*\{(.*?)\n  \}",
        editor_src,
        re.DOTALL,
    )
    assert open_match is not None
    open_body = open_match.group(1)
    reset_idx = open_body.find("lastPreviewData = null")
    fetch_idx = open_body.find("bridge.apiFetch(")
    assert reset_idx != -1 and fetch_idx != -1 and reset_idx < fetch_idx
    assert "devicePixelRatio" in editor_src
    assert "setTransform" in editor_src
    assert "wysiwyg-preview-modal" in editor_src[editor_src.find('e.key !== "Escape"') :]

    # P2 #47: build_preview_layout expands \N[1], \P[2], \V[1], \G, \R[漢字,かんじ] like layout.py.
    profile = _make_profile_for_preview(tmp_path)
    cfg = LayoutConfig(box_width=816, padding=36, font_size=26, line_height=36)
    measurer = TextWidthMeasurer(profile, config=cfg, force_fallback=True)
    sample = r"Hero \N[1] & \P[2] has \V[1]\G \R[漢字,かんじ]"
    preview = build_preview_layout(sample, cfg, measurer, has_face=False)
    rendered_text = "".join(tok["text"] for tok in preview["lines"][0]["tokens"])
    assert "Alden" in rendered_text
    assert "Alexandria" in rendered_text
    assert "9999" in rendered_text
    assert "GP" in rendered_text
    assert "漢字" in rendered_text
    assert "かんじ" not in rendered_text
    assert r"\N[1]" not in rendered_text
    assert r"\P[2]" not in rendered_text
    assert r"\V[1]" not in rendered_text
    assert r"\G" not in rendered_text
    assert r"\R[" not in rendered_text
    expected_w, _ = measurer.measure_tokens(tokenize_mv_escapes(sample))
    assert preview["lines"][0]["width_px"] == pytest.approx(round(expected_w, 2), abs=0.05)


def test_r1_p1_sfx_mode_preserves_glossary_and_local_preset_uses_ai_mode(
    tmp_path: Path,
) -> None:
    def _free_handler(request: httpx.Request) -> httpx.Response:
        queries = parse_qs(request.content.decode("utf-8")).get("q") or request.url.params.get_list(
            "q"
        )
        return httpx.Response(200, json=[f"Terjemahan: {q}" for q in queries])

    game_root = _make_minimal_mz_project(tmp_path / "game")
    store = CredentialStore(environ={})
    jm = JobManager(credential_store=store, transport=httpx.MockTransport(_free_handler))
    app = create_app(port=18470, session_token="r1-tok", credential_store=store, job_manager=jm)

    base_profile = GameStyleProfile(
        version=1,
        game_title="Glossary Keep RPG",
        genre_and_tone="Fantasi",
        sfx_mode="localize",
        glossary={
            "Sword": GlossaryTerm(target="Pedang", mode="translate", category="Item"),
        },
    )
    base_yaml = base_profile.to_yaml()

    with TestClient(app, base_url="http://127.0.0.1:18470") as client:
        # P1 #24a: glossary=None preserves base_profile.glossary while updating meta.sfx_mode.
        r_ser = client.post(
            "/api/glossary/serialize",
            headers=HEADERS,
            json={
                "target": "profile",
                "base_yaml": base_yaml,
                "glossary": None,
                "meta": {"sfx_mode": "keep"},
                "dirty": True,
            },
        )
        assert r_ser.status_code == 200
        updated = GameStyleProfile.from_yaml(r_ser.json()["yaml"])
        assert updated.sfx_mode == "keep"
        assert "Sword" in updated.glossary
        assert updated.glossary["Sword"].target == "Pedang"

        # P1 #24b: /api/jobs accepts sfx_mode even when profile_yaml is empty/omitted.
        scan_resp = client.post(
            "/api/scan",
            headers=HEADERS,
            json={"project_path": str(game_root)},
        )
        assert scan_resp.status_code == 200
        scan_id = scan_resp.json()["scan_id"]
        start_resp = client.post(
            "/api/jobs",
            headers=HEADERS,
            json={"scan_id": scan_id, "mode": "free", "sfx_mode": "keep"},
        )
        assert start_resp.status_code in (200, 201, 202)
        job_id = start_resp.json()["job_id"]

        def _terminal_snapshot() -> dict[str, Any] | None:
            st = client.get(f"/api/jobs/{job_id}", headers=HEADERS)
            if st.status_code != 200:
                return None
            data = st.json()
            if data.get("status") in ("completed", "failed", "cancelled", "paused"):
                return data
            return None

        final_snap = wait_until(
            _terminal_snapshot,
            timeout=15.0,
            interval=0.05,
            message=f"job {job_id} did not reach terminal status",
        )
        assert final_snap["status"] == "completed"
        job = jm._get_job(job_id)
        assert job.sfx_mode == "keep"
        assert job.style_profile is not None
        assert job.style_profile.sfx_mode == "keep"

    # P1 #24c + P1 #25 in app.js
    app_src = APP_JS.read_text(encoding="utf-8")
    sfx_handler = re.search(
        r'sfxModeSel\.addEventListener\("change", async \(\) => \{(.*?)\n      \}\);',
        app_src,
        re.DOTALL,
    )
    assert sfx_handler is not None
    assert "glossary: null" in sfx_handler.group(1)
    assert "glossary: []" not in sfx_handler.group(1)
    assert "body.sfx_mode" in app_src

    local_branch = re.search(
        r'else if \(preset === "local"\)\s*\{(.*?)\}\s*else if \(preset === "value"\)',
        app_src,
        re.DOTALL,
    )
    assert local_branch is not None
    assert 'setMode("ai")' in local_branch.group(1)
    assert 'setMode("hybrid")' not in local_branch.group(1)


def test_r1_p2_mobile_44px_touch_targets_and_csp_zero_sinks() -> None:
    css = STYLES_CSS.read_text(encoding="utf-8")
    html = INDEX_HTML.read_text(encoding="utf-8")
    m640_body = _extract_media_640(css)

    # P2 #49: Mobile <=640px >=44px touch targets on Step 2 inputs/selects, filter trigger & drawer.
    for selector in (
        "#editor-flag-filter-trigger",
        "#ai-api-key",
        "#select-sfx-mode",
        "#select-layout-profile",
        "#ai-temperature",
        "#input-custom-glossary",
        "#input-custom-qa-rules",
        ".glossary-drawer-tab",
        ".glossary-drawer-search",
        ".glossary-drawer-table input",
        ".glossary-drawer-table select",
    ):
        assert selector in m640_body, f"Missing {selector!r} in @media (max-width: 640px)"

    # P2 #48: .wysiwyg-modal-card max-height + overflow-y: auto & .confirm-modal-actions flex-wrap.
    modal_card = re.search(r"\.wysiwyg-modal-card\s*\{([^}]*)\}", css)
    assert modal_card is not None
    assert "max-height:" in modal_card.group(1)
    assert "overflow-y: auto" in modal_card.group(1)

    modal_actions = re.search(r"\.confirm-modal-actions\s*\{([^}]*)\}", css)
    assert modal_actions is not None
    assert "flex-wrap: wrap" in modal_actions.group(1)

    # Zero inline styles/handlers in index.html & zero DOM sinks across ALL static/*.js files.
    assert not re.search(r"<[a-z][^>]*\sstyle\s*=", html, re.IGNORECASE)
    assert not re.search(r"\son[a-z]+\s*=", html, re.IGNORECASE)
    js_files = sorted(STATIC_DIR.rglob("*.js"))
    assert js_files
    for js_path in js_files:
        src = js_path.read_text(encoding="utf-8")
        for sink in (
            "innerHTML",
            "outerHTML",
            "insertAdjacentHTML",
            "document.write",
            "eval(",
            ".style.",
            "cssText",
            "new Function",
            "javascript:",
            "setAttribute('on",
            'setAttribute("on',
        ):
            assert sink not in src, f"Forbidden sink {sink!r} in {js_path.name}"
