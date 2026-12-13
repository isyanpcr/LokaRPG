from __future__ import annotations

from pathlib import Path

import pytest

from lokarpg.core.layout import TextWidthMeasurer, paginate_dialogue_lines, wrap_text_to_lines
from lokarpg.core.models import DatabaseTerms, FontInfo, PluginFlags, ProjectProfile


@pytest.fixture
def measurer(tmp_path: Path) -> TextWidthMeasurer:
    profile = ProjectProfile(
        project_root=tmp_path,
        app_root=tmp_path,
        data_dir=tmp_path,
        game_title="Layout test",
        plugins=PluginFlags(),
        font=FontInfo(),
        database=DatabaseTerms(actor_names_by_id={1: "Aldric"}),
    )
    return TextWidthMeasurer(profile, force_fallback=True)


def test_empty_dialogue_wraps_to_no_lines(measurer: TextWidthMeasurer) -> None:
    lines, ending_size = wrap_text_to_lines("", max_width=120, measurer=measurer)

    assert lines == []
    assert ending_size == measurer.config.font_size


def test_whitespace_only_dialogue_wraps_to_no_lines(measurer: TextWidthMeasurer) -> None:
    lines, ending_size = wrap_text_to_lines("  \t  ", max_width=120, measurer=measurer)

    assert lines == []
    assert ending_size == measurer.config.font_size


def test_long_unbroken_token_is_split_without_losing_text(
    measurer: TextWidthMeasurer,
) -> None:
    token = "A" * 80

    lines, _ = wrap_text_to_lines(token, max_width=100, measurer=measurer)

    assert len(lines) > 1
    assert "".join(lines) == token
    assert all(line and measurer.measure_line(line) <= 100 for line in lines)


def test_actor_name_escape_stays_atomic_when_wrapped(measurer: TextWidthMeasurer) -> None:
    lines, _ = wrap_text_to_lines(
        r"Pembuka panjang \N[1] penutup panjang",
        max_width=120,
        measurer=measurer,
    )

    assert sum(line.count(r"\N[1]") for line in lines) == 1
    assert any(r"\N[1]" in line for line in lines)


def test_color_icon_and_pause_escapes_stay_atomic_when_wrapped(
    measurer: TextWidthMeasurer,
) -> None:
    codes = (r"\C[3]", r"\I[12]", r"\.")
    lines, _ = wrap_text_to_lines(
        r"Awal panjang \C[3]warna \I[12]ikon\. akhir panjang",
        max_width=120,
        measurer=measurer,
    )

    for code in codes:
        assert sum(line.count(code) for line in lines) == 1
        assert any(code in line for line in lines)


def test_exactly_four_dialogue_lines_stay_on_one_page() -> None:
    lines = tuple(f"Line {number}" for number in range(1, 5))

    assert paginate_dialogue_lines(lines) == (lines,)


def test_dialogue_over_four_lines_is_paginated_in_order() -> None:
    lines = tuple(f"Line {number}" for number in range(1, 7))

    pages = paginate_dialogue_lines(lines)

    assert pages == (lines[:4], lines[4:])
    assert tuple(line for page in pages for line in page) == lines


def test_disabled_pagination_preserves_all_lines_in_one_page() -> None:
    lines = tuple(f"Line {number}" for number in range(1, 7))

    assert paginate_dialogue_lines(lines, allow_pagination=False) == (lines,)
