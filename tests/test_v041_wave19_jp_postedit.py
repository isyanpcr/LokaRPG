"""Wave 19 tests for JP choonpu dash and ASCII ellipsis normalization in postedit."""

from __future__ import annotations

import pytest

from lokarpg.l10n.en_id.postedit import (
    PostEditor,
    _normalize_jp_span_preserving_urls,
    postedit_indonesian,
)


@pytest.mark.parametrize(
    ("raw", "source", "expected"),
    [
        ("Tungguーー", "待ってーー", "Tunggu\u2014"),
        ("Tungguーーー!", "待ってーーー！", "Tunggu\u2014!"),
        ("Ayoーーーーpergi", "さあーーーー行こう", "Ayo\u2014pergi"),
    ],
)
def test_jp_choonpu_runs_normalize_to_em_dash(raw: str, source: str, expected: str) -> None:
    editor = PostEditor(source_lang="ja")
    assert editor.postedit(raw, source_text=source) == expected


def test_jp_single_choonpu_is_preserved_for_qa_leak_detection() -> None:
    editor = PostEditor(source_lang="ja")
    assert editor.postedit("Ada apa nihー?", source_text="なんだよー？") == "Ada apa nihー?"
    assert editor.postedit("ラーメン", source_text="ラーメン") == "ラーメン"


@pytest.mark.parametrize(
    ("raw", "source", "expected"),
    [
        ("Apa.... ya?", "何……かな？", "Apa... ya?"),
        ("Tunggu......", "待って……", "Tunggu..."),
        ("Tunggu...", "待って…", "Tunggu..."),
        ("Tunggu..", "待って..", "Tunggu.."),
        ("Tungguーー...... sebentar", "待ってーー……少し", "Tunggu\u2014... sebentar"),
        # Trailing ellipsis triggers strip_dash_before_ellipsis once ーー becomes —.
        ("Tungguーー......", "待ってーー……", "Tunggu..."),
    ],
)
def test_jp_ascii_ellipsis_runs_collapse_to_three_dots(
    raw: str, source: str, expected: str
) -> None:
    editor = PostEditor(source_lang="ja")
    assert editor.postedit(raw, source_text=source) == expected


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/a----b",
        "https://example.com/aーーb",
        "https://sozaino.site/archives/18311",
    ],
)
def test_jp_urls_are_not_mutated_by_choonpu_or_ellipsis_rules(url: str) -> None:
    editor = PostEditor(source_lang="ja")
    raw = f"Cek {url} yaーー!"
    edited = editor.postedit(raw, source_text=f"こちら {url} だよーー！")
    assert url in edited
    assert edited.endswith("ya\u2014!")


def test_normalize_jp_span_preserving_urls_skips_ellipsis_in_url() -> None:
    url = "https://example.com/a....b"
    assert _normalize_jp_span_preserving_urls(f"Cek {url} yaーー....") == f"Cek {url} ya\u2014..."


def test_jp_choonpu_and_ellipsis_do_not_run_for_en_source() -> None:
    assert postedit_indonesian("Waitーー", source_text="Waitーー", source_lang="en") == "Waitーー"
    assert (
        postedit_indonesian("Mungkinkah......", source_text="Maybe......", source_lang="en")
        == "Mungkinkah......"
    )
    assert (
        postedit_indonesian("Apa.... ya?", source_text="What.... now?", source_lang="en")
        == "Apa.... ya?"
    )


def test_jp_escaped_dots_stay_intact() -> None:
    editor = PostEditor(source_lang="ja")
    raw = r"Tunggu\.\.\.\. sebentarーー"
    edited = editor.postedit(raw, source_text=r"待って\.\.\.\. 少しーー")
    assert r"\.\.\.\." in edited
    assert edited.endswith("sebentar\u2014")
