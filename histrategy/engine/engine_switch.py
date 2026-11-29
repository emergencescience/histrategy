"""Select the hybrid V3 engine or the deterministic V2 mode."""

from __future__ import annotations

import os
from enum import Enum


class EngineMode(Enum):
    V2 = "v2"  # Deterministic settlement
    V3 = "v3"  # Deterministic baseline with LLM-assisted simulation (default)


def detect_engine_mode() -> EngineMode:
    """Read the configured mode, defaulting to V3."""
    engine = os.environ.get("HISTRATEGY_ENGINE", "").strip().lower()

    mode_map = {
        "v2": EngineMode.V2,
        "v3": EngineMode.V3,
    }
    if engine in mode_map:
        return mode_map[engine]

    return EngineMode.V3
