"""Regression tests for v0.4.9 Wave 6D-2 audit remediation (Items 1-10)."""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from conftest import require_node

# ── Stage 1: Custom Rules & QA (Items 1-3) ──────────────────────────────────


def test_d2_custom_rules_validates_not_preceded_by_syntax_type_safety_and_limit() -> None:
    from lokarpg.core.custom_rules import (
        _MAX_REGEX_RULES_PER_FILE,
        parse_custom_qa_rules_text,
    )

    # Unbalanced / invalid regex syntax must fail with ValueError even when regex: false.
    for bad_pat in ("(", "[unclosed", ""):
        yaml_text = (
            "replacements:\n"
            '  - pattern: "foo"\n'
            '    replacement: "bar"\n'
            f'    not_preceded_by: "{bad_pat}"\n'
        )
        with pytest.raises(ValueError):
            parse_custom_qa_rules_text(yaml_text)

    # Catastrophic backtracking pattern must be rejected by _validate_regex_safety.
    redos_yaml = (
        'replacements:\n  - pattern: "foo"\n    replacement: "bar"\n    not_preceded_by: "(a+)+$"\n'
    )
    with pytest.raises(ValueError):
        parse_custom_qa_rules_text(redos_yaml)

    # Non-string not_preceded_by must be rejected (not coerced via str()).
    non_str_yaml = (
        'replacements:\n  - pattern: "foo"\n    replacement: "bar"\n    not_preceded_by: ["abc"]\n'
    )
    with pytest.raises((ValueError, TypeError)):
        parse_custom_qa_rules_text(non_str_yaml)

    # Must count against _MAX_REGEX_RULES_PER_FILE even when regex: false.
    entries = "\n".join(
        f'  - pattern: "foo{i}"\n    replacement: "bar{i}"\n    not_preceded_by: "baz{i} "'
        for i in range(_MAX_REGEX_RULES_PER_FILE + 1)
    )
    with pytest.raises(ValueError, match="maximum"):
        parse_custom_qa_rules_text(f"replacements:\n{entries}\n")

    # Valid safe not_preceded_by passes.
    ok_rules = parse_custom_qa_rules_text(
        'replacements:\n  - pattern: "Lord"\n    replacement: "Tuan"\n'
        '    not_preceded_by: "\\\\boh,?\\\\s+$"\n'
    )
    assert len(ok_rules.replacements) == 1


def test_d2_qa_protected_phrase_nfkc_and_single_vs_batch_parity() -> None:
    from lokarpg.core.models import GameStyleProfile, GlossaryTerm, TextUnit
    from lokarpg.core.qa import _ProtectedPhraseIndex, _QAContext, check_unit_qa

    # Halfwidth katakana and fullwidth ASCII protected phrases must mask cleanly in JA mode.
    assert "\uff8e\uff9f\uff70\uff7c\uff6e\uff9d" not in _ProtectedPhraseIndex(
        ["\uff8e\uff9f\uff70\uff7c\uff6e\uff9d"], source_lang="ja"
    ).mask("\uff8e\uff9f\uff70\uff7c\uff6e\uff9d\u3092\u4f7f\u3046")
    assert "\uff28\uff30" not in _ProtectedPhraseIndex(["\uff28\uff30"], source_lang="ja").mask(
        "\uff28\uff30\u304c\u6e1b\u3063\u305f"
    )
    assert "Wyrm" not in _ProtectedPhraseIndex(["\uff37\uff59\uff52\uff4d"], source_lang="ja").mask(
        "\uff37\uff59\uff52\uff4d\u3092\u5012\u3057\u305f"
    )

    # Keep-term in halfwidth katakana must not false-positive qa_script_leak.
    p1 = GameStyleProfile(
        genre_and_tone="JRPG",
        glossary={
            "\uff8e\uff9f\uff70\uff7c\uff6e\uff9d": GlossaryTerm(
                target="\uff8e\uff9f\uff70\uff7c\uff6e\uff9d",
                mode="keep",
                category="custom",
            )
        },
    )
    u1 = TextUnit(
        unit_id="u1",
        file_name="Map001.json",
        location="e1",
        bucket="DIALOGUE",
        source_text="\uff8e\uff9f\uff70\uff7c\uff6e\uff9d\u3092\u4f7f\u3046\u3002",
    )
    ctx1 = _QAContext((), p1, source_lang="ja")
    assert (
        check_unit_qa(
            u1,
            "Gunakan \uff8e\uff9f\uff70\uff7c\uff6e\uff9d.",
            style_profile=p1,
            _qa_context=ctx1,
            source_lang="ja",
            force_no_lingua=True,
        )
        == []
    )

    # Halfwidth keep-term shadowing translate subterm must not false-positive qa_glossary_mismatch.
    p2 = GameStyleProfile(
        genre_and_tone="JRPG",
        glossary={
            "\u8d85\u30dd\u30fc\u30b7\u30e7\u30f3": GlossaryTerm(
                target="\u8d85\u30dd\u30fc\u30b7\u30e7\u30f3",
                mode="keep",
                category="custom",
            ),
            "\u8d85": GlossaryTerm(target="Super", mode="translate"),
        },
    )
    u2 = TextUnit(
        unit_id="u2",
        file_name="Map001.json",
        location="e2",
        bucket="DIALOGUE",
        source_text="\u8d85\uff8e\uff9f\uff70\uff7c\uff6e\uff9d\u3092\u4f7f\u3046\u3002",
    )
    ctx2 = _QAContext((), p2, source_lang="ja")
    assert (
        check_unit_qa(
            u2,
            "Gunakan \u8d85\u30dd\u30fc\u30b7\u30e7\u30f3.",
            style_profile=p2,
            _qa_context=ctx2,
            source_lang="ja",
            force_no_lingua=True,
        )
        == []
    )

    # Batch _QAContext and single-unit check_unit_qa must agree on fullwidth targets (ＨＰ vs HP).
    p3 = GameStyleProfile(
        genre_and_tone="JRPG",
        glossary={"\u4f53\u529b": GlossaryTerm(target="\uff28\uff30", mode="translate")},
    )
    u3 = TextUnit(
        unit_id="u3",
        file_name="Map001.json",
        location="e3",
        bucket="DIALOGUE",
        source_text="\u4f53\u529b\u304c\u6e1b\u3063\u305f\u3002",
    )
    res_ctx = check_unit_qa(
        u3,
        "HP berkurang.",
        style_profile=p3,
        _qa_context=_QAContext((), p3, source_lang="ja"),
        source_lang="ja",
        force_no_lingua=True,
    )
    res_single = check_unit_qa(
        u3,
        "HP berkurang.",
        style_profile=p3,
        source_lang="ja",
        force_no_lingua=True,
    )
    assert res_ctx == []
    assert res_single == []


def test_d2_qa_linear_pronoun_mix_and_consumed_spans() -> None:
    from lokarpg.core.qa import _detect_pronoun_mix, split_match_jp

    t0 = time.perf_counter()
    assert _detect_pronoun_mix("\u201c" * 20000) is None
    assert _detect_pronoun_mix("\u300c" * 20000) is None
    assert time.perf_counter() - t0 < 0.5

    # Verify real quoted spans still get masked properly while unclosed quotes do not hide mix.
    assert _detect_pronoun_mix('Aku berkata "saya baik" kepada dia.') is None
    assert _detect_pronoun_mix("Aku berkata 「saya baik」 kepada dia.") is None
    assert _detect_pronoun_mix("Aku berkata saya baik.") is not None

    t1 = time.perf_counter()
    matched = split_match_jp(
        "\uff84\uff9e\uff97\uff7a\uff9e\uff9d " * 3000, ["\u30c9\u30e9\u30b4\u30f3", "\u30c9\u30e9"]
    )
    assert time.perf_counter() - t1 < 0.5
    assert matched == ["\u30c9\u30e9\u30b4\u30f3"]


# ── Stage 2: PostEdit, AI Translator, Profiler & Benchmarks (Items 4-6) ─────


def test_d2_postedit_clitic_idempotency_non_hp_acronyms_hash_and_oh_my_lord() -> None:
    from lokarpg.core.models import GameStyleProfile, PronounRule
    from lokarpg.l10n.en_id.postedit import PostEditor, build_free_style_guide_hash
    from lokarpg.translators.ai_translator import _apply_ai_clitic_cleanups

    ed = PostEditor(default_register="santai")

    # 4a. 1-pass idempotency for HPnyanya / di-HPnyanya in PostEditor and AI clitic cleanup.
    assert ed.postedit("HPnyanya") == "HP nya"
    assert ed.postedit("di-HPnyanya") == "di HP nya"
    assert _apply_ai_clitic_cleanups("HPnyanya", protected_values=(), has_deity_ctx=False) == (
        "HP nya"
    )
    assert _apply_ai_clitic_cleanups("di-HPnyanya", protected_values=(), has_deity_ctx=False) == (
        "di HP nya"
    )

    # 4b. Non-HP acronyms normalized even in protected_terms, non-acronyms stay protected.
    assert ed.postedit("NPC-nya NPC nya KTP-mu", protected_terms=("NPC", "KTP")) == (
        "NPCnya NPCnya KTPmu"
    )
    assert ed.postedit("Raja-ku", protected_terms=("Raja",)) == "Raja-ku"

    # 4c. build_free_style_guide_hash preserves default hash and varies on tier & pronoun_matrix.
    p0 = GameStyleProfile(genre_and_tone="Fantasy")
    base_hash = build_free_style_guide_hash("santai", p0)
    assert base_hash == build_free_style_guide_hash("santai", None)

    p1 = GameStyleProfile(genre_and_tone="Fantasy", default_casualness_tier="tier_1_sopan_santai")
    assert build_free_style_guide_hash("santai", p1) != base_hash

    p2 = GameStyleProfile(
        genre_and_tone="Fantasy",
        pronoun_matrix={
            "Alice": PronounRule(
                self_pronoun="saya", other_pronoun="Anda", voice_archetype="noble_formal"
            )
        },
    )
    assert build_free_style_guide_hash("santai", p2) != base_hash

    # 4d. "Oh, my Lord!" must not turn into "Oh, my Tuan!".
    assert ed.postedit("Oh, my Lord!", bucket="DIALOGUE") == "Oh, my Lord!"


def test_d2_profiler_blocks_generic_1kanji_npc_furigana_and_keeps_katakana_honorific_nickname() -> (
    None
):
    from pathlib import Path

    from lokarpg.core.models import (
        DatabaseTerms,
        FontInfo,
        LogicScanReport,
        ParsedProject,
        PluginFlags,
        ProjectProfile,
        TextUnit,
    )
    from lokarpg.translators.profiler import _parse_profiler_response

    parsed = ParsedProject(
        profile=ProjectProfile(
            project_root=Path("."),
            app_root=Path("."),
            data_dir=Path("data"),
            engine="mv",
            game_title="T",
            plugins=PluginFlags(),
            font=FontInfo(),
            database=DatabaseTerms(terms_by_table={"Actors": ("\u51db",)}),
        ),
        units=(
            TextUnit(
                unit_id="u0",
                file_name="Actors.json",
                location="Actors[1].nickname",
                bucket="UI_MENU",
                source_text="\u30a2\u30ea\u30b9\u3055\u3093",
            ),
            TextUnit(
                unit_id="u1",
                file_name="Map001.json",
                location="e1",
                bucket="DIALOGUE",
                speaker="\u738b",
                source_text="\u738b\uff08\u304a\u3046\u3055\u307e\uff09\u306e\u547d\u4ee4\u3060\uff01",
            ),
            TextUnit(
                unit_id="u2",
                file_name="Map001.json",
                location="e2",
                bucket="DIALOGUE",
                speaker="\u7537",
                source_text="\u7537\uff08\u304a\u3068\u3053\uff09\u306e\u7d04\u675f\u3060\uff01",
            ),
            TextUnit(
                unit_id="u3",
                file_name="Map001.json",
                location="e3",
                bucket="DIALOGUE",
                speaker="\u5973",
                source_text="\u3042\u306e\u5973\uff08\u305f\u3076\u3093\uff09\u304c\u72af\u4eba\u3060\u3002",
            ),
            TextUnit(
                unit_id="u4",
                file_name="Map001.json",
                location="e4",
                bucket="DIALOGUE",
                speaker="\u51db",
                source_text="\u51db\uff08\u308a\u3093\uff09\u304c\u5fae\u7b11\u3093\u3060\u3002",
            ),
        ),
        logic_scan=LogicScanReport(),
    )
    prof = _parse_profiler_response(
        '{"genre_and_tone":"JRPG","glossary":{}}', parsed, source_lang="ja"
    )
    assert "\u738b" not in prof.glossary
    assert "\u7537" not in prof.glossary
    assert "\u5973" not in prof.glossary
    assert prof.glossary["\u51db"].target == "Rin"
    assert "\u30a2\u30ea\u30b9" in prof.glossary
    assert prof.glossary["\u30a2\u30ea\u30b9"].target == "Arisu"


def test_d2_benchmarks_v2_policy_consistency_and_offline_propagation(tmp_path: Path) -> None:
    import asyncio
    import json
    import sys
    from pathlib import Path as _Path
    from unittest.mock import AsyncMock, patch

    repo_root = _Path(__file__).resolve().parents[1]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))

    from benchmarks import export_judge_pack, run_real_tools_benchmark

    # 6a. _load_stored_competitor_rows normalizes raw_google layout_safety_pct to None.
    rows = run_real_tools_benchmark._load_stored_competitor_rows(
        repo_root / "benchmarks" / "results.json"
    )
    raw_google_rows = [r for r in rows if r.get("key") == "raw_google"]
    assert raw_google_rows
    assert raw_google_rows[0]["metrics"]["layout_safety_pct"] is None

    # 6b. benchmarks/REPORT.md aligns Raw Gemini & Raw Google Layout 4-Line cells with N/A policy.
    report_lines = (repo_root / "benchmarks" / "REPORT.md").read_text(encoding="utf-8").splitlines()
    raw_gem_line = next(ln for ln in report_lines if ln.startswith("| Raw Gemini"))
    raw_goo_line = next(ln for ln in report_lines if ln.startswith("| Raw Google Translate"))
    assert "27.5%" not in raw_gem_line and "N/A (`text-only`)" in raw_gem_line
    assert "30.0%" not in raw_goo_line and "N/A (`text-only`)" in raw_goo_line

    # 6c. export_judge_pack._run_standalone forwards offline=offline to _run_lokarpg.
    ds_file = tmp_path / "ds.json"
    ds_file.write_text(
        json.dumps(
            [{"id": "1", "bucket": "DIALOGUE", "source_en": "Hello", "reference_id": "Halo"}]
        ),
        encoding="utf-8",
    )
    seen_kwargs: dict[str, object] = {}

    async def _fake_loka(_dataset: object, _parsed: object, **kwargs: object) -> tuple[object, ...]:
        seen_kwargs.update(kwargs)
        return ({}, 0.0, {}, {})

    with (
        patch.object(export_judge_pack, "_build_benchmark_project", return_value=object()),
        patch.object(export_judge_pack, "_create_offline_transport", return_value=object()),
        patch.object(export_judge_pack, "_run_raw_google", new=AsyncMock(return_value=({}, 0.0))),
        patch.object(export_judge_pack, "_run_lokarpg", side_effect=_fake_loka),
    ):
        asyncio.run(export_judge_pack._run_standalone(ds_file, offline=True))
    assert seen_kwargs.get("offline") is True


# ── Stage 3: Web Backend Path Redaction & SSE (Items 7-8) ───────────────────


def test_d2_path_redaction_non_overgreedy_and_linear() -> None:
    from lokarpg.web.job_manager import _sanitize_and_localize_event_text

    # 7a. Overgreedy prose after path must NOT be swallowed by later '/'.
    assert (
        _sanitize_and_localize_event_text(
            r"Error reading C:\Users\Pongo\Map001.json on attempt 1/3 failed"
        )
        == "Error reading [path-lokal]/Map001.json on attempt 1/3 failed"
    )
    assert (
        _sanitize_and_localize_event_text(
            r"Error reading C:\Users\Pongo\Map001.json; fallback AI/Gratis"
        )
        == "Error reading [path-lokal]/Map001.json; fallback AI/Gratis"
    )
    assert (
        _sanitize_and_localize_event_text(
            "Error reading /home/alice/Map001.json on attempt 1/3 failed"
        )
        == "Error reading [path-lokal]/Map001.json on attempt 1/3 failed"
    )

    # 7b. Apostrophes and nested parentheses inside folder names.
    res_apos = _sanitize_and_localize_event_text(r"Read C:\Users\O'Neil\Secret\Map.json failed")
    assert "O'Neil" not in res_apos and "Secret" not in res_apos
    assert res_apos == "Read [path-lokal]/Map.json failed"

    res_nested = _sanitize_and_localize_event_text(
        r"Read C:\Games\RPG (EN (US))\Secret\Map.json (2/5 gagal)"
    )
    assert "Secret" not in res_nested and "US" not in res_nested
    assert res_nested == "Read [path-lokal]/Map.json (2/5 gagal)"

    # 7c. file:// URIs, macOS /private/* & /Volumes, Linux /root, C:\\, trailing slash.
    for sample, forbidden, expected_tail in [
        ("file://fileserver/share/secret/Map001.json", "fileserver", "[path-lokal]/Map001.json"),
        ("file://localhost/home/alice/secret/Map001.json", "alice", "[path-lokal]/Map001.json"),
        (
            "/private/var/folders/ab/cd1234/T/lokarpg/Map001.json",
            "cd1234",
            "[path-lokal]/Map001.json",
        ),
        ("/private/tmp/lokarpg/Map001.json", "/private/tmp", "[path-lokal]/Map001.json"),
        ("/Volumes/MyPassport/RPG/Map001.json", "MyPassport", "[path-lokal]/Map001.json"),
        ("/root/games/rpg/Map001.json", "/root", "[path-lokal]/Map001.json"),
    ]:
        out = _sanitize_and_localize_event_text(sample)
        assert forbidden not in out, f"{sample!r} -> {out!r}"
        assert out == expected_tail, f"{sample!r} -> {out!r}"

    out_json_win = _sanitize_and_localize_event_text(r"C:\\Users\\Pongo\\Game\\Map001.json")
    assert out_json_win == "[path-lokal]/Map001.json"

    out_trail = _sanitize_and_localize_event_text(r"C:\Users\Pongo\My Game\ failed")
    assert "Pongo" not in out_trail and "My Game" not in out_trail
    assert out_trail == "[path-lokal]/ failed"

    # 7d. HTTPS URLs remain untouched; linear runtime on adversarial spaced path strings.
    url_msg = "POST https://api.openai.com/v1/batches failed"
    assert _sanitize_and_localize_event_text(url_msg) == url_msg

    t0 = time.perf_counter()
    _sanitize_and_localize_event_text(r"C:\a " * 3000 + "Map.json")
    _sanitize_and_localize_event_text("/home/a " * 3000 + "Map.json")
    assert time.perf_counter() - t0 < 0.3


def test_d2_sse_subscribe_after_seq_ahead_resyncs_and_delivers_future_events() -> None:
    import asyncio
    import json
    from pathlib import Path

    from lokarpg.core.models import JobSnapshot
    from lokarpg.web.job_manager import JobManager, _JobTelemetry, _ManagedJob

    async def _run() -> None:
        jm = JobManager()
        snap = JobSnapshot(
            job_id="job-seq-ahead",
            scan_id="scan-1",
            mode="free",
            provider="google_free",
            model_id="clients5",
            status="running",
            total_units=10,
            completed_units=1,
        )
        job = _ManagedJob(
            workspace=None,  # type: ignore[arg-type]
            snapshot=snap,
            mode="free",
            provider="google_free",
            model_id="clients5",
            register="santai",
            base_url=None,
            style_profile=None,
            artifact_dir=Path("."),
            telemetry=_JobTelemetry(),
        )
        jm._jobs["job-seq-ahead"] = job
        jm._append_job_event(job, "Event satu", level="info")
        jm._append_job_event(job, "Event dua", level="info")
        assert job.snapshot.event_seq == 2

        sub = jm.subscribe("job-seq-ahead", after_seq=10).__aiter__()
        ev0_name, ev0_raw = await sub.__anext__()
        assert ev0_name == "snapshot"
        ev0 = json.loads(ev0_raw)
        assert ev0["event_seq"] == 2
        assert [e["seq"] for e in ev0["recent_events"]] == [1, 2]

        jm._append_job_event(job, "Event tiga", level="warn")
        jm._update_snapshot(job, completed_units=2)
        ev1_name, ev1_raw = await sub.__anext__()
        assert ev1_name == "snapshot"
        ev1 = json.loads(ev1_raw)
        assert ev1["event_seq"] == 3
        assert [e["seq"] for e in ev1["recent_events"]] == [3]

        jm._append_job_event(job, "Event empat", level="error")
        jm._update_snapshot(job, status="completed")
        ev2_name, ev2_raw = await sub.__anext__()
        assert ev2_name == "snapshot"
        ev2 = json.loads(ev2_raw)
        assert ev2["event_seq"] == 4
        assert [e["seq"] for e in ev2["recent_events"]] == [4]

        await sub.aclose()

    asyncio.run(_run())


# ── Stage 4: Web Frontend app.js (Items 9-10) ───────────────────────────────


@pytest.mark.node
def test_d2_web_app_js_sse_monotonicity_bc_editor_ollama_409_log_copy_and_csp() -> None:
    import re
    import subprocess
    from pathlib import Path

    node_bin = require_node()

    root = Path(__file__).resolve().parents[1]
    app_js = root / "src" / "lokarpg" / "web" / "static" / "app.js"
    src = app_js.read_text(encoding="utf-8")

    # Strict CSP hygiene: no inline .style., innerHTML, outerHTML, or insertAdjacentHTML.
    assert ".style." not in src
    assert re.search(r"\b(?:innerHTML|outerHTML|insertAdjacentHTML)\b", src) is None

    node_script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");
const appPath = process.argv[1];
const appSrc = fs.readFileSync(appPath, "utf8");

function makeEl(id, tag = "div") {
  const classes = new Set();
  const attrs = {};
  const listeners = {};
  const el = {
    id,
    tagName: tag.toUpperCase(),
    value: "",
    checked: false,
    disabled: false,
    textContent: "",
    dataset: {},
    children: [],
    options: [],
    parentNode: null,
    get firstChild() { return this.children[0] || null; },
    get nextSibling() { return null; },
    classList: {
      add(...c) { c.forEach((x) => classes.add(x)); },
      remove(...c) { c.forEach((x) => classes.delete(x)); },
      toggle(c, f) {
        if (f === undefined) {
          if (classes.has(c)) classes.delete(c);
          else classes.add(c);
        } else if (f) classes.add(c);
        else classes.delete(c);
      },
      contains(c) { return classes.has(c); },
    },
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return attrs[k] || null; },
    addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
    dispatch(ev, payload) {
      for (const fn of listeners[ev] || []) {
        fn(payload || { target: el, preventDefault() {}, stopPropagation() {} });
      }
    },
    append(...nodes) {
      for (const n of nodes) {
        if (n) { n.parentNode = el; this.children.push(n); }
      }
    },
    appendChild(n) { if (n) { n.parentNode = el; this.children.push(n); } return n; },
    removeChild(n) {
      const idx = this.children.indexOf(n);
      if (idx >= 0) this.children.splice(idx, 1);
    },
    replaceChildren(...nodes) { this.children = []; this.append(...nodes); },
    insertBefore(n) { return this.appendChild(n); },
    querySelector() { return null; },
    querySelectorAll() { return []; },
    closest() { return null; },
    focus() {},
    select() {},
    remove() {},
    scrollIntoView() {},
    getBoundingClientRect() { return { top: 0, left: 0, width: 0, height: 0 }; },
  };
  return el;
}

function bootApp({ fetchImpl }) {
  const elements = new Map();
  const docListeners = {};
  const winListeners = {};
  const bcListeners = [];
  let copiedText = "";
  const allFilterBtns = [];
  const createdBody = makeEl("body", "body");

  function getEl(id) {
    if (!elements.has(id)) {
      const el = makeEl(id);
      if (id === "global-alert") el.parentNode = createdBody;
      elements.set(id, el);
    }
    return elements.get(id);
  }
  const btnAll = makeEl("btn-filter-all", "button");
  btnAll.dataset.eventFilter = "all";
  const btnWarn = makeEl("btn-filter-warn", "button");
  btnWarn.dataset.eventFilter = "warn_error";
  allFilterBtns.push(btnAll, btnWarn);

  const document = {
    visibilityState: "visible",
    body: createdBody,
    getElementById(id) {
      if (id === "bc-sync-banner" && !elements.has(id)) return null;
      return getEl(id);
    },
    createElement(tag) {
      const el = makeEl("", tag);
      return new Proxy(el, {
        set(target, prop, val) {
          target[prop] = val;
          if (prop === "id" && val) elements.set(val, el);
          return true;
        },
      });
    },
    querySelector(sel) {
      if (sel === 'meta[name="lokarpg-token"]') return { getAttribute: () => "tok-test" };
      if (sel.startsWith("#")) return getEl(sel.slice(1));
      return null;
    },
    querySelectorAll(sel) {
      if (sel === "[data-event-filter]") return allFilterBtns;
      return [];
    },
    addEventListener(ev, fn) { (docListeners[ev] = docListeners[ev] || []).push(fn); },
    dispatch(ev) { for (const fn of docListeners[ev] || []) fn({}); },
    execCommand() { return true; },
  };

  const storage = new Map();
  class FakeBC {
    constructor() {}
    addEventListener(ev, fn) { if (ev === "message") bcListeners.push(fn); }
    postMessage() {}
  }

  const sandbox = {
    console,
    setTimeout,
    clearTimeout,
    setInterval: () => 1,
    clearInterval: () => {},
    URL,
    URLSearchParams,
    TextDecoder,
    TextEncoder,
    AbortController,
    Date,
    Math,
    Promise,
    Set,
    Map,
    Array,
    Object,
    Number,
    String,
    Boolean,
    RegExp,
    JSON,
    Error,
    document,
    BroadcastChannel: FakeBC,
    localStorage: {
      getItem: (k) => (storage.has(k) ? storage.get(k) : null),
      setItem: (k, v) => storage.set(k, String(v)),
      removeItem: (k) => storage.delete(k),
    },
    sessionStorage: {
      getItem: () => null,
      setItem: () => {},
      removeItem: () => {},
    },
    navigator: {
      clipboard: {
        writeText: async (t) => { copiedText = String(t); },
      },
    },
    fetch: fetchImpl,
    window: null,
  };
  sandbox.window = sandbox;
  sandbox.window.addEventListener = (ev, fn) => {
    (winListeners[ev] = winListeners[ev] || []).push(fn);
  };
  sandbox.window.location = { href: "http://127.0.0.1:18470/", reload() {} };

  vm.runInNewContext(appSrc, sandbox, { filename: appPath });
  document.dispatch("DOMContentLoaded");
  return {
    sandbox,
    getEl,
    document,
    btnWarn,
    fireBc(data) { bcListeners.forEach((fn) => fn({ data })); },
    getCopied() { return copiedText; },
  };
}

function makeSseStream() {
  const encoder = new TextEncoder();
  const chunks = [];
  let waiter = null;
  let closed = false;
  return {
    push(eventName, obj) {
      const data = encoder.encode(`event: ${eventName}\ndata: ${JSON.stringify(obj)}\n\n`);
      if (waiter) {
        const w = waiter;
        waiter = null;
        w({ value: data, done: false });
      } else {
        chunks.push(data);
      }
    },
    close() {
      closed = true;
      if (waiter) {
        const w = waiter;
        waiter = null;
        w({ value: undefined, done: true });
      }
    },
    body: {
      getReader() {
        return {
          read() {
            if (chunks.length) return Promise.resolve({ value: chunks.shift(), done: false });
            if (closed) return Promise.resolve({ value: undefined, done: true });
            return new Promise((res) => { waiter = res; });
          },
          cancel() { closed = true; return Promise.resolve(); },
        };
      },
    },
  };
}

const flush = () => new Promise((r) => setTimeout(r, 25));

(async () => {
  // ── Probe 1 (Item 9): Late GET must NOT overwrite newer terminal SSE state ──
  let sseConnects = 0;
  let sseStream = null;
  let heldGetResolve = null;
  let jobGetCount = 0;

  const env1 = bootApp({
    fetchImpl: async (url) => {
      const u = String(url);
      if (
        u.startsWith("/api/providers") ||
        u.startsWith("/api/credentials") ||
        u.startsWith("/api/settings")
      ) {
        return { ok: true, status: 200, json: async () => ({ providers: {}, items: [] }) };
      }
      if (u.includes("/api/jobs/job-race/events")) {
        sseConnects += 1;
        sseStream = makeSseStream();
        return { ok: true, status: 200, body: sseStream.body };
      }
      if (u === "/api/jobs/job-race") {
        jobGetCount += 1;
        if (jobGetCount === 1) {
          return {
            ok: true, status: 200,
            json: async () => ({
              job_id: "job-race", scan_id: "s1", status: "running", progress_percent: 20,
              total_units: 10, completed_units: 2, event_seq: 1,
              recent_events: [{ seq: 1, level: "info", offset_seconds: 1, message: "Start" }],
            }),
          };
        }
        return new Promise((resolve) => {
          heldGetResolve = () => resolve({
            ok: true, status: 200,
            json: async () => ({
              job_id: "job-race", scan_id: "s1", status: "running", progress_percent: 20,
              total_units: 10, completed_units: 2, event_seq: 1,
              recent_events: [{ seq: 1, level: "info", offset_seconds: 1, message: "Start" }],
            }),
          });
        });
      }
      if (u.includes("/summary")) {
        return {
          ok: true, status: 200,
          json: async () => ({ total_units: 10, translated_units: 10 }),
        };
      }
      return { ok: true, status: 200, json: async () => ({}) };
    },
  });

  await flush();
  env1.fireBc({ type: "job", jobId: "job-race" });
  await flush();
  assert.strictEqual(sseConnects, 1, "initial SSE should connect once");

  // Trigger visibilitychange (fires held GET #2)
  env1.document.dispatch("visibilitychange");
  await flush();
  assert.ok(heldGetResolve, "visibilitychange should have an in-flight GET");

  // Deliver newer terminal SSE completed (event_seq: 2, 100%)
  sseStream.push("snapshot", {
    job_id: "job-race", scan_id: "s1", status: "completed", progress_percent: 100,
    total_units: 10, completed_units: 10, event_seq: 2,
    recent_events: [{ seq: 2, level: "info", offset_seconds: 3, message: "Done" }],
  });
  sseStream.close();
  await flush();
  assert.strictEqual(env1.getEl("live-progress-pct").textContent, "100%");

  // Now resolve stale GET (running, 20%, event_seq: 1)
  heldGetResolve();
  await flush();
  assert.strictEqual(
    env1.getEl("live-progress-pct").textContent, "100%", "stale GET regressed pct"
  );
  assert.strictEqual(
    env1.getEl("live-status-label").textContent, "Status: COMPLETED", "stale GET regressed status"
  );
  assert.strictEqual(sseConnects, 1, "stale GET must not reopen SSE");

  // ── Probe 2 (Item 10b): Ollama guidance works on backend-localized errors ──
  const env2 = bootApp({
    fetchImpl: async (url) => {
      const u = String(url);
      if (u === "/api/jobs/job-oll-1") {
        return {
          ok: true, status: 200,
          json: async () => ({
            job_id: "job-oll-1", scan_id: "s1", status: "failed", provider: "ollama",
            error: "waktu permintaan habis", total_units: 5, completed_units: 0, event_seq: 1,
          }),
        };
      }
      if (u === "/api/jobs/job-oll-2") {
        return {
          ok: true, status: 200,
          json: async () => ({
            job_id: "job-oll-2", scan_id: "s1", status: "failed", provider: "ollama",
            error: "koneksi ditolak", total_units: 5, completed_units: 0, event_seq: 1,
          }),
        };
      }
      return { ok: true, status: 200, json: async () => ({ providers: {}, items: [] }) };
    },
  });
  await flush();
  env2.fireBc({ type: "job", jobId: "job-oll-1" });
  await flush();
  assert(
    env2.getEl("global-alert-text").textContent.includes("ollama.com/download"),
    `Ollama timeout guidance missing: ${env2.getEl("global-alert-text").textContent}`
  );
  env2.fireBc({ type: "job", jobId: "job-oll-2" });
  await flush();
  assert(
    env2.getEl("global-alert-text").textContent.includes("ollama.com/download"),
    `Ollama conn-refused guidance missing: ${env2.getEl("global-alert-text").textContent}`
  );

  // ── Probe 3 (Item 10a + 10c + 10d): BC editor guard, 409 resync, warn_error copy & result DOM ──
  let editorOpen = true;
  let editorDirty = false;
  let editorClosedCalls = 0;
  let confirmDiscardCalls = 0;
  let discardDecision = false;
  let polledOldAfter409 = false;
  let jobOldGets = 0;

  const env3 = bootApp({
    fetchImpl: async (url, opts) => {
      const u = String(url);
      if (u === "/api/jobs/job-old") {
        jobOldGets += 1;
        if (jobOldGets > 1) polledOldAfter409 = true;
        return {
          ok: true, status: 200,
          json: async () => ({
            job_id: "job-old", scan_id: "s1", status: "completed", progress_percent: 100,
            total_units: 5, completed_units: 5, event_seq: 1,
            recent_events: [{ seq: 1, level: "info", offset_seconds: 1, message: "Old done" }],
          }),
        };
      }
      if (u === "/api/jobs/job-old/undo" && opts && opts.method === "POST") {
        return {
          ok: false, status: 409,
          json: async () => ({ detail: "conflict", code: "job_conflict" }),
        };
      }
      if (u === "/api/jobs") {
        return {
          ok: true, status: 200,
          json: async () => [{ job_id: "job-old", status: "completed" }],
        };
      }
      if (u === "/api/jobs/job-new-done") {
        return {
          ok: true, status: 200,
          json: async () => ({
            job_id: "job-new-done", scan_id: "s1", status: "completed", progress_percent: 100,
            total_units: 5, completed_units: 5, event_seq: 1,
            recent_events: [{ seq: 1, level: "info", offset_seconds: 1, message: "New done" }],
          }),
        };
      }
      if (u === "/api/jobs/job-new-run") {
        return {
          ok: true, status: 200,
          json: async () => ({
            job_id: "job-new-run", scan_id: "s1", status: "running", progress_percent: 10,
            total_units: 5, completed_units: 1, event_seq: 1,
            recent_events: [{ seq: 1, level: "info", offset_seconds: 1, message: "New run" }],
          }),
        };
      }
      if (u.includes("/events")) {
        return { ok: true, status: 200, body: makeSseStream().body };
      }
      return { ok: true, status: 200, json: async () => ({ providers: {}, items: [] }) };
    },
  });
  await flush();

  // Attach job-old (completed) first while editor is closed
  editorOpen = false;
  env3.sandbox.window.LokaEditor = {
    isOpen: () => editorOpen,
    hasDirtyTextareaDraft: () => editorDirty,
    confirmDiscardDraftIfNeeded: async () => { confirmDiscardCalls += 1; return discardDecision; },
    closeForNavigation: () => { editorOpen = false; editorClosedCalls += 1; return null; },
  };
  env3.fireBc({ type: "job", jobId: "job-old" });
  await flush();

  // 10d: warn_error filter on info-only log -> Salin Log must copy warn_error empty text.
  env3.btnWarn.dispatch("click");
  await flush();
  env3.getEl("btn-live-copy-events").dispatch("click");
  await flush();
  assert.strictEqual(env3.getCopied(), "Belum ada peringatan atau error.");

  // 10c: HTTP 409 on completed job-old must preserve terminal status & not re-poll.
  let got409 = false;
  try {
    await env3.sandbox.window.__LOKARPG_EDITOR_BRIDGE__.apiFetch(
      "/api/jobs/job-old/undo",
      { method: "POST" }
    );
  } catch (err) {
    got409 = err && err.status === 409;
  }
  assert.strictEqual(got409, true);
  env3.document.dispatch("visibilitychange");
  await flush();
  assert.strictEqual(
    polledOldAfter409, false, "409 resync wiped terminal status and re-polled completed job"
  );

  // 10a (Case B): Dirty editor + cancel discard -> jobId MUST stay job-old.
  editorOpen = true;
  editorDirty = true;
  discardDecision = false;
  env3.getEl("result-editor-view").classList.remove("hidden");
  env3.fireBc({ type: "job", jobId: "job-new-run" });
  await flush();
  env3.getEl("btn-bc-load-job").dispatch("click");
  await flush();
  assert.strictEqual(confirmDiscardCalls, 1, "confirmDiscardDraftIfNeeded must be called");
  assert.strictEqual(
    env3.sandbox.window.__LOKARPG_EDITOR_BRIDGE__.getJobId(),
    "job-old",
    "cancelling discard must NOT switch state.jobId to job-new-run"
  );

  // 10a (Case A) + 10d: Clean open editor -> load completed job-new-done ->
  // MUST close editor AND clear stale 'Old done' from #result-events-list!
  editorDirty = false;
  env3.fireBc({ type: "job", jobId: "job-new-done" });
  await flush();
  env3.getEl("btn-bc-load-job").dispatch("click");
  await flush();
  assert.strictEqual(editorClosedCalls, 1, "switching to completed job must close open editor");
  assert.strictEqual(env3.getEl("result-editor-view").classList.contains("hidden"), true);
  const resTexts = env3.getEl("result-events-list").children.map((c) => c.textContent);
  assert(
    !resTexts.some((t) => t.includes("Old done")),
    `stale result DOM: ${JSON.stringify(resTexts)}`
  );

  console.log("ALL_APP_JS_PROBES_OK");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    proc = subprocess.run(
        [node_bin, "-e", node_script, str(app_js)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "ALL_APP_JS_PROBES_OK" in proc.stdout
