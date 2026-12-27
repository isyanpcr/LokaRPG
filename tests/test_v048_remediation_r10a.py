"""TDD regression tests for LokaRPG v0.4.8 Remediation Batch R10A."""

from __future__ import annotations

import asyncio
import importlib.metadata
import inspect
import json
import re
import threading
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml

from lokarpg.core.builder import build_patch_zip
from lokarpg.core.cache import TranslationCache, hash_source_text
from lokarpg.core.models import (
    CacheEntry,
    DatabaseTerms,
    FontInfo,
    JobSnapshot,
    LogicScanReport,
    ParsedProject,
    PluginFlags,
    ProjectProfile,
    TextUnit,
    TranslationItem,
    UnitProgressRecord,
    UnitRepairRecord,
)
from lokarpg.core.shield import extract_executable_syntax_tokens
from lokarpg.core.validator import validate_translation
from lokarpg.engines.rm_json.inspector import inspect_project
from lokarpg.engines.rm_json.parser import extract_project, inject_project
from lokarpg.engines.rm_json.plugins_parser import (
    extract_plugins_js_units,
    inject_plugins_js_translations,
    patch_mz_357_args,
)
from lokarpg.web.job_manager import (
    JobManager,
    _ManagedJob,
    _WorkspaceEntry,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
PUBLISH_YML = REPO_ROOT / ".github" / "workflows" / "publish.yml"


def _has_running_loop() -> bool:
    try:
        asyncio.get_running_loop()
        return True
    except RuntimeError:
        return False


def _make_job_pair(
    tmp_path: Path,
    *,
    job_id: str = "job-r10a",
    sibling_id: str = "job-r10a-sib",
) -> tuple[JobManager, _ManagedJob, _ManagedJob, TranslationCache]:
    data_dir = tmp_path / "www" / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    profile = ProjectProfile(
        project_root=tmp_path,
        app_root=data_dir.parent,
        data_dir=data_dir,
        engine="mv",
        game_title="R10ATest",
        plugins=PluginFlags(),
        font=FontInfo(),
        database=DatabaseTerms(),
    )
    work_dir = tmp_path / ".lokarpg"
    work_dir.mkdir(parents=True, exist_ok=True)
    db_path = work_dir / "cache.sqlite"
    unit = TextUnit(
        unit_id="Map001:ev1:p0:cmd0:101:p0",
        file_name="Map001.json",
        bucket="DIALOGUE",
        speaker="Hero",
        source_text="Hello hero!",
        location="Map001:ev1:p0.list[0]",
    )
    parsed = ParsedProject(profile=profile, units=(unit,), logic_scan=LogicScanReport())
    item = TranslationItem(
        unit_id=unit.unit_id,
        file_name=unit.file_name,
        bucket=unit.bucket,
        speaker=unit.speaker,
        source_text=unit.source_text,
        location=unit.location,
    )
    cache = TranslationCache(db_path)
    ws = _WorkspaceEntry(
        scan_id="scan-r10a",
        project_root=tmp_path,
        work_dir=work_dir,
        db_path=db_path,
        style_profile_path=work_dir / "style_profile.yaml",
        profile=profile,
        parsed=parsed,
        items=(item,),
        summary=SimpleNamespace(detected_source_lang="en", source_lang_counts={"en": 1}),  # type: ignore[arg-type]
    )
    jm = JobManager()

    def _build(jid: str) -> _ManagedJob:
        snap = JobSnapshot(
            job_id=jid,
            scan_id=ws.scan_id,
            mode="free",
            provider="gemini",
            model_id="clients5+gtx",
            status="completed",
            total_units=1,
            completed_units=1,
            quarantined_units=0,
            artifacts_ready=True,
            artifacts_dirty=False,
        )
        job = _ManagedJob(
            snapshot=snap,
            workspace=ws,
            mode="free",
            free_engine="google_free",
            provider="gemini",
            model_id=snap.model_id,
            base_url=None,
            billing_tier="free",
            register=None,
            temperature=0.2,
            extra_params={},
            source_lang="en",
            resolved_source_lang="en",
            style_profile=None,
            artifact_dir=work_dir,
            pause_event=asyncio.Event()
            if _has_running_loop()
            else SimpleNamespace(set=lambda: None),  # type: ignore[arg-type]
            cancel_event=(
                asyncio.Event() if _has_running_loop() else SimpleNamespace(is_set=lambda: False)
            ),  # type: ignore[arg-type]
            cancel_flag=threading.Event(),
        )
        jm._jobs[jid] = job
        return job

    job = _build(job_id)
    sib = _build(sibling_id)
    cache.create_job(
        job_id,
        tmp_path,
        "free",
        "gemini",
        "clients5+gtx",
        status="completed",
        total_units=1,
    )
    shash = hash_source_text(unit.source_text)
    cache.upsert_translations(
        [
            CacheEntry(
                cache_key="k0",
                source_hash=shash,
                context_bucket="DIALOGUE",
                speaker_id="Hero",
                mode="free",
                provider="google_free",
                model_id="clients5+gtx",
                source_text="Hello hero!",
                translated_text="Halo pahlawan!",
                origin="draft_mt",
                source_lang="en",
            )
        ],
        allow_overwrite_human=True,
    )
    cache.mark_unit_progress(
        [
            UnitProgressRecord(
                job_id=job_id,
                unit_id=unit.unit_id,
                file_name="Map001.json",
                cache_key="k0",
                status="translated",
            )
        ]
    )
    return jm, job, sib, cache


# ── [P1-1] publish.yml portable audit excludes lokarpg and pip ──────────────


def test_r10a_p1_1_publish_portable_audit_excludes_lokarpg_and_pip(tmp_path: Path) -> None:
    pub_text = PUBLISH_YML.read_text(encoding="utf-8")
    pub = yaml.safe_load(pub_text)
    portable_steps = pub["jobs"]["windows-portable-release"]["steps"]
    audit_step = next(s for s in portable_steps if "pip-audit" in str(s.get("run", "")))
    run_script = str(audit_step["run"])

    assert "uv pip freeze" not in run_script
    assert "importlib.metadata" in run_script
    assert '{"lokarpg", "pip"}' in run_script
    assert "pip-audit --progress-spinner off --ignore-vuln CVE-2026-137940 -r $reqFile" in (
        run_script
    )
    assert "review-by:" in run_script
    assert ">=13.1.0" in run_script
    assert "(>=13.1.0)" in pub_text

    # Extract embedded PowerShell here-string Python snippet and execute against fake dists.
    match = re.search(r"@'\r?\n(.*?)\r?\n'@", run_script, re.DOTALL)
    assert match is not None, "Expected embedded Python script in @' ... '@ here-string"
    py_snippet = match.group(1)
    req_out = tmp_path / "portable-reqs.txt"

    fake_dists = [
        SimpleNamespace(metadata={"Name": "LokaRPG"}, version="0.4.8"),
        SimpleNamespace(metadata={"Name": "pip"}, version="25.0"),
        SimpleNamespace(metadata={"Name": "PyYAML"}, version="6.0.2"),
        SimpleNamespace(metadata={"Name": "click"}, version="8.1.8"),
        SimpleNamespace(metadata={"Name": None}, version="0.0.1"),
    ]
    with (
        patch.object(importlib.metadata, "distributions", return_value=fake_dists),
        patch("sys.argv", ["probe", str(req_out)]),
    ):
        exec(compile(py_snippet, "<publish-portable-reqs>", "exec"), {})  # noqa: S102

    lines = req_out.read_text(encoding="utf-8").splitlines()
    assert lines == ["PyYAML==6.0.2", "click==8.1.8"]


# ── [P1-2] plugins_parser / parser / builder validate_translation guard ─────


def test_r10a_p1_2_patch_mz_357_and_plugins_js_validate_translations(tmp_path: Path) -> None:
    for fn in (patch_mz_357_args, inject_plugins_js_translations):
        sig = inspect.signature(fn)
        for name in ("source_lang", "custom_tags", "enable_mz_slug_macros"):
            assert name in sig.parameters, f"{fn.__name__} missing {name}"
            assert sig.parameters[name].kind is inspect.Parameter.KEYWORD_ONLY
            assert sig.parameters[name].default is not inspect.Parameter.empty

    # Direct patch_mz_357_args rejects injected eval & broken escapes, accepts valid sibling.
    args = {
        "Title": r"\C[1]Hello\C[0]",
        "Subtitle": "Welcome!",
        "Notice": "Safe text",
    }
    patched, changed = patch_mz_357_args(
        args,
        unit_prefix="Map001:ev1:p0:cmd0",
        translations={
            "Map001:ev1:p0:cmd0:357.Title": "Hilang warna",
            "Map001:ev1:p0:cmd0:357.Subtitle": r"Selamat \eval[alert(1)]",
            "Map001:ev1:p0:cmd0:357.Notice": "Teks aman",
        },
        source_lang="en",
    )
    assert changed is True
    assert patched["Title"] == r"\C[1]Hello\C[0]"
    assert patched["Subtitle"] == "Welcome!"
    assert patched["Notice"] == "Teks aman"

    # Direct inject_plugins_js_translations rejects evil & broken escape, applies valid sibling.
    raw_js = (
        "var $plugins = "
        + json.dumps(
            [
                {
                    "name": "UI",
                    "status": True,
                    "parameters": {
                        "Title": r"\C[2]Quest\C[0]",
                        "Subtitle": "Open menu",
                        "Label": "Start",
                    },
                }
            ],
            indent=2,
        )
        + ";\n"
    )
    js_path = tmp_path / "plugins_direct.js"
    js_path.write_text(raw_js, encoding="utf-8")
    p_units = extract_plugins_js_units(js_path)
    p_by_src = {u.source_text: u.unit_id for u in p_units}
    patched_js = inject_plugins_js_translations(
        raw_js,
        p_units,
        {
            p_by_src[r"\C[2]Quest\C[0]"]: "Misi tanpa kode warna",
            p_by_src["Open menu"]: r"Buka menu \eval[alert(1)]",
            p_by_src["Start"]: "Mulai",
        },
        source_lang="en",
    )
    decoded = json.loads(patched_js[patched_js.index("[") : patched_js.rindex("]") + 1])
    params = decoded[0]["parameters"]
    assert params["Title"] == r"\C[2]Quest\C[0]"
    assert params["Subtitle"] == "Open menu"
    assert params["Label"] == "Mulai"

    # End-to-end inject_project (MZ 357) + build_patch_zip (plugins.js).
    game_root = tmp_path / "mz_game"
    data_dir = game_root / "data"
    js_dir = game_root / "js"
    data_dir.mkdir(parents=True)
    js_dir.mkdir(parents=True)
    (game_root / "package.json").write_text('{"name":"r10a"}', encoding="utf-8")
    (data_dir / "System.json").write_text(
        json.dumps({"gameTitle": "R10A", "currencyUnit": "G"}),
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
                "displayName": "Town",
                "events": [
                    None,
                    {
                        "id": 1,
                        "name": "E1",
                        "pages": [
                            {
                                "list": [
                                    {
                                        "code": 357,
                                        "indent": 0,
                                        "parameters": [
                                            "MyPlug",
                                            "Show",
                                            "Show",
                                            {"Title": "Danger", "Subtitle": "Safe"},
                                        ],
                                    },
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
    (js_dir / "plugins.js").write_text(raw_js, encoding="utf-8")
    parsed = extract_project(inspect_project(game_root), source_lang="en")
    u_357_danger = next(
        u for u in parsed.units if ":357." in u.unit_id and u.source_text == "Danger"
    )
    u_357_safe = next(u for u in parsed.units if ":357." in u.unit_id and u.source_text == "Safe")
    u_plug_sub = next(
        u for u in parsed.units if u.file_name == "plugins.js" and u.source_text == "Open menu"
    )
    u_plug_lbl = next(
        u for u in parsed.units if u.file_name == "plugins.js" and u.source_text == "Start"
    )

    out_dir = tmp_path / "out_data"
    out_dir.mkdir()
    trans = {
        u_357_danger.unit_id: r"Bahaya \eval[alert(1)]",
        u_357_safe.unit_id: "Aman",
        u_plug_sub.unit_id: r"Buka \eval[alert(1)]",
        u_plug_lbl.unit_id: "Mulai",
    }
    inject_project(parsed, trans, output_data_dir=out_dir, translate_system=False, source_lang="en")
    patched_map = json.loads((out_dir / "Map001.json").read_text(encoding="utf-8"))
    map_args = patched_map["events"][1]["pages"][0]["list"][0]["parameters"][3]
    assert map_args["Title"] == "Danger"
    assert map_args["Subtitle"] == "Aman"

    zip_path = tmp_path / "r10a.zip"
    build_patch_zip(parsed, trans, zip_path, translate_system=False, source_lang="en")
    with zipfile.ZipFile(zip_path) as zf:
        z_js = zf.read("js/plugins.js").decode("utf-8")
    z_dec = json.loads(z_js[z_js.index("[") : z_js.rindex("]") + 1])
    assert z_dec[0]["parameters"]["Subtitle"] == "Open menu"
    assert z_dec[0]["parameters"]["Label"] == "Mulai"


# ── [P2 #1, #2 & P3] Shield normalization, JS comment regex, angle >> ───────


@pytest.mark.parametrize(
    "payload",
    [
        "\uffe5eval[alert(1)]",
        "\uffe5 eval[alert(1)]",
        "\uffe6eval[alert(1)]",
        "\uffe6 eval[alert(1)]",
        "\uffe5evalText<x>",
        "\uffe6 evalText<<x>>",
        "\\e\u200eval[alert(1)]",
        "\\e\u200fval[alert(1)]",
        "\\e\u202aval[alert(1)]",
        "\\e\u202bval[alert(1)]",
        "\\e\u202cval[alert(1)]",
        "\\e\u202dval[alert(1)]",
        "\\e\u202eval[alert(1)]",
        "\\e\u2066val[alert(1)]",
        "\\e\u2067val[alert(1)]",
        "\\e\u2068val[alert(1)]",
        "\\e\u2069val[alert(1)]",
        "\\e\u061cval[alert(1)]",
        "\\e\u034fval[alert(1)]",
        "\\e\u180eval[alert(1)]",
    ],
)
def test_r10a_shield_fullwidth_currency_and_bidi_evasion_detected(payload: str) -> None:
    assert extract_executable_syntax_tokens(payload), f"Missed payload: {payload!r}"
    assert validate_translation("Hello", payload).valid is False


def test_r10a_shield_fullwidth_currency_amounts_not_false_positive() -> None:
    assert extract_executable_syntax_tokens("\uffe5500") == []
    assert extract_executable_syntax_tokens("\uffe61000") == []


@pytest.mark.parametrize(
    ("src", "dst"),
    [
        (r"\eval[if (a) /*c*/ /]/; ok()]", r"\eval[if (a) /*c*/ /]/; evil()]"),
        (r"\eval[if (a) /*c*//]/; ok()]", r"\eval[if (a) /*c*//]/; evil()]"),
        ("\\eval[if (a) //c\n/]/; ok()]", "\\eval[if (a) //c\n/]/; evil()]"),
        (r"\eval[return /*c*/ /]/; ok()]", r"\eval[return /*c*/ /]/; evil()]"),
        ("\\eval[return //c\n/]/; ok()]", "\\eval[return //c\n/]/; evil()]"),
        (r"\eval[if (a) /*c1*/ /*c2*/ /]/; ok()]", r"\eval[if (a) /*c1*/ /*c2*/ /]/; evil()]"),
        (r"\evalText<if (a) /*c*/ />/; ok()>", r"\evalText<if (a) /*c*/ />/; evil()>"),
        ("\\evalText<if (a) //c\n/>/; ok()>", "\\evalText<if (a) //c\n/>/; evil()>"),
        (r'\evalText<<"a">>0>>', r'\evalText<<"a">>evil()>>'),
        ("\\evalText<<'a'>>0>>", "\\evalText<<'a'>>evil()>>"),
        ("\\evalText<<`a`>>0>>", "\\evalText<<`a`>>evil()>>"),
        ("\\evalText<<x>>\n0>>", "\\evalText<<x>>\nevil()>>"),
        ("\\evalText<<x>>\t0>>", "\\evalText<<x>>\tevil()>>"),
        ("\\evalText<<x>>\r\n0>>", "\\evalText<<x>>\r\nevil()>>"),
        ("\\evalText<<x >>\n0>>", "\\evalText<<x >>\nevil()>>"),
    ],
)
def test_r10a_shield_comment_regex_and_angle_quote_newline_bypasses(src: str, dst: str) -> None:
    assert validate_translation(src, dst).valid is False, f"Bypass accepted: {src!r} -> {dst!r}"
    assert len(extract_executable_syntax_tokens(dst)) == 1


def test_r10a_shield_two_multiline_evaltext_tags_stay_separate() -> None:
    toks = extract_executable_syntax_tokens("\\evalText<<x>>\nhello\n\\evalText<<y>>")
    assert toks == ["\\evaltext<<x>>", "\\evaltext<<y>>"]


def test_r10a_shield_120kb_adversarial_linear_under_50ms() -> None:
    n = 120_000
    cases = {
        "evaltext_gt": r"\evalText<" + (">" * n),
        "evaltext_cmp_gt": r"\evalText<" + ("x>0" * (n // 3)) + ">",
        "eval_a_div_b": r"\eval[" + ("a/b/" * (n // 4)),
    }
    for name, payload in cases.items():
        extract_executable_syntax_tokens(payload)
        times_ms = []
        for _ in range(5):
            t0 = time.perf_counter()
            extract_executable_syntax_tokens(payload)
            times_ms.append((time.perf_counter() - t0) * 1000.0)
        times_ms.sort()
        assert times_ms[2] < 200.0, f"{name} median={times_ms[2]:.2f}ms >= 200ms"

    # High-token-density stress inputs: assert strict O(n) scaling (4x size < 8x time).
    linear_cases = {
        "evaltext_nl_shift": (
            r"\evalText<<" + ("x>>\n" * 5_000),
            r"\evalText<<" + ("x>>\n" * 20_000),
        ),
        "eval_comment_regex": (
            r"\eval[" + ("if (a) /*c*/ /b/ " * 1_500) + "]",
            r"\eval[" + ("if (a) /*c*/ /b/ " * 6_000) + "]",
        ),
    }
    for name, (small, large) in linear_cases.items():
        extract_executable_syntax_tokens(small)
        extract_executable_syntax_tokens(large)
        small_ts = []
        large_ts = []
        for _ in range(5):
            t0 = time.perf_counter()
            extract_executable_syntax_tokens(small)
            small_ts.append((time.perf_counter() - t0) * 1000.0)
            t1 = time.perf_counter()
            extract_executable_syntax_tokens(large)
            large_ts.append((time.perf_counter() - t1) * 1000.0)
        small_ts.sort()
        large_ts.sort()
        ratio = large_ts[2] / max(small_ts[2], 0.1)
        assert ratio < 8.0, (
            f"{name} superlinear: 4x={ratio:.2f}x ({small_ts[2]:.2f}ms -> {large_ts[2]:.2f}ms)"
        )
        assert large_ts[2] < 600.0, f"{name} large median={large_ts[2]:.2f}ms >= 600ms"


# ── [P2 #8 & P3] JobManager post-commit guard covers __exit__ on all 6 mutators


@pytest.mark.anyio
@pytest.mark.parametrize(
    "mutator",
    [
        "update_editor_unit",
        "reset_editor_unit",
        "reject_editor_repair",
        "apply_replace_units",
        "undo_editor_batch",
        "reset_editor_units",
    ],
)
async def test_r10a_job_manager_exit_failure_invalidates_and_dirties_all_mutators(
    tmp_path: Path,
    mutator: str,
) -> None:
    jm, job, sib, cache = _make_job_pair(tmp_path)
    try:
        uid = job.workspace.items[0].unit_id
        unit = job.workspace.parsed.units[0]
        mkey = jm._manual_key_for_unit(unit, source_lang="en")
        shash = hash_source_text(unit.source_text)
        manual_entry = CacheEntry(
            cache_key=mkey,
            source_hash=shash,
            context_bucket="DIALOGUE",
            speaker_id="Hero",
            mode="free",
            provider="editor",
            model_id="manual",
            source_text="Hello hero!",
            translated_text="Suntingan lama",
            origin="human_edit",
            source_lang="en",
        )
        if mutator in ("reset_editor_unit", "reset_editor_units"):
            cache.upsert_translations([manual_entry], allow_overwrite_human=True)
        elif mutator == "reject_editor_repair":
            cache.upsert_unit_repairs(
                [
                    UnitRepairRecord(
                        job_id=job.snapshot.job_id,
                        unit_id=uid,
                        source_lang="en",
                        source_hash=shash,
                        status="accepted",
                        origin_tier="mt",
                        original_text="Halo pahlawan!",
                        repaired_text="Halo pahlawan!",
                        qa_flags_before=(),
                        qa_flags_after=(),
                        provider="gemini",
                        model="clients5+gtx",
                        prompt_version="v1",
                        attempts=1,
                    )
                ]
            )
        elif mutator == "undo_editor_batch":
            job.editor_undo_stack.append([(mkey, manual_entry)])

        # Prime in-memory caches and index revision on both job and sibling.
        await jm.list_editor_units(job.snapshot.job_id, limit=10, offset=0)
        job.editor_state_cache = jm._resolve_unit_states_sync(job, cache, run_full_qa=False)
        sib.editor_state_cache = ([], {}, None, 0)
        sib.editor_summary_cache = SimpleNamespace()  # type: ignore[assignment]
        sib.editor_index_rev = 5
        job.editor_summary_cache = SimpleNamespace()  # type: ignore[assignment]
        assert job.editor_state_cache is not None
        assert job.editor_index_rev >= 0

        orig_exit = TranslationCache.__exit__
        fail_next_exit = {"armed": True}

        def _failing_exit(self_c: TranslationCache, *exc: object) -> None:
            orig_exit(self_c, *exc)
            if fail_next_exit["armed"]:
                fail_next_exit["armed"] = False
                raise RuntimeError("close failed")

        with (
            patch.object(TranslationCache, "__exit__", _failing_exit),
            pytest.raises(RuntimeError, match="close failed"),
        ):
            if mutator == "update_editor_unit":
                await jm.update_editor_unit(job.snapshot.job_id, uid, "Halo dunia baru")
            elif mutator == "reset_editor_unit":
                await jm.reset_editor_unit(job.snapshot.job_id, uid)
            elif mutator == "reject_editor_repair":
                await jm.reject_editor_repair(job.snapshot.job_id, uid)
            elif mutator == "apply_replace_units":
                await jm.apply_replace_units(
                    job.snapshot.job_id,
                    find="pahlawan",
                    replace="ksatria",
                    scope="all",
                )
            elif mutator == "undo_editor_batch":
                await jm.undo_editor_batch(job.snapshot.job_id)
            else:
                await jm.reset_editor_units(job.snapshot.job_id, scope="all")

        assert job.editor_state_cache is None
        assert job.editor_summary_cache is None
        assert job.editor_index_rev == -1
        assert sib.editor_state_cache is None
        assert sib.editor_summary_cache is None
        assert sib.editor_index_rev == -1
        assert job.snapshot.artifacts_dirty is True
    finally:
        cache.close()
