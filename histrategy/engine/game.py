"""
三國志略 — Game Engine

The engine orchestrates world state, deterministic settlement, and optional LLM services.

This file composes GameEngine from modular mixins:
  - GameEngineCore   (engine/core.py):  initialization, engine stack, save/load
  - IntroPlanMixin   (engine/intro_plan.py):  intro scene, plan data, fallbacks
  - TurnProcessorMixin (engine/turn_processor.py):  all process_turn variants
"""

from __future__ import annotations

# ── Compose GameEngine from mixins ────────────────────────────────
from ..state.world_state import create_initial_world as create_initial_world
from .conditional_history import apply_event_effects as apply_event_effects
from .core import GameEngineCore
from .debug_logger import _suppress_stderr as _suppress_stderr
from .intro_plan import IntroPlanMixin
from .turn_processor import (
    TurnProcessorMixin,
)
from .turn_processor import (
    _auto_mobilize_for_attack as _auto_mobilize_for_attack,
)
from .turn_processor import (
    _build_faction_id_map as _build_faction_id_map,
)
from .turn_processor import (
    _build_territory_id_map as _build_territory_id_map,
)
from .turn_processor import (
    _inject_v3_into_baseline as _inject_v3_into_baseline,
)


class GameEngine(GameEngineCore, IntroPlanMixin, TurnProcessorMixin):
    """Game engine for local play and shared simulation components."""
