"""
Domestic Engine — economy, resources, and climate.

All calculations are deterministic with seeded RNG for climate.
No LLM involvement — pure math.

Formula constants are externalized to rules/economy.yaml and loaded
via RuleInterpreter.
"""

from __future__ import annotations

import hashlib
import random
from dataclasses import dataclass
from math import ceil
from typing import TYPE_CHECKING

from ..rules.interpreter import RuleInterpreter
from ..world import ClimateEvent, Season, Territory

if TYPE_CHECKING:
    from ..character import CharacterEngine


# ─── Climate system ────────────────────────────────────────────

# Base probabilities per climate zone per season
CLIMATE_PROBABILITIES: dict[tuple[str, str], dict[ClimateEvent, float]] = {
    # (climate_zone, season) → {event: probability}
    # Spring
    ("north", "spring"): {
        ClimateEvent.NORMAL: 0.65,
        ClimateEvent.DROUGHT: 0.10,
        ClimateEvent.FLOOD: 0.10,
        ClimateEvent.PESTILENCE: 0.05,
        ClimateEvent.BUMPER_HARVEST: 0.05,
        ClimateEvent.COLD_WAVE: 0.05,
    },
    ("central", "spring"): {
        ClimateEvent.NORMAL: 0.60,
        ClimateEvent.DROUGHT: 0.08,
        ClimateEvent.FLOOD: 0.12,
        ClimateEvent.PESTILENCE: 0.05,
        ClimateEvent.BUMPER_HARVEST: 0.08,
        ClimateEvent.COLD_WAVE: 0.07,
    },
    ("south", "spring"): {
        ClimateEvent.NORMAL: 0.55,
        ClimateEvent.DROUGHT: 0.05,
        ClimateEvent.FLOOD: 0.18,
        ClimateEvent.PESTILENCE: 0.08,
        ClimateEvent.BUMPER_HARVEST: 0.10,
        ClimateEvent.COLD_WAVE: 0.04,
    },
    # Summer
    ("north", "summer"): {
        ClimateEvent.NORMAL: 0.60,
        ClimateEvent.DROUGHT: 0.15,
        ClimateEvent.FLOOD: 0.05,
        ClimateEvent.PESTILENCE: 0.08,
        ClimateEvent.BUMPER_HARVEST: 0.07,
        ClimateEvent.COLD_WAVE: 0.0,
    },
    ("central", "summer"): {
        ClimateEvent.NORMAL: 0.55,
        ClimateEvent.DROUGHT: 0.10,
        ClimateEvent.FLOOD: 0.10,
        ClimateEvent.PESTILENCE: 0.08,
        ClimateEvent.BUMPER_HARVEST: 0.12,
        ClimateEvent.COLD_WAVE: 0.0,
    },
    ("south", "summer"): {
        ClimateEvent.NORMAL: 0.50,
        ClimateEvent.DROUGHT: 0.05,
        ClimateEvent.FLOOD: 0.15,
        ClimateEvent.PESTILENCE: 0.12,
        ClimateEvent.BUMPER_HARVEST: 0.10,
        ClimateEvent.COLD_WAVE: 0.0,
    },
    # Autumn
    ("north", "autumn"): {
        ClimateEvent.NORMAL: 0.65,
        ClimateEvent.DROUGHT: 0.05,
        ClimateEvent.FLOOD: 0.05,
        ClimateEvent.PESTILENCE: 0.03,
        ClimateEvent.BUMPER_HARVEST: 0.10,
        ClimateEvent.COLD_WAVE: 0.07,
    },
    ("central", "autumn"): {
        ClimateEvent.NORMAL: 0.60,
        ClimateEvent.DROUGHT: 0.05,
        ClimateEvent.FLOOD: 0.10,
        ClimateEvent.PESTILENCE: 0.05,
        ClimateEvent.BUMPER_HARVEST: 0.12,
        ClimateEvent.COLD_WAVE: 0.05,
    },
    ("south", "autumn"): {
        ClimateEvent.NORMAL: 0.55,
        ClimateEvent.DROUGHT: 0.03,
        ClimateEvent.FLOOD: 0.15,
        ClimateEvent.PESTILENCE: 0.07,
        ClimateEvent.BUMPER_HARVEST: 0.12,
        ClimateEvent.COLD_WAVE: 0.03,
    },
    # Winter
    ("north", "winter"): {
        ClimateEvent.NORMAL: 0.55,
        ClimateEvent.DROUGHT: 0.0,
        ClimateEvent.FLOOD: 0.0,
        ClimateEvent.PESTILENCE: 0.0,
        ClimateEvent.BUMPER_HARVEST: 0.0,
        ClimateEvent.COLD_WAVE: 0.30,
    },
    ("central", "winter"): {
        ClimateEvent.NORMAL: 0.60,
        ClimateEvent.DROUGHT: 0.0,
        ClimateEvent.FLOOD: 0.0,
        ClimateEvent.PESTILENCE: 0.0,
        ClimateEvent.BUMPER_HARVEST: 0.0,
        ClimateEvent.COLD_WAVE: 0.20,
    },
    ("south", "winter"): {
        ClimateEvent.NORMAL: 0.70,
        ClimateEvent.DROUGHT: 0.0,
        ClimateEvent.FLOOD: 0.05,
        ClimateEvent.PESTILENCE: 0.0,
        ClimateEvent.BUMPER_HARVEST: 0.0,
        ClimateEvent.COLD_WAVE: 0.05,
    },
}


def _seeded_random(seed: str) -> random.Random:
    """Create a seeded RNG that cannot be injected by player input."""
    seed_hash = hashlib.sha256(seed.encode()).digest()
    seed_int = int.from_bytes(seed_hash[:8], "big")
    return random.Random(seed_int)


class ClimateSystem:
    """Seasonal climate with deterministic seeded randomness."""

    def __init__(self, disaster_selection_seeds: dict[str, str] | None = None):
        self._disaster_selection_seeds = dict(disaster_selection_seeds or {})

    def roll_climate(
        self, territory: Territory, season: Season, year: int, turn: int
    ) -> ClimateEvent:
        """
        Roll a climate event for a territory.

        Uses a hash of (territory_id, year, season, turn) as seed.
        Players cannot influence this — no LLM, no free text injection.
        """
        seed = f"climate:{territory.id}:{year}:{season.value}:{turn}"
        rng = _seeded_random(seed)

        probs = CLIMATE_PROBABILITIES.get(
            (territory.climate_zone, season.value),
            CLIMATE_PROBABILITIES[("central", season.value)],
        )

        # Weighted random choice
        items = list(probs.items())
        total = sum(p for _, p in items)
        r = rng.random() * total

        cumulative = 0.0
        for event, prob in items:
            cumulative += prob
            if r < cumulative:
                return event

        return ClimateEvent.NORMAL

    def roll_all(
        self, territories: dict[str, Territory], season: Season, year: int, turn: int
    ) -> dict[str, ClimateEvent]:
        """Roll local weather but settle at most one adverse event worldwide per quarter."""
        events = {tid: self.roll_climate(t, season, year, turn) for tid, t in territories.items()}
        disasters = sorted(tid for tid, event in events.items() if event.food_modifier < 1)
        if len(disasters) > 1:
            seed = f"quarter-disaster:{year}:{season.value}:{turn}"
            salt = self._disaster_selection_seeds.get(f"{year}:{season.value}")
            if salt:
                seed = f"{seed}:{salt}"
            rng = _seeded_random(seed)
            selected = rng.choice(disasters)
            for tid in disasters:
                if tid != selected:
                    events[tid] = ClimateEvent.NORMAL
        return events


# ─── Domestic calculations ─────────────────────────────────────

# 折算数值：每人口每季度的基础粮食产出。与 economy.yaml 的
# civilian_per_capita (0.01) 同量级，使中性地块(fertility=5, dev=0)
# 在夏季刚好自给，盈余仅来自肥力/开发度/科技。
_FOOD_YIELD_PER_CAPITA = 0.010


@dataclass
class TerritoryResult:
    """Per-territory result of a domestic season tick."""

    territory_id: str
    food_produced: int
    food_consumed: int
    food_delta: int
    population_delta: int
    tax_revenue: int
    development_change: int
    morale_change: int
    climate_event: ClimateEvent
    policy_food_delta: int = 0
    policy_tax_delta: int = 0


class DomesticEngine:
    """
    Handles all economic and resource calculations.

    All formulas are deterministic. Characters modify output via
    the CharacterEngine passed during calculation.

    Formula constants are loaded from rules/economy.yaml via RuleInterpreter,
    making them configurable without code changes.
    """

    def __init__(
        self, climate_system: ClimateSystem | None = None, rules: RuleInterpreter | None = None
    ):
        self._rules = rules or RuleInterpreter()
        self._climate = climate_system or ClimateSystem(
            self._rules.get_constant("climate.disaster_selection_seeds", {})
        )

    @property
    def climate(self) -> ClimateSystem:
        return self._climate

    # ── Food ──

    def calculate_food_production(
        self,
        territory: Territory,
        season: Season,
        climate: ClimateEvent,
        governor_politics: int = 0,
        tech_agriculture: int = 0,
    ) -> int:
        """
        Calculate food produced in one territory for one season.

        折算数值原则：产粮随农业人口缩放，产耗比跨场景稳定，无需按场景调参。
        base = population × yield_per_capita × (fertility/5) × (1 + development/100)
        season_mod = spring:0.3, summer:1.0, autumn:1.2, winter:0.05
        climate_mod = normal:1.0, drought:0.4, flood:0.6, etc.
        gov_bonus = 1 + governor_politics/200
        tech_bonus = 1 + tech_agriculture × 0.1

        yield_per_capita 与平民人均消耗 (civilian_per_capita) 同量级，使
        「fertility=5、dev=0、无科技」的中性地块在夏季刚好自给（≈30% 盈余），
        盈余仅来自肥力/开发度/科技。冬季 season_mod=0.05 制造真实缺口，
        迫使玩家屯粮过冬，而非粮草无限膨胀。

        Returns integer food amount.
        """
        construction_workers = territory.pending_fortification * self._rules.get_constant(
            "fortification.construction.workers_per_point", 100
        )
        productive_population = max(0, territory.population - construction_workers)
        base = (
            productive_population
            * _FOOD_YIELD_PER_CAPITA
            * (territory.fertility / 5.0)
            * (1.0 + territory.development / 100.0)
        )
        if territory.cultivated_hectares is not None:
            labor_capacity = productive_population * self._rules.get_constant(
                "farmland.hectares_per_resident", 0.55
            )
            worked_hectares = min(territory.cultivated_hectares, labor_capacity)
            base = worked_hectares * self._rules.get_constant(
                "farmland.peak_yield_per_hectare", 0.045
            ) * (territory.fertility / 5.0)

        season_mod = season.food_multiplier
        climate_mod = climate.food_modifier
        gov_mod = 1.0 + governor_politics / 200.0
        tech_mod = 1.0 + tech_agriculture * 0.1

        return int(base * season_mod * climate_mod * gov_mod * tech_mod)

    def calculate_food_consumption(
        self, territory: Territory, troops: int = 0, supply_multiplier: float = 1.0
    ) -> int:
        """Food consumed by population and troops in one season.

        Constants loaded from rules/economy.yaml:
          - civilian_per_capita (default 0.02)
          - troop_per_capita (default 0.5)
        """
        civ = self._rules.evaluate(
            "food_consumption.civilian_formula",
            {
                "population": territory.population,
                "civilian_per_capita": self._rules.get_constant(
                    "food_consumption.constants.civilian_per_capita"
                ),
            },
        )
        troop = self._rules.evaluate(
            "food_consumption.troop_formula",
            {
                "troops": troops,
                "troop_per_capita": self._rules.get_constant(
                    "food_consumption.constants.troop_per_capita"
                ),
                "supply_multiplier": supply_multiplier,
            },
        )
        return int(civ + troop)

    def plan_fortification(self, territory: Territory) -> tuple[int, int, int]:
        """Plan one quarter of wall construction with a limited civilian labor pool."""
        if territory.pending_fortification:
            return 0, 0, 0
        workers = self._rules.get_constant("fortification.construction.workers_per_point", 100)
        worker_fraction = self._rules.get_constant("fortification.construction.max_worker_fraction", 0.05)
        capacity = int(territory.population * worker_fraction / workers)
        points = max(0, min(100 - territory.fortification, capacity, int(self._rules.get_constant(
            "fortification.construction.points_per_quarter", 5
        ))))
        return (
            points,
            ceil(points * self._rules.get_constant("fortification.construction.treasury_per_point", 100)),
            ceil(points * self._rules.get_constant("fortification.construction.food_per_point", 10)),
        )

    def plan_reclamation(self, territory: Territory) -> tuple[int, int, int]:
        """Return a capped seasonal project's hectares, treasury cost and food cost."""
        if territory.cultivated_hectares is None or territory.cultivable_hectares is None:
            return 0, 0, 0

        available = territory.cultivable_hectares - territory.cultivated_hectares
        available -= territory.pending_reclamation_hectares
        project_capacity = int(territory.population * self._rules.get_constant(
            "farmland.reclamation_hectares_per_resident", 0.02
        ))
        hectares = max(0, min(available, project_capacity))
        treasury_cost = ceil(hectares * self._rules.get_constant(
            "farmland.reclamation_treasury_per_hectare", 0.5
        ))
        food_cost = ceil(hectares * self._rules.get_constant(
            "farmland.reclamation_food_per_hectare", 0.1
        ))
        return hectares, treasury_cost, food_cost

    # ── Population ──

    def calculate_population_growth(
        self,
        territory: Territory,
        food_surplus: int,
        morale: int = 50,
        ration_ratio: float | None = None,
    ) -> int:
        """
        Calculate population change for one season.

        Actual ration shortfalls drive mortality. A fully supplied population
        can use stored grain through a low-yield season without starving.
        Without a ration ratio, retain the standalone surplus-based calculation.
        Rate constants are loaded from rules/economy.yaml.
        """
        if ration_ratio is not None:
            if ration_ratio < 1:
                rate = self._rules.get_constant("population_growth.rate_famine")
                return int(territory.population * rate * (1 - max(0.0, ration_ratio)))
            # Stored grain covers a seasonal production deficit.
            food_surplus = max(0, food_surplus)
        consumption = self.calculate_food_consumption(territory)
        total_food = food_surplus + consumption

        if total_food > consumption * self._rules.get_constant(
            "population_growth.surplus_threshold_high"
        ):
            rate = self._rules.evaluate(
                "population_growth.formula",
                {
                    "population": 1.0,
                    "rate": self._rules.get_constant("population_growth.rate_healthy"),
                    "morale": morale,
                    "development": territory.development,
                },
            )
        elif total_food >= consumption:
            rate = self._rules.get_constant("population_growth.rate_slow")
        elif total_food > 0:
            rate = self._rules.get_constant("population_growth.rate_shortage")
        else:
            rate = self._rules.get_constant("population_growth.rate_famine")

        return int(territory.population * rate)

    # ── Tax ──

    def calculate_tax_revenue(
        self,
        territory: Territory,
        tax_rate: float,
        governor_politics: int = 0,
    ) -> int:
        """Calculate tax revenue for one season.

        Formula loaded from rules/economy.yaml.
        """
        base = self._rules.evaluate(
            "tax.revenue_formula",
            {
                "population": territory.population,
                "tax_rate": tax_rate,
                "tax_base_multiplier": self._rules.get_constant(
                    "tax.constants.tax_base_multiplier"
                ),
                "gov_mod": 1.0 + governor_politics / 200.0,
            },
        )
        return int(base)

    def recurring_fiscal_costs(self, population: int, troops: int, collected_tax: int) -> tuple[int, int]:
        """Return quarterly civil administration and military upkeep, before cash constraints."""
        admin_per_resident = self._rules.get_constant("farmland_fiscal.administration_per_resident", 0.0)
        collection_share = self._rules.get_constant("farmland_fiscal.tax_collection_share", 0.0)
        military_per_soldier = self._rules.get_constant("farmland_fiscal.military_per_soldier", 0.0)
        administration = round(population * admin_per_resident + collected_tax * collection_share)
        return administration, round(troops * military_per_soldier)

    def calculate_tax_morale_impact(self, tax_rate: float) -> int:
        """Morale penalty for high taxes.

        Thresholds loaded from rules/economy.yaml.
        Returns negative int (0 to -5).
        """
        thresholds = self._rules.get_thresholds("tax.moral_thresholds") or [
            {"threshold": 0.2, "penalty": 0},
            {"threshold": 0.3, "penalty": -1},
            {"threshold": 0.4, "penalty": -2},
            {"threshold": 999.0, "penalty": -3},
        ]
        for entry in thresholds:
            if tax_rate <= entry["threshold"]:
                return entry["penalty"]
        return -3

    # ── Development ──

    def calculate_development_cost(self, territory: Territory, target_level: int) -> int:
        """
        Cost to increase development from current to target level.

        Formula loaded from rules/economy.yaml.
        Uses sqrt scaling so large cities are more expensive but not impossibly so.
        """
        delta = max(0, target_level - territory.development)
        cost = self._rules.evaluate(
            "development.cost_formula",
            {
                "delta": delta,
                "population": territory.population,
            },
        )
        minimum = self._rules.get_constant("development.constants.minimum_cost")
        return max(minimum, int(cost))

    # ── Full season tick ──

    def process_season(
        self,
        territories: dict[str, Territory],
        season: Season,
        year: int,
        turn: int,
        char_engine: CharacterEngine | None = None,
        tax_rates: dict[str, float] | None = None,
        tech_levels: dict[str, dict[str, int]] | None = None,
        territory_troops: dict[str, int] | None = None,
        faction_tax_factors: dict[str, float] | None = None,
        faction_policy_modifiers: dict[str, dict] | None = None,
        faction_food: dict[str, float] | None = None,
        faction_morale: dict[str, float] | None = None,
    ) -> list[TerritoryResult]:
        """
        Full seasonal processing for all territories.

        1. Roll climate
        2. Calculate food production
        3. Calculate food consumption
        4. Calculate population growth
        5. Calculate tax revenue
        6. Apply morale changes
        """
        climate_events = self._climate.roll_all(territories, season, year, turn)
        results: list[TerritoryResult] = []

        production = {}
        consumption = {}
        supplies = dict(faction_food or {})
        demand = {}
        ration_groups = {}
        for tid, territory in territories.items():
            owner = territory.owner_id
            group = (owner, tid) if territory.siege_attacker_id else owner
            ration_groups[tid] = group
            if territory.siege_attacker_id:
                supplies[group] = territory.siege_food
            governor = int((char_engine.get_governor_bonus(tid, owner) - 1.0) * 200) if char_engine and owner else 0
            agriculture = (tech_levels or {}).get(owner, {}).get("agriculture", 0)
            raw = self.calculate_food_production(
                territory, season, climate_events.get(tid, ClimateEvent.NORMAL), governor, agriculture
            )
            raw = int(raw * territory.food_income_multiplier)
            if territory.siege_attacker_id:
                # Farmland outside the walls is largely inaccessible during a blockade.
                raw = int(raw * 0.15)
            multiplier = (faction_policy_modifiers or {}).get(owner, {}).get("food_multiplier", 1.0)
            production[tid] = (int(raw * multiplier), int(raw * multiplier) - raw)
            consumption[tid] = self.calculate_food_consumption(
                territory, (territory_troops or {}).get(tid, 0), season.supply_multiplier
            )
            supplies[group] = supplies.get(group, 0) + production[tid][0]
            demand[group] = demand.get(group, 0) + consumption[tid]
        ratios = {owner: min(1.0, max(0.0, supplies[owner]) / max(1, need)) for owner, need in demand.items()}

        for tid, territory in territories.items():
            climate = climate_events.get(tid, ClimateEvent.NORMAL)
            owner_id = territory.owner_id

            # Governor bonus
            gov_pol = 0
            if char_engine and owner_id:
                gov_pol = int((char_engine.get_governor_bonus(tid, owner_id) - 1.0) * 200)

            # Tax rate
            tax_rate = 0.3
            if tax_rates and owner_id:
                tax_rate = tax_rates.get(owner_id, 0.3)

            food_prod, policy_food_delta = production[tid]
            food_cons = consumption[tid]
            food_delta = food_prod - food_cons
            pop_delta = self.calculate_population_growth(
                territory, food_delta,
                morale=(faction_morale or {}).get(owner_id, 50),
                ration_ratio=ratios[ration_groups[tid]],
            )
            modifiers = (faction_policy_modifiers or {}).get(owner_id, {})
            tax_rev = self.calculate_tax_revenue(territory, tax_rate, gov_pol)
            if territory.cultivated_hectares is not None:
                gross_factor = self._rules.get_constant("farmland_fiscal.tax_value_multiplier", 1.0)
                season_factor = self._rules.get_constant(f"farmland_fiscal.tax_seasons.{season.value}", 1.0)
                tax_rev = int(tax_rev * gross_factor * season_factor)
            if faction_tax_factors and owner_id in faction_tax_factors:
                tax_rev = int(tax_rev * max(0.5, min(1.5, faction_tax_factors[owner_id])))
            tax_rev = int(tax_rev * territory.tax_income_multiplier)
            if territory.siege_attacker_id:
                tax_rev = 0  # a blockaded city cannot remit taxes to the capital
            policy_tax_delta = int(tax_rev * modifiers.get("tax_multiplier", 1.0)) - tax_rev
            tax_rev += policy_tax_delta
            morale_change = self.calculate_tax_morale_impact(tax_rate)

            # ── Positive morale sources (previously missing) ──
            # Food surplus: well-fed territories are happier
            if food_delta > 0:
                morale_change += 1
            # Bumper harvest: celebration-worthy
            if climate == ClimateEvent.BUMPER_HARVEST:
                morale_change += 2
            # Low unrest: stable governance
            if territory.unrest < 25:
                morale_change += 1

            # Calculate unrest and fortification changes
            food_ratio = ratios[ration_groups[tid]]
            unrest_delta = int(
                self._rules.evaluate(
                    "unrest.formula",
                    {
                        "tax_rate": tax_rate,
                        "food_ratio": food_ratio,
                        "base_unrest_change": self._rules.get_constant(
                            "unrest.constants.base_unrest_change"
                        ),
                        "tax_unrest_factor": self._rules.get_constant(
                            "unrest.constants.tax_unrest_factor"
                        ),
                        "food_unrest_factor": self._rules.get_constant(
                            "unrest.constants.food_unrest_factor"
                        ),
                    },
                )
            )
            fort_delta = int(
                self._rules.evaluate(
                    "fortification.formula",
                    {
                        "base_decay": self._rules.get_constant(
                            "fortification.constants.base_decay"
                        ),
                        "maintenance": self._rules.get_constant(
                            "fortification.constants.maintenance"
                        ) * (1 if food_ratio >= 1 else 0),
                    },
                )
            )

            # Apply changes to territory
            territory.population = max(100, territory.population + pop_delta)
            territory.unrest = max(0, min(100, territory.unrest + unrest_delta))
            territory.fortification = max(0, min(100, territory.fortification + fort_delta))

            results.append(
                TerritoryResult(
                    territory_id=tid,
                    food_produced=food_prod,
                    policy_food_delta=policy_food_delta,
                    policy_tax_delta=policy_tax_delta,
                    food_consumed=food_cons,
                    food_delta=food_delta,
                    population_delta=pop_delta,
                    tax_revenue=tax_rev,
                    development_change=0,
                    morale_change=morale_change,
                    climate_event=climate,
                )
            )

        return results
