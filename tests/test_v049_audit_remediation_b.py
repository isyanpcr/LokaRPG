"""Targeted TDD regression tests for Wave 6B Audit Remediation (11 Codex + 3 Pytest + base)."""

from __future__ import annotations

import asyncio
import json
import subprocess
import time
from pathlib import Path

import pytest
from conftest import require_node
from pydantic import SecretStr

from lokarpg.core.models import (
    DatabaseTerms,
    FontInfo,
    GameStyleProfile,
    GlossaryTerm,
    JobSnapshot,
    LogicScanReport,
    ParsedProject,
    PluginFlags,
    ProjectProfile,
    ShieldedPayload,
    TextUnit,
    TranslationItem,
)
from lokarpg.core.qa import _QAContext, check_unit_qa, mask_single_quoted_spans
from lokarpg.core.shield import normalize_for_translation
from lokarpg.l10n.en_id.postedit import PostEditor
from lokarpg.translators.ai_client import AIProviderConfig
from lokarpg.translators.ai_translator import AITranslator, _PreparedItem
from lokarpg.translators.profiler import _parse_profiler_response
from lokarpg.web.job_manager import (
    _RESERVED_SUB_QUEUE,
    JobManager,
    _JobTelemetry,
    _ManagedJob,
    _sanitize_and_localize_event_text,
)

ROOT = Path(__file__).resolve().parent.parent
APP_JS = ROOT / "src" / "lokarpg" / "web" / "static" / "app.js"


def _make_parsed_project(
    tmp_path: Path,
    units: list[TextUnit],
    *,
    terms_by_table: dict[str, tuple[str, ...]] | None = None,
) -> ParsedProject:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    profile = ProjectProfile(
        project_root=tmp_path,
        app_root=tmp_path,
        data_dir=data_dir,
        engine="mv",
        game_title="Audit6B",
        plugins=PluginFlags(),
        font=FontInfo(family="GameFont", size=28),
        database=DatabaseTerms(terms_by_table=terms_by_table or {}),
    )
    return ParsedProject(profile=profile, units=units, logic_scan=LogicScanReport())


# ── Batch 1: #02, #10, #11, Pytest-1 ────────────────────────────────────────


def test_mask_single_quoted_spans_linear_on_repeated_open_alpha() -> None:
    """#02: repeated unclosed open quotes followed by ASCII alpha must stay strictly O(n)."""
    # Semantics preserved for curly/straight nested idioms and contractions.
    assert "roll" not in mask_single_quoted_spans("He likes \u2018Rock \u2018n\u2019 roll\u2019!")
    assert "kamu" in mask_single_quoted_spans("He likes 'Rock 'n' roll' and kamu.")
    assert "Rock 'n' roll" in mask_single_quoted_spans("Rock 'n' roll 'gue' dan aku")
    assert "Jum'at" in mask_single_quoted_spans("Hari Jum'at bersama O'Brien.")

    evil_straight = " 'a" * 2000
    t0 = time.monotonic()
    res_straight = mask_single_quoted_spans(evil_straight)
    elapsed_straight = time.monotonic() - t0
    assert res_straight == evil_straight
    assert elapsed_straight < 0.15, f"Expected linear time, got {elapsed_straight:.3f}s"

    evil_curly = " \u2018a" * 2000
    t1 = time.monotonic()
    res_curly = mask_single_quoted_spans(evil_curly)
    elapsed_curly = time.monotonic() - t1
    assert res_curly == evil_curly
    assert elapsed_curly < 0.15, f"Expected linear time, got {elapsed_curly:.3f}s"


def test_qa_context_nfkc_halfwidth_glossary_keep_and_translate() -> None:
    """#10: halfwidth katakana glossary entries must match fullwidth JP source via NFKC."""
    unit = TextUnit(
        unit_id="Map001.json::hw1",
        file_name="Map001.json",
        location="e1",
        bucket="DIALOGUE",
        speaker="Hero",
        source_text="ポーションを使う。",
    )
    tr_profile = GameStyleProfile(
        genre_and_tone="JRPG",
        glossary={
            "ﾎﾟｰｼｮﾝ": GlossaryTerm(target="Ramuan", mode="translate", category="Items"),
        },
    )
    tr_ctx = _QAContext((), style_profile=tr_profile, source_lang="ja")
    for ctx in (tr_ctx, None):
        tr_bad = check_unit_qa(
            unit,
            "Gunakan Obat.",
            style_profile=tr_profile,
            source_lang="ja",
            force_no_lingua=True,
            _qa_context=ctx,
        )
        assert any(iss.code == "qa_glossary_mismatch" for iss in tr_bad)

        tr_good = check_unit_qa(
            unit,
            "Gunakan Ramuan.",
            style_profile=tr_profile,
            source_lang="ja",
            force_no_lingua=True,
            _qa_context=ctx,
        )
        assert not any(iss.code == "qa_glossary_mismatch" for iss in tr_good)

    keep_profile = GameStyleProfile(
        genre_and_tone="JRPG",
        glossary={
            "ﾎﾟｰｼｮﾝ": GlossaryTerm(target="ﾎﾟｰｼｮﾝ", mode="keep", category="custom"),
        },
    )
    keep_ctx = _QAContext((), style_profile=keep_profile, source_lang="ja")
    for ctx in (keep_ctx, None):
        keep_bad = check_unit_qa(
            unit,
            "Gunakan Obat.",
            style_profile=keep_profile,
            source_lang="ja",
            force_no_lingua=True,
            _qa_context=ctx,
        )
        assert any(iss.code == "qa_glossary_mismatch" for iss in keep_bad)

        keep_good = check_unit_qa(
            unit,
            "Gunakan ポーション.",
            style_profile=keep_profile,
            source_lang="ja",
            force_no_lingua=True,
            _qa_context=ctx,
        )
        assert not any(iss.code == "qa_glossary_mismatch" for iss in keep_good)


def test_qa_ui_allowlist_respects_glossary_entry_buckets() -> None:
    """#11: glossary keep-entry scoped to CHOICE must not exempt UI_MENU from untranslated QA."""
    profile = GameStyleProfile(
        genre_and_tone="RPG",
        glossary={
            "Continue": GlossaryTerm(target="Continue", mode="keep", buckets=("CHOICE",)),
        },
    )
    ui_unit = TextUnit(
        unit_id="System.json::continue",
        file_name="System.json",
        location="terms.commands[1]",
        bucket="UI_MENU",
        speaker="NARRATOR",
        source_text="Continue",
    )
    choice_unit = TextUnit(
        unit_id="Map001.json::choice_continue",
        file_name="Map001.json",
        location="e1.c0",
        bucket="CHOICE",
        speaker="NARRATOR",
        source_text="Continue",
    )
    ui_issues = check_unit_qa(
        ui_unit,
        "Continue",
        style_profile=profile,
        source_lang="en",
        force_no_lingua=True,
    )
    assert any(iss.code == "qa_untranslated_exact" for iss in ui_issues)

    choice_issues = check_unit_qa(
        choice_unit,
        "Continue",
        style_profile=profile,
        source_lang="en",
        force_no_lingua=True,
    )
    assert not any(iss.code == "qa_untranslated_exact" for iss in choice_issues)


def test_profiler_preserves_kanji_split_actor_and_skips_generic_nickname(tmp_path: Path) -> None:
    """Pytest-1: kanji split component from DB actor stays keep; generic nickname is dropped."""
    parsed = _make_parsed_project(
        tmp_path,
        [
            TextUnit(
                unit_id="Actors.json::1:nickname",
                file_name="Actors.json",
                location="actors[1].nickname",
                bucket="UI_MENU",
                speaker="NARRATOR",
                source_text="勇者",
            ),
        ],
        terms_by_table={"Actors": ("アーク・蒼井", "太郎")},
    )
    raw = json.dumps({"genre_and_tone": "JRPG", "glossary": {}})
    profile = _parse_profiler_response(raw, parsed, source_lang="ja")
    assert profile.glossary["アーク・蒼井"].mode == "keep"
    assert profile.glossary["アーク"].mode == "translate"
    assert profile.glossary["アーク"].target == "Aaku"
    assert profile.glossary["蒼井"].mode == "keep"
    assert profile.glossary["蒼井"].confidence == "low"
    assert profile.glossary["太郎"].mode == "keep"
    assert "勇者" not in profile.glossary


# ── Batch 2: #08, #09, #20 ──────────────────────────────────────────────────


def test_postedit_non_hp_spaced_and_titlecase_hyphen_clitics_keep_hp_spaced() -> None:
    """#08: non-HP acronym clitics (spaced & title-case hyphen) glue tightly; HP stays spaced."""
    ed = PostEditor(default_register="santai")
    assert (
        ed.postedit(
            "MP ku, TP mu, EP mu, SP nya, EXP nya, NPC nya, KTP mu, dan MP-Ku!",
            bucket="DIALOGUE",
        )
        == "MPku, TPmu, EPmu, SPnya, EXPnya, NPCnya, KTPmu, dan MPku!"
    )
    assert (
        ed.postedit(
            "HP ku, HP mu, HP nya, HP-Ku, HP-MU, dan MP-KU!",
            bucket="DIALOGUE",
        )
        == "HP ku, HP mu, HP nya, HP ku, HP MU, dan MPKU!"
    )
    assert (
        ed.postedit("Semoga Tuhan-Nya dan TUHAN-Nya melindungi kita.", bucket="DIALOGUE")
        == "Semoga Tuhan-Nya dan TUHAN-Nya melindungi kita."
    )
    assert ed.postedit("AKU KU TIDAK MAU!", bucket="DIALOGUE") == "AKU KU TIDAK MAU!"


def test_ai_translator_clitic_cleanup_protects_t_tags_and_normalizes_hp_mp() -> None:
    """#09: AI post-unshield clitic pass preserves <Tn> terms like Raja-ku while fixing HP/MP."""
    cfg = AIProviderConfig(
        provider="gemini",
        model_id="gemini-2.5-flash",
        api_key=SecretStr("AIzaFakeAudit6BKey12345"),
    )
    tr = AITranslator(cfg)
    item = TranslationItem(
        unit_id="Map001.json::clitic_t0",
        file_name="Map001.json",
        bucket="DIALOGUE",
        speaker="Hero",
        source_text="Meet Raja-ku, check your HP and MP!",
        protected_terms=("Raja-ku",),
    )
    norm_state = normalize_for_translation(item.source_text, bucket=item.bucket)
    prep = _PreparedItem(index=0, item=item, state=norm_state, protected_terms=("Raja-ku",))
    payload = ShieldedPayload(
        mode="ai",
        masked_text="Temui <T0>, cek <T1>-mu, <T2> mu, dan <T2>-Ku!",
        inline_map={"<T0>": "Raja-ku", "<T1>": "HP", "<T2>": "MP"},
        normalization=norm_state,
    )
    cand, _, refused, err, _, issues = tr._postprocess_candidate_output(
        prep,
        payload,
        "Temui <T0>, cek <T1>-mu, <T2> mu, dan <T2>-Ku!",
        ("Raja-ku",),
        fmt="json_schema",
    )
    assert not refused
    assert err is None
    assert not issues
    assert cand == "Temui Raja-ku, cek HP mu, MPmu, dan MPku!"


def test_postedit_lord_honorific_handles_multi_space_compounds() -> None:
    """#20: Frost  Lord! / Demon   Lord! / Oh,  Lord! must not turn into Tuan."""
    ed = PostEditor(default_register="santai")
    assert ed.postedit("Frost  Lord!", bucket="DIALOGUE") == "Frost Lord!"
    assert ed.postedit("Demon   Lord!", bucket="DIALOGUE") == "Demon Lord!"
    assert ed.postedit("Oh,  Lord!", bucket="DIALOGUE") == "Oh, Lord!"
    assert ed.postedit("Oh  my  Lord!", bucket="DIALOGUE") == "Oh my Lord!"
    assert ed.postedit("Lord Arthur!", bucket="DIALOGUE") == "Tuan Arthur!"


# ── Batch 3: #07, #18, #19, #22 ─────────────────────────────────────────────


def _make_stub_web_job(job_id: str = "job-6b") -> _ManagedJob:
    snap = JobSnapshot(
        job_id=job_id,
        scan_id="scan-6b",
        mode="hybrid",
        provider="gemini",
        model_id="gemini-2.5-flash",
        status="running",
        total_units=100,
        completed_units=0,
    )
    return _ManagedJob(
        workspace=None,  # type: ignore[arg-type]
        snapshot=snap,
        mode="hybrid",
        provider="gemini",
        model_id="gemini-2.5-flash",
        register="santai",
        base_url=None,
        style_profile=None,
        artifact_dir=ROOT / ".tmp_6b_unused",
        telemetry=_JobTelemetry(),
    )


def test_sse_queue_overflow_coalesces_events_without_permanent_loss() -> None:
    """#07: >64 frame burst on a slow SSE consumer must never permanently drop events."""
    jm = JobManager(keepalive_interval=0.05)
    job = _make_stub_web_job("job-overflow")
    jm._jobs[job.snapshot.job_id] = job

    async def _run() -> None:
        it = jm.subscribe(job.snapshot.job_id).__aiter__()
        _, first_payload = await it.__anext__()
        assert json.loads(first_payload)["event_seq"] == 0

        # Burst 80 updates (exceeding 64-frame queue maxsize) while consumer is stalled.
        for i in range(1, 81):
            jm._append_job_event(job, f"Burst event #{i}", level="info")
            jm._update_snapshot(job, completed_units=i)

        seen_seqs: list[int] = []
        last_event_seq = 0
        while last_event_seq < 80:
            _, payload = await asyncio.wait_for(it.__anext__(), timeout=2.0)
            data = json.loads(payload)
            last_event_seq = data["event_seq"]
            seen_seqs.extend(ev["seq"] for ev in data["recent_events"])

        assert seen_seqs == list(range(1, 81))
        await it.aclose()

    asyncio.run(_run())


def test_sse_reserve_subscriber_after_seq_atomic_no_pre_subscribe_leak() -> None:
    """#19a: broadcasts between reserve_subscriber(after_seq) and subscribe() must not leak."""
    jm = JobManager(keepalive_interval=0.05)
    job = _make_stub_web_job("job-race")
    jm._jobs[job.snapshot.job_id] = job
    for i in range(1, 4):
        jm._append_job_event(job, f"Init #{i}")
    jm._update_snapshot(job, completed_units=3)

    async def _run() -> None:
        q = jm.reserve_subscriber(job.snapshot.job_id, after_seq=3)
        assert q is not None
        # Broadcasts arrive BEFORE subscribe() starts iterating.
        jm._append_job_event(job, "Mid #4")
        jm._update_snapshot(job, completed_units=4)
        jm._append_job_event(job, "Mid #5")
        jm._update_snapshot(job, completed_units=5)

        tok = _RESERVED_SUB_QUEUE.set(q)
        try:
            it = jm.subscribe(job.snapshot.job_id, after_seq=3).__aiter__()
            _, payload1 = await it.__anext__()
        finally:
            _RESERVED_SUB_QUEUE.reset(tok)

        data1 = json.loads(payload1)
        assert data1["completed_units"] == 5
        assert data1["event_seq"] == 5
        assert [ev["seq"] for ev in data1["recent_events"]] == [4, 5]

        # Next live update must NOT regress completed_units to 4 or replay seq 1..3.
        jm._append_job_event(job, "Live #6")
        jm._update_snapshot(job, completed_units=6)
        _, payload2 = await asyncio.wait_for(it.__anext__(), timeout=2.0)
        data2 = json.loads(payload2)
        assert data2["completed_units"] == 6
        assert [ev["seq"] for ev in data2["recent_events"]] == [6]
        await it.aclose()

    asyncio.run(_run())


def test_redact_unc_forward_slash_spaced_paths_and_snapshot_error() -> None:
    """#18: UNC, Win forward-slash, spaced dirs are redacted and snapshot.error is localized."""
    unc_msg = _sanitize_and_localize_event_text(
        r"Error reading \\fileserver\My Share\RPG Game\Map001.json: connection refused"
    )
    assert r"\\fileserver" not in unc_msg
    assert "My Share" not in unc_msg
    assert "[path-lokal]/Map001.json" in unc_msg
    assert "koneksi ditolak" in unc_msg.lower()

    fwd_msg = _sanitize_and_localize_event_text(
        "Request timed out at C:/Users/Pongo/My Game/www/data/CommonEvents.json"
    )
    assert "C:/Users/Pongo" not in fwd_msg
    assert "My Game" not in fwd_msg
    assert "[path-lokal]/CommonEvents.json" in fwd_msg
    assert "habis" in fwd_msg.lower()

    multi_msg = _sanitize_and_localize_event_text(
        r"Failed C:\Users\Pongo\My RPG Game\www\data\Map012.json "
        "and /home/alice/My Game/data/System.json"
    )
    assert "Pongo" not in multi_msg
    assert "alice" not in multi_msg
    assert "[path-lokal]/Map012.json" in multi_msg
    assert "[path-lokal]/System.json" in multi_msg

    jm = JobManager()
    job = _make_stub_web_job("job-err")
    jm._update_snapshot(
        job,
        status="failed",
        error=r"Request timed out reading \\srv\My Share\Game Dir\Map009.json",
    )
    assert job.snapshot.error is not None
    assert r"\\srv" not in job.snapshot.error
    assert "[path-lokal]/Map009.json" in job.snapshot.error
    assert "habis" in job.snapshot.error.lower()

    paused_err = jm._format_pause_error(
        RuntimeError("Rate limit exceeded on C:/Users/Pongo/My Game/Map002.json"),
        "rate_limit",
    )
    assert paused_err is not None
    assert "Pongo" not in paused_err
    assert "[path-lokal]/Map002.json" in paused_err
    assert "batas" in paused_err.lower()


@pytest.mark.node
def test_web_js_attach_job_rechecks_editor_guard_and_prunes_stale_warn_error_dom() -> None:
    """#19b + #22 + #07 client: attachJob rechecks guard post-fetch; warn_error prunes stale DOM."""
    node_bin = require_node()
    node_script = r"""
const fs = require("fs");
const assert = require("assert");
const appSrc = fs.readFileSync(process.argv[1], "utf8");

// CSP check: no inline .style. mutations introduced.
assert(!/\.style\./.test(appSrc), "app.js must remain CSP-clean without .style. mutations");

// #19b structural check: guardEditor passed by auto callers and checked inside attachJob.
assert(appSrc.includes("guardEditor"), "attachJob must support guardEditor re-check after fetch");
const attachStart = appSrc.indexOf("async function attachJob(");
const attachEnd = appSrc.indexOf("async function resyncActiveJobFromServer(");
assert(attachStart !== -1 && attachEnd > attachStart);
const attachBody = appSrc.slice(attachStart, attachEnd);
assert(
  attachBody.includes("hasActiveEditorGuardState()"),
  "attachJob must re-check hasActiveEditorGuardState() after async fetch"
);
const firstAwait = attachBody.indexOf("await apiFetch");
const firstGuard = attachBody.indexOf("hasActiveEditorGuardState()");
const firstStateMut = attachBody.indexOf("state.jobId = snap.job_id");
assert(firstGuard > firstAwait, "editor guard check must happen after fetch resolves");
assert(firstGuard < firstStateMut, "editor guard check must happen before mutating state.jobId");

// #22 + #07 functional DOM test by extracting event helpers from app.js.
const startMark = "  const renderedEventState = {";
const endMark = "  function applyEventFilter(";
const sIdx = appSrc.indexOf(startMark);
const eIdx = appSrc.indexOf(endMark);
assert(sIdx !== -1 && eIdx > sIdx);
const helpersSrc = appSrc.slice(sIdx, eIdx);

class MockEl {
  constructor(tag) {
    this.tagName = tag;
    this.className = "";
    this.dataset = {};
    this.textContent = "";
    this.children = [];
  }
  get firstChild() { return this.children[0] || null; }
  append(...nodes) { this.children.push(...nodes); }
  appendChild(node) { this.children.push(node); return node; }
  removeChild(node) {
    const idx = this.children.indexOf(node);
    if (idx !== -1) this.children.splice(idx, 1);
    return node;
  }
  replaceChildren(...nodes) { this.children = [...nodes]; }
}

const document = { createElement: (tag) => new MockEl(tag) };
const state = {
  jobId: "j1",
  eventsLogJobId: null,
  eventsLog: [],
  lastEventSeq: 0,
  eventFilter: "warn_error",
};
const formatOffsetTimestamp = (s) => `${s || 0}s`;

const fn = new Function(
  "document", "state", "formatOffsetTimestamp",
  helpersSrc + "\nreturn { mergeJobEvents, getFilteredEvents, renderEventsIncremental };"
);
const { mergeJobEvents, getFilteredEvents, renderEventsIncremental } = fn(
  document, state, formatOffsetTimestamp
);

const listEl = new MockEl("ul");
mergeJobEvents({
  job_id: "j1",
  event_seq: 1,
  recent_events: [{ seq: 1, offset_seconds: 1, level: "warn", message: "Old warn" }],
});
renderEventsIncremental("live", listEl, getFilteredEvents());
assert.deepStrictEqual(listEl.children.map((n) => Number(n.dataset.seq)), [1]);

// Push 150 info events + 1 new warn (seq 2..152), evicting seq 1 from 150-item ring buffer.
const burst = [];
for (let s = 2; s <= 151; s++) {
  burst.push({ seq: s, offset_seconds: s, level: "info", message: `Info ${s}` });
}
burst.push({ seq: 152, offset_seconds: 152, level: "warn", message: "New warn" });
mergeJobEvents({ job_id: "j1", event_seq: 152, recent_events: burst });
const filtered = getFilteredEvents();
renderEventsIncremental("live", listEl, filtered);
assert.deepStrictEqual(filtered.map((e) => e.seq), [152]);
assert.deepStrictEqual(
  listEl.children.map((n) => Number(n.dataset.seq)),
  [152],
  "DOM under warn_error filter must prune evicted seq=1 to match Salin Log"
);

// #07 client-side gap safety: empty incoming must not jump lastEventSeq past unreceived events.
mergeJobEvents({ job_id: "j1", event_seq: 200, recent_events: [] });
assert.strictEqual(state.lastEventSeq, 152, "lastEventSeq must not skip unreceived event seqs");
"""
    proc = subprocess.run(
        [node_bin, "-e", node_script, str(APP_JS)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"Node check failed:\n{proc.stdout}\n{proc.stderr}"


# ── Batch 4: #23, Non-fatal gather_or_cancel ────────────────────────────────


def test_benchmark_v2_metadata_aligns_no_lingua_and_dataset_version(
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    """#23: --no-lingua, lingua_enabled, force_no_lingua, and dataset_version stay aligned."""
    import inspect
    import shutil
    import sys

    import pytest

    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from benchmarks import export_judge_pack, run_lokabench_lite, run_real_tools_benchmark

    mp = monkeypatch
    assert isinstance(mp, pytest.MonkeyPatch)

    # 1. export_blind_judge_pack propagates actual dataset_version & no_lingua.
    mini_mv_ds = [
        {
            "id": "bm_001",
            "category": "dialogue",
            "bucket": "DIALOGUE",
            "speaker": "Hero",
            "source_en": "Hello!",
            "reference_id": "Halo!",
            "has_face": False,
        }
    ]
    _, key_data = export_judge_pack.export_blind_judge_pack(
        dataset=mini_mv_ds,
        tool_outputs={"lokarpg_v030_free": {"bm_001": "Halo!"}},
        output_dir=tmp_path / "judge_live",
        count=1,
        dataset_version="custom_mv_v2.json",
        no_lingua=False,
    )
    assert key_data["dataset_version"] == "custom_mv_v2.json"
    assert key_data["lingua_enabled"] is True
    assert key_data["qa_mode"] == "full_with_lingua"

    # 2. run_lokabench_lite CLI honors --no-lingua instead of hardcoding True.
    lite_ds_path = tmp_path / "custom_lite.json"
    lite_ds_path.write_text(
        json.dumps(
            [
                {
                    "id": "lb_01",
                    "source_lang": "en",
                    "category": "dialogue",
                    "bucket": "DIALOGUE",
                    "speaker": "Hero",
                    "register": "santai",
                    "source_text": "Hello!",
                    "reference_id": "Halo!",
                }
            ]
        ),
        encoding="utf-8",
    )
    preds_path = tmp_path / "preds.json"
    preds_path.write_text(json.dumps({"lb_01": "Halo!"}), encoding="utf-8")

    out_with_lingua = tmp_path / "lite_with_lingua.json"
    assert (
        run_lokabench_lite.main(
            [
                "--dataset",
                str(lite_ds_path),
                "--predictions",
                str(preds_path),
                "--out",
                str(out_with_lingua),
            ]
        )
        == 0
    )
    rep_with = json.loads(out_with_lingua.read_text(encoding="utf-8"))
    assert rep_with["dataset_version"] == "custom_lite.json"
    assert rep_with["lingua_enabled"] is True
    assert rep_with["qa_mode"] == "full_with_lingua"

    out_no_lingua = tmp_path / "lite_no_lingua.json"
    assert (
        run_lokabench_lite.main(
            [
                "--dataset",
                str(lite_ds_path),
                "--predictions",
                str(preds_path),
                "--out",
                str(out_no_lingua),
                "--no-lingua",
            ]
        )
        == 0
    )
    rep_no = json.loads(out_no_lingua.read_text(encoding="utf-8"))
    assert rep_no["lingua_enabled"] is False
    assert rep_no["qa_mode"] == "deterministic_no_lingua"

    # 3. run_real_tools_benchmark propagates force_no_lingua & dataset_version end-to-end.
    sig = inspect.signature(run_real_tools_benchmark.evaluate_game_folder)
    assert "force_no_lingua" in sig.parameters

    custom_ds_path = tmp_path / "custom_dataset_en_id.json"
    shutil.copyfile(run_real_tools_benchmark.DEFAULT_DATASET_PATH, custom_ds_path)

    seen_force_flags: list[bool] = []

    async def _fake_run_mode(*args: object, **kwargs: object) -> tuple[float, dict[str, object]]:
        return 0.01, {"ai_requests": 0}

    def _fake_eval_folder(
        orig_dir: Path,
        work_dir: Path,
        ds: list[dict[str, object]],
        *,
        force_no_lingua: bool = True,
    ) -> tuple[dict[str, object], dict[str, str]]:
        seen_force_flags.append(force_no_lingua)
        metrics = {
            "coverage_pct": 100.0,
            "logic_safety_pct": 100.0,
            "escape_preservation_pct": 100.0,
            "layout_safety_pct": 100.0,
            "forbidden_free_pct": 100.0,
            "chrf": 80.0,
            "logic_notes": [],
        }
        return metrics, {str(r["id"]): str(r["reference_id"]) for r in ds}

    mp.setattr(run_real_tools_benchmark, "_run_lokarpg_v030_mode", _fake_run_mode)
    mp.setattr(run_real_tools_benchmark, "evaluate_game_folder", _fake_eval_folder)

    out_live_no_lingua = tmp_path / "v030_no_lingua"
    rc = run_real_tools_benchmark.main(
        [
            "--v030",
            "--modes",
            "free",
            "--no-lingua",
            "--dataset",
            str(custom_ds_path),
            "--output-dir",
            str(out_live_no_lingua),
        ]
    )
    assert rc == 0
    assert seen_force_flags == [True]
    res_no = json.loads((out_live_no_lingua / "results.json").read_text(encoding="utf-8"))
    key_no = json.loads((out_live_no_lingua / "blind_judge_key.json").read_text(encoding="utf-8"))
    assert res_no["dataset_version"] == "custom_dataset_en_id.json"
    assert res_no["lingua_enabled"] is False
    assert res_no["qa_mode"] == "deterministic_no_lingua"
    assert key_no["dataset_version"] == "custom_dataset_en_id.json"
    assert key_no["lingua_enabled"] is False
    assert key_no["qa_mode"] == "deterministic_no_lingua"

    seen_force_flags.clear()
    out_live_with_lingua = tmp_path / "v030_with_lingua"
    rc2 = run_real_tools_benchmark.main(
        [
            "--v030",
            "--modes",
            "free",
            "--dataset",
            str(custom_ds_path),
            "--output-dir",
            str(out_live_with_lingua),
        ]
    )
    assert rc2 == 0
    assert seen_force_flags == [False]
    res_yes = json.loads((out_live_with_lingua / "results.json").read_text(encoding="utf-8"))
    key_yes = json.loads(
        (out_live_with_lingua / "blind_judge_key.json").read_text(encoding="utf-8")
    )
    assert res_yes["lingua_enabled"] is True
    assert res_yes["qa_mode"] == "full_with_lingua"
    assert key_yes["lingua_enabled"] is True
    assert key_yes["qa_mode"] == "full_with_lingua"


def test_gather_or_cancel_retrieves_done_exceptions_on_base_exception() -> None:
    """Non-fatal: gather_or_cancel must retrieve done task exceptions on failure/BaseException."""
    import gc

    import pytest

    from lokarpg.translators.base import gather_or_cancel

    class _CustomAbort(BaseException):
        pass

    loop_errors: list[dict[str, object]] = []

    async def _boom_first() -> str:
        await asyncio.sleep(0)
        raise _CustomAbort("abort 1")

    async def _boom_on_cancel() -> str:
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            raise _CustomAbort("abort 2") from None
        return "unreachable"

    def _make_loop() -> asyncio.AbstractEventLoop:
        lp = asyncio.new_event_loop()
        lp.set_exception_handler(lambda _lp, ctx: loop_errors.append(ctx))
        return lp

    with pytest.raises(_CustomAbort), asyncio.Runner(loop_factory=_make_loop) as runner:
        runner.run(gather_or_cancel([_boom_first(), _boom_on_cancel()]))
    gc.collect()
    assert loop_errors == []
