"""Wave 6 v0.4.8 TDD tests: Knuth-Plass DP word-wrap balancing and invariants."""

from __future__ import annotations

import json
from pathlib import Path

from lokarpg.core.layout import (
    _ICON_WIDTH_PX,
    LayoutConfig,
    TextWidthMeasurer,
    _hard_wrap_text,
    apply_layout,
    paginate_dialogue_lines,
    resolve_layout_config,
)
from lokarpg.core.models import (
    DatabaseTerms,
    FontInfo,
    PluginFlags,
    ProjectProfile,
)
from lokarpg.engines.rm_json.inspector import inspect_project
from lokarpg.engines.rm_json.parser import extract_project


def _dummy_profile(root: Path) -> ProjectProfile:
    data_dir = root / "data"
    return ProjectProfile(
        project_root=root,
        app_root=root,
        data_dir=data_dir,
        engine="mz",
        game_title="KP Test",
        plugins=PluginFlags(),
        font=FontInfo(),
        database=DatabaseTerms(),
    )


def _raggedness(
    lines: list[str],
    *,
    max_width: float,
    measurer: TextWidthMeasurer,
    font_size: int,
) -> float:
    if len(lines) <= 1:
        return 0.0
    score = 0.0
    for line in lines[:-1]:
        w = measurer.measure_line(line, base_font_size=font_size)
        gap = max(0.0, max_width - w)
        score += gap**3
    return score


def _make_mz_game(root: Path, text: str) -> Path:
    data_dir = root / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    (root / "package.json").write_text('{"name":"kp"}', encoding="utf-8")
    (data_dir / "System.json").write_text(
        json.dumps({"gameTitle": "KP Test", "currencyUnit": "G"}),
        encoding="utf-8",
    )
    (data_dir / "MapInfos.json").write_text(
        json.dumps([None, {"id": 1, "name": "Town"}]),
        encoding="utf-8",
    )
    (data_dir / "Map001.json").write_text(
        json.dumps(
            {
                "displayName": "Town",
                "width": 10,
                "height": 10,
                "events": [
                    None,
                    {
                        "id": 1,
                        "name": "EV001",
                        "pages": [
                            {
                                "list": [
                                    {"code": 101, "indent": 0, "parameters": ["Actor1", 0, 0, 2]},
                                    {"code": 401, "indent": 0, "parameters": [text]},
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
    for fname in (
        "Actors.json",
        "Classes.json",
        "Skills.json",
        "Items.json",
        "Weapons.json",
        "Armors.json",
        "Enemies.json",
        "Troops.json",
        "States.json",
        "CommonEvents.json",
    ):
        (data_dir / fname).write_text("[null]", encoding="utf-8")
    return root


def test_w6_knuth_plass_balances_lines_and_never_exceeds_greedy_lines_or_pages(
    tmp_path: Path,
) -> None:
    cfg = LayoutConfig()
    measurer = TextWidthMeasurer(_dummy_profile(tmp_path), config=cfg, force_fallback=True)
    max_width = 290.0
    text = (
        "Selamat datang di kastil tua ini, wahai pengembara pemberani yang baru saja "
        "melewati hutan berkabut penuh misteri dan jebakan kuno."
    )

    greedy_lines, _ = _hard_wrap_text(
        text,
        max_width=max_width,
        measurer=measurer,
        initial_font_size=cfg.font_size,
        use_knuth_plass=False,
    )
    dp_lines, _ = _hard_wrap_text(
        text,
        max_width=max_width,
        measurer=measurer,
        initial_font_size=cfg.font_size,
        use_knuth_plass=True,
    )

    assert len(dp_lines) <= len(greedy_lines)
    assert " ".join(dp_lines) == " ".join(greedy_lines)
    for line in dp_lines:
        assert measurer.measure_line(line, base_font_size=cfg.font_size) <= max_width

    greedy_cost = _raggedness(
        greedy_lines, max_width=max_width, measurer=measurer, font_size=cfg.font_size
    )
    dp_cost = _raggedness(dp_lines, max_width=max_width, measurer=measurer, font_size=cfg.font_size)
    assert dp_cost <= greedy_cost

    greedy_pages = paginate_dialogue_lines(greedy_lines, max_rows=4)
    dp_pages = paginate_dialogue_lines(dp_lines, max_rows=4)
    assert len(dp_pages) <= len(greedy_pages)
    assert all(len(p) <= 4 for p in dp_pages)


def test_w6_knuth_plass_keeps_icon_width_escapes_atomic_joiplay_and_save_safe(
    tmp_path: Path,
) -> None:
    assert _ICON_WIDTH_PX == 34.0

    esc_text = (
        r"Terima \I[12] \C[2]Pedang Cahaya Kuno\C[0] dari \N[1] untuk melindungi seluruh desa "
        r"sebelum malam tiba dan portal gelap terbuka lebar."
    )
    game_root = _make_mz_game(tmp_path / "kp_game", esc_text)
    profile = inspect_project(game_root)
    parsed = extract_project(profile)
    cfg_jp = resolve_layout_config(profile, layout_profile="joiplay-safe")
    measurer_jp = TextWidthMeasurer(profile, config=cfg_jp)

    dp_lines, _ = _hard_wrap_text(
        esc_text,
        max_width=cfg_jp.effective_width(has_face=True),
        measurer=measurer_jp,
        initial_font_size=cfg_jp.font_size,
        use_knuth_plass=True,
    )
    joined = " ".join(dp_lines)
    assert r"\I[12]" in joined
    assert r"\C[2]" in joined
    assert r"\C[0]" in joined
    assert r"\N[1]" in joined

    # save_safe=True must lock 401 slot count (no pagination).
    dlg_unit = next(u for u in parsed.units if "Pedang Cahaya Kuno" in u.source_text)
    plan = apply_layout(parsed, {dlg_unit.unit_id: esc_text}, save_safe=True)
    assert plan.paginated_blocks == {}
