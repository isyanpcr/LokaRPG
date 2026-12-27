"""Batch R8 TDD regression tests covering L10n/QA/Layout, Web UI, ES5 QAReporter, CI/Docs."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest
import yaml
from conftest import require_node

from lokarpg.core.layout import _fallback_char_width, wrap_text_to_lines
from lokarpg.core.models import (
    DatabaseTerms,
    FontInfo,
    GameStyleProfile,
    PluginFlags,
    ProjectProfile,
    PronounRule,
    TextUnit,
)
from lokarpg.core.qa import check_unit_qa
from lokarpg.l10n.en_id.postedit import PostEditor, repair_unclosed_jp_quote

REPO_ROOT = Path(__file__).resolve().parents[1]
EDITOR_JS = REPO_ROOT / "src" / "lokarpg" / "web" / "static" / "editor.js"
APP_JS = REPO_ROOT / "src" / "lokarpg" / "web" / "static" / "app.js"
QA_REPORTER = REPO_ROOT / "src" / "lokarpg" / "data" / "plugins" / "LokaRPG_QAReporter.js"
AUTOFIX_YML = REPO_ROOT / ".github" / "workflows" / "autofix.yml"
PUBLISH_YML = REPO_ROOT / ".github" / "workflows" / "publish.yml"
CI_YML = REPO_ROOT / ".github" / "workflows" / "ci.yml"
GITATTR = REPO_ROOT / ".gitattributes"
LOKA_CMD = REPO_ROOT / "packaging" / "windows" / "LokaRPG.cmd"
BUILD_PS1 = REPO_ROOT / "packaging" / "windows" / "build_portable_zip.ps1"
README_ID = REPO_ROOT / "README.md"
README_EN = REPO_ROOT / "README_EN.md"


def _make_unit(
    source_text: str,
    *,
    speaker: str = "Hero",
    bucket: str = "DIALOGUE",
    unit_id: str = "r8:1",
) -> TextUnit:
    return TextUnit(
        unit_id=unit_id,
        file_name="Map001.json",
        bucket=bucket,  # type: ignore[arg-type]
        source_text=source_text,
        speaker=speaker,
        location=unit_id,
    )


def _dummy_profile(tmp_path: Path) -> ProjectProfile:
    return ProjectProfile(
        project_root=tmp_path,
        app_root=tmp_path,
        data_dir=tmp_path / "data",
        engine="mv",
        game_title="R8",
        plugins=PluginFlags(),
        font=FontInfo(),
        database=DatabaseTerms(),
    )


# ── [1] L10n / PostEdit ──────────────────────────────────────────────────────


def test_r8_1_netral_possessive_clitics_keep_anda_polite() -> None:
    ed = PostEditor()
    out_bag = ed.postedit(
        "Saya tahu Anda membawa tas Anda.",
        bucket="DIALOGUE",
        speaker_style="netral",
        source_text="I know you brought your bag.",
    )
    assert "tasmu" not in out_bag.lower()
    assert "tas Anda" in out_bag
    qa_issues = check_unit_qa(
        _make_unit("I know you brought your bag."),
        out_bag,
        register="netral",
        force_no_lingua=True,
    )
    assert all(i.code != "qa_pronoun_mix" for i in qa_issues)

    out_hp = ed.postedit(
        "Saya menemukan HP Anda.",
        bucket="DIALOGUE",
        speaker_style="netral",
        source_text="I found your phone.",
    )
    assert out_hp == "Saya menemukan HP Anda."

    # Casual santai register and glued HPmu spacing remain active.
    assert ed.postedit("HPmu pulih 50!", bucket="DIALOGUE", speaker_style="netral") == (
        "HP mu pulih 50!"
    )
    assert (
        ed.postedit("Aku lupa tas kamu.", bucket="DIALOGUE", speaker_style="santai")
        == "Aku lupa tasmu."
    )


def test_r8_1_after_newline_comma_does_not_capitalize_mid_clause() -> None:
    ed = PostEditor()
    src = (
        "If you follow the mossy footpath behind the windmill,\n"
        "you will reach an abandoned watchtower overlooking\n"
        "the quiet valley where travelers often rest."
    )
    ref = (
        "Jika kamu mengikuti jalan setapak berlumut di balik kincir,\n"
        "kamu akan tiba di menara pengawas terbengkalai\n"
        "yang menghadap lembah sunyi tempat musafir beristirahat."
    )
    out = ed.postedit(ref, bucket="DIALOGUE", speaker_style="netral", source_text=src)
    assert out == ref

    out2 = ed.postedit("Karena lelah,\naku istirahat.", bucket="DIALOGUE", speaker_style="santai")
    assert "\naku istirahat." in out2


@pytest.mark.parametrize(
    ("text", "source_text", "expected"),
    [
        (r'"Halo\r[漢,かん]\!', "「ハロー」", r'"Halo\r[漢,かん]"\!'),
        ('"Halo<br>', "「ハロー」", '"Halo"<br>'),
        ('"Halo<br/>', "「ハロー」", '"Halo"<br/>'),
        ('"Halo<WordWrap>', "「ハロー」", '"Halo"<WordWrap>'),
        ('"Halo<br>\\!', "「ハロー」", '"Halo"<br>\\!'),
        (r'"Halo\!', r"「こんにちは」\!", r'"Halo"\!'),
        (r'"Halo \C[2]\N[1]\C[0]\!', r"「\N[1]」", r'"Halo \C[2]\N[1]"\C[0]\!'),
        (r'"\N[1]\!', r"「\N[1]」", r'"\N[1]"\!'),
        (r'"\I[5]\C[0]', r"「\I[5]」", r'"\I[5]"\C[0]'),
    ],
)
def test_r8_1_repair_unclosed_jp_quote_edge_cases(
    text: str, source_text: str, expected: str
) -> None:
    assert repair_unclosed_jp_quote(text, source_text) == expected


# ── [2] QA ───────────────────────────────────────────────────────────────────


def test_r8_2_qa_pronoun_mix_jp_quotes_and_hpmu_without_breaking_saya_kamu() -> None:
    # JP quotes must not trigger false positive pronoun mix.
    jp_q = check_unit_qa(
        _make_unit("You said 'you must leave.'"),
        "Anda bilang 「kamu harus pergi.」",
        force_no_lingua=True,
    )
    assert all(i.code != "qa_pronoun_mix" for i in jp_q)

    # 2-char stem HPmu / HP mu must collide with Anda / lu.
    for dst in ("Anda cek HPmu dulu.", "Anda cek HP mu.", "Lu cek HPmu dulu!"):
        issues = check_unit_qa(_make_unit("Check your phone."), dst, force_no_lingua=True)
        assert any(i.code == "qa_pronoun_mix" for i in issues), dst

    # Existing contract: saya+kamu/-mu stays allowed.
    for dst in ("Saya akan membantumu sekarang.", "Saya mau bicara sama kamu."):
        issues = check_unit_qa(_make_unit("I will help you."), dst, force_no_lingua=True)
        assert all(i.code != "qa_pronoun_mix" for i in issues), dst


def test_r8_2_narrator_slang_and_quote_stripping() -> None:
    for slang in ("Dia gak mau pergi.", "Dia enggak mau pergi.", "Gue pergi.", "Lu diam."):
        issues = check_unit_qa(
            _make_unit("They refused.", speaker="NARRATOR"),
            slang,
            force_no_lingua=True,
        )
        assert any(i.code == "qa_narrator_slang_warning" for i in issues), slang

    # Single and JP quotes spared in narrator & voice archetype drift across languages.
    for quoted in ("Dia berkata 'gue tidak mau'.", "Dia berkata 「anjir」."):
        narr_iss = check_unit_qa(
            _make_unit("She spoke.", speaker="NARRATOR"),
            quoted,
            source_lang="en",
            force_no_lingua=True,
        )
        assert all(i.code != "qa_narrator_slang_warning" for i in narr_iss), quoted

    profile = GameStyleProfile(
        genre_and_tone="Fantasy",
        pronoun_matrix={
            "Alice": PronounRule(
                speaker="Alice",
                self_pronoun="saya",
                you_pronoun="Anda",
                other_pronoun="mereka",
                casualness_tier="tier_1_sopan_santai",
                voice_archetype="noble_formal",
            )
        },
    )
    for quoted in (
        "Saya tidak pernah berkata 'anjir' pada Anda.",
        "Saya tidak pernah berkata 「anjir」 pada Anda.",
    ):
        arch_iss = check_unit_qa(
            _make_unit("I never said that.", speaker="Alice"),
            quoted,
            style_profile=profile,
            source_lang="en",
            force_no_lingua=True,
        )
        assert all(i.code != "qa_voice_archetype_drift_warning" for i in arch_iss), quoted


# ── [3] Layout ───────────────────────────────────────────────────────────────


def test_r8_3_fallback_zero_width_and_kinsoku_escape_and_clusters(tmp_path: Path) -> None:
    for zw in ("\u0301", "\u200b", "\ufeff"):
        assert _fallback_char_width(zw, 28) == 0.0
    assert _fallback_char_width("★", 28) == pytest.approx(28.0)

    from lokarpg.core.layout import TextWidthMeasurer

    measurer = TextWidthMeasurer(_dummy_profile(tmp_path), force_fallback=True)
    wrapped_esc, _ = wrap_text_to_lines(r"あ「\C[1]い\C[0]。", measurer=measurer, max_width=84)
    assert not wrapped_esc[0].endswith((r"\C[1]", "「")), wrapped_esc
    assert wrapped_esc[1].startswith("「"), wrapped_esc

    wrapped_esc2, _ = wrap_text_to_lines(r"あいう「\C[1]え", measurer=measurer, max_width=120)
    assert not wrapped_esc2[0].endswith((r"\C[1]", "「")), wrapped_esc2
    assert wrapped_esc2[1].startswith("「"), wrapped_esc2

    wrapped_cluster, _ = wrap_text_to_lines("あいう「「「「お", measurer=measurer, max_width=120)
    assert wrapped_cluster[0] == "あいう", wrapped_cluster
    assert wrapped_cluster[1] == "「「「「お", wrapped_cluster


# ── [4] Web UI Editor & App ──────────────────────────────────────────────────


def test_r8_4_editor_and_app_ui_guards() -> None:
    ed_js = EDITOR_JS.read_text(encoding="utf-8")
    app_js = APP_JS.read_text(encoding="utf-8")

    # Stale catch guard in openWysiwygPreview.
    open_fn = ed_js.split("async function openWysiwygPreview(", 1)[1].split(
        "function exportProofCardPng()", 1
    )[0]
    catch_block = open_fn.split("} catch", 1)[1]
    assert "if (seq !== previewRequestSeq)" in catch_block

    # Tab trap yields to #app-confirm-modal and closeWysiwygPreview respects open confirm modal.
    assert "app-confirm-modal" in ed_js

    # Proof card word-wraps source text instead of raw slice(0, 3).
    export_fn = ed_js.split("function exportProofCardPng()", 1)[1].split(
        'if (typeof window !== "undefined")', 1
    )[0]
    assert "measureText" in export_fn

    # Skipped inspector uses AbortController/seq guard and resets on openEditor().
    open_editor_fn = ed_js.split("function openEditor()", 1)[1].split(
        "async function handleRebuildAndDownload()", 1
    )[0]
    assert "skipped-inspector-panel" in open_editor_fn
    skipped_block = ed_js.split('byId("btn-skipped-inspector")', 1)[1].split(
        'byId("btn-editor-replace-toggle")', 1
    )[0]
    assert "AbortController" in skipped_block or "skippedRequestSeq" in skipped_block

    # Virtual scroll preserved row adjusts spacer height to avoid visual jump.
    assert "adjustedTopPx" in ed_js or "preservedRowHeight" in ed_js

    # Preset clicks in app.js sync prevAiProvider.
    assert "setPrevAiProvider" in app_js or "state.prevAiProvider" in app_js


# ── [5] LokaRPG_QAReporter.js strict ES5 & dot-segment rejection ─────────────


@pytest.mark.node
def test_r8_5_qareporter_strict_es5_and_dot_segment_guard(tmp_path: Path) -> None:
    js = QA_REPORTER.read_text(encoding="utf-8")
    # Strip block/line comments before checking ES6+ syntax.
    code_only = re.sub(r"/\*[\s\S]*?\*/", "", js)
    code_only = re.sub(r"(?<!:)//.*", "", code_only)
    for forbidden in ("const ", "let ", "=>", "`", ".startsWith(", "Object.assign(", "..."):
        assert forbidden not in code_only, f"Non-ES5 construct found: {forbidden!r}"
    assert r"/^https:\/\/github\.com\/[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/" in js

    node_bin = require_node()
    probe = tmp_path / "es5_probe.js"
    probe.write_text(
        f"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");
const code = fs.readFileSync({json.dumps(str(QA_REPORTER))}, "utf8");
function testUrl(rawUrl) {{
  let opened = "";
  const sandbox = {{
    Buffer: Buffer,
    console: console,
    encodeURIComponent: encodeURIComponent,
    PluginManager: {{ parameters: function() {{ return {{ repoUrl: rawUrl, hotkey: "F7" }}; }} }},
    Utils: {{ RPGMAKER_NAME: "MV", isNwjs: function() {{ return false; }} }},
    SceneManager: {{
      snap: function() {{
        return {{
          canvas: {{ toDataURL: function() {{ return "data:image/png;base64,AA=="; }} }},
          destroy: function() {{}}
        }};
      }}
    }},
    $gameMap: {{
      mapId: function() {{ return 1; }},
      _interpreter: {{ eventId: function() {{ return 2; }} }}
    }},
    $dataMapInfos: [null, {{ name: "Town" }}],
    $gameMessage: {{ speakerName: function() {{ return "Hero"; }}, _texts: ["Hi"] }},
    document: {{
      addEventListener: function(ev, cb) {{ if (ev === "keydown") sandbox.document._cb = cb; }},
      createElement: function() {{ return {{ click: function() {{}} }}; }},
      body: {{ appendChild: function() {{}}, removeChild: function() {{}} }}
    }},
    window: {{ open: function(u) {{ opened = u; }} }}
  }};
  vm.runInNewContext(code, sandbox, {{ filename: "LokaRPG_QAReporter.js" }});
  sandbox.document._cb({{ key: "F7", keyCode: 118, repeat: false }});
  return opened;
}}
for (const bad of [
  "https://github.com/./..",
  "https://github.com/../..",
  "https://github.com/a/..",
  "https://github.com/a/."
]) {{
  const res = testUrl(bad);
  assert.ok(
    res.startsWith("https://github.com/isyanpcr/LokaRPG/issues/new?"),
    "Allowed dot: " + bad
  );
}}
console.log("ES5_DOT_OK");
""",
        encoding="utf-8",
    )
    proc = subprocess.run([node_bin, str(probe)], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
    assert "ES5_DOT_OK" in proc.stdout


# ── [6] CI, Packaging & Docs ─────────────────────────────────────────────────


def test_r8_6_ci_packaging_and_docs_parity() -> None:
    autofix = AUTOFIX_YML.read_text(encoding="utf-8")
    assert "# v1" in autofix.splitlines()[-1]

    pub_text = PUBLISH_YML.read_text(encoding="utf-8")
    ci_text = CI_YML.read_text(encoding="utf-8")
    assert "review-by:" in pub_text
    assert "review-by:" in ci_text
    assert "(>=13.1.0)" in pub_text
    assert "(>=13.1.0)" in ci_text
    pub = yaml.safe_load(pub_text)
    assert set(pub["jobs"]["attest-build"]["needs"]) == {"pre-publish-gate", "build"}
    assert "startsWith(github.ref, 'refs/tags/v')" in str(
        pub["jobs"]["windows-portable-release"]["if"]
    )
    upload_steps = [
        s
        for s in pub["jobs"]["build"]["steps"]
        if str(s.get("uses", "")).startswith("actions/upload-artifact@")
    ]
    assert upload_steps and all(s.get("with", {}).get("retention-days") == 14 for s in upload_steps)

    gitattr = GITATTR.read_text(encoding="utf-8")
    assert "*.cmd text eol=crlf" in gitattr

    cmd_bytes = LOKA_CMD.read_bytes()
    assert b"\r\n" in cmd_bytes
    assert cmd_bytes.count(b"\n") == cmd_bytes.count(b"\r\n")
    cmd_text = cmd_bytes.decode("ascii")
    assert 'pushd "%~dp0"' in cmd_text
    assert "popd" in cmd_text

    ps1 = BUILD_PS1.read_text(encoding="utf-8")
    assert "WriteAllText" in ps1
    assert "UTF8Encoding" in ps1
    assert "verify_dist_assets.py" in ps1
    assert "Test-Path -Path " not in ps1
    assert "Copy-Item -Path " not in ps1
    assert "Remove-Item -Path " not in ps1

    readme_id = README_ID.read_text(encoding="utf-8")
    readme_en = README_EN.read_text(encoding="utf-8")
    assert "\u2014" not in readme_id
    assert "\u2014" not in readme_en
    assert "wave" not in readme_id.lower()
    assert "wave" not in readme_en.lower()
    assert "lokarpg[mcp]" in readme_id
    assert "lokarpg[bench]" in readme_id
    assert "40` item" in readme_id
    assert "apply-delta" in readme_en
    assert "uvx lokarpg web" in readme_en
    assert "--glossary" in readme_en
    assert "--qa-rules" in readme_en
    assert "--collapsed-review" in readme_en
    assert "VX Ace" in readme_en
    assert "77.80" in readme_en
