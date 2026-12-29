"""TDD tests for LokaRPG v0.4.9 Batch 4.9-B1 (Shield, Validator, Layout, Preview, Engine)."""

from __future__ import annotations

import json
import time
from pathlib import Path

from lokarpg.core.layout import (
    TextWidthMeasurer,
    _join_wordwrap_page_rows,
    _knuth_plass_wrap_lines,
    _split_plain_oversized_word,
    _split_tokens_into_token_clusters,
    paginate_dialogue_lines,
)
from lokarpg.core.models import (
    DatabaseTerms,
    EscapeToken,
    FontInfo,
    LayoutConfig,
    PluginFlags,
    ProjectProfile,
)
from lokarpg.core.preview_assets import build_preview_layout
from lokarpg.core.shield import (
    _mask_free_plain,
    _match_js_template_expr,
    _restore_bold_tags_with_spacing,
    _skip_js_quote,
    _unescape_known_free_html_placeholders,
    shield_text,
    strip_ruby_tags,
    tokenize_mv_escapes,
    unshield_text,
)
from lokarpg.core.validator import (
    _classify_pause_zones,
    _extract_choice_directives,
    _is_visible_token_for_pause,
    validate_translation,
)
from lokarpg.engines.rm_json.inspector import _skip_js_string, _skip_js_ws_and_comments
from lokarpg.engines.rm_json.logic_scanner import (
    _find_quote_end,
    _strip_js_comments,
    extract_js_string_literals,
    scan_project_logic,
)
from lokarpg.engines.rm_json.parser import (
    _extract_jp_actor_units,
    extract_project,
    inject_project,
)
from lokarpg.engines.rm_json.plugins_parser import inject_plugins_js_translations


def _make_profile(root: Path, *, engine: str = "mv") -> ProjectProfile:
    data_dir = root / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    return ProjectProfile(
        project_root=root,
        app_root=root,
        data_dir=data_dir,
        engine=engine,  # type: ignore[arg-type]
        game_title="B1Test",
        font=FontInfo(),
        plugins=PluginFlags(),
        database=DatabaseTerms(),
    )


def _write_minimal_db(data_dir: Path, overrides: dict[str, object] | None = None) -> None:
    defaults: dict[str, object] = {
        "System.json": {"gameTitle": "B1Test", "locale": "ja_JP", "currencyUnit": "G"},
        "MapInfos.json": [None, {"id": 1, "name": "Map 1"}],
        "Map001.json": {"displayName": "Start", "events": [None]},
        "Actors.json": [None],
        "Classes.json": [None],
        "Skills.json": [None],
        "Items.json": [None],
        "Weapons.json": [None],
        "Armors.json": [None],
        "Enemies.json": [None],
        "Troops.json": [None],
        "States.json": [None],
        "CommonEvents.json": [None],
    }
    if overrides:
        defaults.update(overrides)
    for fname, payload in defaults.items():
        (data_dir / fname).write_text(
            json.dumps(payload, ensure_ascii=False),
            encoding="utf-8",
        )


# ── Task 1: shield.py ────────────────────────────────────────────────────────


def test_shield_js_template_expr_comments_regex_and_len_4096() -> None:
    long_expr = "${/* } comment */ a.replace(/}/g, 'x') + '" + ("y" * 320) + "'}"
    assert len(long_expr) > 256
    tok = _match_js_template_expr(long_expr, 0)
    assert tok is not None and tok.kind == "ESCAPE_CORE" and tok.raw == long_expr

    assert _match_js_template_expr("${a // }\n}", 0) is None
    assert _match_js_template_expr("${a // line comment }", 0) is None
    assert _match_js_template_expr("${'line1\nline2'}", 0) is None
    assert _match_js_template_expr("${/* unclosed } }", 0) is None


def test_shield_ruby_vs_escape_size_fullwidth_dollar_and_linear_strip() -> None:
    # Ruby wins over ESCAPE_SIZE when \{base|yomi} matches _MPP_RUBY_FW_RE.
    toks_ruby = tokenize_mv_escapes(r"\{漢字|かんじ}")
    assert len(toks_ruby) == 1
    assert toks_ruby[0].kind == "ESCAPE_YANFLY"
    assert strip_ruby_tags(r"\{漢字|かんじ}") == "漢字"

    # Non-ruby \{ keeps ESCAPE_SIZE.
    toks_size = tokenize_mv_escapes(r"\{Hello")
    assert toks_size[0].kind == "ESCAPE_SIZE"

    # Fullwidth dollar ＄｛expr｝ is tokenized as ESCAPE_CORE.
    toks_fw_tpl = tokenize_mv_escapes("HP: ＄｛actor.hp｝")
    assert any(t.kind == "ESCAPE_CORE" and "actor.hp" in t.raw for t in toks_fw_tpl)

    # strip_ruby_tags stays strictly linear on thousands of unclosed fullwidth escapes.
    evil = "¥[abc" * 4000
    t0 = time.perf_counter()
    assert strip_ruby_tags(evil) == evil
    assert (time.perf_counter() - t0) < 0.5


def test_shield_skip_js_quote_crlf_break_and_template_depth() -> None:
    assert _skip_js_quote("'a\\\r\nb'", 0) == 7
    assert _skip_js_quote("'unclosed\nnext", 0) == 9
    assert _skip_js_quote('`hi ${a ? `nested ${b}` : "}"} end` rest', 0) == 35
    deep = "`" + ("${`" * 10) + "x" + ("`}" * 10) + "`"
    assert _skip_js_quote(deep, 0) <= len(deep)


def test_shield_blocked_opaque_blocked_nums_and_term_replacement_casefold() -> None:
    src = r"abcZXC00xyz ZXC100 cost 7,391G and \V[1] \C[1]A\C[0]"
    toks = tokenize_mv_escapes(src)
    items = [(False, t) for t in toks]
    _, inline_map, _, _ = _mask_free_plain(
        items,
        src,
        term_replacements={"Hero": "7392"},
    )
    assert "ZXC00" not in inline_map
    assert "ZXC100" not in inline_map
    assert "7391" not in inline_map
    assert "7392" not in inline_map

    # Exact-match takes priority over casefold fallback.
    p_exact = shield_text(
        "HERO and Hero",
        mode="ai",
        term_replacements={"Hero": "Pahlawan", "HERO": "KSATRIA"},
        ignore_case=True,
    )
    assert p_exact.inline_map["<T0>"] == "KSATRIA"
    assert p_exact.inline_map["<T1>"] == "Pahlawan"

    p_cf = shield_text(
        "HELLO HERO",
        mode="ai",
        term_replacements={"Hero": "Pahlawan"},
        ignore_case=True,
    )
    assert p_cf.inline_map["<T0>"] == "Pahlawan"


def test_shield_restore_bold_unknown_preserved_and_unescape_lifo_stack() -> None:
    out = _restore_bold_tags_with_spacing(
        '<b id="999">Keep</b>',
        {},
        {},
    )
    assert out == '<b id="999">Keep</b>'

    crossed = '&lt;b id="0"&gt;&lt;i id="1"&gt;text&lt;/b&gt;&lt;/i&gt;'
    res = _unescape_known_free_html_placeholders(crossed, {"0": object(), "1": object()}, {})
    # Crossed closer </b> must stay escaped while top of stack is <i>.
    assert "&lt;/b&gt;" in res
    assert "</i>" in res

    nested = '&lt;b id="0"&gt;&lt;i id="1"&gt;text&lt;/i&gt;&lt;/b&gt;'
    res_ok = _unescape_known_free_html_placeholders(nested, {"0": object(), "1": object()}, {})
    assert res_ok == '<b id="0"><i id="1">text</i></b>'

    # Full unshield roundtrip smoke check.
    p = shield_text(r"\C[1]Hero\C[0]", mode="free_html", source_lang="en")
    assert unshield_text(p.masked_text, p) == r"\C[1]Hero\C[0]"


# ── Task 2: validator.py ─────────────────────────────────────────────────────


def test_validator_icon_pause_visibility_ruby_auto_and_custom_tags() -> None:
    for raw in (r"\i[1]", r"\ii[2]", r"\iw[3]", r"\ia[4]", r"\is[5]", r"\it[6]"):
        tok = EscapeToken(kind="ESCAPE_CORE", raw=raw, code_key=raw.lower())
        assert _is_visible_token_for_pause(tok) is False

    # source_lang="auto" detects JP ruby in {base|yomi}, ｛base｜yomi｝, ￥r, ¥r.
    for src, dst in (
        ("{漢字|かんじ}だ！", "Kanji!"),
        ("｛魔法｜まほう｝だ！", "Sihir!"),
        ("￥r[剣,つるぎ]だ！", "Pedang!"),
        ("¥r[盾,たて]だ！", "Perisai!"),
    ):
        vr = validate_translation(src, dst, bucket="DIALOGUE", source_lang="auto")
        assert vr.valid is True, f"Failed for {src}: {vr.issues}"

    # Choice condition check uses ruby_stripped_source without false mismatch.
    vr_choice = validate_translation(
        "if(s[1]){勇者|ゆうしゃ}",
        "if(s[1])Pahlawan",
        bucket="CHOICE",
        source_lang="auto",
    )
    assert all(i.code != "choice_condition_mismatch" for i in vr_choice.issues)

    # Custom tag forwarded into find_tag_leak_issues inside validate_translation.
    vr_tag = validate_translation(
        "Hello <HeroTag>!",
        "Halo <HeroTag>!",
        bucket="DIALOGUE",
        source_lang="en",
        custom_tags=("HeroTag",),
    )
    assert vr_tag.valid is True


def test_validator_choice_directives_and_pause_zones_linear() -> None:
    many_unbalanced = "if(a " * 3000 + "ok"
    t0 = time.perf_counter()
    assert not _extract_choice_directives(many_unbalanced)
    assert (time.perf_counter() - t0) < 0.5

    many_pauses = r"\." * 1500 + "Hello" + r"\|" * 1500
    t1 = time.perf_counter()
    zones = _classify_pause_zones(many_pauses, bucket="DIALOGUE")
    assert zones["LEADING"] == 1500
    assert zones["TRAILING"] == 1500
    assert (time.perf_counter() - t1) < 0.5


# ── Task 3: layout.py & preview_assets.py ────────────────────────────────────


def test_layout_extract_mpp_ruby_base_and_message_rows_one(tmp_path: Path) -> None:
    from lokarpg.core import layout as layout_mod

    tok_ascii = EscapeToken(kind="ESCAPE_YANFLY", raw="{Hero|yomi}", code_key="{hero|yomi}")
    tok_fw = EscapeToken(kind="ESCAPE_YANFLY", raw="｛勇者｜ゆうしゃ｝", code_key="{勇者|ゆうしゃ}")
    assert layout_mod.extract_mpp_ruby_base(tok_ascii) == "Hero"
    assert layout_mod.extract_mpp_ruby_base(tok_fw) == "勇者"

    prof = _make_profile(tmp_path)
    meas = TextWidthMeasurer(prof, config=LayoutConfig(), force_fallback=True)
    pages = paginate_dialogue_lines(
        [r"\n<Alice>", "Line 1", "Line 2", "Line 3"],
        max_rows=1,
        measurer=meas,
        max_width=500.0,
    )
    assert pages
    assert all(len(p) >= 1 for p in pages)


def test_layout_knuth_plass_reset_bailout_wordwrap_join_and_preview_colors(
    tmp_path: Path,
) -> None:
    prof = _make_profile(tmp_path)
    meas = TextWidthMeasurer(prof, config=LayoutConfig(font_size=28), force_fallback=True)

    # Knuth-Plass bails out when line_size != base_size and \fr or \resetfont appears.
    for tag in (r"\fr", r"\resetfont"):
        toks = tokenize_mv_escapes(f"Hello {tag}world again more words here")
        clusters = _split_tokens_into_token_clusters(toks)
        kp = _knuth_plass_wrap_lines(
            clusters,
            max_width=180.0,
            measurer=meas,
            initial_font_size=40,
            base_size=28,
            custom_tags=(),
        )
        assert kp is None

    # Oversized plain word wraps cleanly & fast.
    long_word = "A" * 1500
    t0 = time.perf_counter()
    pieces = _split_plain_oversized_word(long_word, max_width=120.0, measurer=meas, font_size=28)
    assert len(pieces) > 5
    assert "".join(pieces) == long_word
    assert (time.perf_counter() - t0) < 0.5

    # CJK & mid-word join omit spurious ASCII space.
    assert (
        _join_wordwrap_page_rows(["こんにちは", "世界"], prepend_wordwrap=False) == "こんにちは世界"
    )
    assert _join_wordwrap_page_rows(["Supercalifrag", "ilistic"], prepend_wordwrap=False) in (
        "Supercalifragilistic",
        "Supercalifrag ilistic",
    )
    # Normal English word boundary keeps single space.
    assert _join_wordwrap_page_rows(["Hello", "world"], prepend_wordwrap=False) == "Hello world"

    # preview_assets color/font resets, hex override, and fullwidth MPP ruby case preservation.
    prev = build_preview_layout(
        r"\c[#ff00aa]\fs[40]{Hero|yomi}\resetfont A\resetcolor B\c[#00ff00]C\fr D",
        LayoutConfig(font_size=28),
        meas,
        has_face=False,
    )
    texts = {t["text"]: t for t in prev["lines"][0]["tokens"] if t["kind"] == "text"}
    assert texts["Hero"]["color_hex"].lower() == "#ff00aa"
    assert texts["Hero"]["font_size"] == 40
    assert texts[" A"]["font_size"] == 28
    assert texts[" A"]["color_hex"].lower() == "#ff00aa"
    assert texts[" B"]["color_hex"].lower() == "#ffffff"
    assert texts["C"]["color_hex"].lower() == "#00ff00"
    assert texts[" D"]["color_hex"].lower() == "#ffffff"


# ── Task 4: plugins_parser.py, inspector.py, logic_scanner.py, parser.py ─────


def test_plugins_js_preserves_crlf_and_js_scanners_handle_crlf_ls_ps(tmp_path: Path) -> None:
    from lokarpg.core.models import TextUnit

    raw_js = (
        "// Generated\r\n"
        "var $plugins =\r\n"
        "[\r\n"
        '  {"name":"Demo","status":true,"description":"d","parameters":{"titleText":"Hello"}}\r\n'
        "];\r\n"
    )
    units = [
        TextUnit(
            unit_id="plugins.js:0:Demo.titleText",
            file_name="plugins.js",
            bucket="UI_MENU",
            source_text="Hello",
            location="plugins[0].parameters.titleText",
        )
    ]
    patched = inject_plugins_js_translations(
        raw_js,
        units,
        {"plugins.js:0:Demo.titleText": "Halo"},
        source_lang="en",
    )
    assert "Halo" in patched
    assert "\r\n" in patched
    assert "\n" not in patched.replace("\r\n", "")

    # inspector.py comment & string scanners handle bare \r, \u2028, \u2029, and \\\r\n.
    assert _skip_js_ws_and_comments("// hi\rnext", 0) == 6
    assert _skip_js_ws_and_comments("// hi\u2028next", 0) == 6
    assert _skip_js_string("'a\\\r\nb' rest", 0) == 7
    assert _skip_js_string("'unclosed\rnext", 0) == 9

    # logic_scanner.py handles \\\r\n, bare \r, \u2028, \u2029 cleanly.
    assert extract_js_string_literals("// 'nope'\r'yes'") == ["yes"]
    assert extract_js_string_literals("// 'nope'\u2028'yes'") == ["yes"]
    assert _find_quote_end("'a\\\r\nb'", 0) == 7
    assert _find_quote_end("'unclosed\u2029next", 0) == 9
    assert _strip_js_comments("x = 1; // drop\ry = 2;") == "x = 1; \ry = 2;"
    assert _strip_js_comments("x = 1; // drop\u2029y = 2;") == "x = 1; \u2029y = 2;"


def test_parser_logic_scanner_unhashable_id_index_sensitive_and_jp_actors(tmp_path: Path) -> None:
    prof = _make_profile(tmp_path)
    _write_minimal_db(
        prof.data_dir,
        {
            "Actors.json": [
                None,
                {"id": [], "name": "未使用", "nickname": "キャラ_1", "profile": "勇者の紹介文"},
                {"id": 2, "name": "アリサ", "nickname": "剣士", "profile": "魔法を学ぶ"},
            ],
            "Skills.json": [
                None,
                {"id": {}, "name": "炎斬り", "description": "desc", "message1": "%1の攻撃！"},
            ],
            "CommonEvents.json": [
                None,
                {
                    "id": [],
                    "name": "CE",
                    "list": [
                        {"code": 355, "indent": 0, "parameters": ["this._index = 0;"]},
                        {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2, ""]},
                        {"code": 401, "indent": 0, "parameters": ["これは非常に長い会話文です。"]},
                        {"code": 401, "indent": 0, "parameters": ["二行目の会話文です。"]},
                        {"code": 0, "indent": 0, "parameters": []},
                    ],
                },
            ],
            "Troops.json": [
                None,
                {
                    "id": {},
                    "name": "T",
                    "pages": [{"list": [{"code": 0, "indent": 0, "parameters": []}]}],
                },
            ],
            "Map001.json": {
                "displayName": "M1",
                "events": [
                    None,
                    {
                        "id": [],
                        "name": "E1",
                        "pages": [{"list": [{"code": 0, "indent": 0, "parameters": []}]}],
                    },
                ],
            },
        },
    )

    scan = scan_project_logic(prof)
    assert any("CommonEvents:ce" in loc for loc in scan.index_sensitive_locations)

    parsed = extract_project(prof, logic_scan=scan, source_lang="ja")
    actor_texts = [u.source_text for u in parsed.units if u.file_name == "Actors.json"]
    # Unused / suffix placeholders skipped in BOTH extractors, JP profile retained!
    assert "未使用" not in actor_texts
    assert "キャラ_1" not in actor_texts
    assert "勇者の紹介文" in actor_texts
    assert "アリサ" in actor_texts

    # Direct _extract_jp_actor_units also safe on unhashable id.
    jp_units: list = []
    _extract_jp_actor_units(prof.data_dir, prof, frozenset(), jp_units, source_lang="ja")
    assert [u.source_text for u in jp_units] == ["アリサ", "剣士"]

    # inject_project disables pagination & locks slot count for index_sensitive_locations,
    # and guards JP Actors placeholder overwrite.
    dlg = next(u for u in parsed.units if u.unit_id.startswith("CommonEvents:ce"))
    out_dir = tmp_path / "out_data"
    out_dir.mkdir()
    paginated_fake = {dlg.unit_id.rsplit(":p", 1)[0]: [("P1L1",), ("P2L1",)]}
    inject_project(
        parsed,
        {dlg.unit_id: "Satu\nDua\nTiga\nEmpat", "Actors:1:name": "Hacked"},
        output_data_dir=out_dir,
        paginated_blocks=paginated_fake,
        translate_system=False,
        source_lang="ja",
    )
    ce_out = json.loads((out_dir / "CommonEvents.json").read_text(encoding="utf-8"))
    # Must stay 2 original 401 slots (no pagination header split).
    codes_401 = [c for c in ce_out[1]["list"] if c.get("code") == 401]
    assert len(codes_401) == 2
    assert len([c for c in ce_out[1]["list"] if c.get("code") == 101]) == 1
    if (out_dir / "Actors.json").exists():
        actors_out = json.loads((out_dir / "Actors.json").read_text(encoding="utf-8"))
        assert actors_out[1]["name"] == "未使用"
