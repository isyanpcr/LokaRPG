"""Targeted tests for JP -> ID Phase 3 (qa, postedit, and custom_rules)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lokarpg.core.custom_rules import (
    load_custom_glossary,
    load_custom_qa_rules,
    parse_custom_glossary_text,
    parse_custom_qa_rules_text,
)
from lokarpg.core.models import (
    DatabaseTerms,
    FontInfo,
    GameStyleProfile,
    GlossaryTerm,
    LogicScanReport,
    ParsedProject,
    PluginFlags,
    ProjectProfile,
    TextUnit,
)
from lokarpg.core.qa import _detect_script_leak, check_unit_qa, run_qa
from lokarpg.l10n.en_id.postedit import PostEditor, postedit_indonesian


def _make_unit(
    source_text: str,
    *,
    unit_id: str = "u1",
    bucket: str = "DIALOGUE",
    speaker: str = "NARRATOR",
) -> TextUnit:
    return TextUnit(
        unit_id=unit_id,
        file_name="Map001.json",
        bucket=bucket,  # type: ignore[arg-type]
        source_text=source_text,
        speaker=speaker,
        location="event:1",
    )


def _make_project(units: list[TextUnit], protected_terms: tuple[str, ...] = ()) -> ParsedProject:
    profile = ProjectProfile(
        project_root=Path("."),
        app_root=Path("."),
        data_dir=Path("."),
        game_title="JP Phase 3 Test",
        plugins=PluginFlags(),
        font=FontInfo(),
        database=DatabaseTerms(protected_terms=list(protected_terms)),
    )
    return ParsedProject(
        profile=profile,
        logic_scan=LogicScanReport(),
        units=tuple(units),
    )


def test_qa_pure_jp_source_is_not_skipped() -> None:
    unit = _make_unit("こんにちは、世界！")
    issues = check_unit_qa(unit, "こんにちは、世界！", source_lang="ja", force_no_lingua=True)
    codes = {iss.code for iss in issues}
    assert "qa_untranslated_exact" in codes
    assert "qa_script_leak" in codes
    assert "qa_empty_translation" not in codes


def test_qa_jp_script_leak_catches_source_chars_and_spares_symbols_and_dnt() -> None:
    assert _detect_script_leak("薬草を使う", "Gunakan 薬草", source_lang="ja") is not None
    assert _detect_script_leak("人々", "Orang 々", source_lang="ja") is not None
    assert _detect_script_leak("テスト", "Tes・・・♪♥", source_lang="ja") is None
    # U+30A0 (゠) is CJK punctuation -> routed to medium qa_cjk_punct_residual.
    punct_issues = check_unit_qa(
        _make_unit("テスト"),
        "Tes゠ok",
        source_lang="ja",
        force_no_lingua=True,
        only_codes=frozenset({"qa_script_leak", "qa_cjk_punct_residual"}),
    )
    assert [iss.code for iss in punct_issues] == ["qa_cjk_punct_residual"]

    unit = _make_unit("クロノは元気だ。")
    issues = check_unit_qa(
        unit,
        "クロノ baik-baik saja.",
        source_lang="ja",
        protected_terms=("クロノ",),
        force_no_lingua=True,
        only_codes=frozenset({"qa_script_leak"}),
    )
    assert "qa_script_leak" not in {iss.code for iss in issues}


def test_qa_jp_length_ratio_thresholds() -> None:
    short_unit = _make_unit("行くぞ！")  # 4 chars < 8 -> skip
    assert "qa_length_ratio" not in {
        iss.code
        for iss in check_unit_qa(short_unit, "Ayo pergi sekarang juga teman!", source_lang="ja")
    }

    med_unit = _make_unit("私は勇者です。")  # 7 chars < 8 -> skip
    assert "qa_length_ratio" not in {
        iss.code for iss in check_unit_qa(med_unit, "Ok", source_lang="ja")
    }

    mid_unit = _make_unit("森の奥へ進もう。")  # 8 chars: 0.50..4.5
    assert "qa_length_ratio" not in {
        iss.code for iss in check_unit_qa(mid_unit, "Ayo maju.", source_lang="ja")
    }
    assert "qa_length_ratio" in {
        iss.code for iss in check_unit_qa(mid_unit, "Go.", source_lang="ja")
    }

    long_src = "静かな森の奥で古い遺跡を見つけた。"  # 17 chars >= 12: 0.75..~4.82
    long_unit = _make_unit(long_src)
    # 2.2x should pass for JP
    ok_dst = "Kami menemukan reruntuhan kuno di dalam hutan."  # 46 chars (~2.7x)
    assert "qa_length_ratio" not in {
        iss.code for iss in check_unit_qa(long_unit, ok_dst, source_lang="ja")
    }
    assert "qa_length_ratio" in {
        iss.code for iss in check_unit_qa(long_unit, "Reruntuhan.", source_lang="ja")
    }
    assert "qa_length_ratio" in {
        iss.code for iss in check_unit_qa(long_unit, "A" * 85, source_lang="ja")
    }

    # EN behavior remains unchanged (>=25: 0.65..2.2)
    en_unit = _make_unit("We found an ancient ruin deep inside the quiet forest.")
    assert "qa_length_ratio" in {
        iss.code for iss in check_unit_qa(en_unit, "A" * 140, source_lang="en")
    }


def test_qa_jp_fullwidth_number_and_punctuation_parity() -> None:
    unit = _make_unit("ＨＰが１００％回復した！本当ですか？「やった！」")
    issues = check_unit_qa(
        unit,
        'HP pulih 100%! Benarkah? "Berhasil!"',
        source_lang="ja",
        force_no_lingua=True,
    )
    codes = {iss.code for iss in issues}
    assert "qa_lost_number" not in codes
    assert "qa_punctuation_drift" not in codes
    assert "qa_end_punctuation_mismatch" not in codes

    # JP-flanked counters and fullwidth thousands separator must preserve numeric parity.
    counter_unit = _make_unit("約100個と１，０００ゴールドを獲得！")
    counter_issues = check_unit_qa(
        counter_unit,
        "Memperoleh sekitar 100 buah dan 1.000 gold!",
        source_lang="ja",
        force_no_lingua=True,
    )
    assert "qa_lost_number" not in {iss.code for iss in counter_issues}


def test_qa_jp_cjk_glossary_compliance() -> None:
    style = GameStyleProfile(
        genre_and_tone="RPG santai",
        glossary={
            "薬草": GlossaryTerm(target="Ramuan", mode="translate", category="Items"),
            "ポーション": GlossaryTerm(target="Potion", mode="translate", category="Items"),
        },
    )
    unit = _make_unit("薬草を使う。")
    bad_issues = check_unit_qa(
        unit,
        "Gunakan herbal.",
        style_profile=style,
        source_lang="ja",
        force_no_lingua=True,
    )
    assert "qa_glossary_mismatch" in {iss.code for iss in bad_issues}

    good_issues = check_unit_qa(
        unit,
        "Gunakan Ramuan.",
        style_profile=style,
        source_lang="ja",
        force_no_lingua=True,
    )
    assert "qa_glossary_mismatch" not in {iss.code for iss in good_issues}

    # Pure Katakana term should respect Katakana boundaries (not match inside ハイポーション).
    kat_unit = _make_unit("ハイポーションを飲む。")
    kat_issues = check_unit_qa(
        kat_unit,
        "Minum Eliksir.",
        style_profile=style,
        source_lang="ja",
        force_no_lingua=True,
    )
    assert "qa_glossary_mismatch" not in {iss.code for iss in kat_issues}

    proj = _make_project([unit])
    report = run_qa(
        proj,
        {unit.unit_id: "Gunakan herbal."},
        style_profile=style,
        source_lang="ja",
        force_no_lingua=True,
    )
    assert "qa_glossary_mismatch" in report.unit_flags.get(unit.unit_id, ())


def test_qa_jp_does_not_false_positive_still_english_on_acronyms() -> None:
    unit = _make_unit("HP MP SP")
    issues = check_unit_qa(unit, "HP MP SP", source_lang="ja", force_no_lingua=True)
    codes = {iss.code for iss in issues}
    assert "qa_still_english" not in codes
    assert "qa_high_english_overlap" not in codes


def test_postedit_jp_normalizes_fullwidth_and_preserves_indent_and_escapes() -> None:
    editor = PostEditor(source_lang="ja")
    raw = " 　\\N[1]の　HPは１００。すごい……「やった！」『おお？』\u3000"
    edited = editor.postedit(raw, bucket="BATTLE_LOG", source_text=raw)
    assert edited.startswith(" 　\\N[1]")
    assert edited.endswith("\u3000")
    assert "100." in edited
    assert "..." in edited
    assert '"やった!"' in edited
    assert "'おお?'" in edited
    assert "の HPは" in edited

    # Tilde ～ should remain untouched, and EN-only source rules must not trigger for JA.
    tilde_out = postedit_indonesian("やった～", source_text="やった～", source_lang="ja")
    assert "～" in tilde_out


def test_postedit_jp_guards_en_only_rules() -> None:
    editor = PostEditor(source_lang="ja")
    # EN party rule should not rewrite "anggota partai" when source_lang == "ja"
    res = editor.postedit(
        "dia anggota partai besar",
        source_text="彼は大きなparty memberだ",
        source_lang="ja",
    )
    assert "anggota partai" in res
    # EN battle leading lowercase rule must not alter capitalization when source_lang == "ja"
    battle_res = editor.postedit(
        " Menyerang!",
        bucket="BATTLE_LOG",
        source_text=" attack!",
        source_lang="ja",
    )
    assert battle_res.startswith(" Menyerang!")


def test_custom_rules_redos_validator_rejects_bad_and_allows_normal() -> None:
    for bad in ("(a+)+", "(a|aa)+", r"(a)\1", "a" * 513):
        with pytest.raises(ValueError):
            parse_custom_qa_rules_text(f"qa_forbidden_words:\n  - {json.dumps(bad)}\n")

    for bad in (r"(?=a+)b", "(?:a*)+", "a+b*", "(a+)(b+)", "(a+)b+", "a+(b+)"):
        with pytest.raises(ValueError):
            parse_custom_qa_rules_text(f"qa_forbidden_words:\n  - {json.dumps(bad)}\n")

    good_yaml = """\
qa_forbidden_words:
  - "\\\\bfoo\\\\b"
  - "foo|bar"
  - "\\\\b(?:sword|blade)\\\\b"
  - "[a-z]+"
  - "\\\\d{1,4}"
"""
    parsed = parse_custom_qa_rules_text(good_yaml)
    assert len(parsed.qa_forbidden_words) == 5


def test_custom_rules_yaml_alias_bomb_and_strict_json_and_size_limit(tmp_path: Path) -> None:
    bomb = """\
a: &a ["lol", "lol"]
b: &b [*a, *a]
qa_forbidden_words: [*b]
"""
    with pytest.raises(ValueError):
        parse_custom_qa_rules_text(bomb)

    with pytest.raises(ValueError):
        parse_custom_qa_rules_text('{"qa_forbidden_words": [NaN]}')

    big_file = tmp_path / "big.yaml"
    big_file.write_text("#" * (1024 * 1024 + 10), encoding="utf-8")
    with pytest.raises(ValueError):
        load_custom_qa_rules(big_file)
    with pytest.raises(ValueError):
        load_custom_glossary(big_file)


def test_custom_rules_overlay_json_aliases_and_metadata() -> None:
    overlay = json.dumps(
        {
            "schema_version": 1,
            "source_lang": "ja",
            "glossary": {"薬草": "Ramuan"},
            "forbidden_words": [r"\btersebut\b"],
            "qa_rules": [r"\byakni\b"],
            "postedit_rules": [
                {
                    "pattern": "tidak perlu khawatir",
                    "replacement": "tenang saja",
                }
            ],
        }
    )
    rules = parse_custom_qa_rules_text(overlay)
    assert r"\btersebut\b" in rules.qa_forbidden_words
    assert r"\byakni\b" in rules.qa_forbidden_words
    assert len(rules.replacements) == 1
    assert rules.replacements[0]["replacement"] == "tenang saja"
    gloss = parse_custom_glossary_text(overlay)
    assert gloss["薬草"].target == "Ramuan"


def test_qa_jp_ascii_glossary_glued_to_cjk_and_compat_ideograph_leak() -> None:
    style = GameStyleProfile(
        genre_and_tone="RPG santai",
        glossary={
            "HP": GlossaryTerm(target="HP", mode="keep", category="Stats"),
            "MP": GlossaryTerm(target="Mana", mode="translate", category="Stats"),
        },
    )
    unit_keep = _make_unit("最大HPが上昇した。")
    assert "qa_glossary_mismatch" in {
        iss.code
        for iss in check_unit_qa(
            unit_keep,
            "Nyawa maksimum meningkat.",
            style_profile=style,
            source_lang="ja",
            force_no_lingua=True,
        )
    }
    unit_tr = _make_unit("MPを回復する。")
    proj = _make_project([unit_keep, unit_tr])
    report = run_qa(
        proj,
        {
            unit_keep.unit_id: "Nyawa maksimum meningkat.",
            unit_tr.unit_id: "Memulihkan energi.",
        },
        style_profile=style,
        source_lang="ja",
        force_no_lingua=True,
    )
    assert "qa_glossary_mismatch" in report.unit_flags.get(unit_keep.unit_id, ())
    assert "qa_glossary_mismatch" in report.unit_flags.get(unit_tr.unit_id, ())
    # CJK Compatibility Ideograph (U+F900-U+FAFF) must be flagged as JP leak even if in source.
    assert _detect_script_leak("\uf900テスト", "Tes \uf900", source_lang="ja") is not None


def test_custom_rules_allows_optional_branch_group_and_blocks_bad_repeats() -> None:
    parsed = parse_custom_qa_rules_text(
        """\
qa_forbidden_words:
  - "(?:sang )?raja"
  - "(?:di|ke)?sana"
"""
    )
    assert len(parsed.qa_forbidden_words) == 2
    for bad in ("(a|aa)+", "((?:a|b)?)+", "(a+)?", r"(a)\1"):
        with pytest.raises(ValueError):
            parse_custom_qa_rules_text(f"qa_forbidden_words:\n  - {json.dumps(bad)}\n")


def test_cli_export_accepts_source_flag_and_wires_to_run_qa(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import MagicMock

    import lokarpg.cli as cli_mod

    class _CapturedError(RuntimeError):
        pass

    captured: dict[str, str] = {}

    def _spy_run_qa(*_args, **kwargs):
        captured["source_lang"] = kwargs.get("source_lang", "MISSING")
        raise _CapturedError

    monkeypatch.setattr("lokarpg.core.qa.run_qa", _spy_run_qa)
    args = cli_mod.build_parser().parse_args(["export", str(tmp_path), "--source", "ja"])
    assert args.source == "ja"

    sample_unit = _make_unit("Hello world")
    fake_parsed = _make_project([sample_unit])
    monkeypatch.setattr(
        "lokarpg.engines.rm_json.inspector.inspect_project", lambda _p, **_kw: fake_parsed.profile
    )
    monkeypatch.setattr(
        "lokarpg.engines.rm_json.parser.extract_project", lambda _p, **_kw: fake_parsed
    )
    monkeypatch.setattr(cli_mod, "_load_style_profile", lambda _p: None)
    monkeypatch.setattr(
        cli_mod,
        "_resolve_cached_translations",
        lambda _parsed, _cache, **_kw: ({sample_unit.unit_id: "Halo dunia"}, []),
    )
    monkeypatch.setattr(
        "lokarpg.core.layout.apply_layout",
        lambda _parsed, trs, **_kw: MagicMock(translations=dict(trs)),
    )
    with pytest.raises(_CapturedError):
        cli_mod._cmd_export(args)
    assert captured.get("source_lang") == "ja"


def test_postedit_jp_url_does_not_swallow_trailing_jp_punctuation() -> None:
    editor = PostEditor(source_lang="ja")
    raw = "https://example.com/a。 「https://example.com/b」"
    edited = editor.postedit(raw, source_text=raw)
    assert "https://example.com/a." in edited
    assert '"https://example.com/b"' in edited
    assert "。" not in edited
    assert "「" not in edited
    assert "」" not in edited
