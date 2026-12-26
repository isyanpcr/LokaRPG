"""Wave 13 TDD regression tests for core engine, shield, validator, layout, rules, QA, builder."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest
from pydantic import ValidationError

from lokarpg.core.builder import (
    OutputBuildError,
    _verify_event_data_invariants,
    apply_delta_patch,
)
from lokarpg.core.custom_rules import (
    _validate_regex_safety,
    compute_free_rules_hash,
    parse_custom_glossary_text,
    parse_custom_qa_rules_text,
)
from lokarpg.core.layout import (
    TextWidthMeasurer,
    _fallback_char_width,
    has_pixel_positioning,
    paginate_dialogue_lines,
    wrap_text_to_lines,
)
from lokarpg.core.models import (
    CostEstimate,
    GameStyleProfile,
    TextUnit,
)
from lokarpg.core.qa import check_unit_qa
from lokarpg.core.script_detect import detect_project_source_lang, has_translatable_script
from lokarpg.core.shield import (
    shield_text,
    split_text_with_terms,
    tokenize_mv_escapes,
    unshield_text,
)
from lokarpg.core.validator import (
    _INTERNAL_TAG_RE,
    validate_translation,
    verify_structure_invariant,
)
from lokarpg.engines.rm_json.external_l10n import (
    _detect_csv_delimiter,
    _parse_hendrix_language_font_size,
    extract_hendrix_csv,
    has_csv_formula_prefix,
    inject_hendrix_csv,
)
from lokarpg.engines.rm_json.inspector import NotMVProjectError, inspect_project
from lokarpg.engines.rm_json.logic_scanner import extract_js_string_literals, scan_project_logic
from lokarpg.engines.rm_json.parser import extract_project, inject_project
from lokarpg.l10n.en_id.postedit import PostEditor


def _make_minimal_mv_game(root: Path, *, plugins_js: str | None = None) -> Path:
    data = root / "data"
    js_dir = root / "js"
    data.mkdir(parents=True, exist_ok=True)
    js_dir.mkdir(parents=True, exist_ok=True)
    (root / "Game.rpgproject").write_text("RPGMV 1.6.2", encoding="utf-8")
    (data / "System.json").write_text(
        json.dumps(
            {
                "gameTitle": "Test",
                "locale": "en_US",
                "currencyUnit": "G",
                "terms": {
                    "basic": [],
                    "commands": [],
                    "params": [],
                    "messages": {},
                },
            }
        ),
        encoding="utf-8",
    )
    (data / "MapInfos.json").write_text(
        json.dumps([None, {"id": 1, "name": "Map 1"}]),
        encoding="utf-8",
    )
    (data / "Map001.json").write_text(
        json.dumps(
            {
                "displayName": "",
                "events": [
                    None,
                    {
                        "id": 1,
                        "name": "EV001",
                        "pages": [
                            {
                                "list": [
                                    {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                                    {"code": 401, "indent": 0, "parameters": ["Hello"]},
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
    if plugins_js is not None:
        (js_dir / "plugins.js").write_text(plugins_js, encoding="utf-8")
    return root


def _make_unit(
    source_text: str,
    *,
    bucket: str = "DIALOGUE",
    speaker: str = "Hero",
    unit_id: str = "u1",
) -> TextUnit:
    return TextUnit(
        unit_id=unit_id,
        file_name="Map001.json",
        bucket=bucket,  # type: ignore[arg-type]
        source_text=source_text,
        speaker=speaker,
        location="Map001:ev1:p0:cmd1",
    )


def _can_create_symlink(tmp_path: Path) -> bool:
    target = tmp_path / "_sym_target.txt"
    link = tmp_path / "_sym_link.txt"
    target.write_text("ok", encoding="utf-8")
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):
        return False
    return True


def test_w13_symlink_escape_data_and_plugins_js(tmp_path: Path) -> None:
    if not _can_create_symlink(tmp_path):
        pytest.skip("Symlinks not supported in this environment")
    outside_json = tmp_path / "outside_map.json"
    outside_json.write_text(
        json.dumps(
            {
                "displayName": "",
                "events": [
                    None,
                    {
                        "id": 1,
                        "name": "EV1",
                        "pages": [
                            {
                                "list": [
                                    {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                                    {"code": 401, "indent": 0, "parameters": ["SECRET_OUTSIDE"]},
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
    outside_js = tmp_path / "outside_plugins.js"
    outside_js.write_text(
        'var $plugins = [{"name":"LEAKED_PLUGIN","status":true,"parameters":{"k":"SECRET"}}];',
        encoding="utf-8",
    )

    game = _make_minimal_mv_game(tmp_path / "game")
    (game / "data" / "Map001.json").unlink()
    os.symlink(outside_json, game / "data" / "Map001.json")
    os.symlink(outside_js, game / "js" / "plugins.js")

    with pytest.raises(NotMVProjectError, match="symlink_escape"):
        inspect_project(game)


def test_w13_validator_internal_tag_re_no_redos() -> None:
    payload_t = "<T" + "1" * 20000
    payload_n = "<N" + "1" * 20000
    t0 = time.process_time()
    assert list(_INTERNAL_TAG_RE.finditer(payload_t)) == []
    assert list(_INTERNAL_TAG_RE.finditer(payload_n)) == []
    elapsed = time.process_time() - t0
    assert elapsed < 1.0, f"Quadratic ReDoS detected: {elapsed:.3f}s"


def test_w13_free_plain_sentinel_adjacent_digits() -> None:
    for src in (r"You got \V[1]00 gold", r"Cost: 1\V[1] gold", r"Lv.\V[1]0 EXP"):
        plan = shield_text(src, mode="free_plain")
        restored = unshield_text(plan.masked_text, plan)
        assert restored == src, f"{src!r} -> {plan.masked_text!r} -> {restored!r}"


def test_w13_ai_placeholder_no_case_insensitive_collision() -> None:
    cases = [
        r"Use <c1> with \C[1]fire\C[0]",
        r"Tag <n1> belongs to \N[1]",
    ]
    for src in cases:
        plan = shield_text(src, mode="ai")
        restored = unshield_text(plan.masked_text, plan)
        assert restored == src, f"{src!r} -> {plan.masked_text!r} -> {restored!r}"


def test_w13_free_html_preserves_literal_html_and_entities() -> None:
    src1 = r'Use <b id="0">bold</b> and \C[1]red\C[0]'
    plan1 = shield_text(src1, mode="free_html")
    assert unshield_text(plan1.masked_text, plan1) == src1

    src2 = "Press &lt;Enter&gt; now"
    plan2 = shield_text(src2, mode="free_html")
    assert unshield_text(plan2.masked_text, plan2) == src2

    # Entity-escaped MT placeholder tags for payload-owned IDs still restore cleanly.
    src3 = r"Use \C[1]red\C[0] now"
    plan3 = shield_text(src3, mode="free_html")
    escaped_mt = plan3.masked_text.replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")
    assert unshield_text(escaped_mt, plan3) == src3


def test_w13_hendrix_csv_crlf_section_marker_and_font_depth(tmp_path: Path) -> None:
    game = _make_minimal_mv_game(
        tmp_path / "game",
        plugins_js=(
            "var $plugins = ["
            '{"name":"Hendrix_Localization","status":true,'
            '"parameters":{"Default Language":"en","Languages":"[]"}}'
            "];"
        ),
    )
    csv_path = game / "game_messages.csv"
    csv_path.write_bytes(
        b"Original,en,ja\r\n"
        b'"\r\n[Map 1]\r\n","\r\n[Map 1]\r\n","\r\n[Map 1]\r\n"\r\n'
        b"Hello,Hello,\xe3\x81\x93\xe3\x82\x93\xe3\x81\xab\xe3\x81\xa1\xe3\x81\xaf\r\n"
    )
    profile = inspect_project(game, source_lang="ja")
    assert profile.external_localization is not None
    assert profile.external_localization.selected_source_language == "ja"
    units, _row_indices = extract_hendrix_csv(profile)
    assert [u.source_text for u in units] == ["こんにちは"]

    out_csv = tmp_path / "out.csv"
    inject_hendrix_csv(profile, {units[0].unit_id: "Halo"}, out_csv)
    raw = out_csv.read_bytes()
    assert b'"\r\n[Map 1]\r\n"' in raw

    # Deeply nested JSON string in Hendrix Languages must not raise RecursionError.
    nested = "[" * 5000 + "]" * 5000
    assert _parse_hendrix_language_font_size({"Languages": nested}, "ja") is None


def test_w13_hendrix_csv_multiline_header_delimiter_and_formula(tmp_path: Path) -> None:
    sample = '"Original\n(Source, key)";"en";"ja"\n"Hello";"Hello";"こんにちは"\n'
    p = tmp_path / "semi.csv"
    p.write_text(sample, encoding="utf-8")
    assert _detect_csv_delimiter(p, "utf-8") == ";"
    assert has_csv_formula_prefix('=HYPERLINK("http://x","y")') is True
    assert has_csv_formula_prefix("\n=1+1") is True
    assert has_csv_formula_prefix("@SUM(A1:A2)") is True
    assert has_csv_formula_prefix("+10% ATK") is True
    assert has_csv_formula_prefix("-5 HP") is True
    assert has_csv_formula_prefix("Normal text") is False


def test_w13_apply_delta_patch_forwards_source_lang(tmp_path: Path) -> None:
    game = _make_minimal_mv_game(
        tmp_path / "game",
        plugins_js=(
            "var $plugins = ["
            '{"name":"Hendrix_Localization","status":true,'
            '"parameters":{"Default Language":"en","Languages":"[]"}}'
            "];"
        ),
    )
    csv_path = game / "game_messages.csv"
    csv_path.write_text("Original,en,ja\nHello,,こんにちは\n", encoding="utf-8")
    delta_path = tmp_path / "delta.json"
    delta_path.write_text(
        json.dumps({"engine": "mv", "entries": []}),
        encoding="utf-8",
    )
    out_zip = tmp_path / "out.zip"
    _, report, _ = apply_delta_patch(game, delta_path, out_zip, source_lang="ja")
    file_names = {entry["file_name"] for entry in report["files"]}
    assert "game_messages.csv" in file_names


def test_w13_logic_scanner_unquoted_jp_357_and_js_depth(tmp_path: Path) -> None:
    game = _make_minimal_mv_game(tmp_path / "mz_game")
    (game / "game.rmmzproject").write_text("RPGMZ 1.8.0", encoding="utf-8")
    (game / "data" / "Map001.json").write_text(
        json.dumps(
            {
                "displayName": "",
                "events": [
                    None,
                    {
                        "id": 1,
                        "name": "EV1",
                        "pages": [
                            {
                                "list": [
                                    {
                                        "code": 357,
                                        "indent": 0,
                                        "parameters": [
                                            "MyPlugin",
                                            "Check",
                                            "Check",
                                            {"keyword": "秘密の合言葉"},
                                        ],
                                    },
                                    {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2, "村長"]},
                                    {"code": 401, "indent": 0, "parameters": ["秘密の合言葉"]},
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
    profile = inspect_project(game, source_lang="ja")
    scan = scan_project_logic(profile)
    assert "秘密の合言葉" in scan.protected_literals

    # Deeply nested template literal must not raise RecursionError.
    deep_js = "${`" * 1200 + "x" + "`}" * 1200
    assert isinstance(extract_js_string_literals(deep_js), list)
    # Regex literal with escaped slash / quotes must not swallow subsequent literal.
    assert "Boss" in extract_js_string_literals(r'if (/http:\/\//.test(x) && name === "Boss") {}')
    assert "Hero" in extract_js_string_literals(
        'var x = a.replace(/"/g, ""); if (name === "Hero") {}'
    )


def test_w13_mz_101_speaker_len_gt_5_roundtrip(tmp_path: Path) -> None:
    game = _make_minimal_mv_game(tmp_path / "mz_speaker")
    (game / "game.rmmzproject").write_text("RPGMZ 1.8.0", encoding="utf-8")
    (game / "js" / "rmmz_core.js").write_text("// stub", encoding="utf-8")
    (game / "data" / "Map001.json").write_text(
        json.dumps(
            {
                "displayName": "",
                "events": [
                    None,
                    {
                        "id": 1,
                        "name": "EV1",
                        "pages": [
                            {
                                "list": [
                                    {
                                        "code": 101,
                                        "indent": 0,
                                        "parameters": ["", 0, 0, 2, "村長", "extra_slot"],
                                    },
                                    {"code": 401, "indent": 0, "parameters": ["こんにちは"]},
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
    profile = inspect_project(game, source_lang="ja")
    parsed = extract_project(profile, source_lang="ja")
    speaker_units = [u for u in parsed.units if u.source_text == "村長"]
    assert len(speaker_units) == 1
    out_data = tmp_path / "out_data"
    out_data.mkdir()
    inject_project(parsed, {speaker_units[0].unit_id: "Kepala Desa"}, out_data)
    patched_map = json.loads((out_data / "Map001.json").read_text(encoding="utf-8"))
    ev_list = patched_map["events"][1]["pages"][0]["list"]
    assert ev_list[0]["parameters"][4] == "Kepala Desa"


def test_w13_jp_hybrid_kanji_numbers_qa() -> None:
    cases = [
        ("10万ゴールド", "100.000 emas"),
        ("3万5000ゴールド", "35.000 emas"),
        ("1万2千ゴールド", "12.000 emas"),
    ]
    for src, dst in cases:
        issues = check_unit_qa(
            _make_unit(src),
            dst,
            source_lang="ja",
            force_no_lingua=True,
        )
        codes = [i.code for i in issues]
        assert "qa_lost_number" not in codes, f"{src} -> {dst}: {codes}"


def test_w13_custom_rules_overflow_yaml_bool_bom_nan_and_cap() -> None:
    with pytest.raises(ValueError):
        _validate_regex_safety("a{99999999999999999999}", label="t")

    glossary = parse_custom_glossary_text("Yes: Ya\nNo: Tidak\nOn: Nyala\nOff: Mati\n")
    assert glossary["Yes"].target == "Ya"
    assert glossary["No"].target == "Tidak"
    assert glossary["On"].target == "Nyala"
    assert glossary["Off"].target == "Mati"

    profile = GameStyleProfile.from_yaml(
        "genre_and_tone: Test\nglossary:\n  Yes:\n    target: Ya\n    mode: translate\n"
    )
    assert "Yes" in profile.glossary

    # mode: translate on non-Actors/Custom category must be preserved.
    profile2 = GameStyleProfile.from_yaml(
        "genre_and_tone: Fantasy\n"
        "glossary:\n"
        "  sword:\n"
        "    target: pedang\n"
        "    mode: translate\n"
        "    category: Items\n"
    )
    assert "sword" in profile2.glossary

    # JSON UTF-8 BOM must be accepted.
    bom_qa = parse_custom_qa_rules_text('\ufeff{"prompt_avoid_words":["test"]}', is_json=True)
    assert "test" in bom_qa.prompt_avoid_words

    # Flagged replacement modes must enforce 512-char cap.
    with pytest.raises(ValueError):
        parse_custom_qa_rules_text(
            json.dumps(
                {
                    "replacements": [
                        {
                            "pattern": "(a)",
                            "replacement": r"\1" * 300,
                            "regex": True,
                            "preserve_initial_case": True,
                        }
                    ]
                }
            ),
            is_json=True,
        )

    # YAML .nan / .inf must be rejected before compute_free_rules_hash.
    with pytest.raises(ValueError):
        qa_nan = parse_custom_qa_rules_text(
            "replacements:\n  - pattern: foo\n    replacement: bar\n    extra: .nan\n"
        )
        compute_free_rules_hash(None, qa_nan)


def test_w13_postedit_honorifics_decade_dimanapun_clitics() -> None:
    editor = PostEditor(source_lang="en")
    for text in ("K-san", "A-chan", "M-sama", "P-chan", "R-sama", "T-kun", "X-rated", "e-girls"):
        assert editor.postedit(text, bucket="DIALOGUE") == text

    for text in (
        "Umurku 20-an.",
        "Usiaku 30-an.",
        "Ada sekitar 20-an koin.",
        "Sekitar 40-an HP.",
    ):
        assert editor.postedit(text, bucket="DIALOGUE") == text

    assert (
        editor.postedit("Aku ikut ke tempat di mana pun kamu pergi.", bucket="DIALOGUE")
        == "Aku ikut ke tempat di mana pun kamu pergi."
    )
    for text in (
        "Tolong pesan aku kopi.",
        "Jangan lupa chat aku nanti ya.",
        "Kalau kamu salah kamu kalah!",
        "Saat dia jalan aku ikut.",
    ):
        assert editor.postedit(text, bucket="DIALOGUE", speaker="Hero") == text

    assert editor.postedit("Suara Anyanya terdengar.", bucket="DIALOGUE") == (
        "Suara Anyanya terdengar."
    )
    ja_editor = PostEditor(source_lang="ja")
    assert ja_editor.postedit("テスト。ＡＢＣ", bucket="DIALOGUE") == "テスト. ABC"


def test_w13_qa_jp_leaks_gagap_and_pronoun_mix() -> None:
    for dst in ("𠀋 muncul", "Batas 〆", "Tahun 〇〇"):
        issues = check_unit_qa(
            _make_unit("𠀋が出た"),
            dst,
            source_lang="ja",
            force_no_lingua=True,
        )
        assert "qa_script_leak" in [i.code for i in issues], f"Missed leak in {dst!r}"

    for dst in ("Tes゠", "【Peringatan】", "Ya、benar。"):
        issues = check_unit_qa(
            _make_unit("𠀋が出た"),
            dst,
            source_lang="ja",
            force_no_lingua=True,
        )
        codes = [i.code for i in issues]
        assert "qa_cjk_punct_residual" in codes, f"Missed CJK punct residual in {dst!r}"
        assert "qa_script_leak" not in codes, f"CJK punct should not trigger script leak: {dst!r}"

    for dst in ("Ke-kenapa?", "Di-dia?", "Me-mereka?", "Ku-kupikir..."):
        issues = check_unit_qa(
            _make_unit("Why?"),
            dst,
            source_lang="en",
            force_no_lingua=True,
        )
        assert "qa_forbidden_format" not in [i.code for i in issues], f"False positive on {dst!r}"

    issues_penemu = check_unit_qa(
        _make_unit("You met that inventor."),
        "Anda bertemu dengan penemu itu.",
        source_lang="en",
        force_no_lingua=True,
    )
    assert "qa_pronoun_mix" not in [i.code for i in issues_penemu]


def test_w13_builder_verify_event_invariants_fail_closed() -> None:
    orig_ce = [{"id": 1, "name": "Test", "list": [{"code": 0, "indent": 0, "parameters": []}]}]
    for bad in ({"corrupt": True}, [None], [{"id": 1, "name": "Test"}]):
        with pytest.raises(OutputBuildError):
            _verify_event_data_invariants(orig_ce, bad, "CommonEvents.json")


def test_w13_models_cost_estimate_rejects_inf() -> None:
    with pytest.raises(ValidationError):
        CostEstimate(
            provider="gemini",
            model_id="gemini-2.5-flash",
            input_tokens=10,
            estimated_output_tokens_min=1,
            estimated_output_tokens_max=2,
            min_usd=float("inf"),
            max_usd=float("inf"),
            pricing_table_date="2026-01-01",
            tokenizer_backend="heuristic",
        )


def test_w13_shield_layout_script_detect_validator_medium_and_low() -> None:
    # Dummy "Maya" must not overwrite Indonesian word "maya".
    p = shield_text("Bob and Alice went home.", mode="free_html", protected_terms=["Bob", "Alice"])
    assert unshield_text("Alex dan bayangan maya pergi ke rumah.", p) == (
        "Bob dan bayangan maya pergi ke rumah."
    )

    # Non-katakana short kanji term must not split compound words.
    parts = split_text_with_terms(tokenize_mv_escapes("大剣と薬草と全回復"), ["剣", "薬", "回復"])
    assert not any(is_term and tok in {"剣", "薬", "回復"} for is_term, tok in parts)

    # Mixed JP+ASCII must validate as ja, not en.
    res = validate_translation("BOSSを倒した！", "ボスを倒した！", source_lang="auto")
    assert res.valid

    # _MZ_SLUG_MACRO_RE must not hijack ordinary English words in brackets.
    assert shield_text("[sigh] I am tired.", mode="free_plain").masked_text == "[sigh] I am tired."

    # {base|ruby} & fullwidth backslash.
    assert any(t.kind != "TEXT" for t in tokenize_mv_escapes("＼V[1]ゴールド"))
    assert any(t.kind != "TEXT" for t in tokenize_mv_escapes("{勇者|ゆうしゃ}は走った"))

    # _verify_102_402_sync when indent key is omitted.
    c102_orig = [
        {"code": 102, "parameters": [["Yes", "No"], 1, 0, 2, 0]},
        {"code": 402, "parameters": [0, "Yes"]},
        {"code": 0, "parameters": []},
    ]
    c102_bad = [
        {"code": 102, "parameters": [["Ya", "Tidak"], 1, 0, 2, 0]},
        {"code": 402, "parameters": [0, "WRONG"]},
        {"code": 0, "parameters": []},
    ]
    assert not verify_structure_invariant(c102_orig, c102_bad).valid

    # script_detect: Chinese != ja, Korean translatable or not wrongly 'en' silent drop.
    zh_lang, _ = detect_project_source_lang(["你好世界", "欢迎来到这个游戏", "开始游戏"])
    assert zh_lang != "ja"
    jp_kanji_lang, _ = detect_project_source_lang(["没収", "沈没", "攻撃", "防御", "装備"])
    assert jp_kanji_lang == "ja"
    assert has_translatable_script("ＡＢＣ", "en")

    # paginate_dialogue_lines splits embedded \n even with word_wrap_mode=False.
    pages = paginate_dialogue_lines(["a\nb\nc\nd\ne"], max_rows=4, word_wrap_mode=False)
    assert len(pages) == 2

    # Odd/even backslash guard in layout.
    assert has_pixel_positioning(r"\\\pop[1]")
    assert _fallback_char_width("★", 28) == pytest.approx(28.0)


def test_w13_cjk_kinsoku_wrap(tmp_path: Path) -> None:
    profile = inspect_project(_make_minimal_mv_game(tmp_path / "kinsoku"))
    meas = TextWidthMeasurer(profile, force_fallback=True)
    wrapped, _end_size = wrap_text_to_lines(
        "ああああああああ。いいいい「うう」",
        max_width=240.0,
        measurer=meas,
    )
    assert all(not line.startswith(("。", "」")) for line in wrapped)
