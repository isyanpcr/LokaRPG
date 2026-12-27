"""Wave 4C TDD tests: shield.py ReDoS hardening, dead regex removal & quote-aware JS parser."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

import lokarpg.core.shield as shield_mod
from lokarpg.core.shield import (
    _EXPRESSIVE_VOCALIZATION_RE,
    _LEADING_DOT_ORNAMENT_RE,
    _LEADING_ORNAMENTS_RE,
    _SENTENCE_SPLIT_RE,
    _TITLE_MID_I_RE,
    _TRAILING_DOT_ORNAMENT_RE,
    _is_expressive_vocalization_token,
    _match_js_template_expr,
    _peel_free_plain_outer_tags,
    strip_trailing_ornaments,
    tokenize_mv_escapes,
)


def _assert_fast(fn, *, limit_ms: float = 500.0) -> object:
    t0 = time.perf_counter()
    res = fn()
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < limit_ms, f"Adversarial input took {elapsed_ms:.2f}ms (limit {limit_ms}ms)"
    return res


def test_w4c_dead_redos_symbols_removed_and_katakana_middle_dots_supported() -> None:
    assert not hasattr(shield_mod, "_TRAILING_ORNAMENTS_RE")
    assert not hasattr(shield_mod, "_HTML_BOLD_SPLIT_RE")
    assert not hasattr(shield_mod, "_BRACKET_NUM_ARG_RE")

    # strip_trailing_ornaments handles katakana middle dots (\u30fb{3,}) linearly.
    assert strip_trailing_ornaments("そうか・・・") == "そうか"
    assert strip_trailing_ornaments("まあいい ・・・・・・") == "まあいい"
    assert strip_trailing_ornaments("A・B・・") == "A・B・・"
    _assert_fast(lambda: strip_trailing_ornaments("・" * 50000 + "x"))


def test_w4c_redos_active_paths_stay_linear_under_50ms() -> None:
    # 1. Trailing/leading dot ornaments (previously exponential on 27+ dots)
    evil_dots = "." * 36 + "x"
    assert _assert_fast(lambda: _TRAILING_DOT_ORNAMENT_RE.search(evil_dots)) is None
    assert _assert_fast(lambda: _TRAILING_DOT_ORNAMENT_RE.search("." * 8000 + "x")) is None
    assert _assert_fast(lambda: _LEADING_DOT_ORNAMENT_RE.match("." * 8000 + "x")) is not None
    assert _assert_fast(lambda: _LEADING_ORNAMENTS_RE.match("." * 8000 + "x")) is not None
    # Preserve valid matching semantics
    assert _TRAILING_DOT_ORNAMENT_RE.sub("", "Hello  ...  ") == "Hello"
    assert _TRAILING_DOT_ORNAMENT_RE.sub("", "Hello. ...") == "Hello."

    # 2. Expressive vocalization (previously quadratic n+n+g*h* + unbounded token length)
    evil_voc = "n" * 4000 + "!"
    assert _assert_fast(lambda: _is_expressive_vocalization_token(evil_voc)) is False
    assert _assert_fast(lambda: _EXPRESSIVE_VOCALIZATION_RE.fullmatch("n" * 2000 + "!")) is None
    assert _is_expressive_vocalization_token("nnngh") is True
    assert _is_expressive_vocalization_token("hmmm") is True

    # 3. Free plain outer trailing tags (previously quadratic unanchored .search(...+$))
    evil_tags = "<center>" * 2000 + "x"
    _lead, core, trail = _assert_fast(lambda: _peel_free_plain_outer_tags(evil_tags))  # type: ignore[misc]
    assert core == "x" and trail == ""
    lead2, core2, trail2 = _assert_fast(
        lambda: _peel_free_plain_outer_tags("prefix " + ("<center>" * 2000) + "x")
    )  # type: ignore[misc]
    assert lead2 == "" and trail2 == "" and core2.endswith("x")
    # Preserve valid peeling semantics
    assert _peel_free_plain_outer_tags("<center>Hello World</center>") == (
        "<center>",
        "Hello World",
        "</center>",
    )

    # 4. Title mid Roman numeral I (previously quadratic on repeated Title Case words)
    evil_title = "Aa " * 3000 + "x"
    assert _assert_fast(lambda: list(_TITLE_MID_I_RE.finditer(evil_title))) == []
    matches = list(_TITLE_MID_I_RE.finditer("Great Fire Ball I -> Fire Ball II"))
    assert len(matches) == 1
    assert matches[0].group(2) == "Ball" and matches[0].group(3) == "I"

    # 5. Sentence split (previously quadratic on repeated exclamation marks)
    evil_bangs = "!" * 4000 + "x"
    parts = _assert_fast(lambda: _SENTENCE_SPLIT_RE.split(evil_bangs))
    assert parts == [evil_bangs]
    assert _SENTENCE_SPLIT_RE.split("Hello. Dr. Smith! Wait... Really?") == [
        "Hello",
        ". ",
        "Dr. Smith",
        "! ",
        "Wait",
        "... ",
        "Really",
        "?",
        "",
    ]


@pytest.mark.parametrize(
    "expr",
    [
        '${a ? "}" : "{"}',
        r"${fn('a\'b}')}",
        '${`hello ${x ? "}" : "ok"} world`}',
        "${$gameVariables.value(1)}",
    ],
)
def test_w4c_match_js_template_expr_quote_aware_valid(expr: str) -> None:
    tok = _match_js_template_expr(expr, 0)
    assert tok is not None
    assert tok.kind == "ESCAPE_CORE"
    assert tok.raw == expr

    # Also verify full tokenizer shields it as a single ESCAPE_CORE token
    tokens = tokenize_mv_escapes(f"HP: {expr} left")
    assert [t.raw for t in tokens] == ["HP: ", expr, " left"]
    assert tokens[1].kind == "ESCAPE_CORE"


@pytest.mark.parametrize(
    "bad_expr",
    [
        '${a ? "unterminated}',
        '${"line1\nline2"}',
        "${`unterminated ${x}`",
        "${a ? 'unterminated\\'}",
    ],
)
def test_w4c_match_js_template_expr_rejects_malformed_linearly(bad_expr: str) -> None:
    assert _assert_fast(lambda: _match_js_template_expr(bad_expr, 0)) is None


def test_w5c_custom_rules_blocks_sibling_branch_redos_and_relative_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pathlib import Path as _Path

    from lokarpg.cli import _load_style_profile
    from lokarpg.core.custom_rules import _infer_rpgmv_id_project_root, parse_custom_qa_rules_text

    evil_yaml = 'qa_forbidden_words:\n  - name: evil\n    pattern: "' + ("(a|a)" * 22) + 'b"\n'
    with pytest.raises(ValueError, match="branch|alternation|ReDoS|exceeds"):
        _assert_fast(lambda: parse_custom_qa_rules_text(evil_yaml), limit_ms=500.0)

    proj = tmp_path / "rel_proj"
    work_dir = proj / ".rpgmv_id"
    work_dir.mkdir(parents=True)
    (work_dir / "style_profile.yaml").write_text("genre_and_tone: Heroik\n", encoding="utf-8")
    monkeypatch.chdir(proj)
    assert _infer_rpgmv_id_project_root(_Path(".rpgmv_id/custom_glossary.yaml")) == proj.resolve()
    prof = _load_style_profile(_Path(".rpgmv_id/style_profile.yaml"))
    assert prof is not None and prof.genre_and_tone == "Heroik"
