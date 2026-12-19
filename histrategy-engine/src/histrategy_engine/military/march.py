"""Scenario-calibrated strategic marching on the existing territory graph."""
from __future__ import annotations

from dataclasses import dataclass
from math import asin, ceil, cos, radians, sin, sqrt
from typing import TYPE_CHECKING

from ..world import Army, UnitType, WorldState

if TYPE_CHECKING:
    from ..map import MapEngine


@dataclass(frozen=True)
class MarchRules:
    quarter_days: int
    road_detour_factor: float
    fallback_leg_km: float
    speed_km_per_day: dict[str, float]
    extra_food_kg_per_soldier_day: float
    attrition_grace_days: float
    attrition_per_day: float
    shortage_attrition_per_day: float
    max_attrition: float
    difficult_corridors: dict[str, float]
    coordinates: dict[str, list[float]]

    def leg_days(self, origin: str, destination: str, speed: float, map_engine: MapEngine) -> float:
        a, b = self.coordinates.get(origin), self.coordinates.get(destination)
        distance = self.fallback_leg_km
        if a and b:
            lat_a, lon_a, lat_b, lon_b = map(radians, (*a, *b))
            haversine = sin((lat_b - lat_a) / 2) ** 2 + cos(lat_a) * cos(lat_b) * sin((lon_b - lon_a) / 2) ** 2
            distance = 6371 * 2 * asin(sqrt(min(1.0, haversine)))
        corridor = ':'.join(sorted((origin, destination)))
        terrain = max(map_engine.get_move_cost(origin, UnitType.INFANTRY),
                      map_engine.get_move_cost(destination, UnitType.INFANTRY),
                      self.difficult_corridors.get(corridor, 1.0))
        # Even neighboring seats require time to deploy and cross the corridor.
        return max(1.0, distance * self.road_detour_factor * terrain / speed)


@dataclass(frozen=True)
class MarchPlan:
    path: list[str]
    days: float = 0.0
    food_required: int = 0
    food_spent: int = 0
    attrition: float = 0.0
    reason: str = ''


def plan_march(army: Army, destination: str, map_engine: MapEngine, world: WorldState,
               rules: MarchRules, elapsed_days: float) -> MarchPlan:
    faction = world.factions[army.faction_id]
    allies = {fid for fid, other in world.factions.items()
              if fid in faction.allies or army.faction_id in other.allies}
    # A guarded foreign city can be attacked as a destination. Passing through
    # its strategic corridor requires clearing the garrison or finding a bypass.
    blocked = {other.location for other in world.armies.values()
               if other.total_troops > 0 and other.faction_id not in {army.faction_id, *allies}}
    speed = min((rules.speed_km_per_day[u.value] for u, count in army.units.items() if count > 0),
                default=rules.speed_km_per_day['infantry'])

    def edge_days(origin: str, target: str) -> float:
        return rules.leg_days(origin, target, speed, map_engine)

    path = map_engine.find_path(army.location, destination, army.faction_id,
                                blocked_territories=blocked, allied_factions=allies, edge_cost=edge_days)
    if not path.path:
        unguarded = map_engine.find_path(army.location, destination, army.faction_id,
                                         allied_factions=allies, edge_cost=edge_days, ignore_crossings=True)
        reason = 'route_blocked' if unguarded.path else '无法到达目的地'
        return MarchPlan([], reason=reason)

    days = 0.0
    traversed = [army.location]
    for origin, target in zip(path.path, path.path[1:]):
        leg = edge_days(origin, target)
        if elapsed_days + days + leg > rules.quarter_days:
            break
        days += leg
        traversed.append(target)
    if len(traversed) == 1:
        return MarchPlan([], reason='quarter_travel_limit')

    # Ordinary quarterly rations have already been charged by the economy.
    # Only the expedition's extra provisioning and transport loss are charged here.
    required = ceil(army.total_troops * days * rules.extra_food_kg_per_soldier_day
                    * world.season.supply_multiplier / 1000)
    paid = min(max(0, int(faction.food)), required)
    exposure = max(0.0, elapsed_days + days - rules.attrition_grace_days) - max(0.0, elapsed_days - rules.attrition_grace_days)
    shortage = (required - paid) / max(1, required)
    attrition = min(rules.max_attrition, exposure * rules.attrition_per_day + shortage * days * rules.shortage_attrition_per_day)
    reason = 'quarter_travel_limit' if traversed[-1] != destination else ''
    return MarchPlan(traversed, days, required, paid, attrition, reason)
