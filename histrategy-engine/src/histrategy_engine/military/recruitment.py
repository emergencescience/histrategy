"""Faction-level recruitment rules, independent of LLMs and room orchestration."""

from __future__ import annotations

import math
from dataclasses import dataclass

from ..settlement_factors import public_support_index, recruitment_factor


@dataclass(frozen=True)
class RecruitmentRules:
    recruit_rate: float = 0.03
    conscript_rate: float = 0.02
    standing_army_rate: float = 0.15
    recruit_cost: float = 0.5
    conscript_cost: float = 0.3
    disband_refund: float = 0.2
    disband_rate: float = 0.15
    minimum_action: int = 50
    minimum_garrison: int = 500
    conscript_morale_penalty: float = 2

    @classmethod
    def from_mapping(cls, data):
        unknown = set(data) - set(cls.__dataclass_fields__)
        if unknown:
            raise ValueError(f"Unknown recruitment settings: {sorted(unknown)}")
        result = cls(**data)
        for key in cls.__dataclass_fields__:
            value = getattr(result, key)
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or value < 0
            ):
                raise ValueError(f"Invalid recruitment setting: {key}")
            if key.endswith("_rate") and value > 1:
                raise ValueError(f"Recruitment rate exceeds one: {key}")
        for key in ("minimum_action", "minimum_garrison"):
            if not isinstance(getattr(result, key), int):
                raise ValueError(f"{key} must be an integer")
        if result.recruit_cost <= 0 or result.conscript_cost <= 0 or result.minimum_action < 1:
            raise ValueError("Recruitment costs and minimum action must be positive")
        return result


@dataclass(frozen=True)
class RecruitmentAction:
    kind: str
    amount: int

    @classmethod
    def from_command(cls, command):
        if not isinstance(command, dict):
            raise ValueError("Expected a structured command")
        kind, params = command.get("type"), command.get("params")
        if (
            not isinstance(kind, str)
            or kind not in {"recruit", "conscript", "disband"}
            or not isinstance(params, dict)
        ):
            raise ValueError("Not a recruitment command")
        value = params.get("amount")
        if isinstance(value, bool):
            raise ValueError("Invalid amount")
        try:
            amount = int(value)
        except (TypeError, ValueError, OverflowError):
            raise ValueError("Amount must be an integer") from None
        if amount <= 0 or (not isinstance(value, str) and value != amount):
            raise ValueError("Amount must be a positive integer")
        return cls(kind, amount)


@dataclass(frozen=True)
class RecruitmentResult:
    kind: str
    amount: int = 0
    treasury_delta: float = 0
    morale_delta: float = 0
    reason: str = ""
    food_delta: float = 0

    @property
    def accepted(self):
        return self.amount > 0


def plan_recruitment(action, *, population, strength, treasury, rules, remaining, food=None, factor=1.0):
    """Compute effects without mutations. Population includes enlisted residents."""
    if (
        action.kind not in {"recruit", "conscript", "disband"}
        or isinstance(action.amount, bool)
        or not isinstance(action.amount, int)
        or action.amount <= 0
    ):
        return RecruitmentResult(action.kind, reason="invalid_action")
    values = (population, strength, treasury, remaining, factor) + (() if food is None else (food,))
    if any(
        isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0
        for v in values
    ):
        return RecruitmentResult(action.kind, reason="invalid_state")
    if action.kind == "disband":
        amount = min(action.amount, int(remaining), max(0, int(strength) - rules.minimum_garrison))
        delta = amount * rules.disband_refund
        morale = 0
    else:
        cost = rules.recruit_cost if action.kind == "recruit" else rules.conscript_cost
        headroom = max(0, int(population * rules.standing_army_rate) - int(strength))
        adjusted = int(action.amount * max(0.5, min(1.5, factor)))
        amount = min(adjusted, int(remaining), headroom, int(treasury / cost))
        if food is not None:
            amount = min(amount, int(food))
        delta = -amount * cost
        morale = -rules.conscript_morale_penalty if action.kind == "conscript" else 0
    if amount < rules.minimum_action:
        return RecruitmentResult(action.kind, reason="below_minimum_or_budget")
    return RecruitmentResult(
        action.kind, amount, delta, morale,
        food_delta=-amount if action.kind != "disband" and food is not None else 0,
    )


def _army_reductions(armies, faction_id, amount):
    """Allocate exact losses by largest remainder, preserving integer totals."""
    units = [
        (str(aid), str(unit), army, unit, count)
        for aid, army in armies.items()
        if army.faction_id == faction_id
        for unit, count in army.units.items()
        if count > 0
    ]
    units.sort(key=lambda item: (item[0], item[1]))
    total = sum(item[4] for item in units)
    if not total or not amount:
        return []
    losses = [amount * item[4] // total for item in units]
    order = sorted(range(len(units)), key=lambda i: (-(amount * units[i][4] % total), i))
    for i in order[: amount - sum(losses)]:
        losses[i] += 1
    return [(item[2], item[3], loss) for item, loss in zip(units, losses, strict=True)]


def apply_recruitment_commands(world_state, faction_id, commands, rules, *, budgets=None):
    """Apply validated effects once; caller selects actors, never numerical rules."""
    faction = world_state.factions[faction_id]
    population = faction.population
    strength = faction.strength_actual
    state_values = (population, strength, faction.treasury, faction.morale_actual)
    if any(
        isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0
        for v in state_values
    ):
        return [RecruitmentResult("", reason="invalid_state")]
    if budgets is None:
        budgets = {}
    for kind, limit in (("recruit", int(population * rules.recruit_rate)),
                        ("conscript", int(population * rules.conscript_rate)),
                        ("disband", int(strength * rules.disband_rate))):
        budgets.setdefault(kind, limit)
    results = []
    for command in commands:
        try:
            action = RecruitmentAction.from_command(command)
        except ValueError:
            continue
        result = plan_recruitment(
            action,
            population=faction.population,
            strength=faction.strength_actual,
            treasury=faction.treasury,
            rules=rules,
            remaining=budgets[action.kind],
            food=getattr(faction, "food", None),
            factor=recruitment_factor(public_support_index(faction), getattr(faction, "economy_actual", 50)),
        )
        if not result.accepted:
            results.append(result)
            continue
        armies = getattr(world_state, "armies", {})
        reductions = []
        if action.kind == "disband":
            deployed = sum(a.total_troops for a in armies.values() if a.faction_id == faction_id)
            if deployed > faction.strength_actual:
                results.append(
                    RecruitmentResult(action.kind, reason="inconsistent_deployed_strength")
                )
                continue
            reserve = faction.strength_actual - deployed
            reductions = _army_reductions(armies, faction_id, max(0, result.amount - int(reserve)))
        # All checks and the complete integer army plan precede mutation.
        for army, unit, loss in reductions:
            garrison = getattr(army, "garrison_troops", None)
            army.units[unit] -= loss
            if garrison is not None:
                army.garrison_troops = min(garrison, army.total_troops)
        faction.strength_actual += -result.amount if action.kind == "disband" else result.amount
        faction.treasury += result.treasury_delta
        if result.food_delta:
            faction.food += result.food_delta
        faction.morale_actual = max(0, faction.morale_actual + result.morale_delta)
        budgets[action.kind] -= result.amount
        results.append(result)
    return results


@dataclass(frozen=True)
class TerritoryRecruitmentRules:
    max_rate: float

    @classmethod
    def from_mapping(cls, data):
        if set(data) != {"max_rate"}:
            raise ValueError("Territorial recruitment expects max_rate")
        value = data["max_rate"]
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or not 0 <= value <= 1
        ):
            raise ValueError("Territorial recruitment rate must be in [0,1]")
        return cls(value)
