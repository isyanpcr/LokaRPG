from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import async_wait_until

from lokarpg.core.cache import TranslationCache
from lokarpg.core.models import (
    BatchTranslationResult,
    FreeEngineKind,
    JobSnapshot,
    TranslationItem,
)
from lokarpg.l10n.en_id.postedit import PostEditor
from lokarpg.translators.base import PauseableBackendError
from lokarpg.translators.chrome_bridge import ChromeBridgeTranslator
from lokarpg.translators.free_google import FreeGoogleTranslator
from lokarpg.web.job_manager import JobManager
from lokarpg.web.server import create_app

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURE_ROOT = REPO_ROOT / "tests" / "fixtures" / "sample_mv_game"


def _copy_fixture_game(dst_root: Path) -> Path:
    src_data = FIXTURE_ROOT / "www" / "data"
    dst_www = dst_root / "www"
    (dst_www / "data").mkdir(parents=True)
    (dst_www / "js" / "plugins").mkdir(parents=True)
    (dst_www / "fonts").mkdir(parents=True)
    for src_file in src_data.glob("*.json"):
        (dst_www / "data" / src_file.name).write_bytes(src_file.read_bytes())
    for rel in (Path("js") / "plugins.js", Path("fonts") / "gamefont.css"):
        src_p = FIXTURE_ROOT / "www" / rel
        if src_p.is_file():
            (dst_www / rel).write_bytes(src_p.read_bytes())
    return dst_root


def _auth_headers(token: str) -> dict[str, str]:
    return {"X-Local-Token": token, "Origin": "http://127.0.0.1:18470"}


def test_models_free_engine_kind_and_job_snapshot_default() -> None:
    engines: tuple[FreeEngineKind, ...] = ("google_free", "chrome_builtin")
    assert engines == ("google_free", "chrome_builtin")

    default_snap = JobSnapshot(
        job_id="job-1",
        scan_id="scan-1",
        mode="free",
        provider="google_free",
        model_id="clients5+gtx",
        status="queued",
    )
    assert default_snap.free_engine == "google_free"

    hybrid_snap = JobSnapshot(
        job_id="job-2",
        scan_id="scan-1",
        mode="hybrid",
        free_engine="chrome_builtin",
        provider="gemini",
        model_id="gemini-3.5-flash-lite",
        status="running",
    )
    assert hybrid_snap.free_engine == "chrome_builtin"
    assert hybrid_snap.provider == "gemini"
    assert hybrid_snap.model_id == "gemini-3.5-flash-lite"


def test_chrome_bridge_translator_pipeline_and_cache_isolation(tmp_path: Path) -> None:
    db_path = tmp_path / "cache.db"
    claimed_batches: list[dict[str, Any]] = []

    def _fake_translate(text: str) -> str:
        text = text.replace("Hello", "Halo")
        text = text.replace("hero", "pahlawan")
        text = text.replace("First line.", "Baris pertama.")
        text = text.replace("Second line.", "Baris kedua.")
        return text

    async def _run() -> tuple[BatchTranslationResult, BatchTranslationResult]:
        with TranslationCache(db_path) as cache:
            bridge = ChromeBridgeTranslator(
                cache=cache,
                post_editor=PostEditor(default_register="santai"),
                max_batch_items=20,
                max_batch_chars=2000,
                batch_timeout_seconds=5.0,
            )
            assert callable(getattr(bridge, "translate_batch", None))
            assert bridge.provider_name == "chrome_builtin"
            assert bridge.model_id == "chrome-translator-api"

            items = [
                TranslationItem(unit_id="u_sp", source_text="Thank goodness!", bucket="DIALOGUE"),
                TranslationItem(unit_id="u_menu", source_text="Back", bucket="UI_MENU"),
                TranslationItem(unit_id="u_choice", source_text="Back", bucket="CHOICE"),
                TranslationItem(
                    unit_id="u_esc",
                    source_text=r"\C[1]Hello\C[0] hero!",
                    bucket="DIALOGUE",
                    speaker="Actor1",
                ),
                TranslationItem(
                    unit_id="u_multi",
                    source_text="First line.\nSecond line.",
                    bucket="DIALOGUE",
                ),
            ]

            async def _consumer() -> None:
                while True:
                    batch = await bridge.claim_next_batch(timeout=0.5)
                    if batch is None:
                        await asyncio.sleep(0.01)
                        continue
                    claimed_batches.append(batch)
                    await bridge.submit_batch_result(
                        batch["batch_id"],
                        translations=[_fake_translate(t) for t in batch["texts"]],
                    )
                    if len(claimed_batches) >= 2:
                        return

            consumer_task = asyncio.create_task(_consumer())
            try:
                async with bridge:
                    first_res = await bridge.translate_batch(items)
            finally:
                consumer_task.cancel()
                await asyncio.gather(consumer_task, return_exceptions=True)

            # Second run should hit cache for all items without bridge calls.
            async with ChromeBridgeTranslator(
                cache=cache,
                post_editor=PostEditor(default_register="santai"),
            ) as bridge2:
                second_res = await bridge2.translate_batch(items)

            # FreeGoogleTranslator (free_html) must NOT share cache keys with chrome_builtin.
            async with FreeGoogleTranslator(
                cache=cache,
                transport=httpx.MockTransport(lambda _req: httpx.Response(200, json=["unused"])),
            ) as g_tr:
                key_chrome = bridge._build_key(items[3], "free_plain")
                key_google = g_tr._build_key(items[3], "free_html")
                assert key_chrome != key_google

            return first_res, second_res

    res1, res2 = asyncio.run(_run())
    assert len(claimed_batches) >= 1
    # Verify plain-text shielding (no HTML tags sent to Chrome Translator).
    for batch in claimed_batches:
        for txt in batch["texts"]:
            assert "<span" not in txt

    by_id = {r.unit_id: r for r in res1.results}
    assert by_id["u_sp"].translated_text == "Syukurlah!"
    assert by_id["u_menu"].translated_text == "Kembali"
    assert by_id["u_choice"].translated_text == "Mundur"
    assert r"\C[1]" in by_id["u_esc"].translated_text
    assert r"\C[0]" in by_id["u_esc"].translated_text
    assert "Halo" in by_id["u_esc"].translated_text
    assert by_id["u_multi"].translated_text == "Baris pertama.\nBaris kedua."
    assert res2.stats["cache_hits"] >= 4


def test_chrome_bridge_failed_indices_recovers_via_tier3_per_segment() -> None:
    async def _run() -> BatchTranslationResult:
        bridge = ChromeBridgeTranslator(batch_timeout_seconds=5.0)
        item = TranslationItem(
            unit_id="u_quota",
            source_text=r"First long sentence. \C[1]Second long sentence.\C[0]",
            bucket="DIALOGUE",
        )
        call_num = 0

        async def _consumer() -> None:
            nonlocal call_num
            while True:
                batch = await bridge.claim_next_batch(timeout=0.5)
                if batch is None:
                    await asyncio.sleep(0.01)
                    continue
                call_num += 1
                if call_num == 1:
                    # Simulate inputQuota failure on the full-item batch.
                    await bridge.submit_batch_result(
                        batch["batch_id"],
                        translations=["" for _ in batch["texts"]],
                        failed_indices=list(range(len(batch["texts"]))),
                    )
                else:
                    translated = [
                        t.replace("First long sentence.", "Kalimat pertama panjang.").replace(
                            "Second long sentence.", "Kalimat kedua panjang."
                        )
                        for t in batch["texts"]
                    ]
                    await bridge.submit_batch_result(batch["batch_id"], translations=translated)
                    return

        consumer_task = asyncio.create_task(_consumer())
        try:
            async with bridge:
                return await bridge.translate_batch([item])
        finally:
            consumer_task.cancel()
            await asyncio.gather(consumer_task, return_exceptions=True)

    res = asyncio.run(_run())
    assert len(res.results) == 1
    assert not res.results[0].quarantined
    assert "Kalimat pertama panjang." in res.results[0].translated_text
    assert r"\C[1]Kalimat kedua panjang.\C[0]" in res.results[0].translated_text


def test_chrome_bridge_timeout_raises_pauseable_error() -> None:
    async def _run() -> None:
        bridge = ChromeBridgeTranslator(batch_timeout_seconds=0.05)
        item = TranslationItem(unit_id="u1", source_text="Hello world!", bucket="DIALOGUE")
        async with bridge:
            with pytest.raises(PauseableBackendError):
                await bridge.translate_batch([item])

    asyncio.run(_run())


def test_chrome_bridge_close_and_cancel_unblock_waiters_cleanly() -> None:
    async def _run() -> None:
        bridge = ChromeBridgeTranslator(batch_timeout_seconds=5.0)
        claim_task = asyncio.create_task(bridge.claim_next_batch(timeout=5.0))
        for _ in range(5):
            await asyncio.sleep(0)
        await bridge.aclose()
        claimed = await asyncio.wait_for(claim_task, timeout=3.0)
        assert claimed is None

        bridge2 = ChromeBridgeTranslator(batch_timeout_seconds=5.0)
        item = TranslationItem(unit_id="u1", source_text="Hello hero!", bucket="DIALOGUE")
        tr_task = asyncio.create_task(bridge2.translate_batch([item]))
        for _ in range(5):
            await asyncio.sleep(0)
        await bridge2.aclose()
        with pytest.raises(PauseableBackendError):
            await asyncio.wait_for(tr_task, timeout=3.0)

    asyncio.run(_run())


@pytest.mark.anyio
async def test_web_api_client_batch_lifecycle_and_auth(tmp_path: Path) -> None:
    game_dir = _copy_fixture_game(tmp_path / "game")
    token = "bridge-tok-123"
    app = create_app(port=18470, session_token=token)
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18470") as client:
        scan_resp = await client.post(
            "/api/scan",
            headers=_auth_headers(token),
            json={"project_path": str(game_dir)},
        )
        assert scan_resp.status_code == 200
        scan_id = scan_resp.json()["scan_id"]

        # Auth check on client-batch endpoints.
        unauth_get = await client.get("/api/jobs/job-missing/client-batch")
        assert unauth_get.status_code == 403
        unauth_post = await client.post(
            "/api/jobs/job-missing/client-batch",
            json={"batch_id": "b1", "translations": []},
        )
        assert unauth_post.status_code == 403

        start_resp = await client.post(
            "/api/jobs",
            headers=_auth_headers(token),
            json={
                "scan_id": scan_id,
                "mode": "free",
                "free_engine": "chrome_builtin",
                "register": "santai",
            },
        )
        assert start_resp.status_code == 200
        job_data = start_resp.json()
        job_id = job_data["job_id"]
        assert job_data["free_engine"] == "chrome_builtin"
        assert job_data["provider"] == "chrome_builtin"
        assert job_data["model_id"] == "chrome-translator-api"

        seen_stale_409 = False

        async def _drive_client_batch() -> bool:
            nonlocal seen_stale_409
            poll = await client.get(
                f"/api/jobs/{job_id}/client-batch",
                headers=_auth_headers(token),
            )
            assert poll.status_code == 200
            payload = poll.json()
            if payload["status"] == "done":
                return True
            if payload["status"] == "idle":
                return False
            assert payload["status"] == "batch"
            assert payload["source_lang"] == "en"
            assert payload["target_lang"] == "id"
            if not seen_stale_409:
                stale = await client.post(
                    f"/api/jobs/{job_id}/client-batch",
                    headers=_auth_headers(token),
                    json={"batch_id": "wrong-batch-id", "translations": payload["texts"]},
                )
                assert stale.status_code == 409
                seen_stale_409 = True
            ok_submit = await client.post(
                f"/api/jobs/{job_id}/client-batch",
                headers=_auth_headers(token),
                json={
                    "batch_id": payload["batch_id"],
                    "translations": [f"Terjemahan {idx}" for idx in range(len(payload["texts"]))],
                },
            )
            assert ok_submit.status_code == 200
            return False

        await async_wait_until(
            _drive_client_batch,
            timeout=10.0,
            interval=0.05,
            message="Client batch bridge did not finish",
        )

        async def _poll_terminal() -> dict[str, Any] | None:
            st_resp = await client.get(f"/api/jobs/{job_id}", headers=_auth_headers(token))
            snap_payload: dict[str, Any] = st_resp.json()
            if snap_payload["status"] in ("completed", "failed", "cancelled"):
                return snap_payload
            return None

        final_snap = await async_wait_until(
            _poll_terminal,
            timeout=10.0,
            interval=0.05,
            message="Chrome bridge job did not reach terminal status",
        )

        assert final_snap is not None
        assert final_snap["status"] == "completed"
        assert final_snap["artifacts_ready"] is True

        after_done = await client.get(
            f"/api/jobs/{job_id}/client-batch",
            headers=_auth_headers(token),
        )
        assert after_done.status_code == 200
        assert after_done.json()["status"] == "done"


@pytest.mark.anyio
async def test_job_manager_hybrid_chrome_builtin_and_resume_to_google_free(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lokarpg.translators.ai_client import DEFAULT_RATE_LIMITS_BY_PROVIDER

    monkeypatch.setitem(DEFAULT_RATE_LIMITS_BY_PROVIDER, "gemini", (60000, None))
    game_dir = _copy_fixture_game(tmp_path / "game")
    map_path = game_dir / "www" / "data" / "Map001.json"
    map_data = json.loads(map_path.read_text(encoding="utf-8"))
    map_data["events"].append(
        {
            "id": 99,
            "name": "EV_CHOICE",
            "pages": [
                {
                    "list": [
                        {
                            "code": 102,
                            "indent": 0,
                            "parameters": [["Inspect the ancient crystal pedestal"], 1, 0, 2, 0],
                        },
                        {
                            "code": 402,
                            "indent": 0,
                            "parameters": [0, "Inspect the ancient crystal pedestal"],
                        },
                        {"code": 0, "indent": 1, "parameters": []},
                        {"code": 404, "indent": 0, "parameters": []},
                        {"code": 0, "indent": 0, "parameters": []},
                    ]
                }
            ],
        }
    )
    map_path.write_text(json.dumps(map_data), encoding="utf-8")

    def _ai_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        sys_text = body.get("systemInstruction", {}).get("parts", [{}])[0].get("text", "")
        if "localization director" in sys_text:
            payload = {
                "genre_and_tone": "Fantasi Netral",
                "pronoun_entries": [],
                "glossary_entries": [],
            }
            return httpx.Response(
                200,
                json={"candidates": [{"content": {"parts": [{"text": json.dumps(payload)}]}}]},
            )
        user_text = body["contents"][0]["parts"][0]["text"]
        items_block = user_text.split("TARGET ITEMS TO TRANSLATE:\n", 1)[-1]
        rows = [
            json.loads(line) for line in items_block.splitlines() if line.strip().startswith("{")
        ]
        trans = [{"id": r["id"], "text": f"ID: {r['text']}"} for r in rows]
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {"content": {"parts": [{"text": json.dumps({"translations": trans})}]}}
                ]
            },
        )

    def _google_handler(request: httpx.Request) -> httpx.Response:
        if "clients5.google.com" in str(request.url):
            from urllib.parse import parse_qs

            q_list = parse_qs(request.content.decode("utf-8")).get("q", [])
            return httpx.Response(200, json=[f"G:{q}" for q in q_list])
        return httpx.Response(200, json=[[["G:item"]]])

    def _dispatch_handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host or ""
        if "googleapis.com" in host and "translate" not in host:
            return _ai_handler(request)
        return _google_handler(request)

    from lokarpg.web.security import CredentialStore

    store = CredentialStore(
        keyring_backend=None, environ={"GEMINI_API_KEY": "AIzaFakeTestKey12345"}
    )
    jm = JobManager(
        credential_store=store,
        transport=httpx.MockTransport(_dispatch_handler),
    )
    try:
        scan = await jm.register_scan(project_path=game_dir, provider="gemini")
        snap = await jm.start_job(
            scan_id=scan.scan_id,
            mode="hybrid",
            free_engine="chrome_builtin",
            provider="gemini",
            model_id="gemini-3.5-flash-lite",
        )
        assert snap.free_engine == "chrome_builtin"
        assert snap.provider == "gemini"
        assert snap.model_id == "gemini-3.5-flash-lite"

        # Wait for first Chrome batch and send disconnect error to trigger pause.
        async def _claim_first_batch() -> dict[str, Any] | None:
            claimed_item = await jm.claim_client_batch(snap.job_id, timeout=0.1)
            if claimed_item is not None and claimed_item.get("status") == "batch":
                return claimed_item
            return None

        claimed = await async_wait_until(
            _claim_first_batch,
            timeout=10.0,
            interval=0.05,
            message="No Chrome client batch arrived",
        )
        assert claimed is not None and claimed["status"] == "batch"

        await jm.submit_client_batch(
            snap.job_id,
            batch_id=claimed["batch_id"],
            translations=[],
            error="Tab Chrome terputus",
        )

        paused_snap = await async_wait_until(
            lambda: s if (s := jm.get_snapshot(snap.job_id)).status == "paused" else None,
            timeout=10.0,
            interval=0.05,
            message="Chrome bridge job did not pause after disconnect error",
        )
        assert paused_snap.status == "paused"

        # Resume by switching free_engine back to google_free.
        resumed = jm.resume_job(snap.job_id, mode="free", free_engine="google_free")
        assert resumed.free_engine == "google_free"
        assert resumed.provider == "google_free"
        assert resumed.model_id == "clients5+gtx"

        done_snap = await async_wait_until(
            lambda: (
                s
                if (s := jm.get_snapshot(snap.job_id)).status
                in ("completed", "failed", "cancelled")
                else None
            ),
            timeout=10.0,
            interval=0.05,
            message="Resumed google_free job did not reach terminal status",
        )
        assert done_snap.status == "completed"
    finally:
        await jm.shutdown()


@pytest.mark.anyio
async def test_job_manager_cancel_chrome_builtin_does_not_hang(tmp_path: Path) -> None:
    game_dir = _copy_fixture_game(tmp_path / "game")
    jm = JobManager()
    try:
        scan = await jm.register_scan(project_path=game_dir)
        snap = await jm.start_job(
            scan_id=scan.scan_id,
            mode="free",
            free_engine="chrome_builtin",
        )

        # Wait until at least one batch is waiting in the bridge queue.
        async def _claim_waiting_batch() -> dict[str, Any] | None:
            claimed = await jm.claim_client_batch(snap.job_id, timeout=0.1)
            if claimed is not None and claimed.get("status") == "batch":
                return claimed
            return None

        await async_wait_until(
            _claim_waiting_batch,
            timeout=10.0,
            interval=0.02,
            message="No Chrome batch queued before cancel",
        )

        jm.cancel_job(snap.job_id)
        final_snap = await async_wait_until(
            lambda: s if (s := jm.get_snapshot(snap.job_id)).status == "cancelled" else None,
            timeout=10.0,
            interval=0.05,
            message="Cancelled Chrome bridge job did not reach cancelled status",
        )
        assert final_snap.status == "cancelled"
    finally:
        await jm.shutdown()


@pytest.mark.node
def test_web_ui_chrome_bridge_html_css_and_js_probe() -> None:
    html = (REPO_ROOT / "src/lokarpg/web/templates/index.html").read_text(encoding="utf-8")
    css = (REPO_ROOT / "src/lokarpg/web/static/styles.css").read_text(encoding="utf-8")
    app_js = (REPO_ROOT / "src/lokarpg/web/static/app.js").read_text(encoding="utf-8")

    assert "chrome_builtin" in html
    assert "google_free" in html
    assert "Google Chrome 138+" in html
    assert "Microsoft Edge 148+" in html
    assert ".choice-pill:disabled" in css or '.choice-pill[aria-disabled="true"]' in css
    assert "'Translator' in self" in app_js or '"Translator" in self' in app_js
    assert "Translator.create" in app_js
    assert "translator.destroy" in app_js or ".destroy()" in app_js

    node_bin = shutil.which("node")
    assert node_bin is not None

    probe = r"""
const fs = require("fs");
const assert = require("assert");
const code = fs.readFileSync(process.argv[1], "utf8");

function makeClassList(initial = []) {
  const set = new Set(initial);
  return {
    add: (...c) => c.forEach((x) => set.add(x)),
    remove: (...c) => c.forEach((x) => set.delete(x)),
    toggle: (c, force) => {
      if (force === undefined) {
        if (set.has(c)) { set.delete(c); return false; }
        set.add(c); return true;
      }
      if (force) set.add(c); else set.delete(c);
      return Boolean(force);
    },
    contains: (c) => set.has(c),
  };
}

function makeEl(id, extra = {}) {
  const attrs = {};
  const listeners = {};
  const children = [];
  return {
    id,
    value: "",
    checked: false,
    max: 100,
    textContent: "",
    className: "",
    disabled: false,
    open: false,
    readOnly: false,
    options: [],
    children,
    dataset: {},
    files: [],
    style: {},
    classList: makeClassList(extra.hidden ? ["hidden"] : []),
    setAttribute: (k, v) => { attrs[k] = String(v); if (k === "disabled") extra.disabled = true; },
    getAttribute: (k) => attrs[k] ?? null,
    removeAttribute: (k) => { delete attrs[k]; },
    addEventListener: (ev, fn) => { (listeners[ev] = listeners[ev] || []).push(fn); },
    click: async () => { for (const fn of (listeners.click || [])) await fn({ target: this }); },
    focus: () => {},
    select: () => {},
    remove: () => {},
    appendChild: (c) => { children.push(c); return c; },
    append: (...n) => children.push(...n),
    replaceChildren: (...n) => { children.length = 0; children.push(...n); },
    querySelector: () => makeEl(id + "-child"),
    querySelectorAll: () => [],
    getBoundingClientRect: () => ({ top: 10 }),
    ...extra,
  };
}

async function runScenario(withTranslator) {
  const ids = {};
  const byId = (id) => (ids[id] || (ids[id] = makeEl(id)));
  const freeEngineBtns = [
    makeEl("pill-gf", { dataset: { freeEngine: "google_free" } }),
    makeEl("pill-cb", { dataset: { freeEngine: "chrome_builtin" } }),
  ];
  const hybridFreeEngineBtns = [
    makeEl("hpill-gf", { dataset: { freeEngine: "google_free" } }),
    makeEl("hpill-cb", { dataset: { freeEngine: "chrome_builtin" } }),
  ];
  const allPills = [...freeEngineBtns, ...hybridFreeEngineBtns];
  allPills.forEach((p) => {
    const active = p.dataset.freeEngine === "google_free" ? "true" : "false";
    p.setAttribute("aria-pressed", active);
  });

  const calls = [];
  let destroyed = 0;
  let createdBeforeStart = false;
  let createdCount = 0;
  let batchReturned = false;

  const sandbox = {
    window: {
      __LOCAL_TOKEN__: "tok",
      sessionStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
      localStorage: { getItem: () => null, setItem: () => {} },
      addEventListener: () => {},
      matchMedia: () => ({ matches: false, addEventListener: () => {} }),
      setTimeout,
      clearTimeout,
      setInterval: () => 1,
      clearInterval: () => {},
    },
    document: {
      documentElement: { setAttribute: () => {}, getAttribute: () => "light" },
      visibilityState: "visible",
      getElementById: byId,
      querySelectorAll: (sel) => {
        if (sel.includes("free-engine-pill")) return allPills;
        return [];
      },
      querySelector: () => null,
      createElement: (tag) => makeEl(tag),
      addEventListener: (ev, fn) => { if (ev === "DOMContentLoaded") sandbox._domReady = fn; },
    },
    self: {},
    fetch: async (url, opts = {}) => {
      calls.push({ url, method: opts.method || "GET", body: opts.body });
      if (url === "/api/providers") return { ok: true, json: async () => ({ providers: {} }) };
      if (url === "/api/credentials") return { ok: true, json: async () => ({}) };
      if (url === "/api/jobs" && !opts.method) return { ok: true, json: async () => [] };
      if (url === "/api/scan") {
        return {
          ok: true,
          json: async () => ({
            scan_id: "s1",
            game_title: "G",
            translatable_units: 2,
            dialogue_blocks: 1,
            choice_groups: 0,
            scroll_blocks: 0,
            untouched_logic_total: 0,
            active_plugins: [],
            provider: "gemini",
            model_id: "m",
            estimated_cost: {
              min_usd: 0,
              max_usd: 0,
              input_tokens: 0,
              estimated_output_tokens_min: 0,
              estimated_output_tokens_max: 0,
              free_units: 2,
              ai_units: 0,
              skipped_units: 0,
            },
          }),
        };
      }
      if (url === "/api/jobs" && opts.method === "POST") {
        createdBeforeStart = createdCount > 0;
        return {
          ok: true,
          json: async () => ({
            job_id: "j1",
            scan_id: "s1",
            mode: "free",
            free_engine: "chrome_builtin",
            provider: "chrome_builtin",
            model_id: "chrome-translator-api",
            status: "running",
            total_units: 2,
            completed_units: 0,
          }),
        };
      }
      if (url === "/api/jobs/j1/client-batch" && (!opts.method || opts.method === "GET")) {
        if (!batchReturned) {
          batchReturned = true;
          return {
            ok: true,
            json: async () => ({
              status: "batch",
              batch_id: "b1",
              source_lang: "en",
              target_lang: "id",
              texts: ["Hello", "Too big"],
            }),
          };
        }
        return { ok: true, json: async () => ({ status: "done" }) };
      }
      if (url === "/api/jobs/j1/client-batch" && opts.method === "POST") {
        return { ok: true, json: async () => ({ status: "ok" }) };
      }
      if (url === "/api/jobs/j1/events") {
        const reader = { read: async () => ({ done: true }), cancel: async () => {} };
        return { ok: true, body: { getReader: () => reader } };
      }
      return { ok: true, json: async () => ({}) };
    },
    setTimeout,
    clearTimeout,
    setInterval: () => 1,
    clearInterval: () => {},
    AbortController,
    TextDecoder,
    BroadcastChannel: undefined,
    console,
  };

  if (withTranslator) {
    sandbox.Translator = {
      availability: async () => "downloadable",
      create: async (opts) => {
        createdCount += 1;
        if (opts && typeof opts.monitor === "function") {
          const listeners = {};
          opts.monitor({
            addEventListener: (ev, fn) => { listeners[ev] = fn; },
          });
          if (listeners.downloadprogress) {
            listeners.downloadprogress({ loaded: 0.5, total: 1 });
          }
        }
        return {
          inputQuota: 10,
          measureInputUsage: async (txt) => (txt === "Too big" ? 99 : 2),
          translate: async (txt) => "ID:" + txt,
          destroy: () => { destroyed += 1; },
        };
      },
    };
    sandbox.self.Translator = sandbox.Translator;
  }

  const vm = require("vm");
  const ctx = vm.createContext(sandbox);
  vm.runInContext(code, ctx);
  await sandbox._domReady();
  await new Promise((r) => setTimeout(r, 20));

  if (!withTranslator) {
    assert.strictEqual(freeEngineBtns[1].getAttribute("aria-disabled"), "true");
    return;
  }

  // Simulate scan present and selecting chrome_builtin then clicking start.
  byId("input-project-path").value = "D:/game";
  await byId("btn-scan-path").click();
  await freeEngineBtns[1].click();
  await byId("btn-start-free").click();
  await new Promise((r) => setTimeout(r, 40));

  assert.strictEqual(createdBeforeStart, true, "Translator.create must run before POST /api/jobs");
  const startCall = calls.find((c) => c.url === "/api/jobs" && c.method === "POST");
  assert(startCall, "POST /api/jobs must be called");
  assert.strictEqual(JSON.parse(startCall.body).free_engine, "chrome_builtin");
  const postBatch = calls.find((c) => c.url === "/api/jobs/j1/client-batch" && c.method === "POST");
  assert(postBatch, "POST /client-batch must be called");
  const submitted = JSON.parse(postBatch.body);
  assert.deepStrictEqual(submitted.failed_indices, [1]);
  assert.strictEqual(submitted.translations[0], "ID:Hello");
  assert(destroyed >= 1, "translator.destroy() must be called");
}

async function runReloadPauseScenario() {
  const ids = {};
  const byId = (id) => (ids[id] || (ids[id] = makeEl(id)));
  let pauseCalled = false;
  const sandbox = {
    window: {
      __LOCAL_TOKEN__: "tok",
      sessionStorage: {
        getItem: () => JSON.stringify({ scanId: "s1", jobId: "j_reload" }),
        setItem: () => {},
        removeItem: () => {},
      },
      localStorage: { getItem: () => null, setItem: () => {} },
      addEventListener: () => {},
      matchMedia: () => ({ matches: false, addEventListener: () => {} }),
      setTimeout,
      clearTimeout,
      setInterval: () => 1,
      clearInterval: () => {},
    },
    document: {
      documentElement: { setAttribute: () => {}, getAttribute: () => "light" },
      visibilityState: "visible",
      getElementById: byId,
      querySelectorAll: () => [],
      querySelector: () => null,
      createElement: (tag) => makeEl(tag),
      addEventListener: (ev, fn) => { if (ev === "DOMContentLoaded") sandbox._domReady = fn; },
    },
    self: {},
    fetch: async (url, opts = {}) => {
      if (url === "/api/providers") return { ok: true, json: async () => ({ providers: {} }) };
      if (url === "/api/credentials") return { ok: true, json: async () => ({}) };
      if (url === "/api/jobs/j_reload") {
        return {
          ok: true,
          json: async () => ({
            job_id: "j_reload",
            scan_id: "s1",
            mode: "free",
            free_engine: "chrome_builtin",
            provider: "chrome_builtin",
            model_id: "chrome-translator-api",
            status: "running",
            total_units: 5,
            completed_units: 1,
          }),
        };
      }
      if (url === "/api/jobs/j_reload/pause" && opts.method === "POST") {
        pauseCalled = true;
        return {
          ok: true,
          json: async () => ({
            job_id: "j_reload",
            scan_id: "s1",
            mode: "free",
            free_engine: "chrome_builtin",
            provider: "chrome_builtin",
            model_id: "chrome-translator-api",
            status: "paused",
            pause_reason: "user",
            total_units: 5,
            completed_units: 1,
          }),
        };
      }
      if (url === "/api/scans/s1") {
        return {
          ok: true,
          json: async () => ({
            scan_id: "s1",
            game_title: "G",
            translatable_units: 5,
            dialogue_blocks: 1,
            choice_groups: 0,
            scroll_blocks: 0,
            untouched_logic_total: 0,
            active_plugins: [],
            provider: "gemini",
            model_id: "m",
            estimated_cost: {
              min_usd: 0,
              max_usd: 0,
              input_tokens: 0,
              estimated_output_tokens_min: 0,
              estimated_output_tokens_max: 0,
              free_units: 5,
              ai_units: 0,
              skipped_units: 0,
            },
          }),
        };
      }
      return { ok: true, json: async () => ({}) };
    },
    setTimeout,
    clearTimeout,
    setInterval: () => 1,
    clearInterval: () => {},
    AbortController,
    TextDecoder,
    BroadcastChannel: undefined,
    console,
  };
  const vm = require("vm");
  vm.runInContext(code, vm.createContext(sandbox));
  await sandbox._domReady();
  await new Promise((r) => setTimeout(r, 40));
  assert.strictEqual(pauseCalled, true, "Reloading running chrome_builtin job must pause");
}

Promise.resolve()
  .then(() => runScenario(false))
  .then(() => runScenario(true))
  .then(() => runReloadPauseScenario())
  .then(() => process.exit(0))
  .catch((err) => { console.error(err); process.exit(1); });
"""
    proc = subprocess.run(
        [node_bin, "-e", probe, str(REPO_ROOT / "src/lokarpg/web/static/app.js")],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, (
        f"Node probe failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )


def test_chrome_bridge_anchors_outer_center_tag_and_preserves_inline_and_pause() -> None:
    sent_texts: list[str] = []

    def _fake_translate(text: str) -> str:
        if text == "Conquest Card Game":
            return "Permainan Kartu Conquest"
        return text

    async def _run() -> BatchTranslationResult:
        bridge = ChromeBridgeTranslator(batch_timeout_seconds=5.0)
        items = [
            TranslationItem(
                unit_id="u_center",
                source_text="<Center>Conquest Card Game",
                bucket="UI_MENU",
            ),
            TranslationItem(
                unit_id="u_inline",
                source_text="<hl>West<rhl>: Westwind Port<br>",
                bucket="DIALOGUE",
            ),
            TranslationItem(
                unit_id="u_lyra",
                source_text=r"\n<Lyra>Thank goodness!\. W-wait...\|",
                bucket="DIALOGUE",
            ),
        ]

        async def _consumer() -> None:
            while True:
                batch = await bridge.claim_next_batch(timeout=0.5)
                if batch is None:
                    await asyncio.sleep(0.01)
                    continue
                sent_texts.extend(batch["texts"])
                await bridge.submit_batch_result(
                    batch["batch_id"],
                    translations=[_fake_translate(t) for t in batch["texts"]],
                )
                return

        consumer_task = asyncio.create_task(_consumer())
        try:
            async with bridge:
                return await bridge.translate_batch(items)
        finally:
            consumer_task.cancel()
            await asyncio.gather(consumer_task, return_exceptions=True)

    res = asyncio.run(_run())
    assert sent_texts[0] == "Conquest Card Game"
    assert all("<Center>" not in txt for txt in sent_texts)
    by_id = {r.unit_id: r for r in res.results}
    assert by_id["u_center"].translated_text == "<Center>Permainan Kartu Conquest"
    assert by_id["u_inline"].translated_text == "<hl>West<rhl>: Westwind Port<br>"
    assert by_id["u_lyra"].translated_text == r"\n<Lyra>Thank goodness!\. W-wait...\|"
