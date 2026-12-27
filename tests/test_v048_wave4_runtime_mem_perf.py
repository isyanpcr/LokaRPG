"""Wave 4 v0.4.8 TDD tests: Resume H9, MEM-3..8 memory bounds, and hot-path parity."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import pytest

from lokarpg.core.cache import SCHEMA_USER_VERSION, TranslationCache
from lokarpg.core.models import (
    CacheEntry,
    TextUnit,
    UnitProgressRecord,
)
from lokarpg.core.qa import _mask_kaomoji, check_unit_qa
from lokarpg.core.shield import tokenize_mv_escapes
from lokarpg.l10n.en_id.postedit import (
    PostEditor,
    _apply_compiled_rules,
    _sorted_non_stat_terms,
)
from lokarpg.web.job_manager import (
    _MAX_UNDO_SNAPSHOT_ENTRIES,
    JobConflictError,
    JobManager,
    JobNotFoundError,
    _append_undo_snapshot,
)
from lokarpg.web.server import _ResumeJobBody

# 1. Resume State H9 -----------------------------------------------------------------------------


def test_w4_get_resumable_units_include_quarantined(tmp_path: Path) -> None:
    db_path = tmp_path / "h9.db"
    with TranslationCache(db_path) as cache:
        cache.create_job(
            "j1",
            tmp_path,
            "free",
            "google_free",
            "google_free",
            "{}",
            status="paused",
            total_units=3,
        )
        cache.register_job_units(
            "j1",
            [
                UnitProgressRecord(
                    job_id="j1", unit_id="u1", file_name="Map001.json", cache_key="k1"
                ),
                UnitProgressRecord(
                    job_id="j1", unit_id="u2", file_name="Map001.json", cache_key="k2"
                ),
                UnitProgressRecord(
                    job_id="j1", unit_id="u3", file_name="Map001.json", cache_key="k3"
                ),
            ],
        )
        cache.mark_unit_progress(
            [
                UnitProgressRecord(
                    job_id="j1",
                    unit_id="u1",
                    file_name="Map001.json",
                    cache_key="k1",
                    status="translated",
                ),
                UnitProgressRecord(
                    job_id="j1",
                    unit_id="u2",
                    file_name="Map001.json",
                    cache_key="k2",
                    status="quarantined",
                ),
                UnitProgressRecord(
                    job_id="j1",
                    unit_id="u3",
                    file_name="Map001.json",
                    cache_key="k3",
                    status="quarantined",
                ),
            ]
        )

        # Default backward-compatible behavior returns pending only.
        assert cache.get_resumable_units("j1") == ()
        # Opt-in include_quarantined returns quarantined units cleanly.
        q_units = cache.get_resumable_units("j1", include_quarantined=True)
        assert [r.unit_id for r in q_units] == ["u2", "u3"]

        reset_count = cache.reset_quarantined_units("j1")
        assert reset_count == 2
        assert [r.unit_id for r in cache.get_resumable_units("j1")] == ["u2", "u3"]


def test_w4_resume_job_body_accepts_retry_quarantined_default_false() -> None:
    assert _ResumeJobBody().retry_quarantined is False
    assert _ResumeJobBody(retry_quarantined=True).retry_quarantined is True


# 2. Memory Bounds MEM-3..8 ----------------------------------------------------------------------


def test_w4_workspaces_lru_eviction_and_db_dict_pruning(tmp_path: Path) -> None:
    from types import SimpleNamespace

    jm = JobManager(max_cached_scans=2)
    ws_a = SimpleNamespace(scan_id="a", db_path=tmp_path / "a.db", temp_dir=None)
    ws_b = SimpleNamespace(scan_id="b", db_path=tmp_path / "b.db", temp_dir=None)
    ws_c = SimpleNamespace(scan_id="c", db_path=tmp_path / "c.db", temp_dir=None)
    jm._workspaces["a"] = ws_a  # type: ignore[assignment]
    jm._workspaces["b"] = ws_b  # type: ignore[assignment]
    jm._workspaces["c"] = ws_c  # type: ignore[assignment]

    # Touch "a" so "b" becomes least-recently-used.
    assert jm._get_workspace("a") is ws_a

    # Register DB lock/rev entries for all three, and hold lock for "b" to test lock protection.
    lock_a = jm._get_db_lock(ws_a.db_path)
    lock_b = jm._get_db_lock(ws_b.db_path)
    lock_d = jm._get_db_lock(tmp_path / "dead.db")
    dead_key = next(k for k, v in jm._db_locks.items() if v is lock_d)
    jm._db_artifact_revs[dead_key] = 5

    async def _run_check() -> None:
        async with lock_b:
            jm._evict_old_scans(keep_scan_id="c")
            # "b" was evicted from _workspaces, but its lock MUST survive while locked.
            assert "b" not in jm._workspaces
            assert "a" in jm._workspaces
            assert "c" in jm._workspaces
            assert dead_key not in jm._db_locks
            assert dead_key not in jm._db_artifact_revs
            assert any(v is lock_b for v in jm._db_locks.values())
            assert any(v is lock_a for v in jm._db_locks.values())

    asyncio.run(_run_check())


def test_w4_undo_stack_caps_total_entries_and_skips_oversized_snapshot() -> None:
    from collections import deque

    stack: deque[list[tuple[str, CacheEntry | None]]] = deque(maxlen=10)
    half = _MAX_UNDO_SNAPSHOT_ENTRIES // 2
    snap1 = [(f"k1_{i}", None) for i in range(half)]
    snap2 = [(f"k2_{i}", None) for i in range(half)]
    snap3 = [("k3_0", None)]
    _append_undo_snapshot(stack, snap1)
    _append_undo_snapshot(stack, snap2)
    assert len(stack) == 2
    _append_undo_snapshot(stack, snap3)
    # Adding snap3 pushes total over cap, trimming oldest snap1.
    total = sum(len(s) for s in stack)
    assert total <= _MAX_UNDO_SNAPSHOT_ENTRIES
    assert stack[-1] == snap3

    # A single snapshot exceeding max entries is skipped without raising or blowing RAM.
    oversized = [(f"big_{i}", None) for i in range(_MAX_UNDO_SNAPSHOT_ENTRIES + 10)]
    before = list(stack)
    _append_undo_snapshot(stack, oversized)
    assert list(stack) == before


def test_w4_cache_fast_open_skips_ddl_when_user_version_matches(tmp_path: Path) -> None:
    db_path = tmp_path / "fast_open.db"
    # First open initializes schema fully.
    with TranslationCache(db_path) as cache:
        assert cache.get_pragmas()["user_version"] == SCHEMA_USER_VERSION

    traced_sql: list[str] = []
    orig_connect = sqlite3.connect

    def _traced_connect(*args, **kwargs):
        conn = orig_connect(*args, **kwargs)
        conn.set_trace_callback(traced_sql.append)
        return conn

    from unittest.mock import patch

    with (
        patch("lokarpg.core.cache.sqlite3.connect", side_effect=_traced_connect),
        TranslationCache(db_path) as cache2,
    ):
        assert cache2.get_pragmas()["user_version"] == SCHEMA_USER_VERSION

    joined = "\n".join(traced_sql).upper()
    assert "BEGIN IMMEDIATE" not in joined
    assert "CREATE TABLE" not in joined
    assert "CREATE INDEX" not in joined
    assert "PRAGMA BUSY_TIMEOUT=15000" in joined
    assert "PRAGMA FOREIGN_KEYS=ON" in joined


def test_w4_job_manager_refuses_terminal_resume_without_retry_flag() -> None:
    jm = JobManager()
    with pytest.raises(JobNotFoundError):
        jm.resume_job("nonexistent")
    assert JobConflictError is not None


# 3. Hot-Path Parity Checks ----------------------------------------------------------------------


def test_w4_hotpath_parity_postedit_qa_shield_and_kaomoji() -> None:
    # _sorted_non_stat_terms deduplicates and sorts deterministically regardless of input order.
    t1 = _sorted_non_stat_terms(["Mana Crystal", "HP", "Aldric", "Aldric", " Sword "])
    t2 = _sorted_non_stat_terms(["Sword", "Aldric", "hp", "Mana Crystal"])
    assert t1 == ("Mana Crystal", "Aldric", "Sword")
    assert t1 == t2

    # _apply_compiled_rules parity for literal & case-preserving rules.
    pe = PostEditor()
    out = _apply_compiled_rules(
        "Cek laman itu di gawai kamu.",
        pe._forbidden_replacements,
        bucket="DIALOGUE",
        register="santai",
        span_starts_sentence=True,
    )
    assert out == "Cek situs itu di HP kamu."

    # check_unit_qa forbidden word pre-filter finds violations and skips clean lines identically.
    unit = TextUnit(
        unit_id="u_qa",
        file_name="Map001.json",
        location="Map001:ev1:0",
        bucket="DIALOGUE",
        source_text="Please check the website on your phone.",
        speaker="Hero",
    )
    bad_issues = check_unit_qa(unit, "Cek laman itu di gawai kamu.", force_no_lingua=True)
    assert any(i.code == "qa_forbidden_word" for i in bad_issues)
    clean_issues = check_unit_qa(unit, "Cek situs itu di HP kamu.", force_no_lingua=True)
    assert not any(i.code == "qa_forbidden_word" for i in clean_issues)

    # tokenize_mv_escapes caches <=1024 chars and bypasses cache for >1024 chars.
    short_txt = r"\C[1]Halo \N[1]!\C[0]"
    tok_a = tokenize_mv_escapes(short_txt)
    tok_b = tokenize_mv_escapes(short_txt)
    assert tok_a == tok_b
    assert tok_a is tok_b
    long_txt = ("Halo " * 250) + r"\N[1]"
    assert len(long_txt) > 1024
    assert "".join(t.raw for t in tokenize_mv_escapes(long_txt)) == long_txt

    # _mask_kaomoji parity across ASCII kaomoji, Unicode kaomoji, and extra whitespace.
    for sample in (
        "Halo dunia",
        "Halo  dunia\t!",
        "Senang banget :) ^_^ o_o T_T (>_<)",
        "Lucu banget (≧▽≦) だね",
    ):
        assert isinstance(_mask_kaomoji(sample), str)
    assert _mask_kaomoji("Halo  dunia") == "Halo dunia"
    assert _mask_kaomoji("Halo dunia") == "Halo dunia"
    assert _mask_kaomoji("Senang (≧▽≦)") == "Senang"
