"""Regression tests for v0.4.9 Wave 6D-1 audit remediation (Items 1-14)."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from pydantic import SecretStr

# ── Stage 1: Batch API (Items 1-4) ──────────────────────────────────────────


def test_d1_batch_resume_completed_manifest_openai_and_gemini_zero_post(
    tmp_path: Path,
) -> None:
    from lokarpg.translators.ai_client import AIProviderConfig
    from lokarpg.translators.batch_api import BatchJobItem, NativeBatchRunner

    # 1a. OpenAI v2 manifest (job_id set): completed resume skips POST and poll GET.
    oai_calls: list[tuple[str, str]] = []

    def oai_handler(req: httpx.Request) -> httpx.Response:
        oai_calls.append((req.method, req.url.path))
        if req.method == "POST" and req.url.path.endswith("/v1/files"):
            return httpx.Response(200, json={"id": "file-in-c1"})
        if req.method == "POST" and req.url.path.endswith("/v1/batches"):
            return httpx.Response(200, json={"id": "batch_c1", "status": "in_progress"})
        if req.method == "GET" and req.url.path.endswith("/v1/batches/batch_c1"):
            return httpx.Response(
                200,
                json={"id": "batch_c1", "status": "completed", "output_file_id": "file-out-c1"},
            )
        if req.method == "GET" and req.url.path.endswith("/v1/files/file-out-c1/content"):
            line = json.dumps(
                {
                    "custom_id": "b-c1",
                    "response": {
                        "status_code": 200,
                        "body": {"choices": [{"message": {"content": "ok-oai"}}]},
                    },
                }
            )
            return httpx.Response(200, content=(line + "\n").encode("utf-8"))
        return httpx.Response(404)

    oai_cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-4o-mini",
        base_url="https://api.openai.com/v1",
        api_key=SecretStr("sk-test"),
    )
    oai_items = [BatchJobItem(custom_id="b-c1", system_prompt="s", user_prompt="u")]
    oai_dir = tmp_path / "oai_job"

    r1 = NativeBatchRunner(
        oai_cfg,
        transport=httpx.MockTransport(oai_handler),
        work_dir=oai_dir,
        job_id="job-c1",
        poll_interval_s=0.0,
    )
    assert asyncio.run(r1.run_batch_job(oai_items)) == {"b-c1": "ok-oai"}
    oai_calls.clear()

    r2 = NativeBatchRunner(
        oai_cfg,
        transport=httpx.MockTransport(oai_handler),
        work_dir=oai_dir,
        job_id="job-c1",
        poll_interval_s=0.0,
    )
    assert asyncio.run(r2.run_batch_job(oai_items)) == {"b-c1": "ok-oai"}
    assert oai_calls == [("GET", "/v1/files/file-out-c1/content")]

    # 1b. Gemini v2 manifest (job_id set): completed resume skips POST and GETs result directly.
    gem_calls: list[tuple[str, str]] = []

    def gem_handler(req: httpx.Request) -> httpx.Response:
        gem_calls.append((req.method, req.url.path))
        if req.method == "POST":
            return httpx.Response(200, json={"name": "batches/g-c2"})
        if req.method == "GET" and req.url.path.endswith("/batches/g-c2"):
            return httpx.Response(
                200,
                json={
                    "name": "batches/g-c2",
                    "metadata": {"state": "JOB_STATE_SUCCEEDED"},
                    "response": {
                        "inlinedResponses": {
                            "inlinedResponses": [
                                {
                                    "metadata": {"key": "b-c2"},
                                    "response": {
                                        "candidates": [{"content": {"parts": [{"text": "ok-gem"}]}}]
                                    },
                                }
                            ]
                        }
                    },
                },
            )
        return httpx.Response(404)

    gem_cfg = AIProviderConfig(
        provider="gemini",
        model_id="gemini-2.5-flash",
        api_key=SecretStr("gk-test"),
    )
    gem_items = [BatchJobItem(custom_id="b-c2", system_prompt="s", user_prompt="u")]
    gem_dir = tmp_path / "gem_job"

    g1 = NativeBatchRunner(
        gem_cfg,
        transport=httpx.MockTransport(gem_handler),
        work_dir=gem_dir,
        job_id="job-c2",
        poll_interval_s=0.0,
    )
    assert asyncio.run(g1.run_batch_job(gem_items)) == {"b-c2": "ok-gem"}
    gem_calls.clear()

    g2 = NativeBatchRunner(
        gem_cfg,
        transport=httpx.MockTransport(gem_handler),
        work_dir=gem_dir,
        job_id="job-c2",
        poll_interval_s=0.0,
    )
    assert asyncio.run(g2.run_batch_job(gem_items)) == {"b-c2": "ok-gem"}
    assert gem_calls == [("GET", "/v1beta/batches/g-c2")]

    # 1c. Legacy job_id=None does NOT reuse completed manifest (fresh submit allowed).
    legacy_posts = 0

    def legacy_handler(req: httpx.Request) -> httpx.Response:
        nonlocal legacy_posts
        if req.method == "POST" and req.url.path.endswith("/v1/files"):
            return httpx.Response(200, json={"id": "file-in-leg"})
        if req.method == "POST" and req.url.path.endswith("/v1/batches"):
            legacy_posts += 1
            return httpx.Response(
                200, json={"id": f"batch_leg_{legacy_posts}", "status": "in_progress"}
            )
        if req.method == "GET" and "/v1/batches/" in req.url.path:
            return httpx.Response(
                200,
                json={
                    "id": f"batch_leg_{legacy_posts}",
                    "status": "completed",
                    "output_file_id": f"file-out-leg-{legacy_posts}",
                },
            )
        if req.method == "GET" and "/v1/files/" in req.url.path:
            line = json.dumps(
                {
                    "custom_id": "b-c1",
                    "response": {
                        "status_code": 200,
                        "body": {"choices": [{"message": {"content": "ok-leg"}}]},
                    },
                }
            )
            return httpx.Response(200, content=(line + "\n").encode("utf-8"))
        return httpx.Response(404)

    leg_dir = tmp_path / "oai_legacy"
    for _ in range(2):
        leg_runner = NativeBatchRunner(
            oai_cfg,
            transport=httpx.MockTransport(legacy_handler),
            work_dir=leg_dir,
            job_id=None,
            poll_interval_s=0.0,
        )
        assert asyncio.run(leg_runner.run_batch_job(oai_items)) == {"b-c1": "ok-leg"}
    assert legacy_posts == 2


def test_d1_batch_resume_download_failed_with_job_id_none(tmp_path: Path) -> None:
    from lokarpg.translators.ai_client import AIProviderConfig
    from lokarpg.translators.batch_api import BatchJobItem, NativeBatchRunner

    # OpenAI job_id=None: transient 502 on download -> retry downloads directly with 0 new POST.
    oai_calls: list[tuple[str, str]] = []
    fail_oai = True

    def oai_handler(req: httpx.Request) -> httpx.Response:
        nonlocal fail_oai
        oai_calls.append((req.method, req.url.path))
        if req.method == "POST" and req.url.path.endswith("/v1/files"):
            return httpx.Response(200, json={"id": "file-in-1"})
        if req.method == "POST" and req.url.path.endswith("/v1/batches"):
            return httpx.Response(200, json={"id": "batch_oai_1", "status": "in_progress"})
        if req.method == "GET" and req.url.path.endswith("/v1/batches/batch_oai_1"):
            return httpx.Response(
                200,
                json={"id": "batch_oai_1", "status": "completed", "output_file_id": "file-out-1"},
            )
        if req.method == "GET" and req.url.path.endswith("/v1/files/file-out-1/content"):
            if fail_oai:
                fail_oai = False
                return httpx.Response(502)
            line = json.dumps(
                {
                    "custom_id": "c1",
                    "response": {
                        "status_code": 200,
                        "body": {"choices": [{"message": {"content": "ok-oai"}}]},
                    },
                }
            )
            return httpx.Response(200, content=(line + "\n").encode("utf-8"))
        return httpx.Response(404)

    oai_cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-4o-mini",
        base_url="https://api.openai.com/v1",
        api_key=SecretStr("sk-test"),
    )
    items = [BatchJobItem(custom_id="c1", system_prompt="s", user_prompt="u")]
    oai_dir = tmp_path / "oai_dl"

    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(
            NativeBatchRunner(
                oai_cfg,
                transport=httpx.MockTransport(oai_handler),
                work_dir=oai_dir,
                job_id=None,
                poll_interval_s=0.0,
            ).run_batch_job(items)
        )
    oai_calls.clear()
    out_oai = asyncio.run(
        NativeBatchRunner(
            oai_cfg,
            transport=httpx.MockTransport(oai_handler),
            work_dir=oai_dir,
            job_id=None,
            poll_interval_s=0.0,
        ).run_batch_job(items)
    )
    assert out_oai == {"c1": "ok-oai"}
    assert oai_calls == [("GET", "/v1/files/file-out-1/content")]

    # Gemini job_id=None: transient 503 on poll -> retry polls existing batch with 0 new POST.
    gem_calls: list[tuple[str, str]] = []
    fail_gem = True

    def gem_handler(req: httpx.Request) -> httpx.Response:
        nonlocal fail_gem
        gem_calls.append((req.method, req.url.path))
        if req.method == "POST":
            return httpx.Response(200, json={"name": "batches/g-dl-1"})
        if req.method == "GET" and req.url.path.endswith("/batches/g-dl-1"):
            if fail_gem:
                fail_gem = False
                return httpx.Response(503)
            return httpx.Response(
                200,
                json={
                    "name": "batches/g-dl-1",
                    "metadata": {"state": "JOB_STATE_SUCCEEDED"},
                    "response": {
                        "inlinedResponses": {
                            "inlinedResponses": [
                                {
                                    "metadata": {"key": "c1"},
                                    "response": {
                                        "candidates": [{"content": {"parts": [{"text": "ok-gem"}]}}]
                                    },
                                }
                            ]
                        }
                    },
                },
            )
        return httpx.Response(404)

    gem_cfg = AIProviderConfig(
        provider="gemini",
        model_id="gemini-2.5-flash",
        api_key=SecretStr("gk-test"),
    )
    gem_dir = tmp_path / "gem_dl"

    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(
            NativeBatchRunner(
                gem_cfg,
                transport=httpx.MockTransport(gem_handler),
                work_dir=gem_dir,
                job_id=None,
                poll_interval_s=0.0,
            ).run_batch_job(items)
        )
    gem_calls.clear()
    out_gem = asyncio.run(
        NativeBatchRunner(
            gem_cfg,
            transport=httpx.MockTransport(gem_handler),
            work_dir=gem_dir,
            job_id=None,
            poll_interval_s=0.0,
        ).run_batch_job(items)
    )
    assert out_gem == {"c1": "ok-gem"}
    assert gem_calls == [("GET", "/v1beta/batches/g-dl-1")]


def test_d1_batch_runner_does_not_close_caller_owned_transport(tmp_path: Path) -> None:
    from lokarpg.translators.ai_client import AIProviderConfig
    from lokarpg.translators.batch_api import BatchJobItem, NativeBatchRunner

    class TrackingTransport(httpx.AsyncBaseTransport):
        def __init__(self) -> None:
            self.closed = False

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if self.closed:
                raise RuntimeError("Transport already closed!")
            if request.method == "POST":
                return httpx.Response(200, json={"name": "batches/g-tr"})
            return httpx.Response(
                200,
                json={
                    "name": "batches/g-tr",
                    "metadata": {"state": "JOB_STATE_SUCCEEDED"},
                    "response": {
                        "inlinedResponses": {
                            "inlinedResponses": [
                                {
                                    "metadata": {"key": "c1"},
                                    "response": {
                                        "candidates": [{"content": {"parts": [{"text": "ok"}]}}]
                                    },
                                }
                            ]
                        }
                    },
                },
            )

        async def aclose(self) -> None:
            self.closed = True

    transport = TrackingTransport()
    cfg = AIProviderConfig(provider="gemini", model_id="gemini-2.5-flash", api_key=SecretStr("k"))
    items = [BatchJobItem(custom_id="c1", system_prompt="s", user_prompt="u")]

    async def _run() -> None:
        r1 = NativeBatchRunner(
            cfg, transport=transport, work_dir=tmp_path / "w1", poll_interval_s=0.0
        )
        assert await r1.run_batch_job(items) == {"c1": "ok"}
        assert transport.closed is False

        r2 = NativeBatchRunner(
            cfg, transport=transport, work_dir=tmp_path / "w2", poll_interval_s=0.0
        )
        assert await r2.run_batch_job(items) == {"c1": "ok"}
        assert transport.closed is False

    asyncio.run(_run())


def test_d1_batch_duplicate_custom_id_evicts_prior_status_dicts() -> None:
    from lokarpg.translators.batch_api import NativeBatchRunner

    # OpenAI: refusal then valid -> only out; valid then length -> only truncated.
    oai_ref_then_ok = "\n".join(
        [
            json.dumps(
                {
                    "custom_id": "cid1",
                    "response": {
                        "status_code": 200,
                        "body": {"choices": [{"finish_reason": "content_filter", "message": {}}]},
                    },
                }
            ),
            json.dumps(
                {
                    "custom_id": "cid1",
                    "response": {
                        "status_code": 200,
                        "body": {
                            "choices": [{"finish_reason": "stop", "message": {"content": "Halo"}}]
                        },
                    },
                }
            ),
        ]
    )
    out1, ref1, trunc1, _ = NativeBatchRunner._extract_openai_results_full(oai_ref_then_ok)
    assert out1 == {"cid1": "Halo"}
    assert ref1 == {}
    assert trunc1 == {}

    oai_ok_then_len = "\n".join(
        [
            json.dumps(
                {
                    "custom_id": "cid1",
                    "response": {
                        "status_code": 200,
                        "body": {
                            "choices": [{"finish_reason": "stop", "message": {"content": "Halo"}}]
                        },
                    },
                }
            ),
            json.dumps(
                {
                    "custom_id": "cid1",
                    "response": {
                        "status_code": 200,
                        "body": {"choices": [{"finish_reason": "length", "message": {}}]},
                    },
                }
            ),
        ]
    )
    out2, ref2, trunc2, _ = NativeBatchRunner._extract_openai_results_full(oai_ok_then_len)
    assert out2 == {}
    assert ref2 == {}
    assert "cid1" in trunc2

    # Gemini: block then valid -> only out; valid then MAX_TOKENS -> only truncated.
    gem_ref_then_ok = {
        "response": {
            "inlinedResponses": {
                "inlinedResponses": [
                    {
                        "metadata": {"key": "cid1"},
                        "response": {"candidates": [{"finishReason": "SAFETY"}]},
                    },
                    {
                        "metadata": {"key": "cid1"},
                        "response": {
                            "candidates": [
                                {"finishReason": "STOP", "content": {"parts": [{"text": "Halo"}]}}
                            ]
                        },
                    },
                ]
            }
        }
    }
    g_out1, g_ref1, g_trunc1, _ = NativeBatchRunner._extract_gemini_results_full(gem_ref_then_ok)
    assert g_out1 == {"cid1": "Halo"}
    assert g_ref1 == {}
    assert g_trunc1 == {}

    gem_ok_then_trunc = {
        "response": {
            "inlinedResponses": {
                "inlinedResponses": [
                    {
                        "metadata": {"key": "cid1"},
                        "response": {
                            "candidates": [
                                {"finishReason": "STOP", "content": {"parts": [{"text": "Halo"}]}}
                            ]
                        },
                    },
                    {
                        "metadata": {"key": "cid1"},
                        "response": {"candidates": [{"finishReason": "MAX_TOKENS"}]},
                    },
                ]
            }
        }
    }
    g_out2, g_ref2, g_trunc2, _ = NativeBatchRunner._extract_gemini_results_full(gem_ok_then_trunc)
    assert g_out2 == {}
    assert g_ref2 == {}
    assert "cid1" in g_trunc2


def test_d1_atomic_write_json_base_exception_cleanup_and_ancestor_junction(
    tmp_path: Path,
) -> None:
    from lokarpg.translators import batch_api as batch_mod
    from lokarpg.web.security import InputValidationError

    # 1. KeyboardInterrupt during json.dump cleans .batch_state_*.tmp.
    kbi_dir = tmp_path / "kbi"
    kbi_dir.mkdir()
    with (
        patch.object(batch_mod.json, "dump", side_effect=KeyboardInterrupt("stop")),
        pytest.raises(KeyboardInterrupt),
    ):
        batch_mod._atomic_write_json(kbi_dir / "state.json", {"a": 1})
    assert list(kbi_dir.glob(".batch_state_*.tmp")) == []

    # 2. os.fdopen failure closes fd, cleans tmp, and does not mask RuntimeError.
    fd_dir = tmp_path / "fd_fail"
    fd_dir.mkdir()
    with (
        patch.object(batch_mod.os, "fdopen", side_effect=RuntimeError("fdopen boom")),
        pytest.raises(RuntimeError, match="fdopen boom"),
    ):
        batch_mod._atomic_write_json(fd_dir / "state.json", {"a": 1})
    assert list(fd_dir.glob(".batch_state_*.tmp")) == []

    # 3. Ancestor junction/symlink rejected even when base_dir=None.
    outside = tmp_path / "outside"
    outside.mkdir()
    link_dir = tmp_path / "link_dir"
    if os.name == "nt":
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link_dir), str(outside)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
    else:
        os.symlink(outside, link_dir)

    with pytest.raises(InputValidationError):
        batch_mod._atomic_write_json(link_dir / "sub" / "state.json", {"a": 1}, base_dir=None)
    assert not (outside / "sub" / "state.json").exists()


# ── Stage 2: Cache & Lock (Items 5-6) ───────────────────────────────────────


def test_d1_async_cache_writer_direct_cancel_and_close_preserve_fifo_and_no_spurious_cancel(
    tmp_path: Path,
) -> None:
    import threading

    from lokarpg.core import cache as cache_mod
    from lokarpg.core.cache import AsyncCacheWriter, TranslationCache

    # 5a. Direct _task.cancel() while an earlier batch is still in-flight in executor
    # must wait for the in-flight batch before draining newer queued writes (FIFO).
    with TranslationCache(tmp_path / "fifo_cancel.db") as cache:
        cache.create_job(
            "j-fifo", tmp_path, "ai", "openai", "gpt-4o-mini", {}, status="queued", total_units=1
        )
        entered = threading.Event()
        release = threading.Event()
        orig_exec = cache_mod._execute_write_batch
        exec_order: list[str] = []

        def _slow_first_exec(cache_obj: TranslationCache, batch: list[object]) -> list[object]:
            first_op = batch[0][0]  # type: ignore[index]
            first_payload = batch[0][1]  # type: ignore[index]
            if first_op == "update_job_status" and first_payload == ("j-fifo", "running"):
                entered.set()
                release.wait(timeout=3.0)
                res = orig_exec(cache_obj, batch)
                exec_order.append("running")
                return res
            res = orig_exec(cache_obj, batch)
            if first_op == "update_job_status":
                exec_order.append(str(first_payload[1]))  # type: ignore[index]
            return res

        async def _run_fifo() -> None:
            writer = AsyncCacheWriter(cache, max_batch_size=1)
            await writer.__aenter__()
            with patch.object(cache_mod, "_execute_write_batch", side_effect=_slow_first_exec):
                t_running = asyncio.create_task(writer.update_job_status("j-fifo", "running"))
                assert await asyncio.to_thread(entered.wait, 3.0)
                writer._queue.put_nowait(
                    ("update_job_status", ("j-fifo", "completed"), False, None)
                )
                assert writer._task is not None
                writer._task.cancel()
                # Release slow in-flight thread shortly after cancel starts draining.
                threading.Timer(0.15, release.set).start()
                await asyncio.sleep(0.05)
                # Calling close() from a non-cancelled caller must NOT raise CancelledError.
                await writer.close()
                with pytest.raises(asyncio.CancelledError):
                    await t_running

        asyncio.run(_run_fifo())
        job = cache.get_job("j-fifo")
        assert job is not None
        assert job.status == "completed"
        assert exec_order == ["running", "completed"]

    # 5b. close() after prior _task.cancel() must complete cleanly without CancelledError.
    with TranslationCache(tmp_path / "prior_cancel.db") as cache:

        async def _run_prior_cancel() -> None:
            writer = AsyncCacheWriter(cache)
            await writer.__aenter__()
            assert writer._task is not None
            writer._task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await writer._task
            await writer.close()

        asyncio.run(_run_prior_cancel())


def test_d1_workspace_job_lock_toctou_junction_and_posix_nofollow_lstat(tmp_path: Path) -> None:
    import stat as stat_mod
    from types import SimpleNamespace

    from lokarpg.core import cache as cache_mod
    from lokarpg.core.cache import WorkspaceJobLock
    from lokarpg.web.security import InputValidationError

    # 6a. Post-validation junction/symlink TOCTOU must be blocked without touching outside target.
    proj = tmp_path / "proj"
    proj.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / ".job.lock"
    victim.write_text("SECRET_OUTSIDE", encoding="utf-8")

    orig_open = cache_mod._open_job_lock_fd
    swapped = {"done": False}

    def _swap_then_open(lock_path: Path, *args: object, **kwargs: object) -> tuple[int, bool]:
        if not swapped["done"]:
            swapped["done"] = True
            work_dir = lock_path.parent
            if work_dir.exists():
                work_dir.rmdir()
            if os.name == "nt":
                proc = subprocess.run(
                    ["cmd", "/c", "mklink", "/J", str(work_dir), str(outside)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                assert proc.returncode == 0, proc.stdout + proc.stderr
            else:
                os.symlink(outside, work_dir)
        return orig_open(lock_path, *args, **kwargs)

    lock = WorkspaceJobLock(proj, source="cli")
    with (
        patch.object(cache_mod, "_open_job_lock_fd", side_effect=_swap_then_open),
        pytest.raises(InputValidationError),
    ):
        lock.acquire()
    assert victim.exists()
    assert victim.read_text(encoding="utf-8") == "SECRET_OUTSIDE"

    # 6b. POSIX _open_job_lock_fd passes os.O_NOFOLLOW (local os patch only, never global os.name).
    seen_flags: list[int] = []
    fake_nofollow = 0x20000

    def _fake_open(_path: str, flags: int, _mode: int = 0o600) -> int:
        seen_flags.append(flags)
        if len(seen_flags) == 1:
            raise FileExistsError()
        return 42

    fake_os = SimpleNamespace(
        name="posix",
        O_CREAT=0x40,
        O_EXCL=0x80,
        O_RDWR=0x02,
        O_NOFOLLOW=fake_nofollow,
        open=_fake_open,
        set_inheritable=lambda _fd, _val: None,
        close=lambda _fd: None,
    )
    with patch.object(cache_mod, "os", fake_os):
        fd, created_new = cache_mod._open_job_lock_fd(tmp_path / "dummy.lock")
    assert fd == 42
    assert created_new is False
    assert len(seen_flags) == 2
    assert all(f & fake_nofollow for f in seen_flags)

    # 6c. POSIX post-lock check uses os.lstat (not os.stat) and rejects symlink.
    stat_called = {"stat": 0, "lstat": 0}
    fake_symlink_stat = SimpleNamespace(
        st_nlink=1, st_mode=stat_mod.S_IFLNK | 0o777, st_ino=9, st_dev=1
    )
    fake_reg_stat = SimpleNamespace(
        st_nlink=1, st_mode=stat_mod.S_IFREG | 0o600, st_ino=9, st_dev=1
    )

    def _fake_lstat(_p: object) -> object:
        stat_called["lstat"] += 1
        if stat_called["lstat"] == 1:
            raise FileNotFoundError()
        return fake_symlink_stat

    def _fake_stat(_p: object) -> object:
        stat_called["stat"] += 1
        return fake_reg_stat

    fake_os_acq = SimpleNamespace(
        name="posix",
        getpid=os.getpid,
        lstat=_fake_lstat,
        stat=_fake_stat,
        fstat=lambda _fd: fake_reg_stat,
        close=lambda _fd: None,
        path=os.path,
    )
    proj2 = tmp_path / "proj2"
    proj2.mkdir()
    lock2 = WorkspaceJobLock(proj2, source="cli")
    with (
        patch.object(cache_mod, "os", fake_os_acq),
        patch.object(cache_mod, "_open_job_lock_fd", return_value=(77, True)),
        patch.object(cache_mod, "_try_lock_fd", return_value=True),
        patch.object(cache_mod, "_unlock_and_close_fd"),
        pytest.raises(InputValidationError),
    ):
        lock2.acquire()
    assert stat_called["stat"] == 0
    assert stat_called["lstat"] >= 2


def test_d1_posix_open_job_lock_fd_dir_fd_traversal_and_eloop_to_input_validation_error(
    tmp_path: Path,
) -> None:
    import errno as errno_mod
    from types import SimpleNamespace

    from lokarpg.core import cache as cache_mod
    from lokarpg.web.security import InputValidationError

    proj = tmp_path / "proj"
    proj.mkdir()
    lock_path = proj / ".lokarpg" / ".job.lock"

    # (a) Traversal with project_root uses dir_fd + O_DIRECTORY | O_NOFOLLOW on intermediate dirs.
    fake_rdonly = 0x00
    fake_rdwr = 0x02
    fake_creat = 0x40
    fake_excl = 0x80
    fake_directory = 0x10000
    fake_nofollow = 0x20000
    open_calls: list[tuple[str, int, int | None]] = []
    closed_fds: list[int] = []
    next_fd = {"val": 100}

    def _fake_open(
        path: str,
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        open_calls.append((path, flags, dir_fd))
        fd = next_fd["val"]
        next_fd["val"] += 1
        return fd

    fake_os = SimpleNamespace(
        name="posix",
        O_RDONLY=fake_rdonly,
        O_RDWR=fake_rdwr,
        O_CREAT=fake_creat,
        O_EXCL=fake_excl,
        O_DIRECTORY=fake_directory,
        O_NOFOLLOW=fake_nofollow,
        open=_fake_open,
        set_inheritable=lambda _fd, _val: None,
        close=lambda fd: closed_fds.append(fd),
    )
    with patch.object(cache_mod, "os", fake_os):
        fd, created_new = cache_mod._open_job_lock_fd(lock_path, project_root=proj)

    assert fd == 102
    assert created_new is True
    assert len(open_calls) == 3
    assert open_calls[0][1] & fake_directory
    assert open_calls[0][2] is None
    assert open_calls[1][0] == ".lokarpg"
    assert (open_calls[1][1] & fake_directory) and (open_calls[1][1] & fake_nofollow)
    assert open_calls[1][2] == 100
    assert open_calls[2][0] == ".job.lock"
    assert open_calls[2][1] & fake_nofollow
    assert open_calls[2][2] == 101
    assert 100 in closed_fds and 101 in closed_fds and 102 not in closed_fds

    # (b) errno.ELOOP on intermediate parent directory ('.lokarpg' symlink) -> InputValidationError.
    closed_eloop: list[int] = []

    def _fake_open_eloop(
        path: str,
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        if path == ".lokarpg":
            raise OSError(errno_mod.ELOOP, "Too many levels of symbolic links", path)
        return 200

    fake_os_eloop = SimpleNamespace(
        name="posix",
        O_RDONLY=fake_rdonly,
        O_RDWR=fake_rdwr,
        O_CREAT=fake_creat,
        O_EXCL=fake_excl,
        O_DIRECTORY=fake_directory,
        O_NOFOLLOW=fake_nofollow,
        open=_fake_open_eloop,
        set_inheritable=lambda _fd, _val: None,
        close=lambda fd: closed_eloop.append(fd),
    )
    with (
        patch.object(cache_mod, "os", fake_os_eloop),
        pytest.raises(InputValidationError),
    ):
        cache_mod._open_job_lock_fd(lock_path, project_root=proj)
    assert 200 in closed_eloop

    # (c) ENOENT on intermediate dir propagates FileNotFoundError (for acquire() retry loop).
    def _fake_open_enoent(
        path: str,
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        if path == ".lokarpg":
            raise FileNotFoundError(errno_mod.ENOENT, "No such file or directory", path)
        return 300

    fake_os_enoent = SimpleNamespace(
        name="posix",
        O_RDONLY=fake_rdonly,
        O_RDWR=fake_rdwr,
        O_CREAT=fake_creat,
        O_EXCL=fake_excl,
        O_DIRECTORY=fake_directory,
        O_NOFOLLOW=fake_nofollow,
        open=_fake_open_enoent,
        set_inheritable=lambda _fd, _val: None,
        close=lambda _fd: None,
    )
    with (
        patch.object(cache_mod, "os", fake_os_enoent),
        pytest.raises(FileNotFoundError),
    ):
        cache_mod._open_job_lock_fd(lock_path, project_root=proj)


@pytest.mark.skipif(os.name != "nt", reason="Windows CreateFileW error mapping test")
def test_d1_open_job_lock_fd_win32_error_mapping(tmp_path: Path) -> None:
    from lokarpg.core.cache import _open_job_lock_fd

    with pytest.raises(FileNotFoundError) as exc_missing:
        _open_job_lock_fd(tmp_path / "missing_parent" / ".job.lock")
    assert exc_missing.value.winerror == 3

    with pytest.raises(PermissionError) as exc_dir:
        _open_job_lock_fd(tmp_path)
    assert exc_dir.value.winerror == 5


# ── Stage 3: Shield & Validator (Items 7-10) ────────────────────────────────


def test_d1_shield_linear_scaling_fullwidth_escapes_and_js_templates() -> None:
    import time

    from lokarpg.core.shield import strip_ruby_tags, tokenize_mv_escapes

    cases = [
        ("fw<", lambda: tokenize_mv_escapes("\uff3ca<" * 4000)),
        ("fw{", lambda: tokenize_mv_escapes("\uff3ca{" * 4000)),
        ("fw${", lambda: tokenize_mv_escapes("\uff04\uff5b" * 4000)),
        ("asc${", lambda: tokenize_mv_escapes("${" * 4000)),
        ("nested${", lambda: tokenize_mv_escapes("${" * 2000 + "a}")),
        ("strip_fw${", lambda: strip_ruby_tags("\uff04\uff5b" * 2000)),
    ]
    for label, fn in cases:
        t0 = time.perf_counter()
        res = fn()
        elapsed = time.perf_counter() - t0
        assert elapsed < 0.5, f"{label} took {elapsed:.3f}s (expected linear <0.5s)"
        if label == "nested${":
            assert any(tok.kind == "ESCAPE_CORE" and tok.raw == "${a}" for tok in res)  # type: ignore[union-attr]

    # Numeric-only ${123} must not poison a subsequent valid ${foo}.
    toks = tokenize_mv_escapes("${123} ${foo}")
    assert any(tok.kind == "ESCAPE_CORE" and tok.raw == "${foo}" for tok in toks)


def test_d1_shield_mixed_halfwidth_fullwidth_js_template_and_validator() -> None:
    from lokarpg.core.shield import shield_text, strip_ruby_tags, tokenize_mv_escapes, unshield_text
    from lokarpg.core.validator import validate_translation

    toks = tokenize_mv_escapes("${foo\uff5d")
    assert len(toks) == 1
    assert toks[0].kind == "ESCAPE_CORE"
    assert toks[0].raw == "${foo\uff5d"
    assert toks[0].code_key == "${foo}"

    shielded = shield_text("Hello ${foo\uff5d", mode="ai")
    assert "${foo\uff5d" not in shielded.masked_text
    assert (
        unshield_text(shielded.masked_text.replace("Hello", "Halo"), shielded) == "Halo ${foo\uff5d"
    )

    res = validate_translation("Hello ${foo\uff5d", "Halo", source_lang="en")
    assert res.valid is False

    pipe_toks = tokenize_mv_escapes("${foo|bar\uff5d")
    assert len(pipe_toks) == 1
    assert pipe_toks[0].kind == "ESCAPE_CORE"
    assert pipe_toks[0].code_key == "${foo|bar}"
    assert strip_ruby_tags("${foo|bar\uff5d") == "${foo|bar\uff5d"


def test_d1_validator_all_fullwidth_jp_ruby_auto_lang() -> None:
    from lokarpg.core.validator import validate_translation

    samples = [
        "\uff3c\uff52\uff3b\u6f22\u5b57\uff0c\u304b\u3093\u3058\uff3d",
        "\uff3c\uff32\uff3b\u6f22\u5b57\uff0c\u304b\u3093\u3058\uff3d",
        "\uffe5\uff52\uff3b\u6f22\u5b57\uff0c\u304b\u3093\u3058\uff3d",
        "\u00a5\uff52\uff3b\u6f22\u5b57\uff0c\u304b\u3093\u3058\uff3d",
    ]
    for src in samples:
        res = validate_translation(src, "Kanji", source_lang="auto")
        assert res.valid is True, f"Failed for {src!r}: {res.issues}"
        assert res.issues == ()


def test_d1_choice_directive_scanner_and_js_template_regex_edge_cases() -> None:
    from lokarpg.core.shield import (
        _ChoiceDirectiveScanner,
        match_choice_directive_at,
        tokenize_mv_escapes,
    )

    # Unclosed outer if( with quoted inner valid if(s[1]).
    s = "Ask if('a) if(s[1])'"
    sc = _ChoiceDirectiveScanner(s)
    assert sc.match_at(4) is None
    assert sc.match_at(11) == ("if(s[1])", 19)
    assert match_choice_directive_at(s, 11) == ("if(s[1])", 19)

    # Block comments and JS regex literals containing ')' inside choice directives.
    s_comment = "Go if(s[1] /* ) */ && s[2])"
    assert _ChoiceDirectiveScanner(s_comment).match_at(3) == ("if(s[1] /* ) */ && s[2])", 27)
    assert match_choice_directive_at(s_comment, 3) == ("if(s[1] /* ) */ && s[2])", 27)

    s_regex = "Go if(/a)/.test(x) && s[1])"
    assert _ChoiceDirectiveScanner(s_regex).match_at(3) == ("if(/a)/.test(x) && s[1])", 27)
    assert match_choice_directive_at(s_regex, 3) == ("if(/a)/.test(x) && s[1])", 27)

    # ${...} block comment before regex & escaped newline inside regex.
    toks_comment_re = tokenize_mv_escapes("${a + /* c */ /}/}")
    assert len(toks_comment_re) == 1
    assert toks_comment_re[0].kind == "ESCAPE_CORE"
    assert toks_comment_re[0].raw == "${a + /* c */ /}/}"

    toks_nl_re = tokenize_mv_escapes("${/a\\\n}/}")
    assert all(tok.kind != "ESCAPE_CORE" for tok in toks_nl_re)


# ── Stage 4: Layout, Preview, Engine & Packaging (Items 11-14) ──────────────


def test_d1_layout_namebox_duplication_crlf_cr_and_wordwrap_join() -> None:
    from types import SimpleNamespace

    from lokarpg.core.layout import (
        TextWidthMeasurer,
        _join_wordwrap_page_rows,
        paginate_dialogue_lines,
    )
    from lokarpg.core.models import LayoutConfig

    profile = SimpleNamespace(
        engine="mz",
        font=SimpleNamespace(font_path=None),
        plugins=SimpleNamespace(custom_text_macros=()),
        database=SimpleNamespace(actor_names_by_id={}),
        currency_unit="G",
    )
    measurer = TextWidthMeasurer(profile, config=LayoutConfig())  # type: ignore[arg-type]

    # 11a. Path A multi-line standalone namebox must not duplicate namebox on page 2.
    pages_nb = paginate_dialogue_lines(
        ["\\n<Alice>\nL1\nL2\nL3\nL4"],
        max_rows=4,
        word_wrap_mode=True,
        measurer=measurer,
        max_width=500.0,
    )
    assert pages_nb == (("\\n<Alice>", "L1", "L2", "L3"), ("\\n<Alice>", "L4"))

    # 11b. CRLF and standalone CR must normalize cleanly without leaking '\r' or exceeding 4 rows.
    assert paginate_dialogue_lines(["L1\r\nL2\r\nL3\r\nL4\r\nL5"], max_rows=4) == (
        ("L1", "L2", "L3", "L4"),
        ("L5",),
    )
    assert paginate_dialogue_lines(["L1\rL2\rL3\rL4\rL5"], max_rows=4) == (
        ("L1", "L2", "L3", "L4"),
        ("L5",),
    )
    pages_ww_cr = paginate_dialogue_lines(
        ["L1\rL2\rL3\rL4\rL5"],
        max_rows=4,
        word_wrap_mode=True,
        measurer=measurer,
        max_width=500.0,
    )
    assert pages_ww_cr == (("L1", "L2", "L3", "L4"), ("L5",))

    # 11c. _join_wordwrap_page_rows avoids spurious leading space & inter-CJK space across escapes.
    assert _join_wordwrap_page_rows(["", "Hello"], prepend_wordwrap=False) == "Hello"
    assert (
        _join_wordwrap_page_rows(
            ["\\c[1]\u3053\u3093\u306b\u3061\u306f\\c[0]", "\\c[2]\u4e16\u754c"],
            prepend_wordwrap=False,
        )
        == "\\c[1]\u3053\u3093\u306b\u3061\u306f\\c[0]\\c[2]\u4e16\u754c"
    )


def test_d1_engine_linear_parsers_choice_affixes_block_id_and_jp_placeholder() -> None:
    import time

    from lokarpg.engines.rm_json.logic_scanner import extract_js_string_literals
    from lokarpg.engines.rm_json.parser import (
        _is_block_index_sensitive,
        _is_jp_actor_placeholder,
        parse_mpp_choice_affixes,
    )
    from lokarpg.engines.rm_json.plugins_parser import (
        _PATH_LIKE_RE,
        is_safe_plugin_display_value,
    )

    # 12a. Leading prose if(really) must not be stripped into prefix.
    assert parse_mpp_choice_affixes("if(really) go home") == ("", "if(really) go home", "", True)

    # 12b. Linear O(n) scaling on adversarial inputs.
    t0 = time.perf_counter()
    parse_mpp_choice_affixes("aif(" * 2000 + "x" + ")" * 2000)
    assert time.perf_counter() - t0 < 0.5

    t1 = time.perf_counter()
    extract_js_string_literals("'\\" * 4000)
    assert time.perf_counter() - t1 < 0.5

    t2 = time.perf_counter()
    assert _PATH_LIKE_RE.search("a" * 10000) is None
    is_safe_plugin_display_value("a" * 10000 + "." + "b" * 10000)
    assert time.perf_counter() - t2 < 0.5

    # 12c. rsplit(":cmd", 1) & fullwidth underscore '＿' in JP actor placeholder.
    assert (
        _is_block_index_sensitive("Map001:ev1:cmd2:p0:cmd5", frozenset({"Map001:ev1:cmd2:p0"}))
        is True
    )
    assert _is_jp_actor_placeholder("\u30ad\u30e3\u30e9\uff3f\uff11", "ja") is True


def test_d1_write_mv_json_closes_fd_on_fdopen_failure_and_preserves_original_error(
    tmp_path: Path,
) -> None:
    from lokarpg.engines.rm_json import inspector as insp_mod

    # 13a. os.fdopen failure must close fd before unlink, leave no .tmp, and preserve RuntimeError.
    d1 = tmp_path / "fdopen_fail"
    d1.mkdir()
    with (
        patch.object(insp_mod.os, "fdopen", side_effect=RuntimeError("fdopen boom")),
        pytest.raises(RuntimeError, match="fdopen boom"),
    ):
        insp_mod.write_mv_json(d1 / "M.json", {"a": 1})
    assert list(d1.glob("*.tmp")) == []

    # 13b. Unlink failure on cleanup must not mask original replace error.
    d2 = tmp_path / "unlink_fail"
    d2.mkdir()
    with (
        patch.object(insp_mod, "_replace_with_retry", side_effect=OSError("replace boom")),
        patch.object(Path, "unlink", side_effect=PermissionError("av lock")),
        pytest.raises(OSError, match="replace boom"),
    ):
        insp_mod.write_mv_json(d2 / "M.json", {"a": 1})


def test_d1_preview_fullwidth_hex_color_and_portable_ps1_contracts() -> None:
    from types import SimpleNamespace

    from lokarpg.core.layout import TextWidthMeasurer
    from lokarpg.core.models import LayoutConfig
    from lokarpg.core.preview_assets import build_preview_layout

    # 14a. Fullwidth hex color overrides in build_preview_layout.
    profile = SimpleNamespace(
        engine="mz",
        font=SimpleNamespace(font_path=None),
        plugins=SimpleNamespace(custom_text_macros=()),
        database=SimpleNamespace(actor_names_by_id={}),
        currency_unit="G",
    )
    cfg = LayoutConfig()
    measurer = TextWidthMeasurer(profile, config=cfg)  # type: ignore[arg-type]

    lay_c = build_preview_layout(
        "\uff3c\uff43\uff3b#ff0000\uff3dRed", cfg, measurer, has_face=False
    )
    assert lay_c["lines"][0]["tokens"][0]["color_hex"].lower() == "#ff0000"

    lay_h = build_preview_layout(
        "\uff3c\uff48\uff45\uff58\uff43\uff4f\uff4c\uff4f\uff52<#00ff00>Green",
        cfg,
        measurer,
        has_face=False,
    )
    assert lay_h["lines"][0]["tokens"][0]["color_hex"].lower() == "#00ff00"

    # 14b. build_portable_zip.ps1: -B on smoke-test invocations + $LASTEXITCODE checks + AST parse.
    repo_root = Path(__file__).resolve().parents[1]
    ps1_path = repo_root / "packaging" / "windows" / "build_portable_zip.ps1"
    ps1 = ps1_path.read_text(encoding="utf-8")
    assert "& $portablePyExe -B -m lokarpg.cli --version" in ps1
    assert "& $portablePyExe -B $verifyScript --installed" in ps1
    assert "$LASTEXITCODE" in ps1
    assert "Test-Path -Path " not in ps1
    assert "Copy-Item -Path " not in ps1
    assert "Remove-Item -Path " not in ps1

    if os.name == "nt":
        cmd = (
            "$errors = $null; "
            f"[System.Management.Automation.Language.Parser]::ParseFile('{ps1_path}', "
            "[ref]$null, [ref]$errors) | Out-Null; "
            "if ($errors) { $errors | ForEach-Object { $_.Message }; exit 1 } "
            "else { Write-Output 'PS1_PARSE_OK' }"
        )
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", cmd],
            check=False,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "PS1_PARSE_OK" in proc.stdout
