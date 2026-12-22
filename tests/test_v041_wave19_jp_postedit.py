"""Wave 19 tests for JP choonpu dash and ASCII ellipsis normalization in postedit."""

from __future__ import annotations

import pytest

from lokarpg.l10n.en_id.postedit import (
    PostEditor,
    _normalize_jp_span_preserving_urls,
    normalize_jp_punctuation_preserving_urls,
    postedit_indonesian,
)


@pytest.mark.parametrize(
    ("raw", "source", "expected"),
    [
        ("Tungguーー", "待ってーー", "Tunggu\u2014"),
        ("Tungguーーー!", "待ってーーー！", "Tunggu\u2014!"),
        ("Ayoーーーーpergi", "さあーーーー行こう", "Ayo\u2014pergi"),
        ("Tunggu――", "待って――", "Tunggu\u2014"),
        ("Tunggu－－", "待って－－", "Tunggu\u2014"),
        ("Tungguー―", "待ってー―", "Tunggu\u2014"),
        ("Tunggu―ー", "待って―ー", "Tunggu\u2014"),
        ("Tunggu\u2014ー", "待って――", "Tunggu\u2014"),
        ("Tunggu\u2014\u2014", "待って――", "Tunggu\u2014"),
    ],
)
def test_jp_choonpu_runs_normalize_to_em_dash(raw: str, source: str, expected: str) -> None:
    editor = PostEditor(source_lang="ja")
    assert editor.postedit(raw, source_text=source) == expected


@pytest.mark.parametrize(
    ("raw", "source", "expected"),
    [
        ("Ada apa nihー?", "なんだよー？", "Ada apa nih?"),
        ("Ada apa nihー？", "なんだよー？", "Ada apa nih?"),
        ("Haloー", "ハロー", "Halo"),
        ("Okeー!", "オッケー！", "Oke!"),
        ("Ayoー sekarang", "さあー今", "Ayo sekarang"),
        ("Ayoー…", "さあー…", "Ayo..."),
        ("Ayoー\u2014", "さあーー", "Ayo\u2014"),
    ],
)
def test_jp_single_trailing_choonpu_after_latin_is_stripped(
    raw: str, source: str, expected: str
) -> None:
    editor = PostEditor(source_lang="ja")
    assert editor.postedit(raw, source_text=source) == expected


def test_jp_single_choonpu_after_katakana_is_preserved() -> None:
    editor = PostEditor(source_lang="ja")
    assert editor.postedit("ラーメン", source_text="ラーメン") == "ラーメン"
    assert editor.postedit("アリス・ボブ", source_text="アリス・ボブ") == "アリス・ボブ"


@pytest.mark.parametrize(
    ("raw", "source", "expected"),
    [
        ("Apa.... ya?", "何……かな？", "Apa... ya?"),
        ("Tunggu......", "待って……", "Tunggu..."),
        ("Tunggu...", "待って…", "Tunggu..."),
        ("Tunggu…", "待って…", "Tunggu..."),
        ("Tunggu……", "待って……", "Tunggu..."),
        ("Tunggu・・・・・・", "待って・・・・・・", "Tunggu..."),
        ("Ya······", "ええ・・・・・・", "Ya..."),
        ("Tunggu···", "待って・・・", "Tunggu..."),
        ("Halo (´・ω・｀)", "こんにちは (´・ω・｀)", "Halo (´・ω・｀)"),
        ("Delca......,", "デルカ……、", "Delca..."),
        ("Delca......、", "デルカ……、", "Delca..."),
        ("Delca... , aku", "デルカ…、私", "Delca... Aku"),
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
        "https://example.com/a――b",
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
    url_ell = "https://example.com/a…b"
    assert (
        _normalize_jp_span_preserving_urls(f"Cek {url_ell} yaーー…") == f"Cek {url_ell} ya\u2014..."
    )


def test_normalize_jp_punctuation_preserving_urls_keeps_urls_and_escapes() -> None:
    url = "https://example.com/a――b"
    raw = rf"Cek {url} yaー! \N[1] Delca......, Tunggu・・・・・・"
    expected = rf"Cek {url} ya! \N[1] Delca... Tunggu..."
    assert normalize_jp_punctuation_preserving_urls(raw) == expected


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
    assert postedit_indonesian("Ya······", source_text="Yes······", source_lang="en") == "Ya······"


def test_jp_escaped_dots_stay_intact() -> None:
    editor = PostEditor(source_lang="ja")
    raw = r"Tunggu\.\.\.\. sebentarーー"
    edited = editor.postedit(raw, source_text=r"待って\.\.\.\. 少しーー")
    assert r"\.\.\.\." in edited
    assert edited.endswith("sebentar\u2014")


def test_w3a_jp_latex_quotes_cap_start_and_en_control() -> None:
    ja_editor = PostEditor(source_lang="ja")
    assert (
        ja_editor.postedit("``halo'' dunia", source_text="『こんにちは』世界", bucket="DIALOGUE")
        == "'Halo' dunia"
    )
    assert (
        ja_editor.postedit("``kata baru", source_text="『新しい言葉", bucket="DIALOGUE")
        == "'Kata baru"
    )
    assert (
        ja_editor.postedit("mulai sekarang", source_text="今から始める", bucket="DIALOGUE")
        == "Mulai sekarang"
    )
    assert (
        ja_editor.postedit("mulai sekarang", source_text="…今から始める", bucket="DIALOGUE")
        == "mulai sekarang"
    )
    assert (
        ja_editor.postedit("mulai sekarang", source_text="—今から始める", bucket="DIALOGUE")
        == "mulai sekarang"
    )
    assert (
        ja_editor.postedit("mulai sekarang", source_text="・今から始める", bucket="DIALOGUE")
        == "mulai sekarang"
    )
    assert (
        ja_editor.postedit("mulai sekarang", source_text="今から始める", bucket="BATTLE_LOG")
        == "mulai sekarang"
    )
    assert (
        ja_editor.postedit(
            "lumen naik",
            source_text="lumenが上がる",
            bucket="DIALOGUE",
            protected_terms=("lumen",),
        )
        == "lumen naik"
    )
    # Control EN->ID behavior must stay unchanged.
    assert (
        postedit_indonesian("``hello'' world", source_text="hello world", source_lang="en")
        == "``hello'' world"
    )
    assert (
        postedit_indonesian(
            "starts lower",
            source_text="starts lower",
            source_lang="en",
            bucket="DIALOGUE",
        )
        == "starts lower"
    )
