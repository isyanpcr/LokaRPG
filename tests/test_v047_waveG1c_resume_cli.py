"""Wave G1c TDD tests: RES-1..5, CLI-2/5/6, and _http.py idle eviction flag."""

from __future__ import annotations

import json
import os
import socket
from pathlib import Path
from typing import Any, Self
from unittest.mock import patch

import httpx
import pytest
from pydantic import SecretStr

from lokarpg.cli import main as cli_main
from lokarpg.core.cache import TranslationCache, build_cache_key
from lokarpg.core.custom_rules import parse_custom_qa_rules_text
from lokarpg.core.models import (
    JobSnapshot,
    TranslationItem,
    UnitProgressRecord,
    UnitRepairRecord,
)
from lokarpg.engines.rm_json.inspector import inspect_project
from lokarpg.engines.rm_json.parser import extract_project
from lokarpg.translators._http import PinnedDNSTransport
from lokarpg.translators.ai_client import AIProviderConfig
from lokarpg.translators.ai_translator import AITranslator
from lokarpg.translators.free_google import (
    FreeGoogleTranslator,
    fold_unlocked_actors_into_rules_hash,
)
from lokarpg.web.job_manager import JobConflictError, JobManager, _ManagedJob, _WorkspaceEntry

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_ROOT = REPO_ROOT / "tests" / "fixtures" / "sample_mv_game"


def _make_mv_project(dst_root: Path) -> Path:
    src_data = FIXTURE_ROOT / "www" / "data"
    dst_www = dst_root / "www"
    (dst_www / "data").mkdir(parents=True, exist_ok=True)
    (dst_www / "js" / "plugins").mkdir(parents=True, exist_ok=True)
    (dst_www / "fonts").mkdir(parents=True, exist_ok=True)
    for src_file in src_data.glob("*.json"):
        (dst_www / "data" / src_file.name).write_bytes(src_file.read_bytes())
    for rel in (Path("js") / "plugins.js", Path("fonts") / "gamefont.css"):
        src_p = FIXTURE_ROOT / "www" / rel
        if src_p.is_file():
            (dst_www / rel).write_bytes(src_p.read_bytes())
    return dst_root


@pytest.mark.anyio
async def test_http_idle_eviction_sets_closed_flag() -> None:
    entries_seen: list[Any] = []

    class _Inner(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"ok": True}, request=request)

        async def aclose(self) -> None:
            return None

    async def _resolver(host: str, port: int) -> list[tuple[Any, ...]]:
        ip = "93.184.216.34" if host == "a.example.test" else "93.184.216.35"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]

    tr = PinnedDNSTransport(
        max_pool_entries=1,
        transport_factory=_Inner,
        resolver=_resolver,
    )
    async with httpx.AsyncClient(transport=tr, follow_redirects=False) as client:
        await client.get("https://a.example.test/1")
        entries_seen.append(next(iter(tr._pool.values())))
        await client.get("https://b.example.test/2")

    assert entries_seen[0].pending_close is True
    assert entries_seen[0].closed is True


def test_res1_build_cache_key_dimensions_no_truncation_and_no_billing_tier() -> None:
    base_args = ("ai_cerdas", "deepseek", "deepseek-chat", "v1", "g", "p", "s", "Hero", "DIALOGUE")
    base_key = build_cache_key(*base_args, "Hello")
    # Default new kwargs produce byte-for-byte identical key.
    assert base_key == build_cache_key(
        *base_args,
        "Hello",
        temperature=0.2,
        extra_params={},
        enable_mz_slug_macros=True,
        qa_forbidden_words=(),
        base_url=None,
    )
    assert len(base_key) == 64

    # Distinct values on each new dimension must change key.
    assert build_cache_key(*base_args, "Hello", temperature=0.7) != base_key
    assert build_cache_key(*base_args, "Hello", extra_params={"top_p": 0.9}) != base_key
    assert build_cache_key(*base_args, "Hello", extra_params={"a": 1, "b": 2}) == build_cache_key(
        *base_args, "Hello", extra_params={"b": 2, "a": 1}
    )
    assert build_cache_key(*base_args, "Hello", enable_mz_slug_macros=False) != base_key
    assert build_cache_key(*base_args, "Hello", qa_forbidden_words=("kamu",)) != base_key
    assert build_cache_key(*base_args, "Hello", qa_forbidden_words=("lu", "kamu")) == (
        build_cache_key(*base_args, "Hello", qa_forbidden_words=["kamu", "lu"])
    )
    assert build_cache_key(*base_args, "Hello", base_url="https://proxy.example.com/v1") != base_key

    # billing_tier must NOT be a dimension of build_cache_key.
    with pytest.raises(TypeError):
        build_cache_key(*base_args, "Hello", billing_tier="paid")  # type: ignore[call-arg]

    # Full 64-hex hash (no [:16] truncation) in fold_unlocked_actors_into_rules_hash & Free/AI tags.
    folded = fold_unlocked_actors_into_rules_hash("base", ["勇者"])
    assert len(folded) == 64

    item = TranslationItem(
        unit_id="u1", file_name="Map001.json", bucket="DIALOGUE", source_text="Hello."
    )
    rules_a = parse_custom_qa_rules_text('qa_forbidden_words:\n  - "dilarangA"\n', label="a.yaml")
    rules_b = parse_custom_qa_rules_text('qa_forbidden_words:\n  - "dilarangB"\n', label="b.yaml")
    cfg_free = AIProviderConfig(
        provider="deepseek",
        model_id="deepseek-chat",
        api_key=SecretStr("sk-res1"),
        billing_tier="free",
    )
    cfg_paid = AIProviderConfig(
        provider="deepseek",
        model_id="deepseek-chat",
        api_key=SecretStr("sk-res1"),
        billing_tier="paid",
    )
    tr_free = AITranslator(cfg_free, custom_qa_rules=rules_a, qa_retry_enabled=False)
    tr_paid = AITranslator(cfg_paid, custom_qa_rules=rules_a, qa_retry_enabled=False)
    tr_other_qa = AITranslator(cfg_free, custom_qa_rules=rules_b, qa_retry_enabled=False)
    assert tr_free._build_key(item) == tr_paid._build_key(item)
    assert tr_free._build_key(item) != tr_other_qa._build_key(item)

    fg_default = FreeGoogleTranslator(enable_mz_slug_macros=True)
    fg_no_mz = FreeGoogleTranslator(enable_mz_slug_macros=False)
    assert len(fg_default.prompt_ver.split(":", 1)[1]) == 64
    assert fg_default._build_key(item, "free_html") != fg_no_mz._build_key(item, "free_html")


def test_res3_workspace_job_lock_blocks_live_takes_stale_and_cleans_up(tmp_path: Path) -> None:
    from lokarpg.core.cache import JobLockConflictError, WorkspaceJobLock

    game_dir = _make_mv_project(tmp_path / "lock_game")
    work_dir = game_dir / ".lokarpg"
    work_dir.mkdir(parents=True)
    lock_path = work_dir / ".job.lock"

    # Acquire & clean release inside context manager.
    with WorkspaceJobLock(game_dir, source="cli"):
        assert lock_path.is_file()
        meta = json.loads(lock_path.read_text(encoding="utf-8"))
        assert meta["pid"] == os.getpid()
        assert meta["source"] == "cli"
        # Second acquisition with live PID must fail.
        with pytest.raises(JobLockConflictError), WorkspaceJobLock(game_dir, source="web"):
            pass
    assert not lock_path.exists()

    # Stale lock (non-existent PID) is taken over cleanly.
    lock_path.write_text(
        json.dumps({"pid": 99999999, "started_at": "2020-01-01T00:00:00Z", "source": "cli"}),
        encoding="utf-8",
    )
    with (
        patch("lokarpg.core.cache.is_pid_alive", return_value=False),
        WorkspaceJobLock(game_dir, source="web"),
    ):
        meta2 = json.loads(lock_path.read_text(encoding="utf-8"))
        assert meta2["pid"] == os.getpid()
        assert meta2["source"] == "web"
    assert not lock_path.exists()


def test_res2_recover_stale_running_jobs_respects_live_lock(tmp_path: Path) -> None:
    game_dir = _make_mv_project(tmp_path / "rec_game")
    work_dir = game_dir / ".lokarpg"
    work_dir.mkdir(parents=True)
    db_path = work_dir / "cache.db"
    lock_path = work_dir / ".job.lock"

    with TranslationCache(db_path) as cache:
        cache.create_job(
            "j-run", game_dir, "free_html", "google_free", "clients5+gtx", total_units=1
        )
        # Live foreign PID holds lock -> MUST NOT flip running to paused.
        lock_path.write_text(
            json.dumps({"pid": 424242, "started_at": "2026-01-01T00:00:00Z", "source": "cli"}),
            encoding="utf-8",
        )
        with patch("lokarpg.core.cache.is_pid_alive", return_value=True):
            assert cache.recover_stale_running_jobs(work_dir=work_dir) == 0
            rec = cache.get_job("j-run")
            assert rec is not None and rec.status == "running"

        # Stale PID -> recovers running -> paused.
        with patch("lokarpg.core.cache.is_pid_alive", return_value=False):
            assert cache.recover_stale_running_jobs(work_dir=work_dir) == 1
            rec2 = cache.get_job("j-run")
            assert rec2 is not None and rec2.status == "paused"


@pytest.mark.anyio
async def test_res2_job_manager_shutdown_persists_paused_status(tmp_path: Path) -> None:
    game_dir = _make_mv_project(tmp_path / "shut_game")
    work_dir = game_dir / ".lokarpg"
    work_dir.mkdir(parents=True)
    db_path = work_dir / "cache.db"
    with TranslationCache(db_path) as cache:
        cache.create_job(
            "j-shut", game_dir, "free_html", "google_free", "clients5+gtx", total_units=2
        )

    profile = inspect_project(game_dir)
    parsed = extract_project(profile)
    ws = _WorkspaceEntry(
        scan_id="s-shut",
        project_root=game_dir,
        profile=profile,
        parsed=parsed,
        items=(),
        work_dir=work_dir,
        db_path=db_path,
        style_profile_path=work_dir / "style_profile.yaml",
    )
    job = _ManagedJob(
        workspace=ws,
        snapshot=JobSnapshot(
            job_id="j-shut",
            scan_id="s-shut",
            mode="free",
            provider="google_free",
            model_id="clients5+gtx",
            status="running",
            total_units=2,
        ),
        mode="free",
        provider="gemini",
        model_id="clients5+gtx",
        register=None,
        base_url=None,
        style_profile=None,
        artifact_dir=work_dir / "exports",
    )
    jm = JobManager()
    jm._jobs["j-shut"] = job
    await jm.shutdown()

    with TranslationCache(db_path) as cache2:
        rec = cache2.get_job("j-shut")
        assert rec is not None and rec.status == "paused"


def test_res4_cancel_beats_resume_under_lifecycle_lock(tmp_path: Path) -> None:
    game_dir = _make_mv_project(tmp_path / "race_game")
    work_dir = game_dir / ".lokarpg"
    work_dir.mkdir(parents=True)
    profile = inspect_project(game_dir)
    parsed = extract_project(profile)
    ws = _WorkspaceEntry(
        scan_id="s-race",
        project_root=game_dir,
        profile=profile,
        parsed=parsed,
        items=(),
        work_dir=work_dir,
        db_path=work_dir / "cache.db",
        style_profile_path=work_dir / "style_profile.yaml",
    )
    job = _ManagedJob(
        workspace=ws,
        snapshot=JobSnapshot(
            job_id="j-race",
            scan_id="s-race",
            mode="free",
            provider="google_free",
            model_id="clients5+gtx",
            status="paused",
            total_units=1,
        ),
        mode="free",
        provider="gemini",
        model_id="clients5+gtx",
        register=None,
        base_url=None,
        style_profile=None,
        artifact_dir=work_dir / "exports",
    )
    jm = JobManager()
    jm._jobs["j-race"] = job
    jm.cancel_job("j-race")
    with pytest.raises(JobConflictError):
        jm.resume_job("j-race")


def test_res5_replace_job_units_atomic_preserves_repairs_and_rolls_back(tmp_path: Path) -> None:
    game_dir = _make_mv_project(tmp_path / "rep_game")
    db_path = tmp_path / "rep.db"
    with TranslationCache(db_path) as cache:
        cache.create_job(
            "j-flip",
            game_dir,
            "free_html",
            "google_free",
            "clients5+gtx",
            config={"source_lang": "en"},
            total_units=1,
        )
        cache.register_job_units(
            "j-flip",
            [
                UnitProgressRecord(
                    job_id="j-flip",
                    unit_id="en-1",
                    file_name="Map001.json",
                    cache_key="k-en-1",
                    status="translated",
                )
            ],
        )
        cache.upsert_unit_repairs(
            [
                UnitRepairRecord(
                    job_id="j-flip",
                    unit_id="en-1",
                    source_lang="en",
                    source_hash="h1",
                    status="accepted",
                    origin_tier="mt",
                    original_text="Hi",
                    repaired_text="Halo",
                )
            ]
        )
        # Failing unit with mismatched job_id must rollback cleanly without losing existing rows.
        with pytest.raises(ValueError):
            cache.replace_job_units(
                "j-flip",
                [
                    UnitProgressRecord(
                        job_id="wrong-job",
                        unit_id="ja-1",
                        file_name="Map001.json",
                        cache_key="k-ja-1",
                        status="pending",
                    )
                ],
                config={"source_lang": "ja"},
            )
        assert [r.unit_id for r in cache.list_job_progress("j-flip")] == ["en-1"]
        assert len(cache.list_unit_repairs("j-flip", source_lang="en")) == 1

        # Valid flip replaces units atomically, resets completed_units=0, and prunes stale repairs.
        cache.upsert_unit_repairs(
            [
                UnitRepairRecord(
                    job_id="j-flip",
                    unit_id="ja-1",
                    source_lang="ja",
                    source_hash="h-ja-1",
                    status="accepted",
                    origin_tier="mt",
                    original_text="こんにちは",
                    repaired_text="Halo",
                )
            ]
        )
        cache.replace_job_units(
            "j-flip",
            [
                UnitProgressRecord(
                    job_id="j-flip",
                    unit_id="ja-1",
                    file_name="Map001.json",
                    cache_key="k-ja-1",
                    status="pending",
                ),
                UnitProgressRecord(
                    job_id="j-flip",
                    unit_id="ja-2",
                    file_name="Map001.json",
                    cache_key="k-ja-2",
                    status="pending",
                ),
            ],
            config={"source_lang": "ja"},
        )
        job_after = cache.get_job("j-flip")
        assert job_after is not None
        assert job_after.total_units == 2
        assert job_after.completed_units == 0
        assert json.loads(job_after.config_json)["source_lang"] == "ja"
        assert [r.unit_id for r in cache.list_job_progress("j-flip")] == ["ja-1", "ja-2"]
        assert cache.list_unit_repairs("j-flip", source_lang="en") == []
        assert [r.unit_id for r in cache.list_unit_repairs("j-flip", source_lang="ja")] == ["ja-1"]


def test_cli2_resume_free_plain_chrome_and_persists_jp_entity_and_auto_repair(
    tmp_path: Path,
) -> None:
    game_dir = _make_mv_project(tmp_path / "cli2_game")
    db_path = tmp_path / "cli2.db"
    from lokarpg.translators.ai_translator import translation_items_from_parsed

    sample_items = translation_items_from_parsed(extract_project(inspect_project(game_dir)))
    assert sample_items
    first_item = sample_items[0]

    with TranslationCache(db_path) as cache:
        cache.create_job(
            "j-chrome",
            game_dir,
            mode="free_plain",
            provider="chrome_builtin",
            model_id="chrome-translator-api",
            status="paused",
            config={
                "source_lang": "en",
                "register": "santai",
                "jp_entity_mode": "prereplace",
                "auto_repair": False,
            },
            total_units=1,
        )
        cache.register_job_units(
            "j-chrome",
            [
                UnitProgressRecord(
                    job_id="j-chrome",
                    unit_id=first_item.unit_id,
                    file_name=first_item.file_name,
                    cache_key="pending:1",
                    status="pending",
                )
            ],
        )

    seen_free_kwargs: list[dict[str, Any]] = []

    class _FakeFree:
        provider_name = "google_free"
        model_id = "clients5+gtx"

        def __init__(self, **kwargs: Any) -> None:
            seen_free_kwargs.append(kwargs)

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *_a: object) -> None:
            return None

        def _build_key(self, _item: Any, _mode: str) -> str:
            return "k"

        async def translate_batch(self, items: Any, **_kw: Any) -> Any:
            from lokarpg.core.models import BatchTranslationResult, TranslatedItemResult

            return BatchTranslationResult(
                results=tuple(
                    TranslatedItemResult(
                        unit_id=it.unit_id,
                        source_text=it.source_text,
                        translated_text=f"ID: {it.source_text}",
                        origin="draft_mt",
                    )
                    for it in items
                ),
                stats={},
            )

    with patch("lokarpg.translators.free_google.FreeGoogleTranslator", _FakeFree):
        rc = cli_main(
            [
                "translate",
                str(game_dir),
                "--resume",
                "j-chrome",
                "--db",
                str(db_path),
                "--no-progress",
                "--quiet",
            ]
        )
    assert rc == 0
    assert seen_free_kwargs
    assert seen_free_kwargs[0]["jp_entity_mode"] == "prereplace"
    with TranslationCache(db_path) as cache:
        job = cache.get_job("j-chrome")
        assert job is not None
        cfg = json.loads(job.config_json)
        assert cfg["jp_entity_mode"] == "prereplace"
        assert cfg["auto_repair"] is False


def test_cli5_and_cli6_run_bat_port_warning_and_glossary_replace_retry(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # run.bat pure ASCII + excludes Ctrl+C codes 130, -1073741510, 3221225786.
    raw = (REPO_ROOT / "run.bat").read_bytes()
    assert all(b <= 0x7F for b in raw)
    txt = raw.decode("ascii")
    for code in ("130", "-1073741510", "3221225786"):
        assert code in txt

    # CLI-5 warning when chosen_port != req_port.
    with (
        patch("lokarpg.web.security.find_available_port", return_value=54321),
        patch("uvicorn.run", return_value=None),
    ):
        rc = cli_main(["web", "--port", "18470", "--no-browser", "--no-progress"])
    assert rc == 0
    captured = capsys.readouterr()
    assert "18470" in captured.err and "54321" in captured.err

    # CLI-6 --export-glossary-template uses _replace_with_retry.
    game_dir = _make_mv_project(tmp_path / "cli6_game")
    tpl_out = tmp_path / "glossary_tpl.yaml"
    calls: list[tuple[Path, Path]] = []
    orig_replace = os.replace

    def _spy_replace(src: Path, dst: Path) -> None:
        calls.append((Path(src), Path(dst)))
        orig_replace(src, dst)

    with patch("lokarpg.core.builder._replace_with_retry", side_effect=_spy_replace):
        rc2 = cli_main(
            [
                "export",
                str(game_dir),
                "--export-glossary-template",
                str(tpl_out),
                "--no-progress",
                "--quiet",
            ]
        )
    assert rc2 == 0
    assert tpl_out.is_file()
    assert any(dst == tpl_out for _src, dst in calls)
