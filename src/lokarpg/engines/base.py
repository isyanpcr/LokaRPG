"""Base engine types and display metadata for RPG Maker variants."""

from __future__ import annotations

from typing import Literal

EngineType = Literal["mv", "mz"]

ENGINE_DISPLAY_NAMES: dict[EngineType, str] = {
    "mv": "RPG Maker MV",
    "mz": "RPG Maker MZ",
}
