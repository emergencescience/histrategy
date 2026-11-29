"""Game engine and compatibility exports."""

from .game import GameEngine, _suppress_stderr, apply_event_effects, create_initial_world

__all__ = [
    "GameEngine",
    "_suppress_stderr",
    "apply_event_effects",
    "create_initial_world",
]
