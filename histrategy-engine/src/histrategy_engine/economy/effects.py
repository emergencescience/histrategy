"""Explicit in-memory effects with complete preflight and stale-plan checks."""

from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass(frozen=True)
class StateEffect:
    collection: str
    entity_id: str
    field: str
    before: object
    after: float


FACTION_FIELDS = ("population", "treasury", "food", "morale_actual", "strength_actual")


def collect_effects(before, after):
    effects = []
    for collection, names in (("factions", FACTION_FIELDS), ("territories", ("development",))):
        for identity, entity in getattr(before, collection).items():
            updated = getattr(after, collection)[identity]
            for name in names:
                old, new = getattr(entity, name, None), getattr(updated, name, None)
                if old != new:
                    effects.append(StateEffect(collection, identity, name, old, new))
    return tuple(effects)


def apply_effects(world_state, effects):
    # Validate every effect before mutating any actor. Database atomicity remains
    # the caller's responsibility; this protects the in-memory calculation boundary.
    for effect in effects:
        entity = getattr(world_state, effect.collection)[effect.entity_id]
        if getattr(entity, effect.field, None) != effect.before:
            raise ValueError(f"Stale economic plan: {effect.entity_id}.{effect.field}")
        value = effect.after
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value < 0
        ):
            raise ValueError(f"Invalid economic effect: {effect.entity_id}.{effect.field}")
        if effect.field in {"morale_actual", "development"} and value > 100:
            raise ValueError("Morale/development outside [0,100]")
    for effect in effects:
        setattr(
            getattr(world_state, effect.collection)[effect.entity_id], effect.field, effect.after
        )
