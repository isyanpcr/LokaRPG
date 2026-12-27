"""Base engine types, capabilities, and display metadata for RPG Maker variants."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

EngineType = Literal["mv", "mz"]


@dataclass(frozen=True)
class EngineSpec:
    """Engine-specific defaults and capability flags for an RPG Maker variant."""

    engine: EngineType
    display_name: str
    default_font_size: int
    default_box_width: int
    default_padding: int
    default_face_indent: int
    default_data_prefix: str
    encrypted_img_exts: tuple[str, ...]
    supports_101_speaker_name: bool
    default_line_height: int = 36


ENGINE_SPECS: dict[EngineType, EngineSpec] = {
    "mv": EngineSpec(
        engine="mv",
        display_name="RPG Maker MV",
        default_font_size=28,
        default_box_width=816,
        default_padding=36,
        default_face_indent=168,
        default_data_prefix="www/data",
        encrypted_img_exts=(".rpgmvp",),
        supports_101_speaker_name=False,
        default_line_height=36,
    ),
    "mz": EngineSpec(
        engine="mz",
        display_name="RPG Maker MZ",
        default_font_size=26,
        default_box_width=816,
        default_padding=40,
        default_face_indent=160,
        default_data_prefix="data",
        encrypted_img_exts=(".png_",),
        supports_101_speaker_name=True,
        default_line_height=36,
    ),
}

ENGINE_DISPLAY_NAMES: dict[EngineType, str] = {
    engine: spec.display_name for engine, spec in ENGINE_SPECS.items()
}


def get_engine_spec(engine: EngineType) -> EngineSpec:
    """Return engine specification metadata for a supported RPG Maker variant."""
    spec = ENGINE_SPECS.get(engine)
    if spec is None:
        raise ValueError(f"Unsupported engine: {engine!r}")
    return spec
