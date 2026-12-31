"""
World state container — all engine data models.

This module defines the canonical data structures shared across all engines.
No game logic here — just types and serialization.
"""

from __future__ import annotations

from dataclasses import InitVar, asdict, dataclass, field, is_dataclass
from enum import Enum
from typing import Any

# ─── Enums ────────────────────────────────────────────────────


class Season(Enum):
    SPRING = "spring"
    SUMMER = "summer"
    AUTUMN = "autumn"
    WINTER = "winter"

    @property
    def cn(self) -> str:
        return {"spring": "春", "summer": "夏", "autumn": "秋", "winter": "冬"}[self.value]

    @property
    def food_multiplier(self) -> float:
        return {"spring": 0.3, "summer": 1.0, "autumn": 1.2, "winter": 0.05}[self.value]

    @property
    def supply_multiplier(self) -> float:
        """Winter requires 1.5x food for troops."""
        return 1.5 if self == Season.WINTER else 1.0


class ClimateEvent(Enum):
    NORMAL = "normal"
    DROUGHT = "drought"
    FLOOD = "flood"
    PESTILENCE = "pestilence"
    BUMPER_HARVEST = "bumper_harvest"
    COLD_WAVE = "cold_wave"

    @property
    def food_modifier(self) -> float:
        return {
            "normal": 1.0,
            "drought": 0.4,
            "flood": 0.6,
            "pestilence": 0.3,
            "bumper_harvest": 1.5,
            "cold_wave": 0.7,
        }[self.value]


class TerrainType(Enum):
    PLAINS = "plains"
    HILLS = "hills"
    MOUNTAIN = "mountain"
    FOREST = "forest"
    WETLAND = "wetland"
    RIVER = "river"
    COAST = "coast"


class UnitType(Enum):
    INFANTRY = "infantry"
    CAVALRY = "cavalry"
    ARCHER = "archer"
    NAVY = "navy"


class BattleResult(Enum):
    DECISIVE_VICTORY = "decisive_victory"
    VICTORY = "victory"
    UNOPPOSED_OCCUPATION = "unopposed_occupation"
    DRAW = "draw"
    DEFEAT = "defeat"
    DECISIVE_DEFEAT = "decisive_defeat"


class HistoricalMode(Enum):
    HISTORICAL = "historical"
    DIVERGENT = "divergent"
    FREEFORM = "freeform"


# ─── Territory ───────────────────────────────────────────────


@dataclass
class StrategicPoint:
    """A chokepoint within a territory — pass, ford, or city."""

    id: str
    name: str
    point_type: str  # "pass", "ford", "city"
    fortification: int = 0  # 0-100
    garrison: int = 0
    owner_id: str = ""


@dataclass
class Territory:
    """A province / state in the game world."""

    id: str
    name: str
    owner_id: str = ""

    # ── Natural attributes (static) ──
    fertility: int = 5  # 1-10
    terrain_type: TerrainType = TerrainType.PLAINS
    climate_zone: str = "central"  # "north" | "central" | "south"
    has_river: bool = False
    has_coast: bool = False

    # ── Resource flags ──
    horse_resource: bool = False
    iron_resource: bool = False
    salt_resource: bool = False

    # ── Neighbors ──
    neighbors: list[str] = field(default_factory=list)
    # {neighbor_id: strategic_point_id} — must control the point to cross
    neighbor_crossings: dict[str, str] = field(default_factory=dict)

    # ── Dynamic attributes ──
    population: int = 50000
    development: int = 30  # 0-100
    garrison: int = 1000
    fortification: int = 20  # 0-100
    unrest: int = 0  # 0-100

    # ── Strategic points within this territory ──
    strategic_points: list[StrategicPoint] = field(default_factory=list)

    # None keeps the legacy population-based economy for older saves and scenarios.
    cultivated_hectares: int | None = None
    cultivable_hectares: int | None = None
    pending_reclamation_hectares: int = 0
    pending_fortification: int = 0
    siege_attacker_id: str = ""
    siege_quarters: int = 0
    siege_food: float = 0.0
    siege_breached: bool = False
    food_income_multiplier: float = 1.0
    tax_income_multiplier: float = 1.0

    @property
    def is_occupied(self) -> bool:
        return bool(self.owner_id)

    def __hash__(self) -> int:
        return hash(self.id)


# ─── Character ────────────────────────────────────────────────


@dataclass
class Character:
    """A historical figure — officer, advisor, ruler."""

    id: str
    name: str
    alias: str = ""  # 字

    # ── Five-dimensional stats (1-100) ──
    leadership: int = 50  # 统率
    might: int = 50  # 武力
    intelligence: int = 50  # 智力
    politics: int = 50  # 政治
    charisma: int = 50  # 魅力

    # ── Skills ──
    skills: list[str] = field(default_factory=list)

    # ── Relationships ──
    sworn_brothers: list[str] = field(default_factory=list)
    spouse: str = ""
    mentor: str = ""
    hometown: str = ""

    # ── Dynamic state ──
    faction_id: str = ""
    loyalty: int = 80  # 0-100
    location: str = ""
    alive: bool = True
    birth: int = 150
    death: int = 200  # historical death year

    # ── Status flags ──
    is_wounded: bool = False
    is_captured: bool = False
    is_governor: bool = False
    is_commanding: bool = False

    @property
    def age(self) -> int:
        """Placeholder — caller should pass current_year."""
        return 0  # computed at runtime

    def leadership_bonus(self) -> float:
        return 1.0 + self.leadership / 200.0

    def might_bonus(self) -> float:
        return 1.0 + self.might / 200.0

    def intelligence_bonus(self) -> float:
        return 1.0 + self.intelligence / 200.0

    def politics_bonus(self) -> float:
        return 1.0 + self.politics / 200.0

    def charisma_bonus(self) -> float:
        return 1.0 + self.charisma / 200.0


# ─── Faction ──────────────────────────────────────────────────


@dataclass
class FactionState:
    """Full state of a faction at a point in time."""

    id: str
    name: str
    ruler_id: str
    name_en: str = ""  # English display name for multi-language support

    # ── Public (visible to all) ──
    capital: str = ""
    territories: list[str] = field(default_factory=list)
    is_active: bool = True

    # ── Estimated (visible with intel) ──
    strength_estimated: int = 0
    economy_estimated: int = 50
    morale_estimated: int = 50

    # ── Private (only this faction sees) ──
    strength_actual: int = 5000
    economy_actual: int = 50
    morale_actual: int | None = None  # faction-wide public support (0-100), distinct from Army.morale
    loyalty: int = 50  # faction-wide obedience to ruler (0-100)
    treasury: int = 5000
    food: int = 3000
    population: int = 0  # total faction population (de-coupled from territory populations)
    # ── Declared population floor (2026-10-04) ──
    # The `population` a scenario declares in initial_state.json = the faction's
    # retinue (家丁/门客/clientela) that stays with the patron even without land.
    # It is a FLOOR, not the whole value: at settlement the faction's population is
    # `max(population_floor, sum of owned territories' populations)`. Kept separate
    # from `population` because `population` is recomputed every quarter and would
    # otherwise destroy the declaration on the first lost province.
    population_floor: int = 0
    # ── Off-territory income (2026-10-04) ──
    # Roman aristocrats drew real income from family estates (patrimonium) and
    # overseas trade, not only from provincial taxation. These two fields let a
    # scenario declare a per-quarter income that is INDEPENDENT of territories,
    # so a landless-but-legitimate faction (e.g. Octavian in 44 BC) still has an
    # economic base. Default 0 → existing scenarios are unaffected.
    off_territory_income: float = 0.0  # gold per quarter
    off_territory_food: float = 0.0  # food per quarter
    last_quarter_food_demand: int | None = None
    last_quarter_treasury_spent: int | None = None
    tax_rate: float = 0.3  # 0.1 - 0.5
    tech_levels: dict[str, int] = field(default_factory=dict)
    policies: dict[str, dict] = field(default_factory=dict)

    # ── Diplomacy ──
    allies: list[str] = field(default_factory=list)
    enemies: list[str] = field(default_factory=list)
    relations: dict[str, int] = field(default_factory=dict)  # faction_id → -100 to 100

    # ── Espionage ──
    spy_network: dict[str, int] = field(default_factory=dict)  # faction_id → intel_level
    intel_level: int = 50  # 0-100, this faction's counter-intel

    # ── Active plans (hidden from other factions) ──
    active_plans: list[str] = field(default_factory=list)

    # ── NPC personality (only for NPC factions) ──
    aggression: float = 0.5
    cunning: float = 0.5
    caution: float = 0.5
    diplomacy: float = 0.5
    development_focus: float = 0.5
    mercy: float = 0.5

    # ── Backward-compat init vars (map old field names to new) ──
    strength: InitVar[int | None] = None
    economy: InitVar[int | None] = None
    morale: InitVar[int | None] = None
    legitimacy: InitVar[int | None] = None  # legacy input only

    # Calibrated income and peace-time morale for explicitly configured openings.
    morale_baseline: int | None = None
    baseline_tax_rate: float | None = None

    def __post_init__(self, strength, economy, morale, legitimacy):
        if strength is not None:
            self.strength_actual = strength
        if economy is not None:
            self.economy_actual = economy
        if self.morale_actual is None:
            self.morale_actual = morale if morale is not None else (legitimacy if legitimacy is not None else 50)


# ─── Backward-compat properties on FactionState ────────────────


def _make_bc_prop(target_attr: str):
    return property(
        lambda self, attr=target_attr: getattr(self, attr),
        lambda self, v, attr=target_attr: setattr(self, attr, v),
    )


FactionState.strength = _make_bc_prop("strength_actual")  # type: ignore[attr-defined]
FactionState.economy = _make_bc_prop("economy_actual")  # type: ignore[attr-defined]
FactionState.morale = _make_bc_prop("morale_actual")  # type: ignore[attr-defined]
# Legacy engine callers may still read or write the old name. It is not persisted
# as an independent state variable.
FactionState.legitimacy = _make_bc_prop("morale_actual")  # type: ignore[attr-defined]

FactionState.personality_applied = property(  # type: ignore[attr-defined]
    lambda self: {
        "aggression": self.aggression,
        "cunning": self.cunning,
        "caution": self.caution,
        "diplomacy": self.diplomacy,
        "development_focus": self.development_focus,
        "mercy": self.mercy,
    }
)


# ─── Military ─────────────────────────────────────────────────


@dataclass
class Army:
    """A military force at a specific location."""

    id: str
    faction_id: str
    location: str  # territory_id
    commander_id: str = ""

    units: dict[UnitType, int] = field(default_factory=dict)
    morale: int = 80  # 0-100
    training: float = 1.0  # 0.5 (raw) → 1.0 (trained)
    supply: int = 30  # turns of supply remaining
    siege_target: str = ""
    garrison_troops: int | None = None  # None preserves legacy stationary-army interpretation.

    @property
    def stationed_garrison(self) -> int:
        return self.total_troops if self.garrison_troops is None else max(0, min(self.total_troops, self.garrison_troops))

    @property
    def total_troops(self) -> int:
        return sum(self.units.values())


@dataclass
class CombatResult:
    """Output of a battle resolution."""

    battle_id: str
    location: str
    attacker_id: str
    defender_id: str
    result: BattleResult

    attacker_casualties: dict[UnitType, int] = field(default_factory=dict)
    defender_casualties: dict[UnitType, int] = field(default_factory=dict)

    attacker_commander_casualty: bool = False
    defender_commander_casualty: bool = False
    attacker_commander_captured: bool = False
    defender_commander_captured: bool = False

    territory_captured: bool = False
    defender_support_casualties: dict[str, dict[UnitType, int]] = field(default_factory=dict)
    defender_support_factions: dict[str, str] = field(default_factory=dict)


# ─── Events ────────────────────────────────────────────────────


@dataclass
class HistoricalEvent:
    """A scripted historical event with trigger conditions."""

    id: str
    title: str
    year_range: tuple[int, int]
    category: str = "general"  # major_battle, character_death, diplomatic, etc.
    description: str = ""
    gravity: float = 0.7
    preconditions: dict = field(default_factory=dict)
    outcomes: list[dict] = field(default_factory=list)
    butterfly_effects: dict = field(default_factory=dict)

    completed: bool = False
    averted: bool = False
    actual_outcome: str = ""


@dataclass
class EventProposal:
    """Proposal from History Engine to other engines."""

    event_id: str
    title: str
    effects: dict = field(default_factory=dict)  # engine-specific effects
    narrative_hint: str = ""


# ─── Commands ──────────────────────────────────────────────────


@dataclass
class Command:
    """A validated game command from a faction."""

    type: str  # "recruit", "move", "attack", "develop", "tax", "defend", etc.
    params: dict = field(default_factory=dict)
    faction_id: str = ""
    notes: str = ""  # LLM-provided context: reasoning, campaign name, risk notes, etc.
    reasoning: str = ""  # backward-compat alias
    source_text: str = ""  # Optional provenance advertised by the shared action schema.


# ─── Turn Result ───────────────────────────────────────────────


@dataclass
class TurnResult:
    """Complete output of a turn — consumed by Narrative Engine."""

    year: int = 190
    season: Season = Season.SPRING
    turn_number: int = 1

    climate_events: dict[str, ClimateEvent] = field(default_factory=dict)
    resource_changes: dict = field(default_factory=dict)
    battles: list[CombatResult] = field(default_factory=list)
    diplomatic_events: list[dict] = field(default_factory=list)
    campaign_losses: list[dict] = field(default_factory=list)
    command_outcomes: list[dict] = field(default_factory=list)
    policy_events: list[dict] = field(default_factory=list)
    character_events: list[dict] = field(default_factory=list)
    history_events: list[dict] = field(default_factory=list)

    faction_snapshots: dict[str, FactionState] = field(default_factory=dict)

    # Context passthrough: original player decision + parsed commands
    # for narrative engine to generate richer, more accurate stories
    player_decision: str = ""
    # ⚠️ 名字是 parsed_commands 而不是 player_commands（2026-10-04 改名）：
    # 房间路径（quarterly_resolver._execute_baseline）把**所有势力**的命令合并成
    # combined_commands 再传进 execute_turn(player_commands=...)，所以落库的
    # `quarter_turn.baseline_result.parsed_commands` 装的是**全体**该回合的解析后
    # 命令 —— 它恰恰是排查"玩家指令到底被理解成什么"的唯一权威账本。
    # 旧名字 player_commands 让人以为只有玩家的命令，误导排查（曾据此得出
    # "玩家没有进攻指令"的错误结论）。旧行里的 player_commands 键仍然保留。
    parsed_commands: list = field(default_factory=list)


# ─── World State ───────────────────────────────────────────────


@dataclass
class WorldState:
    """Complete game world snapshot."""

    year: int = 207
    season: Season = Season.WINTER
    turn_number: int = 1

    scenario: str = "207"
    player_faction_id: str = ""

    territories: dict[str, Territory] = field(default_factory=dict)
    characters: dict[str, Character] = field(default_factory=dict)
    factions: dict[str, FactionState] = field(default_factory=dict)
    armies: dict[str, Army] = field(default_factory=dict)

    historical_mode: HistoricalMode = HistoricalMode.HISTORICAL
    player_deviation: float = 0.0

    # ── Per-quarter settlement scope (2026-10-04) ──
    # Faction IDs that get a per-quarter state settlement: economy, population,
    # state_changes and turn_delta. Populated from scenario.toml
    # (`available` ∪ `major_npc`). Factions OUTSIDE this list (minor_npc /
    # npc_only — e.g. rome's sextus_pompey, three-kingdoms' liubiao & liuzhang)
    # are world scenery: they hold static garrisons and must NOT be settled,
    # because the LLM does not decide for them and any drift we compute for them
    # is pure noise (it leaked to the shared page as bare internal IDs and
    # phantom 0→50000 population jumps).
    # Empty list = settle everything (backward-compatible default).
    settled_faction_ids: list[str] = field(default_factory=list)

    event_history: list[dict] = field(default_factory=list)
    completed_events: list[str] = field(default_factory=list)
    averted_events: list[str] = field(default_factory=list)
    resource_units: dict[str, str] = field(default_factory=dict)
    pending_regional_submissions: dict[str, dict] = field(default_factory=dict)


WORLD_STATE_SNAPSHOT_SCHEMA_VERSION = 1


def _snapshot_json_safe(value: Any) -> Any:
    """Convert engine dataclasses and enums into JSON-compatible values."""
    if isinstance(value, Enum):
        return value.value
    if is_dataclass(value):
        return {key: _snapshot_json_safe(item) for key, item in asdict(value).items()}
    if isinstance(value, dict):
        return {_snapshot_json_safe(key): _snapshot_json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_snapshot_json_safe(item) for item in value]
    return value


def territory_ids_by_owner(world_state: WorldState) -> dict[str, list[str]]:
    """Return territory IDs grouped by the authoritative ``owner_id`` field."""
    result: dict[str, list[str]] = {}
    for territory_id, territory in world_state.territories.items():
        owner_id = getattr(territory, "owner_id", "") or ""
        if owner_id:
            result.setdefault(owner_id, []).append(territory_id)
    return result


def sync_faction_territories(world_state: WorldState) -> None:
    """Refresh faction territory caches from ``Territory.owner_id``."""
    owner_map = territory_ids_by_owner(world_state)
    for faction_id, faction in world_state.factions.items():
        faction.territories = list(owner_map.get(faction_id, []))


@dataclass(frozen=True)
class WorldStateSnapshot:
    """Versioned, JSON-friendly persistence DTO for the canonical WorldState."""

    schema_version: int
    data: dict[str, Any]

    @classmethod
    def from_world_state(cls, world_state: WorldState) -> WorldStateSnapshot:
        data = _snapshot_json_safe(asdict(world_state))
        owner_map = territory_ids_by_owner(world_state)
        for faction_id, faction_data in data.get("factions", {}).items():
            faction_data["territories"] = list(owner_map.get(faction_id, []))
        return cls(WORLD_STATE_SNAPSHOT_SCHEMA_VERSION, data)

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> WorldStateSnapshot:
        if not isinstance(payload, dict):
            raise ValueError("world_state snapshot must be an object")
        version = payload.get("schema_version", 0)
        if not isinstance(version, int) or version < 0:
            raise ValueError("world_state snapshot has invalid schema_version")
        if version > WORLD_STATE_SNAPSHOT_SCHEMA_VERSION:
            raise ValueError(f"unsupported world_state snapshot schema_version: {version}")
        data = {key: value for key, value in payload.items() if key != "schema_version"}
        if "resource_units" not in data and data.get("scenario") == "three-kingdoms" and any(
            territory.get("cultivated_hectares") is not None
            for territory in (data.get("territories") or {}).values()
            if isinstance(territory, dict)
        ):
            data["resource_units"] = {"food": "tonne", "treasury": "gram_gold_equivalent"}
        return cls(WORLD_STATE_SNAPSHOT_SCHEMA_VERSION, data)

    def to_dict(self) -> dict[str, Any]:
        return {"schema_version": self.schema_version, **self.data}


def is_settled(world_state, faction_id: str) -> bool:
    """是否对该势力做每回合状态结算。

    未声明 `settled_faction_ids`（空）→ 全部结算（向后兼容；
    `histrategy-engine` 的单测里手搓的 WorldState 就属于这种情况）。
    """
    ids = getattr(world_state, "settled_faction_ids", None)
    if not ids:
        return True
    return faction_id in ids


def settled_population(faction, world_state, owned: list[str] | None = None) -> int:
    """势力人口的**唯一**来源：`max(声明的家丁下限, 所控城池人口之和)`。

    2026-10-04 之前，同一个势力的"人口"由两条路径分别计算，各自带一个硬编码
    下限（`50000` 与 `max(100, len(owned)*50000)`），于是游戏页显示 50000、
    分享页显示 100。现在两条路径都调用这里。

    为什么是 max 而不是覆盖：罗马时期人口不绑土地（门客随主家走），所以无地
    不等于无人 —— 但依据必须是**剧本声明的事实**，不是引擎里的魔法数字。
    为什么会掉人口：城丢了，编户人口就没了，只剩家丁下限（用户 2026-10-04
    确认："中途丢城的时候，一般不会丢掉多数的人口吗？" —— 会，所以必须重算）。
    """
    floor = int(getattr(faction, "population_floor", 0) or 0)
    total = 0
    territories = getattr(world_state, "territories", None)
    if territories:
        for tid in list(owned if owned is not None else (getattr(faction, "territories", []) or [])):
            t = territories.get(tid)
            if t is not None:
                total += max(0, int(getattr(t, "population", 0) or 0))
    return max(floor, total)


# ─── Backward-compat properties on WorldState ──────────────────


TurnResult.player_commands = property(  # type: ignore[attr-defined]
    # 向后兼容别名（2026-10-04 改名 parsed_commands）。dataclasses.asdict() 不看
    # property，所以持久化出去只有 parsed_commands 一个键 —— DB 里不会再出现
    # 两份数据。读旧代码路径照常工作。
    lambda self: self.parsed_commands,
    lambda self, v: setattr(self, "parsed_commands", v),
)

WorldState.turn = property(  # type: ignore[attr-defined]
    lambda self: self.turn_number,
    lambda self, v: setattr(self, "turn_number", v),
)

WorldState.event_log = property(  # type: ignore[attr-defined]
    lambda self: self.event_history,
    lambda self, v: setattr(self, "event_history", v),
)

WorldState.season_index = property(  # type: ignore[attr-defined]
    lambda self: {"spring": 0, "summer": 1, "autumn": 2, "winter": 3}.get(
        str(self.season.value), 0
    ),
    lambda self, v: setattr(
        self,
        "season",
        {0: Season.SPRING, 1: Season.SUMMER, 2: Season.AUTUMN, 3: Season.WINTER}[v % 4],
    ),
)


# ─── Backward-compat from_dict / to_dict on WorldState ─────────


def _worldstate_from_dict(self, data: dict) -> None:
    """Restore WorldState from dict (backward-compat with old JSON format)."""
    self.turn = data.get("turn", data.get("turn_number", 1))
    self.year = data.get("year", 207)
    si = data.get("season_index", 0)
    self.season_index = si
    self.player_faction_id = data.get("player_faction_id", "")
    self.scenario = data.get("scenario", "three-kingdoms")
    self.resource_units = data.get("resource_units", {})
    self.player_deviation = data.get("player_deviation", 0.0)
    self.pending_regional_submissions = data.get("pending_regional_submissions", {})
    self.completed_events = data.get("completed_events", [])
    self.event_history = data.get("event_log", data.get("event_history", []))

    # Restore factions
    factions_data = data.get("factions", {})
    for fid, fd in factions_data.items():
        fs = FactionState(
            id=fid,
            name=fd.get("name", fid),
            ruler_id=fd.get("ruler_id", ""),
            capital=fd.get("capital", ""),
            territories=fd.get("territories", []),
            strength=fd.get("strength", fd.get("strength_actual", 0)),
            economy=fd.get("economy", fd.get("economy_actual", 0)),
            morale_actual=fd.get("morale_actual", fd.get("morale", fd.get("legitimacy", 50))),
            food=fd.get("food", 0),
            treasury=fd.get("treasury", 0),
            population=fd.get("population", 0),
            is_active=fd.get("is_active", True),
            tax_rate=fd.get("tax_rate", 0.3),
            policies=fd.get("policies", {}),
            morale_baseline=fd.get("morale_baseline"),
            baseline_tax_rate=fd.get("baseline_tax_rate"),
            last_quarter_food_demand=fd.get("last_quarter_food_demand"),
            last_quarter_treasury_spent=fd.get("last_quarter_treasury_spent"),
            loyalty=fd.get("loyalty", 50),
            aggression=fd.get("aggression", fd.get("personality", {}).get("aggression", 0.5)),
            cunning=fd.get("cunning", fd.get("personality", {}).get("cunning", 0.5)),
            caution=fd.get("caution", fd.get("personality", {}).get("caution", 0.5)),
            diplomacy=fd.get("diplomacy", fd.get("personality", {}).get("diplomacy", 0.5)),
            development_focus=fd.get(
                "development", fd.get("personality", {}).get("development", 0.5)
            ),
            mercy=fd.get("mercy", fd.get("personality", {}).get("mercy", 0.5)),
        )
        self.factions[fid] = fs

    # Restore territories (added for to_dict/from_dict round-trip)
    territories_data = data.get("territories", {})
    for tid, td in territories_data.items():
        t = Territory(
            id=tid,
            name=td.get("name", tid),
            owner_id=td.get("owner_id", ""),
            fertility=td.get("fertility", 5),
            terrain_type=TerrainType(td.get("terrain_type", "plains")),
            climate_zone=td.get("climate_zone", "central"),
            has_river=td.get("has_river", False),
            has_coast=td.get("has_coast", False),
            population=td.get("population", 50000),
            development=td.get("development", 30),
            cultivated_hectares=td.get("cultivated_hectares"),
            cultivable_hectares=td.get("cultivable_hectares"),
            pending_reclamation_hectares=td.get("pending_reclamation_hectares", 0),
            pending_fortification=td.get("pending_fortification", 0),
            siege_attacker_id=td.get("siege_attacker_id", ""),
            siege_quarters=td.get("siege_quarters", 0),
            siege_food=td.get("siege_food", 0),
            siege_breached=td.get("siege_breached", False),
            food_income_multiplier=td.get("food_income_multiplier", 1.0),
            tax_income_multiplier=td.get("tax_income_multiplier", 1.0),
            garrison=td.get("garrison", 1000),
            fortification=td.get("fortification", 20),
            unrest=td.get("unrest", 0),
            neighbors=td.get("neighbors", []),
            neighbor_crossings=td.get("neighbor_crossings", {}),
            strategic_points=[StrategicPoint(**point) for point in td.get("strategic_points", [])],
        )
        self.territories[tid] = t

    # Restore armies (added for round-trip safety)
    _armies_from_dict(self, data)


WorldState.from_dict = _worldstate_from_dict  # type: ignore[attr-defined]


def _worldstate_to_dict(self) -> dict:
    """Serialize WorldState to dict (mirrors from_dict for round-trip safety)."""
    season_map = {0: "spring", 1: "summer", 2: "autumn", 3: "winter"}
    factions_dict = {}
    for fid, fs in self.factions.items():
        factions_dict[fid] = {
            "name": fs.name,
            "name_en": getattr(fs, "name_en", ""),
            "ruler_id": fs.ruler_id,
            "capital": fs.capital,
            "territories": list(fs.territories),
            "last_quarter_food_demand": fs.last_quarter_food_demand,
            "last_quarter_treasury_spent": fs.last_quarter_treasury_spent,
            "strength": fs.strength_actual,
            "strength_actual": fs.strength_actual,
            "economy": fs.economy_actual,
            "economy_actual": fs.economy_actual,
            "morale": fs.morale_actual,
            "morale_actual": fs.morale_actual,
            "food": fs.food,
            "treasury": fs.treasury,
            "population": getattr(fs, "population", 0),
            "is_active": fs.is_active,
            "tax_rate": fs.tax_rate,
            "morale_baseline": fs.morale_baseline,
            "baseline_tax_rate": fs.baseline_tax_rate,
            "personality": {
                "aggression": fs.aggression,
                "cunning": fs.cunning,
                "caution": fs.caution,
                "diplomacy": fs.diplomacy,
                "development": fs.development_focus,
                "mercy": fs.mercy,
            },
            "allies": list(fs.allies),
            "enemies": list(fs.enemies),
            "relations": dict(fs.relations),
            "policies": getattr(fs, "policies", {}),
        }
    territories_dict = {}
    for tid, t in self.territories.items():
        territories_dict[tid] = {
            "id": t.id,
            "name": t.name,
            "owner_id": t.owner_id,
            "fertility": t.fertility,
            "terrain_type": t.terrain_type.value if hasattr(t.terrain_type, "value") else str(t.terrain_type),
            "climate_zone": t.climate_zone,
            "has_river": t.has_river,
            "has_coast": t.has_coast,
            "population": t.population,
            "development": t.development,
            "cultivated_hectares": t.cultivated_hectares,
            "cultivable_hectares": t.cultivable_hectares,
            "pending_reclamation_hectares": t.pending_reclamation_hectares,
            "pending_fortification": t.pending_fortification,
            "siege_attacker_id": t.siege_attacker_id,
            "siege_quarters": t.siege_quarters,
            "siege_food": t.siege_food,
            "siege_breached": t.siege_breached,
            "food_income_multiplier": t.food_income_multiplier,
            "tax_income_multiplier": t.tax_income_multiplier,
            "garrison": t.garrison,
            "fortification": t.fortification,
            "unrest": t.unrest,
            "neighbors": list(t.neighbors),
            "neighbor_crossings": dict(t.neighbor_crossings),
            "strategic_points": [
                {"id": point.id, "name": point.name, "point_type": point.point_type,
                 "fortification": point.fortification, "garrison": point.garrison, "owner_id": point.owner_id}
                for point in t.strategic_points
            ],
        }
    return {
        "turn": self.turn_number,
        "turn_number": self.turn_number,
        "year": self.year,
        "season": season_map.get(self.season_index, "spring"),
        "season_index": self.season_index,
        "player_faction_id": self.player_faction_id,
        "scenario": self.scenario,
        "resource_units": self.resource_units,
        "player_deviation": self.player_deviation,
        "completed_events": list(self.completed_events),
        "pending_regional_submissions": self.pending_regional_submissions,
        "event_log": list(self.event_history),
        "event_history": list(self.event_history),
        "factions": factions_dict,
        "territories": territories_dict,
        "armies": _armies_to_dict(self),
    }


# ─── Army serialization helpers ───────────────────────────────


def _armies_to_dict(ws) -> dict:
    """Serialize armies dict for DB persistence."""
    result = {}
    for aid, a in ws.armies.items():
        result[aid] = {
            "id": a.id,
            "faction_id": a.faction_id,
            "location": a.location,
            "commander_id": a.commander_id,
            "units": {k.value: v for k, v in a.units.items()},
            "morale": a.morale,
            "training": a.training,
            "supply": a.supply,
            "siege_target": a.siege_target,
            "garrison_troops": a.garrison_troops,
        }
    return result


def _armies_from_dict(ws, data: dict) -> None:
    """Restore armies from serialized dict."""
    armies_data = data.get("armies", {})
    if not armies_data:
        return
    ws.armies.clear()
    for aid, ad in armies_data.items():
        units = {}
        for k, v in ad.get("units", {}).items():
            try:
                ut = UnitType(k)
            except (ValueError, KeyError):
                # Try matching by value string
                ut = None
                for member in UnitType:
                    if member.value == k:
                        ut = member
                        break
                if ut is None:
                    continue
            units[ut] = v
        ws.armies[aid] = Army(
            id=ad["id"],
            faction_id=ad["faction_id"],
            location=ad["location"],
            commander_id=ad.get("commander_id", ""),
            units=units,
            morale=ad.get("morale", 80),
            training=ad.get("training", 1.0),
            supply=ad.get("supply", 30),
            siege_target=ad.get("siege_target", ""),
            garrison_troops=ad.get("garrison_troops"),
        )


WorldState.to_dict = _worldstate_to_dict  # type: ignore[attr-defined]


def _worldstate_get_player_faction(self) -> FactionState | None:
    """Backward-compat: return the player's faction."""
    return self.factions.get(self.player_faction_id)


WorldState.get_player_faction = _worldstate_get_player_faction  # type: ignore[attr-defined]


def _worldstate_current_season_cn(self) -> str:
    """Backward-compat: return season name in Chinese."""
    _map = {"spring": "春", "summer": "夏", "autumn": "秋", "winter": "冬"}
    return _map.get(str(self.season.value), "春")


WorldState.current_season_cn = property(_worldstate_current_season_cn)  # type: ignore[attr-defined]


def _factionstate_faction_id(self) -> str:
    """Backward-compat alias for FactionState.id."""
    return self.id


FactionState.faction_id = property(_factionstate_faction_id)  # type: ignore[attr-defined]
