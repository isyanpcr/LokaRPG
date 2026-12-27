"""Regression tests for v0.4.8 Batch R5 remediation (P0, P1 & P2)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_minimal_mv_project(root: Path, *, with_plugins_bytes: bytes | None = None) -> Path:
    data_dir = root / "www" / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    system = {
        "gameTitle": "R5 Test MV",
        "currencyUnit": "G",
        "locale": "en_US",
        "terms": {
            "basic": ["Level", "Lv", "HP", "HP", "MP", "MP", "TP", "TP", "EXP", "EXP"],
            "commands": ["Fight", "Escape", "Attack", "Guard", "Item", "Skill"],
            "params": ["Max HP", "Max MP", "Attack", "Defense"],
            "messages": {},
        },
        "switches": ["", "S1"],
        "variables": ["", "V1"],
    }
    (data_dir / "System.json").write_text(json.dumps(system), encoding="utf-8")
    (data_dir / "MapInfos.json").write_text(
        json.dumps([None, {"id": 1, "name": "Town", "parentId": 0, "order": 1}]),
        encoding="utf-8",
    )
    (data_dir / "Actors.json").write_text(
        json.dumps([None, {"id": 1, "name": "Harold", "nickname": "Hero", "profile": "Brave."}]),
        encoding="utf-8",
    )
    (data_dir / "Map001.json").write_text(
        json.dumps(
            {
                "displayName": "Town",
                "width": 5,
                "height": 5,
                "data": [0] * 150,
                "events": [
                    None,
                    {
                        "id": 1,
                        "name": "NPC",
                        "x": 1,
                        "y": 1,
                        "pages": [
                            {
                                "conditions": {},
                                "list": [
                                    {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                                    {"code": 401, "indent": 0, "parameters": ["Hello traveler!"]},
                                    {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                                    {"code": 401, "indent": 0, "parameters": ["Welcome to town!"]},
                                    {"code": 0, "indent": 0, "parameters": []},
                                ],
                            }
                        ],
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    if with_plugins_bytes is not None:
        js_dir = root / "www" / "js"
        js_dir.mkdir(parents=True, exist_ok=True)
        (js_dir / "plugins.js").write_bytes(with_plugins_bytes)
    return root


# ── [P0-1] CI & Publish workflow extras ──────────────────────────────────────


def test_r5_p0_1_ci_and_publish_install_mcp_and_bench_extras() -> None:
    ci_text = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    pub_text = (REPO_ROOT / ".github" / "workflows" / "publish.yml").read_text(encoding="utf-8")

    assert 'pip install -e ".[dev]"' not in ci_text
    assert ci_text.count('pip install -e ".[dev,mcp,bench]"') == 3
    assert 'pip install -e ".[dev]"' not in pub_text
    assert 'pip install -e ".[dev,mcp,bench]"' in pub_text


# ── [P0-2] Gemini Native Batch API schema, thinking suppression & refusal ────


def test_r5_p0_2_gemini_batch_state_thinking_output_and_refusal(tmp_path: Path) -> None:
    from lokarpg.translators.ai_client import AIProviderConfig
    from lokarpg.translators.batch_api import BatchJobItem, NativeBatchRunner

    captured_submit: dict[str, Any] = {}
    ok_payload = '{"items":[{"id":0,"text":"Hi"}]}'

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST" and ":batchGenerateContent" in str(req.url):
            captured_submit.update(json.loads(req.content.decode("utf-8")))
            return httpx.Response(200, json={"name": "batches/g-r5-1"})
        if req.method == "GET" and str(req.url).endswith("/batches/g-r5-1"):
            return httpx.Response(
                200,
                json={
                    "name": "batches/g-r5-1",
                    "done": True,
                    "metadata": {"state": "BATCH_STATE_SUCCEEDED"},
                    "output": {
                        "inlinedResponses": {
                            "inlinedResponses": [
                                {
                                    "metadata": {"key": "b-ok"},
                                    "response": {
                                        "candidates": [
                                            {
                                                "finishReason": "STOP",
                                                "content": {
                                                    "parts": [
                                                        {"thought": True, "text": "internal plan"},
                                                        {"text": ok_payload},
                                                    ]
                                                },
                                            }
                                        ],
                                        "usageMetadata": {
                                            "promptTokenCount": 120,
                                            "candidatesTokenCount": 30,
                                            "thoughtsTokenCount": 5,
                                        },
                                    },
                                },
                                {
                                    "metadata": {"key": "b-prompt-blk"},
                                    "response": {"promptFeedback": {"blockReason": "SAFETY"}},
                                },
                                {
                                    "metadata": {"key": "b-fin-blk"},
                                    "response": {
                                        "candidates": [
                                            {
                                                "finishReason": "PROHIBITED_CONTENT",
                                                "content": {"parts": [{"text": "ignored"}]},
                                            }
                                        ]
                                    },
                                },
                            ]
                        }
                    },
                },
            )
        return httpx.Response(404)

    cfg = AIProviderConfig(
        provider="gemini",
        model_id="gemini-3.5-flash-lite",
        api_key=SecretStr("test-key"),
    )
    runner = NativeBatchRunner(
        cfg,
        transport=httpx.MockTransport(handler),
        work_dir=tmp_path,
        poll_interval_s=0.0,
    )
    items = [
        BatchJobItem(custom_id="b-ok", system_prompt="sys", user_prompt="u0"),
        BatchJobItem(custom_id="b-prompt-blk", system_prompt="sys", user_prompt="u1"),
        BatchJobItem(custom_id="b-fin-blk", system_prompt="sys", user_prompt="u2"),
    ]
    out = asyncio.run(runner.run_batch_job(items))

    # Thinking suppression must be sent in inline request generationConfig.
    reqs = captured_submit["batch"]["inputConfig"]["requests"]["requests"]
    assert "thinkingConfig" in reqs[0]["request"].get("generationConfig", {})

    # Thought parts must be stripped; output.inlinedResponses fallback works.
    assert out == {"b-ok": ok_payload}
    assert "b-prompt-blk" in runner.last_batch_refusals
    assert runner.last_batch_refusals["b-prompt-blk"][0] == "gemini_prompt_blocked"
    assert "b-fin-blk" in runner.last_batch_refusals
    assert runner.last_batch_refusals["b-fin-blk"][0] == "gemini_finish_blocked"
    assert runner.last_batch_usage["input_tokens"] == 120
    assert runner.last_batch_usage["output_tokens"] == 35


def test_r5_p0_2_gemini_batch_lro_done_error_and_batch_state_failed(tmp_path: Path) -> None:
    from lokarpg.translators.ai_client import AIProviderConfig
    from lokarpg.translators.batch_api import BatchJobItem, NativeBatchRunner

    def fail_handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST":
            return httpx.Response(200, json={"name": "batches/g-fail"})
        return httpx.Response(
            200,
            json={
                "name": "batches/g-fail",
                "done": True,
                "error": {"code": 13, "message": "internal error"},
            },
        )

    cfg = AIProviderConfig(provider="gemini", model_id="gemini-2.5-flash", api_key=SecretStr("k"))
    runner = NativeBatchRunner(
        cfg,
        transport=httpx.MockTransport(fail_handler),
        work_dir=tmp_path,
        poll_interval_s=0.0,
    )
    with pytest.raises(RuntimeError, match="failed"):
        asyncio.run(
            runner.run_batch_job([BatchJobItem(custom_id="b0", system_prompt="s", user_prompt="u")])
        )
    saved = json.loads((tmp_path / "batch_api_state.json").read_text(encoding="utf-8"))
    assert saved["status"] != "submitted"


# ── [P1-1] retry_quarantined validation before mutation & needs_respawn ──────


def test_r5_p1_1_retry_quarantined_no_mutation_on_missing_creds(tmp_path: Path) -> None:
    async def _run() -> None:
        from lokarpg.core.models import UnitProgressRecord
        from lokarpg.web.job_manager import JobManager, MissingCredentialError
        from lokarpg.web.security import CredentialStore

        game_root = _make_minimal_mv_project(tmp_path / "game")
        store = CredentialStore(environ={})
        jm = JobManager(credential_store=store)
        scan = await jm.register_scan(project_path=game_root, source_lang="en")

        snap = await jm.start_job(scan_id=scan.scan_id, mode="free")
        job_id = snap.job_id
        job = jm._get_job(job_id)
        assert job.task is not None
        await job.task
        assert job.snapshot.status == "completed"

        q_item = job.workspace.items[0]
        with jm._open_workspace_cache(job.workspace) as cache:
            existing_prog = {r.unit_id: r for r in cache.list_job_progress(job_id)}
            q_rec = existing_prog[q_item.unit_id]
            cache.mark_unit_progress(
                [
                    UnitProgressRecord(
                        job_id=job_id,
                        unit_id=q_rec.unit_id,
                        file_name=q_rec.file_name,
                        cache_key=q_rec.cache_key,
                        status="quarantined",
                        error_detail="simulated",
                    )
                ]
            )
        jm._update_snapshot(job, status="completed", quarantined_units=1)

        with pytest.raises(MissingCredentialError):
            await jm.resume_job_async(
                job_id,
                mode="ai",
                provider="gemini",
                retry_quarantined=True,
            )

        # Status, quarantined count, and SQLite progress must remain untouched!
        assert job.snapshot.status == "completed"
        assert job.snapshot.quarantined_units == 1
        assert jm.has_active_job_for_db(job.workspace.db_path) is False
        with jm._open_workspace_cache(job.workspace) as cache:
            prog_map = cache.get_unit_progress_map(job_id)
            assert prog_map[q_item.unit_id].status == "quarantined"

    asyncio.run(_run())


# ── [P1-2] NW.js eval RCE gate bypasses & O(N^2) perf ────────────────────────


def test_r5_p1_2_nwjs_eval_gate_bypasses_and_linear_perf() -> None:
    from lokarpg.core.shield import extract_executable_syntax_tokens
    from lokarpg.core.validator import validate_translation

    assert (
        validate_translation(
            r"Check: \evalText<x>0>",
            r"Cek: \evalText<x>0 && evil()>",
        ).valid
        is False
    )
    assert (
        validate_translation(
            r"Check: \eval<<a >> 1>>",
            r"Cek: \eval<<a >>evil()>>",
        ).valid
        is False
    )
    assert (
        validate_translation(
            r"<eval>1+1",
            r"<eval>alert(1)",
        ).valid
        is False
    )

    # Two valid adjacent tags on the same line still extract cleanly.
    toks = extract_executable_syntax_tokens(r"\evalText<a+1> and \evalText<b+2>")
    assert toks == [r"\evaltext<a+1>", r"\evaltext<b+2>"]

    t0 = time.perf_counter()
    extract_executable_syntax_tokens("<eval " * 10_000)
    extract_executable_syntax_tokens("<eval>" * 6_000)
    extract_executable_syntax_tokens("\\evalText<" + ">" * 10_000)
    elapsed = time.perf_counter() - t0
    assert elapsed < 0.25, f"Executable token scan too slow: {elapsed:.3f}s"


# ── [P1-3] Spotlighting ReDoS & deep nesting ─────────────────────────────────


def test_r5_p1_3_spotlighting_redos_linear_and_deep_nesting() -> None:
    from lokarpg.translators.ai_translator import _neutralize_untrusted_text

    nonce = "deadbeef1234"
    t0 = time.perf_counter()
    _neutralize_untrusted_text("<untrusted_data_" * 10_000, nonce)
    elapsed = time.perf_counter() - t0
    assert elapsed < 0.05, f"Spotlighting neutralization took {elapsed * 1000:.1f}ms (>=50ms)"

    nested_tag = "</untr" * 20 + "<untrusted_data_x>" + "usted_data_x>" * 20
    cleaned_tag = _neutralize_untrusted_text(nested_tag, nonce)
    assert "untrusted_data_" not in cleaned_tag.lower()

    nested_nonce = (nonce[:6] * 22) + (nonce[6:] * 22)
    cleaned_nonce = _neutralize_untrusted_text(nested_nonce, nonce)
    assert nonce not in cleaned_nonce


# ── [P1-5] Standalone import of lokarpg.core.preview_assets ──────────────────


def test_r5_p1_5_preview_assets_standalone_import_no_circular_error() -> None:
    proc = subprocess.run(
        [sys.executable, "-c", "import lokarpg.core.preview_assets; print('OK')"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}"
    assert proc.stdout.strip() == "OK"


# ── [P1-6] editor_index_rev race & CAS guard ─────────────────────────────────


def test_r5_p1_6_editor_index_rev_bump_on_run_job_and_cas_guard(tmp_path: Path) -> None:
    async def _run() -> None:
        from lokarpg.web.job_manager import JobManager, _norm_db_path
        from lokarpg.web.security import CredentialStore

        game_root = _make_minimal_mv_project(tmp_path / "game")
        jm = JobManager(credential_store=CredentialStore(environ={}))
        scan = await jm.register_scan(project_path=game_root, source_lang="en")

        snap1 = await jm.start_job(scan_id=scan.scan_id, mode="free")
        job1 = jm._get_job(snap1.job_id)
        assert job1.task is not None
        await job1.task
        await jm.list_editor_units(snap1.job_id)
        assert job1.editor_index_rev >= 0

        db_key = _norm_db_path(job1.workspace.db_path)
        rev_before = jm._db_artifact_revs.get(db_key, 0)

        snap2 = await jm.start_job(scan_id=scan.scan_id, mode="free")
        job2 = jm._get_job(snap2.job_id)
        assert job2.task is not None
        await job2.task

        # Completing _run_job must bump _db_artifact_revs and invalidate sibling editor_index_rev.
        assert jm._db_artifact_revs.get(db_key, 0) > rev_before
        assert job1.editor_index_rev == -1

    asyncio.run(_run())


# ── [P1-7] build_patch_zip safe handling of non-UTF-8 plugins.js ─────────────


def test_r5_p1_7_build_patch_zip_skips_non_utf8_plugins_js_safely(tmp_path: Path) -> None:
    from lokarpg.core.builder import build_patch_zip
    from lokarpg.engines.rm_json.inspector import inspect_project
    from lokarpg.engines.rm_json.parser import extract_project

    valid_plugins = (
        b'var $plugins = [{"name":"MyPlugin","status":true,'
        b'"description":"","parameters":{"Title":"Welcome"}}];\n'
    )
    game_root = _make_minimal_mv_project(tmp_path / "game", with_plugins_bytes=valid_plugins)
    profile = inspect_project(game_root)
    parsed = extract_project(profile, source_lang="en")

    # Corrupt plugins.js on disk before build_patch_zip; build must not crash.
    (game_root / "www" / "js" / "plugins.js").write_bytes(b"\xff\xfe\x00not_utf8_plugins_js")

    dlg_unit = next(u for u in parsed.units if u.file_name == "Map001.json")
    out_zip_no_plugin = tmp_path / "out_no_plugin.zip"
    zip_path, _manifest = build_patch_zip(
        parsed,
        {dlg_unit.unit_id: "Halo pengembara!"},
        out_zip_no_plugin,
    )
    assert zip_path.is_file()

    # Even when a plugins.js unit IS in translations, UnicodeDecodeError is caught safely.
    plug_unit = next(u for u in parsed.units if u.file_name == "plugins.js")
    out_zip_with_plugin = tmp_path / "out_with_plugin.zip"
    zip_path2, _manifest2 = build_patch_zip(
        parsed,
        {dlg_unit.unit_id: "Halo pengembara!", plug_unit.unit_id: "Selamat datang"},
        out_zip_with_plugin,
    )
    assert zip_path2.is_file()


# ── [P1-8] inject_project filters MZ 357 protected args ──────────────────────


def test_r5_p1_8_inject_project_filters_mz_357_protected_args(tmp_path: Path) -> None:
    from lokarpg.engines.rm_json.inspector import inspect_project
    from lokarpg.engines.rm_json.parser import extract_project, inject_project

    data_dir = tmp_path / "game" / "data"
    data_dir.mkdir(parents=True)
    (tmp_path / "game" / "package.json").write_text('{"name":"mz357"}', encoding="utf-8")
    (data_dir / "System.json").write_text(
        json.dumps(
            {
                "gameTitle": "MZ357",
                "currencyUnit": "G",
                "advanced": {"fontSize": 26, "uiAreaWidth": 816},
            }
        ),
        encoding="utf-8",
    )
    (data_dir / "MapInfos.json").write_text(
        json.dumps([None, {"id": 1, "name": "Map1", "parentId": 0, "order": 1}]),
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
        (data_dir / fname).write_text(json.dumps([None]), encoding="utf-8")
    (data_dir / "Map001.json").write_text(
        json.dumps(
            {
                "displayName": "Map1",
                "width": 5,
                "height": 5,
                "data": [0] * 150,
                "events": [
                    None,
                    {
                        "id": 1,
                        "name": "E1",
                        "x": 0,
                        "y": 0,
                        "pages": [
                            {
                                "conditions": {},
                                "list": [
                                    {
                                        "code": 111,
                                        "indent": 0,
                                        "parameters": [12, "$v === 'Secret Quest'"],
                                    },
                                    {
                                        "code": 357,
                                        "indent": 0,
                                        "parameters": [
                                            "MyPlugin",
                                            "ShowBanner",
                                            "Show Banner",
                                            {"Title": "Secret Quest", "Subtitle": "Welcome hero!"},
                                        ],
                                    },
                                    {"code": 0, "indent": 0, "parameters": []},
                                ],
                            }
                        ],
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    profile = inspect_project(tmp_path / "game")
    parsed = extract_project(profile, source_lang="en")
    mz_units = [u for u in parsed.units if ":357." in u.unit_id]
    sub_u = next(u for u in mz_units if u.source_text == "Welcome hero!")
    forged_title_uid = sub_u.unit_id.replace(".Subtitle", ".Title")
    assert all(u.unit_id != forged_title_uid for u in mz_units)

    out_dir = tmp_path / "out_data"
    out_dir.mkdir()
    inject_project(
        parsed,
        {forged_title_uid: "MUTATED", sub_u.unit_id: "Selamat datang pahlawan!"},
        output_data_dir=out_dir,
        translate_system=False,
    )
    patched = json.loads((out_dir / "Map001.json").read_text(encoding="utf-8"))
    args = patched["events"][1]["pages"][0]["list"][1]["parameters"][3]
    assert args["Title"] == "Secret Quest"
    assert args["Subtitle"] == "Selamat datang pahlawan!"


# ── [P1-9] check_unit_qa receives register=self.register ─────────────────────


def test_r5_p1_9_ai_translator_passes_register_netral_to_check_unit_qa() -> None:
    async def _run() -> None:
        from lokarpg.core.models import TranslationItem
        from lokarpg.translators.ai_client import AIProviderConfig
        from lokarpg.translators.ai_translator import AITranslator

        call_count = [0]

        def handler(req: httpx.Request) -> httpx.Response:
            call_count[0] += 1
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {"id": 0, "text": "Aku akan membantu Anda hari ini."}
                                )
                            }
                        }
                    ]
                },
            )

        cfg = AIProviderConfig(
            provider="openai_compat",
            model_id="gpt-4o-mini",
            api_key=SecretStr("k"),
            base_url="https://api.openai.com/v1",
        )
        tr = AITranslator(
            cfg,
            register="netral",
            transport=httpx.MockTransport(handler),
        )
        item = TranslationItem(
            unit_id="m1:0",
            file_name="Map001.json",
            bucket="DIALOGUE",
            source_text="I will help you today.",
            speaker="Alden",
        )
        res = await tr.translate_batch([item])
        assert res.results[0].quarantined is False
        assert "qa_pronoun_mix" not in res.results[0].qa_flags
        assert call_count[0] == 1

    asyncio.run(_run())


# ── [P1-10] _execute_native_batch_api parity ─────────────────────────────────


def test_r5_p1_10_native_batch_api_parity_qa_telemetry_refusal_and_role(
    tmp_path: Path,
) -> None:
    async def _run() -> None:
        from lokarpg.core.models import GameStyleProfile, GlossaryTerm, TranslationItem
        from lokarpg.translators.ai_client import AIProviderConfig
        from lokarpg.translators.ai_translator import AITranslator

        captured_payload: dict[str, Any] = {}

        def handler(req: httpx.Request) -> httpx.Response:
            if req.method == "POST" and ":batchGenerateContent" in str(req.url):
                captured_payload.update(json.loads(req.content.decode("utf-8")))
                return httpx.Response(200, json={"name": "batches/parity-1"})
            if req.method == "GET" and str(req.url).endswith("/batches/parity-1"):
                reqs = captured_payload["batch"]["inputConfig"]["requests"]["requests"]
                inlined: list[dict[str, Any]] = []
                for entry in reqs:
                    key = entry["metadata"]["key"]
                    user_txt = entry["request"]["contents"][0]["parts"][0]["text"]
                    if "見張り番" in user_txt and "真実の扉" in user_txt:
                        resp_items = [
                            {"id": 0, "text": "Penjaga Menara"},
                            {"id": 1, "text": "I cannot translate this."},
                            {"id": 2, "text": "Hanya"},
                        ]
                    elif "見張り番" in user_txt:
                        resp_items = [{"id": 0, "text": "Penjaga Menara"}]
                    else:
                        resp_items = [
                            {"id": 0, "text": "I cannot translate this."},
                            {"id": 1, "text": "Hanya"},
                        ]
                    inlined.append(
                        {
                            "metadata": {"key": key},
                            "response": {
                                "candidates": [
                                    {
                                        "finishReason": "STOP",
                                        "content": {
                                            "parts": [
                                                {"text": json.dumps({"translations": resp_items})}
                                            ]
                                        },
                                    }
                                ],
                                "usageMetadata": {
                                    "promptTokenCount": 80,
                                    "candidatesTokenCount": 20,
                                },
                            },
                        }
                    )
                return httpx.Response(
                    200,
                    json={
                        "name": "batches/parity-1",
                        "metadata": {"state": "BATCH_STATE_SUCCEEDED"},
                        "response": {"inlinedResponses": {"inlinedResponses": inlined}},
                    },
                )
            return httpx.Response(404)

        fallback_called: list[str] = []

        async def fake_refusal_fb(
            _item: TranslationItem, masked_text: str, _reason: str
        ) -> tuple[str, str]:
            fallback_called.append(masked_text)
            return ("Terjemahan cadangan aman.", "google_free")

        profile = GameStyleProfile(
            genre_and_tone="Fantasy",
            glossary={"魔王": GlossaryTerm(target="Raja Iblis", mode="translate")},
        )
        cfg = AIProviderConfig(
            provider="gemini",
            model_id="gemini-3.5-flash-lite",
            api_key=SecretStr("k"),
            use_batch_api=True,
        )
        tr = AITranslator(
            cfg,
            style_profile=profile,
            source_lang="ja",
            jp_entity_mode="prereplace",
            transport=httpx.MockTransport(handler),
            work_dir=tmp_path,
            batch_poll_interval_s=0.0,
            refusal_fallback_fn=fake_refusal_fb,
        )
        items = [
            TranslationItem(
                unit_id="m1:0:speaker",
                file_name="Map001.json",
                bucket="UI_MENU",
                source_text="見張り番",
                speaker="NARRATOR",
            ),
            TranslationItem(
                unit_id="m1:1",
                file_name="Map001.json",
                bucket="DIALOGUE",
                source_text="魔王を倒すために旅立つぞ！",
                speaker="Hero",
            ),
            TranslationItem(
                unit_id="m1:2",
                file_name="Map001.json",
                bucket="DIALOGUE",
                source_text="この長い冒険の果てに、私たちはついに真実の扉を開けることができたのだ。",
                speaker="Hero",
            ),
        ]
        res = await tr.translate_batch(items)
        by_id = {r.unit_id: r for r in res.results}

        # 1. JP prereplace was applied before prompt construction.
        req_text = json.dumps(captured_payload, ensure_ascii=False)
        assert "Raja Iblis" in req_text or "⟦T" in req_text

        # 2. speaker_role_cache updated for valid speaker role unit.
        assert "見張り番" in tr.speaker_role_cache

        # 3. Stage 3 refusal fallback ran instead of quarantining blindly.
        assert len(fallback_called) == 1
        assert by_id["m1:1"].quarantined is False
        assert "refusal_cascade_fallback" in by_id["m1:1"].qa_flags

        # 4. Severely truncated output was quarantined by QA/truncation gate.
        assert by_id["m1:2"].quarantined is True

        # 5. Telemetry counted batch API requests.
        assert tr.telemetry.requests_count >= 1

    asyncio.run(_run())


# ── [P1-11] OpenAI Batch API compliance & stuck-resume ───────────────────────


def test_r5_p1_11_openai_batch_reasoning_no_temp_null_output_v1_refusal(tmp_path: Path) -> None:
    from lokarpg.translators.ai_client import AIProviderConfig
    from lokarpg.translators.batch_api import BatchJobItem, NativeBatchRunner

    uploaded_bodies: list[dict[str, Any]] = []
    seen_urls: list[str] = []

    def handler_refusal(req: httpx.Request) -> httpx.Response:
        seen_urls.append(str(req.url))
        if req.method == "POST" and req.url.path.endswith("/v1/files"):
            raw = req.content.decode("utf-8", errors="ignore")
            for line in raw.splitlines():
                if '"custom_id"' in line:
                    uploaded_bodies.append(json.loads(line))
            return httpx.Response(200, json={"id": "file-in-1"})
        if req.method == "POST" and req.url.path.endswith("/v1/batches"):
            return httpx.Response(200, json={"id": "batch_oai_1", "status": "in_progress"})
        if req.method == "GET" and req.url.path.endswith("/v1/batches/batch_oai_1"):
            return httpx.Response(
                200,
                json={"id": "batch_oai_1", "status": "completed", "output_file_id": "file-out-1"},
            )
        if req.method == "GET" and req.url.path.endswith("/v1/files/file-out-1/content"):
            line = json.dumps(
                {
                    "custom_id": "c0",
                    "response": {
                        "status_code": 200,
                        "body": {
                            "choices": [
                                {
                                    "message": {
                                        "content": None,
                                        "refusal": "Policy blocked content",
                                    }
                                }
                            ]
                        },
                    },
                }
            )
            return httpx.Response(200, text=line)
        return httpx.Response(404)

    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="o3-mini",
        base_url="https://api.openai.com",
        api_key=SecretStr("k"),
    )
    runner = NativeBatchRunner(
        cfg,
        transport=httpx.MockTransport(handler_refusal),
        work_dir=tmp_path / "r1",
        poll_interval_s=0.0,
    )
    out = asyncio.run(
        runner.run_batch_job([BatchJobItem(custom_id="c0", system_prompt="s", user_prompt="u")])
    )
    assert any(u.startswith("https://api.openai.com/v1/files") for u in seen_urls)
    assert uploaded_bodies and "temperature" not in uploaded_bodies[0]["body"]
    assert out == {}
    assert runner.last_batch_refusals.get("c0") == ("openai_refusal", "Policy blocked content")

    # Completed batch with null output_file_id must persist non-submitted terminal state.
    null_dir = tmp_path / "r2"

    def handler_null_out(req: httpx.Request) -> httpx.Response:
        if req.method == "POST" and req.url.path.endswith("/v1/files"):
            return httpx.Response(200, json={"id": "file-in-2"})
        if req.method == "POST" and req.url.path.endswith("/v1/batches"):
            return httpx.Response(200, json={"id": "batch_oai_2", "status": "in_progress"})
        if req.method == "GET" and req.url.path.endswith("/v1/batches/batch_oai_2"):
            return httpx.Response(
                200,
                json={
                    "id": "batch_oai_2",
                    "status": "completed",
                    "output_file_id": None,
                    "error_file_id": "file-err-2",
                },
            )
        return httpx.Response(404)

    runner2 = NativeBatchRunner(
        cfg,
        transport=httpx.MockTransport(handler_null_out),
        work_dir=null_dir,
        poll_interval_s=0.0,
    )
    with pytest.raises(RuntimeError, match="output_file_id"):
        asyncio.run(
            runner2.run_batch_job(
                [BatchJobItem(custom_id="c0", system_prompt="s", user_prompt="u")]
            )
        )
    saved = json.loads((null_dir / "batch_api_state.json").read_text(encoding="utf-8"))
    assert saved["status"] != "submitted"


# ── [P2 #13] snapshot_event_structure casefold ───────────────────────────────


def test_r5_p2_13_snapshot_event_structure_casefold() -> None:
    from lokarpg.core.builder import OutputBuildError, _verify_event_data_invariants
    from lokarpg.engines.rm_json.parser import snapshot_event_structure

    ce = [None, {"id": 1, "name": "CE1", "list": [{"code": 0, "indent": 0, "parameters": []}]}]
    snap_ce = snapshot_event_structure(ce, "commonevents.json")
    assert snap_ce is not None and snap_ce.kind == "common_events"
    with pytest.raises(OutputBuildError):
        _verify_event_data_invariants(ce, [{"broken": True}], "commonevents.json")

    tr = [
        None,
        {
            "id": 1,
            "name": "T1",
            "pages": [{"list": [{"code": 0, "indent": 0, "parameters": []}]}],
        },
    ]
    snap_tr = snapshot_event_structure(tr, "troops.json")
    assert snap_tr is not None and snap_tr.kind == "troops"


# ── [P2 #14] Actors.json EN validate_translation parity ──────────────────────


def test_r5_p2_14_actors_json_en_validate_translation_parity(tmp_path: Path) -> None:
    from lokarpg.engines.rm_json.inspector import inspect_project
    from lokarpg.engines.rm_json.parser import extract_project, inject_project

    game_root = _make_minimal_mv_project(tmp_path / "game")
    profile = inspect_project(game_root)
    parsed = extract_project(profile, source_lang="en")
    out_dir = tmp_path / "out_data"
    out_dir.mkdir()
    inject_project(
        parsed,
        {"Actors:1:name": r"Harold \eval[alert(1)]"},
        output_data_dir=out_dir,
        translate_system=False,
        source_lang="en",
    )
    actors_path = out_dir / "Actors.json"
    if actors_path.exists():
        actors = json.loads(actors_path.read_text(encoding="utf-8"))
        assert actors[1]["name"] == "Harold"


# ── [P2 #15] import_gettext_po duplicate msgctxt consistency ─────────────────


def test_r5_p2_15_import_gettext_po_dedup_msgctxt_consistency(tmp_path: Path) -> None:
    from lokarpg.core.builder import import_gettext_po, resolve_cached_translations
    from lokarpg.core.cache import TranslationCache
    from lokarpg.engines.rm_json.inspector import inspect_project
    from lokarpg.engines.rm_json.parser import extract_project

    game_root = _make_minimal_mv_project(tmp_path / "game")
    profile = inspect_project(game_root)
    parsed = extract_project(profile, source_lang="en")
    u = next(u for u in parsed.units if u.source_text == "Hello traveler!")

    po_path = tmp_path / "dup.po"
    po_path.write_text(
        'msgid ""\nmsgstr "Content-Type: text/plain; charset=UTF-8\\n"\n\n'
        f'msgctxt "{u.unit_id}"\nmsgid "Hello traveler!"\nmsgstr "Halo Pertama"\n\n'
        f'msgctxt "{u.unit_id}"\nmsgid "Hello traveler!"\nmsgstr "Halo Kedua"\n',
        encoding="utf-8",
    )
    with TranslationCache(tmp_path / "cache.sqlite") as cache:
        imported = import_gettext_po(
            parsed,
            po_path,
            cache,
            allow_overwrite_human=False,
            source_lang="en",
        )
        resolved, _ = resolve_cached_translations(parsed, cache, source_lang="en")
        assert imported[u.unit_id] == resolved[u.unit_id] == "Halo Pertama"


# ── [P2 #16] cache delete_job clears editor_unit_index & Unicode casefold ────


def test_r5_p2_16_cache_delete_job_clears_editor_index_and_unicode_casefold(
    tmp_path: Path,
) -> None:
    from lokarpg.core.cache import SCHEMA_USER_VERSION, TranslationCache

    db_path = tmp_path / "cache.sqlite"
    with TranslationCache(db_path) as cache:
        assert SCHEMA_USER_VERSION == 3
        cache.create_job(
            job_id="j-del",
            project_root=str(tmp_path),
            mode="free",
            provider="google_free",
            model_id="clients5",
            total_units=1,
        )
        cache.replace_editor_unit_index(
            "j-del",
            [
                {
                    "unit_id": "m1:0",
                    "unit_index": 0,
                    "file_name": "Map001.json",
                    "location": "Map001:ev1",
                    "bucket": "DIALOGUE",
                    "speaker": "Éclair",
                    "source_text": "Café",
                    "translated_text": "Kafe",
                    "machine_text": "Kafe",
                    "base_text": "Kafe",
                    "origin": "free_translate",
                    "status": "translated",
                    "source_tier": "job",
                    "base_tier": "job",
                    "is_edited": 0,
                    "is_quarantined": 0,
                    "has_unit_override": 0,
                    "qa_flags": "[]",
                    "qa_severity": "",
                    "line_count": 1,
                    "line_overflow": 0,
                    "quarantine_reason": "",
                }
            ],
        )
        page = cache.query_editor_index_page("j-del", q="ÉCLAIR")
        assert page["total_filtered"] == 1
        assert cache.has_editor_unit_index("j-del") is True
        cache.delete_job("j-del")
        assert cache.has_editor_unit_index("j-del") is False

    # Fast-open 0-DDL check on reopen.
    traced: list[str] = []
    orig_connect = sqlite3.connect

    def _traced_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        c = orig_connect(*args, **kwargs)
        c.set_trace_callback(traced.append)
        return c

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("lokarpg.core.cache.sqlite3.connect", _traced_connect)
        with TranslationCache(db_path):
            pass
    assert not any(
        kw in sql.upper() for sql in traced for kw in ("CREATE ", "ALTER ", "DROP ", "BEGIN ")
    )


# ── [P2 #17] _intra_job_tm lock, speaker_role post-QA, sibling Normalization ─


def test_r5_p2_17_tm_lock_speaker_role_post_qa_and_sibling_norm() -> None:
    async def _run() -> None:
        from lokarpg.core.models import TranslationItem
        from lokarpg.translators.ai_client import AIProviderConfig
        from lokarpg.translators.ai_translator import AITranslator

        def handler(req: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": json.dumps({"id": 0, "text": "Penduduk"})}}]
                },
            )

        cfg = AIProviderConfig(
            provider="openai_compat",
            model_id="gpt-4o-mini",
            api_key=SecretStr("k"),
            base_url="https://api.openai.com/v1",
        )
        tr = AITranslator(cfg, transport=httpx.MockTransport(handler))
        assert isinstance(getattr(tr, "_intra_job_tm_lock", None), type(threading.Lock()))

        # Sibling SPEAKER_ROLE units with differing casing/whitespace must keep their wrappers.
        items = [
            TranslationItem(
                unit_id="m1:0:speaker",
                file_name="Map001.json",
                bucket="UI_MENU",
                source_text="Villager",
                speaker="NARRATOR",
            ),
            TranslationItem(
                unit_id="m1:1:speaker",
                file_name="Map001.json",
                bucket="UI_MENU",
                source_text="VILLAGER",
                speaker="NARRATOR",
            ),
            TranslationItem(
                unit_id="m1:2:speaker",
                file_name="Map001.json",
                bucket="UI_MENU",
                source_text="  Villager  ",
                speaker="NARRATOR",
            ),
        ]
        out = await tr.translate_batch(items)
        by_id = {r.unit_id: r.translated_text for r in out.results}
        assert by_id["m1:0:speaker"] == "Penduduk"
        assert by_id["m1:1:speaker"] == "PENDUDUK"
        assert by_id["m1:2:speaker"] == "  Penduduk  "

    asyncio.run(_run())


# ── [P2 #18] _compute_items_hash includes schema, temperature, base_url ──────


def test_r5_p2_18_batch_items_hash_includes_schema_temp_base_url() -> None:
    from lokarpg.translators.batch_api import BatchJobItem, _compute_items_hash

    base_item = BatchJobItem(custom_id="b0", system_prompt="s", user_prompt="u")
    schema_item = BatchJobItem(
        custom_id="b0",
        system_prompt="s",
        user_prompt="u",
        response_schema={"type": "object", "properties": {"a": {"type": "string"}}},
    )
    h1 = _compute_items_hash(
        [base_item], "m1", temperature=0.1, base_url="https://api.openai.com/v1"
    )
    h2 = _compute_items_hash(
        [schema_item], "m1", temperature=0.1, base_url="https://api.openai.com/v1"
    )
    h3 = _compute_items_hash(
        [base_item], "m1", temperature=0.5, base_url="https://api.openai.com/v1"
    )
    h4 = _compute_items_hash(
        [base_item],
        "m1",
        temperature=0.1,
        base_url="https://generativelanguage.googleapis.com/v1beta",
    )
    assert len({h1, h2, h3, h4}) == 4


# ── [P2 #19] get_deepseek_offpeak_status naive UTC handling ──────────────────


def test_r5_p2_19_deepseek_offpeak_naive_datetime_matches_is_deepseek_peak() -> None:
    from lokarpg.translators.ai_client import get_deepseek_offpeak_status, is_deepseek_peak

    # Monday 2026-12-28 02:00 UTC is inside Peak (Mon-Fri 01:00-04:00 UTC).
    naive_peak = datetime(2026, 12, 28, 2, 0)
    assert is_deepseek_peak(naive_peak) is True
    status = get_deepseek_offpeak_status(naive_peak)
    assert status["is_peak"] is True
    assert status["is_off_peak"] is False
    assert status["checked_at_utc"].startswith("2026-12-28T02:00:00+00:00")


# ── [P2 #20] Register parity & repair_unclosed_jp_quote before escapes ───────


def test_r5_p2_20_register_parity_and_repair_unclosed_jp_quote_before_escapes() -> None:
    from lokarpg.core.models import GameStyleProfile, PronounRule
    from lokarpg.core.qa import _resolve_qa_register
    from lokarpg.l10n.en_id.postedit import PostEditor, repair_unclosed_jp_quote

    profile = GameStyleProfile(
        genre_and_tone="Fantasy",
        default_casualness_tier="tier_1_sopan_santai",
        pronoun_matrix={
            "Aldric": PronounRule(
                self_pronoun="saya",
                other_pronoun="Anda",
                tone="formal",
                voice_archetype="noble_formal",
            ),
            "Sage": PronounRule(
                self_pronoun="hamba",
                other_pronoun="tuanku",
                tone="archaic",
                voice_archetype="elder_archaic",
            ),
        },
    )
    pe = PostEditor()
    assert _resolve_qa_register("Aldric", None, style_profile=profile) == "formal"
    assert pe.resolve_register("Aldric", style_profile=profile) == "formal"
    assert _resolve_qa_register("Sage", None, style_profile=profile) == "formal"
    assert pe.resolve_register("Sage", style_profile=profile) == "formal"
    assert _resolve_qa_register("RandomNPC", None, style_profile=profile) == "netral"
    assert pe.resolve_register("RandomNPC", style_profile=profile) == "netral"

    repaired = repair_unclosed_jp_quote(
        '"Halo!\\C[0]\\!',
        "「こんにちは！\\C[0]\\!」",
    )
    assert repaired == '"Halo!"\\C[0]\\!'


# ── [P2 #21] Layout kinsoku pops visible token past escape ───────────────────


def test_r5_p2_21_layout_kinsoku_pops_visible_token_past_escape(tmp_path: Path) -> None:
    from lokarpg.core.layout import (
        _KINSOKU_HEAD_FORBID,
        TextWidthMeasurer,
        _split_plain_oversized_word,
    )
    from lokarpg.core.models import (
        DatabaseTerms,
        FontInfo,
        LayoutConfig,
        PluginFlags,
        ProjectProfile,
    )

    profile = ProjectProfile(
        project_root=tmp_path,
        app_root=tmp_path,
        data_dir=tmp_path,
        engine="mv",
        game_title="Test",
        font=FontInfo(),
        plugins=PluginFlags(),
        database=DatabaseTerms(),
    )
    measurer = TextWidthMeasurer(profile, config=LayoutConfig())
    lines = _split_plain_oversized_word(
        "あい\\C[0]。う",
        measurer=measurer,
        max_width=60.0,
        font_size=28,
    )
    assert len(lines) >= 2
    # Strip leading escape codes from line 2 and confirm first char is not kinsoku head-forbid.
    second_plain = lines[1].replace("\\C[0]", "")
    assert second_plain and second_plain[0] not in _KINSOKU_HEAD_FORBID


# ── [P2 #22] _SYNTHESIS_QTY_SUFFIX_RE preserves Matrix2 ──────────────────────


def test_r5_p2_22_synthesis_qty_suffix_preserves_matrix2() -> None:
    from lokarpg.engines.rm_json.logic_scanner import _scan_synthesis_ingredients

    row_locks: dict[str, str] = {}
    name_locks: dict[str, str] = {}
    note = (
        "<Synthesis Ingredients>\nMatrix2\nPotion x2\nIron Ore: 3\nHerb×4\n</Synthesis Ingredients>"
    )
    _scan_synthesis_ingredients(note, row_locks, name_locks)
    assert "matrix2" in name_locks
    assert "matri" not in name_locks
    assert "potion" in name_locks
    assert "iron ore" in name_locks
    assert "herb" in name_locks


# ── [P2 #23] update_editor_unit no UnboundLocalError with cached state ───────


def test_r5_p2_23_update_editor_unit_no_unbound_local_with_cached_state(
    tmp_path: Path,
) -> None:
    async def _run() -> None:
        from lokarpg.web.job_manager import JobManager
        from lokarpg.web.security import CredentialStore

        game_root = _make_minimal_mv_project(tmp_path / "game")
        jm = JobManager(credential_store=CredentialStore(environ={}))
        scan = await jm.register_scan(project_path=game_root, source_lang="en")
        snap = await jm.start_job(scan_id=scan.scan_id, mode="free")
        job = jm._get_job(snap.job_id)
        assert job.task is not None
        await job.task

        # Simulate legacy cached editor_state_cache populated.
        with jm._open_workspace_cache(job.workspace) as cache:
            job.editor_state_cache = jm._resolve_unit_states_sync(job, cache, run_full_qa=True)

        target_uid = job.workspace.items[0].unit_id
        resp = await jm.update_editor_unit(snap.job_id, target_uid, "Teks edit manual R5!")
        assert resp.unit.translated_text == "Teks edit manual R5!"

    asyncio.run(_run())
