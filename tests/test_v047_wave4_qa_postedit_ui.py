"""Behavioral TDD tests for LokaRPG v0.4.7 Wave 4 (QA, Post-Edit & Web UI/Editor Polish)."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from lokarpg.core import qa as qa_mod
from lokarpg.core.models import TextUnit
from lokarpg.core.qa import check_unit_qa
from lokarpg.l10n.en_id.postedit import PostEditor

REPO_ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# Task 1 — Speed #7: Guard _mask_embedded_en_titles to source_lang == "en"
# ---------------------------------------------------------------------------


def test_w4_qa_mask_embedded_en_titles_skipped_for_ja_and_active_for_en() -> None:
    """_mask_embedded_en_titles is skipped for ja (keeping raw_src_words) and active for en."""
    ja_unit = TextUnit(
        unit_id="u_ja_1",
        file_name="Map001.json",
        bucket="DIALOGUE",
        source_text="すずみは静かに歩いた。",
        location="Map001:ev1:0",
    )
    ja_en_passthrough = TextUnit(
        unit_id="u_ja_en",
        file_name="Map001.json",
        bucket="DIALOGUE",
        source_text="Welcome back to the hidden room",
        location="Map001:ev1:1",
    )
    en_unit = TextUnit(
        unit_id="u_en_1",
        file_name="Map001.json",
        bucket="DIALOGUE",
        source_text='Open the book "Dark Legends" right now.',
        location="Map001:ev2:0",
    )

    calls = 0
    orig_fn = qa_mod._mask_embedded_en_titles

    def spy_mask(*args: object, **kwargs: object) -> str:
        nonlocal calls
        calls += 1
        return orig_fn(*args, **kwargs)  # type: ignore[arg-type]

    with patch.object(qa_mod, "_mask_embedded_en_titles", side_effect=spy_mask):
        ja_issues = check_unit_qa(
            ja_unit,
            "Suzumi berjalan dengan tenang.",
            source_lang="ja",
            force_no_lingua=True,
        )
        assert ja_issues == []
        assert calls == 0

        # English passthrough check inside source_lang="ja" still works (raw_src_words intact).
        ja_en_issues = check_unit_qa(
            ja_en_passthrough,
            "Welcome back to the hidden room",
            source_lang="ja",
            force_no_lingua=True,
        )
        assert any(iss.code == "qa_untranslated_exact" for iss in ja_en_issues)
        assert calls == 0

        # source_lang="en" still invokes _mask_embedded_en_titles.
        en_issues = check_unit_qa(
            en_unit,
            'Buka buku "Dark Legends" sekarang juga.',
            source_lang="en",
            force_no_lingua=True,
        )
        assert calls == 1
        assert all(iss.code != "qa_still_english" for iss in en_issues)


# ---------------------------------------------------------------------------
# Task 2 — Post-Edit Polish Suzumin: Space before `(` & Dialogue Quote Cap
# ---------------------------------------------------------------------------


def test_w4_postedit_space_before_open_paren_and_false_positive_guards() -> None:
    """Insert space between Latin word>=2 and (word>=2) while guarding escapes, URLs, and code."""
    ja_editor = PostEditor(source_lang="ja")
    en_editor = PostEditor(source_lang="en")

    # Positive Suzumin cases.
    assert (
        ja_editor.postedit(
            "Suzumi(Suzumin) pergi ke ruang belakang.",
            source_text="すずみ（すずみん）は裏部屋へ行った。",
            bucket="DIALOGUE",
        )
        == "Suzumi (Suzumin) pergi ke ruang belakang."
    )
    assert (
        ja_editor.postedit(
            r"\C[1]Suzumi(Suzumin)\C[0] tersenyum.",
            source_text=r"\C[1]すずみ（すずみん）\C[0]は微笑んだ。",
            bucket="DIALOGUE",
        )
        == r"\C[1]Suzumi (Suzumin)\C[0] tersenyum."
    )
    assert (
        en_editor.postedit(
            "Kuro(bayangan) muncul tiba-tiba.",
            bucket="DIALOGUE",
        )
        == "Kuro (bayangan) muncul tiba-tiba."
    )

    # Negative false-positive guards (MUST stay untouched).
    for safe_case in (
        "Ambil item(s) dari peti.",
        "Buka box(es) yang terkunci.",
        "Pulihkan HP(100) sekarang.",
        "Butuh Lv(5) untuk memakai ini.",
        "Panggil foo_bar(x) di konsol.",
        "Panggil foo_bar(baz) di konsol.",
        "Kunjungi https://example.com/path(test) nanti.",
    ):
        assert en_editor.postedit(safe_case, bucket="DIALOGUE") == safe_case, safe_case

    # Protected terms must never be split.
    assert (
        ja_editor.postedit(
            "Super(Hero) datang.",
            protected_terms=("Super(Hero)",),
            bucket="DIALOGUE",
        )
        == "Super(Hero) datang."
    )


def test_w4_postedit_dialogue_opening_quote_cap_and_false_positive_guards() -> None:
    """Capitalize dialogue opening quotes after line-start/speaker-colon/sentence-end safely."""
    ja_editor = PostEditor(source_lang="ja")
    en_editor = PostEditor(source_lang="en")

    # Positive Suzumin cases (speaker colon, non-pronoun, multiline, protected speaker, sentence).
    assert (
        ja_editor.postedit(
            'Pa: "aku sangat terkejut melihatnya."',
            source_text="パ：「すごく驚いたよ。」",
            bucket="DIALOGUE",
        )
        == 'Pa: "Aku sangat terkejut melihatnya."'
    )
    assert (
        ja_editor.postedit(
            'Pa: "tidak mungkin terjadi!"',
            source_text="パ：「そんなはずない！」",
            bucket="DIALOGUE",
        )
        == 'Pa: "Tidak mungkin terjadi!"'
    )
    assert (
        ja_editor.postedit(
            'Halo.\nPa: "aku sangat terkejut."',
            source_text="やあ。\nパ：「すごく驚いた。」",
            bucket="DIALOGUE",
        )
        == 'Halo.\nPa: "Aku sangat terkejut."'
    )
    assert (
        ja_editor.postedit(
            'Pa: "aku sangat terkejut."',
            source_text="パ：「すごく驚いた。」",
            protected_terms=("Pa",),
            bucket="DIALOGUE",
        )
        == 'Pa: "Aku sangat terkejut."'
    )
    assert (
        en_editor.postedit(
            'Dia berkata. "tidak benar sama sekali."',
            bucket="DIALOGUE",
        )
        == 'Dia berkata. "Tidak benar sama sekali."'
    )
    assert (
        en_editor.postedit(
            r'Pa: "\C[1]tidak mungkin!\C[0]"',
            bucket="DIALOGUE",
        )
        == r'Pa: "\C[1]Tidak mungkin!\C[0]"'
    )

    # Negative false-positive guards (MUST remain lowercase; use non-pronoun words so
    # pre-existing Cluster 3 pronoun capitalization after ellipsis is not conflated).
    assert (
        en_editor.postedit('Dia bilang, "tidak benar."', bucket="DIALOGUE")
        == 'Dia bilang, "tidak benar."'
    )
    assert (
        en_editor.postedit('Dia berhenti... "tidak mungkin."', bucket="DIALOGUE")
        == 'Dia berhenti... "tidak mungkin."'
    )
    assert (
        en_editor.postedit('Dia berhenti\u2026 "tidak mungkin."', bucket="DIALOGUE")
        == 'Dia berhenti\u2026 "tidak mungkin."'
    )
    assert (
        en_editor.postedit('Dia berhenti\u2014 "tidak mungkin."', bucket="DIALOGUE")
        == 'Dia berhenti\u2014 "tidak mungkin."'
    )
    assert (
        ja_editor.postedit(
            'Pa: "... tidak tahu."',
            source_text="パ：「…わからない。」",
            bucket="DIALOGUE",
        )
        == 'Pa: "... tidak tahu."'
    )
    assert (
        en_editor.postedit('Pa: "https://example.com"', bucket="DIALOGUE")
        == 'Pa: "https://example.com"'
    )
    assert en_editor.postedit('Pa: "5px saja"', bucket="DIALOGUE") == 'Pa: "5px saja"'
    for jp_src in ("…「今から始める」", "—「今から始める」", "・今から始める"):
        assert (
            ja_editor.postedit(
                '"mulai sekarang"',
                source_text=jp_src,
                bucket="DIALOGUE",
            )
            == '"mulai sekarang"'
        ), jp_src


# ---------------------------------------------------------------------------
# Task 3 & 4 — Wave 4.1 & 4.2: HTML/CSS/JS Polish, prevActiveId & Reject Repair
# ---------------------------------------------------------------------------


def test_w4_ui_quarantine_label_two_row_toolbar_and_csp() -> None:
    """Verify Karantina metric labels, 2-row .editor-toolbar markup/CSS, and strict CSP hygiene."""
    html = (REPO_ROOT / "src" / "lokarpg" / "web" / "templates" / "index.html").read_text(
        encoding="utf-8"
    )
    css = (REPO_ROOT / "src" / "lokarpg" / "web" / "static" / "styles.css").read_text(
        encoding="utf-8"
    )
    editor_js = (REPO_ROOT / "src" / "lokarpg" / "web" / "static" / "editor.js").read_text(
        encoding="utf-8"
    )

    # 1. "Perlu Dicek" replaced with "Karantina" on quarantined metrics; "Perlu Cek" preserved.
    assert "Perlu Dicek" not in html
    assert '<span class="stat-label">Karantina</span>' in html
    assert html.count('<span class="stat-label">Karantina</span>') >= 2
    assert 'data-status="flagged" aria-pressed="false">Perlu Cek</button>' in html

    # 2. .editor-toolbar split into 2 .editor-toolbar-row wrappers.
    toolbar_match = re.search(
        r'<div class="editor-toolbar">(.*?)<div\s+id="editor-reset-confirm"',
        html,
        re.DOTALL,
    )
    assert toolbar_match is not None
    toolbar_html = toolbar_match.group(1)
    assert toolbar_html.count('class="editor-toolbar-row"') == 2

    bar_css = re.search(r"(?m)^\.editor-toolbar\s*\{([^}]*)\}", css)
    assert bar_css is not None
    assert "flex-direction: column" in bar_css.group(1)
    assert "align-items: stretch" in bar_css.group(1)
    assert re.search(r"(?m)^\.editor-toolbar-row\s*\{", css) is not None

    # 3. CSP hygiene.
    assert not re.search(r"<[a-z][^>]*\sstyle\s*=", html, re.IGNORECASE)
    assert not re.search(r"\son[a-z]+\s*=", html, re.IGNORECASE)
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", ".style.", "cssText", "eval("):
        assert sink not in editor_js, sink
    assert not re.search(r"https?://", editor_js, re.IGNORECASE)


@pytest.mark.node
def test_w4_editor_js_prev_active_id_and_reject_repair_behavior_probe() -> None:
    """Node probe verifies incremental prevActiveId patching, loadUnits reset, and reject repair."""
    node_bin = shutil.which("node")
    assert node_bin is not None
    editor_js_path = REPO_ROOT / "src" / "lokarpg" / "web" / "static" / "editor.js"

    probe = r"""
const fs = require("fs");
const assert = require("assert");
const code = fs.readFileSync(process.argv[1], "utf8");

function makeEl(tag, id = "") {
  const classes = new Set();
  const listeners = {};
  const attrs = {};
  const el = {
    tagName: String(tag || "div").toUpperCase(),
    id,
    value: "",
    textContent: "",
    title: "",
    type: "",
    rows: 0,
    disabled: false,
    checked: false,
    children: [],
    parentNode: null,
    dataset: {},
    _focused: false,
    _replaceChildrenCount: 0,
    classList: {
      add: (...c) => c.forEach((x) => classes.add(x)),
      remove: (...c) => c.forEach((x) => classes.delete(x)),
      contains: (c) => classes.has(c),
      toggle: (c, f) => {
        if (f === undefined) {
          if (classes.has(c)) classes.delete(c);
          else classes.add(c);
        } else if (f) classes.add(c);
        else classes.delete(c);
      },
    },
    get className() {
      return Array.from(classes).join(" ");
    },
    set className(v) {
      classes.clear();
      String(v || "").split(/\s+/).filter(Boolean).forEach((x) => classes.add(x));
    },
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return attrs[k] ?? null; },
    addEventListener(ev, fn) {
      listeners[ev] = listeners[ev] || [];
      listeners[ev].push(fn);
    },
    async trigger(ev, eventObj = {}) {
      const fns = listeners[ev] || [];
      for (const fn of fns) {
        await fn(eventObj);
      }
    },
    focus() { el._focused = true; },
    appendChild(child) {
      child.parentNode = el;
      el.children.push(child);
      return child;
    },
    append(...nodes) {
      nodes.forEach((n) => el.appendChild(n));
    },
    replaceChildren(...nodes) {
      el._replaceChildrenCount += 1;
      el.children = [];
      nodes.forEach((n) => el.appendChild(n));
    },
    replaceWith(newNode) {
      if (!el.parentNode) return;
      const idx = el.parentNode.children.indexOf(el);
      if (idx >= 0) {
        newNode.parentNode = el.parentNode;
        el.parentNode.children[idx] = newNode;
        el.parentNode = null;
      }
    },
    querySelectorAll(sel) {
      const out = [];
      const visit = (node) => {
        for (const ch of node.children || []) {
          if (matches(ch, sel)) out.push(ch);
          visit(ch);
        }
      };
      visit(el);
      return out;
    },
    querySelector(sel) {
      return el.querySelectorAll(sel)[0] || null;
    },
  };
  return el;
}

function matches(node, sel) {
  if (sel === "[data-unit-id]") return Boolean(node.dataset && node.dataset.unitId);
  if (sel === "textarea.editor-textarea") {
    return node.tagName === "TEXTAREA" && node.classList.contains("editor-textarea");
  }
  if (sel === ".editor-target-preview") return node.classList.contains("editor-target-preview");
  if (sel === "button") return node.tagName === "BUTTON";
  return false;
}

const byIdMap = {};
for (const id of [
  "result-editor-view", "editor-unit-list", "editor-file-list", "editor-flag-filter",
  "editor-text-search", "btn-editor-flag-high", "btn-editor-flag-medium", "btn-editor-flag-low",
  "btn-editor-replace-toggle", "btn-editor-undo", "btn-editor-reset-scope",
  "editor-pagination", "editor-feedback", "editor-loading", "editor-dirty-banner",
  "btn-editor-rebuild", "editor-summary-line", "btn-open-editor", "btn-close-editor"
]) {
  byIdMap[id] = makeEl("div", id);
}

const apiCalls = [];
let loadPhase = 1;

const unit1Repaired = {
  unit_id: "u1",
  index: 0,
  file_name: "Map001.json",
  location: "Map001:ev1:0",
  speaker: "Pa",
  source_text: "Hello \\N[1]",
  translated_text: "Halo \\N[1]",
  machine_text: "Halo lama",
  status: "translated",
  source_tier: "ai_repair",
  base_tier: "mt",
  has_unit_override: false,
  line_count: 1,
  max_lines: 4,
  line_overflow: false,
  qa_flags: [],
  tags: [],
};

const unit1Rejected = {
  ...unit1Repaired,
  translated_text: "Halo lama",
  status: "flagged",
  source_tier: "mt",
  qa_flags: ["placeholder_mismatch"],
};

const unit2 = {
  unit_id: "u2",
  index: 1,
  file_name: "Map001.json",
  location: "Map001:ev2:0",
  speaker: "NARRATOR",
  source_text: "Second line",
  translated_text: "Baris kedua",
  machine_text: "Baris kedua",
  status: "translated",
  source_tier: "mt",
  base_tier: "mt",
  has_unit_override: false,
  line_count: 1,
  max_lines: 4,
  line_overflow: false,
  qa_flags: [],
  tags: [],
};

const docListeners = {};
global.window = global;
global.document = {
  getElementById: (id) => byIdMap[id] || null,
  querySelectorAll: () => [],
  querySelector: () => null,
  createElement: (tag) => makeEl(tag),
  addEventListener: (ev, fn) => {
    docListeners[ev] = docListeners[ev] || [];
    docListeners[ev].push(fn);
  },
};
global.window.__LOKARPG_EDITOR_BRIDGE__ = {
  getJobId: () => "job-w4",
  getSourceLang: () => "ja",
  onDirtyChange: () => {},
  onRebuildComplete: () => {},
  syncCustomSelect: () => {},
  apiFetch: async (url, opts = {}) => {
    apiCalls.push({ url, method: opts.method || "GET", body: opts.body || null });
    if (url.endsWith("/units/u1/repair")) {
      return {
        ok: true,
        json: async () => ({
          unit: unit1Rejected,
          artifacts_dirty: true,
          can_undo_batch: false,
          warnings: [],
        }),
      };
    }
    const units = loadPhase === 1 ? [unit1Repaired, unit2] : [unit2];
    return {
      ok: true,
      json: async () => ({
        units,
        total_filtered: units.length,
        files: [
          {
            file_name: "Map001.json",
            total: units.length,
            edited: 0,
            flagged: 0,
            translated: units.length,
          },
        ],
        summary: {
          total: units.length,
          edited: 0,
          flagged: 0,
          translated: units.length,
          quarantined: 0,
          artifacts_dirty: false,
          can_undo_batch: false,
        },
        qa_flag_counts: {},
        qa_high_count: 0,
        qa_medium_count: 0,
        qa_low_count: 0,
      }),
    };
  },
};

(new Function(code))();

(async () => {
  for (const fn of docListeners["DOMContentLoaded"] || []) {
    fn();
  }
  await byIdMap["btn-open-editor"].trigger("click");
  await new Promise((r) => setImmediate(r));
  const listEl = byIdMap["editor-unit-list"];
  const initialRenders = listEl._replaceChildrenCount;
  assert.strictEqual(listEl.children.length, 2);

  // 1. Click u1 preview -> incremental patch only (no full replaceChildren!).
  const u1Preview = listEl.children[0].querySelector(".editor-target-preview");
  await u1Preview.trigger("click");
  assert.strictEqual(
    listEl._replaceChildrenCount,
    initialRenders,
    "Clicking preview should patch active row instead of full renderUnitList()"
  );

  // 2. Render "Tolak Perbaikan AI" for ai_repair even with has_unit_override=false.
  const u1Buttons = listEl.children[0].querySelectorAll("button");
  const rejectBtn = u1Buttons.find((b) => b.textContent === "Tolak Perbaikan AI");
  assert.ok(rejectBtn, "Expected Tolak Perbaikan AI button for ai_repair");

  // 3. Alt+ArrowDown to u2 -> patches prevActiveId (u1) and u2 without full renderUnitList().
  const u1Ta = listEl.children[0].querySelector("textarea.editor-textarea");
  await u1Ta.trigger("keydown", { altKey: true, key: "ArrowDown", preventDefault: () => {} });
  assert.strictEqual(listEl._replaceChildrenCount, initialRenders, "Alt+Arrow must patch");
  assert.ok(listEl.children[1].querySelector("textarea.editor-textarea"), "u2 editing");

  // 4. Escape on u2 -> patches prevActiveId (u2) without full renderUnitList().
  const u2Ta = listEl.children[1].querySelector("textarea.editor-textarea");
  await u2Ta.trigger("keydown", {
    key: "Escape",
    preventDefault: () => {},
    stopPropagation: () => {},
  });
  assert.strictEqual(listEl._replaceChildrenCount, initialRenders, "Esc must patch");

  // 5. Re-open u1 and click "Tolak Perbaikan AI" -> POST .../repair {action:"reject"}.
  const u1Preview2 = listEl.children[0].querySelector(".editor-target-preview");
  await u1Preview2.trigger("click");
  const rejectBtn2 = listEl.children[0]
    .querySelectorAll("button")
    .find((b) => b.textContent === "Tolak Perbaikan AI");
  assert.ok(rejectBtn2);
  await rejectBtn2.trigger("click");

  const repairCall = apiCalls.find((c) => c.url.includes("/units/u1/repair"));
  assert.ok(repairCall, "Expected POST to /units/u1/repair");
  assert.strictEqual(repairCall.method, "POST");
  assert.deepStrictEqual(JSON.parse(repairCall.body), { action: "reject" });
  const u1AfterPreview = listEl.children[0].querySelector(".editor-target-preview");
  assert.ok(u1AfterPreview);
  assert.strictEqual(u1AfterPreview.textContent, "Halo lama");

  // 6. Open u1, then trigger filter reload where u1 is filtered out -> activeUnitId must clear.
  await u1AfterPreview.trigger("click");
  assert.ok(listEl.children[0].querySelector("textarea.editor-textarea"));
  loadPhase = 2;
  byIdMap["editor-flag-filter"].value = "placeholder_mismatch";
  await byIdMap["editor-flag-filter"].trigger("change");
  await new Promise((r) => setImmediate(r));
  assert.strictEqual(listEl.children.length, 1);
  assert.strictEqual(listEl.querySelector("textarea.editor-textarea"), null);
  console.log("WAVE4_EDITOR_PROBE_OK");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""

    res = subprocess.run(
        [node_bin, "-e", probe, str(editor_js_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )
    assert res.returncode == 0, f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    assert "WAVE4_EDITOR_PROBE_OK" in res.stdout
