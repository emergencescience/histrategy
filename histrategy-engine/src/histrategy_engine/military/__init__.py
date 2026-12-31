"""
Military Engine — recruitment, movement, combat, and supply.

Pure-math engine. No LLM dependency.
"""

from __future__ import annotations

import math
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ..settlement_factors import public_support_index, recruitment_factor, recruitment_food_per_unit
from ..world import (
    Army,
    BattleResult,
    CombatResult,
    Season,
    TerrainType,
    Territory,
    UnitType,
    WorldState,
)
from .march import MarchRules, plan_march

if TYPE_CHECKING:
    from ..character import CharacterEngine
    from ..map import MapEngine

# ─── Unit stats ──────────────────────────────────────────────────

UNIT_STATS: dict[UnitType, dict] = {
    UnitType.INFANTRY: {"cost": 3, "atk": 10, "def": 10, "speed": 1},
    UnitType.CAVALRY: {"cost": 10, "atk": 14, "def": 7, "speed": 2},
    UnitType.ARCHER: {"cost": 6, "atk": 8, "def": 13, "speed": 1},
    UnitType.NAVY: {"cost": 8, "atk": 9, "def": 10, "speed": 1.5},
}

# Unit special terrain bonuses (applied on top of terrain modifiers)
UNIT_TERRAIN_BONUSES: dict[UnitType, dict[str, float]] = {
    UnitType.INFANTRY: {"city_defense": 5},
    UnitType.CAVALRY: {"plains_attack": 5},
    UnitType.ARCHER: {"forest_defense": 3},
    UnitType.NAVY: {"river_attack": 8},
}

# Resource requirements for recruitment
UNIT_RESOURCES: dict[UnitType, list[str]] = {
    UnitType.INFANTRY: [],
    UnitType.CAVALRY: ["horse_resource"],
    UnitType.ARCHER: ["iron_resource"],
    UnitType.NAVY: ["has_river_or_coast"],
}

SUPPLY_RANGE = 2
MAX_ATTRITION = 0.20  # 20% max troop loss per turn from attrition
ATTRITION_PER_TILE = 0.05  # 5% per tile beyond supply range
WINTER_CONSUMPTION_MULT = 1.5

# ─── Result types ────────────────────────────────────────────────


@dataclass
class RecruitResult:
    territory_id: str
    unit_type: UnitType
    amount: int
    cost: int
    success: bool
    reason: str = ""
    food_cost: int = 0


@dataclass
class MoveResult:
    army_id: str
    from_location: str
    to_location: str
    distance_tiles: int
    success: bool
    reason: str = ""
    path: list[str] = field(default_factory=list)
    travel_days: float = 0.0
    food_required: int = 0
    food_spent: int = 0
    troops_lost: int = 0


@dataclass
class SupplyStatus:
    army_id: str
    supply_level: int
    in_range: bool
    attrition_pct: float
    winter_penalty: float
    troops_lost: int = 0


# ─── Military Engine ─────────────────────────────────────────────


class MilitaryEngine:
    """Handles recruitment, movement, combat resolution, and supply."""

    def __init__(self, territory_recruitment_rules=None, recruitment_rules=None, march_rules=None,
                 campaign_environment=None):
        from ..rules.interpreter import RuleInterpreter
        from .recruitment import RecruitmentRules, TerritoryRecruitmentRules

        rules = RuleInterpreter() if territory_recruitment_rules is None or recruitment_rules is None else None
        self.territory_recruitment_rules = territory_recruitment_rules or TerritoryRecruitmentRules.from_mapping(
            rules.get_constant("territory_recruitment")
        )
        self.recruitment_rules = recruitment_rules or RecruitmentRules.from_mapping(rules.get_constant("recruitment"))
        self.march_rules = MarchRules(**march_rules) if march_rules else None
        self.campaign_environment = campaign_environment or {}

    # ── Recruitment ──

    def recruit(
        self,
        territory: Territory,
        unit_type: UnitType,
        amount: int,
        treasury: int,
        population: int,
        food: int | None = None,
        recruitment_factor: float = 1.0,
        *, remaining: int | None = None,
    ) -> RecruitResult:
        if isinstance(amount, bool) or not isinstance(amount,int) or amount <= 0:
            return RecruitResult(
                territory_id=territory.id,
                unit_type=unit_type,
                amount=0,
                cost=0,
                success=False,
                reason="招募数量必须大于0",
            )

        values = (population, treasury, territory.population)
        if any(isinstance(v,bool) or not isinstance(v,(int,float)) or not math.isfinite(v) or v < 0 for v in values):
            return RecruitResult(territory.id,unit_type,0,0,False,"资源状态无效")
        if remaining is not None and (isinstance(remaining,bool) or not isinstance(remaining,int) or remaining < 0):
            return RecruitResult(territory.id,unit_type,0,0,False,"募兵额度无效")

        if unit_type not in UNIT_STATS:
            return RecruitResult(territory.id, unit_type, 0, 0, False, "未知兵种")
        if amount > population:
            return RecruitResult(territory.id, unit_type, 0, 0, False, "人口不足")

        if isinstance(recruitment_factor, bool) or not isinstance(recruitment_factor, (int, float)) or not math.isfinite(recruitment_factor):
            return RecruitResult(territory.id, unit_type, 0, 0, False, "募兵系数无效")
        amount = int(amount * max(0.5, min(1.5, recruitment_factor)))
        stats = UNIT_STATS[unit_type]
        cost_per_unit = stats["cost"]
        total_cost = cost_per_unit * amount

        # Check resource requirements
        for res in UNIT_RESOURCES.get(unit_type, []):
            if res == "horse_resource" and not territory.horse_resource:
                return RecruitResult(
                    territory_id=territory.id,
                    unit_type=unit_type,
                    amount=amount,
                    cost=total_cost,
                    success=False,
                    reason=f"招募{unit_type.value}需要马匹资源",
                )
            if res == "iron_resource" and not territory.iron_resource:
                return RecruitResult(
                    territory_id=territory.id,
                    unit_type=unit_type,
                    amount=amount,
                    cost=total_cost,
                    success=False,
                    reason=f"招募{unit_type.value}需要铁矿资源",
                )
            if res == "has_river_or_coast" and not (territory.has_river or territory.has_coast):
                return RecruitResult(
                    territory_id=territory.id,
                    unit_type=unit_type,
                    amount=amount,
                    cost=total_cost,
                    success=False,
                    reason=f"招募{unit_type.value}需要河流或海岸",
                )

        # The caller carries a per-turn budget across repeated commands.
        max_allowed = int(territory.population * self.territory_recruitment_rules.max_rate)
        if remaining is not None:
            max_allowed = min(max_allowed, remaining)
        amount = min(amount, max_allowed)
        if amount <= 0:
            return RecruitResult(territory.id, unit_type, 0, 0, False, "本季募兵额度已用尽")
        total_cost = cost_per_unit * amount

        if treasury < total_cost:
            return RecruitResult(
                territory_id=territory.id,
                unit_type=unit_type,
                amount=amount,
                cost=total_cost,
                success=False,
                reason=f"资金不足: 需要{total_cost}，当前{treasury}",
            )

        if population < amount:
            return RecruitResult(
                territory_id=territory.id,
                unit_type=unit_type,
                amount=amount,
                cost=total_cost,
                success=False,
                reason=f"人口不足: 需要{amount}，当前{population}",
            )

        food_cost = amount * recruitment_food_per_unit(unit_type.value)
        if food is not None and food < food_cost:
            return RecruitResult(
                territory_id=territory.id,
                unit_type=unit_type,
                amount=amount,
                cost=total_cost,
                success=False,
                reason=f"粮食不足: 需要{food_cost}，当前{food}",
            )

        return RecruitResult(
            territory_id=territory.id,
            unit_type=unit_type,
            amount=amount,
            cost=total_cost,
            success=True,
            reason="",
            food_cost=food_cost,
        )

    def apply_territory_recruitment(self, world_state, faction_id, territory_id, unit_type, amount, *, budgets):
        """Validate and apply accepted units, costs and civilian population once."""
        faction = world_state.factions.get(faction_id)
        territory = world_state.territories.get(territory_id)
        if faction is None or territory is None or territory.owner_id != faction_id or not faction.is_active:
            return RecruitResult(territory_id,unit_type,0,0,False,"只能在己方领地募兵")
        strength = faction.strength_actual
        if isinstance(strength,bool) or not isinstance(strength,(int,float)) or not math.isfinite(strength) or strength < 0 or int(strength) != strength:
            return RecruitResult(territory_id,unit_type,0,0,False,"兵力状态无效")
        key = (faction_id,territory_id)
        remaining = budgets.get(key,int(territory.population * self.territory_recruitment_rules.max_rate))
        result = self.recruit(
            territory, unit_type, amount, faction.treasury, territory.population,
            food=faction.food,
            recruitment_factor=recruitment_factor(public_support_index(faction), getattr(faction, "economy_actual", 50)),
            remaining=remaining,
        )
        if not result.success:
            return result
        candidates = [(str(aid),army) for aid,army in world_state.armies.items()
                      if army.faction_id == faction_id and army.location == territory_id]
        if candidates:
            army = sorted(candidates,key=lambda item:item[0])[0][1]
        else:
            army_id = f"army_{faction_id}_{territory_id}"
            if army_id in world_state.armies:
                return RecruitResult(territory_id,unit_type,0,0,False,"军队标识冲突")
            army = Army(id=army_id,faction_id=faction_id,location=territory_id,garrison_troops=0)
        # Consume exactly the accepted amount, never the requested amount.
        faction.treasury -= result.cost
        faction.food -= result.food_cost
        territory.population -= result.amount
        army.units[unit_type] = army.units.get(unit_type,0)+result.amount
        faction.strength_actual += result.amount
        world_state.armies[army.id] = army
        budgets[key] = remaining-result.amount
        return result

    # ── Movement ──

    def move_army(
        self,
        army: Army,
        destination: str,
        map_engine: MapEngine,
        *,
        world_state: WorldState | None = None,
        elapsed_days: float = 0.0,
    ) -> MoveResult:
        if army.location == destination:
            return MoveResult(
                army_id=army.id,
                from_location=army.location,
                to_location=destination,
                distance_tiles=0,
                success=True,
                reason="已在目标位置",
            )

        if self.march_rules and world_state is not None:
            origin = army.location
            plan = plan_march(army, destination, map_engine, world_state, self.march_rules, elapsed_days)
            if not plan.path:
                return MoveResult(army.id, origin, origin, 0, False, plan.reason)
            army.location = plan.path[-1]
            losses = self._apply_casualties(army, plan.attrition)
            return MoveResult(army.id, origin, army.location, len(plan.path) - 1, True, plan.reason,
                              plan.path, plan.days, plan.food_required, plan.food_spent, sum(losses.values()))

        path_result = map_engine.find_path(army.location, destination, army.faction_id)

        if not path_result.path or path_result.total_cost == float("inf"):
            return MoveResult(
                army_id=army.id,
                from_location=army.location,
                to_location=destination,
                distance_tiles=0,
                success=False,
                reason="无法到达目的地",
            )

        # Calculate army speed: slowest unit determines speed
        army_speed = self._army_speed(army)
        path_tiles = len(path_result.path) - 1  # number of edges to traverse

        if path_tiles == 0:
            return MoveResult(
                army_id=army.id,
                from_location=army.location,
                to_location=destination,
                distance_tiles=0,
                success=True,
                reason="已在目标位置",
            )

        # Move up to army_speed tiles along the path
        max_step = min(path_tiles, max(1, int(army_speed)))
        new_location = path_result.path[max_step]

        origin = army.location
        army.location = new_location

        return MoveResult(
            army_id=army.id,
            from_location=origin,
            to_location=new_location,
            distance_tiles=max_step,
            success=True,
            reason="",
        )

    def _army_speed(self, army: Army) -> float:
        speeds = []
        for unit_type, count in army.units.items():
            if count > 0:
                speeds.append(UNIT_STATS[unit_type]["speed"])
        return min(speeds) if speeds else 1.0

    def campaign_exposed(self, army: Army, territory: Territory) -> bool:
        rules = self.campaign_environment
        return (army.faction_id in rules.get("factions", [])
                and (territory.id in rules.get("territories", [])
                     or territory.climate_zone in rules.get("climate_zones", [])))

    def campaign_attrition(self, army: Army, territory: Territory, season: Season) -> int:
        if not self.campaign_exposed(army, territory):
            return 0
        rate = self.campaign_environment.get("seasonal_attrition", {}).get(season.value, 0)
        return sum(self._apply_casualties(army, rate).values())

    def water_combat_factor(self, army: Army, territory: Territory) -> float:
        if not self.campaign_exposed(army, territory) or not (
            territory.terrain_type in (TerrainType.RIVER, TerrainType.WETLAND, TerrainType.COAST)
            or territory.has_river or territory.has_coast
        ):
            return 1.0
        navy_share = army.units.get(UnitType.NAVY, 0) / max(1, army.total_troops)
        land_factor = self.campaign_environment.get("water_land_power", 1.0)
        return land_factor + (1 - land_factor) * navy_share

    # ── Battle resolution ──

    def resolve_battle(
        self,
        attacker: Army,
        defender: Army,
        location: str,
        map_engine: MapEngine,
        char_engine: CharacterEngine | None = None,
        defender_support: list[Army] | None = None,
    ) -> CombatResult:
        terrain = map_engine.get_terrain(location)
        defender_support = defender_support or []

        # Calculate base power
        atk_power = self._calculate_power(attacker, is_attack=True, terrain=terrain)
        def_power = self._calculate_power(defender, is_attack=False, terrain=terrain)

        # Apply terrain modifier per unit type
        atk_terrain_mod = self._aggregate_terrain_mod(attacker, location, map_engine, "attack")
        def_terrain_mod = self._aggregate_terrain_mod(defender, location, map_engine, "defense")

        atk_power *= atk_terrain_mod
        def_power *= def_terrain_mod

        # Apply commander bonuses
        if char_engine and attacker.commander_id:
            atk_power *= char_engine.get_commander_bonus(attacker.commander_id)
        if char_engine and defender.commander_id:
            def_power *= char_engine.get_commander_bonus(defender.commander_id)

        # Only the local owner can use the city walls in an assault.
        territory = map_engine.territories.get(location)
        if territory:
            atk_power *= self.water_combat_factor(attacker, territory)
            def_power *= self.water_combat_factor(defender, territory)
        for ally in defender_support:
            power = self._calculate_power(ally, is_attack=False, terrain=terrain)
            power *= self._aggregate_terrain_mod(ally, location, map_engine, "defense")
            if char_engine and ally.commander_id:
                power *= char_engine.get_commander_bonus(ally.commander_id)
            if territory:
                power *= self.water_combat_factor(ally, territory)
            def_power += power
        if territory and territory.owner_id == defender.faction_id:
            def_power *= map_engine.get_fortification_bonus(location)

        # ── Terrain defense modifier ──
        # Mountainous/hill terrain favors defenders (historical: Sichuan basin,
        # Fujian highlands repelled invaders for centuries)
        if terrain in (TerrainType.MOUNTAIN, TerrainType.HILLS):
            def_power *= 1.30  # +30% defense in rough terrain
            # Cavalry is severely hindered in mountains
            if terrain == TerrainType.MOUNTAIN:
                atk_power *= 0.70  # -30% attack in mountains

        # ── Cavalry charge bonus ──
        # Factions with significant cavalry get a decisive advantage
        # against infantry-heavy defenders (historical: Eight Banners vs Ming infantry)
        atk_cav = attacker.units.get(UnitType.CAVALRY, 0)
        atk_total = attacker.total_troops
        def_cav = sum(a.units.get(UnitType.CAVALRY, 0) for a in [defender, *defender_support])
        def_total = sum(a.total_troops for a in [defender, *defender_support])
        atk_cav_ratio = atk_cav / max(atk_total, 1)
        def_cav_ratio = def_cav / max(def_total, 1)

        if (atk_cav_ratio > 0.25 and def_cav_ratio < 0.15
                and (not territory or self.water_combat_factor(attacker, territory) == 1.0)):
            # Cavalry charge against infantry: +30% power
            atk_power *= 1.30
        if atk_cav_ratio > 0.35 and terrain == TerrainType.PLAINS:
            # Heavy cavalry on open plains: devastating charge, additional +15%
            atk_power *= 1.15

        # ── Navy vs non-navy coastal advantage ──
        atk_navy = attacker.units.get(UnitType.NAVY, 0)
        def_navy = sum(a.units.get(UnitType.NAVY, 0) for a in [defender, *defender_support])
        if atk_navy > 0 and def_navy == 0:
            t = map_engine.territories.get(location)
            if t and (t.has_coast or t.has_river):
                atk_power *= 1.20  # Naval superiority on coastal/river terrain

        # Determine result
        ratio = float("inf") if def_power == 0 else atk_power / def_power

        if ratio > 2.0:
            result = BattleResult.DECISIVE_VICTORY
            atk_loss_pct, def_loss_pct = 0.05, 0.50
        elif ratio > 1.3:
            result = BattleResult.VICTORY
            atk_loss_pct, def_loss_pct = 0.10, 0.30
        elif ratio > 0.7:
            result = BattleResult.DRAW
            atk_loss_pct, def_loss_pct = 0.15, 0.15
        elif ratio > 0.5:
            result = BattleResult.DEFEAT
            atk_loss_pct, def_loss_pct = 0.30, 0.10
        else:
            result = BattleResult.DECISIVE_DEFEAT
            atk_loss_pct, def_loss_pct = 0.50, 0.05

        # One side can only inflict losses in proportion to the power it brings.
        # Use the same rate for the entire defending coalition so reinforcements
        # share the opposing force's casualty budget.
        atk_loss_pct = self._engagement_loss_rate(atk_loss_pct, atk_power, def_power)
        def_loss_pct = self._engagement_loss_rate(def_loss_pct, def_power, atk_power)
        atk_casualties = self._apply_casualties(attacker, atk_loss_pct)
        def_casualties = self._apply_casualties(defender, def_loss_pct)
        support_losses = {a.id: self._apply_casualties(a, def_loss_pct) for a in defender_support}

        # Military morale belongs to the fighting formations, separate from
        # faction public support and its domestic effects.
        if result in (BattleResult.VICTORY, BattleResult.DECISIVE_VICTORY):
            attacker.morale = min(100, attacker.morale + 5)
            for formation in [defender, *defender_support]:
                formation.morale = max(0, formation.morale - 8)
        elif result in (BattleResult.DEFEAT, BattleResult.DECISIVE_DEFEAT):
            attacker.morale = max(0, attacker.morale - 8)
            for formation in [defender, *defender_support]:
                formation.morale = min(100, formation.morale + 5)

        territory_captured = result in (BattleResult.DECISIVE_VICTORY, BattleResult.VICTORY)
        if territory and territory.owner_id == defender.faction_id and territory_captured:
            territory.fortification = max(0, territory.fortification - 10)

        battle_id = f"battle_{uuid.uuid4().hex[:8]}"

        return CombatResult(
            battle_id=battle_id,
            location=location,
            attacker_id=attacker.faction_id,
            defender_id=defender.faction_id,
            result=result,
            attacker_casualties=atk_casualties,
            defender_casualties=def_casualties,
            territory_captured=territory_captured,
            defender_support_casualties=support_losses,
            defender_support_factions={a.id: a.faction_id for a in defender_support},
        )

    def _calculate_power(
        self, army: Army, is_attack: bool, terrain: TerrainType | None = None
    ) -> float:
        power = 0.0
        for unit_type, count in army.units.items():
            if count <= 0:
                continue
            stats = UNIT_STATS[unit_type]
            stat_key = "atk" if is_attack else "def"
            base = stats[stat_key]

            # Apply special unit-terrain bonuses
            bonus = self._unit_terrain_bonus(unit_type, terrain, is_attack)
            effective_stat = base + bonus

            power += count * effective_stat * (army.morale / 100.0) * army.training
        return power

    def _unit_terrain_bonus(
        self, unit_type: UnitType, terrain: TerrainType | None, is_attack: bool
    ) -> float:
        """Get special terrain bonus for a unit type (e.g., cavalry on plains)."""
        if terrain is None:
            return 0.0
        bonuses = UNIT_TERRAIN_BONUSES.get(unit_type, {})
        if unit_type == UnitType.CAVALRY and terrain == TerrainType.PLAINS and is_attack:
            return bonuses.get("plains_attack", 0)
        if unit_type == UnitType.ARCHER and terrain == TerrainType.FOREST and not is_attack:
            return bonuses.get("forest_defense", 0)
        if unit_type == UnitType.NAVY and terrain == TerrainType.RIVER and is_attack:
            return bonuses.get("river_attack", 0)
        # City defense bonus for infantry when defending in any terrain with fortification
        if unit_type == UnitType.INFANTRY and not is_attack:
            return bonuses.get("city_defense", 0)
        return 0.0

    def _aggregate_terrain_mod(
        self, army: Army, location: str, map_engine: MapEngine, mod_type: str
    ) -> float:
        """Weighted-average terrain modifier across all unit types in the army."""
        total_count = army.total_troops
        if total_count == 0:
            return 1.0

        weighted_mod = 0.0
        for unit_type, count in army.units.items():
            if count <= 0:
                continue
            mod = map_engine.get_combat_modifier(location, unit_type, mod_type)
            weighted_mod += mod * count

        return weighted_mod / total_count

    @staticmethod
    def _engagement_loss_rate(nominal_rate: float, own_power: float, opposing_power: float) -> float:
        if opposing_power <= 0:
            return 0.0
        # A force with no effective power can still take its nominal losses.
        if own_power <= 0:
            return nominal_rate
        return min(nominal_rate, opposing_power / own_power)

    def _apply_casualties(self, army: Army, loss_pct: float) -> dict[UnitType, int]:
        """Apply percentage losses to an army, distributed across unit types."""
        casualties: dict[UnitType, int] = {}
        before = army.total_troops
        garrison_before = army.stationed_garrison
        for unit_type, count in list(army.units.items()):
            lost = int(count * loss_pct)
            if lost > 0:
                casualties[unit_type] = lost
                army.units[unit_type] = count - lost
        if army.garrison_troops is not None and before:
            army.garrison_troops = round(garrison_before * army.total_troops / before)
        return casualties

    # ── Supply ──

    def calculate_supply(
        self,
        army: Army,
        map_engine: MapEngine,
        season: Season | None = None,
    ) -> SupplyStatus:
        territory = map_engine.territories.get(army.location)
        if not territory:
            return SupplyStatus(
                army_id=army.id,
                supply_level=0,
                in_range=False,
                attrition_pct=MAX_ATTRITION,
                winter_penalty=1.0,
                troops_lost=0,
            )

        # Friendly territory: auto refill
        if territory.owner_id == army.faction_id:
            return SupplyStatus(
                army_id=army.id,
                supply_level=30,
                in_range=True,
                attrition_pct=0.0,
                winter_penalty=season.supply_multiplier if season else 1.0,
                troops_lost=0,
            )

        # Find nearest friendly territory distance (BFS up to 2 tiles)
        nearest = self._find_nearest_friendly(
            army.location, army.faction_id, map_engine, max_depth=SUPPLY_RANGE + 5
        )

        in_range = nearest <= SUPPLY_RANGE
        if nearest < 0:
            # No friendly territory reachable at all
            attrition_pct = MAX_ATTRITION
        elif in_range:
            attrition_pct = 0.0
        else:
            # 5% per tile beyond supply range
            extra_tiles = nearest - SUPPLY_RANGE
            attrition_pct = min(ATTRITION_PER_TILE * extra_tiles, MAX_ATTRITION)

        winter_penalty = season.supply_multiplier if season else 1.0

        if attrition_pct > 0 and winter_penalty > 1.0:
            attrition_pct *= winter_penalty

        troops_lost = 0
        if attrition_pct > 0:
            troops_lost = int(army.total_troops * attrition_pct)
            # Apply attrition proportionally
            for unit_type, count in list(army.units.items()):
                if count <= 0:
                    continue
                lost = int(count * attrition_pct)
                if lost > 0:
                    army.units[unit_type] = max(0, count - lost)

        return SupplyStatus(
            army_id=army.id,
            supply_level=army.supply,
            in_range=in_range,
            attrition_pct=attrition_pct,
            winter_penalty=winter_penalty,
            troops_lost=troops_lost,
        )

    def _find_nearest_friendly(
        self,
        origin: str,
        faction_id: str,
        map_engine: MapEngine,
        max_depth: int = 7,
    ) -> int:
        """BFS to find the shortest distance (in tiles) to a friendly territory."""
        if origin not in map_engine.territories:
            return -1

        visited = {origin}
        queue = deque([(origin, 0)])

        while queue:
            current, dist = queue.popleft()
            territory = map_engine.territories.get(current)
            if territory and territory.owner_id == faction_id and dist > 0:
                return dist

            if dist >= max_depth:
                continue

            for neighbor in map_engine.get_neighbors(current):
                if neighbor not in visited:
                    visited.add(neighbor)
                    queue.append((neighbor, dist + 1))

        return -1
