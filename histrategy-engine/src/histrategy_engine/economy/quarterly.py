"""Deterministic quarterly economic mechanisms owned by the domain package."""

from __future__ import annotations

import math
from copy import deepcopy
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ..rules.interpreter import RuleInterpreter
from ..settlement_factors import (
    conscript_with_resources,
    economy_support_effect,
    public_support_index,
    tax_realization_factor,
)
from ..world import is_settled
from .effects import apply_effects, collect_effects
from .parameters import EconomyParams
from .penalties import PenaltyRules, apply_treasury_penalties

if TYPE_CHECKING:
    from ..world import WorldState

# ─── Result type ───────────────────────────────────────────────


@dataclass
class QuarterResult:
    """Deterministic baseline for one quarter's economic/population simulation."""

    year: int
    quarter: int  # 0-3 (spring, summer, autumn, winter)
    season_name: str = ""

    # Per-faction changes
    tax_revenue: dict[str, float] = field(default_factory=dict)
    food_delta: dict[str, float] = field(default_factory=dict)
    population_delta: dict[str, float] = field(default_factory=dict)
    morale_delta: dict[str, int] = field(default_factory=dict)
    development_changes: dict[str, dict[str, float]] = field(default_factory=dict)

    # Events (for narrative)
    notable_events: list[str] = field(default_factory=list)

    # Placeholder for LLM-generated content
    player_decision: str = ""
    player_commands: list = field(default_factory=list)

    # v3 compat
    battles: list = field(default_factory=list)
    resource_changes: dict = field(default_factory=dict)
    history_events: list = field(default_factory=list)
    _v3_delta: dict = field(default_factory=dict)


@dataclass(frozen=True)
class QuarterPlan:
    result: QuarterResult
    effects: tuple
    draft_streak: dict
    expected_state: object
    expected_draft_streak: dict


# ─── Engine ────────────────────────────────────────────────────


class QuarterlyEngine:
    """Deterministic quarterly simulation — economy, population, morale.

    Called BEFORE the LLM MacroPolicyEngine. Provides the baseline
    that the LLM then modifies with historical events and battle outcomes.
    """

    def __init__(
        self,
        params: EconomyParams | None = None,
        scenario: str | None = None,
        *,
        penalty_rules=None,
    ):
        if isinstance(params, str):
            if scenario is not None:
                raise ValueError("Scenario supplied twice")
            scenario, params = params, None
        self.params = params if params is not None else EconomyParams.for_scenario(scenario)
        self.scenario = scenario
        self.penalty_rules = penalty_rules or PenaltyRules.from_mapping(
            RuleInterpreter(scenario=scenario or "three-kingdoms").get_constant(
                "treasury_penalties"
            )
        )
        self._draft_streak: dict[str, int] = {}  # faction_id → consecutive draft quarters

    def plan_quarter(self, world_state, policy_commands, year, quarter):
        """Compute against a private snapshot without changing world or engine."""
        if isinstance(quarter, bool) or not isinstance(quarter, int) or not 0 <= quarter <= 3:
            raise ValueError("Quarter must be in [0,3]")
        # Reject malformed inputs before numeric simulation or draft accounting.
        for command in policy_commands:
            if not isinstance(getattr(command, "params", None), dict):
                raise ValueError("Policy params must be a mapping")
            if command.type in {"recruit", "conscript"}:
                amount = command.params.get("amount", 0)
                if isinstance(amount, bool) or not isinstance(amount, int) or amount < 0:
                    raise ValueError("Draft amount must be a nonnegative integer")
            if command.type == "tax_rate":
                rate = command.params.get("rate", 0.3)
                if (
                    isinstance(rate, bool)
                    or not isinstance(rate, (int, float))
                    or not math.isfinite(rate)
                    or not 0 <= rate <= 1
                ):
                    raise ValueError("Tax rate must be in [0,1]")
        for fid, faction in world_state.factions.items():
            if not getattr(faction, "is_active", True) or not is_settled(world_state, fid):
                continue
            for name in ("population", "treasury", "food", "strength_actual", "morale_actual"):
                value = getattr(faction, name, 0)
                if (
                    isinstance(value, bool)
                    or not isinstance(value, (int, float))
                    or not math.isfinite(value)
                    or value < 0
                ):
                    raise ValueError(f"Invalid economic input: {name}")
        simulation = type(self)(self.params, self.scenario, penalty_rules=self.penalty_rules)
        simulation._draft_streak = dict(self._draft_streak)
        projected = deepcopy(world_state)
        result = simulation._calculate_quarter(projected, policy_commands, year, quarter)
        effects = collect_effects(world_state, projected)
        # Validate even before handing the proposal back to a caller.
        apply_effects(deepcopy(world_state), effects)
        return QuarterPlan(
            result,
            effects,
            dict(simulation._draft_streak),
            deepcopy(world_state),
            dict(self._draft_streak),
        )

    def execute_quarter(self, world_state, policy_commands, year, quarter):
        plan = self.plan_quarter(world_state, policy_commands, year, quarter)
        return self.commit_quarter(world_state, plan)

    def commit_quarter(self, world_state, plan):
        if world_state != plan.expected_state or self._draft_streak != plan.expected_draft_streak:
            raise ValueError("Stale quarterly plan")
        apply_effects(world_state, plan.effects)
        self._draft_streak = dict(plan.draft_streak)
        return plan.result

    def _calculate_quarter(
        self,
        world_state: WorldState,
        policy_commands: list,
        year: int,
        quarter: int,
    ) -> QuarterResult:
        """Run one quarter of deterministic economic simulation."""
        p = self.params
        result = QuarterResult(
            year=year,
            quarter=quarter,
            season_name=["春", "夏", "秋", "冬"][quarter],
        )

        # Map faction IDs to their tax rates (from policy commands)
        tax_rates: dict[str, float] = {}
        laws_to_apply: dict[str, list[str]] = {}  # faction -> [law_names]
        conscriptions: dict[str, int] = {}  # faction -> amount

        player_fid = world_state.player_faction_id
        for cmd in policy_commands:
            if cmd.type == "tax_rate":
                rate = cmd.params.get("rate", 0.3)
                tax_rates[player_fid] = min(rate, p.max_tax_rate)
            elif cmd.type == "law":
                law_name = cmd.params.get("name", "")
                if law_name:
                    laws_to_apply.setdefault(player_fid, []).append(law_name)
            elif cmd.type in ("conscript", "recruit"):
                cmd_fid = getattr(cmd, "faction_id", "") or player_fid
                # This compatibility policy entry handles the player only.
                # Structured faction actions are resolved by the recruitment phase.
                if cmd_fid == player_fid:
                    conscriptions[cmd_fid] = conscriptions.get(cmd_fid, 0) + cmd.params.get(
                        "amount", 0
                    )

        # Process each active faction
        for fid, faction in world_state.factions.items():
            if not getattr(faction, "is_active", True) or not is_settled(world_state, fid):
                continue

            territories = getattr(faction, "territories", [])
            strength = getattr(faction, "strength_actual", 5000)
            morale = getattr(faction, "morale_actual", 50)
            treasury = getattr(faction, "treasury", 5000)
            food = getattr(faction, "food", 5000)
            tax_rate = tax_rates.get(fid, getattr(faction, "tax_rate", 0.3))

            # ── Population ──
            # Use faction.population as primary source (de-coupled from territories).
            # Fall back to territory sum for backward compatibility.
            faction_pop = getattr(faction, "population", 0)
            if faction_pop <= 0:
                faction_pop = sum(
                    getattr(world_state.territories[t], "population", 25000)
                    for t in territories
                    if t in world_state.territories
                )
                # Seed faction.population from territory sum on first pass
                if faction_pop > 0:
                    faction.population = faction_pop
            total_pop = faction_pop
            growth = total_pop * p.base_population_growth
            # High tax slows growth, high morale accelerates
            tax_mod = max(0.2, 1.0 - (tax_rate - 0.2) * 2)
            morale_mod = 0.5 + morale / 200  # 0.75 at 50, 1.0 at 100
            population_delta = growth * tax_mod * morale_mod
            result.population_delta[fid] = population_delta
            # Apply population delta to faction.population
            faction.population = max(0, int(faction_pop + population_delta))

            # ── Tax Revenue ──
            revenue = (total_pop * p.base_tax_revenue_per_pop * tax_rate
                       * tax_realization_factor(public_support_index(faction), getattr(faction, "economy_actual", 50)))
            result.tax_revenue[fid] = revenue

            # ── Food ──
            season_idx = quarter % 4
            # Progressive food consumption: large armies strain logistics
            food_per_soldier = (
                p.large_army_food_per_soldier
                if strength > p.large_army_threshold
                else p.base_food_per_soldier
            )
            food_consumed = strength * food_per_soldier + total_pop * p.base_food_per_civilian
            # Winter increases consumption (heating, transport losses)
            if season_idx == 3:  # winter
                food_consumed *= 1.3
            # Food production from agriculture tech and development
            food_produced = 0
            for tid in territories:
                if tid in world_state.territories:
                    t = world_state.territories[tid]
                    dev = getattr(t, "development", 50)
                    fertility = getattr(t, "fertility", 5)
                    tpop = getattr(t, "population", 25000)
                    food_produced += (
                        tpop * (dev / 100) * (fertility / 10) * p.food_production_multiplier
                    )

            # Apply seasonal modifier — winter food is scarce
            seasonal_mult = p.season_food_multipliers[season_idx] if 0 <= season_idx < 4 else 1.0
            food_produced *= seasonal_mult

            # Law effects on food
            for law in laws_to_apply.get(fid, []):
                if law in ("屯田制", "军屯制", "民屯制"):
                    food_produced *= 1.3  # 30% more food from land reclamation
                elif law in ("盐铁专卖", "盐铁官营"):
                    revenue *= 1.15  # 15% more tax from state monopoly

            food_delta = food_produced - food_consumed
            result.food_delta[fid] = food_delta

            # ── Morale ──
            morale_change = economy_support_effect(getattr(faction, "economy_actual", 50))
            # Tax effect
            if tax_rate > 0.2:
                morale_change -= int((tax_rate - 0.2) * 100 * p.morale_tax_penalty)
            # Food effect
            if food + food_delta <= 0:
                morale_change -= 15  # starvation — severe
            elif food_delta < -500:
                # Only penalize significant food deficits
                morale_change -= int(abs(food_delta) / 1000 * p.food_morale_impact)
            elif food_delta > 2000:
                morale_change += int(food_delta / 2000 * p.food_morale_impact)
            # Natural morale regen toward 50 — prevents death spiral
            # H16: No morale recovery when starving (food <= 0)
            # H36m: Tiered recovery — stronger pull at very low morale
            if morale_change <= 0 and food > 0:
                if morale < 10:
                    morale_change += 8  # rapid bounce from near-zero
                elif morale < 20:
                    morale_change += 5  # strong recovery when severely low
                elif morale < 30:
                    morale_change += 3  # moderate recovery
                elif morale < 40:
                    morale_change += 2  # slow recovery toward neutral
            # H36m: Resource-backed morale floor — large factions don't collapse below 5
            # If faction has resources to pay troops, morale shouldn't hit absolute zero
            if morale < 5 and treasury > 50000 and strength > 50000:
                morale_change += 3  # minimum cushion for resource-backed factions
            # Diminishing returns above 80 — harder to reach 100
            if morale >= 80 and morale_change > 0:
                diminishing = int((morale - 80) / 10)  # -1 at 80, -2 at 90, -3 at 99
                morale_change = max(0, morale_change - diminishing)
            # Policy effects (only apply law bonuses once per faction per game)
            for law in laws_to_apply.get(fid, []):
                if law in ("屯田制", "民屯制"):
                    morale_change += 5  # people get land
                elif law in ("九品中正制",):
                    morale_change -= 3  # aristocracy consolidation

            result.morale_delta[fid] = morale_change

            # ── Conscription ──
            conscript_amount = conscriptions.get(fid, 0)
            if conscript_amount > 0:
                # Track consecutive drafts for fatigue
                streak = self._draft_streak.get(fid, 0) + 1
                self._draft_streak[fid] = streak
                # Fatigue: each consecutive draft quarter reduces effective pool
                fatigue_mult = max(0.3, 1.0 - (streak - 1) * p.conscription_fatigue_factor)
                adjusted_pool = int(total_pop * fatigue_mult)
                # Cap: can't conscript more than dynamic max ratio of adjusted population
                # Small factions get higher rates (emergency mobilization)
                dyn_ratio = p.dynamic_conscript_ratio(total_pop)
                max_draft = int(adjusted_pool * dyn_ratio)
                actual_amount = min(conscript_amount, max_draft)
                actual_amount = conscript_with_resources(
                    faction, actual_amount, max_draft, p.conscript_cost
                )
                if actual_amount > 0:
                    faction.strength_actual = getattr(faction, "strength_actual", 0) + actual_amount
                    cost = actual_amount * p.conscript_cost
                    treasury = faction.treasury  # update local for subsequent cost calcs
                    result.food_delta[fid] -= food - faction.food
                    # Drafting reduces food output
                    result.food_delta[fid] -= actual_amount * p.conscript_food_penalty
                    fatigue_note = (
                        f"（连续第{streak}季征兵，效率{int(fatigue_mult * 100)}%）"
                        if streak > 1
                        else ""
                    )
                    result.notable_events.append(
                        f"{fid}征兵{actual_amount}人，花费{cost:.0f}金{fatigue_note}"
                    )
            else:
                # Reset draft streak when no conscription
                self._draft_streak[fid] = 0

            # ── Military Maintenance ──
            # Progressive: each 100k troops above 100k adds +50% to base rate.
            # 50k→750, 150k→3,375, 250k→7,500, 400k→15,000, 500k→22,500
            scale_bracket = max(
                0, (strength - 100000) // 100000
            )  # 0 for <100k, 1 for 100-200k, etc.
            maint_rate = p.military_maintenance_per_soldier * (1.0 + scale_bracket * 0.5)
            maintenance_cost = int(strength * maint_rate)
            if maintenance_cost > 0:
                treasury_after_maint = max(0, treasury - maintenance_cost)
                actual_cost = treasury - treasury_after_maint
                faction.treasury = treasury_after_maint
                treasury = treasury_after_maint
                if actual_cost > 0:
                    scale_note = f"（大军{scale_bracket + 1}级补给）" if scale_bracket > 0 else ""
                    result.notable_events.append(
                        f"{fid}军费{actual_cost}金（兵力{strength}）{scale_note}"
                    )

            # ── Occupation / Governance Costs ──
            # Territories beyond the core count cost gold to administer
            num_territories = len(territories)
            if num_territories > p.core_territory_count:
                occupied = num_territories - p.core_territory_count
                occupation_cost = int(occupied * p.occupation_cost_per_territory)
                treasury_after_occ = max(0, treasury - occupation_cost)
                actual_occ_cost = treasury - treasury_after_occ
                faction.treasury = treasury_after_occ
                treasury = treasury_after_occ
                if actual_occ_cost > 0:
                    result.notable_events.append(
                        f"{fid}领地治理{actual_occ_cost}金（{num_territories}领地，{p.core_territory_count}核心+{occupied}占领区）"
                    )

            # ── Development ──
            dev_changes: dict[str, float] = {}
            for tid in territories:
                if tid in world_state.territories:
                    t = world_state.territories[tid]
                    old_dev = getattr(t, "development", 50)
                    # Investment from tax revenue boosts development
                    invest_ratio = 0.01 if fid == world_state.player_faction_id else 0.003
                    new_dev = old_dev * p.development_decay + invest_ratio * (
                        revenue / max(len(territories), 1)
                    )
                    new_dev = max(0, min(100, new_dev))
                    dev_changes[tid] = new_dev - old_dev
                    t.development = new_dev
            result.development_changes[fid] = dev_changes

            # ── Apply deterministic changes ──
            result.tax_revenue[fid] = revenue
            food_delta = result.food_delta[fid]
            faction.treasury += int(revenue)
            faction.food = max(0, int(food + food_delta))
            faction.morale_actual = max(0, min(100, morale + morale_change))

            # Record resource changes for narrative
            result.resource_changes[fid] = {
                "food_delta": int(food_delta),
                "tax_revenue": int(revenue),
                "food_before": food,
                "food_after": faction.food,
                "unmet_food": max(0, -(food + food_delta)),
            }

        return result

    def execute_treasury_penalties(self, world_state, result=None, apply_to_player=False):
        """Apply domain-owned, auditable resource penalties exactly once."""
        return apply_treasury_penalties(world_state, self.penalty_rules, result, apply_to_player)
