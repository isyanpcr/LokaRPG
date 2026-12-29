"""Targeted regression tests for Batch 4.9-B2 (cache, models, inspector, builder)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import subprocess
import sys
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import openpyxl
import pytest

from lokarpg.core.builder import (
    build_patch_zip,
    import_review_xlsx,
)
from lokarpg.core.cache import (
    SCHEMA_USER_VERSION,
    AsyncCacheWriter,
    TranslationCache,
    WorkspaceJobLock,
    _quarantine_corrupt_db,
    build_cache_key,
    hash_source_text,
)
from lokarpg.core.layout import LayoutConfig
from lokarpg.core.models import (
    CacheEntry,
    DatabaseTerms,
    FontInfo,
    GameStyleProfile,
    LayoutPlan,
    LayoutReport,
    LogicScanReport,
    ParsedProject,
    PluginFlags,
    ProjectProfile,
    TextUnit,
    UnitProgressRecord,
    canonical_json_sha256,
)
from lokarpg.core.precedence import build_unit_manual_xlsx_key
from lokarpg.engines.rm_json.inspector import inspect_project, write_mv_json
from lokarpg.engines.rm_json.parser import extract_project


def _make_entry(key: str, src: str, dst: str, *, origin: str = "draft_mt") -> CacheEntry:
    return CacheEntry(
        cache_key=key,
        source_hash=hash_source_text(src),
        context_bucket="DIALOGUE",
        speaker_id="Hero",
        mode="free",
        provider="google",
        model_id="gtx",
        source_text=src,
        translated_text=dst,
        origin=origin,  # type: ignore[arg-type]
    )


def _make_mv_game(root: Path, *, plugins_raw: bytes | None = None) -> Path:
    data_dir = root / "www" / "data"
    js_dir = root / "www" / "js"
    data_dir.mkdir(parents=True, exist_ok=True)
    js_dir.mkdir(parents=True, exist_ok=True)
    (root / "Game.rpgproject").write_text("RPGMV 1.6.1", encoding="utf-8")
    (js_dir / "rpg_core.js").write_text("// mv", encoding="utf-8")
    (data_dir / "System.json").write_text(
        json.dumps({"gameTitle": "B2Test", "currencyUnit": "G", "terms": {}}),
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
    (data_dir / "MapInfos.json").write_text("[null]", encoding="utf-8")
    if plugins_raw is not None:
        (js_dir / "plugins.js").write_bytes(plugins_raw)
    return root


def _make_parsed(root: Path, units: list[TextUnit]) -> ParsedProject:
    profile = ProjectProfile(
        project_root=root,
        app_root=root,
        data_dir=root / "data",
        engine="mv",
        game_title="B2Test",
        plugins=PluginFlags(),
        font=FontInfo(),
        database=DatabaseTerms(),
    )
    return ParsedProject(profile=profile, units=tuple(units), logic_scan=LogicScanReport())


def test_async_cache_writer_concurrent_close_waits_single_drain(tmp_path: Path) -> None:
    from lokarpg.core import cache as cache_mod

    with TranslationCache(tmp_path / "concurrent_close.db") as cache:
        entered = threading.Event()
        release = threading.Event()
        finished = threading.Event()
        orig_exec = cache_mod._execute_write_batch
        drain_calls = {"count": 0}

        def _slow_exec(cache_obj: TranslationCache, batch: Any) -> Any:
            if not entered.is_set():
                entered.set()
                release.wait(timeout=3.0)
            try:
                return orig_exec(cache_obj, batch)
            finally:
                finished.set()

        async def _run() -> None:
            writer = AsyncCacheWriter(cache, max_batch_size=1)
            await writer.__aenter__()
            orig_drain = writer._drain_pending_async

            async def _counting_drain() -> None:
                drain_calls["count"] += 1
                await orig_drain()

            writer._drain_pending_async = _counting_drain  # type: ignore[method-assign]
            with patch.object(cache_mod, "_execute_write_batch", side_effect=_slow_exec):
                t_in_flight = asyncio.create_task(
                    writer.upsert_translations([_make_entry("k-0", "src-0", "dst-0")])
                )
                assert await asyncio.to_thread(entered.wait, 3.0)
                writer._queue.put_nowait(
                    ("upsert_translations", [_make_entry("k-1", "src-1", "dst-1")], False, None)
                )
                close1 = asyncio.create_task(writer.close())
                await asyncio.sleep(0)
                close2 = asyncio.create_task(writer.close())
                await asyncio.sleep(0.05)
                assert not close1.done()
                assert not close2.done()
                assert not finished.is_set()
                release.set()
                await asyncio.gather(close1, close2)
                await t_in_flight

        asyncio.run(_run())
        saved = cache.get_translations_batch(["k-0", "k-1"])
        assert set(saved) == {"k-0", "k-1"}
        assert drain_calls["count"] == 1


def test_async_cache_writer_direct_task_cancel_drains_queue(tmp_path: Path) -> None:
    with TranslationCache(tmp_path / "direct_cancel.db") as cache:

        async def _run() -> None:
            writer = AsyncCacheWriter(cache, max_batch_size=2)
            await writer.__aenter__()
            await asyncio.sleep(0)
            for i in range(4):
                writer._queue.put_nowait(
                    (
                        "upsert_translations",
                        [_make_entry(f"dc-{i}", f"src-{i}", f"dst-{i}")],
                        False,
                        None,
                    )
                )
            assert writer._task is not None
            writer._task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await writer._task

        asyncio.run(_run())
        saved = cache.get_translations_batch([f"dc-{i}" for i in range(4)])
        assert len(saved) == 4


def test_workspace_job_lock_cross_process_offset_size_and_cross_thread_release(
    tmp_path: Path,
) -> None:
    game_dir = _make_mv_game(tmp_path / "lock_game")
    work_dir = game_dir / ".lokarpg"
    work_dir.mkdir(parents=True, exist_ok=True)

    with ThreadPoolExecutor(max_workers=1) as pool:
        lock = pool.submit(
            lambda: WorkspaceJobLock(game_dir, source="web", work_dir=work_dir).acquire()
        ).result(timeout=5.0)
    try:
        raw_bytes = lock.lock_path.read_bytes()
        assert lock.lock_path.stat().st_size == len(raw_bytes)
        assert len(raw_bytes) < 4096

        # Separate process must fail to acquire even when metadata is temporarily emptied.
        lock.lock_path.write_text("{}", encoding="utf-8")
        probe = (
            "from pathlib import Path\n"
            "from lokarpg.core.cache import JobLockConflictError, WorkspaceJobLock\n"
            f"p = Path({str(game_dir)!r})\n"
            f"wd = Path({str(work_dir)!r})\n"
            "lock = WorkspaceJobLock(p, source='cli', work_dir=wd)\n"
            "try:\n"
            "    lock.acquire()\n"
            "except JobLockConflictError:\n"
            "    raise SystemExit(42)\n"
            "lock.release()\n"
            "raise SystemExit(0)\n"
        )
        res = subprocess.run(
            [sys.executable, "-c", probe],
            capture_output=True,
            text=True,
            timeout=15.0,
            check=False,
        )
        assert res.returncode == 42, f"stdout={res.stdout!r} stderr={res.stderr!r}"

        if os.name == "nt":
            with pytest.raises(PermissionError):
                lock.lock_path.unlink()

        # Restore holder token so cross-thread release removes the lock cleanly.
        lock.lock_path.write_bytes(raw_bytes)
    finally:
        # Released from main thread (different from acquiring worker thread).
        lock.release()
    assert not lock.lock_path.exists()


def test_query_editor_units_page_uses_materialized_fts_cte_and_filters_before_limit(
    tmp_path: Path,
) -> None:
    assert SCHEMA_USER_VERSION == 3
    db_path = tmp_path / "fts_cte.db"
    with TranslationCache(db_path) as cache:
        job_id = "job-cte"
        cache.create_job(job_id, tmp_path, "ai", "openai_compat", "m", total_units=4)
        rows = [
            ("u1", "Map001.json", "Dragon fire burst", "Ledakan api naga", "translated", []),
            ("u2", "Map001.json", "Dragon fire storm", "Badai api naga", "translated", ["qa_len"]),
            ("u3", "Map002.json", "Dragon fire rain", "Hujan api naga", "translated", ["qa_len"]),
            ("u4", "Map001.json", "Quiet village", "Desa tenang", "translated", ["qa_len"]),
        ]
        entries: list[CacheEntry] = []
        progress: list[UnitProgressRecord] = []
        for uid, fname, src, dst, status, flags in rows:
            ck = build_cache_key(
                mode="ai",
                provider="openai_compat",
                model_id="m",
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
                    model_id="m",
                    source_text=src,
                    translated_text=dst,
                    origin="ai_cerdas",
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

        executed: list[tuple[str, Any]] = []
        real_conn = cache._conn

        class _SpyConn:
            def execute(self, sql: str, params: Any = ()) -> Any:
                executed.append((sql, params))
                return real_conn.execute(sql, params)

            def __getattr__(self, name: str) -> Any:
                return getattr(real_conn, name)

        cache._conn = _SpyConn()  # type: ignore[assignment]
        try:
            page, total = cache.query_editor_units_page(
                job_id,
                file="Map001.json",
                flag="qa_len",
                q="dragon fire",
                limit=1,
                offset=0,
            )
        finally:
            cache._conn = real_conn

        assert total == 1
        assert [r["unit_id"] for r in page] == ["u2"]
        assert len(executed) == 2
        for sql, params in executed:
            assert "WITH fts_hits AS MATERIALIZED" in sql
            assert "JOIN fts_hits f ON f.rowid = t.rowid" in sql
            assert "WHERE" in sql
            assert "dragon fire" in str(params[0]).lower()
        assert executed[1][0].index("WHERE") < executed[1][0].index("LIMIT ? OFFSET ?")
        # Ensure captured SELECT is valid SQLite syntax under EXPLAIN QUERY PLAN.
        plan = real_conn.execute(f"EXPLAIN QUERY PLAN {executed[1][0]}", executed[1][1]).fetchall()
        assert plan


def test_quarantine_corrupt_db_moves_journal_and_rolls_back_all_on_sidecar_failure(
    tmp_path: Path,
) -> None:
    # 1. Collision on existing .corrupt-journal increments target suffix and moves all 4 files.
    db_ok = tmp_path / "ok.db"
    wal_ok = tmp_path / "ok.db-wal"
    shm_ok = tmp_path / "ok.db-shm"
    jrn_ok = tmp_path / "ok.db-journal"
    db_ok.write_bytes(b"db")
    wal_ok.write_bytes(b"wal")
    shm_ok.write_bytes(b"shm")
    jrn_ok.write_bytes(b"jrn")
    orphan = tmp_path / "ok.db.corrupt-journal"
    orphan.write_bytes(b"keep-orphan")

    target = _quarantine_corrupt_db(db_ok)
    assert target.name == "ok.db.corrupt.1"
    assert not db_ok.exists()
    assert not wal_ok.exists()
    assert not shm_ok.exists()
    assert not jrn_ok.exists()
    assert orphan.read_bytes() == b"keep-orphan"
    assert (tmp_path / "ok.db.corrupt.1").read_bytes() == b"db"
    assert (tmp_path / "ok.db.corrupt.1-wal").read_bytes() == b"wal"
    assert (tmp_path / "ok.db.corrupt.1-shm").read_bytes() == b"shm"
    assert (tmp_path / "ok.db.corrupt.1-journal").read_bytes() == b"jrn"

    # 2. Failure renaming -journal rolls back DB, -wal, and -shm with zero unlinks.
    db_rb = tmp_path / "rb.db"
    wal_rb = tmp_path / "rb.db-wal"
    shm_rb = tmp_path / "rb.db-shm"
    jrn_rb = tmp_path / "rb.db-journal"
    db_rb.write_bytes(b"orig-db")
    wal_rb.write_bytes(b"orig-wal")
    shm_rb.write_bytes(b"orig-shm")
    jrn_rb.write_bytes(b"orig-jrn")
    real_replace = Path.replace

    def fail_journal_replace(self: Path, dst: Path) -> Path:
        if self == jrn_rb:
            raise PermissionError("journal locked")
        return real_replace(self, dst)

    with (
        patch.object(Path, "replace", fail_journal_replace),
        patch("lokarpg.core.cache.time.sleep"),
        pytest.raises(PermissionError, match="Cannot quarantine SQLite sidecar"),
    ):
        _quarantine_corrupt_db(db_rb)

    assert db_rb.read_bytes() == b"orig-db"
    assert wal_rb.read_bytes() == b"orig-wal"
    assert shm_rb.read_bytes() == b"orig-shm"
    assert jrn_rb.read_bytes() == b"orig-jrn"
    assert not (tmp_path / "rb.db.corrupt").exists()
    assert not (tmp_path / "rb.db.corrupt-wal").exists()
    assert not (tmp_path / "rb.db.corrupt-shm").exists()


def test_style_profile_hashes_default_unchanged_and_new_fields_conditional() -> None:
    base = GameStyleProfile(
        version=1,
        game_title="Chrono",
        genre_and_tone="Fantasy",
        genre_guard="Keep names.",
    )
    expected_style = canonical_json_sha256(
        {
            "version": 1,
            "game_title": "Chrono",
            "genre_and_tone": "Fantasy",
            "genre_guard": "Keep names.",
        }
    )
    expected_profile = canonical_json_sha256(
        {
            "version": 1,
            "game_title": "Chrono",
            "genre_and_tone": "Fantasy",
            "default_casualness_tier": "tier_2_santai_natural",
            "genre_guard": "Keep names.",
            "pronoun_matrix": {},
            "glossary": {},
        }
    )
    assert base.style_guide_hash() == expected_style
    assert base.profile_hash() == expected_profile

    for update in (
        {"formal_speakers": ("King",)},
        {"sfx_mode": "keep"},
        {"slang_allowlist": ("bro",)},
    ):
        changed = base.model_copy(update=update)
        assert changed.style_guide_hash() != base.style_guide_hash()
        assert changed.profile_hash() != base.profile_hash()


def test_write_mv_json_fsync_retry_and_posix_dir_fsync(tmp_path: Path) -> None:
    out_path = tmp_path / "Map001.json"
    fsync_fds: list[int] = []
    real_fsync = os.fsync
    real_replace = os.replace
    attempts = {"count": 0}

    def _spy_fsync(fd: int) -> None:
        fsync_fds.append(fd)
        real_fsync(fd)

    def _flaky_replace(src: Any, dst: Any) -> None:
        attempts["count"] += 1
        if attempts["count"] == 1:
            err = PermissionError("sharing violation")
            err.winerror = 32  # type: ignore[attr-defined]
            raise err
        real_replace(src, dst)

    with (
        patch("lokarpg.engines.rm_json.inspector.os.fsync", side_effect=_spy_fsync),
        patch("lokarpg.engines.rm_json.inspector.os.replace", side_effect=_flaky_replace),
        patch("lokarpg.engines.rm_json.inspector.time.sleep", create=True),
    ):
        write_mv_json(out_path, {"ok": True}, fsync=True)
    assert attempts["count"] == 2
    assert len(fsync_fds) >= 1

    # fsync=False skips os.fsync.
    fsync_fds.clear()
    with patch("lokarpg.engines.rm_json.inspector.os.fsync", side_effect=_spy_fsync):
        write_mv_json(out_path, {"ok": False}, fsync=False)
    assert fsync_fds == []

    # Simulate POSIX parent directory fsync without patching global os.name.
    dir_opens: list[Any] = []
    dir_fsyncs: list[int] = []
    fake_os = SimpleNamespace(
        name="posix",
        O_RDONLY=0,
        fdopen=os.fdopen,
        fsync=lambda fd: dir_fsyncs.append(fd),
        replace=os.replace,
        open=lambda p, flags: (dir_opens.append((p, flags)), 999)[1],
        close=lambda fd: None,
    )
    with patch("lokarpg.engines.rm_json.inspector.os", fake_os):
        write_mv_json(out_path, {"posix": 1}, fsync=True)
    assert any(Path(p) == tmp_path for p, _ in dir_opens)
    assert 999 in dir_fsyncs


def test_build_patch_zip_preserves_plugins_js_utf8_bom(tmp_path: Path) -> None:
    raw_body = (
        "var $plugins = "
        + json.dumps(
            [{"name": "Menu", "status": True, "parameters": {"Menu Label": "Quest Log"}}],
            indent=2,
        )
        + ";\n"
    )
    for label, with_bom in (("with_bom", True), ("no_bom", False)):
        raw_bytes = raw_body.encode("utf-8-sig" if with_bom else "utf-8")
        game_root = _make_mv_game(tmp_path / label, plugins_raw=raw_bytes)
        parsed = extract_project(inspect_project(game_root), source_lang="en")
        p_unit = next(u for u in parsed.units if u.file_name == "plugins.js")
        zip_path = tmp_path / f"{label}.zip"
        plan = LayoutPlan(
            config=LayoutConfig(),
            translations={p_unit.unit_id: "Catatan Misi"},
            paginated_blocks={},
            report=LayoutReport(),
        )
        build_patch_zip(
            parsed,
            {p_unit.unit_id: "Catatan Misi"},
            zip_path,
            layout_plan=plan,
            translate_system=False,
        )
        with zipfile.ZipFile(zip_path) as zf:
            patched = zf.read("www/js/plugins.js")
        assert patched.startswith(b"\xef\xbb\xbf") is with_bom
        assert b"Catatan Misi" in patched


def test_import_review_xlsx_canonicalizes_before_validate_and_skips_unknown_units(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    u_bad = TextUnit(
        unit_id="u_esc_missing",
        file_name="Map001.json",
        location="events[1].pages[0].list[0]",
        source_text=r"Hero \N[1] arrived",
        bucket="DIALOGUE",
        speaker="Knight",
    )
    u_good = TextUnit(
        unit_id="u_canonical",
        file_name="Map001.json",
        location="events[1].pages[0].list[1]",
        source_text=r"Hero \N[1] waits",
        bucket="DIALOGUE",
        speaker="Knight",
    )
    parsed = _make_parsed(tmp_path, [u_bad, u_good])
    xlsx_path = tmp_path / "tampered.xlsx"
    wb = openpyxl.Workbook()
    ws: Any = wb.active
    ws.title = "Review"
    ws.append(["unit_id", "bucket", "speaker", "source_en", "translation_id"])
    # Tampered metadata hides missing \N[1]; canonical validation must reject it.
    ws.append([u_bad.unit_id, "MENU", "Tampered", "No escapes here", "Pahlawan tiba"])
    # Tampered metadata on valid translation must still be keyed under canonical TextUnit fields.
    ws.append([u_good.unit_id, "MENU", "Tampered", "No escapes here", r"Pahlawan \N[1] menunggu"])
    # Unknown unit_id must be skipped with a warning.
    ws.append(["u_unknown_999", "DIALOGUE", "Ghost", "Mystery line", "Baris misteri"])
    wb.save(xlsx_path)
    wb.close()

    with (
        TranslationCache(tmp_path / "cache.db") as cache,
        caplog.at_level(logging.WARNING),
    ):
        imported = import_review_xlsx(xlsx_path, cache, parsed=parsed, source_lang="en")
        assert imported == 1
        assert any("u_unknown_999" in rec.message for rec in caplog.records)

        canonical_unit_key = build_unit_manual_xlsx_key(
            u_good.unit_id,
            u_good.speaker,
            u_good.bucket,
            u_good.source_text,
            source_lang="en",
        )
        tampered_unit_key = build_unit_manual_xlsx_key(
            u_good.unit_id,
            "Tampered",
            "MENU",
            "No escapes here",
            source_lang="en",
        )
        saved = cache.get_translations_batch([canonical_unit_key, tampered_unit_key])
        assert canonical_unit_key in saved
        assert tampered_unit_key not in saved
        assert saved[canonical_unit_key].source_text == u_good.source_text
        assert saved[canonical_unit_key].speaker_id == "Knight"
        assert saved[canonical_unit_key].context_bucket == "DIALOGUE"

        conn = sqlite3.connect(tmp_path / "cache.db")
        try:
            all_sources = {r[0] for r in conn.execute("SELECT source_text FROM translations;")}
        finally:
            conn.close()
        assert "Mystery line" not in all_sources
        assert "No escapes here" not in all_sources
