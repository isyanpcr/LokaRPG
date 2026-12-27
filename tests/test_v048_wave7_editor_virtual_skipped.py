"""Wave 7 v0.4.8 TDD tests: SQLite list_editor_units, Skipped Inspector, virtual scroll, IME."""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest
from conftest import async_wait_until

from lokarpg.core.cache import TranslationCache, build_cache_key, hash_source_text
from lokarpg.core.models import CacheEntry, UnitProgressRecord
from lokarpg.web.job_manager import JobManager
from lokarpg.web.server import create_app


def _make_mz_game(root: Path) -> Path:
    data_dir = root / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    (root / "package.json").write_text('{"name":"w7"}', encoding="utf-8")
    (data_dir / "System.json").write_text(
        json.dumps({"gameTitle": "W7 Test", "currencyUnit": "G"}),
        encoding="utf-8",
    )
    (data_dir / "MapInfos.json").write_text(
        json.dumps([None, {"id": 1, "name": "Capital"}]),
        encoding="utf-8",
    )
    (data_dir / "Map001.json").write_text(
        json.dumps(
            {
                "displayName": "Capital",
                "width": 10,
                "height": 10,
                "events": [
                    None,
                    {
                        "id": 1,
                        "name": "EV001",
                        "pages": [
                            {
                                "list": [
                                    {"code": 101, "indent": 0, "parameters": ["Actor1", 0, 0, 2]},
                                    {"code": 401, "indent": 0, "parameters": ["Welcome traveler!"]},
                                    {"code": 401, "indent": 0, "parameters": ["HP"]},
                                    {
                                        "code": 357,
                                        "indent": 0,
                                        "parameters": ["Plugin", "Cmd", "Desc", {}],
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
    return root


def test_w7_cache_query_editor_units_page_filters_and_search(tmp_path: Path) -> None:
    db_path = tmp_path / "editor_page.db"
    with TranslationCache(db_path) as cache:
        job_id = "job-w7-page"
        cache.create_job(
            job_id=job_id,
            project_root=tmp_path,
            mode="ai",
            provider="openai_compat",
            model_id="gpt-6-luna",
            config={},
            total_units=3,
        )
        rows = [
            (
                "u1",
                "Map001.json",
                "Welcome knight",
                "Selamat datang kesatria",
                "translated",
                "ai_cerdas",
                [],
            ),
            ("u2", "Map001.json", "HP", "HP", "skipped", "draft_mt", []),
            (
                "u3",
                "Map002.json",
                "Dragon flame rises",
                "Api naga bangkit",
                "translated",
                "human_edit",
                ["qa_length_ratio"],
            ),
        ]
        entries: list[CacheEntry] = []
        progress: list[UnitProgressRecord] = []
        for uid, fname, src, dst, status, origin, flags in rows:
            ck = build_cache_key(
                mode="ai",
                provider="openai_compat",
                model_id="gpt-6-luna",
                prompt_ver="v1",
                glossary_hash="none",
                pronoun_matrix_hash="none",
                style_guide_hash="none",
                speaker_id="Hero",
                context_bucket="DIALOGUE",
                normalized_source=src,
            )
            entries.append(
                CacheEntry(
                    cache_key=ck,
                    source_hash=hash_source_text(src),
                    context_bucket="DIALOGUE",
                    speaker_id="Hero",
                    mode="ai",
                    provider="openai_compat",
                    model_id="gpt-6-luna",
                    source_text=src,
                    translated_text=dst,
                    origin=origin,  # type: ignore[arg-type]
                    qa_flags=tuple(flags),
                )
            )
            progress.append(
                UnitProgressRecord(
                    job_id=job_id,
                    unit_id=uid,
                    file_name=fname,
                    cache_key=ck,
                    status=status,  # type: ignore[arg-type]
                )
            )
        cache.upsert_translations(entries)
        cache.register_job_units(job_id, progress)

        # File filter
        page_f, total_f = cache.query_editor_units_page(job_id, file="Map002.json")
        assert total_f == 1
        assert page_f[0]["unit_id"] == "u3"

        # Status filter
        page_ed, total_ed = cache.query_editor_units_page(job_id, status="edited")
        assert total_ed == 1
        assert page_ed[0]["unit_id"] == "u3"

        # Short query (< 3 chars) LIKE fallback
        page_q2, total_q2 = cache.query_editor_units_page(job_id, q="HP")
        assert total_q2 == 1
        assert page_q2[0]["unit_id"] == "u2"

        # >= 3 char FTS5 trigram query
        page_q3, total_q3 = cache.query_editor_units_page(job_id, q="dragon flame")
        assert total_q3 == 1
        assert page_q3[0]["unit_id"] == "u3"

        # Flag filter
        page_fl, total_fl = cache.query_editor_units_page(job_id, flag="qa_length_ratio")
        assert total_fl == 1
        assert page_fl[0]["unit_id"] == "u3"


def test_w7_skipped_inspector_endpoint(tmp_path: Path) -> None:
    game_root = _make_mz_game(tmp_path / "game")

    def free_handler(request: httpx.Request) -> httpx.Response:
        queries = parse_qs(request.content.decode("utf-8"))["q"]
        return httpx.Response(200, json=[f"ID: {q}" for q in queries])

    jm = JobManager(transport=httpx.MockTransport(free_handler), keepalive_interval=0.05)

    async def run() -> dict[str, object]:
        app = create_app(port=18470, session_token="w7-tok", job_manager=jm)
        headers = {"X-Local-Token": "w7-tok"}
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://127.0.0.1:18470",
            ) as client,
        ):
            scan_resp = await client.post(
                "/api/scan",
                headers=headers,
                json={"project_path": str(game_root)},
            )
            assert scan_resp.status_code == 200
            scan_id = scan_resp.json()["scan_id"]
            start_resp = await client.post(
                "/api/jobs",
                headers=headers,
                json={"scan_id": scan_id, "mode": "free"},
            )
            assert start_resp.status_code in (200, 201, 202)
            job_id = start_resp.json()["job_id"]

            async def _poll_completed() -> bool:
                st = await client.get(f"/api/jobs/{job_id}", headers=headers)
                if st.status_code != 200:
                    return False
                status = st.json().get("status")
                if status == "completed":
                    return True
                if status in ("failed", "cancelled", "paused"):
                    raise AssertionError(f"Job ended unexpectedly: {st.json()}")
                return False

            await async_wait_until(
                _poll_completed,
                timeout=10.0,
                interval=0.05,
                message="Timed out waiting for job completion",
            )
            resp = await client.get(f"/api/jobs/{job_id}/skipped", headers=headers)
            assert resp.status_code == 200
            return resp.json()

    data = asyncio.run(run())
    assert "items" in data
    assert "total" in data
    assert "mz_plugin_commands_skipped" in data
    assert "commands_skipped_asset_bound" in data


@pytest.mark.node
def test_w7_vendor_virtual_core_csp_safe_and_editor_ime_guard() -> None:
    static_dir = Path(__file__).resolve().parents[1] / "src" / "lokarpg" / "web" / "static"
    vendor_path = static_dir / "vendor" / "tanstack-virtual-core.js"
    editor_path = static_dir / "editor.js"
    index_path = static_dir.parent / "templates" / "index.html"

    assert vendor_path.is_file()
    vendor_src = vendor_path.read_text(encoding="utf-8")
    editor_src = editor_path.read_text(encoding="utf-8")
    index_src = index_path.read_text(encoding="utf-8")

    # Vendor loaded via local CSP-safe script tag.
    assert "/static/vendor/tanstack-virtual-core.js" in index_src
    # Editor uses TanStackVirtualCore + SVG height spacer + IME guard.
    assert "TanStackVirtualCore" in editor_src
    assert "virtual-spacer" in editor_src
    assert "activeComposingUnitId" in editor_src
    assert "btn-skipped-inspector" in index_src or "skipped-inspector" in index_src

    # Zero DOM sinks in editor.js and vendor.
    for src, label in ((editor_src, "editor.js"), (vendor_src, "tanstack-virtual-core.js")):
        for sink in (
            "innerHTML",
            "outerHTML",
            "insertAdjacentHTML",
            "document.write",
            "eval(",
            "new Function",
            ".style.",
            "cssText",
            "javascript:",
        ):
            assert sink not in src, f"Forbidden sink {sink!r} in {label}"

    node_bin = shutil.which("node")
    if node_bin:
        with tempfile.TemporaryDirectory() as td:
            probe = Path(td) / "vc_probe.js"
            probe.write_text(
                f"""
require({json.dumps(str(vendor_path))});
const assert = require("assert");
const {{
  Virtualizer,
  elementScroll,
  observeElementOffset,
  observeElementRect,
}} = globalThis.TanStackVirtualCore;
const v = new Virtualizer({{
  count: 2000,
  getScrollElement: () => null,
  estimateSize: () => 88,
  overscan: 4,
  scrollToFn: elementScroll,
  observeElementOffset,
  observeElementRect,
  onChange: () => {{}},
}});
assert.strictEqual(v.getTotalSize(), 2000 * 88);
console.log("VC_OK");
""",
                encoding="utf-8",
            )
            proc = subprocess.run(
                [node_bin, str(probe)], capture_output=True, text=True, check=False
            )
            assert proc.returncode == 0, proc.stderr
            assert "VC_OK" in proc.stdout
