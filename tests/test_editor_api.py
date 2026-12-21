from __future__ import annotations

import asyncio
import json
import zipfile
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest
from conftest import async_wait_until

from lokarpg.core.builder import _build_unit_manual_xlsx_key
from lokarpg.core.cache import TranslationCache
from lokarpg.web.job_manager import JobManager
from lokarpg.web.server import create_app

FIXTURE_ROOT = Path(__file__).resolve().parent / "fixtures" / "sample_mv_game"
HEADERS = {"X-Local-Token": "ed-tok", "Origin": "http://127.0.0.1:18470"}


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


async def _run_completed_free_job(
    tmp_path: Path,
    *,
    extra_map_infos: list[object] | None = None,
) -> tuple[httpx.AsyncClient, JobManager, str, Path, httpx.ASGITransport, object]:
    game_root = _copy_fixture_game(tmp_path / "game")
    if extra_map_infos is not None:
        (game_root / "www" / "data" / "MapInfos.json").write_text(
            json.dumps(extra_map_infos, ensure_ascii=False),
            encoding="utf-8",
        )

    def free_handler(request: httpx.Request) -> httpx.Response:
        queries = parse_qs(request.content.decode("utf-8"))["q"]
        return httpx.Response(200, json=[f"ID: {q}" for q in queries])

    jm = JobManager(transport=httpx.MockTransport(free_handler), keepalive_interval=0.05)
    app = create_app(port=18470, session_token="ed-tok", job_manager=jm)
    return (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:18470"
        ),
        jm,
        "ed-tok",
        game_root,
        httpx.ASGITransport(app=app),
        app,
    )


async def _start_and_wait_job(client: httpx.AsyncClient, game_root: Path) -> str:
    scan_resp = await client.post(
        "/api/scan",
        headers=HEADERS,
        json={"project_path": str(game_root), "provider": "gemini"},
    )
    assert scan_resp.status_code == 200
    scan_id = scan_resp.json()["scan_id"]

    job_resp = await client.post(
        "/api/jobs",
        headers=HEADERS,
        json={"scan_id": scan_id, "mode": "free"},
    )
    assert job_resp.status_code == 200
    job_id = job_resp.json()["job_id"]

    async def _poll_completed() -> bool:
        snap = (await client.get(f"/api/jobs/{job_id}", headers=HEADERS)).json()
        if snap["status"] == "completed":
            return True
        if snap["status"] in ("failed", "cancelled"):
            raise AssertionError(f"Job ended unexpectedly: {snap}")
        return False

    await async_wait_until(
        _poll_completed,
        timeout=10.0,
        interval=0.05,
        message="Timed out waiting for job completion",
    )
    return job_id


@pytest.mark.anyio
async def test_list_units_with_mapinfos_and_filters(tmp_path: Path) -> None:
    _, _, _, game_root, _, app = await _run_completed_free_job(tmp_path)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:18470",
        ) as client,
    ):
        job_id = await _start_and_wait_job(client, game_root)

        resp = await client.get(f"/api/jobs/{job_id}/units", headers=HEADERS)
        assert resp.status_code == 200
        data = resp.json()

        map_file = next(f for f in data["files"] if f["file_name"] == "Map001.json")
        assert map_file["display_name"] == "Silverbrook Village"
        assert data["summary"]["total"] > 0
        assert data["summary"]["artifacts_dirty"] is False

        # Filter by file & search query q + verify escape tags extracted.
        filtered = await client.get(
            f"/api/jobs/{job_id}/units",
            headers=HEADERS,
            params={"file": "Map001.json", "q": "Red Potion"},
        )
        assert filtered.status_code == 200
        items = filtered.json()["units"]
        assert len(items) >= 1
        tagged = next(u for u in items if "\\C[2]" in u["source_text"])
        assert "\\C[2]" in tagged["tags"]
        assert "\\N[2]" in tagged["tags"]
        assert tagged["line_count"] >= 1


@pytest.mark.anyio
async def test_patch_unit_saves_manual_key_and_rejects_broken_tags(tmp_path: Path) -> None:
    _, jm, _, game_root, _, app = await _run_completed_free_job(tmp_path)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:18470",
        ) as client,
    ):
        job_id = await _start_and_wait_job(client, game_root)
        units = (
            await client.get(
                f"/api/jobs/{job_id}/units",
                headers=HEADERS,
                params={"file": "Map001.json", "q": "Red Potion"},
            )
        ).json()["units"]
        target = next(u for u in units if "\\C[2]" in u["source_text"])
        orig_machine = target["machine_text"]

        # Broken tag must be rejected with HTTP 422 and NOT saved.
        bad_text = target["translated_text"].replace("\\N[2]", "")
        bad_resp = await client.patch(
            f"/api/jobs/{job_id}/units/{target['unit_id']}",
            headers=HEADERS,
            json={"translated_text": bad_text},
        )
        assert bad_resp.status_code == 422

        # Valid edit saves to unit_manual_key while preserving job_key machine text.
        good_text = target["translated_text"].replace("Red Potion", "Ramuan Merah")
        ok_resp = await client.patch(
            f"/api/jobs/{job_id}/units/{target['unit_id']}",
            headers=HEADERS,
            json={"translated_text": good_text},
        )
        assert ok_resp.status_code == 200
        payload = ok_resp.json()
        assert payload["artifacts_dirty"] is True
        assert payload["unit"]["translated_text"] == good_text
        assert payload["unit"]["machine_text"] == orig_machine
        assert payload["unit"]["origin"] == "human_edit"
        assert payload["unit"]["status"] == "edited"

        # Verify SQLite job_key row still holds original machine translation.
        db_path = jm._get_job(job_id).workspace.db_path
        with TranslationCache(db_path) as cache:
            prog = cache.get_unit_progress_map(job_id)[target["unit_id"]]
            job_entry = cache.get_translation(prog.cache_key)
            assert job_entry is not None
            assert job_entry.origin != "human_edit"
            assert job_entry.translated_text == orig_machine

            manual_key = _build_unit_manual_xlsx_key(
                target["unit_id"], target["speaker"], target["bucket"], target["source_text"]
            )
            manual_entry = cache.get_translation(manual_key)
            assert manual_entry is not None
            assert manual_entry.origin == "human_edit"
            assert manual_entry.translated_text == good_text


@pytest.mark.anyio
async def test_reset_unit_restores_machine_translation(tmp_path: Path) -> None:
    _, _, _, game_root, _, app = await _run_completed_free_job(tmp_path)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:18470",
        ) as client,
    ):
        job_id = await _start_and_wait_job(client, game_root)
        units = (
            await client.get(
                f"/api/jobs/{job_id}/units",
                headers=HEADERS,
                params={"file": "Map001.json", "q": "Silverbrook"},
            )
        ).json()["units"]
        target = units[0]
        edited_text = "Desa Perak Baru"

        patch_resp = await client.patch(
            f"/api/jobs/{job_id}/units/{target['unit_id']}",
            headers=HEADERS,
            json={"translated_text": edited_text},
        )
        assert patch_resp.status_code == 200
        assert patch_resp.json()["unit"]["origin"] == "human_edit"

        reset_resp = await client.post(
            f"/api/jobs/{job_id}/units/{target['unit_id']}/reset",
            headers=HEADERS,
        )
        assert reset_resp.status_code == 200
        reset_data = reset_resp.json()
        assert reset_data["artifacts_dirty"] is True
        assert reset_data["unit"]["translated_text"] == target["machine_text"]
        assert reset_data["unit"]["origin"] != "human_edit"


@pytest.mark.anyio
async def test_replace_preview_and_apply_protects_escape_codes(tmp_path: Path) -> None:
    _, _, _, game_root, _, app = await _run_completed_free_job(tmp_path)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:18470",
        ) as client,
    ):
        job_id = await _start_and_wait_job(client, game_root)

        # Edit one unit to include <Center> + \N[1] + \C[2] so tag safety is exercised directly.
        units = (
            await client.get(
                f"/api/jobs/{job_id}/units",
                headers=HEADERS,
                params={"file": "Map001.json", "q": "Red Potion"},
            )
        ).json()["units"]
        target = next(u for u in units if "\\N[2]" in u["source_text"])

        # Attempt to replace "N" with "X" — must NOT corrupt \N[2] or \C[2], only TEXT!
        preview = await client.post(
            f"/api/jobs/{job_id}/units/replace-preview",
            headers=HEADERS,
            json={
                "find": "Potion",
                "replace": "Elixir",
                "scope": "file",
                "file_name": "Map001.json",
                "case_sensitive": False,
                "whole_word": True,
            },
        )
        assert preview.status_code == 200
        p_data = preview.json()
        assert p_data["unit_count"] >= 1
        assert any("Elixir" in s["after"] and "\\N[2]" in s["after"] for s in p_data["samples"])

        # Also verify escape code letter 'C' is untouched when replacing 'C' -> 'Z'.
        esc_preview = await client.post(
            f"/api/jobs/{job_id}/units/replace-preview",
            headers=HEADERS,
            json={
                "find": "C[2]",
                "replace": "BROKEN",
                "scope": "file",
                "file_name": "Map001.json",
            },
        )
        assert esc_preview.status_code == 200
        assert esc_preview.json()["match_count"] == 0

        applied = await client.post(
            f"/api/jobs/{job_id}/units/replace-apply",
            headers=HEADERS,
            json={
                "find": "Potion",
                "replace": "Elixir",
                "scope": "file",
                "file_name": "Map001.json",
                "case_sensitive": False,
                "whole_word": True,
            },
        )
        assert applied.status_code == 200
        assert applied.json()["updated_count"] >= 1
        assert applied.json()["can_undo_batch"] is True

        after_units = (
            await client.get(
                f"/api/jobs/{job_id}/units",
                headers=HEADERS,
                params={"file": "Map001.json", "q": "Elixir"},
            )
        ).json()["units"]
        assert any(
            u["unit_id"] == target["unit_id"] and "\\C[2]" in u["translated_text"]
            for u in after_units
        )

        undo = await client.post(
            f"/api/jobs/{job_id}/units/undo-batch",
            headers=HEADERS,
        )
        assert undo.status_code == 200
        assert undo.json()["affected_count"] >= 1

        reverted = (
            await client.get(
                f"/api/jobs/{job_id}/units",
                headers=HEADERS,
                params={"file": "Map001.json", "q": "Elixir"},
            )
        ).json()["units"]
        assert reverted == []


@pytest.mark.anyio
async def test_reset_all_by_file_and_undo(tmp_path: Path) -> None:
    _, _, _, game_root, _, app = await _run_completed_free_job(tmp_path)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:18470",
        ) as client,
    ):
        job_id = await _start_and_wait_job(client, game_root)
        all_data = (await client.get(f"/api/jobs/{job_id}/units", headers=HEADERS)).json()
        other_file = next(
            f["file_name"] for f in all_data["files"] if f["file_name"] != "Map001.json"
        )
        map_units = (
            await client.get(
                f"/api/jobs/{job_id}/units",
                headers=HEADERS,
                params={"file": "Map001.json"},
            )
        ).json()["units"]
        other_units = (
            await client.get(
                f"/api/jobs/{job_id}/units",
                headers=HEADERS,
                params={"file": other_file},
            )
        ).json()["units"]

        await client.patch(
            f"/api/jobs/{job_id}/units/{map_units[0]['unit_id']}",
            headers=HEADERS,
            json={"translated_text": "Edit Peta Khusus"},
        )
        await client.patch(
            f"/api/jobs/{job_id}/units/{other_units[0]['unit_id']}",
            headers=HEADERS,
            json={"translated_text": "Edit File Lain Khusus"},
        )

        reset_resp = await client.post(
            f"/api/jobs/{job_id}/units/reset-all",
            headers=HEADERS,
            json={"scope": "file", "file_name": "Map001.json"},
        )
        assert reset_resp.status_code == 200
        assert reset_resp.json()["affected_count"] == 1
        assert reset_resp.json()["can_undo_batch"] is True

        # Map001 edit removed, other file edit remains intact.
        map_edited = (
            await client.get(
                f"/api/jobs/{job_id}/units",
                headers=HEADERS,
                params={"file": "Map001.json", "status": "edited"},
            )
        ).json()["units"]
        other_edited = (
            await client.get(
                f"/api/jobs/{job_id}/units",
                headers=HEADERS,
                params={"file": other_file, "status": "edited"},
            )
        ).json()["units"]
        assert map_edited == []
        assert len(other_edited) == 1

        undo_resp = await client.post(
            f"/api/jobs/{job_id}/units/undo-batch",
            headers=HEADERS,
        )
        assert undo_resp.status_code == 200
        map_restored = (
            await client.get(
                f"/api/jobs/{job_id}/units",
                headers=HEADERS,
                params={"file": "Map001.json", "status": "edited"},
            )
        ).json()["units"]
        assert len(map_restored) == 1
        assert map_restored[0]["translated_text"] == "Edit Peta Khusus"


@pytest.mark.anyio
async def test_editor_endpoints_reject_active_job_409(tmp_path: Path) -> None:
    game_root = _copy_fixture_game(tmp_path / "game")
    release_event = asyncio.Event()

    async def slow_handler(request: httpx.Request) -> httpx.Response:
        await release_event.wait()
        queries = parse_qs(request.content.decode("utf-8"))["q"]
        return httpx.Response(200, json=[f"ID: {q}" for q in queries])

    jm = JobManager(transport=httpx.MockTransport(slow_handler), keepalive_interval=0.05)
    app = create_app(port=18470, session_token="ed-tok", job_manager=jm)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:18470",
        ) as client,
    ):
        scan_id = (
            await client.post(
                "/api/scan",
                headers=HEADERS,
                json={"project_path": str(game_root), "provider": "gemini"},
            )
        ).json()["scan_id"]
        job_id = (
            await client.post(
                "/api/jobs",
                headers=HEADERS,
                json={"scan_id": scan_id, "mode": "free"},
            )
        ).json()["job_id"]

        resp_list = await client.get(f"/api/jobs/{job_id}/units", headers=HEADERS)
        resp_patch = await client.patch(
            f"/api/jobs/{job_id}/units/Map001:displayName",
            headers=HEADERS,
            json={"translated_text": "Tes"},
        )
        resp_rebuild = await client.post(f"/api/jobs/{job_id}/rebuild", headers=HEADERS)
        assert resp_list.status_code == 409
        assert resp_patch.status_code == 409
        assert resp_rebuild.status_code == 409

        release_event.set()
        await client.post(f"/api/jobs/{job_id}/cancel", headers=HEADERS)


@pytest.mark.anyio
async def test_rebuild_clears_dirty_and_updates_patch_zip(tmp_path: Path) -> None:
    _, _, _, game_root, _, app = await _run_completed_free_job(tmp_path)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:18470",
        ) as client,
    ):
        job_id = await _start_and_wait_job(client, game_root)
        units = (
            await client.get(
                f"/api/jobs/{job_id}/units",
                headers=HEADERS,
                params={"file": "Map001.json", "q": "Silverbrook"},
            )
        ).json()["units"]
        target = next(u for u in units if u["unit_id"] == "Map001:displayName")

        edited_name = "Desa Silverbrook Teredit"
        await client.patch(
            f"/api/jobs/{job_id}/units/{target['unit_id']}",
            headers=HEADERS,
            json={"translated_text": edited_name},
        )

        rebuild_resp = await client.post(f"/api/jobs/{job_id}/rebuild", headers=HEADERS)
        assert rebuild_resp.status_code == 200
        rb_data = rebuild_resp.json()
        assert rb_data["artifacts_dirty"] is False
        assert rb_data["job_id"] == job_id

        dl_resp = await client.get(f"/api/jobs/{job_id}/download/zip", headers=HEADERS)
        assert dl_resp.status_code == 200
        tmp_zip = tmp_path / "out.zip"
        tmp_zip.write_bytes(dl_resp.content)
        with zipfile.ZipFile(tmp_zip) as zf:
            map_json = json.loads(zf.read("www/data/Map001.json").decode("utf-8"))
            assert map_json["displayName"] == edited_name


@pytest.mark.anyio
async def test_filter_any_none_and_editor_soft_notes(tmp_path: Path) -> None:
    _, _, _, game_root, _, app = await _run_completed_free_job(tmp_path)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:18470",
        ) as client,
    ):
        job_id = await _start_and_wait_job(client, game_root)
        target_id = "Map001:displayName"
        dirty_text = 'Desa  Silverbrook ("Teredit'

        patch_resp = await client.patch(
            f"/api/jobs/{job_id}/units/{target_id}",
            headers=HEADERS,
            json={"translated_text": dirty_text},
        )
        assert patch_resp.status_code == 200
        patched_unit = patch_resp.json()["unit"]
        assert "editor_double_space" in patched_unit["qa_flags"]
        assert "editor_unbalanced_brackets" in patched_unit["qa_flags"]

        any_resp = await client.get(
            f"/api/jobs/{job_id}/units",
            headers=HEADERS,
            params={"flag": "__any__", "limit": 200},
        )
        assert any_resp.status_code == 200
        any_data = any_resp.json()
        any_ids = {u["unit_id"] for u in any_data["units"]}
        assert target_id in any_ids
        assert all(u["qa_flags"] for u in any_data["units"])
        assert any_data["qa_flag_counts"]["editor_double_space"] >= 1
        assert any_data["qa_flag_counts"]["editor_unbalanced_brackets"] >= 1

        none_resp = await client.get(
            f"/api/jobs/{job_id}/units",
            headers=HEADERS,
            params={"flag": "__none__", "limit": 200},
        )
        assert none_resp.status_code == 200
        none_data = none_resp.json()
        none_ids = {u["unit_id"] for u in none_data["units"]}
        assert target_id not in none_ids
        assert all(not u["qa_flags"] for u in none_data["units"])

        code_resp = await client.get(
            f"/api/jobs/{job_id}/units",
            headers=HEADERS,
            params={"flag": "editor_double_space"},
        )
        assert code_resp.status_code == 200
        code_units = code_resp.json()["units"]
        assert any(u["unit_id"] == target_id for u in code_units)
        assert all("editor_double_space" in u["qa_flags"] for u in code_units)


@pytest.mark.anyio
async def test_editor_units_uses_in_memory_cache_and_updates_on_edit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import lokarpg.web.job_manager as jm_mod

    orig_run_qa = jm_mod.run_qa
    qa_calls = 0

    def spy_run_qa(*args: object, **kwargs: object) -> object:
        nonlocal qa_calls
        qa_calls += 1
        return orig_run_qa(*args, **kwargs)

    monkeypatch.setattr(jm_mod, "run_qa", spy_run_qa)

    _, _, _, game_root, _, app = await _run_completed_free_job(tmp_path)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:18470",
        ) as client,
    ):
        job_id = await _start_and_wait_job(client, game_root)
        qa_calls = 0

        for params in (
            {"limit": 50},
            {"file": "Map001.json"},
            {"status": "translated"},
            {"flag": "__any__"},
        ):
            resp = await client.get(f"/api/jobs/{job_id}/units", headers=HEADERS, params=params)
            assert resp.status_code == 200
        assert qa_calls == 1

        target_id = "Map001:displayName"
        dirty_text = 'Desa  Silverbrook ("Teredit'
        patch_resp = await client.patch(
            f"/api/jobs/{job_id}/units/{target_id}",
            headers=HEADERS,
            json={"translated_text": dirty_text},
        )
        assert patch_resp.status_code == 200
        assert qa_calls == 1

        edited_resp = await client.get(
            f"/api/jobs/{job_id}/units",
            headers=HEADERS,
            params={"status": "edited"},
        )
        assert edited_resp.status_code == 200
        assert qa_calls == 1
        edited_data = edited_resp.json()
        assert any(
            u["unit_id"] == target_id and u["translated_text"] == dirty_text
            for u in edited_data["units"]
        )
        assert edited_data["qa_flag_counts"].get("editor_double_space", 0) >= 1

        reset_resp = await client.post(
            f"/api/jobs/{job_id}/units/reset-all",
            headers=HEADERS,
            json={"scope": "all"},
        )
        assert reset_resp.status_code == 200

        after_reset = await client.get(f"/api/jobs/{job_id}/units", headers=HEADERS)
        assert after_reset.status_code == 200
        assert qa_calls == 2
        assert not any(
            u["unit_id"] == target_id and u["status"] == "edited"
            for u in after_reset.json()["units"]
        )
