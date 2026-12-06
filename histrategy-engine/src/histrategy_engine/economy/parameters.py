"""Validated scenario-owned quarterly parameters; no application dependencies."""

from __future__ import annotations

import math
from dataclasses import dataclass, fields

from ..rules.interpreter import RuleInterpreter


@dataclass(frozen=True, init=False)
class EconomyParams:
    base_population_growth: float
    base_food_per_soldier: float
    base_food_per_civilian: float
    food_production_multiplier: float
    season_food_multipliers: tuple
    base_tax_revenue_per_pop: float
    max_tax_rate: float
    military_maintenance_per_soldier: float
    conscript_cost: float
    conscript_food_penalty: float
    conscription_fatigue_factor: float
    large_army_food_per_soldier: float
    large_army_threshold: int
    occupation_cost_per_territory: float
    core_territory_count: int
    morale_tax_penalty: float
    food_morale_impact: float
    development_growth: float
    development_decay: float
    max_conscript_ratio: float
    draft_population_bands: tuple

    def __init__(self, **overrides):
        data = dict(RuleInterpreter().get_constant("quarterly_economy"))
        data.update(overrides)
        validated = self.from_mapping(data)
        for item in fields(self):
            object.__setattr__(self, item.name, getattr(validated, item.name))

    @classmethod
    def from_mapping(cls, data):
        expected = {item.name for item in fields(cls)}
        if set(data) != expected:
            raise ValueError(
                f"Quarterly parameter mismatch: missing={expected - set(data)}, unknown={set(data) - expected}"
            )
        values = dict(data)
        seasons = values["season_food_multipliers"]
        if not isinstance(seasons, (list, tuple)) or len(seasons) != 4:
            raise ValueError("Exactly four seasonal multipliers required")
        values["season_food_multipliers"] = tuple(seasons)
        bands = values["draft_population_bands"]
        if not isinstance(bands, (list, tuple)) or any(
            not isinstance(row, (list, tuple)) or len(row) != 2 for row in bands
        ):
            raise ValueError("Draft bands must be pairs")
        values["draft_population_bands"] = tuple(tuple(row) for row in bands)
        numbers = [
            v
            for k, v in values.items()
            if k not in {"season_food_multipliers", "draft_population_bands"}
        ]
        numbers += list(seasons) + [v for row in bands for v in row]
        if any(
            isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0
            for v in numbers
        ):
            raise ValueError("Quarterly parameters must be finite nonnegative numbers")
        for key in ("large_army_threshold", "core_territory_count"):
            if not isinstance(values[key], int):
                raise ValueError(f"{key} must be an integer")
        for key in (
            "max_tax_rate",
            "development_decay",
            "max_conscript_ratio",
            "conscription_fatigue_factor",
        ):
            if values[key] > 1:
                raise ValueError(f"{key} must be in [0,1]")
        if values["conscript_cost"] <= 0:
            raise ValueError("Conscription cost must be positive")
        if any(limit <= 0 or rate > 1 for limit, rate in bands) or any(
            a[0] >= b[0] for a, b in zip(bands, bands[1:], strict=False)
        ):
            raise ValueError("Draft bands must increase and contain valid rates")
        obj = object.__new__(cls)
        for key, value in values.items():
            object.__setattr__(obj, key, value)
        return obj

    @classmethod
    def for_scenario(cls, scenario=None):
        return cls.from_mapping(
            RuleInterpreter(scenario=scenario or "three-kingdoms").get_constant("quarterly_economy")
        )

    def dynamic_conscript_ratio(self, population):
        if population <= 0:
            return self.max_conscript_ratio
        return next(
            (rate for limit, rate in self.draft_population_bands if population < limit),
            self.max_conscript_ratio,
        )
