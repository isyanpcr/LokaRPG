"""Pre-release v0.4.7 hardening tests for audit findings #1-#15 and selected minors."""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import threading
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from conftest import require_node

from lokarpg.core.builder import export_review_xlsx, import_review_xlsx
from lokarpg.core.cache import (
    CacheEntry,
    JobLockConflictError,
    TranslationCache,
    UnitProgressRecord,
    UnitRepairRecord,
    WorkspaceJobLock,
    hash_source_text,
    is_pid_alive,
)
from lokarpg.core.layout import TextWidthMeasurer
from lokarpg.core.models import (
    DatabaseTerms,
    FontInfo,
    JobSnapshot,
    LogicScanReport,
    ParsedProject,
    PluginFlags,
    ProjectProfile,
    TextUnit,
    TranslationItem,
)
from lokarpg.core.precedence import build_unit_manual_keys
from lokarpg.core.shield import shield_text, strip_ruby_tags, tokenize_mv_escapes
from lokarpg.l10n.en_id.postedit import PostEditor
from lokarpg.translators._http import PinnedDNSTransport, read_capped_response
from lokarpg.translators.ai_client import (
    AIChatResult,
    AIClient,
    AIProviderConfig,
    _validate_provider_base_url,
)
from lokarpg.translators.ai_translator import AITranslator
from lokarpg.translators.auto_repair import run_auto_repair_pass
from lokarpg.translators.base import (
    PauseableBackendError,
    TranslationBackendError,
)
from lokarpg.translators.chrome_bridge import ChromeBridgeTranslator
from lokarpg.web.job_manager import (
    JobManager,
    _classify_pause_reason,
    _is_failover_eligible,
    _JobTelemetry,
)
from lokarpg.web.security import CredentialStore
from lokarpg.web.server import _is_default_openai_compat_base_url, create_app

ROOT = Path(__file__).resolve().parents[1]
APP_JS = ROOT / "src" / "lokarpg" / "web" / "static" / "app.js"
EDITOR_JS = ROOT / "src" / "lokarpg" / "web" / "static" / "editor.js"
GITIGNORE = ROOT / ".gitignore"


def _run_node(script: str) -> dict[str, Any]:
    node_bin = require_node()
    proc = subprocess.run(
        [node_bin, "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"Node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    lines = [ln for ln in proc.stdout.strip().splitlines() if ln.strip()]
    assert lines, f"Expected JSON line on stdout; stderr={proc.stderr}"
    return json.loads(lines[-1])


def _make_mv_project(root: Path) -> Path:
    data_dir = root / "www" / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "System.json").write_text(
        json.dumps({"gameTitle": "HardeningGame", "currencyUnit": "G"}),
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
                                    {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                                    {"code": 401, "indent": 0, "parameters": ["Hello traveler!"]},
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
    return root


def _make_parsed_project(
    root: Path,
    units: list[TextUnit],
    *,
    engine: str = "mv",
    custom_text_macros: tuple[str, ...] = (),
) -> ParsedProject:
    app_root = root / "www" if engine == "mv" else root
    data_dir = app_root / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    profile = ProjectProfile(
        project_root=root,
        app_root=app_root,
        data_dir=data_dir,
        engine=engine,  # type: ignore[arg-type]
        game_title="TestGame",
        plugins=PluginFlags(custom_text_macros=custom_text_macros),
        font=FontInfo(),
        database=DatabaseTerms(),
    )
    return ParsedProject(profile=profile, logic_scan=LogicScanReport(), units=tuple(units))


def test_h01_recover_stale_running_jobs_ignore_current_pid(tmp_path: Path) -> None:
    game_dir = _make_mv_project(tmp_path / "rec_game")
    work_dir = game_dir / ".lokarpg"
    work_dir.mkdir(parents=True, exist_ok=True)
    db_path = work_dir / "cache.db"

    with TranslationCache(db_path) as cache:
        cache.create_job("stale-1", game_dir, "free_html", "google_free", "gtx", total_units=1)
        cache.update_job_status("stale-1", "running")

        with WorkspaceJobLock(game_dir, source="web", work_dir=work_dir):
            # Default behavior still protects live lock holders.
            assert cache.recover_stale_running_jobs(work_dir=work_dir) == 0
            # Caller that holds the current process lock can recover stale rows.
            recovered = cache.recover_stale_running_jobs(
                work_dir=work_dir,
                project_root=game_dir,
                ignore_current_pid=True,
            )
            assert recovered == 1
            job = cache.get_job("stale-1")
            assert job is not None and job.status == "paused"

        # Another alive PID in .job.lock must still block recovery even with ignore_current_pid.
        cache.update_job_status("stale-1", "running")
        other_pid = os.getpid() + 77777
        (work_dir / ".job.lock").write_text(
            json.dumps({"pid": other_pid, "source": "cli"}),
            encoding="utf-8",
        )
        with patch("lokarpg.core.cache.is_pid_alive", side_effect=lambda p: p == other_pid):
            assert (
                cache.recover_stale_running_jobs(
                    work_dir=work_dir,
                    project_root=game_dir,
                    ignore_current_pid=True,
                )
                == 0
            )


def test_h01_web_job_manager_prepare_sync_recovers_stale_running_job(tmp_path: Path) -> None:
    src = (ROOT / "src" / "lokarpg" / "web" / "job_manager.py").read_text(encoding="utf-8")
    idx = src.find("opened_cache.recover_stale_running_jobs(")
    assert idx != -1
    snippet = src[idx : idx + 220]
    assert "ignore_current_pid=True" in snippet


def test_h02_cli_hybrid_forwards_cancel_event_and_checks_free_chunks() -> None:
    cli_src = (ROOT / "src" / "lokarpg" / "cli.py").read_text(encoding="utf-8")
    free_lane_idx = cli_src.find("async def _run_free_lane(")
    assert free_lane_idx != -1
    hybrid_idx = cli_src.rfind("AITranslator(", 0, free_lane_idx)
    assert hybrid_idx != -1
    ai_end = cli_src.find(") as ai_tr,", hybrid_idx)
    assert ai_end != -1
    ai_block = cli_src[hybrid_idx:ai_end]
    assert "cancel_event=cancel_event" in ai_block

    free_lane_block = cli_src[free_lane_idx : free_lane_idx + 600]
    assert "cancel_event.is_set()" in free_lane_block


def test_h03_replace_job_units_prunes_stale_repairs_and_keeps_valid_ones(tmp_path: Path) -> None:
    game_dir = _make_mv_project(tmp_path / "prune_game")
    db_path = tmp_path / "prune.db"
    with TranslationCache(db_path) as cache:
        cache.create_job(
            "j-prune",
            game_dir,
            "free_html",
            "google_free",
            "gtx",
            config={"source_lang": "en"},
            total_units=2,
        )
        cache.register_job_units(
            "j-prune",
            [
                UnitProgressRecord(
                    job_id="j-prune",
                    unit_id="u1",
                    file_name="Map001.json",
                    cache_key="k1",
                    status="translated",
                ),
                UnitProgressRecord(
                    job_id="j-prune",
                    unit_id="u2",
                    file_name="Map001.json",
                    cache_key="k2",
                    status="translated",
                ),
            ],
        )
        cache.upsert_unit_repairs(
            [
                UnitRepairRecord(
                    job_id="j-prune",
                    unit_id="u1",
                    source_lang="en",
                    source_hash="h-en",
                    status="accepted",
                    origin_tier="mt",
                    original_text="Hi",
                    repaired_text="Halo",
                ),
                UnitRepairRecord(
                    job_id="j-prune",
                    unit_id="u2",
                    source_lang="ja",
                    source_hash="h-ja-keep",
                    status="accepted",
                    origin_tier="mt",
                    original_text="こんにちは",
                    repaired_text="Halo",
                ),
                UnitRepairRecord(
                    job_id="j-prune",
                    unit_id="u3",
                    source_lang="ja",
                    source_hash="h-ja-drop",
                    status="accepted",
                    origin_tier="mt",
                    original_text="さようなら",
                    repaired_text="Sampai jumpa",
                ),
            ]
        )

        cache.replace_job_units(
            "j-prune",
            [
                UnitProgressRecord(
                    job_id="j-prune",
                    unit_id="u2",
                    file_name="Map001.json",
                    cache_key="k2-new",
                    status="pending",
                )
            ],
            config={"source_lang": "ja"},
        )

        assert cache.list_unit_repairs("j-prune", source_lang="en") == []
        ja_repairs = cache.list_unit_repairs("j-prune", source_lang="ja")
        assert [(r.unit_id, r.source_hash) for r in ja_repairs] == [("u2", "h-ja-keep")]


@pytest.mark.anyio
async def test_h04_acquire_pooled_entry_cancelled_during_evict_releases_refcount() -> None:
    close_started = asyncio.Event()
    release_close = asyncio.Event()
    closed_ids: list[int] = []
    created: list[Any] = []

    class _FakeInnerTransport(httpx.AsyncBaseTransport):
        def __init__(self, idx: int) -> None:
            self.idx = idx
            self.closed = False

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(200)

        async def aclose(self) -> None:
            if self.idx == 0:
                close_started.set()
                await release_close.wait()
            self.closed = True
            closed_ids.append(self.idx)

    def _factory() -> httpx.AsyncBaseTransport:
        tr = _FakeInnerTransport(len(created))
        created.append(tr)
        return tr

    transport = PinnedDNSTransport(max_pool_entries=1)
    transport._create_inner_transport = _factory  # type: ignore[method-assign]

    entry0 = await transport._acquire_pooled_entry(("https", "a.example", 443, "1.1.1.1"))
    await transport._release_pooled_entry(entry0)
    assert entry0.refcount == 0

    task = asyncio.create_task(
        transport._acquire_pooled_entry(("https", "b.example", 443, "2.2.2.2"))
    )
    await asyncio.wait_for(close_started.wait(), timeout=2.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    new_entry = transport._pool.get(("https", "b.example", 443, "2.2.2.2"))
    assert new_entry is not None
    assert new_entry.refcount == 0

    await transport.aclose()
    assert created[1].closed is True


@pytest.mark.anyio
async def test_h04_read_capped_response_timeout_with_none_deadline_no_typeerror() -> None:
    class _TimeoutTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            raise TimeoutError("socket timed out")

    async with httpx.AsyncClient(transport=_TimeoutTransport(), timeout=None) as client:
        with pytest.raises(httpx.ReadTimeout):
            await read_capped_response(
                client,
                "GET",
                "https://example.test/api",
                max_bytes=1024,
            )


def test_h05_workspace_job_lock_waits_for_fresh_empty_lock(tmp_path: Path) -> None:
    game_dir = _make_mv_project(tmp_path / "lock_game")
    work_dir = game_dir / ".lokarpg"
    work_dir.mkdir(parents=True, exist_ok=True)
    lock_path = work_dir / ".job.lock"
    lock_path.write_bytes(b"")

    holder_pid = os.getpid()
    wrote_lock = threading.Event()

    def _write_on_wait(_seconds: float) -> None:
        if not wrote_lock.is_set():
            wrote_lock.set()
            lock_path.write_text(
                json.dumps(
                    {"pid": holder_pid, "source": "cli", "created_at": "2026-01-01T00:00:00Z"}
                ),
                encoding="utf-8",
            )

    with (
        patch("lokarpg.core.cache.time.sleep", side_effect=_write_on_wait),
        pytest.raises(JobLockConflictError, match=str(holder_pid)),
    ):
        WorkspaceJobLock(game_dir, source="web", work_dir=work_dir).acquire()
    assert wrote_lock.is_set()


def test_h05_is_pid_alive_uses_windll_use_last_error() -> None:
    fake_k32 = MagicMock()
    fake_k32.OpenProcess.return_value = 0
    windll_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def _fake_windll(*args: Any, **kwargs: Any) -> Any:
        windll_calls.append((args, kwargs))
        return fake_k32

    with (
        patch("lokarpg.core.cache.os", SimpleNamespace(name="nt", path=os.path)),
        patch("lokarpg.core.cache.ctypes.WinDLL", side_effect=_fake_windll, create=True),
        patch("lokarpg.core.cache.ctypes.get_last_error", return_value=5, create=True),
    ):
        assert is_pid_alive(1234) is True

    assert windll_calls == [(("kernel32",), {"use_last_error": True})]
    assert fake_k32.OpenProcess.restype is not None
    assert fake_k32.OpenProcess.argtypes is not None


def test_h06_gitignore_ignores_lokarpg_dir() -> None:
    lines = [ln.strip() for ln in GITIGNORE.read_text(encoding="utf-8").splitlines()]
    assert ".lokarpg/" in lines


def test_h07_fullwidth_mpp_ruby_tokenized_and_measured(tmp_path: Path) -> None:
    raw = "｛漢字｜かんじ｝"
    tokens = tokenize_mv_escapes(raw)
    assert len(tokens) == 1
    assert tokens[0].kind == "ESCAPE_YANFLY"
    assert tokens[0].raw == raw

    shielded_en = shield_text(f"Hello {raw} world", source_lang="en")
    assert raw in shielded_en.inline_map.values()
    shielded_ja = shield_text(f"こんにちは{raw}です", source_lang="ja")
    assert shielded_ja.masked_text == "こんにちは漢字です"

    parsed = _make_parsed_project(tmp_path, [])
    measurer = TextWidthMeasurer(parsed.profile)
    assert measurer.measure_line(raw) == pytest.approx(measurer.measure_line("{漢字|かんじ}"))


def test_h08_fullwidth_bracket_ruby_strip_and_layout_width(tmp_path: Path) -> None:
    assert strip_ruby_tags("＼ｒ［漢字,かんじ］") == "漢字"
    assert strip_ruby_tags("¥ｒ［漢字，かんじ］") == "漢字"
    assert strip_ruby_tags("＼ｒｂ［冒険者,ぼうけんしゃ］") == "冒険者"

    parsed = _make_parsed_project(tmp_path, [])
    measurer = TextWidthMeasurer(parsed.profile)
    expected_w = measurer.measure_line("漢字")
    assert expected_w > 0
    assert measurer.measure_line("＼ｒ［漢字,かんじ］") == pytest.approx(expected_w)
    assert measurer.measure_line("¥ｒ［漢字，かんじ］") == pytest.approx(expected_w)


def test_h09_import_review_xlsx_canonical_manual_keys_and_formula_error_skip(
    tmp_path: Path,
) -> None:
    u1 = TextUnit(
        unit_id="u-crlf-1",
        file_name="Map001.json",
        location="Map001:ev1:0",
        bucket="DIALOGUE",
        speaker="Hero",
        source_text="Line A\r\nLine B",
    )
    u2 = TextUnit(
        unit_id="u-crlf-2",
        file_name="Map001.json",
        location="Map001:ev1:1",
        bucket="DIALOGUE",
        speaker="Hero",
        source_text="Line A\r\nLine B",
    )
    parsed = _make_parsed_project(tmp_path / "xlsx_game", [u1, u2])
    xlsx_path = tmp_path / "review.xlsx"
    db_path = tmp_path / "cache.db"

    with TranslationCache(db_path) as cache:
        export_review_xlsx(parsed, {"u-crlf-1": "Baris A\nBaris B"}, xlsx_path)
        import openpyxl

        wb = openpyxl.load_workbook(xlsx_path)
        ws = wb["Review"]
        headers = {str(ws.cell(1, c).value): c for c in range(1, ws.max_column + 1)}
        # Give the two identical-source units distinct translations to force shared collision.
        ws.cell(2, headers["unit_id"]).value = "u-crlf-1"
        if "unit_ids" in headers:
            ws.cell(2, headers["unit_ids"]).value = "u-crlf-1"
        ws.cell(2, headers["translation_id"]).value = "Terjemahan Satu"
        ws.cell(3, headers["unit_id"]).value = "u-crlf-2"
        ws.cell(3, headers["bucket"]).value = "DIALOGUE"
        ws.cell(3, headers["speaker"]).value = "Hero"
        ws.cell(3, headers["source_en"]).value = "Line A\nLine B"
        ws.cell(3, headers["translation_id"]).value = "Terjemahan Dua"
        if "unit_ids" in headers:
            ws.cell(3, headers["unit_ids"]).value = "u-crlf-2"
        wb.save(xlsx_path)
        wb.close()

        imported = import_review_xlsx(xlsx_path, cache, parsed=parsed, source_lang="en")
        assert imported == 2

        k1_unit, _, _ = build_unit_manual_keys(u1, source_lang="en")
        k2_unit, _, _ = build_unit_manual_keys(u2, source_lang="en")
        e1 = cache.get_translation(k1_unit)
        e2 = cache.get_translation(k2_unit)
        assert e1 is not None and e1.translated_text == "Terjemahan Satu"
        assert e2 is not None and e2.translated_text == "Terjemahan Dua"

        # Formula error cell (#DIV/0!) must be skipped rather than imported as game text.
        err_xlsx = tmp_path / "formula_err.xlsx"
        wb_err = openpyxl.Workbook()
        ws_err = wb_err.active
        ws_err.title = "Review"
        ws_err.append(["unit_id", "bucket", "speaker", "source_en", "translation_id"])
        ws_err.append(["u-err", "DIALOGUE", "Hero", "Hello", "=1/0"])
        wb_err.save(err_xlsx)
        wb_err.close()

        # Patch worksheet XML to include Excel cached formula error value t="e" <v>#DIV/0!</v>.
        patched_xlsx = tmp_path / "formula_err_cached.xlsx"
        with zipfile.ZipFile(err_xlsx, "r") as zin, zipfile.ZipFile(patched_xlsx, "w") as zout:
            for item in zin.infolist():
                data = zin.read(item.filename)
                if item.filename == "xl/worksheets/sheet1.xml":
                    xml = data.decode("utf-8").replace(
                        '<c r="E2" t="str"><f>1/0</f></c>',
                        '<c r="E2" t="e"><f>1/0</f><v>#DIV/0!</v></c>',
                    )
                    if "<v>#DIV/0!</v>" not in xml:
                        xml = re.sub(
                            r'<c r="E2"[^>]*><f>1/0</f></c>',
                            '<c r="E2" t="e"><f>1/0</f><v>#DIV/0!</v></c>',
                            xml,
                        )
                    data = xml.encode("utf-8")
                zout.writestr(item, data)

        assert import_review_xlsx(patched_xlsx, cache, source_lang="en") == 0


def test_h09_import_review_xlsx_skips_non_formula_error_cell(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import openpyxl

    err_xlsx = tmp_path / "pasted_err.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Review"
    ws.append(["unit_id", "bucket", "speaker", "source_en", "translation_id"])
    ws.append(["u-pasted-err", "DIALOGUE", "Hero", "Hello", "#REF!"])
    ws["E2"].data_type = "e"
    wb.save(err_xlsx)
    wb.close()

    with (
        TranslationCache(tmp_path / "pasted_err.db") as cache,
        caplog.at_level("WARNING", logger="lokarpg.core.builder"),
    ):
        assert import_review_xlsx(err_xlsx, cache, source_lang="en") == 0
    assert any("u-pasted-err" in rec.message for rec in caplog.records)


@pytest.mark.anyio
async def test_h10_local_openai_compat_connect_error_fails_fast_without_bisect() -> None:
    calls = 0

    class _RefusedTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            raise httpx.ConnectError("Connection refused", request=request)

    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="local-model",
        base_url="http://127.0.0.1:8080/v1",
        api_key="lm-studio",
        batch_size=4,
    )
    client = AIClient(
        cfg,
        transport=_RefusedTransport(),
        max_retries=1,
        sleep_fn=AsyncMock(),
    )
    translator = AITranslator(
        cfg,
        client=client,
        max_batch_tokens=2000,
        raise_on_breaker_exhausted=False,
    )
    items = [
        TranslationItem(unit_id=f"u{i}", bucket="DIALOGUE", speaker="Hero", source_text=f"Line {i}")
        for i in range(4)
    ]
    try:
        with pytest.raises(TranslationBackendError) as exc_info:
            await translator.translate_batch(items)
        assert exc_info.value.fail_fast is True
        assert calls == 1
    finally:
        await translator.aclose()


@pytest.mark.anyio
async def test_h11_auto_repair_preserves_ja_mv_battle_log_leading_space(tmp_path: Path) -> None:
    unit = TextUnit(
        unit_id="ja-mv-battle-1",
        file_name="States.json",
        location="States:[4].message1",
        bucket="BATTLE_LOG",
        speaker="",
        source_text="は毒にかかった！",
    )
    parsed = _make_parsed_project(tmp_path / "ja_mv_rep", [unit], engine="mv")
    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-4o-mini",
        api_key="sk-test-key",
    )
    fake_client = AIClient(cfg)
    fake_client.complete = AsyncMock(  # type: ignore[method-assign]
        return_value=AIChatResult(
            text=" keracunan!",
            prompt_tokens=10,
            completion_tokens=10,
        )
    )
    try:
        with TranslationCache(tmp_path / "repair.db") as cache:
            cache.create_job(
                "j-rep", tmp_path / "ja_mv_rep", "ai_cerdas", "openai_compat", "gpt-4o-mini"
            )
            cache.upsert_translations(
                [
                    CacheEntry(
                        cache_key="k-ja-battle",
                        source_hash=hash_source_text(unit.source_text),
                        context_bucket="BATTLE_LOG",
                        speaker_id="",
                        mode="ai",
                        provider="openai_compat",
                        model_id="gpt-4o-mini",
                        source_text=unit.source_text,
                        translated_text="は毒にかかった！",
                        origin="ai_cerdas",
                        source_lang="ja",
                    )
                ]
            )
            cache.register_job_units(
                "j-rep",
                [
                    UnitProgressRecord(
                        job_id="j-rep",
                        unit_id=unit.unit_id,
                        file_name=unit.file_name,
                        cache_key="k-ja-battle",
                        status="translated",
                    )
                ],
            )
            summary = await run_auto_repair_pass(
                parsed,
                cache,
                ai_client=fake_client,
                job_id="j-rep",
                source_lang="ja",
                force_no_lingua=True,
            )
            assert summary.accepted == 1
            repairs = cache.list_unit_repairs("j-rep", source_lang="ja")
            assert len(repairs) == 1
            assert repairs[0].repaired_text == " keracunan!"
    finally:
        await fake_client.aclose()


def test_h12_postedit_lord_guard_preserves_oh_comma_and_oh_my_lord() -> None:
    editor = PostEditor(source_lang="en")
    assert editor.postedit("Oh, Lord!", bucket="DIALOGUE", source_text="Oh, Lord!") == "Oh, Lord!"
    assert (
        editor.postedit("Oh my Lord!", bucket="DIALOGUE", source_text="Oh my Lord!")
        == "Oh my Lord!"
    )
    assert (
        editor.postedit("Lord, forgive me.", bucket="DIALOGUE", source_text="Lord, forgive me.")
        == "Tuan, forgive me."
    )


@pytest.mark.anyio
async def test_h13_pause_job_chrome_bridge_resumes_cleanly_without_quota_rpd() -> None:
    bridge = ChromeBridgeTranslator(batch_timeout_seconds=5.0)
    item = TranslationItem(
        unit_id="u1",
        file_name="Map001.json",
        bucket="DIALOGUE",
        source_text="Hello world",
    )

    store = CredentialStore(keyring_backend=None, environ={})
    jm = JobManager(credential_store=store)
    pause_ev = asyncio.Event()
    pause_ev.set()
    fake_job = SimpleNamespace(
        snapshot=JobSnapshot(
            job_id="job-cb",
            scan_id="scan-1",
            mode="free",
            provider="chrome_builtin",
            model_id="chrome-translator-api",
            status="running",
            total_units=1,
        ),
        pause_event=pause_ev,
        chrome_bridge=bridge,
        subscribers=set(),
        events=[],
        telemetry=_JobTelemetry(),
        started_monotonic=0.0,
        last_running_elapsed=0.0,
    )
    jm._jobs["job-cb"] = fake_job  # type: ignore[assignment]

    batch_task = asyncio.create_task(bridge.translate_batch([item]))
    claimed = await bridge.claim_next_batch(timeout=2.0)
    assert claimed is not None

    jm.pause_job("job-cb")
    with pytest.raises(PauseableBackendError) as exc_info:
        await batch_task

    assert _classify_pause_reason(exc_info.value) == "user"
    assert _is_failover_eligible(exc_info.value) is False
    assert bridge._closed is False

    # After resume, the same bridge accepts a new batch without throwing closed error.
    batch_task2 = asyncio.create_task(bridge.translate_batch([item]))
    claimed2 = await bridge.claim_next_batch(timeout=2.0)
    assert claimed2 is not None
    await bridge.submit_batch_result(claimed2["batch_id"], translations=["Halo dunia"])
    res = await batch_task2
    assert res.results[0].translated_text == "Halo dunia"
    await bridge.aclose()


def test_h14_validate_provider_base_url_rejects_http_userinfo_non_loopback() -> None:
    with pytest.raises(ValueError, match="loopback|https"):
        _validate_provider_base_url(
            "http://user:pass@192.168.1.5:8000/v1",
            "openai_compat",
            has_auth=False,
        )
    assert (
        _validate_provider_base_url(
            "http://user:pass@127.0.0.1:8000/v1",
            "openai_compat",
            has_auth=False,
        )
        == "http://user:pass@127.0.0.1:8000/v1"
    )
    assert (
        _validate_provider_base_url(
            "https://user:pass@192.168.1.5:8000/v1",
            "openai_compat",
            has_auth=False,
        )
        == "https://user:pass@192.168.1.5:8000/v1"
    )


@pytest.mark.anyio
async def test_h15_reset_editor_unit_cold_cache_forwards_custom_tags_and_mz_slug(
    tmp_path: Path,
) -> None:
    game_dir = _make_mv_project(tmp_path / "cold_mv")
    unit = TextUnit(
        unit_id="u-custom",
        file_name="Map001.json",
        location="Map001:ev1:0",
        bucket="DIALOGUE",
        speaker="Hero",
        source_text="\\MYTAG[1] Hello",
    )
    parsed = _make_parsed_project(game_dir, [unit], engine="mv", custom_text_macros=("MYTAG",))
    work_dir = game_dir / ".lokarpg"
    work_dir.mkdir(parents=True, exist_ok=True)
    db_path = work_dir / "cache.db"

    with TranslationCache(db_path) as cache:
        cache.create_job("job-cold", game_dir, "free_html", "google_free", "gtx", total_units=1)
        cache.upsert_translations(
            [
                CacheEntry(
                    cache_key="k-u-custom",
                    source_hash=hash_source_text(unit.source_text),
                    context_bucket="DIALOGUE",
                    speaker_id="Hero",
                    mode="free",
                    provider="google_free",
                    model_id="gtx",
                    source_text=unit.source_text,
                    translated_text="\\MYTAG[1] Halo",
                    origin="draft_mt",
                    source_lang="en",
                )
            ]
        )
        cache.register_job_units(
            "job-cold",
            [
                UnitProgressRecord(
                    job_id="job-cold",
                    unit_id="u-custom",
                    file_name="Map001.json",
                    cache_key="k-u-custom",
                    status="translated",
                )
            ],
        )

    store = CredentialStore(keyring_backend=None, environ={})
    jm = JobManager(credential_store=store)
    ws = SimpleNamespace(
        project_root=game_dir,
        work_dir=work_dir,
        db_path=db_path,
        parsed=parsed,
        profile=parsed.profile,
        items=[],
        summary=None,
    )
    job = SimpleNamespace(
        snapshot=JobSnapshot(
            job_id="job-cold",
            scan_id="scan-1",
            mode="free",
            provider="google_free",
            model_id="gtx",
            status="completed",
            total_units=1,
        ),
        workspace=ws,
        resolved_source_lang="en",
        style_profile=None,
        editor_state_cache=None,
        editor_map_names_cache=None,
        editor_summary_cache=None,
        qa_context_cache=None,
        custom_qa_rules=None,
        editor_undo_stack=[],
        artifact_revision=0,
        artifact_lock=asyncio.Lock(),
        subscribers=set(),
        events=[],
        telemetry=_JobTelemetry(),
        started_monotonic=0.0,
        last_running_elapsed=0.0,
    )
    jm._jobs["job-cold"] = job  # type: ignore[assignment]

    captured: list[dict[str, Any]] = []
    real_check = __import__("lokarpg.core.qa", fromlist=["check_unit_qa"]).check_unit_qa

    def _spy_check(*args: Any, **kwargs: Any) -> Any:
        captured.append(dict(kwargs))
        return real_check(*args, **kwargs)

    with patch("lokarpg.web.job_manager.check_unit_qa", side_effect=_spy_check):
        await jm.reset_editor_unit("job-cold", "u-custom")

    assert captured, "Expected check_unit_qa to be invoked on cold-cache reset"
    assert captured[-1].get("custom_tags") == ("MYTAG",)
    assert captured[-1].get("enable_mz_slug_macros") is False


@pytest.mark.anyio
async def test_h16_resume_endpoint_validates_before_set_key_and_ignores_ollama(
    tmp_path: Path,
) -> None:
    game_dir = _make_mv_project(tmp_path / "resume_srv")
    store = CredentialStore(keyring_backend=None, environ={})
    store.set_key("gemini", "AIzaOriginalKey1234567890", persist="session")
    jm = JobManager(credential_store=store)
    app = create_app(job_manager=jm, credential_store=store, session_token="tok-h16")

    completed_job = SimpleNamespace(
        snapshot=JobSnapshot(
            job_id="job-done",
            scan_id="scan-1",
            mode="ai",
            provider="gemini",
            model_id="gemini-2.5-flash",
            status="completed",
            total_units=1,
        ),
        mode="ai",
        free_engine="google_free",
        provider="gemini",
        model_id="gemini-2.5-flash",
        base_url=None,
        billing_tier="free",
        register=None,
        temperature=0.2,
        extra_params={},
        source_lang="en",
        resolved_source_lang="en",
        pause_event=asyncio.Event(),
        cancel_flag=threading.Event(),
        cancel_event=asyncio.Event(),
        subscribers=set(),
        events=[],
        telemetry=_JobTelemetry(),
        started_monotonic=0.0,
        last_running_elapsed=0.0,
    )
    jm._jobs["job-done"] = completed_job  # type: ignore[assignment]

    paused_ev = asyncio.Event()
    paused_ws = SimpleNamespace(
        project_root=game_dir,
        parsed=_make_parsed_project(game_dir, []),
        profile=_make_parsed_project(game_dir, []).profile,
        items=[],
        summary=None,
    )
    paused_job = SimpleNamespace(
        snapshot=JobSnapshot(
            job_id="job-paused",
            scan_id="scan-1",
            mode="ai",
            provider="gemini",
            model_id="gemini-2.5-flash",
            status="paused",
            pause_reason="auth_error",
            total_units=1,
        ),
        workspace=paused_ws,
        mode="ai",
        free_engine="google_free",
        provider="gemini",
        model_id="gemini-2.5-flash",
        base_url=None,
        billing_tier="free",
        register=None,
        temperature=0.2,
        extra_params={},
        source_lang="en",
        resolved_source_lang="en",
        style_profile=None,
        profile_is_synthetic_custom=False,
        editor_state_cache=None,
        editor_map_names_cache=None,
        editor_summary_cache=None,
        source_lang_reset_pending=False,
        backend_dirty=False,
        pending_resume_config=None,
        _error_pause_pending=False,
        pause_event=paused_ev,
        cancel_flag=threading.Event(),
        cancel_event=asyncio.Event(),
        subscribers=set(),
        events=[],
        telemetry=_JobTelemetry(),
        started_monotonic=0.0,
        last_running_elapsed=0.0,
    )
    jm._jobs["job-paused"] = paused_job  # type: ignore[assignment]

    headers = {"X-Local-Token": "tok-h16"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1:18470",
    ) as client:
        # Rejected resume on completed job must NOT overwrite saved Gemini key.
        resp_done = await client.post(
            "/api/jobs/job-done/resume",
            headers=headers,
            json={"provider": "gemini", "api_key": "AIzaShouldNotOverwrite9999"},
        )
        assert resp_done.status_code == 409
        saved_gem = store.get_key("gemini")
        assert saved_gem is not None and saved_gem.get_secret_value() == "AIzaOriginalKey1234567890"

        # Switching paused job to Ollama with leftover api_key must skip set_key("ollama").
        resp_ollama = await client.post(
            "/api/jobs/job-paused/resume",
            headers=headers,
            json={
                "mode": "ai",
                "provider": "ollama",
                "model": "qwen2.5:7b",
                "base_url": "http://127.0.0.1:11434",
                "api_key": "sk-leftover-key",
            },
        )
        assert resp_ollama.status_code == 200
        assert resp_ollama.json()["provider"] == "ollama"


@pytest.mark.anyio
async def test_h17_is_default_openai_compat_base_url_malformed_port_no_500() -> None:
    assert _is_default_openai_compat_base_url("https://api.openai.com:abc/v1") is False
    assert _is_default_openai_compat_base_url("https://api.openai.com:99999/v1") is False

    store = CredentialStore(keyring_backend=None, environ={})
    jm = JobManager(credential_store=store)
    app = create_app(job_manager=jm, credential_store=store, session_token="tok-h17")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1:18470",
    ) as client:
        resp = await client.post(
            "/api/providers/models",
            headers={"X-Local-Token": "tok-h17"},
            json={
                "provider": "openai_compat",
                "base_url": "https://api.openai.com:abc/v1",
            },
        )
        assert resp.status_code != 500
        body = resp.json()
        assert resp.status_code == 400 or (body.get("ok") is False and "port" in str(body).lower())


@pytest.mark.node
def test_h16_h18_frontend_app_js_resume_ollama_and_status_connection() -> None:
    app_src = APP_JS.read_text(encoding="utf-8")
    # Zero direct writes to status-connection.textContent outside setConnectionStatus.
    direct_writes = re.findall(r'byId\("status-connection"\)\.textContent\s*=', app_src)
    assert direct_writes == []

    script = f"""
const fs = require("fs");
const vm = require("vm");
const src = fs.readFileSync({json.dumps(str(APP_JS))}, "utf8");

function makeClassList(initial = []) {{
  const set = new Set(initial);
  return {{
    add: (...xs) => xs.forEach((x) => set.add(x)),
    remove: (...xs) => xs.forEach((x) => set.delete(x)),
    toggle: (k, force) => {{
      if (force === undefined) {{
        if (set.has(k)) set.delete(k); else set.add(k);
      }} else if (force) set.add(k); else set.delete(k);
    }},
    contains: (k) => set.has(k),
    values: () => Array.from(set),
  }};
}}

const elements = new Map();
function makeEl(id) {{
  const listeners = {{}};
  const el = {{
    id,
    value: "",
    textContent: "",
    disabled: false,
    hidden: false,
    checked: false,
    files: [],
    dataset: {{}},
    style: {{}},
    children: [],
    options: [],
    classList: makeClassList(),
    addEventListener(ev, fn) {{ (listeners[ev] ||= []).push(fn); }},
    dispatch(ev) {{
      (listeners[ev] || []).forEach((fn) => fn({{ target: el, preventDefault() {{}} }}));
    }},
    querySelector: () => null,
    querySelectorAll: () => [],
    appendChild(ch) {{ this.children.push(ch); this.options.push(ch); return ch; }},
    replaceChildren(...nodes) {{
      this.children.length = 0;
      this.options.length = 0;
      nodes.forEach((n) => this.appendChild(n));
    }},
    setAttribute() {{}},
    removeAttribute() {{}},
    getBoundingClientRect: () => ({{ top: 0 }}),
    scrollIntoView() {{}},
    focus() {{}},
    closest: () => null,
    contains: () => false,
  }};
  elements.set(id, el);
  return el;
}}

const byId = (id) => elements.get(id) || makeEl(id);
const fetchCalls = [];
const listeners = [];
const document = {{
  body: makeEl("body"),
  getElementById: byId,
  querySelector: () => null,
  querySelectorAll: () => [],
  createElement: (tag) => makeEl(tag),
  addEventListener(ev, fn) {{ if (ev === "DOMContentLoaded") listeners.push(fn); }},
  visibilityState: "visible",
}};
const mockFetch = async (url, opts) => {{
  fetchCalls.push({{ url: String(url), opts }});
  if (String(url).includes("/resume")) {{
    const bodyObj = {{
      job_id: "job-1",
      status: "completed",
      mode: "ai",
      provider: "ollama",
      model_id: "qwen2.5:7b",
      total_units: 1,
      completed_units: 1,
    }};
    return {{
      ok: true,
      status: 200,
      headers: new Headers({{ "content-type": "application/json" }}),
      json: async () => bodyObj,
      text: async () => JSON.stringify(bodyObj),
    }};
  }}
  return {{
    ok: true,
    status: 200,
    headers: new Headers({{ "content-type": "application/json" }}),
    json: async () => ({{}}),
    text: async () => "{{}}",
  }};
}};
const windowObj = {{
  __LOCAL_TOKEN__: "tok-node",
  document,
  fetch: mockFetch,
  addEventListener() {{}},
  setTimeout,
  clearTimeout,
  setInterval: () => 1,
  clearInterval() {{}},
  location: {{ origin: "http://127.0.0.1:18470", pathname: "/" }},
  sessionStorage: {{ getItem: () => null, setItem() {{}}, removeItem() {{}} }},
  localStorage: {{ getItem: () => null, setItem() {{}}, removeItem() {{}} }},
}};
const sandbox = {{
  window: windowObj,
  document,
  navigator: {{}},
  console,
  URL,
  URLSearchParams,
  AbortController,
  TextDecoder,
  Headers,
  fetch: mockFetch,
  setTimeout,
  clearTimeout,
  setInterval: () => 1,
  clearInterval() {{}},
  encodeURIComponent,
  decodeURIComponent,
  Promise,
  JSON,
  Object,
  Array,
  String,
  Number,
  Boolean,
  Date,
  Math,
  RegExp,
  Set,
  Map,
  Error,
}};
const hookAnchor = 'const resumeSwitchBtn = byId("btn-resume-switch");';
const hookInject =
  'window.__TEST_HOOKS__ = {{ state, executeResume, setConnectionStatus }};\\n    ' +
  hookAnchor;
const instrumented = src.replace(hookAnchor, hookInject);
vm.runInNewContext(instrumented, sandbox);
listeners.forEach((fn) => fn());

(async () => {{
  const hooks = sandbox.window.__TEST_HOOKS__;
  hooks.state.isHydrating = false;
  hooks.state.jobId = "job-1";
  hooks.state.jobStatus = "paused";
  hooks.state.lastJobSnap = {{ job_id: "job-1", status: "paused", mode: "ai", provider: "gemini" }};
  const resumeKeyEl = byId("resume-api-key");
  resumeKeyEl.value = "sk-stale-secret";
  const resumeProvSel = byId("resume-provider");
  resumeProvSel.value = "ollama";
  resumeProvSel.dispatch("change");
  const keyAfterSwitch = resumeKeyEl.value;
  // Also simulate user somehow having a key left when executeResume targets ollama.
  resumeKeyEl.value = "sk-leftover";
  await hooks.executeResume({{ mode: "ai", provider: "ollama", model: "qwen2.5:7b" }});
  const resumeCall = fetchCalls.find((c) => c.url.includes("/resume"));
  const rawBody = resumeCall && resumeCall.opts && resumeCall.opts.body;
  const sentBody = rawBody ? JSON.parse(rawBody) : null;
  hooks.setConnectionStatus("Terputus", "disconnected");
  const disconnectedHasClass = byId("status-connection").classList.contains("is-disconnected");
  hooks.setConnectionStatus("Selesai", "ok");
  const okClearedClass = !byId("status-connection").classList.contains("is-disconnected");
  console.log(JSON.stringify({{
    keyAfterSwitch,
    sentBody,
    disconnectedHasClass,
    okClearedClass,
  }}));
}})();
"""
    res = _run_node(script)
    assert res["keyAfterSwitch"] == ""
    assert res["sentBody"] is not None, f"Unexpected probe result: {res}"
    assert "api_key" not in res["sentBody"]
    assert res["disconnectedHasClass"] is True
    assert res["okClearedClass"] is True


@pytest.mark.node
def test_h18_editor_text_search_blocked_while_is_saving() -> None:
    script = f"""
const fs = require("fs");
const src = fs.readFileSync({json.dumps(str(EDITOR_JS))}, "utf8");

let scheduledCallback = null;
const elements = new Map();
function makeEl(id) {{
  const listeners = {{}};
  const el = {{
    id,
    value: "",
    textContent: "",
    disabled: false,
    dataset: {{}},
    style: {{}},
    classList: {{ add() {{}}, remove() {{}}, toggle() {{}}, contains: () => false }},
    addEventListener(ev, fn) {{ (listeners[ev] ||= []).push(fn); }},
    dispatch(ev) {{
      (listeners[ev] || []).forEach((fn) => fn({{ target: el, preventDefault() {{}} }}));
    }},
    querySelector: () => null,
    querySelectorAll: () => [],
    focus() {{}},
  }};
  elements.set(id, el);
  return el;
}}
const byId = (id) => elements.get(id) || makeEl(id);
let loadUnitsCalls = 0;

const instrumented = src
  .replace(
    "async function loadUnits(",
    "function loadUnits() {{ window.__ED_LOADS__ += 1; }}\\n  async function loadUnits_orig("
  )
  .replace(
    "window.LokaEditor = {{",
    "window.__ED__ = {{ editorState, count: () => window.__ED_LOADS__ }};\\n" +
      "  window.LokaEditor = {{"
  );

const domReady = [];
const docMock = {{
  getElementById: byId,
  querySelector: () => null,
  querySelectorAll: () => [],
  addEventListener(ev, fn) {{ if (ev === "DOMContentLoaded") domReady.push(fn); }},
  createElement: (t) => makeEl(t),
}};
const winMock = {{
  __ED_LOADS__: 0,
  document: docMock,
  setTimeout(fn) {{ scheduledCallback = fn; return 1; }},
  clearTimeout() {{}},
  addEventListener() {{}},
  __LOKARPG_EDITOR_BRIDGE__: {{
    getJobId: () => "j1",
    openConfirmModal: async () => true,
    apiFetch: async () => ({{ ok: true, json: async () => ({{ units: [], total_filtered: 0 }}) }}),
    triggerPatchDownload: async () => {{}},
    onClose() {{}},
  }},
}};
const fn = new Function("window", "document", "AbortController", instrumented);
fn(winMock, docMock, globalThis.AbortController);
domReady.forEach((cb) => cb());

(async () => {{
  const ed = winMock.__ED__;
  const textSearch = byId("editor-text-search");
  ed.editorState.isSaving = true;
  ed.editorState.q = "";
  textSearch.value = "dragon";
  textSearch.dispatch("input");
  if (scheduledCallback) {{
    await scheduledCallback();
  }}
  console.log(JSON.stringify({{
    loadsWhileSaving: ed.count(),
    qWhileSaving: ed.editorState.q,
    inputRestored: textSearch.value,
  }}));
}})();
"""
    res = _run_node(script)
    assert res["loadsWhileSaving"] == 0
    assert res["qWhileSaving"] == ""
