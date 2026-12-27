"""Wave 3A TDD tests: 6-tier precedence, WAL snapshot, atomic undo, F&R 409, and scale."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest
from conftest import async_wait_until

from lokarpg.core.builder import (
    _build_unit_manual_xlsx_key,
    export_review_xlsx,
    import_review_xlsx,
    resolve_cached_translations,
)
from lokarpg.core.cache import (
    _SQLITE_SNAPSHOT_CHUNK_SIZE,
    TranslationCache,
    build_cache_key,
    hash_source_text,
)
from lokarpg.core.models import (
    CacheEntry,
    DatabaseTerms,
    EditorReplacePreviewResponse,
    EditorUnitItem,
    FontInfo,
    LogicScanReport,
    ParsedProject,
    PluginFlags,
    ProjectProfile,
    TextUnit,
    UnitProgressRecord,
    UnitRepairRecord,
)
from lokarpg.core.precedence import (
    EffectiveTranslation,
    SourceTier,
    build_unit_manual_keys,
    resolve_effective_translation,
)
from lokarpg.web.job_manager import JobManager, ReplacePreviewStaleError
from lokarpg.web.server import create_app

FIXTURE_ROOT = Path(__file__).resolve().parent / "fixtures" / "sample_mv_game"
HEADERS = {"X-Local-Token": "w3a-tok", "Origin": "http://127.0.0.1:18470"}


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


def _make_entry(
    key: str,
    src: str,
    dst: str,
    *,
    origin: str = "draft_mt",
    bucket: str = "DIALOGUE",
    speaker: str = "Hero",
    source_lang: str = "en",
) -> CacheEntry:
    return CacheEntry(
        cache_key=key,
        source_hash=hash_source_text(src),
        context_bucket=bucket,
        speaker_id=speaker,
        mode="human" if origin == "human_edit" else "free",
        provider="manual" if origin == "human_edit" else "google_free",
        model_id="xlsx" if origin == "human_edit" else "clients5",
        source_text=src,
        translated_text=dst,
        origin=origin,  # type: ignore[arg-type]
        source_lang=source_lang,
    )


def _make_unit(uid: str = "u1", src: str = "Hello hero!") -> TextUnit:
    return TextUnit(
        unit_id=uid,
        file_name="Map001.json",
        bucket="DIALOGUE",
        speaker="Hero",
        source_text=src,
        location="Map001:ev1:p1",
    )


def test_precedence_6tier_order_and_legacy_human_job_fallback() -> None:
    unit = _make_unit("u1", "Hello hero!")
    k_unit, k_xlsx, k_mtool = build_unit_manual_keys(unit, source_lang="en")
    assert k_unit == _build_unit_manual_xlsx_key(
        unit.unit_id, unit.speaker, unit.bucket, unit.source_text, source_lang="en"
    )

    e_t1 = _make_entry(k_unit, unit.source_text, "T1 Unit Manual", origin="human_edit")
    e_t2 = _make_entry(k_xlsx, unit.source_text, "T2 Manual XLSX", origin="human_edit")
    e_t3 = _make_entry(k_mtool, unit.source_text, "T3 Manual MTool", origin="human_edit")
    e_t4 = _make_entry("k_tm", unit.source_text, "T4 Human TM", origin="human_edit")
    r_t5 = UnitRepairRecord(
        job_id="j1",
        unit_id=unit.unit_id,
        source_lang="en",
        source_hash=hash_source_text(unit.source_text),
        status="accepted",
        repaired_text="T5 AI Repair",
    )
    e_legacy_human = _make_entry("k_job", unit.source_text, "T6 Legacy Human", origin="human_edit")
    e_mt = _make_entry("k_job", unit.source_text, "T6 MT Text", origin="draft_mt")
    prog_ok = UnitProgressRecord(
        job_id="j1",
        unit_id=unit.unit_id,
        file_name="Map001.json",
        cache_key="k_job",
        status="translated",
    )
    prog_skip = UnitProgressRecord(
        job_id="j1",
        unit_id=unit.unit_id,
        file_name="Map001.json",
        cache_key="k_job",
        status="skipped",
    )
    prog_quar = UnitProgressRecord(
        job_id="j1",
        unit_id=unit.unit_id,
        file_name="Map001.json",
        cache_key="k_job",
        status="quarantined",
        error_detail="broken_tag",
    )

    # T1 wins over everything, base points to T2.
    res_t1 = resolve_effective_translation(
        unit,
        unit_manual_entry=e_t1,
        xlsx_entry=e_t2,
        mtool_entry=e_t3,
        tm_entry=e_t4,
        repair_entry=r_t5,
        prog=prog_ok,
        job_entry=e_legacy_human,
        source_lang="en",
    )
    assert isinstance(res_t1, EffectiveTranslation)
    assert res_t1.text == "T1 Unit Manual"
    assert res_t1.tier == "unit_manual"
    assert res_t1.has_unit_override is True
    assert res_t1.base_tier == "manual_xlsx"
    assert res_t1.base_text == "T2 Manual XLSX"
    assert res_t1.winner_bucket == "human"
    assert res_t1.is_edited is True

    # T2 beats T3, T4, T5, AND legacy job_entry(human_edit)!
    res_t2 = resolve_effective_translation(
        unit,
        xlsx_entry=e_t2,
        mtool_entry=e_t3,
        tm_entry=e_t4,
        repair_entry=r_t5,
        prog=prog_ok,
        job_entry=e_legacy_human,
        source_lang="en",
    )
    assert res_t2.text == "T2 Manual XLSX"
    assert res_t2.tier == "manual_xlsx"
    assert res_t2.has_unit_override is False
    assert res_t2.base_tier == "manual_xlsx"
    assert res_t2.base_text == "T2 Manual XLSX"

    # T3 beats T4, T5, and legacy job_entry(human_edit).
    res_t3 = resolve_effective_translation(
        unit,
        mtool_entry=e_t3,
        tm_entry=e_t4,
        repair_entry=r_t5,
        prog=prog_ok,
        job_entry=e_legacy_human,
        source_lang="en",
    )
    assert res_t3.text == "T3 Manual MTool"
    assert res_t3.tier == "manual_mtool"

    # T4 beats T5 and legacy job_entry(human_edit).
    res_t4 = resolve_effective_translation(
        unit,
        tm_entry=e_t4,
        repair_entry=r_t5,
        prog=prog_ok,
        job_entry=e_legacy_human,
        source_lang="en",
    )
    assert res_t4.text == "T4 Human TM"
    assert res_t4.tier == "human_tm"

    # T5 accepted repair beats T6 (skipped/quarantined/legacy_human_job/mt).
    res_t5 = resolve_effective_translation(
        unit,
        repair_entry=r_t5,
        prog=prog_ok,
        job_entry=e_legacy_human,
        source_lang="en",
    )
    assert res_t5.text == "T5 AI Repair"
    assert res_t5.tier == "ai_repair"
    assert res_t5.origin == "ai_repair"
    assert res_t5.winner_bucket == "repair"

    # Rejected repair falls through to T6 MT.
    r_rejected = r_t5.model_copy(update={"status": "rejected"})
    res_mt = resolve_effective_translation(
        unit,
        repair_entry=r_rejected,
        prog=prog_ok,
        job_entry=e_mt,
        source_lang="en",
    )
    assert res_mt.text == "T6 MT Text"
    assert res_mt.tier == "mt"
    assert res_mt.winner_bucket == "mt"

    # T6 legacy job_entry(human_edit) works as fallback.
    res_legacy = resolve_effective_translation(
        unit,
        prog=prog_ok,
        job_entry=e_legacy_human,
        source_lang="en",
    )
    assert res_legacy.text == "T6 Legacy Human"
    assert res_legacy.tier == "legacy_human_job"
    assert res_legacy.winner_bucket == "human"
    assert res_legacy.has_unit_override is False
    assert res_legacy.is_edited is True

    # T6 skipped & quarantined & untranslated.
    res_skip = resolve_effective_translation(unit, prog=prog_skip, job_entry=e_mt, source_lang="en")
    assert res_skip.tier == "skipped"
    assert res_skip.winner_bucket == "skipped"

    res_quar = resolve_effective_translation(unit, prog=prog_quar, job_entry=e_mt, source_lang="en")
    assert res_quar.tier == "quarantined"
    assert res_quar.text == ""
    assert res_quar.is_quarantined is True
    assert res_quar.quarantine_reason == "broken_tag"

    res_untr = resolve_effective_translation(unit, source_lang="en")
    assert res_untr.tier == "untranslated"
    assert res_untr.text == ""
    assert res_untr.winner_bucket == "untranslated"

    # Model additive fields & type smoke check.
    tier_check: SourceTier = res_t1.tier
    assert tier_check == "unit_manual"
    item = EditorUnitItem(
        unit_id="u1",
        index=0,
        file_name="Map001.json",
        location="loc",
        bucket="DIALOGUE",
        source_text="Hi",
        translated_text="Hai",
        machine_text="Hai",
        origin="human_edit",
        status="edited",
        has_unit_override=True,
        source_tier="unit_manual",
        base_text="T5 AI Repair",
        base_tier="ai_repair",
    )
    assert item.has_unit_override is True
    assert item.base_tier == "ai_repair"
    prev = EditorReplacePreviewResponse(preview_hash="abc123")
    assert prev.preview_hash == "abc123"


def test_cache_load_resolution_snapshot_chunking_499_and_non_human_batch(tmp_path: Path) -> None:
    assert _SQLITE_SNAPSHOT_CHUNK_SIZE == 499
    db_path = tmp_path / "snap.sqlite"
    with TranslationCache(db_path) as cache:
        cache.create_job("job-snap", tmp_path, "free", "google_free", "clients5", {})
        entries: list[CacheEntry] = []
        progress: list[UnitProgressRecord] = []
        lookup_keys: list[str] = []
        tm_keys: list[tuple[str, str]] = []
        repair_keys: list[tuple[str, str]] = []
        for i in range(520):
            src = f"Line number {i}"
            k_mt = f"k_mt_{i}"
            k_hm = f"k_hm_{i}"
            entries.append(_make_entry(k_mt, src, f"MT {i}", origin="draft_mt"))
            entries.append(_make_entry(k_hm, src, f"HM {i}", origin="human_edit"))
            progress.append(
                UnitProgressRecord(
                    job_id="job-snap",
                    unit_id=f"u{i}",
                    file_name="Map001.json",
                    cache_key=k_mt,
                    status="translated",
                )
            )
            lookup_keys.append(k_hm)
            tm_keys.append((hash_source_text(src), "DIALOGUE"))
            repair_keys.append((f"u{i}", hash_source_text(src)))

        cache.upsert_translations(entries, allow_overwrite_human=True)
        cache.register_job_units("job-snap", progress)
        cache.upsert_unit_repairs(
            [
                UnitRepairRecord(
                    job_id="job-snap",
                    unit_id="u0",
                    source_lang="en",
                    source_hash=hash_source_text("Line number 0"),
                    status="accepted",
                    repaired_text="Repaired 0",
                )
            ]
        )

        # Verify query plan still uses idx_translations_tm via unary +origin.
        plan_rows = cache._conn.execute(
            "EXPLAIN QUERY PLAN SELECT *, rowid AS _rowid FROM translations "
            "WHERE source_hash IN (?, ?) AND +origin = 'human_edit' AND source_lang = ?;",
            (tm_keys[0][0], tm_keys[1][0], "en"),
        ).fetchall()
        plan_text = " ".join(str(row["detail"]) for row in plan_rows)
        assert "idx_translations_tm" in plan_text

        snap = cache.load_resolution_snapshot(
            "job-snap",
            lookup_keys,
            tm_keys=tm_keys,
            repair_keys=repair_keys,
            source_lang="en",
        )
        assert len(snap.progress_map) == 520
        assert len(snap.entries) == 1040
        assert len(snap.human_tm) == 520
        assert snap.human_tm[tm_keys[519]].translated_text == "HM 519"
        assert ("u0", hash_source_text("Line number 0")) in snap.repairs

        non_human = cache.lookup_non_human_texts_batch(tm_keys[:5], source_lang="en")
        assert len(non_human) == 5
        assert non_human[tm_keys[0]] == {"MT 0"}


def test_cache_apply_translation_batch_is_atomic(tmp_path: Path) -> None:
    db_path = tmp_path / "atomic.sqlite"
    with TranslationCache(db_path) as cache:
        e1 = _make_entry("k1", "One", "Satu", origin="human_edit")
        e2 = _make_entry("k2", "Two", "Dua", origin="human_edit")
        cache.upsert_translations([e1, e2], allow_overwrite_human=True)

        # Force mid-transaction failure during upsert after delete -> delete MUST roll back!
        bad_entry = e2.model_copy(update={"cache_key": "k3", "origin": "bad_origin"})  # type: ignore[arg-type]
        with pytest.raises(sqlite3.IntegrityError):
            cache.apply_translation_batch(
                delete_keys=["k1"],
                upsert_entries=[bad_entry],
                allow_overwrite_human=True,
            )
        assert cache.get_translation("k1") is not None
        assert cache.get_translation("k3") is None

        # Valid batch commits both delete and upsert together.
        e3 = _make_entry("k3", "Three", "Tiga", origin="human_edit")
        deleted, upserted = cache.apply_translation_batch(
            delete_keys=["k1"],
            upsert_entries=[e3],
            allow_overwrite_human=True,
        )
        assert deleted == 1
        assert upserted == 1
        assert cache.get_translation("k1") is None
        assert cache.get_translation("k3") is not None


def test_import_review_xlsx_uses_targeted_batch_lookup_not_full_db_scan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unit = _make_unit("u1", "Hello hero!")
    profile = ProjectProfile(
        project_root=tmp_path,
        app_root=tmp_path,
        data_dir=tmp_path / "data",
        engine="mv",
        game_title="ScaleTest",
        plugins=PluginFlags(),
        font=FontInfo(),
        database=DatabaseTerms(),
    )
    parsed = ParsedProject(profile=profile, units=(unit,), logic_scan=LogicScanReport())
    xlsx_path = tmp_path / "review.xlsx"
    export_review_xlsx(parsed, {"u1": "Halo pahlawan baru!"}, xlsx_path)

    db_path = tmp_path / "scale.sqlite"
    with TranslationCache(db_path) as cache:
        cache.create_job("j-scale", tmp_path, "free", "google_free", "clients5", {})
        # Seed unrelated DB rows that must NOT trigger full-table load.
        cache.upsert_translations(
            [
                _make_entry(f"other_{i}", f"Other {i}", f"Lain {i}", origin="human_edit")
                for i in range(50)
            ],
            allow_overwrite_human=True,
        )

        def _forbid_full_scan(*_args: object, **_kwargs: object) -> object:
            raise AssertionError("import_review_xlsx must not full-scan entire DB")

        monkeypatch.setattr(cache, "get_human_edits_by_source_and_bucket", _forbid_full_scan)
        monkeypatch.setattr(cache, "get_non_human_texts_by_source_and_bucket", _forbid_full_scan)

        imported = import_review_xlsx(
            xlsx_path,
            cache,
            parsed=parsed,
            job_id="j-scale",
            source_lang="en",
        )
        assert imported == 1
        resolved, _ = resolve_cached_translations(parsed, cache, job_id="j-scale", source_lang="en")
        assert resolved["u1"] == "Halo pahlawan baru!"


@pytest.mark.anyio
async def test_resolve_unit_states_sync_skips_measurer_when_not_full_qa(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import lokarpg.web.job_manager as jm_mod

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

    def _forbid_measurer(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("TextWidthMeasurer must be skipped when run_full_qa=False")

    monkeypatch.setattr(jm_mod, "TextWidthMeasurer", _forbid_measurer)
    with TranslationCache(job.workspace.db_path) as cache:
        rows, qa_counts, measurer, _max_w = jm._resolve_unit_states_sync(
            job, cache, run_full_qa=False
        )
    assert rows
    assert qa_counts == {}
    assert measurer is None
    await jm.shutdown()


@pytest.mark.anyio
async def test_editor_reset_cache_hit_follows_6tier_and_replace_preview_hash_409(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    game_root = _copy_fixture_game(tmp_path / "game")

    def free_handler(request: httpx.Request) -> httpx.Response:
        queries = parse_qs(request.content.decode("utf-8"))["q"]
        return httpx.Response(200, json=[f"ID: {q}" for q in queries])

    jm = JobManager(transport=httpx.MockTransport(free_handler), keepalive_interval=0.05)
    app = create_app(port=18470, session_token="w3a-tok", job_manager=jm)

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

        async def _poll() -> bool:
            return (await client.get(f"/api/jobs/{job_id}", headers=HEADERS)).json()[
                "status"
            ] == "completed"

        await async_wait_until(_poll, timeout=10.0, interval=0.05)
        job = jm._get_job(job_id)

        units = (await client.get(f"/api/jobs/{job_id}/units", headers=HEADERS)).json()["units"]
        plain_units = [u for u in units if not u["tags"]]
        u_repair = plain_units[0]
        u_xlsx = plain_units[1]

        # Seed T5 ai_repair on u_repair and T2 k_xlsx on u_xlsx.
        k_xlsx = build_cache_key(
            mode="human",
            provider="manual",
            model_id="xlsx",
            prompt_ver="v1",
            glossary_hash="none",
            pronoun_matrix_hash="none",
            style_guide_hash="none",
            speaker_id=u_xlsx["speaker"],
            context_bucket=u_xlsx["bucket"],
            normalized_source=u_xlsx["source_text"],
            source_lang="en",
        )
        with TranslationCache(job.workspace.db_path) as cache:
            cache.upsert_unit_repairs(
                [
                    UnitRepairRecord(
                        job_id=job_id,
                        unit_id=u_repair["unit_id"],
                        source_lang="en",
                        source_hash=hash_source_text(u_repair["source_text"]),
                        status="accepted",
                        repaired_text="Hasil Perbaikan AI",
                    )
                ]
            )
            cache.upsert_translations(
                [
                    _make_entry(
                        k_xlsx, u_xlsx["source_text"], "Hasil Impor Excel", origin="human_edit"
                    )
                ],
                allow_overwrite_human=True,
            )
        job.editor_state_cache = None
        job.editor_index_rev = -1

        # Warm cache via GET /units and verify base_tier + has_unit_override=False before edit.
        warmed = (await client.get(f"/api/jobs/{job_id}/units", headers=HEADERS)).json()["units"]
        by_uid = {u["unit_id"]: u for u in warmed}
        assert by_uid[u_repair["unit_id"]]["translated_text"] == "Hasil Perbaikan AI"
        assert by_uid[u_repair["unit_id"]]["source_tier"] == "ai_repair"
        assert by_uid[u_repair["unit_id"]]["has_unit_override"] is False
        assert by_uid[u_xlsx["unit_id"]]["translated_text"] == "Hasil Impor Excel"
        assert by_uid[u_xlsx["unit_id"]]["source_tier"] == "manual_xlsx"
        assert by_uid[u_xlsx["unit_id"]]["has_unit_override"] is False

        # Edit both units (creates T1 unit_manual override).
        p1 = (
            await client.patch(
                f"/api/jobs/{job_id}/units/{u_repair['unit_id']}",
                headers=HEADERS,
                json={"translated_text": "Edit Manual 1"},
            )
        ).json()["unit"]
        assert p1["has_unit_override"] is True
        assert p1["source_tier"] == "unit_manual"
        assert p1["base_tier"] == "ai_repair"
        assert p1["base_text"] == "Hasil Perbaikan AI"

        p2 = (
            await client.patch(
                f"/api/jobs/{job_id}/units/{u_xlsx['unit_id']}",
                headers=HEADERS,
                json={"translated_text": "Edit Manual 2"},
            )
        ).json()["unit"]
        assert p2["has_unit_override"] is True
        assert p2["base_tier"] == "manual_xlsx"
        assert p2["base_text"] == "Hasil Impor Excel"

        # Reset while editor_state_cache is WARM -> must restore T5 and T2 accurately!
        r1 = (
            await client.post(
                f"/api/jobs/{job_id}/units/{u_repair['unit_id']}/reset", headers=HEADERS
            )
        ).json()["unit"]
        assert r1["translated_text"] == "Hasil Perbaikan AI"
        assert r1["source_tier"] == "ai_repair"
        assert r1["has_unit_override"] is False

        r2 = (
            await client.post(
                f"/api/jobs/{job_id}/units/{u_xlsx['unit_id']}/reset", headers=HEADERS
            )
        ).json()["unit"]
        assert r2["translated_text"] == "Hasil Impor Excel"
        assert r2["source_tier"] == "manual_xlsx"
        assert r2["has_unit_override"] is False

        # F&R preview_hash optimistic concurrency: stale hash -> 409 replace_preview_stale.
        prev_resp = await client.post(
            f"/api/jobs/{job_id}/units/replace-preview",
            headers=HEADERS,
            json={"find": "ID:", "replace": "ID2:", "scope": "all"},
        )
        assert prev_resp.status_code == 200
        prev_data = prev_resp.json()
        assert len(prev_data["preview_hash"]) == 64
        stale_hash = prev_data["preview_hash"]

        # Mutate one matched unit without tags between preview and apply.
        plain_sample = next(s for s in prev_data["samples"] if not by_uid[s["unit_id"]]["tags"])
        first_sample_uid = plain_sample["unit_id"]
        mut_resp = await client.patch(
            f"/api/jobs/{job_id}/units/{first_sample_uid}",
            headers=HEADERS,
            json={"translated_text": "Berubah Total Tanpa Prefix"},
        )
        assert mut_resp.status_code == 200

        stale_apply = await client.post(
            f"/api/jobs/{job_id}/units/replace-apply",
            headers=HEADERS,
            json={
                "find": "ID:",
                "replace": "ID2:",
                "scope": "all",
                "expected_preview_hash": stale_hash,
            },
        )
        assert stale_apply.status_code == 409
        assert stale_apply.json().get("code") == "replace_preview_stale"

        # Verify ReplacePreviewStaleError is raised directly at JobManager level too.
        with pytest.raises(ReplacePreviewStaleError):
            await jm.apply_replace_units(
                job_id,
                find="ID:",
                replace="ID2:",
                scope="all",
                expected_preview_hash=stale_hash,
            )

        # Fresh preview -> apply with matching expected_preview_hash succeeds.
        fresh_prev = (
            await client.post(
                f"/api/jobs/{job_id}/units/replace-preview",
                headers=HEADERS,
                json={"find": "ID:", "replace": "ID2:", "scope": "all"},
            )
        ).json()
        ok_apply = await client.post(
            f"/api/jobs/{job_id}/units/replace-apply",
            headers=HEADERS,
            json={
                "find": "ID:",
                "replace": "ID2:",
                "scope": "all",
                "expected_preview_hash": fresh_prev["preview_hash"],
            },
        )
        assert ok_apply.status_code == 200
        assert ok_apply.json()["updated_count"] >= 1

        # Undo batch uses atomic apply_translation_batch.
        atomic_calls = 0
        orig_apply_batch = TranslationCache.apply_translation_batch

        def _spy_apply_batch(
            self: TranslationCache, *args: object, **kwargs: object
        ) -> tuple[int, int]:
            nonlocal atomic_calls
            atomic_calls += 1
            return orig_apply_batch(self, *args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(TranslationCache, "apply_translation_batch", _spy_apply_batch)
        undo_resp = await client.post(f"/api/jobs/{job_id}/units/undo-batch", headers=HEADERS)
        assert undo_resp.status_code == 200
        assert atomic_calls == 1


def test_w5a_import_review_xlsx_respects_tier5_accepted_repair(tmp_path: Path) -> None:
    """Untouched Tier-5 repair must not promote to human; revert to DRAFT_MT writes Tier 1."""
    from lokarpg.core.models import UnitRepairRecord

    u0 = _make_unit("u0", "Wait for the king.")
    u1 = _make_unit("u1", "Wait for the queen.")
    profile = ProjectProfile(
        project_root=tmp_path,
        app_root=tmp_path,
        data_dir=tmp_path / "data",
        engine="mv",
        game_title="RepairImportTest",
        plugins=PluginFlags(),
        font=FontInfo(),
        database=DatabaseTerms(),
    )
    parsed = ParsedProject(profile=profile, units=(u0, u1), logic_scan=LogicScanReport())
    db_path = tmp_path / "repair_import.db"
    with TranslationCache(db_path) as cache:
        job_id = "j-rep-imp"
        k0 = build_cache_key(
            mode="ai",
            provider="openai_compat",
            model_id="m",
            prompt_ver="v1",
            glossary_hash="none",
            pronoun_matrix_hash="none",
            style_guide_hash="none",
            speaker_id=u0.speaker,
            context_bucket=u0.bucket,
            normalized_source=u0.source_text,
            source_lang="en",
        )
        k1 = build_cache_key(
            mode="ai",
            provider="openai_compat",
            model_id="m",
            prompt_ver="v1",
            glossary_hash="none",
            pronoun_matrix_hash="none",
            style_guide_hash="none",
            speaker_id=u1.speaker,
            context_bucket=u1.bucket,
            normalized_source=u1.source_text,
            source_lang="en",
        )
        cache.create_job(job_id, tmp_path, "ai", "openai_compat", "m", {})
        cache.upsert_translations(
            [
                CacheEntry(
                    cache_key=k0,
                    source_hash=hash_source_text(u0.source_text),
                    context_bucket=u0.bucket,
                    speaker_id=u0.speaker,
                    mode="ai",
                    provider="openai_compat",
                    model_id="m",
                    source_text=u0.source_text,
                    translated_text="DRAFT_MT_0",
                    origin="draft_mt",
                    source_lang="en",
                ),
                CacheEntry(
                    cache_key=k1,
                    source_hash=hash_source_text(u1.source_text),
                    context_bucket=u1.bucket,
                    speaker_id=u1.speaker,
                    mode="ai",
                    provider="openai_compat",
                    model_id="m",
                    source_text=u1.source_text,
                    translated_text="DRAFT_MT_1",
                    origin="draft_mt",
                    source_lang="en",
                ),
            ]
        )
        cache.mark_unit_progress(
            [
                UnitProgressRecord(
                    job_id=job_id,
                    unit_id="u0",
                    file_name=u0.file_name,
                    cache_key=k0,
                    status="translated",
                ),
                UnitProgressRecord(
                    job_id=job_id,
                    unit_id="u1",
                    file_name=u1.file_name,
                    cache_key=k1,
                    status="translated",
                ),
            ]
        )
        cache.upsert_unit_repairs(
            [
                UnitRepairRecord(
                    job_id=job_id,
                    unit_id="u0",
                    source_lang="en",
                    source_hash=hash_source_text(u0.source_text),
                    status="accepted",
                    origin_tier="mt",
                    original_text="DRAFT_MT_0",
                    repaired_text="REPAIRED_0",
                    provider="openai_compat",
                    model="m",
                    prompt_version="repair-v1",
                    attempts=1,
                ),
                UnitRepairRecord(
                    job_id=job_id,
                    unit_id="u1",
                    source_lang="en",
                    source_hash=hash_source_text(u1.source_text),
                    status="accepted",
                    origin_tier="mt",
                    original_text="DRAFT_MT_1",
                    repaired_text="REPAIRED_1",
                    provider="openai_compat",
                    model="m",
                    prompt_version="repair-v1",
                    attempts=1,
                ),
            ]
        )

        xlsx_path = tmp_path / "review.xlsx"
        # u0 left untouched at REPAIRED_0; u1 explicitly reverted back to DRAFT_MT_1.
        export_review_xlsx(parsed, {"u0": "REPAIRED_0", "u1": "DRAFT_MT_1"}, xlsx_path)

        imported = import_review_xlsx(
            xlsx_path,
            cache,
            parsed=parsed,
            job_id=job_id,
            source_lang="en",
        )
        assert imported == 1
        tiers: dict[str, str] = {}
        resolved, _ = resolve_cached_translations(
            parsed,
            cache,
            job_id=job_id,
            source_lang="en",
            out_winner_tiers=tiers,
        )
        assert resolved["u0"] == "REPAIRED_0"
        assert tiers["u0"] == "repair"
        assert resolved["u1"] == "DRAFT_MT_1"
        assert tiers["u1"] == "human"


def test_w5a_t1_unit_manual_isolated_from_t4_human_tm(tmp_path: Path) -> None:
    """Per-unit editor and collision-isolated XLSX overrides must not leak into T4 human_tm."""
    u1 = _make_unit("u1", "Hold on!")
    u2 = _make_unit("u2", "Hold on!")
    profile = ProjectProfile(
        project_root=tmp_path,
        app_root=tmp_path,
        data_dir=tmp_path / "data",
        engine="mv",
        game_title="T1Isolation",
        plugins=PluginFlags(),
        font=FontInfo(),
        database=DatabaseTerms(),
    )
    parsed = ParsedProject(profile=profile, units=(u1, u2), logic_scan=LogicScanReport())
    shash = hash_source_text(u1.source_text)

    with TranslationCache(tmp_path / "t1_iso.db") as cache:
        mt_key = build_cache_key(
            mode="ai",
            provider="openai_compat",
            model_id="m",
            prompt_ver="v1",
            glossary_hash="none",
            pronoun_matrix_hash="none",
            style_guide_hash="none",
            speaker_id=u1.speaker,
            context_bucket=u1.bucket,
            normalized_source=u1.source_text,
            source_lang="en",
        )
        cache.create_job("j-iso", tmp_path, "ai", "openai_compat", "m", {})
        cache.upsert_translations(
            [
                CacheEntry(
                    cache_key=mt_key,
                    source_hash=shash,
                    context_bucket=u1.bucket,
                    speaker_id=u1.speaker,
                    mode="ai",
                    provider="openai_compat",
                    model_id="m",
                    source_text=u1.source_text,
                    translated_text="Tahan!",
                    origin="draft_mt",
                    source_lang="en",
                )
            ]
        )
        cache.mark_unit_progress(
            [
                UnitProgressRecord(
                    job_id="j-iso",
                    unit_id="u1",
                    file_name=u1.file_name,
                    cache_key=mt_key,
                    status="translated",
                ),
                UnitProgressRecord(
                    job_id="j-iso",
                    unit_id="u2",
                    file_name=u2.file_name,
                    cache_key=mt_key,
                    status="translated",
                ),
            ]
        )
        # Collision-isolated XLSX import writes only unit_manual_key for u1 & u2 with distinct text.
        xlsx_path = tmp_path / "collision.xlsx"
        export_review_xlsx(parsed, {"u1": "Tunggu dulu!", "u2": "Sebentar!"}, xlsx_path)
        import_review_xlsx(xlsx_path, cache, parsed=parsed, job_id="j-iso", source_lang="en")
        assert cache.lookup_human_tm(shash, u1.bucket, source_lang="en") is None
        assert cache.lookup_human_tm_batch([(shash, u1.bucket)], source_lang="en") == {}

        # Editor-origin per-unit override must also stay isolated from T4 human_tm.
        from lokarpg.core.precedence import build_unit_manual_xlsx_key

        ed_key = build_unit_manual_xlsx_key(
            "u3", u1.speaker, u1.bucket, u1.source_text, source_lang="en"
        )
        cache.upsert_translations(
            [
                CacheEntry(
                    cache_key=ed_key,
                    source_hash=shash,
                    context_bucket=u1.bucket,
                    speaker_id=u1.speaker,
                    mode="human",
                    provider="manual",
                    model_id="editor",
                    source_text=u1.source_text,
                    translated_text="Jangan gerak!",
                    origin="human_edit",
                    source_lang="en",
                )
            ],
            allow_overwrite_human=True,
        )
        assert cache.lookup_human_tm(shash, u1.bucket, source_lang="en") is None
        assert cache.lookup_human_tm_batch([(shash, u1.bucket)], source_lang="en") == {}


def test_w5a_mv_literal_brackets_accepted_across_import_inject_and_layout(
    tmp_path: Path,
) -> None:
    """MV projects treat [hero]/[pahlawan] as literal text across import, inject, and layout."""
    import json

    from lokarpg.core.builder import import_mtool_json
    from lokarpg.core.layout import LayoutWarning, TextWidthMeasurer, _check_lines_overflow
    from lokarpg.engines.rm_json.parser import inject_project

    data_dir = tmp_path / "www" / "data"
    data_dir.mkdir(parents=True)
    (data_dir / "Actors.json").write_text(
        json.dumps([None, {"id": 1, "name": "Enter [hero] name", "nickname": "", "note": ""}]),
        encoding="utf-8",
    )
    unit = TextUnit(
        unit_id="Actors:1:name",
        file_name="Actors.json",
        bucket="UI_MENU",
        speaker="",
        source_text="Enter [hero] name",
        location="Actors[1].name",
    )
    profile = ProjectProfile(
        project_root=tmp_path,
        app_root=tmp_path / "www",
        data_dir=data_dir,
        engine="mv",
        game_title="MVBrackets",
        plugins=PluginFlags(),
        font=FontInfo(),
        database=DatabaseTerms(),
    )
    parsed = ParsedProject(profile=profile, units=(unit,), logic_scan=LogicScanReport())

    xlsx_path = tmp_path / "mv_brackets.xlsx"
    export_review_xlsx(parsed, {unit.unit_id: "Masukkan nama [pahlawan]"}, xlsx_path)
    with TranslationCache(tmp_path / "mv_b.db") as cache:
        assert import_review_xlsx(xlsx_path, cache, parsed=parsed, source_lang="en") == 1

    mtool_path = tmp_path / "mtool.json"
    mtool_path.write_text(
        json.dumps({"Enter [hero] name": "Masukkan nama [pahlawan]"}),
        encoding="utf-8",
    )
    mapped = import_mtool_json(mtool_path, parsed, source_lang="en")
    assert mapped[unit.unit_id] == "Masukkan nama [pahlawan]"

    out_dir = tmp_path / "out_data"
    inject_project(
        parsed,
        {unit.unit_id: "Masukkan nama [pahlawan]"},
        output_data_dir=out_dir,
        translate_system=False,
    )
    patched_actors = json.loads((out_dir / "Actors.json").read_text(encoding="utf-8"))
    assert patched_actors[1]["name"] == "Masukkan nama [pahlawan]"

    measurer = TextWidthMeasurer(profile, force_fallback=True)
    warnings: list[LayoutWarning] = []
    # Literal [hero] is visible text on MV, so measuring it must exceed a tiny 20px width.
    _check_lines_overflow(
        ["[hero]"],
        max_width=20.0,
        measurer=measurer,
        unit_id="u_mv",
        file_name="Map001.json",
        location="Map001:ev1",
        warnings=warnings,
    )
    assert warnings and warnings[0].code == "line_overflow"
