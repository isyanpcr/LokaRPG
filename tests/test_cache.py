from __future__ import annotations

import asyncio
import contextlib
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from lokarpg.core.cache import (
    TranslationCache,
    assert_no_secrets,
    build_cache_key,
    hash_canonical_json,
    hash_source_text,
)
from lokarpg.core.models import (
    CacheEntry,
    CacheSecurityError,
    JobRecord,
    UnitProgressRecord,
)


def _sample_entry(
    source_text: str = "Halt! Who goes there?",
    translated_text: str = "Berhenti! Siapa di sana?",
    *,
    mode: str = "free_plain",
    provider: str = "google_gtx",
    model_id: str = "gtx",
    prompt_ver: str = "v1",
    glossary_hash: str = "g1",
    pronoun_hash: str = "p1",
    style_hash: str = "s1",
    speaker_id: str = "Aldric",
    context_bucket: str = "DIALOGUE",
    origin: str = "draft_mt",
    qa_flags: tuple[str, ...] = (),
    updated_at: str = "2026-12-08T00:00:00Z",
) -> CacheEntry:
    cache_key = build_cache_key(
        mode=mode,
        provider=provider,
        model_id=model_id,
        prompt_ver=prompt_ver,
        glossary_hash=glossary_hash,
        pronoun_matrix_hash=pronoun_hash,
        style_guide_hash=style_hash,
        speaker_id=speaker_id,
        context_bucket=context_bucket,
        normalized_source=source_text,
    )
    return CacheEntry(
        cache_key=cache_key,
        source_hash=hash_source_text(source_text),
        context_bucket=context_bucket,
        speaker_id=speaker_id,
        mode=mode,
        provider=provider,
        model_id=model_id,
        source_text=source_text,
        translated_text=translated_text,
        origin=origin,  # type: ignore[arg-type]
        qa_flags=qa_flags,
        updated_at=updated_at,
    )


def test_wal_pragmas_and_schema_initialized(tmp_path: Path) -> None:
    db_path = tmp_path / "state" / "translator.db"
    with TranslationCache(db_path) as cache:
        pragmas = cache.get_pragmas()
        assert pragmas["journal_mode"].lower() == "wal"
        assert pragmas["synchronous"] == 1
        assert pragmas["busy_timeout"] == 15000
        assert pragmas["foreign_keys"] == 1

    with contextlib.closing(sqlite3.connect(db_path)) as raw_conn:
        indexes = {
            row[0]
            for row in raw_conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            ).fetchall()
        }
        tables = {
            row[0]
            for row in raw_conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
    assert {"translations", "jobs", "job_unit_progress"}.issubset(tables)
    assert "idx_translations_tm" in indexes


def test_concurrent_async_workers_via_single_writer_queue(tmp_path: Path) -> None:
    db_path = tmp_path / "async_wal.db"

    async def run_concurrent_workers() -> None:
        with TranslationCache(db_path) as cache:
            total_units = 60
            cache.create_job(
                job_id="job-async-1",
                project_root=tmp_path / "game",
                mode="ai",
                provider="openai",
                model_id="gpt-4o-mini",
                config={"temperature": 0.2, "max_tokens": 1024},
                total_units=total_units,
            )
            initial_units = [
                UnitProgressRecord(
                    job_id="job-async-1",
                    unit_id=f"u{i}",
                    file_name="Map001.json",
                    cache_key=build_cache_key(
                        "ai",
                        "openai",
                        "gpt-4o-mini",
                        "v1",
                        "g1",
                        "p1",
                        "s1",
                        "Aldric",
                        "DIALOGUE",
                        f"Line {i}",
                    ),
                    status="pending",
                    updated_at="2026-12-08T00:00:00Z",
                )
                for i in range(total_units)
            ]
            cache.register_job_units("job-async-1", initial_units)

            async with cache.async_writer(max_batch_size=8) as writer:

                async def worker(worker_id: int) -> list[int]:
                    counts: list[int] = []
                    for offset in range(3):
                        idx = worker_id * 3 + offset
                        entry = _sample_entry(
                            source_text=f"Line {idx}",
                            translated_text=f"Baris {idx}",
                            mode="ai",
                            provider="openai",
                            model_id="gpt-4o-mini",
                            origin="ai_cerdas",
                        )
                        counts.append(await writer.upsert_translations([entry]))
                        await writer.mark_unit_progress(
                            [
                                UnitProgressRecord(
                                    job_id="job-async-1",
                                    unit_id=f"u{idx}",
                                    file_name="Map001.json",
                                    cache_key=entry.cache_key,
                                    status="translated",
                                    updated_at="2026-12-08T00:00:01Z",
                                )
                            ]
                        )
                        # Interleave concurrent WAL reads while writes are in flight.
                        _ = cache.get_job("job-async-1")
                    return counts

                all_counts = await asyncio.gather(*(worker(w) for w in range(20)))
                assert all(c == [1, 1, 1] for c in all_counts)

                await writer.update_job_status("job-async-1", "completed")
                await writer.flush()

            with pytest.raises(RuntimeError):
                await writer.flush()

            job = cache.get_job("job-async-1")
            assert isinstance(job, JobRecord)
            assert job.status == "completed"
            assert job.completed_units == total_units
            assert cache.get_resumable_units("job-async-1") == ()
            for idx in range(total_units):
                expected_key = build_cache_key(
                    "ai",
                    "openai",
                    "gpt-4o-mini",
                    "v1",
                    "g1",
                    "p1",
                    "s1",
                    "Aldric",
                    "DIALOGUE",
                    f"Line {idx}",
                )
                row = cache.get_translation(expected_key)
                assert row is not None
                assert row.translated_text == f"Baris {idx}"

    asyncio.run(run_concurrent_workers())


def test_async_writer_propagates_errors_and_reports_exact_coalesced_counts(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "async_err.db"

    async def run_test() -> None:
        with TranslationCache(db_path) as cache:
            locked_human = _sample_entry(
                source_text="Locked",
                translated_text="Manual",
                origin="human_edit",
            )
            fresh = _sample_entry(
                source_text="Fresh",
                translated_text="Segar",
                origin="draft_mt",
            )
            cache.upsert_translations([locked_human])

            async with cache.async_writer(max_batch_size=8) as writer:
                c1, c2 = await asyncio.gather(
                    writer.upsert_translations(
                        [
                            _sample_entry(
                                source_text="Locked",
                                translated_text="MT",
                                origin="draft_mt",
                            )
                        ]
                    ),
                    writer.upsert_translations([fresh]),
                )
                assert c1 == 0
                assert c2 == 1

                # FK violation inside async writer must surface to caller without hanging.
                with pytest.raises(sqlite3.IntegrityError):
                    await writer.mark_unit_progress(
                        [
                            UnitProgressRecord(
                                job_id="missing-job",
                                unit_id="u0",
                                file_name="Map001.json",
                                cache_key="ck",
                                status="translated",
                            )
                        ]
                    )
                # Writer loop remains healthy after catching the transaction error.
                await writer.flush()

    asyncio.run(run_test())


def test_build_cache_key_isolates_all_dimensions_and_delimiter_shifts() -> None:
    base_args = (
        "free_plain",
        "google_gtx",
        "gtx",
        "v1",
        hash_canonical_json({"Red Potion": "Red Potion"}),
        hash_canonical_json({"Aldric": "formal"}),
        hash_canonical_json({"tone": "rpg"}),
        "Aldric",
        "DIALOGUE",
        "Back",
    )
    base_key = build_cache_key(*base_args)
    assert len(base_key) == 64
    assert base_key == build_cache_key(*base_args)

    # Every component change must produce a distinct SHA-256 key.
    mutations = [
        ("ai",) + base_args[1:],
        base_args[:1] + ("ollama",) + base_args[2:],
        base_args[:2] + ("qwen2.5:7b",) + base_args[3:],
        base_args[:3] + ("v2",) + base_args[4:],
        base_args[:4] + (hash_canonical_json({"Red Potion": "Ramuan"}),) + base_args[5:],
        base_args[:5] + (hash_canonical_json({"Aldric": "casual"}),) + base_args[6:],
        base_args[:6] + (hash_canonical_json({"tone": "visual_novel"}),) + base_args[7:],
        base_args[:7] + ("Lyra",) + base_args[8:],
        base_args[:8] + ("UI_MENU",) + base_args[9:],
        base_args[:9] + ("Back!",),
    ]
    all_keys = {base_key, *(build_cache_key(*m) for m in mutations)}
    assert len(all_keys) == len(mutations) + 1

    # Delimiter collision resistance: ("a|b", "c") != ("a", "b|c").
    k1 = build_cache_key("m", "p", "id", "v", "g", "pm", "sg", "a|b", "DIALOGUE", "c")
    k2 = build_cache_key("m", "p", "id", "v", "g", "pm", "sg", "a", "DIALOGUE", "b|c")
    assert k1 != k2


def test_human_edit_protection_and_explicit_override(tmp_path: Path) -> None:
    db_path = tmp_path / "human_guard.db"
    human_entry = _sample_entry(
        translated_text="Terjemahan manual terbaik.",
        origin="human_edit",
        qa_flags=("reviewed",),
        updated_at="2026-12-08T01:00:00Z",
    )
    draft_attempt = _sample_entry(
        translated_text="Draf otomatis jelek.",
        origin="draft_mt",
        updated_at="2026-12-08T02:00:00Z",
    )
    ai_attempt = _sample_entry(
        translated_text="Terjemahan AI cerdas.",
        origin="ai_cerdas",
        updated_at="2026-12-08T03:00:00Z",
    )
    excel_override = _sample_entry(
        translated_text="Revisi Excel terbaru.",
        origin="human_edit",
        qa_flags=("excel_import",),
        updated_at="2026-12-08T04:00:00Z",
    )

    with TranslationCache(db_path) as cache:
        cache.upsert_translations([human_entry])
        cache.upsert_translations([draft_attempt, ai_attempt])

        stored = cache.get_translation(human_entry.cache_key)
        assert stored is not None
        assert stored.translated_text == "Terjemahan manual terbaik."
        assert stored.origin == "human_edit"
        assert stored.qa_flags == ("reviewed",)

        # Mixed same-batch conflict: human_edit must win over draft_mt when override is False.
        new_human = _sample_entry(
            source_text="New line",
            translated_text="Edit manusia baru",
            origin="human_edit",
        )
        same_batch_draft = _sample_entry(
            source_text="New line",
            translated_text="Draf menimpa",
            origin="draft_mt",
        )
        cache.upsert_translations([new_human, same_batch_draft])
        stored_new = cache.get_translation(new_human.cache_key)
        assert stored_new is not None
        assert stored_new.translated_text == "Edit manusia baru"

        # Reverse same-batch conflict [draft_mt, human_edit] upgrades to human_edit.
        rev_draft = _sample_entry(
            source_text="Upgrade line",
            translated_text="Draf awal",
            origin="draft_mt",
        )
        rev_human = _sample_entry(
            source_text="Upgrade line",
            translated_text="Edit manusia menang",
            origin="human_edit",
        )
        cache.upsert_translations([rev_draft, rev_human])
        stored_rev = cache.get_translation(rev_human.cache_key)
        assert stored_rev is not None
        assert stored_rev.translated_text == "Edit manusia menang"
        assert stored_rev.origin == "human_edit"

        # Cross-call upgrade from draft_mt to human_edit works with default override=False.
        draft_first = _sample_entry(
            source_text="Cross call",
            translated_text="Draf pertama",
            origin="draft_mt",
        )
        human_later = _sample_entry(
            source_text="Cross call",
            translated_text="Revisi manusia",
            origin="human_edit",
        )
        cache.upsert_translations([draft_first])
        cache.upsert_translations([human_later])
        stored_cc = cache.get_translation(draft_first.cache_key)
        assert stored_cc is not None
        assert stored_cc.origin == "human_edit"

        cache.upsert_translations([excel_override], allow_overwrite_human=True)
        updated = cache.get_translation(human_entry.cache_key)
        assert updated is not None
        assert updated.translated_text == "Revisi Excel terbaru."
        assert updated.qa_flags == ("excel_import",)


def test_get_translations_batch_handles_empty_dedup_and_over_thousand_keys(tmp_path: Path) -> None:
    entries = [
        _sample_entry(source_text=f"Item {i}", translated_text=f"Barang {i}") for i in range(1200)
    ]
    with TranslationCache(tmp_path / "batch.db") as cache:
        assert cache.get_translations_batch([]) == {}
        cache.upsert_translations(entries)

        keys = [e.cache_key for e in entries]
        duplicated_plus_missing = keys + keys[:50] + ["nonexistent_key"]
        fetched = cache.get_translations_batch(duplicated_plus_missing)
        assert len(fetched) == 1200
        assert fetched[entries[0].cache_key].translated_text == "Barang 0"
        assert fetched[entries[1199].cache_key].translated_text == "Barang 1199"


def test_lookup_human_tm_across_runs_and_context_buckets(tmp_path: Path) -> None:
    db_path = tmp_path / "tm.db"
    src = "Back"
    src_hash = hash_source_text(src)

    choice_human = _sample_entry(
        source_text=src,
        translated_text="Mundur",
        mode="free_plain",
        provider="google_gtx",
        context_bucket="CHOICE",
        origin="human_edit",
        updated_at="2026-12-08T01:00:00Z",
    )
    ui_draft = _sample_entry(
        source_text=src,
        translated_text="Kembali (draf)",
        mode="free_plain",
        provider="google_gtx",
        context_bucket="UI_MENU",
        origin="draft_mt",
        updated_at="2026-12-08T02:00:00Z",
    )

    with TranslationCache(db_path) as cache:
        cache.upsert_translations([choice_human, ui_draft])

    # Reopen DB in a different run (AI mode / different provider / different cache_key).
    with TranslationCache(db_path) as cache2:
        ai_run_key = build_cache_key(
            "ai",
            "ollama",
            "qwen2.5",
            "v2",
            "g2",
            "p2",
            "s2",
            "NARRATOR",
            "CHOICE",
            src,
        )
        assert ai_run_key != choice_human.cache_key
        assert cache2.get_translation(ai_run_key) is None

        tm_hit = cache2.lookup_human_tm(src_hash, "CHOICE")
        assert tm_hit is not None
        assert tm_hit.translated_text == "Mundur"
        assert tm_hit.origin == "human_edit"

        # draft_mt in UI_MENU must NOT be returned as human TM.
        assert cache2.lookup_human_tm(src_hash, "UI_MENU") is None
        assert cache2.lookup_human_tm(src_hash, "DIALOGUE") is None


def test_job_progress_resume_after_reopen_and_foreign_key_cascade(tmp_path: Path) -> None:
    db_path = tmp_path / "resume.db"
    units = [
        UnitProgressRecord(
            job_id="job-resume",
            unit_id=f"u{i}",
            file_name="Map001.json",
            cache_key=f"ck{i}",
            status="pending",
            updated_at="2026-12-08T00:00:00Z",
        )
        for i in range(1, 6)
    ]

    with TranslationCache(db_path) as cache:
        cache.create_job(
            job_id="job-resume",
            project_root=tmp_path / "mv_game",
            mode="free_plain",
            provider="google_gtx",
            model_id="gtx",
            config={"delay": 0.5, "shield_mode": "free_plain"},
            total_units=5,
        )
        cache.register_job_units("job-resume", units)
        cache.mark_unit_progress(
            [
                units[0].model_copy(update={"status": "translated"}),
                units[1].model_copy(update={"status": "skipped"}),
                units[2].model_copy(
                    update={"status": "quarantined", "error_detail": "layer1_token_mismatch"}
                ),
            ]
        )
        cache.update_job_status("job-resume", "paused")
        # Re-registering on resume must not clobber already finished units.
        cache.register_job_units("job-resume", units)

    with TranslationCache(db_path) as resumed:
        job = resumed.get_job("job-resume")
        assert job is not None
        assert job.status == "paused"
        assert job.total_units == 5
        assert job.completed_units == 3

        pending = resumed.get_resumable_units("job-resume")
        assert [u.unit_id for u in pending] == ["u4", "u5"]

        all_progress = resumed.list_job_progress("job-resume")
        assert [u.status for u in all_progress] == [
            "translated",
            "skipped",
            "quarantined",
            "pending",
            "pending",
        ]
        assert all_progress[2].error_detail == "layer1_token_mismatch"

        with pytest.raises(ValueError):
            resumed.register_job_units(
                "job-resume",
                [units[0].model_copy(update={"job_id": "other-job"})],
            )

        resumed.delete_job("job-resume")
        assert resumed.get_job("job-resume") is None
        assert resumed.list_job_progress("job-resume") == ()


def test_secret_guardrail_blocks_credentials_and_allows_safe_config_and_prose(
    tmp_path: Path,
) -> None:
    # Safe LLM config keys and RPG dialogue mentioning "secret"/"token" must succeed.
    assert_no_secrets(
        {
            "model": "gpt-4o-mini",
            "max_tokens": 1024,
            "prompt_tokens": 500,
            "tokenizer": "cl100k_base",
            "token_limit": 4096,
            "token_budget": 10000,
        }
    )

    bad_configs = [
        {"api_key": "sk-12345"},
        {"nested": {"openai_api_key": "abc"}},
        {"x_local_token": "tok-abc"},
        {"auth_tokens": ["a"]},
        {"access_key": "aws-123"},
        {"client_secret": "xyz"},
        {"password": "hunter2"},
        {"token": "raw-token"},
        {"custom_field": "sk-abcdefghijklmnop123456"},
        {"groq_key": "gsk_abcdefghijklmnopqrstuv"},
        {"hf_key": "hf_abcdefghijklmnopqrstuv"},
        {"headers_note": "Bearer abcdefghijklmnopqrstuvwxyz+/=="},
        '{"api_key": "embedded-json"}',
    ]
    db_path = tmp_path / "sec.db"
    with TranslationCache(db_path) as cache:
        for idx, bad in enumerate(bad_configs):
            with pytest.raises(CacheSecurityError):
                cache.create_job(
                    job_id=f"bad-{idx}",
                    project_root=tmp_path,
                    mode="ai",
                    provider="openai",
                    model_id="gpt-4o-mini",
                    config=bad,  # type: ignore[arg-type]
                    total_units=1,
                )

        with pytest.raises(ValueError):
            cache.create_job(
                job_id="bad-raw-str",
                project_root=tmp_path,
                mode="ai",
                provider="openai",
                model_id="gpt-4o-mini",
                config="api_key=raw_non_json",
                total_units=1,
            )

        # Fantasy RPG dialogue with "secret" and "token" must store cleanly in translations.
        rpg_line = _sample_entry(
            source_text="Give the king's secret token to the guard!",
            translated_text="Berikan tanda rahasia raja kepada penjaga!",
            origin="human_edit",
        )
        cache.upsert_translations([rpg_line])
        assert cache.get_translation(rpg_line.cache_key) is not None

    with TranslationCache(":memory:") as mem_cache:
        mem_cache.upsert_translations([_sample_entry()])
        assert mem_cache.get_translation(_sample_entry().cache_key) is not None


def test_update_job_config_persists_canonical_json_and_blocks_secrets(tmp_path: Path) -> None:
    import json

    db_path = tmp_path / "update_cfg.db"
    with TranslationCache(db_path) as cache:
        cache.create_job(
            job_id="job-cfg-1",
            project_root=tmp_path / "game",
            mode="ai_cerdas",
            provider="gemini",
            model_id="gemini-3.5-flash-lite",
            config={"temperature": 0.2, "register": "profile"},
            total_units=10,
        )
        before = cache.get_job("job-cfg-1")
        assert before is not None

        with pytest.raises(CacheSecurityError):
            cache.update_job_config(
                "job-cfg-1",
                mode="ai_cerdas",
                provider="deepseek",
                model_id="deepseek-flash",
                config={"api_key": "sk-secret-value-1234567890"},
            )
        with pytest.raises(CacheSecurityError):
            cache.update_job_config(
                "job-cfg-1",
                mode="ai_cerdas",
                provider="deepseek",
                model_id="deepseek-flash",
                config={"auth_token": "secret-tok"},
            )

        unchanged = cache.get_job("job-cfg-1")
        assert unchanged is not None
        assert unchanged.provider == "gemini"
        assert unchanged.model_id == "gemini-3.5-flash-lite"

        cache.update_job_config(
            "job-cfg-1",
            mode="hybrid",
            provider="deepseek",
            model_id="deepseek-flash",
            config={"mode": "hybrid", "free_register": "santai", "max_tokens": 2048},
        )
        updated = cache.get_job("job-cfg-1")
        assert updated is not None
        assert updated.mode == "hybrid"
        assert updated.provider == "deepseek"
        assert updated.model_id == "deepseek-flash"
        assert updated.config_json == json.dumps(
            {"free_register": "santai", "max_tokens": 2048, "mode": "hybrid"},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )


def test_quarantine_corrupt_db_retries_and_handles_sidecars(tmp_path: Path) -> None:
    from unittest.mock import patch

    from lokarpg.core.cache import _quarantine_corrupt_db

    # Transient PermissionError on db replace succeeds after retry.
    db_retry = tmp_path / "retry.db"
    db_retry.write_bytes(b"corrupt")
    real_replace = Path.replace
    attempts = {"count": 0}

    def flaky_replace(self: Path, target: Path) -> Path:
        if self == db_retry and attempts["count"] == 0:
            attempts["count"] += 1
            raise PermissionError("busy")
        return real_replace(self, target)

    with (
        patch.object(Path, "replace", flaky_replace),
        patch("lokarpg.core.cache.time.sleep"),
    ):
        moved = _quarantine_corrupt_db(db_retry)
    assert moved.exists()
    assert not db_retry.exists()

    # Persistent PermissionError on db replace raises descriptive error.
    db_locked = tmp_path / "locked.db"
    db_locked.write_bytes(b"corrupt")

    def always_fail(self: Path, target: Path) -> Path:
        raise PermissionError("still locked")

    with (
        patch.object(Path, "replace", always_fail),
        patch("lokarpg.core.cache.time.sleep"),
        pytest.raises(PermissionError, match="Cannot quarantine corrupt SQLite database"),
    ):
        _quarantine_corrupt_db(db_locked)

    # Quarantine moves DB + -wal/-shm/-journal together on success.
    db_all = tmp_path / "all.db"
    wal_all = tmp_path / "all.db-wal"
    shm_all = tmp_path / "all.db-shm"
    jrn_all = tmp_path / "all.db-journal"
    db_all.write_bytes(b"corrupt")
    wal_all.write_bytes(b"stale-wal")
    shm_all.write_bytes(b"stale-shm")
    jrn_all.write_bytes(b"stale-journal")
    moved_all = _quarantine_corrupt_db(db_all)
    assert not db_all.exists()
    assert not wal_all.exists()
    assert not shm_all.exists()
    assert not jrn_all.exists()
    assert moved_all.with_name(f"{moved_all.name}-journal").read_bytes() == b"stale-journal"

    # Sidecar rename failure rolls back DB and already-moved sidecars without unlinking.
    db_wal = tmp_path / "wal.db"
    wal_file = tmp_path / "wal.db-wal"
    shm_file = tmp_path / "wal.db-shm"
    jrn_file = tmp_path / "wal.db-journal"
    db_wal.write_bytes(b"corrupt")
    wal_file.write_bytes(b"stale-wal")
    shm_file.write_bytes(b"stale-shm")
    jrn_file.write_bytes(b"stale-journal")

    def fail_sidecar_replace(self: Path, target: Path) -> Path:
        if self.name.endswith(("-wal", "-shm", "-journal")):
            raise PermissionError("sidecar locked")
        return real_replace(self, target)

    with (
        patch.object(Path, "replace", fail_sidecar_replace),
        patch("lokarpg.core.cache.time.sleep"),
        pytest.raises(PermissionError, match="Cannot quarantine SQLite sidecar"),
    ):
        _quarantine_corrupt_db(db_wal)
    assert db_wal.read_bytes() == b"corrupt"
    assert wal_file.read_bytes() == b"stale-wal"
    assert shm_file.read_bytes() == b"stale-shm"
    assert jrn_file.read_bytes() == b"stale-journal"
    assert not tmp_path.joinpath("wal.db.corrupt").exists()

    # Rollback preserves all files even if -shm fails after DB and -wal were moved.
    db_rb = tmp_path / "wal_rb.db"
    wal_rb = tmp_path / "wal_rb.db-wal"
    shm_rb = tmp_path / "wal_rb.db-shm"
    db_rb.write_bytes(b"corrupt-rb")
    wal_rb.write_bytes(b"wal-rb")
    shm_rb.write_bytes(b"shm-rb")

    def fail_shm_only(self: Path, target: Path) -> Path:
        if self == shm_rb:
            raise PermissionError("shm locked")
        return real_replace(self, target)

    with (
        patch.object(Path, "replace", fail_shm_only),
        patch("lokarpg.core.cache.time.sleep"),
        pytest.raises(PermissionError, match="Cannot quarantine SQLite sidecar"),
    ):
        _quarantine_corrupt_db(db_rb)
    assert db_rb.read_bytes() == b"corrupt-rb"
    assert wal_rb.read_bytes() == b"wal-rb"
    assert shm_rb.read_bytes() == b"shm-rb"
    assert not tmp_path.joinpath("wal_rb.db.corrupt").exists()
    assert not tmp_path.joinpath("wal_rb.db.corrupt-wal").exists()


def test_assert_no_secrets_socks_fragment_encoding_and_kv() -> None:
    blocked_values = [
        "socks://user:pass123@127.0.0.1:1080",
        "socks4://user:pass123@127.0.0.1:1080",
        "socks4a://user:pass123@127.0.0.1:1080",
        "socks5://user:pass123@127.0.0.1:1080",
        "socks5h://user:pass123@127.0.0.1:1080",
        "https://example.com/cb#access_token=tok9999",
        "https://example.com/cb%23access_token%3Dtok9999",
        "https%253A%252F%252Fexample.com%252F%253Fapi_key%253Dsecret999",
        "Bearer%2520abcdef123456",
        "password=hunter2",
        "passwd: secretval",
        "api_key=real_secret_123",
        "apikey: real_secret_123",
        "client_secret=real_secret_123",
        "access_token=real_secret_123",
        "auth-token: real_secret_123",
        "api-token=real_secret_123",
    ]
    for val in blocked_values:
        with pytest.raises(CacheSecurityError, match="credential-like"):
            assert_no_secrets({"note": val})

    safe_values = [
        "socks5://user:[REDACTED]@127.0.0.1:1080",
        "https://example.com/cb#access_token=[REDACTED]&ok=1",
        "password=[REDACTED]",
        "api_key: [REDACTED]",
        "access_token=[REDACTED]",
        "client_secret=[REDACTED]",
    ]
    for val in safe_values:
        assert_no_secrets({"note": val})


def test_async_cache_writer_close_drains_on_loop_with_thread_offload(tmp_path: Path) -> None:
    import threading
    from unittest.mock import patch

    import lokarpg.core.cache as cache_mod

    db_path = tmp_path / "drain_thread.db"

    async def run() -> None:
        loop_thread = threading.get_ident()
        exec_threads: list[int] = []
        real_exec = cache_mod._execute_write_batch

        def tracked_exec(*args: object, **kwargs: object) -> list[object]:
            exec_threads.append(threading.get_ident())
            return real_exec(*args, **kwargs)  # type: ignore[arg-type]

        with TranslationCache(db_path) as cache:
            async with cache.async_writer() as writer:
                # Enqueue an item with close() directly so _drain_pending_async runs it.
                loop = asyncio.get_running_loop()
                fut: asyncio.Future[object] = loop.create_future()
                writer._queue.put_nowait(
                    ("upsert_translations", [_sample_entry(source_text="Hi")], False, fut)
                )
                with patch.object(cache_mod, "_execute_write_batch", tracked_exec):
                    await writer.close()
                assert fut.done()
                assert fut.result() == 1
                assert exec_threads
                assert all(tid != loop_thread for tid in exec_threads)

    asyncio.run(run())


def test_schema_v2_migration_preserves_legacy_v0_data(tmp_path: Path) -> None:
    """Opening a legacy user_version=0 DB upgrades in-place to v2 without losing rows."""
    db_path = tmp_path / "legacy_v0.db"
    with contextlib.closing(sqlite3.connect(db_path)) as raw_conn:
        raw_conn.executescript(
            """
            CREATE TABLE translations (
                cache_key TEXT PRIMARY KEY,
                source_hash TEXT NOT NULL,
                context_bucket TEXT NOT NULL,
                speaker_id TEXT NOT NULL,
                mode TEXT NOT NULL,
                provider TEXT NOT NULL,
                model_id TEXT NOT NULL,
                source_text TEXT NOT NULL,
                translated_text TEXT NOT NULL,
                origin TEXT NOT NULL CHECK(origin IN ('draft_mt', 'ai_cerdas', 'human_edit')),
                qa_flags TEXT NOT NULL DEFAULT '[]',
                updated_at TEXT NOT NULL
            );
            CREATE TABLE jobs (
                job_id TEXT PRIMARY KEY,
                project_root TEXT NOT NULL,
                mode TEXT NOT NULL,
                provider TEXT NOT NULL,
                model_id TEXT NOT NULL,
                status TEXT NOT NULL,
                config_json TEXT NOT NULL,
                total_units INTEGER NOT NULL,
                completed_units INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            INSERT INTO translations VALUES (
                'k-legacy', 'h-legacy', 'DIALOGUE', 'NARRATOR', 'ai', 'gemini', 'g-flash',
                'Hello', 'Halo', 'ai_cerdas', '[]', '2026-01-01T00:00:00Z'
            );
            INSERT INTO jobs VALUES (
                'job-legacy', '/game', 'ai', 'gemini', 'g-flash', 'completed',
                '{}', 1, 1, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'
            );
            PRAGMA user_version = 0;
            """
        )
        raw_conn.commit()

    with TranslationCache(db_path) as cache:
        pragmas = cache.get_pragmas()
        assert pragmas["user_version"] == 3
        preserved = cache.get_translation("k-legacy")
        assert preserved is not None
        assert preserved.translated_text == "Halo"
        assert preserved.source_lang == "en"
        assert cache.get_job("job-legacy") is not None

    with contextlib.closing(sqlite3.connect(db_path)) as raw_conn:
        tables = {
            row[0]
            for row in raw_conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        indexes = {
            row[0]
            for row in raw_conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            ).fetchall()
        }
        assert "unit_repairs" in tables
        assert "idx_unit_repairs_job_lang_status" in indexes


def test_unit_repairs_crud_batch_and_cascade_delete(tmp_path: Path) -> None:
    """unit_repairs supports upsert, point/chunked batch lookup, filters, delete, and cascade."""
    from lokarpg.core.models import UnitRepairRecord

    db_path = tmp_path / "repairs.db"
    with TranslationCache(db_path) as cache:
        assert cache.get_pragmas()["user_version"] == 3
        cache.create_job(
            job_id="job-rep-1",
            project_root=tmp_path / "game",
            mode="ai",
            provider="openai",
            model_id="gpt-4o-mini",
            config={},
            total_units=450,
        )

        # Upsert > 400 rows to verify chunked batch lookup stays under SQLite param limits.
        records = [
            UnitRepairRecord(
                job_id="job-rep-1",
                unit_id=f"u{i}",
                source_lang="ja" if i % 2 == 0 else "en",
                source_hash=f"hash-{i}",
                status="accepted" if i % 3 == 0 else "rejected",
                origin_tier="ai_cerdas",
                original_text=f"orig-{i}",
                repaired_text=f"fixed-{i}" if i % 3 == 0 else None,
                qa_flags_before=("qa_script_leak",),
                qa_flags_after=() if i % 3 == 0 else ("qa_script_leak",),
                provider="openai",
                model="gpt-4o-mini",
                prompt_version="repair-v1",
                attempts=1,
            )
            for i in range(420)
        ]
        written = cache.upsert_unit_repairs(records)
        assert written == 420

        # Point lookup + update upsert preserves created_at and updates status/attempts.
        rec0 = cache.get_unit_repair("job-rep-1", "u0", "ja", "hash-0")
        assert rec0 is not None
        assert rec0.status == "accepted"
        assert rec0.repaired_text == "fixed-0"
        assert rec0.qa_flags_before == ("qa_script_leak",)
        assert rec0.qa_flags_after == ()
        assert rec0.created_at != ""

        cache.upsert_unit_repairs(
            [
                rec0.model_copy(
                    update={
                        "status": "failed",
                        "attempts": 2,
                        "last_error": "timeout",
                    }
                )
            ]
        )
        rec0_updated = cache.get_unit_repair("job-rep-1", "u0", "ja", "hash-0")
        assert rec0_updated is not None
        assert rec0_updated.status == "failed"
        assert rec0_updated.attempts == 2
        assert rec0_updated.last_error == "timeout"

        # Chunked batch lookup (>400 pairs) returns all requested keys.
        ja_keys = [(f"u{i}", f"hash-{i}") for i in range(0, 420, 2)]
        batch_map = cache.get_unit_repairs_batch("job-rep-1", "ja", ja_keys)
        assert len(batch_map) == len(ja_keys)
        assert batch_map[("u0", "hash-0")].status == "failed"

        # Test >400 keys in a single batch lookup directly.
        many_keys = [(f"u{i}", f"hash-{i}") for i in range(420)]
        ja_many = cache.get_unit_repairs_batch("job-rep-1", "ja", many_keys)
        assert len(ja_many) == 210

        # Filtered listing and scoped deletion.
        failed_ja = cache.list_unit_repairs("job-rep-1", source_lang="ja", status="failed")
        assert [r.unit_id for r in failed_ja] == ["u0"]
        deleted_en = cache.delete_unit_repairs("job-rep-1", source_lang="en")
        assert deleted_en == 210
        assert cache.list_unit_repairs("job-rep-1", source_lang="en") == []
        assert len(cache.list_unit_repairs("job-rep-1", source_lang="ja")) == 210

        # Deleting parent job cascade-deletes all remaining unit_repairs rows.
        cache.delete_job("job-rep-1")
        assert cache.list_unit_repairs("job-rep-1") == []


def test_wave2d_mark_unit_progress_delta_accuracy_and_reset(tmp_path: Path) -> None:
    """Delta completed_units stays exact (zero COUNT(*) scan) for dup, re-mark, rollback, reset."""
    db_path = tmp_path / "delta_progress.db"
    with TranslationCache(db_path) as cache:
        cache.create_job(
            job_id="job-delta-1",
            project_root=tmp_path / "game",
            mode="free",
            provider="google_free",
            model_id="clients5",
            config={},
            total_units=4,
        )
        cache.register_job_units(
            "job-delta-1",
            [
                UnitProgressRecord(
                    job_id="job-delta-1",
                    unit_id=f"u{i}",
                    file_name="Map001.json",
                    cache_key=f"k{i}",
                    status="pending",
                )
                for i in range(4)
            ],
        )
        assert cache.get_job("job-delta-1").completed_units == 0  # type: ignore[union-attr]

        traced_sql: list[str] = []
        cache._conn.set_trace_callback(traced_sql.append)
        try:
            # Duplicate unit_id in one batch (last-write-wins: pending -> translated).
            cache.mark_unit_progress(
                [
                    UnitProgressRecord(
                        job_id="job-delta-1",
                        unit_id="u0",
                        file_name="Map001.json",
                        cache_key="k0",
                        status="pending",
                    ),
                    UnitProgressRecord(
                        job_id="job-delta-1",
                        unit_id="u0",
                        file_name="Map001.json",
                        cache_key="k0",
                        status="translated",
                    ),
                    UnitProgressRecord(
                        job_id="job-delta-1",
                        unit_id="u1",
                        file_name="Map001.json",
                        cache_key="k1",
                        status="quarantined",
                    ),
                    # Brand-new unit not pre-registered via register_job_units.
                    UnitProgressRecord(
                        job_id="job-delta-1",
                        unit_id="u99",
                        file_name="Map001.json",
                        cache_key="k99",
                        status="skipped",
                    ),
                ]
            )
            assert cache.get_job("job-delta-1").completed_units == 3  # type: ignore[union-attr]

            # Re-mark translated -> quarantined => delta 0; quarantined -> pending => delta -1.
            cache.mark_unit_progress(
                [
                    UnitProgressRecord(
                        job_id="job-delta-1",
                        unit_id="u0",
                        file_name="Map001.json",
                        cache_key="k0",
                        status="quarantined",
                    ),
                    UnitProgressRecord(
                        job_id="job-delta-1",
                        unit_id="u1",
                        file_name="Map001.json",
                        cache_key="k1",
                        status="pending",
                    ),
                ]
            )
            assert cache.get_job("job-delta-1").completed_units == 2  # type: ignore[union-attr]

            # Reset sets completed_units to 0 directly.
            cache.reset_job_progress("job-delta-1")
            assert cache.get_job("job-delta-1").completed_units == 0  # type: ignore[union-attr]
        finally:
            cache._conn.set_trace_callback(None)

        assert not any("COUNT(*)" in sql.upper() for sql in traced_sql), traced_sql


def test_w5a_reset_job_progress_deletes_unit_repairs_atomically(tmp_path: Path) -> None:
    """reset_job_progress must delete unit_repairs for that job within the same reset action."""
    from lokarpg.core.models import UnitRepairRecord

    db_path = tmp_path / "reset_repairs.db"
    with TranslationCache(db_path) as cache:
        cache.create_job("j-reset-1", tmp_path, "ai", "openai_compat", "m", {})
        cache.create_job("j-reset-2", tmp_path, "ai", "openai_compat", "m", {})
        cache.mark_unit_progress(
            [
                UnitProgressRecord(
                    job_id="j-reset-1",
                    unit_id="u0",
                    file_name="Map001.json",
                    cache_key="k0",
                    status="translated",
                )
            ]
        )
        cache.upsert_unit_repairs(
            [
                UnitRepairRecord(
                    job_id="j-reset-1",
                    unit_id="u0",
                    source_lang="en",
                    source_hash="h0",
                    status="accepted",
                    origin_tier="mt",
                    original_text="old",
                    repaired_text="new",
                    provider="openai_compat",
                    model="m",
                    prompt_version="repair-v1",
                    attempts=1,
                ),
                UnitRepairRecord(
                    job_id="j-reset-2",
                    unit_id="u0",
                    source_lang="en",
                    source_hash="h0",
                    status="accepted",
                    origin_tier="mt",
                    original_text="old2",
                    repaired_text="new2",
                    provider="openai_compat",
                    model="m",
                    prompt_version="repair-v1",
                    attempts=1,
                ),
            ]
        )
        changed = cache.reset_job_progress("j-reset-1")
        assert changed == 1
        assert cache.list_unit_repairs("j-reset-1") == []
        assert len(cache.list_unit_repairs("j-reset-2")) == 1


def test_w5b_closed_cache_raises_runtime_error_and_async_writer_waits_executor(
    tmp_path: Path,
) -> None:
    """Closed TranslationCache raises RuntimeError; AsyncCacheWriter waits for executor."""
    import asyncio
    import threading

    from lokarpg.core import cache as cache_mod

    db_path = tmp_path / "closed_guard.db"
    c = TranslationCache(db_path)
    c.close()

    with pytest.raises(RuntimeError, match="closed"):
        c.get_translation("k")
    with pytest.raises(RuntimeError, match="closed"):
        c.update_job_status("j", "running")

    # AsyncCacheWriter.close() cancelled mid-thread must wait for in-flight thread to exit.
    c2 = TranslationCache(tmp_path / "writer_sync.db")
    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    orig_exec = cache_mod._execute_write_batch

    def _slow_exec(cache_obj: TranslationCache, batch: Any) -> Any:
        entered.set()
        release.wait(timeout=2.0)
        try:
            return orig_exec(cache_obj, batch)
        finally:
            finished.set()

    async def _run() -> None:
        writer = c2.async_writer()
        await writer.__aenter__()
        orig = cache_mod._execute_write_batch
        orig_wait = writer._wait_in_flight_executor_async

        async def _release_during_wait() -> None:
            threading.Thread(target=release.set, daemon=True).start()
            await orig_wait()

        cache_mod._execute_write_batch = _slow_exec  # type: ignore[assignment]
        writer._wait_in_flight_executor_async = _release_during_wait  # type: ignore[method-assign]
        try:
            submit_task = asyncio.create_task(writer.flush())
            assert await asyncio.to_thread(entered.wait, 3.0)
            close_task = asyncio.create_task(writer.close())
            for _ in range(5):
                if writer._closed:
                    break
                await asyncio.sleep(0)
            assert writer._closed
            close_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await close_task
            assert finished.is_set(), (
                "writer.close() returned while executor thread was still running"
            )
            submit_task.cancel()
            await asyncio.gather(submit_task, return_exceptions=True)
        finally:
            cache_mod._execute_write_batch = orig  # type: ignore[assignment]
            c2.close()

    asyncio.run(_run())
