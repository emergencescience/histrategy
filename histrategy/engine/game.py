"""
三國志略 — Game Engine

The engine orchestrates world state, deterministic settlement, and optional LLM services.

This file composes GameEngine from modular mixins:
  - GameEngineCore   (engine/core.py):  initialization, engine stack, save/load
  - IntroPlanMixin   (engine/intro_plan.py):  intro scene, plan data, fallbacks
  - TurnProcessorMixin (engine/turn_processor.py):  all process_turn variants

Helper functions and constants live in engine/helpers.py.
"""

from __future__ import annotations

# ── Compose GameEngine from mixins ────────────────────────────────
from .core import GameEngineCore
from .intro_plan import IntroPlanMixin
from .turn_processor import TurnProcessorMixin


class GameEngine(GameEngineCore, IntroPlanMixin, TurnProcessorMixin):
    """Game engine for local play and shared simulation components."""


# ── Backward-compatible re-exports ────────────────────────────────
# Everything that external code imports from histrategy.engine.game
from .helpers import (  # noqa: F401, E402
    FIRST_TURN_SUGGESTIONS,
    _auto_mobilize_for_attack,
    _build_faction_id_map,
    _build_territory_id_map,
    _inject_v3_into_baseline,
    _suppress_stderr,
    apply_event_effects,
    create_initial_world,
)
