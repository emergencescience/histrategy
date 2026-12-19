"""Bounded faction-state modifiers shared by deterministic settlement paths."""

from __future__ import annotations


def bounded_stat(value: float | None, default: float = 50.0) -> float:
    """Clamp a faction statistic to its canonical zero-to-one-hundred range."""
    try:
        return max(0.0, min(100.0, float(value if value is not None else default)))
    except (TypeError, ValueError):
        return default


def public_support_index(faction) -> float:
    """Return neutral support at a calibrated opening, or the absolute score otherwise."""
    support = bounded_stat(getattr(faction, "morale_actual", 50))
    baseline = getattr(faction, "morale_baseline", None)
    return support if baseline is None else bounded_stat(50 + support - baseline)


def tax_realization_factor(public_support: float | None, economy_actual: float | None) -> float:
    """Return a 0.5–1.5 multiplier applied exactly once to realized tax revenue."""
    average = (bounded_stat(public_support) + bounded_stat(economy_actual)) / 2.0
    return 0.5 + average / 100.0


def recruitment_factor(public_support: float | None, economy_actual: float | None) -> float:
    """Return a 0.5–1.5 multiplier applied before recruitment resource checks."""
    average = (bounded_stat(public_support) + bounded_stat(economy_actual)) / 2.0
    return 0.5 + average / 100.0


def economy_support_effect(economy_actual: float | None) -> int:
    """Return the quarterly support change due to economic conditions."""
    effect = (bounded_stat(economy_actual) - 50.0) * 0.02
    rounded = int(effect + (0.500001 if effect >= 0 else -0.500001))
    return max(-1, min(1, rounded))


def recruitment_food_per_unit(unit_type: str | None = None) -> int:
    """Return immediate food consumption per recruited soldier.

    Cavalry and naval troops require one additional unit of provisioning. This is
    consumed only after all other recruitment checks succeed.
    """
    return 2 if unit_type in ("cavalry", "navy") else 1


def conscript_with_resources(
    faction,
    requested_amount: int,
    max_amount: int,
    cost_per_soldier: float,
    food_per_soldier: int = 1,
) -> int:
    """Apply bounded faction-state recruitment and atomically deduct resources.

    Faction population includes enlisted residents and is not reduced by drafting.
    Manpower, treasury, and food caps all use the same adjusted amount. No caller
    needs to duplicate affordability calculations, and failed drafts cost nothing.
    """
    adjusted = int(
        max(0, requested_amount)
        * recruitment_factor(
            public_support_index(faction), getattr(faction, "economy_actual", 50)
        )
    )
    adjusted = min(adjusted, max(0, max_amount))
    if adjusted <= 0:
        return 0
    treasury = max(0.0, float(getattr(faction, "treasury", 0) or 0))
    food = max(0, int(getattr(faction, "food", 0) or 0))
    if cost_per_soldier > 0:
        adjusted = min(adjusted, int(treasury // cost_per_soldier))
    if food_per_soldier > 0:
        adjusted = min(adjusted, food // food_per_soldier)
    if adjusted <= 0:
        return 0
    faction.treasury = treasury - adjusted * cost_per_soldier
    faction.food = food - adjusted * food_per_soldier
    return adjusted
