"""TDD remediation tests for LokaRPG v0.4.9 Wave 6C (Codex + Antigravity re-audit)."""

from __future__ import annotations

import inspect
import time
import tracemalloc

import pytest
from conftest import require_node

from lokarpg.core.shield import (
    _is_word_internal_apostrophe,
    strip_ruby_tags,
    tokenize_mv_escapes,
)
from lokarpg.core.validator import _extract_choice_directives, validate_translation

# ── Batch 1: #2 [C-03], #3 [C-12/C-13/AG-P1.1], #17 [AG-P3.4] ───────────────


def test_c03_js_template_unicode_jp_ident_preserved_and_validated() -> None:
    assert strip_ruby_tags('${技("{漢|か}")}と{勇者|ゆうしゃ}') == '${技("{漢|か}")}と勇者'
    assert strip_ruby_tags('＄｛技("{漢|か}")｝と｛勇者｜ゆうしゃ｝') == '＄｛技("{漢|か}")｝と勇者'
    assert strip_ruby_tags('$｛技("{漢|か}")｝と{勇者|ゆうしゃ}') == '$｛技("{漢|か}")｝と勇者'

    toks_jp = tokenize_mv_escapes('${技("{漢|か}")}')
    assert len(toks_jp) == 1
    assert toks_jp[0].kind == "ESCAPE_CORE"
    assert toks_jp[0].raw == '${技("{漢|か}")}'

    toks_num = tokenize_mv_escapes("${123}")
    assert len(toks_num) == 1
    assert toks_num[0].kind == "TEXT"

    assert (
        validate_translation(
            '効果 ${技("{漢|か}")}',
            'Efek ${技("{漢|か}")}',
            bucket="DIALOGUE",
            source_lang="ja",
        ).valid
        is True
    )
    assert (
        validate_translation(
            '効果 ${技("{漢|か}")}',
            "Efek",
            bucket="DIALOGUE",
            source_lang="ja",
        ).valid
        is False
    )
    assert (
        validate_translation(
            '効果 ＄｛技("{漢|か}")｝',
            "Efek",
            bucket="DIALOGUE",
            source_lang="ja",
        ).valid
        is False
    )


def test_c12_choice_directives_ignore_prose_quotes_outside_directives() -> None:
    cases = [
        ("Get 'em if(s[1])", "if(s[1])"),
        ("'Tis time en(s[2])", "en(s[2])"),
        ("Take someone else's sword if(s[1])", "if(s[1])"),
        ("Visit '90s club if(s[1])", "if(s[1])"),
        ('Buy 5" blade if(s[1])', "if(s[1])"),
        ("if(s[1] && a == 'x)y') ok", "if(s[1] && a == 'x)y')"),
    ]
    for sample, expected_raw in cases:
        assert _extract_choice_directives(sample) == {expected_raw: 1}, sample
        toks = tokenize_mv_escapes(sample)
        cond_toks = [t for t in toks if t.kind == "ESCAPE_CHOICE_COND"]
        assert [t.raw for t in cond_toks] == [expected_raw], sample

    assert (
        validate_translation(
            "Get 'em if(s[1])",
            "Tangkap mereka",
            bucket="CHOICE",
            source_lang="en",
        ).valid
        is False
    )
    assert (
        validate_translation(
            'Buy 5" blade if(s[1])',
            'Beli pedang 5" if(s[1])',
            bucket="CHOICE",
            source_lang="en",
        ).valid
        is True
    )


def test_c13_ag_p11_choice_directive_glued_nested_linear_time_and_memory() -> None:
    nested_glued = "xif(" * 4000 + "z" + ")" * 4000
    tracemalloc.start()
    t0 = time.perf_counter()
    try:
        extracted = _extract_choice_directives(nested_glued)
        toks = tokenize_mv_escapes(nested_glued)
        elapsed = time.perf_counter() - t0
        _, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert not extracted
    assert len(toks) == 1 and toks[0].kind == "TEXT"
    assert elapsed < 0.5, f"O(n^2) slowdown on nested glued if(: {elapsed:.3f}s"
    assert peak_bytes < 8 * 1024 * 1024, f"O(n^2) memory spike: {peak_bytes} bytes"

    unclosed_quotes = "if( 'a " * 2000 + "ok"
    t1 = time.perf_counter()
    assert not _extract_choice_directives(unclosed_quotes)
    toks_q = tokenize_mv_escapes(unclosed_quotes)
    assert len(toks_q) == 1 and toks_q[0].kind == "TEXT"
    assert (time.perf_counter() - t1) < 0.5


def test_ag_p34_word_internal_apostrophe_no_redundant_checks() -> None:
    assert _is_word_internal_apostrophe("Don't", 3) is True
    assert _is_word_internal_apostrophe("obj.a'b", 5) is False
    assert _is_word_internal_apostrophe("return'x'", 6) is False
    src = inspect.getsource(_is_word_internal_apostrophe)
    assert 'in (".", "_", "$")' not in src


# ── Batch 2: #1 [C-01], #7 [C-09/AG-P2.3], #12 [AG-P2.5], #16 [AG-P3.3] ─────


def test_c01_batch_resume_deterministic_when_tm_cache_grows(tmp_path) -> None:
    import asyncio
    import json
    import re

    import httpx
    from pydantic import SecretStr

    from lokarpg.core.cache import TranslationCache, build_cache_key, hash_source_text
    from lokarpg.core.models import CacheEntry, TranslationItem
    from lokarpg.core.shield import normalize_for_translation, shield_text
    from lokarpg.translators.ai_client import AIProviderConfig
    from lokarpg.translators.ai_translator import AITranslator, _PreparedItem

    cache = TranslationCache(tmp_path / "tm.sqlite")
    seen_posts: list[tuple[str, str]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST":
            body = json.loads(req.content.decode("utf-8"))
            req_entry = body["batch"]["inputConfig"]["requests"]["requests"][0]
            req_key = req_entry["metadata"]["key"]
            usr_text = req_entry["request"]["contents"][0]["parts"][0]["text"]
            seen_posts.append((req_key, usr_text))
            return httpx.Response(200, json={"name": "batches/tm-det-1"})
        payload = json.dumps(
            {"id": 0, "text": "Naga kuno menjaga gerbang kristal Avalon."},
            ensure_ascii=False,
        )
        return httpx.Response(
            200,
            json={
                "name": "batches/tm-det-1",
                "metadata": {"state": "JOB_STATE_SUCCEEDED"},
                "response": {
                    "inlinedResponses": {
                        "inlinedResponses": [
                            {
                                "metadata": {"key": seen_posts[0][0]},
                                "response": {
                                    "candidates": [{"content": {"parts": [{"text": payload}]}}]
                                },
                            }
                        ]
                    }
                },
            },
        )

    cfg = AIProviderConfig(
        provider="gemini",
        model_id="gemini-2.5-flash",
        api_key=SecretStr("k"),
        output_format="jsonl",
        use_batch_api=True,
    )
    items = [
        TranslationItem(
            unit_id="u_dragon",
            bucket="DIALOGUE",
            source_text="The ancient dragon guards the crystal gate of Avalon.",
        )
    ]

    try:
        tr1 = AITranslator(
            cfg,
            cache=cache,
            transport=httpx.MockTransport(handler),
            work_dir=tmp_path,
            job_id="job-tm-det",
            use_short_phrases=False,
        )
        res1 = asyncio.run(tr1.translate_batch(items))
        assert res1.results[0].translated_text == "Naga kuno menjaga gerbang kristal Avalon."
        assert len(seen_posts) == 1
        assert "<dynamic_tm>" not in seen_posts[0][1]

        # Flip manifest back to submitted AND simulate hybrid free-lane TM cache growth.
        manifest_path = next((tmp_path / "batch_states").glob("job-tm-det.gemini.*.json"))
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["status"] = "submitted"
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

        fuzzy_src = "The ancient dragon guards the crystal gate of Avalon!"
        cache_key = build_cache_key(
            "free", "google", "free", "v1", "g", "p", "s", "NARRATOR", "DIALOGUE", fuzzy_src
        )
        cache.upsert_translations(
            [
                CacheEntry(
                    cache_key=cache_key,
                    source_hash=hash_source_text(fuzzy_src),
                    source_text=fuzzy_src,
                    translated_text="Naga kuno menjaga gerbang kristal Avalon!",
                    context_bucket="DIALOGUE",
                    speaker_id="NARRATOR",
                    mode="free",
                    provider="google",
                    model_id="free",
                    origin="draft_mt",
                )
            ]
        )

        tr2 = AITranslator(
            cfg,
            cache=cache,
            transport=httpx.MockTransport(handler),
            work_dir=tmp_path,
            job_id="job-tm-det",
            use_short_phrases=False,
        )
        tr2._record_intra_job_tm(fuzzy_src, "Naga kuno menjaga gerbang kristal Avalon!")
        res2 = asyncio.run(tr2.translate_batch(items))
        assert res2.results[0].translated_text == "Naga kuno menjaga gerbang kristal Avalon."
        assert len(seen_posts) == 1, "Resume after TM growth must perform 0 new POSTs"

        # Non-batch _build_prompts keeps dynamic_tm_hints and fresh random nonces.
        prep = _PreparedItem(
            index=0,
            item=items[0],
            state=normalize_for_translation(items[0].source_text, bucket="DIALOGUE"),
        )
        pl = shield_text(prep.state.normalized_body, mode="ai", normalize=False)
        _, u_a = tr2._build_prompts(
            [prep],
            [pl],
            fmt="jsonl",
            prev_context=(),
            next_context=(),
            dynamic_tm_hints=[(fuzzy_src, "Naga kuno menjaga gerbang kristal Avalon!")],
        )
        _, u_b = tr2._build_prompts(
            [prep],
            [pl],
            fmt="jsonl",
            prev_context=(),
            next_context=(),
            dynamic_tm_hints=[(fuzzy_src, "Naga kuno menjaga gerbang kristal Avalon!")],
        )
        assert "<dynamic_tm>" in u_a
        ma = re.search(r"<untrusted_data_([0-9a-f]{16})>", u_a)
        mb = re.search(r"<untrusted_data_([0-9a-f]{16})>", u_b)
        assert ma is not None and mb is not None and ma.group(1) != mb.group(1)
    finally:
        cache.close()


def test_c09_ag_p23_ai_clitic_cleanup_preserves_js_template_exprs() -> None:
    from lokarpg.translators.ai_translator import _apply_ai_clitic_cleanups

    src = 'Gunakan ${fn("MP ku")} dan ${di-HP} serta ＄｛fn("MP ku")｝ untuk MP ku.'
    out = _apply_ai_clitic_cleanups(src, protected_values=(), has_deity_ctx=False)
    assert '${fn("MP ku")}' in out
    assert "${di-HP}" in out
    assert '＄｛fn("MP ku")｝' in out
    assert out.endswith("untuk MPku.")


def test_ag_p25_batch_reconcile_filters_dotted_job_id_and_uses_safe_cand(tmp_path) -> None:
    import asyncio
    import json

    import httpx
    from pydantic import SecretStr

    from lokarpg.translators.ai_client import AIProviderConfig
    from lokarpg.translators.batch_api import BatchJobItem, NativeBatchRunner

    state_dir = tmp_path / "batch_states"
    state_dir.mkdir(parents=True)
    # Foreign manifest matched by glob `job.1.gemini.*.json` because of dotted job_id.
    foreign_path = state_dir / "job.1.gemini.extra.aaaaaaaaaaaa.json"
    foreign_path.write_text(
        json.dumps(
            {
                "version": 2,
                "job_id": "job.1.gemini.extra",
                "provider": "gemini",
                "batch_job_id": "batches/foreign-running",
                "status": "submitted",
                "items_hash": "a" * 64,
                "model_id": "gemini-2.5-flash",
            }
        ),
        encoding="utf-8",
    )
    own_old_path = state_dir / "job.1.gemini.000000000000.json"
    own_old_path.write_text(
        json.dumps(
            {
                "version": 2,
                "job_id": "job.1",
                "provider": "gemini",
                "batch_job_id": "batches/own-failed",
                "status": "submitted",
                "items_hash": "0" * 64,
                "model_id": "gemini-2.5-flash",
            }
        ),
        encoding="utf-8",
    )

    polled: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET":
            polled.append(req.url.path)
            if req.url.path.endswith("/batches/foreign-running"):
                return httpx.Response(
                    200,
                    json={
                        "name": "batches/foreign-running",
                        "metadata": {"state": "JOB_STATE_RUNNING"},
                    },
                )
            if req.url.path.endswith("/batches/own-failed"):
                return httpx.Response(
                    200,
                    json={"name": "batches/own-failed", "metadata": {"state": "JOB_STATE_FAILED"}},
                )
            return httpx.Response(
                200,
                json={
                    "name": "batches/new-dotted",
                    "metadata": {"state": "JOB_STATE_SUCCEEDED"},
                    "response": {
                        "inlinedResponses": {
                            "inlinedResponses": [
                                {
                                    "metadata": {"key": "b-1111111111111111"},
                                    "response": {
                                        "candidates": [{"content": {"parts": [{"text": "ok"}]}}]
                                    },
                                }
                            ]
                        }
                    },
                },
            )
        if req.method == "POST":
            return httpx.Response(200, json={"name": "batches/new-dotted"})
        return httpx.Response(404)

    cfg = AIProviderConfig(provider="gemini", model_id="gemini-2.5-flash", api_key=SecretStr("k"))
    runner = NativeBatchRunner(
        cfg,
        transport=httpx.MockTransport(handler),
        work_dir=tmp_path,
        job_id="job.1",
        poll_interval_s=0.0,
    )
    items = [BatchJobItem(custom_id="b-1111111111111111", system_prompt="s", user_prompt="u")]
    out = asyncio.run(runner.run_batch_job(items))
    assert out == {"b-1111111111111111": "ok"}
    assert not any("foreign-running" in p for p in polled)
    assert any("own-failed" in p for p in polled)
    assert json.loads(foreign_path.read_text(encoding="utf-8"))["status"] == "submitted"
    assert json.loads(own_old_path.read_text(encoding="utf-8"))["status"] == "JOB_STATE_FAILED"

    src = inspect.getsource(NativeBatchRunner._reconcile_other_submitted_states)
    assert "self._save_state_at(cand_path" not in src


def test_ag_p33_jsonl_fmt_instr_mentions_loka_nl_within_prompt_budget() -> None:
    from lokarpg.core.models import TranslationItem
    from lokarpg.core.shield import normalize_for_translation, shield_text
    from lokarpg.translators.ai_client import AIProviderConfig
    from lokarpg.translators.ai_translator import AITranslator, _PreparedItem

    cfg = AIProviderConfig(provider="openai_compat", model_id="gpt-4o-mini")
    lengths: dict[tuple[str, str], int] = {}
    for lang in ("en", "ja"):
        tr = AITranslator(cfg, source_lang=lang)
        sample = "Hello!" if lang == "en" else "こんにちは！"
        item = TranslationItem(unit_id="u1", bucket="DIALOGUE", source_text=sample)
        prep = _PreparedItem(0, item, normalize_for_translation(sample, bucket="DIALOGUE"))
        pl = shield_text(prep.state.normalized_body, mode="ai", source_lang=lang)
        for fmt in ("json_schema", "jsonl"):
            sys_p, _ = tr._build_prompts([prep], [pl], fmt=fmt, prev_context=(), next_context=())
            lengths[(lang, fmt)] = len(sys_p)
            assert 3700 <= len(sys_p) <= 4200, f"{lang}/{fmt}={len(sys_p)}"
            if fmt == "jsonl":
                assert (
                    "Preserve <BR>/<LOKA_NL> line breaks ONLY if present in that item's input."
                    in sys_p
                )
    assert lengths[("ja", "json_schema")] <= lengths[("en", "json_schema")]
    assert lengths[("ja", "jsonl")] <= lengths[("en", "jsonl")]


# ── Batch 3: #4 [AG-P1.2], #6 [C-07/22], #10 [C-18/AG-P2.2], #15 [AG-P3.2] ──


def test_ag_p12_sse_broadcast_uses_captured_rev_and_closes_on_yielded_terminal() -> None:
    import asyncio
    import json
    from pathlib import Path

    from lokarpg.web.job_manager import JobManager, JobSnapshot, _JobTelemetry, _ManagedJob

    def _make_job(job_id: str) -> _ManagedJob:
        snap = JobSnapshot(
            job_id=job_id,
            scan_id="scan-6c",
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
            artifact_dir=Path(".tmp_6c_unused"),
            telemetry=_JobTelemetry(),
        )

    async def _run() -> None:
        jm = JobManager(keepalive_interval=5.0)
        job = _make_job("job-sse-race")
        jm._jobs[job.snapshot.job_id] = job

        # (A) _broadcast uses explicitly captured snapshot_rev instead of racing job.snapshot_rev.
        q_rev = jm.reserve_subscriber(job.snapshot.job_id)
        assert q_rev is not None
        job.snapshot_rev = 5
        snap_rev1 = job.snapshot.model_copy(update={"completed_units": 10})
        jm._broadcast(job, "snapshot", snap_rev1, snapshot_rev=1)
        ev_name, got_rev, _ = q_rev.get_nowait()
        assert ev_name == "snapshot" and got_rev == 1
        jm.release_subscriber(job.snapshot.job_id, q_rev)

        # (B) Closing stream must depend on yielded snap.status, not mutated job.snapshot.status.
        job.snapshot_rev = 1
        it = jm.subscribe(job.snapshot.job_id)
        ev0, p0 = await it.__anext__()
        assert ev0 == "snapshot" and json.loads(p0)["status"] == "running"

        snap_run = job.snapshot.model_copy(update={"completed_units": 25})
        snap_done = job.snapshot.model_copy(update={"status": "completed", "completed_units": 100})
        jm._broadcast(job, "snapshot", snap_run, snapshot_rev=2)
        # Simulate another thread flipping job.snapshot to terminal before pushing snap_done.
        job.snapshot_rev = 3
        job.snapshot = snap_done

        ev1, p1 = await it.__anext__()
        assert ev1 == "snapshot"
        assert json.loads(p1)["status"] == "running"
        assert json.loads(p1)["completed_units"] == 25

        # Stream must still be open to deliver snap_done, then terminate cleanly.
        jm._broadcast(job, "snapshot", snap_done, snapshot_rev=3)
        ev2, p2 = await it.__anext__()
        assert ev2 == "snapshot"
        assert json.loads(p2)["status"] == "completed"
        assert json.loads(p2)["completed_units"] == 100

        closed = False
        try:
            await asyncio.wait_for(it.__anext__(), timeout=0.5)
        except StopAsyncIteration:
            closed = True
        assert closed, "SSE stream must close cleanly after delivering terminal snapshot"

        # (C) Out-of-order stale frame queued behind terminal frame must not stall for keepalive.
        job2 = _make_job("job-sse-ooo")
        jm._jobs[job2.snapshot.job_id] = job2
        job2.snapshot_rev = 1
        it2 = jm.subscribe(job2.snapshot.job_id)
        await it2.__anext__()

        snap2_done = job2.snapshot.model_copy(
            update={"status": "completed", "completed_units": 100}
        )
        snap2_stale = job2.snapshot.model_copy(update={"status": "running", "completed_units": 50})
        job2.snapshot_rev = 3
        job2.snapshot = snap2_done
        jm._broadcast(job2, "snapshot", snap2_done, snapshot_rev=3)
        jm._broadcast(job2, "snapshot", snap2_stale, snapshot_rev=2)

        _, p_term = await it2.__anext__()
        assert json.loads(p_term)["status"] == "completed"
        t0 = time.perf_counter()
        closed2 = False
        try:
            await asyncio.wait_for(it2.__anext__(), timeout=0.5)
        except StopAsyncIteration:
            closed2 = True
        assert closed2 and (time.perf_counter() - t0) < 0.5

    asyncio.run(_run())


@pytest.mark.node
def test_c07_22_app_js_late_get_snapshot_merges_sorted_without_dropping_seq2() -> None:
    import subprocess
    from pathlib import Path

    node_bin = require_node()

    app_js = Path(__file__).resolve().parents[1] / "src" / "lokarpg" / "web" / "static" / "app.js"
    node_script = r"""
const fs = require("fs");
const assert = require("assert");
const appSrc = fs.readFileSync(process.argv[1], "utf8");

assert(!/\.style\./.test(appSrc), "app.js must remain CSP-clean");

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

const mkEvents = (from, to) => {
  const out = [];
  for (let s = from; s <= to; s++) {
    out.push({ seq: s, offset_seconds: s, level: "info", message: `ev-${s}` });
  }
  return out;
};

// Scenario A: buffer already at [2..151], late GET returns [1..150].
{
  const document = { createElement: (tag) => new MockEl(tag) };
  const state = {
    jobId: "j1",
    eventsLogJobId: null,
    eventsLog: [],
    lastEventSeq: 0,
    eventFilter: "all",
  };
  const fn = new Function(
    "document", "state", "formatOffsetTimestamp",
    helpersSrc + "\nreturn { mergeJobEvents, getFilteredEvents, renderEventsIncremental };"
  );
  const { mergeJobEvents } = fn(document, state, (s) => `${s || 0}s`);
  mergeJobEvents({ job_id: "j1", event_seq: 151, recent_events: mkEvents(2, 151) });
  mergeJobEvents({ job_id: "j1", event_seq: 150, recent_events: mkEvents(1, 150) });
  const seqs = state.eventsLog.map((e) => e.seq);
  assert.strictEqual(seqs.length, 150);
  assert.strictEqual(seqs[0], 2, `Expected seq[0]=2, got ${seqs[0]}`);
  const lastSeq = seqs[seqs.length - 1];
  assert.strictEqual(lastSeq, 151, `Expected last seq=151, got ${lastSeq}`);
  assert.deepStrictEqual(seqs, mkEvents(2, 151).map((e) => e.seq));
  assert.strictEqual(state.lastEventSeq, 151);
}

// Scenario B: SSE delivers [151] first, then late GET delivers [1..150].
{
  const document = { createElement: (tag) => new MockEl(tag) };
  const state = {
    jobId: "j2",
    eventsLogJobId: null,
    eventsLog: [],
    lastEventSeq: 0,
    eventFilter: "all",
  };
  const fn = new Function(
    "document", "state", "formatOffsetTimestamp",
    helpersSrc + "\nreturn { mergeJobEvents, getFilteredEvents, renderEventsIncremental };"
  );
  const { mergeJobEvents, getFilteredEvents, renderEventsIncremental } = fn(
    document, state, (s) => `${s || 0}s`
  );
  const listEl = new MockEl("ul");
  mergeJobEvents({ job_id: "j2", event_seq: 151, recent_events: mkEvents(151, 151) });
  renderEventsIncremental("live", listEl, getFilteredEvents());
  mergeJobEvents({ job_id: "j2", event_seq: 150, recent_events: mkEvents(1, 150) });
  renderEventsIncremental("live", listEl, getFilteredEvents());
  const expected = mkEvents(2, 151).map((e) => e.seq);
  assert.deepStrictEqual(state.eventsLog.map((e) => e.seq), expected);
  assert.deepStrictEqual(listEl.children.map((n) => Number(n.dataset.seq)), expected);
  assert.strictEqual(state.lastEventSeq, 151);
}
"""
    proc = subprocess.run(
        [node_bin, "-e", node_script, str(app_js)],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_c18_ag_p22_path_redaction_double_backslash_unc_fs_and_no_overmatch() -> None:
    from lokarpg.web.job_manager import _sanitize_and_localize_event_text

    fnf_win = str(
        FileNotFoundError(2, "No such file or directory", r"C:\Users\Alice\My Game\Map001.json")
    )
    red_fnf_win = _sanitize_and_localize_event_text(fnf_win)
    assert "Alice" not in red_fnf_win
    assert "My Game" not in red_fnf_win
    assert "[path-lokal]/Map001.json" in red_fnf_win

    fnf_unc = str(FileNotFoundError(2, "Missing", r"\\srv\My Share\Game\Map001.json"))
    red_fnf_unc = _sanitize_and_localize_event_text(fnf_unc)
    assert "srv" not in red_fnf_unc
    assert "My Share" not in red_fnf_unc
    assert "[path-lokal]/Map001.json" in red_fnf_unc

    unc_fs = _sanitize_and_localize_event_text(
        "Read error on //srv/My Share/RPG Game/Map001.json: timed out"
    )
    assert "srv" not in unc_fs
    assert "My Share" not in unc_fs
    assert "[path-lokal]/Map001.json" in unc_fs

    assert (
        _sanitize_and_localize_event_text(r"Gagal memuat C:\Users\Alice\Map001.json (2/5 gagal)")
        == "Gagal memuat [path-lokal]/Map001.json (2/5 gagal)"
    )
    assert (
        _sanitize_and_localize_event_text("Gagal memuat C:/Users/Alice/Map001.json (2/5 gagal)")
        == "Gagal memuat [path-lokal]/Map001.json (2/5 gagal)"
    )
    assert (
        _sanitize_and_localize_event_text("Gagal memuat /home/alice/Map001.json (2/5 gagal)")
        == "Gagal memuat [path-lokal]/Map001.json (2/5 gagal)"
    )
    assert (
        _sanitize_and_localize_event_text(r"C:\Program Files (x86)\My Game\Map001.json (2/5 gagal)")
        == "[path-lokal]/Map001.json (2/5 gagal)"
    )

    url_msg = _sanitize_and_localize_event_text("POST https://api.openai.com/v1/batches failed")
    assert "https://api.openai.com/v1/batches" in url_msg


def test_ag_p32_app_js_no_dead_pending_broadcast_reason() -> None:
    from pathlib import Path

    app_js = Path(__file__).resolve().parents[1] / "src" / "lokarpg" / "web" / "static" / "app.js"
    assert "pendingBroadcastReason" not in app_js.read_text(encoding="utf-8")


# ── Batch 4: #5 [C-05], #8 [C-10], #9 [AG-P2.1], #11 [AG-P2.4], #13 [C-20], #14 [AG-P3.1]


def test_c05_job_lock_acquire_cleanup_refuses_unlink_when_hardlinked(tmp_path) -> None:
    import os
    from unittest.mock import patch

    import pytest

    from lokarpg.core import cache as cache_mod
    from lokarpg.core.cache import WorkspaceJobLock

    lock = WorkspaceJobLock(tmp_path)
    alias = tmp_path / "hardlink_alias.txt"

    def _fail_after_hardlink(_fd: int, _payload: bytes) -> None:
        os.link(lock.lock_path, alias)
        raise OSError("simulated write failure")

    with (
        patch.object(cache_mod, "_write_lock_payload_fd", side_effect=_fail_after_hardlink),
        pytest.raises(OSError, match="simulated write failure"),
    ):
        lock.acquire()

    assert lock.lock_path.exists(), "Cleanup must NOT unlink .job.lock once st_nlink > 1"
    assert alias.exists()

    # Normal write failure without hardlink must still clean up the newly created lock file.
    clean_dir = tmp_path / "clean_case"
    clean_dir.mkdir()
    lock2 = WorkspaceJobLock(clean_dir)
    with (
        patch.object(cache_mod, "_write_lock_payload_fd", side_effect=OSError("boom")),
        pytest.raises(OSError, match="boom"),
    ):
        lock2.acquire()
    assert not lock2.lock_path.exists()


def test_c10_qa_glossary_nfkc_priority_fullwidth_compound_beats_halfwidth_subterm() -> None:
    from lokarpg.core.models import GameStyleProfile, GlossaryTerm, TextUnit
    from lokarpg.core.qa import _QAContext, check_unit_qa

    prof = GameStyleProfile(
        genre_and_tone="JRPG",
        glossary={
            "ﾄﾞﾗｺﾞﾝ": GlossaryTerm(target="Wyrm", mode="translate"),
            "ドラゴン剣": GlossaryTerm(target="Pedang Drakonis", mode="translate"),
        },
    )
    qa_ctx = _QAContext((), prof, source_lang="ja")
    unit = TextUnit(
        unit_id="u_dragon_sword",
        file_name="Map001.json",
        location="e1",
        bucket="DIALOGUE",
        source_text="ドラゴン剣を装備した。",
    )
    issues = check_unit_qa(
        unit,
        "Memasang Pedang Drakonis.",
        style_profile=prof,
        _qa_context=qa_ctx,
        source_lang="ja",
        force_no_lingua=True,
    )
    assert not any(i.code == "qa_glossary_mismatch" for i in issues), issues


def test_ag_p21_status_ui_label_not_flagged_untranslated_exact() -> None:
    from lokarpg.core.models import TextUnit
    from lokarpg.core.qa import _CANONICAL_EN_UI_LABELS_CF, check_unit_qa

    assert "status" not in _CANONICAL_EN_UI_LABELS_CF

    u_status = TextUnit(
        unit_id="System.json::status",
        file_name="System.json",
        location="terms.commands[5]",
        bucket="UI_MENU",
        speaker="NARRATOR",
        source_text="Status",
    )
    issues_status = check_unit_qa(u_status, "Status", source_lang="en", force_no_lingua=True)
    assert not any(i.code == "qa_untranslated_exact" for i in issues_status)

    u_attack = TextUnit(
        unit_id="System.json::attack",
        file_name="System.json",
        location="terms.commands[0]",
        bucket="UI_MENU",
        speaker="NARRATOR",
        source_text="Attack",
    )
    issues_attack = check_unit_qa(u_attack, "Attack", source_lang="en", force_no_lingua=True)
    assert any(i.code == "qa_untranslated_exact" for i in issues_attack)


def test_ag_p24_custom_rules_validates_regex_template_with_replace_group() -> None:
    import pytest

    from lokarpg.core.custom_rules import parse_custom_qa_rules_text

    bad_yaml = (
        "replacements:\n"
        '  - pattern: "(foo)"\n'
        '    replacement: "\\\\9"\n'
        "    regex: true\n"
        "    replace_group: 1\n"
    )
    with pytest.raises(ValueError, match="Invalid replacement template"):
        parse_custom_qa_rules_text(bad_yaml)

    good_yaml = (
        "replacements:\n"
        '  - pattern: "(foo)"\n'
        '    replacement: "bar"\n'
        "    regex: true\n"
        "    replace_group: 1\n"
    )
    rules = parse_custom_qa_rules_text(good_yaml)
    assert len(rules.replacements) == 1


def test_c20_postedit_not_preceded_by_protected_prefix_and_long_spaces() -> None:
    from lokarpg.l10n.en_id.postedit import PostEditor

    ed = PostEditor(default_register="santai")
    assert (
        ed.postedit("Frost  Lord!", bucket="DIALOGUE", protected_terms=("Frost",)) == "Frost Lord!"
    )
    assert ed.postedit("Frost" + " " * 60 + "Lord!", bucket="DIALOGUE") == "Frost Lord!"
    assert (
        ed.postedit("Frost" + " " * 60 + "Lord!", bucket="DIALOGUE", protected_terms=("Frost",))
        == "Frost Lord!"
    )
    assert (
        ed.postedit("Oh" + " " * 60 + "my" + " " * 60 + "Lord!", bucket="DIALOGUE") == "Oh my Lord!"
    )
    assert ed.postedit("Lord Arthur!", bucket="DIALOGUE") == "Tuan Arthur!"


def test_ag_p31_single_quoted_span_re_removed_from_qa() -> None:
    import lokarpg.core.qa as qa_mod

    assert not hasattr(qa_mod, "_SINGLE_QUOTED_SPAN_RE")


# ── Post-audit micro-fixes: #18 mixed sep/double-space paths & IndexError ───


def test_c18_path_redaction_mixed_separators_and_double_spaces() -> None:
    from lokarpg.web.job_manager import _sanitize_and_localize_event_text

    assert (
        _sanitize_and_localize_event_text(r"Failed C:\Users\Alice  Doe\Secret\Map.json")
        == "Failed [path-lokal]/Map.json"
    )
    assert (
        _sanitize_and_localize_event_text(r"Failed C:\Games/Alice/Secret/Map.json")
        == "Failed [path-lokal]/Map.json"
    )
    assert (
        _sanitize_and_localize_event_text(r"Failed \\srv\My  Share/Game\Map.json")
        == "Failed [path-lokal]/Map.json"
    )
    assert (
        _sanitize_and_localize_event_text(r"C:\Games/Alice/Map001.json (2/5 gagal)")
        == "[path-lokal]/Map001.json (2/5 gagal)"
    )
    assert (
        _sanitize_and_localize_event_text(r"C:\Program Files (x86)\My Game\Map001.json (2/5 gagal)")
        == "[path-lokal]/Map001.json (2/5 gagal)"
    )
    assert (
        _sanitize_and_localize_event_text("POST https://example.com/a/b failed")
        == "POST https://example.com/a/b failed"
    )


def test_ag_p24_custom_rules_missing_named_group_raises_value_error() -> None:
    import pytest

    from lokarpg.core.custom_rules import parse_custom_qa_rules_text

    bad_yaml_group = (
        "replacements:\n"
        '  - pattern: "(foo)"\n'
        '    replacement: "\\\\g<missing>"\n'
        "    regex: true\n"
        "    replace_group: 1\n"
    )
    with pytest.raises(ValueError, match="Invalid replacement template"):
        parse_custom_qa_rules_text(bad_yaml_group)

    bad_yaml_plain = (
        'replacements:\n  - pattern: "(foo)"\n    replacement: "\\\\g<missing>"\n    regex: true\n'
    )
    with pytest.raises(ValueError, match="Invalid replacement template"):
        parse_custom_qa_rules_text(bad_yaml_plain)
