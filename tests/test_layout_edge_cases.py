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


def test_wave1c_paginate_relative_fs_tracks_cumulative_size() -> None:
    """Relative \\FS[+4]...\\FS[-4] cancels to base size and must not emit \\FS[-4] on page 2."""
    lines = [
        r"\FS[+4]Big \FS[-4]normal",
        "Line 2",
        "Line 3",
        "Line 4",
        "Page 2 starts here",
    ]
    pages = paginate_dialogue_lines(lines, max_rows=4, base_font_size=28)
    assert len(pages) == 2
    assert r"\FS[-4]" not in pages[1][0]
    assert pages[1][0] == "Page 2 starts here"

    # Net +4 relative size (+6 then -2) carries effective absolute size \FS[32].
    lines_net = [
        r"\FS[+6]Huge \FS[-2]Medium",
        "Line 2",
        "Line 3",
        "Line 4",
        "Page 2 medium",
    ]
    pages_net = paginate_dialogue_lines(lines_net, max_rows=4, base_font_size=28)
    assert len(pages_net) == 2
    assert pages_net[1][0].startswith(r"\FS[32]")


def test_wave1c_mv_measurer_measures_bracket_words_nonzero(tmp_path: Path) -> None:
    """TextWidthMeasurer on MV engine must measure [laughs]/[enter] as non-zero text width."""
    from lokarpg.core.layout import TextWidthMeasurer
    from lokarpg.core.models import DatabaseTerms, FontInfo, PluginFlags, ProjectProfile

    mv_profile = ProjectProfile(
        project_root=tmp_path,
        app_root=tmp_path / "www",
        data_dir=tmp_path / "www" / "data",
        engine="mv",
        game_title="MV Test",
        plugins=PluginFlags(),
        font=FontInfo(),
        database=DatabaseTerms(),
    )
    measurer = TextWidthMeasurer(mv_profile, force_fallback=True)
    assert measurer.measure_line("[laughs]") > 0.0
    assert measurer.measure_line("[enter]") > 0.0


def test_w5a_paginate_dialogue_tracks_mid_block_standalone_namebox() -> None:
    """Page 2 must carry the latest mid-block standalone namebox, not lines[0]."""
    from lokarpg.core.layout import paginate_dialogue_lines

    pages = paginate_dialogue_lines(
        [
            r"\n<Alice>",
            "Line 1 from Alice",
            "Line 2 from Alice",
            r"\n<Bob>",
            "Line 1 from Bob",
            "Line 2 from Bob",
        ],
        max_rows=4,
    )
    assert len(pages) == 2
    assert pages[0][-1] != r"\n<Bob>"
    assert pages[1][0] == r"\n<Bob>"
    assert "Line 1 from Bob" in pages[1]
    assert "Line 2 from Bob" in pages[1]


def test_w5a_apply_layout_wordwrap_simulates_once_and_lru_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """apply_layout simulates wordwrap once when pagination is enabled and uses LRU cache."""
    from collections import OrderedDict

    import lokarpg.core.layout as layout_mod
    from lokarpg.core.layout import TextWidthMeasurer, apply_layout
    from lokarpg.core.models import (
        CommandLocation,
        DatabaseTerms,
        DialogueBlock,
        FontInfo,
        LogicScanReport,
        ParsedProject,
        PluginFlags,
        ProjectProfile,
        TextSegment,
        TextUnit,
    )

    profile = ProjectProfile(
        project_root=tmp_path,
        app_root=tmp_path,
        data_dir=tmp_path / "data",
        engine="mv",
        game_title="WWOnce",
        plugins=PluginFlags(yep_message_core=True),
        font=FontInfo(),
        database=DatabaseTerms(),
    )
    measurer = TextWidthMeasurer(profile, force_fallback=True)
    assert isinstance(measurer._measure_cache, OrderedDict)

    text = "<WordWrap>" + (
        "Ini kalimat yang sangat panjang sekali untuk memastikan word wrap dan paginasi "
        "berjalan normal. " * 3
    )
    u = TextUnit(
        unit_id="u_ww",
        file_name="Map001.json",
        bucket="DIALOGUE",
        source_text="Very long text " * 10,
        location="Map001:ev1:p0",
    )
    block = DialogueBlock(
        block_id="Map001:ev1:p0:cmd0",
        location=CommandLocation(
            file_name="Map001.json",
            container_kind="map_event",
            owner_id=1,
            page_index=0,
        ),
        header_index=0,
        header_parameters=("", 0, 0, 2),
        indent=0,
        line_start_index=1,
        line_end_index=2,
        speaker="NARRATOR",
        has_choices_after=False,
        paragraphs=(u.source_text,),
        unit_ids=("u_ww",),
        segments=(TextSegment(unit_id="u_ww", original_lines=(u.source_text,)),),
    )
    parsed = ParsedProject(
        profile=profile,
        units=(u,),
        dialogue_blocks=(block,),
        logic_scan=LogicScanReport(),
    )
    sim_calls = 0
    orig_sim = layout_mod._simulate_wordwrap_visual_lines

    def _spy_sim(*args: object, **kwargs: object) -> object:
        nonlocal sim_calls
        sim_calls += 1
        return orig_sim(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(layout_mod, "_simulate_wordwrap_visual_lines", _spy_sim)
    apply_layout(parsed, {"u_ww": text}, force_fallback_font=True)
    assert sim_calls == 1
