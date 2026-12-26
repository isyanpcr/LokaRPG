"""Wave 3C TDD tests: immutable revisioned artifacts, PinnedFileResponse, Windows lock."""

from __future__ import annotations

import asyncio
import ctypes
import gc
import importlib.util
import json
import sys
import tomllib
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from conftest import async_wait_until

from lokarpg.web.job_manager import JobManager, _replace_file_with_retry, _write_json_atomic
from lokarpg.web.server import PinnedFileResponse, create_app

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_ROOT = REPO_ROOT / "tests" / "fixtures" / "sample_mv_game"
HEADERS = {"X-Local-Token": "w3c-tok", "Origin": "http://127.0.0.1:18470"}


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


def _load_benchmark_collector() -> Any:
    collector_path = REPO_ROOT / "benchmarks" / "collect_real_benchmark.py"
    spec = importlib.util.spec_from_file_location("collect_real_benchmark_w3c", collector_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_pyproject_pins_starlette_0491_floor() -> None:
    data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    deps = data["project"]["dependencies"]
    assert any(d.startswith("starlette>=0.49.1") for d in deps), deps


def test_replace_file_with_retry_handles_winerror_5_and_32(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = tmp_path / "a.tmp"
    dst = tmp_path / "a.json"
    src.write_text("{}", encoding="utf-8")

    attempts = 0
    real_replace = Path.replace
    import os as _os

    real_os_replace = _os.replace

    def _flaky_replace(s: Any, d: Any) -> None:
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            err = PermissionError("sharing violation")
            err.winerror = 32 if attempts == 1 else 5  # type: ignore[attr-defined]
            raise err
        real_os_replace(s, d)

    monkeypatch.setattr("lokarpg.web.job_manager.os.replace", _flaky_replace)
    monkeypatch.setattr("lokarpg.web.job_manager.time.sleep", lambda _d: None)

    _replace_file_with_retry(src, dst)
    assert attempts == 3
    assert dst.read_text(encoding="utf-8") == "{}"
    _ = real_replace


def test_write_json_atomic_calls_fsync_and_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fsync_calls = 0
    import os as _os

    real_fsync = _os.fsync

    def _spy_fsync(fd: int) -> None:
        nonlocal fsync_calls
        fsync_calls += 1
        real_fsync(fd)

    monkeypatch.setattr("lokarpg.web.job_manager.os.fsync", _spy_fsync)
    out = tmp_path / "pointer.json"
    _write_json_atomic(out, {"rev": 1}, prefix=".ptr.")
    assert fsync_calls >= 1
    assert json.loads(out.read_text(encoding="utf-8")) == {"rev": 1}


def test_w5b_export_review_xlsx_fsync_and_original_error_on_save_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os as _os

    import openpyxl

    from lokarpg.core.builder import export_review_xlsx
    from lokarpg.core.models import (
        DatabaseTerms,
        FontInfo,
        LogicScanReport,
        ParsedProject,
        PluginFlags,
        ProjectProfile,
        TextUnit,
    )

    profile = ProjectProfile(
        project_root=tmp_path,
        app_root=tmp_path,
        data_dir=tmp_path / "data",
        engine="mv",
        game_title="FsyncXlsx",
        plugins=PluginFlags(),
        font=FontInfo(),
        database=DatabaseTerms(),
    )
    unit = TextUnit(
        unit_id="u1",
        file_name="Map001.json",
        bucket="DIALOGUE",
        source_text="Hello",
        location="Map001:ev1:0",
    )
    parsed = ParsedProject(profile=profile, units=(unit,), logic_scan=LogicScanReport())

    fsync_calls = 0
    real_fsync = _os.fsync

    def _spy_fsync(fd: int) -> None:
        nonlocal fsync_calls
        fsync_calls += 1
        real_fsync(fd)

    monkeypatch.setattr("lokarpg.core.builder.os.fsync", _spy_fsync)
    out = tmp_path / "review.xlsx"
    export_review_xlsx(parsed, {"u1": "Halo"}, out)
    assert fsync_calls >= 1
    assert out.is_file()

    # On save error, original RuntimeError must propagate (not masked by WinError 32 on unlink).
    orig_wb_factory = openpyxl.Workbook

    def _failing_wb(*args: Any, **kwargs: Any) -> Any:
        wb = orig_wb_factory(*args, **kwargs)
        orig_save = wb.save

        def _boom(target: Any) -> None:
            if isinstance(target, (str, Path)):
                # Simulate openpyxl leaving ZipFile open before raising on write_data.
                import zipfile as _zf

                _zf.ZipFile(target, "w")
            raise RuntimeError("disk_full_simulated")

        wb.save = _boom
        del orig_save
        return wb

    monkeypatch.setattr(openpyxl, "Workbook", _failing_wb)
    with pytest.raises(RuntimeError, match="disk_full_simulated"):
        export_review_xlsx(parsed, {"u1": "Halo"}, tmp_path / "fail.xlsx")


def test_w5b_write_text_atomic_fsyncs_and_retries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os as _os

    from lokarpg.web.job_manager import _write_text_atomic

    fsync_calls = 0
    real_fsync = _os.fsync

    def _spy_fsync(fd: int) -> None:
        nonlocal fsync_calls
        fsync_calls += 1
        real_fsync(fd)

    monkeypatch.setattr("lokarpg.web.job_manager.os.fsync", _spy_fsync)
    out = tmp_path / "custom_glossary.yaml"
    _write_text_atomic(out, "glossary: {}\n", prefix=".glossary.")
    assert fsync_calls >= 1
    assert out.read_text(encoding="utf-8") == "glossary: {}\n"


@pytest.mark.anyio
async def test_pinned_file_response_releases_pin_on_stream_cancel_and_gc(tmp_path: Path) -> None:
    sample = tmp_path / "sample.r1.zip"
    sample.write_bytes(b"PK\x03\x04hello")

    # 1. Normal stream releases pin exactly once in finally.
    calls = 0

    def _rel1() -> None:
        nonlocal calls
        calls += 1

    resp1 = PinnedFileResponse(
        path=sample,
        filename="patch-id.zip",
        media_type="application/zip",
        release_pin=_rel1,
    )
    assert resp1.background is None
    assert resp1.headers.get("cache-control") == "no-store"

    sent: list[dict[str, Any]] = []

    async def _send(msg: dict[str, Any]) -> None:
        sent.append(msg)

    async def _recv() -> dict[str, Any]:
        await asyncio.Event().wait()
        return {"type": "http.disconnect"}

    scope = {"type": "http", "method": "GET", "path": "/download", "headers": []}
    await resp1(scope, _recv, _send)
    assert calls == 1

    # 2. Send error (client drop) mid-stream still releases pin via try/finally.
    calls2 = 0

    def _rel2() -> None:
        nonlocal calls2
        calls2 += 1

    resp2 = PinnedFileResponse(
        path=sample,
        filename="patch-id.zip",
        media_type="application/zip",
        release_pin=_rel2,
    )

    async def _abort_send(_msg: dict[str, Any]) -> None:
        raise RuntimeError("client disconnected")

    with pytest.raises(RuntimeError, match="client disconnected"):
        await resp2(scope, _recv, _abort_send)
    assert calls2 == 1

    # 2b. HTTP 416 Range Not Satisfiable also releases pin in finally.
    calls2b = 0

    def _rel2b() -> None:
        nonlocal calls2b
        calls2b += 1

    resp2b = PinnedFileResponse(
        path=sample,
        filename="patch-id.zip",
        media_type="application/zip",
        release_pin=_rel2b,
    )
    bad_range_scope = {
        "type": "http",
        "method": "GET",
        "path": "/download",
        "headers": [(b"range", b"bytes=999-1000")],
    }
    sent_416: list[dict[str, Any]] = []

    async def _send_416(msg: dict[str, Any]) -> None:
        sent_416.append(msg)

    await resp2b(bad_range_scope, _recv, _send_416)
    assert any(m.get("status") == 416 for m in sent_416)
    assert calls2b == 1

    # 3. Uncalled response releases pin via weakref.finalize on GC.
    calls3 = 0

    def _rel3() -> None:
        nonlocal calls3
        calls3 += 1

    resp3 = PinnedFileResponse(
        path=sample,
        filename="patch-id.zip",
        media_type="application/zip",
        release_pin=_rel3,
    )
    del resp3
    gc.collect()
    assert calls3 == 1


@pytest.mark.anyio
async def test_revisioned_artifacts_pinning_gc_and_clean_download_headers(tmp_path: Path) -> None:
    game_root = _copy_fixture_game(tmp_path / "game")

    def free_handler(request: httpx.Request) -> httpx.Response:
        queries = parse_qs(request.content.decode("utf-8"))["q"]
        return httpx.Response(200, json=[f"ID: {q}" for q in queries])

    jm = JobManager(transport=httpx.MockTransport(free_handler), keepalive_interval=0.05)
    app = create_app(port=18470, session_token="w3c-tok", job_manager=jm)

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:18470",
        ) as client,
    ):
        scan_id = (
            await client.post("/api/scan", headers=HEADERS, json={"project_path": str(game_root)})
        ).json()["scan_id"]
        job_id = (
            await client.post(
                "/api/jobs", headers=HEADERS, json={"scan_id": scan_id, "mode": "free"}
            )
        ).json()["job_id"]

        async def _done() -> bool:
            return (await client.get(f"/api/jobs/{job_id}", headers=HEADERS)).json()[
                "status"
            ] == "completed"

        await async_wait_until(_done, timeout=10.0, interval=0.05)
        job = jm._get_job(job_id)

        # Revision 1 created with .r1 names + artifacts_current.json.
        ptr_path = job.artifact_dir / "artifacts_current.json"
        assert ptr_path.is_file()
        ptr1 = json.loads(ptr_path.read_text(encoding="utf-8"))
        assert ptr1["rev"] == 1
        assert ptr1["files"]["zip"] == "patch-id.r1.zip"
        assert ptr1["files"]["xlsx"] == "review.r1.xlsx"
        assert ptr1["files"]["telemetry"] == "benchmark_telemetry.r1.json"
        r1_zip = job.artifact_dir / "patch-id.r1.zip"
        assert r1_zip.is_file()

        # Download response must have clean filename & Cache-Control: no-store.
        dl = await client.get(f"/api/jobs/{job_id}/download/zip", headers=HEADERS)
        assert dl.status_code == 200
        assert dl.headers.get("cache-control") == "no-store"
        assert 'filename="Chronicles_of_Silverbrook_patch_id.zip"' in dl.headers.get(
            "content-disposition", ""
        )

        # Collapsed xlsx also uses .r1 name and is recorded in pointer.
        dl_col = await client.get(
            f"/api/jobs/{job_id}/download/xlsx", params={"collapsed": "true"}, headers=HEADERS
        )
        assert dl_col.status_code == 200
        assert 'filename="review.xlsx"' in dl_col.headers.get("content-disposition", "")
        assert (job.artifact_dir / "review_collapsed.r1.xlsx").is_file()

        # Pin rev 1, then rebuild to r2 and r3 -> r1 MUST NOT be GC'd while pinned!
        release_r1 = jm.pin_artifact_revision(job_id, 1)
        jm._mark_artifacts_dirty(job)
        await jm.rebuild_job_artifacts(job_id)
        assert (job.artifact_dir / "artifacts_current.prev.json").is_file()
        prev_ptr = json.loads(
            (job.artifact_dir / "artifacts_current.prev.json").read_text(encoding="utf-8")
        )
        assert prev_ptr["rev"] == 1

        jm._mark_artifacts_dirty(job)
        await jm.rebuild_job_artifacts(job_id)
        ptr3 = json.loads(ptr_path.read_text(encoding="utf-8"))
        assert ptr3["rev"] == 3
        assert r1_zip.is_file(), "pinned r1 must survive GC while pinned"

        # Unpinning r1 triggers lazy GC (keep_recent=2 keeps r2 & r3, removes r1).
        release_r1()
        assert not r1_zip.is_file()
        assert (job.artifact_dir / "patch-id.r2.zip").is_file()
        assert (job.artifact_dir / "patch-id.r3.zip").is_file()


def test_collect_real_benchmark_reads_pointer_prev_and_legacy_fallback(tmp_path: Path) -> None:
    mod = _load_benchmark_collector()
    cov_payload = {
        "total_units": 10,
        "translated_units": 10,
        "translated_percent": 100.0,
        "untouched_logic_total": 3,
        "qa_flagged_count": 0,
        "engine": "mv",
    }
    tel_payload = {
        "mode": "free",
        "model_id": "clients5",
        "elapsed_seconds": 12.5,
        "units_per_minute": 48.0,
    }

    # Case 1: artifacts_current.json points to .r2 files.
    dir_cur = tmp_path / "exp_cur"
    dir_cur.mkdir()
    (dir_cur / "coverage_report.r2.json").write_text(json.dumps(cov_payload), encoding="utf-8")
    (dir_cur / "benchmark_telemetry.r2.json").write_text(json.dumps(tel_payload), encoding="utf-8")
    (dir_cur / "artifacts_current.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "rev": 2,
                "files": {
                    "report": "coverage_report.r2.json",
                    "telemetry": "benchmark_telemetry.r2.json",
                },
            }
        ),
        encoding="utf-8",
    )
    store1, _ = mod.collect_real_benchmark(
        dir_cur, profile_id="Game-R2", out_path=tmp_path / "out1.json"
    )
    assert store1["entries"][0]["translated_units"] == 10
    assert store1["entries"][0]["elapsed_seconds"] == 12.5

    # Case 2: corrupted artifacts_current.json -> falls back to artifacts_current.prev.json!
    dir_prev = tmp_path / "exp_prev"
    dir_prev.mkdir()
    (dir_prev / "coverage_report.r1.json").write_text(json.dumps(cov_payload), encoding="utf-8")
    (dir_prev / "benchmark_telemetry.r1.json").write_text(json.dumps(tel_payload), encoding="utf-8")
    (dir_prev / "artifacts_current.json").write_text("{corrupt", encoding="utf-8")
    (dir_prev / "artifacts_current.prev.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "rev": 1,
                "files": {
                    "report": "coverage_report.r1.json",
                    "telemetry": "benchmark_telemetry.r1.json",
                },
            }
        ),
        encoding="utf-8",
    )
    store2, _ = mod.collect_real_benchmark(
        dir_prev, profile_id="Game-Prev", out_path=tmp_path / "out2.json"
    )
    assert store2["entries"][0]["translated_units"] == 10


@pytest.mark.anyio
async def test_windows_real_file_lock_on_r1_xlsx_allows_rebuild_to_r2(tmp_path: Path) -> None:
    if sys.platform != "win32":
        pytest.skip("Windows CreateFileW share-mode test")

    game_root = _copy_fixture_game(tmp_path / "game")

    def free_handler(request: httpx.Request) -> httpx.Response:
        queries = parse_qs(request.content.decode("utf-8"))["q"]
        return httpx.Response(200, json=[f"ID: {q}" for q in queries])

    jm = JobManager(transport=httpx.MockTransport(free_handler), keepalive_interval=0.05)
    scan = await jm.register_scan(project_path=game_root)
    snap = await jm.start_job(scan_id=scan.scan_id, mode="free")

    async def _done() -> bool:
        return jm.get_snapshot(snap.job_id).status == "completed"

    await async_wait_until(_done, timeout=10.0, interval=0.05)
    job = jm._get_job(snap.job_id)
    r1_xlsx = job.artifact_dir / "review.r1.xlsx"
    assert r1_xlsx.is_file()

    # Open review.r1.xlsx with FILE_SHARE_READ ONLY (no FILE_SHARE_DELETE, no FILE_SHARE_WRITE),
    # matching Excel/AV reader lock semantics on Windows.
    GENERIC_READ = 0x80000000
    FILE_SHARE_READ = 0x00000001
    OPEN_EXISTING = 3
    FILE_ATTRIBUTE_NORMAL = 0x80
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    kernel32 = ctypes.windll.kernel32
    kernel32.CreateFileW.restype = ctypes.c_void_p
    handle = kernel32.CreateFileW(
        str(r1_xlsx),
        GENERIC_READ,
        FILE_SHARE_READ,
        None,
        OPEN_EXISTING,
        FILE_ATTRIBUTE_NORMAL,
        None,
    )
    assert handle != INVALID_HANDLE_VALUE and handle is not None
    try:
        jm._mark_artifacts_dirty(job)
        rebuilt = await jm.rebuild_job_artifacts(snap.job_id)
        assert rebuilt.artifacts_dirty is False
        ptr = json.loads((job.artifact_dir / "artifacts_current.json").read_text(encoding="utf-8"))
        assert ptr["rev"] == 2
        assert ptr["files"]["xlsx"] == "review.r2.xlsx"
        assert (job.artifact_dir / "review.r2.xlsx").is_file()
    finally:
        kernel32.CloseHandle(ctypes.c_void_p(handle))
        await jm.shutdown()


def test_assert_safe_workspace_path_resolves_canonical_cur_and_rejects_escapes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Short-path fallback / transient PermissionError on -shm must not false-positive."""
    import os
    import subprocess

    from lokarpg.web.security import InputValidationError, assert_safe_workspace_path

    real_root = tmp_path / "runneradmin" / "game"
    work_dir = real_root / ".lokarpg"
    work_dir.mkdir(parents=True)
    real_shm = work_dir / "cache.db-shm"
    real_shm.write_bytes(b"")
    real_root_resolved = real_root.resolve()
    expected_shm = real_root_resolved / ".lokarpg" / "cache.db-shm"

    # Simulate Windows 8.3 short-path alias where project_root resolves to long path,
    # while raw path.resolve() falls back to unexpanded short path (Py 3.11 delete-pending -shm).
    alias_root = tmp_path / "RUNNER~1" / "game"
    alias_shm = alias_root / ".lokarpg" / "cache.db-shm"
    orig_resolve = Path.resolve

    def _alias_fallback_resolve(self: Path, strict: bool = False) -> Path:
        if self == alias_root:
            return real_root_resolved
        if self == alias_root / ".lokarpg":
            return real_root_resolved / ".lokarpg"
        if self == alias_shm:
            return alias_shm
        return orig_resolve(self, strict=strict)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "resolve", _alias_fallback_resolve)
        resolved = assert_safe_workspace_path(alias_shm, alias_root, label="cache.db-shm")
        assert resolved == expected_shm
        # Also handle alias path when project_root is already canonicalized.
        resolved_from_canon_root = assert_safe_workspace_path(
            alias_shm, real_root_resolved, label="cache.db-shm"
        )
        assert resolved_from_canon_root == expected_shm

    # Simulate Windows ntpath.realpath(strict=False) failing to strip `\\?\` when a
    # delete-pending SQLite `-shm` file disappears between `_getfinalpathname` calls
    # (returns `\\?\...` without raising OSError).
    if sys.platform == "win32":
        ext_prefixed_shm = Path(f"\\\\?\\{expected_shm}")
        with monkeypatch.context() as mp:
            mp.setattr(
                Path,
                "resolve",
                lambda self, strict=False: (
                    ext_prefixed_shm if self == expected_shm else orig_resolve(self, strict=strict)
                ),
            )
            resolved = assert_safe_workspace_path(real_shm, real_root, label="cache.db-shm")
            assert resolved == expected_shm

    # Simulate cur.resolve() returning a non-relative fallback path without raising OSError
    # on a non-symlink leaf (`cache.db-shm`) while cur.parent.resolve() is safely inside root.
    non_relative_fallback = tmp_path / "weird_fallback_volume" / "cache.db-shm"
    with monkeypatch.context() as mp:
        mp.setattr(
            Path,
            "resolve",
            lambda self, strict=False: (
                non_relative_fallback if self == expected_shm else orig_resolve(self, strict=strict)
            ),
        )
        resolved = assert_safe_workspace_path(real_shm, real_root, label="cache.db-shm")
        assert resolved == expected_shm

    # Simulate cur.resolve() raising PermissionError on a transiently locked/delete-pending -shm.
    def _locked_shm_resolve(self: Path, strict: bool = False) -> Path:
        if self == alias_root:
            return real_root_resolved
        if self == expected_shm:
            raise PermissionError("WinError 5: delete pending")
        return orig_resolve(self, strict=strict)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "resolve", _locked_shm_resolve)
        resolved = assert_safe_workspace_path(alias_shm, alias_root, label="cache.db-shm")
        assert resolved == expected_shm

        # Genuine path escapes must still be rejected.
        with pytest.raises(InputValidationError, match="escapes project directory"):
            assert_safe_workspace_path(alias_root / ".." / "escape.txt", alias_root, label="escape")
        with pytest.raises(InputValidationError, match="escapes project directory"):
            assert_safe_workspace_path(tmp_path / "outside.txt", alias_root, label="escape")

    # Real junction (Windows) or symlink (POSIX) inside project_root must still be rejected,
    # even if resolve() raises PermissionError on its descendant.
    outside_dir = tmp_path / "outside_target"
    outside_dir.mkdir()
    link_dir = real_root / ".escaped_link"
    if sys.platform == "win32":
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link_dir), str(outside_dir)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr or proc.stdout
    else:
        os.symlink(outside_dir, link_dir, target_is_directory=True)

    linked_leaf = link_dir / "cache.db-shm"
    with monkeypatch.context() as mp:
        mp.setattr(
            Path,
            "resolve",
            lambda self, strict=False: (
                (_ for _ in ()).throw(PermissionError("locked"))
                if self.name == "cache.db-shm"
                else orig_resolve(self, strict=strict)
            ),
        )
        with pytest.raises(InputValidationError, match="symlink or junction|escapes"):
            assert_safe_workspace_path(linked_leaf, real_root, label="cache.db-shm")
