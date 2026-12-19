"""Plan fiscal/food penalties without mutating state or reviving lost troops."""

from __future__ import annotations

import math
from dataclasses import dataclass, fields, replace

from ..military.recruitment import _army_reductions
from ..world import is_settled


@dataclass(frozen=True)
class PenaltyRules:
    minimum_strength: int
    bankruptcy_morale_loss: int
    desertion_bands: tuple
    desertion_default_rate: float
    forced_disband_threshold: int
    forced_disband_rate: float
    forced_disband_minimum: int
    food_strength_threshold: int
    food_loss_rate: float
    food_minimum_loss: int
    food_morale_loss: int
    collapse_morale_threshold: int
    collapse_strength_threshold: int
    collapse_loss_rate: float
    collapse_minimum_loss: int
    morale_bands: tuple

    @classmethod
    def from_mapping(cls, data):
        expected = {f.name for f in fields(cls)}
        if set(data) != expected:
            raise ValueError("Fiscal penalty settings are incomplete or unknown")
        values = dict(data)
        for key in ("desertion_bands", "morale_bands"):
            rows = values[key]
            if (
                not isinstance(rows, (list, tuple))
                or not rows
                or any(not isinstance(r, (list, tuple)) or len(r) != 2 for r in rows)
            ):
                raise ValueError(f"Invalid penalty bands: {key}")
            if any(
                isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v)
                for r in rows
                for v in r
            ):
                raise ValueError("Penalty bands must be finite")
            values[key] = tuple(tuple(r) for r in rows)
        if any(
            a[0] >= b[0]
            for a, b in zip(values["desertion_bands"], values["desertion_bands"][1:], strict=False)
        ):
            raise ValueError("Desertion bands must increase")
        if any(
            a[0] <= b[0]
            for a, b in zip(values["morale_bands"], values["morale_bands"][1:], strict=False)
        ):
            raise ValueError("Morale bands must decrease")
        for key, value in values.items():
            if key.endswith("bands"):
                continue
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or value < 0
            ):
                raise ValueError(f"Invalid penalty setting: {key}")
            if key.endswith("rate") and value > 1:
                raise ValueError(f"Invalid penalty rate: {key}")
            if not key.endswith("rate") and not isinstance(value, int):
                raise ValueError(f"Penalty threshold/count must be an integer: {key}")
        if any(limit < 0 or not 0 <= rate <= 1 for limit, rate in values["desertion_bands"]):
            raise ValueError("Invalid desertion bands")
        if any(limit < 0 or not isinstance(delta, int) for limit, delta in values["morale_bands"]):
            raise ValueError("Invalid morale bands")
        return cls(**values)


@dataclass(frozen=True)
class PenaltyPlan:
    before_strength: int
    after_strength: int
    before_morale: float
    after_morale: float
    losses: tuple
    reconciled_units: int = 0


def plan_penalties(*, treasury, food, strength, morale, rules, starvation_fraction=None, solvent_morale=True):
    """Loss branches compose on remaining troops; bankruptcy suppresses rout."""
    if any(
        isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0
        for v in (treasury, food, strength, morale)
    ):
        raise ValueError("Invalid faction resources")
    if int(strength) != strength or not 0 <= morale <= 100:
        raise ValueError("Troops must be integral and morale must be in [0,100]")
    remaining = int(strength)
    floor = min(remaining, rules.minimum_strength)
    morale_delta = 0
    losses = []

    def lose(label, requested):
        nonlocal remaining
        actual = min(max(0, int(requested)), remaining - floor)
        remaining -= actual
        if actual:
            losses.append((label, actual))

    broke = treasury <= 0
    if starvation_fraction is not None and (
        isinstance(starvation_fraction, bool)
        or not isinstance(starvation_fraction, (int, float))
        or not math.isfinite(starvation_fraction)
        or not 0 <= starvation_fraction <= 1
    ):
        raise ValueError("Invalid ration shortfall")
    fraction = float(food <= 0) if starvation_fraction is None else starvation_fraction
    starving = fraction > 0
    if broke:
        morale_delta -= rules.bankruptcy_morale_loss
        rate = next(
            (r for limit, r in rules.desertion_bands if strength <= limit),
            rules.desertion_default_rate,
        )
        lose("欠饷逃兵", int(strength * rate))
        if strength > rules.forced_disband_threshold:
            lose(
                "裁军转为预备役",
                max(rules.forced_disband_minimum, int(strength * rules.forced_disband_rate)),
            )
    elif solvent_morale:
        ratio = treasury / max(strength, 1)
        morale_delta += next((delta for limit, delta in rules.morale_bands if ratio > limit), 0)
    if starving and remaining > rules.food_strength_threshold:
        lose("缺粮减员", int(max(rules.food_minimum_loss, int(remaining * rules.food_loss_rate)) * fraction))
        morale_delta -= round(rules.food_morale_loss * fraction)
    # Do not add a third bankruptcy death spiral or overwrite earlier losses.
    if (
        not broke
        and not starving
        and morale <= rules.collapse_morale_threshold
        and remaining > rules.collapse_strength_threshold
    ):
        lose(
            "士气溃散", max(rules.collapse_minimum_loss, int(remaining * rules.collapse_loss_rate))
        )
    return PenaltyPlan(
        int(strength), remaining, morale, max(0, min(100, morale + morale_delta)), tuple(losses)
    )


def apply_treasury_penalties(world_state, rules, result=None, apply_to_player=False):
    """Validate all actors and deployed-unit plans before applying any effects."""
    plans = []
    for fid, faction in world_state.factions.items():
        if (
            not getattr(faction, "is_active", True)
            or not is_settled(world_state, fid)
            or (not apply_to_player and fid == getattr(world_state, "player_faction_id", None))
        ):
            continue
        changes = (getattr(result, "resource_changes", {}) or {}).get(fid, {})
        fraction = None
        if "food_unmet" in changes:
            fraction = changes["food_unmet"] / max(1, changes.get("food_demand", 0))
        plan = plan_penalties(
            treasury=faction.treasury,
            food=faction.food,
            strength=faction.strength_actual,
            morale=faction.morale_actual,
            rules=rules, starvation_fraction=fraction,
            solvent_morale=getattr(faction, "morale_baseline", None) is None,
        )
        armies = getattr(world_state, "armies", {})
        deployed = sum(a.total_troops for a in armies.values() if a.faction_id == fid)
        # Faction strength is the authoritative total. Legacy saves can retain
        # stale army units; reconcile those separately from actual casualties.
        plan = replace(plan, reconciled_units=max(0, deployed - plan.before_strength))
        reductions = _army_reductions(armies, fid, max(0, deployed - plan.after_strength))
        shortfall = float(faction.food <= 0) if fraction is None else fraction
        military_morale_loss = ((rules.bankruptcy_morale_loss if faction.treasury <= 0 else 0)
                                + round(rules.food_morale_loss * shortfall))
        plans.append((fid, faction, plan, reductions, military_morale_loss))
    events = []
    for fid, faction, plan, reductions, military_morale_loss in plans:
        for army, unit, loss in reductions:
            garrison = getattr(army, "garrison_troops", None)
            army.units[unit] -= loss
            if garrison is not None:
                army.garrison_troops = min(garrison, army.total_troops)
        faction.strength_actual = plan.after_strength
        faction.morale_actual = plan.after_morale
        if military_morale_loss:
            for army in world_state.armies.values():
                if army.faction_id == fid and army.total_troops:
                    army.morale = max(0, army.morale - military_morale_loss)
        events.extend(f"{fid}{label}{amount}人" for label, amount in plan.losses)
        if plan.reconciled_units:
            events.append(f"{fid}单位台账校正{plan.reconciled_units}人（不计为本季伤亡）")
        delta = plan.after_morale - plan.before_morale
        if delta:
            events.append(f"{fid}财政与粮食结算：民心{delta:+g}")
    if result is not None and hasattr(result, "notable_events"):
        result.notable_events.extend(events)
    return {fid: plan for fid, _, plan, _, _ in plans}
