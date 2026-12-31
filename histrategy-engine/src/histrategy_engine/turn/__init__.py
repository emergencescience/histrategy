"""
Turn Controller — orchestrates the 10-step turn sequence.

Coordinates all engines to process one complete game turn.
"""

from __future__ import annotations

import random
from typing import TYPE_CHECKING

from ..actions import DOMESTIC_ACTIONS, MOVE_ACTIONS, diplomacy_action, validate_v2_action_type
from ..settlement_factors import (
    economy_support_effect,
    public_support_index,
    tax_realization_factor,
)
from ..world import (
    Army,
    BattleResult,
    CombatResult,
    Command,
    Season,
    TurnResult,
    UnitType,
    WorldState,
)

if TYPE_CHECKING:
    from ..ai import DecisionEngine
    from ..character import CharacterEngine
    from ..domestic import DomesticEngine
    from ..map import MapEngine
    from ..military import MilitaryEngine


# ─── Freezing "scenery" factions (2026-10-04) ────────────────────────────────
# Faction IDs outside `WorldState.settled_faction_ids` (minor_npc / npc_only)
# get NO per-quarter state settlement. See WorldState.settled_faction_ids.
# These helpers snapshot/restore the mutable economic state of such factions
# around the economic steps of execute_turn.
_FREEZE_FACTION_FIELDS = (
    "population",
    "treasury",
    "food",
    "morale_actual",
    "strength_actual",
)
_FREEZE_TERRITORY_FIELDS = ("population", "development", "unrest", "fortification")


def _snapshot_unsettled(world_state) -> dict:
    """快照所有**不参与结算**的势力及其领地的可变经济字段。

    返回 {} 表示没有需要冻结的势力（未声明 settled_faction_ids → 全部结算）。
    """
    from histrategy_engine.world import is_settled

    ids = getattr(world_state, "settled_faction_ids", None)
    if not ids:
        return {}

    snap: dict = {}
    for fid, faction in world_state.factions.items():
        if is_settled(world_state, fid):
            continue
        terr_snap: dict = {}
        for t in world_state.territories.values():
            if getattr(t, "owner_id", "") == fid:
                terr_snap[t.id] = {f: getattr(t, f, None) for f in _FREEZE_TERRITORY_FIELDS}
        snap[fid] = {
            "faction": {f: getattr(faction, f, None) for f in _FREEZE_FACTION_FIELDS},
            "territories": terr_snap,
        }
    return snap


def _restore_unsettled(world_state, snap: dict) -> None:
    """把冻结势力的经济字段写回快照值。

    刻意**不动** `owner_id` / `faction.territories`：布景势力可以被攻灭、可以
    丢城（那是战斗的正当结果），只是不参与经济结算。
    """
    if not snap:
        return
    for fid, s in snap.items():
        faction = world_state.factions.get(fid)
        if faction is not None:
            for k, v in s["faction"].items():
                setattr(faction, k, v)
        for tid, fields in s["territories"].items():
            t = world_state.territories.get(tid)
            # 只在领土仍属于该势力时恢复（易手的城交给战斗逻辑与新主）
            if t is not None and getattr(t, "owner_id", "") == fid:
                for k, v in fields.items():
                    setattr(t, k, v)


class TurnController:
    """Orchestrates full turn execution across all engines."""

    def __init__(
        self,
        map_engine: MapEngine,
        char_engine: CharacterEngine,
        domestic_engine: DomesticEngine,
        military_engine: MilitaryEngine,
        decision_engine: DecisionEngine,
        *, rng=None, strict_actions: bool = True, trace_reconciliation: bool = True, regional_diplomacy=None,
    ):
        self._rng = rng if rng is not None else random
        self.strict_actions = strict_actions
        self.trace_reconciliation = trace_reconciliation
        self.regional_diplomacy = regional_diplomacy or {}
        self._territory_recruitment_budgets = {}
        self._mobilization_budgets = {}
        self._march_days: dict[str, float] = {}
        self.map_engine = map_engine
        self.char_engine = char_engine
        self.domestic_engine = domestic_engine
        self.military_engine = military_engine
        self.decision_engine = decision_engine

    def execute_turn(
        self,
        world_state: WorldState,
        player_commands: list[Command] | None = None,
        year: int = 207,
        turn_number: int = 1,
        player_decision: str = "",
    ) -> TurnResult:
        """
        Execute a full turn sequence.

        1. Climate roll
        2. Resource production
        3. Collect commands (player + NPC)
        4. Command validation
        5. Move resolution
        6. Battle resolution
        7. Domestic execution (recruit/develop)
        8. Character updates (death + loyalty)
        9. State persistence (skip)
        10. Return TurnResult
        """
        self._territory_recruitment_budgets = {}
        self._mobilization_budgets = {}
        self._march_days = {}
        season = world_state.season
        self.map_engine.load_territories(world_state.territories)
        self.char_engine.load_characters(world_state.characters)

        # ── Normalize commands: dict → Command objects ──
        if player_commands:
            player_commands = [Command(**c) if isinstance(c, dict) else c for c in player_commands]

        from ..policies import POLICY_ACTIONS, active_policy_ids, policy_modifiers, prepare_policies
        from ..world import is_settled

        policy_events = prepare_policies(world_state, player_commands or [], turn_number)
        faction_policy_modifiers = {
            fid: policy_modifiers(faction) for fid, faction in world_state.factions.items()
            if faction.is_active and is_settled(world_state, fid)
        }

        # ── Freeze non-settled factions (2026-10-04) ──
        # Factions outside `settled_faction_ids` (minor_npc / npc_only) must not
        # be economically settled: no tax, no food, no growth, no morale drift.
        # They are scenery holding a static garrison. Snapshot here, restore after
        # Step 2, so the economy cannot touch them — while COMBAT still can (a
        # scenery faction must be conquerable, so we restore only around the
        # economic steps, never at the end of the turn).
        self._end_inactive_sieges(world_state)
        _frozen = _snapshot_unsettled(world_state)

        # ── Step 1: Climate roll ──
        climate_events = self.domestic_engine.climate.roll_all(
            world_state.territories, season, year, turn_number
        )

        # Land improvements stay with the territory if control changes.
        for territory in world_state.territories.values():
            if territory.pending_reclamation_hectares and territory.cultivated_hectares is not None:
                territory.cultivated_hectares += territory.pending_reclamation_hectares
                territory.pending_reclamation_hectares = 0

        # ── Step 2: Resource production ──
        # Calculate troop counts per territory
        territory_troops = dict.fromkeys(world_state.territories, 0)
        foreign_upkeep: dict[str, int] = {}
        for army in world_state.armies.values():
            territory = world_state.territories.get(army.location)
            if territory is None:
                continue
            if territory.owner_id == army.faction_id:
                territory_troops[army.location] += army.total_troops
            elif army.faction_id in world_state.factions and world_state.factions[army.faction_id].territories:
                demand = self.domestic_engine.calculate_food_consumption(territory, army.total_troops, season.supply_multiplier)
                civilians = self.domestic_engine.calculate_food_consumption(territory, 0, season.supply_multiplier)
                foreign_upkeep[army.faction_id] = foreign_upkeep.get(army.faction_id, 0) + demand - civilians

        # Build tax_rates and tech_levels from factions
        tax_rates = {fid: f.tax_rate for fid, f in world_state.factions.items() if f.is_active}
        tech_levels = {fid: f.tech_levels for fid, f in world_state.factions.items() if f.is_active}
        faction_tax_factors = {
            fid: tax_realization_factor(public_support_index(f), getattr(f, "economy_actual", 50))
            for fid, f in world_state.factions.items()
            if f.is_active and is_settled(world_state, fid)
        }

        opening_population = {tid: t.population for tid, t in world_state.territories.items()}
        territory_results = self.domestic_engine.process_season(
            world_state.territories,
            season,
            year,
            turn_number,
            char_engine=self.char_engine,
            tax_rates=tax_rates,
            tech_levels=tech_levels,
            territory_troops=territory_troops,
            faction_tax_factors=faction_tax_factors,
            faction_policy_modifiers=faction_policy_modifiers,
            faction_food={fid: f.food + (getattr(f, "off_territory_food", 0) or 0)
                          for fid, f in world_state.factions.items()},
            faction_morale={fid: f.morale_actual for fid, f in world_state.factions.items()},
        )

        # Apply season results: update faction treasuries and food
        resource_changes: dict[str, dict] = {}
        local_morale = {}
        opening_food = {fid: f.food for fid, f in world_state.factions.items()}
        for tr in territory_results:
            territory = world_state.territories.get(tr.territory_id)
            if not territory or not territory.owner_id:
                continue
            fid = territory.owner_id
            faction = world_state.factions.get(fid)
            if not faction:
                continue
            if tr.policy_food_delta or tr.policy_tax_delta:
                policy_events.append({
                    "faction_id": fid, "territory_id": tr.territory_id, "status": "production",
                    "food_delta": tr.policy_food_delta, "treasury_delta": tr.policy_tax_delta,
                })
            if territory.siege_attacker_id:
                # The allocated granary is outside the national treasury and food pool.
                territory.siege_food = max(0, territory.siege_food + tr.food_delta)
                continue
            faction.food += tr.food_delta
            faction.treasury += tr.tax_revenue
            weighted, weight = local_morale.get(fid, (0, 0))
            population = max(1, opening_population[tr.territory_id])
            local_morale[fid] = (weighted + tr.morale_change * population, weight + population)

            if fid not in resource_changes:
                resource_changes[fid] = {"food_delta": 0, "tax_revenue": 0}
            resource_changes[fid]["food_delta"] += tr.food_delta
            resource_changes[fid]["tax_revenue"] += tr.tax_revenue
            resource_changes[fid]["food_demand"] = resource_changes[fid].get("food_demand", 0) + tr.food_consumed
            resource_changes[fid]["food_produced"] = resource_changes[fid].get("food_produced", 0) + tr.food_produced

        for fid, (weighted, weight) in local_morale.items():
            if not is_settled(world_state, fid):
                continue
            faction = world_state.factions[fid]
            delta = round(weighted / weight)
            before = faction.morale_actual
            if faction.morale_baseline is not None:
                # Routine peace-time conditions set a target rather than accumulating
                # the same tax, harvest and governance bonuses indefinitely.
                normal_tax = faction.baseline_tax_rate if faction.baseline_tax_rate is not None else faction.tax_rate
                ordinary = self.domestic_engine.calculate_tax_morale_impact(faction.tax_rate) + 1
                target = (faction.morale_baseline + 50 * (normal_tax - faction.tax_rate) - ordinary * 2 + delta * 2
                          + 4 * economy_support_effect(faction.economy_actual))
                delta = round((max(0, min(100, target)) - before) / 4)
            faction.morale_actual = max(0, min(100, before + delta))
            resource_changes[fid]["domestic_morale"] = faction.morale_actual - before

        # Apply faction-state morale drift once per faction, not once per territory.
        for fid, faction in world_state.factions.items():
            if not faction.is_active or not is_settled(world_state, fid):
                continue
            effect = (0 if faction.morale_baseline is not None else
                      economy_support_effect(getattr(faction, "economy_actual", 50)))
            faction.morale_actual = max(0, min(100, faction.morale_actual + effect))
            if fid not in resource_changes:
                resource_changes[fid] = {"food_delta": 0, "tax_revenue": 0}
            resource_changes[fid]["faction_state_morale"] = effect

        # Recurring policy morale is applied once per faction, including landless factions.
        for fid, modifiers in faction_policy_modifiers.items():
            faction = world_state.factions[fid]
            before = faction.morale_actual
            faction.morale_actual = max(0, min(100, before + modifiers["morale_per_turn"]))
            if active_policy_ids(faction):
                policy_events.append({
                    "faction_id": fid, "status": "applied", "policy_ids": active_policy_ids(faction),
                    "modifiers": modifiers, "morale_delta": faction.morale_actual - before,
                })

        # ── Off-territory income (2026-10-04) ──
        # Family estates (patrimonium) + overseas trade. Declared per scenario,
        # applies every quarter REGARDLESS of territory holdings — this is what
        # keeps a landless-but-legitimate faction (Octavian, 44 BC) economically
        # alive. Default 0.0 for every faction, so other scenarios are untouched.
        for fid, faction in world_state.factions.items():
            if not faction.is_active:
                continue
            off_gold = getattr(faction, "off_territory_income", 0.0) or 0.0
            off_food = getattr(faction, "off_territory_food", 0.0) or 0.0
            if not off_gold and not off_food:
                continue
            faction.treasury = int(faction.treasury + off_gold)
            faction.food = int(faction.food + off_food)
            if fid not in resource_changes:
                resource_changes[fid] = {"food_delta": 0, "tax_revenue": 0}
            resource_changes[fid]["food_delta"] += int(off_food)
            resource_changes[fid]["tax_revenue"] += int(off_gold)
            resource_changes[fid]["off_territory_income"] = off_gold
            resource_changes[fid]["off_territory_food"] = off_food

        # Deployed troops abroad eat from their own faction's supply, including besiegers.
        for fid, demand in foreign_upkeep.items():
            faction = world_state.factions[fid]
            faction.food -= demand
            changes = resource_changes.setdefault(fid, {"food_delta": 0, "tax_revenue": 0})
            changes["food_delta"] -= demand
            changes["food_demand"] = changes.get("food_demand", 0) + demand

        # ── Landless faction upkeep ──
        # Factions with troops but no territories still consume food.
        # Each 100 troops consume 1 food per quarter (base maintenance).
        for fid, faction in world_state.factions.items():
            if not faction.is_active:
                continue
            if getattr(faction, "territories", None) and len(faction.territories) > 0:
                continue  # Already processed via territory_results above
            troops = getattr(faction, "strength_actual", 0)
            if troops <= 0:
                continue
            upkeep = max(1, troops // 100)  # At least 1 food for any troop presence
            faction.food -= upkeep
            if fid not in resource_changes:
                resource_changes[fid] = {"food_delta": 0, "tax_revenue": 0}
            resource_changes[fid]["food_delta"] -= upkeep
            resource_changes[fid]["food_demand"] = resource_changes[fid].get("food_demand", 0) + upkeep

        # Recurring expenses are senior to optional orders. Apply once per
        # faction and keep unpaid obligations visible without creating debt.
        if any(territory.cultivated_hectares is not None for territory in world_state.territories.values()):
            fiscal_population: dict[str, int] = {}
            for tid, territory in world_state.territories.items():
                if territory.cultivated_hectares is not None:
                    fid = territory.owner_id
                    fiscal_population[fid] = fiscal_population.get(fid, 0) + opening_population[tid]
            for fid, faction in world_state.factions.items():
                if not faction.is_active or not is_settled(world_state, fid):
                    continue
                changes = resource_changes.setdefault(fid, {"food_delta": 0, "tax_revenue": 0})
                collected_tax = changes["tax_revenue"] - int(changes.get("off_territory_income", 0))
                civil, military = self.domestic_engine.recurring_fiscal_costs(
                    fiscal_population.get(fid, 0), faction.strength_actual, collected_tax
                )
                due = civil + military
                paid = min(max(0, faction.treasury), due)
                faction.treasury -= paid
                changes["administration_due"] = civil
                changes["military_upkeep_due"] = military
                changes["recurring_treasury_paid"] = paid
                changes["recurring_treasury_unpaid"] = due - paid
                changes["treasury_spent"] = changes.get("treasury_spent", 0) + paid

        # Record actual unmet rations. Troop/morale penalties are owned by the
        # quarterly penalty phase; civilian mortality was calculated from rations.
        for fid, faction in world_state.factions.items():
            if not faction.is_active or not is_settled(world_state, fid):
                continue
            changes = resource_changes.setdefault(fid, {"food_delta": 0, "tax_revenue": 0})
            unmet = max(0, -faction.food)
            changes["economic_applied"] = True
            changes["food_opening"] = opening_food[fid]
            changes["food_unmet"] = unmet
            changes["food_consumed"] = changes.get("food_demand", 0) - unmet
            changes["famine_occurred"] = unmet > 0
            faction.food = max(0, faction.food)
            changes["food_delta"] = faction.food - opening_food[fid]

        # ── End of economic settlement: unfreeze the scenery factions ──
        _restore_unsettled(world_state, _frozen)
        for fid in _frozen:
            # Trial production must not masquerade as applied economic income.
            resource_changes[fid] = {"economic_applied": False, "food_delta": 0, "tax_revenue": 0}

        # Builders consumed labor during this quarter's production. Their completed
        # works now protect the city in the upcoming combat phase.
        for territory in world_state.territories.values():
            if territory.pending_fortification:
                territory.fortification = min(100, territory.fortification + territory.pending_fortification)
                territory.pending_fortification = 0

        # ── Step 3: Collect commands ──
        # H36q: NPC commands come from LLM structured decisions (via
        # quarterly_resolver), NOT from TurnController's hard-coded
        # decision_engine. TurnController's role is purely economic baseline:
        # food, tax, population — not NPC strategy.
        # The old decision_engine.generate_commands() ran IN PARALLEL with
        # LLM NPC decisions, creating conflicting "second command system"
        # that overrode NPC strategy.
        all_commands: list[Command] = [c for c in (player_commands or []) if c.type not in POLICY_ACTIONS]

        # ── Step 4: Command validation ──
        valid_commands = self._validate_commands(all_commands, world_state)

        # ── Common enemy alliances ──
        # H36q REMOVED: This hard-coded rule redirected attacks between
        # allied factions to common enemies, overriding NPC LLM strategic
        # decisions. NPC strategy now comes from structured LLM commands.

        # Separate commands by type
        move_commands = [c for c in valid_commands if c.type in MOVE_ACTIONS]
        # Recruitment shares one executor and one set of quarter budgets for all actors.
        domestic_commands = [
            c
            for c in valid_commands
            if c.type in DOMESTIC_ACTIONS or (not self.strict_actions and c.type in ("trade", "negotiate"))
        ]

        # ── Step 4.5: Alliance Processing ──
        # Negotiate commands form/break alliances; alliance state grants bonuses
        diplomatic_events = self._process_alliances(valid_commands, world_state)

        # ── Step 5: Move resolution ──
        move_results = []
        for cmd in move_commands:
            result = self._execute_move(cmd, world_state)
            if result:
                result.update({"faction": cmd.faction_id, "action": cmd.type,
                               "territory": result.get("to", ""),
                               "status": "applied" if result["success"] else "rejected"})
                move_results.append(result)
                if result.get("food_required"):
                    changes = resource_changes.setdefault(cmd.faction_id, {"food_delta": 0, "tax_revenue": 0})
                    spent = result["march_food_spent"]
                    changes["march_food_spent"] = changes.get("march_food_spent", 0) + spent
                    changes["food_spent"] = changes.get("food_spent", 0) + spent
                    changes["march_troops_lost"] = changes.get("march_troops_lost", 0) + result["march_troops_lost"]

        # Exposure is settled once per formation per quarter, after marching.
        campaign_losses = []
        for army in world_state.armies.values():
            territory = world_state.territories.get(army.location)
            if territory and army.total_troops:
                lost = self.military_engine.campaign_attrition(army, territory, season)
                if lost:
                    faction = world_state.factions[army.faction_id]
                    faction.strength_actual = max(0, faction.strength_actual - lost)
                    changes = resource_changes.setdefault(army.faction_id, {})
                    changes["campaign_troops_lost"] = changes.get("campaign_troops_lost", 0) + lost
                    campaign_losses.append({"faction": army.faction_id, "territory": territory.id, "troops_lost": lost})

        from .regional_diplomacy import settle_regional_diplomacy, settle_submission_pressure

        political_events = settle_submission_pressure(world_state, self.regional_diplomacy, move_results)

        # ── Step 6: Battle resolution ──
        food_before_battles = {fid: f.food for fid, f in world_state.factions.items()}
        self._end_inactive_sieges(world_state)
        battles = self._resolve_all_battles(world_state)
        self._end_inactive_sieges(world_state)
        for fid, faction in world_state.factions.items():
            delta = faction.food - food_before_battles[fid]
            if delta:
                changes = resource_changes.setdefault(fid, {"food_delta": 0, "tax_revenue": 0})
                changes["combat_food_delta"] = delta
                changes["food_delta"] += delta

        political_events.extend(settle_regional_diplomacy(
            world_state, battles, self.regional_diplomacy, diplomatic_events,
        ))
        # ── Step 7: Domestic execution ──
        command_outcomes = list(move_results)
        command_outcomes.extend({
            "command_type": c.type, "faction_id": c.faction_id,
            "success": False, "reason": (validate_v2_action_type(c.type, c.params) if self.strict_actions else None) or "invalid_command", "params": dict(c.params),
            "faction": c.faction_id, "action": c.type, "status": "rejected",
        } for c in all_commands if c not in valid_commands)
        command_outcomes.extend({"command_type": "rest", "faction_id": c.faction_id,
                                 "faction": c.faction_id, "action": "rest", "status": "applied",
                                 "success": True, "reason": "no_new_orders"}
                                for c in valid_commands if c.type == "rest")
        if self.strict_actions:
            command_outcomes.extend({"command_type": "negotiate", "faction_id": e["source"],
                                     "faction": e["source"], "action": "negotiate",
                                     "target_faction": e["target"], "status": "rejected" if e["type"] == "alliance_rejected" else "applied",
                                     "success": e["type"] != "alliance_rejected", "reason": e["type"]}
                                    for e in diplomatic_events)
        for cmd in domestic_commands:
            outcome = self._execute_domestic(cmd, world_state, resource_changes)
            if outcome is not None:
                command_outcomes.append(outcome)

        # ── Step 8: Character updates ──
        character_events: list[dict] = []

        # Annual loyalty changes (applied in Winter)
        if season == Season.WINTER:
            from histrategy_engine.character.loyalty import calculate_loyalty_change

            for char in world_state.characters.values():
                if char.alive and char.faction_id:
                    faction = world_state.factions.get(char.faction_id)
                    if faction:
                        delta = calculate_loyalty_change(faction.morale_actual, char.politics)
                        if delta != 0:
                            char.loyalty = max(0, min(100, char.loyalty + delta))
                            character_events.append(
                                {
                                    "type": "loyalty_change",
                                    "character_id": char.id,
                                    "character_name": char.name,
                                    "delta": delta,
                                    "new_loyalty": char.loyalty,
                                    "reason": f"势力民心影响(当前民心: {faction.morale_actual})",
                                }
                            )

        for char_id in list(world_state.characters.keys()):
            char = world_state.characters[char_id]
            if not char.alive:
                continue

            # Natural death check — DISABLED (H37b: 人物永生铁律)
            # Characters are immortal in this game. Historical death years
            # (史可法/李自成 died 1645, the nanming start year) must NOT trigger
            # in-game death — killing faction leaders/advisors breaks the game:
            # the deterministic death isn't reflected in faction leadership, and
            # the next turn's narrative re-uses the "dead" character.
            # The nanming (山河鼎革) scenario assumes all named characters stay alive.
            _immortal = getattr(world_state, "scenario", "") in ("nanming",)
            if not _immortal and self.char_engine.check_natural_death(
                char_id, year, world_state.player_deviation
            ):
                impacts = self.char_engine.kill_character(char_id)
                character_events.append(
                    {
                        "type": "natural_death",
                        "character_id": char_id,
                        "character_name": char.name,
                        "year": year,
                    }
                )
                for impact in impacts:
                    character_events.append(
                        {
                            "type": "loyalty_impact",
                            **impact,
                        }
                    )

            # Loyalty check for discontented
            if char.faction_id:
                discontented = self.char_engine.get_discontented(char.faction_id)
                for dc in discontented:
                    if dc.id == char_id:
                        defections = self.char_engine.check_defections(char.faction_id)
                        for d in defections:
                            character_events.append(d)
                            # Actually apply defection: remove from faction and clear roles
                            defect_char = world_state.characters.get(d["character_id"])
                            if defect_char:
                                defect_char.faction_id = ""
                                defect_char.is_governor = False
                                defect_char.is_commanding = False
                                # Clear commander reference in armies
                                for army in world_state.armies.values():
                                    if army.commander_id == d["character_id"]:
                                        army.commander_id = ""

        # ── Step 9: State persistence (skip) ──

        # ── Periodic reconciliation: sync faction.strength_actual with deployed troops ──
        # Over multiple turns, recruitment/attrition/battles can cause drift between
        # the faction-level strength counter and actual army unit counts.
        # CRITICAL: Only sync when armies are actually deployed. Without this guard,
        # a new game's first quarter (or any turn with no armies) zeroes ALL faction
        # strength. H39: use max(deployed, reserve) so a faction with partially
        # deployed armies does NOT lose its reserve troops — matches the
        # pre-sync/post-sync semantics in quarterly_resolver (H37d).
        min_active_troops = 500
        for fid, faction in world_state.factions.items():
            if not faction.is_active:
                continue
            deployed = sum(
                a.total_troops for a in world_state.armies.values() if a.faction_id == fid
            )
            reserve = getattr(faction, "strength_actual", 0) or 0
            if deployed > 0:
                new_total = max(deployed, reserve, min_active_troops)
                faction.strength_actual = new_total
            if self.trace_reconciliation:
                import logging

                logging.getLogger("histrategy.trooptrace").warning(
                    "[TROOPTRACE][reconcile] %s strength_actual=%d deployed=%d",
                    fid, faction.strength_actual, deployed,
                )

        # ── Step 10: Return TurnResult ──
        for fid, changes in resource_changes.items():
            if changes.get("economic_applied"):
                faction = world_state.factions[fid]
                faction.last_quarter_food_demand = changes.get("food_demand", 0) + changes.get("food_spent", 0)
                faction.last_quarter_treasury_spent = changes.get("treasury_spent", 0)

        # Build faction snapshots
        faction_snapshots = dict(world_state.factions.items())

        # Advance season
        self._advance_season(world_state)

        return TurnResult(
            year=year,
            season=season,
            turn_number=turn_number,
            climate_events=climate_events,
            resource_changes=resource_changes,
            battles=battles,
            diplomatic_events=diplomatic_events + political_events,
            campaign_losses=campaign_losses,
            command_outcomes=command_outcomes,
            policy_events=policy_events,
            character_events=character_events,
            history_events=[],
            faction_snapshots=faction_snapshots,
            player_decision=player_decision,
            parsed_commands=list(player_commands or []),
        )

    # ── Helpers ──

    def _process_alliances(self, commands: list[Command], world_state: WorldState) -> list[dict]:
        """Process negotiate commands to form/break alliances and apply alliance bonuses.

        When faction A sends negotiate to faction B:
        - If B has relations >= 0 with A → alliance forms (mutual allies)
        - If B has relations < 0 but > -30 and B.diplomacy > 0.6 → alliance forms
        - Otherwise, relations improve slightly (the proposal was heard)

        Alliance bonuses applied immediately:
        - Morale: +2 per active ally
        - Defense/Attack coordination: handled by existing common-enemy mechanic
        """
        events: list[dict] = []

        for cmd in commands:
            if cmd.type != "negotiate":
                continue

            source_id = cmd.faction_id
            target_id = cmd.params.get("target_faction", "")
            proposal = cmd.params.get("proposal", "")

            if not target_id or source_id == target_id:
                continue

            source = world_state.factions.get(source_id)
            target = world_state.factions.get(target_id)
            if not source or not target or not target.is_active:
                continue

            # Check action param (set by intent parser, not keyword matching)
            action = diplomacy_action(cmd.params) if self.strict_actions else cmd.params.get("action", "form_alliance")
            if self.strict_actions and action == "improve_relations":
                source.relations[target_id] = min(100, source.relations.get(target_id, 0) + 5)
                target.relations[source_id] = min(100, target.relations.get(source_id, 0) + 5)
                events.append({"type": "relations_improved", "source": source_id, "target": target_id})
                continue
            if self.strict_actions and action == "maintain_alliance":
                events.append({"type": "alliance_maintained" if self._are_allies(world_state, source_id, target_id)
                               else "alliance_rejected", "source": source_id, "target": target_id})
                continue
            is_break = action == "break_alliance"

            if is_break:
                if self.strict_actions and not self._are_allies(world_state, source_id, target_id):
                    events.append({"type": "alliance_absent", "source": source_id, "target": target_id})
                    continue
                # Remove from mutual allies
                if target_id in source.allies or self.strict_actions:
                    if target_id in source.allies:
                        source.allies.remove(target_id)
                    events.append(
                        {
                            "type": "alliance_broken",
                            "source": source_id,
                            "target": target_id,
                            "reason": proposal or "单方面断交",
                        }
                    )
                if source_id in target.allies:
                    target.allies.remove(source_id)
                # H38c: 断交必须击穿关系值 — 此前只移除 allies 列表、relations 保持 100，
                # NPC 决策仍读到"与郑氏友好"，且下回合一提议和立即复合。
                # 现在把双方关系压到 ≤-60：NPC 感知敌意，且 will_accept 检查
                # (rel >= 0 or rel > -30) 使立即复合被拒。
                source.relations[target_id] = min(source.relations.get(target_id, 0), -60)
                target.relations[source_id] = min(target.relations.get(source_id, 0), -60)
                continue

            # Alliance formation: check if target would accept
            rel = target.relations.get(source_id, 0)
            will_accept = bool(rel >= 0 or (rel > -30 and getattr(target, "diplomacy", 0.5) > 0.6))

            if will_accept:
                newly_formed = target_id not in source.allies or source_id not in target.allies
                if newly_formed:
                    for faction in (source, target):
                        if faction.morale_baseline is not None:
                            faction.morale_actual = min(100, faction.morale_actual + 2)
                # Form mutual alliance
                if target_id not in source.allies:
                    source.allies.append(target_id)
                if source_id not in target.allies:
                    target.allies.append(source_id)
                # Boost relations
                target.relations[source_id] = min(100, rel + 20)
                source.relations[target_id] = min(100, source.relations.get(target_id, 0) + 20)
                events.append(
                    {
                        "type": "alliance_formed",
                        "source": source_id,
                        "target": target_id,
                        "proposal": proposal,
                    }
                )
            else:
                # Proposal heard but rejected — slight relations improvement
                target.relations[source_id] = max(-100, rel + 5)
                events.append(
                    {
                        "type": "alliance_rejected",
                        "source": source_id,
                        "target": target_id,
                        "proposal": proposal,
                        "relations_after": target.relations[source_id],
                    }
                )

        # ── Apply alliance morale bonus ──
        for _fid, faction in world_state.factions.items():
            if not faction.is_active or faction.morale_baseline is not None:
                continue
            ally_count = len(
                [
                    a
                    for a in faction.allies
                    if a in world_state.factions and world_state.factions[a].is_active
                ]
            )
            if ally_count > 0:
                morale_bonus = min(6, ally_count * 2)  # cap at +6
                faction.morale_actual = min(100, faction.morale_actual + morale_bonus)

        return events

    def _validate_commands(self, commands: list[Command], world_state: WorldState) -> list[Command]:
        valid: list[Command] = []
        for cmd in commands:
            if self._is_valid_command(cmd, world_state):
                valid.append(cmd)
        return valid

    def _is_valid_command(self, cmd: Command, world_state: WorldState) -> bool:
        # Handle both Command objects and dicts
        fid = getattr(cmd, "faction_id", None) or (
            cmd.get("faction_id") if isinstance(cmd, dict) else None
        )
        if not fid:
            return False

        faction = world_state.factions.get(fid)
        if not faction or not faction.is_active:
            return False

        cmd_type = getattr(cmd, "type", None) or (
            cmd.get("type") if isinstance(cmd, dict) else None
        )
        params = getattr(cmd, "params", None) or (
            cmd.get("params", {}) if isinstance(cmd, dict) else {}
        )

        if getattr(self, "strict_actions", True) and validate_v2_action_type(cmd_type, params):
            return False
        if cmd_type == "negotiate" and getattr(self, "strict_actions", True):
            target = params.get("target_faction")
            return bool(isinstance(target, str) and target != fid and target in world_state.factions
                        and world_state.factions[target].is_active)

        if cmd_type in ("recruit", "develop", "fortify"):
            tid = (
                params.get("territory", "")
                if isinstance(params, dict)
                else getattr(params, "territory", "")
            )
            territory = world_state.territories.get(tid)
            if not territory:
                return False
            return territory.owner_id == fid

        if cmd_type == "withdraw":
            source = params.get("source_territory")
            destination = params.get("destination")
            return (isinstance(source, str) and source in world_state.territories
                    and (destination is None or isinstance(destination, str) and destination in world_state.territories))

        if cmd_type in ("move", "attack", "defend"):
            target = (
                cmd.params.get("destination")
                or cmd.params.get("target_territory")
                or cmd.params.get("territory", "")
            )
            if not target or target not in world_state.territories:
                return False
            # ── Skip attacks on own territories ──
            # NPC LLM may hallucinate commands to attack already-owned territory
            # (e.g. Qing attacking Kaifeng when Kaifeng is already under Qing control).
            if cmd_type == "attack":
                territory = world_state.territories.get(target)
                if territory and territory.owner_id == fid:
                    return False
            return True

        if cmd.type == "tax":
            # H38d: 统一税率键名 — NPC 结构化决策用 tax_rate, macro-sim 用 new_rate,
            # 旧代码只读 rate 导致所有 NPC 税收令被静默丢弃 (南明"税率60%"死循环根因)
            rate = cmd.params.get("rate", cmd.params.get("tax_rate", cmd.params.get("new_rate")))
            # H38d: 区间放宽 [0.1,0.5] → [0.05,0.6] (与 state_applier clamp 一致),
            # NPC 常提"降至8%"不再被校验器整单拒绝
            return not (rate is None or not 0.05 <= rate <= 0.6)

        # H38b: Accept policy/economic/diplomacy commands — these are handled
        # by MacroPolicyEngine, not the deterministic baseline.
        return cmd_type in (
            "conscript",
            "disband",
            "train",
            "fortify",
            "reward",
            "disarm",
            "reform",
            "relief",
            "patrol",
            "negotiate",
            "trade",
            "spy",
            "research",
            "appoint",
            "dismiss",
            "rest",
            "aid_request",
        )

    def _execute_withdrawal(self, cmd: Command, world_state: WorldState) -> dict:
        """Recall the entire expedition from a contested city before combat."""
        actor = cmd.faction_id
        source = cmd.params["source_territory"]
        requested = cmd.params.get("destination")
        outcome = {"command_type": "withdraw", "faction_id": actor, "from": source,
                   "to": source, "params": dict(cmd.params), "success": False}
        armies = [a for a in world_state.armies.values()
                  if a.faction_id == actor and a.location == source and a.total_troops > 0]
        if not armies:
            return {**outcome, "reason": "no_army_at_source"}

        allies = {fid for fid in world_state.factions if self._are_allies(world_state, actor, fid)}
        hostile = {a.location for a in world_state.armies.values()
                   if a.faction_id not in {actor, *allies} and a.total_troops > 0}
        safe = {tid for tid, city in world_state.territories.items()
                if tid != source and city.owner_id in {actor, *allies} and tid not in hostile}
        if requested and requested not in safe:
            return {**outcome, "reason": "unsafe_withdrawal_destination"}

        routes = []
        for tid in ([requested] if requested else sorted(safe)):
            route = self.map_engine.find_path(source, tid, actor, blocked_territories=hostile, allied_factions=allies)
            if route.path:
                routes.append((route.total_cost, tid))
        for _, destination in sorted(routes):
            order = Command("move", {"source_territory": source, "destination": destination,
                                     "amount": sum(a.total_troops for a in armies), "unit_type": "all"}, actor)
            result = self._execute_move(order, world_state)
            if result and result["success"]:
                return {**result, "command_type": "withdraw", "params": dict(cmd.params)}
            if requested and result:
                return {**result, "command_type": "withdraw", "params": dict(cmd.params)}
        return {**outcome, "reason": "withdrawal_route_unavailable"}

    def _execute_move(self, cmd: Command, world_state: WorldState) -> dict | None:
        if cmd.type == "withdraw":
            return self._execute_withdrawal(cmd, world_state)
        faction_id = cmd.faction_id
        target = (
            cmd.params.get("destination")
            or cmd.params.get("target_territory")
            or cmd.params.get("territory", "")
        )

        from copy import deepcopy

        outcome = {"command_type": cmd.type, "faction_id": faction_id, "to": target,
                   "params": dict(cmd.params), "success": False}
        owner = world_state.territories.get(target)
        if cmd.type == "attack" and owner and self._are_allies(world_state, faction_id, owner.owner_id):
            return {**outcome, "reason": "allied_target"}
        source = cmd.params.get("source_territory") or cmd.params.get("from_territory")
        own_army_at_source = any(a.faction_id == faction_id and a.location == source and a.total_troops > 0
                                 for a in world_state.armies.values())
        attacking_in_place = cmd.type == "attack" and source == target and own_army_at_source
        if source and (source not in world_state.territories or
                       (world_state.territories[source].owner_id != faction_id and
                        not ((cmd.type == "move" and own_army_at_source) or attacking_in_place))):
            return {**outcome, "reason": "invalid_source"}
        if cmd.type == "defend" and not source:
            source = target
        if not source:
            army = self._find_faction_army(faction_id, world_state, prefer_border=True)
            source = army.location if army else ""
        outcome["from"] = source
        armies = sorted((a for a in world_state.armies.values()
                         if a.faction_id == faction_id and a.location == source and a.total_troops > 0),
                        key=lambda a: a.id)
        if not armies:
            return {**outcome, "reason": "no_army_at_source"}
        if source == target:
            if cmd.type == "defend":
                amount = cmd.params.get("amount", sum(a.total_troops for a in armies))
                if isinstance(amount, bool) or not isinstance(amount, int) or amount < 0 or amount > sum(a.total_troops for a in armies):
                    return {**outcome, "reason": "invalid_amount"}
                if amount == sum(a.stationed_garrison for a in armies):
                    return {**outcome, "success": True, "reason": "已有驻军防守", "amount": 0}
                remaining = amount
                for army in armies:
                    army.garrison_troops = min(army.total_troops, remaining)
                    remaining -= army.garrison_troops
                return {**outcome, "success": True, "reason": "garrison_assigned", "amount": amount}
            if attacking_in_place:
                for army in armies:
                    army.siege_target = target if cmd.params.get("mode") == "siege" else ""
                return {**outcome, "success": True, "reason": "attack_mode_updated", "amount": 0}
            return {**outcome, "success": True, "reason": "已有驻军防守" if cmd.type == "defend" else "already_at_destination", "amount": 0}
        unit_name = cmd.params.get("unit_type", "all")
        aliases = {"步兵": "infantry", "骑兵": "cavalry", "弓兵": "archer", "水军": "navy"}
        names = {aliases.get(n.strip(), n.strip()) for n in str(unit_name).replace("，", ",").split(",")}
        if not names <= {"all", *(u.value for u in UnitType)}:
            return {**outcome, "reason": "invalid_unit_type"}
        available = sum(count for a in armies for unit, count in a.units.items()
                        if "all" in names or unit.value in names)
        mobile = sum(min(a.total_troops - a.stationed_garrison,
                         sum(count for unit, count in a.units.items() if "all" in names or unit.value in names))
                     for a in armies)
        requested = cmd.params.get("amount", mobile or available)
        if isinstance(requested, bool) or not isinstance(requested, int) or requested <= 0:
            return {**outcome, "reason": "invalid_amount"}
        if requested > available:
            return {**outcome, "reason": "insufficient_troops", "requested": requested, "available": available}
        # Move a detached force first. Failed routing must not consume or relocate troops.
        allocations = []
        units = {}
        remaining = requested
        for army in armies:
            for unit, count in sorted(army.units.items(), key=lambda item: item[0].value):
                if "all" not in names and unit.value not in names:
                    continue
                take = min(count, remaining)
                if take:
                    allocations.append((army, unit, take))
                    units[unit] = units.get(unit, 0) + take
                    remaining -= take
        force = deepcopy(armies[0])
        force.id = f"order_{world_state.turn}_{len(world_state.armies)}"
        while force.id in world_state.armies:
            force.id += "_next"
        force.units = units
        force.morale = round(sum(army.morale * take for army, _, take in allocations) / requested)
        force.garrison_troops = 0
        force.location = source
        force.siege_target = target if cmd.type == "attack" and cmd.params.get("mode") == "siege" else ""
        elapsed_days = max((self._march_days.get(army.id, 0) for army, _, _ in allocations), default=0)
        result = self.military_engine.move_army(force, target, self.map_engine,
                                              world_state=world_state, elapsed_days=elapsed_days)
        if not result.success:
            return {**outcome, "reason": result.reason}
        faction = world_state.factions[faction_id]
        faction.food -= result.food_spent
        faction.strength_actual = max(0, faction.strength_actual - result.troops_lost)
        for army, unit, take in allocations:
            garrison_before = army.stationed_garrison
            army.units[unit] -= take
            # Move the mobile share first; orders exceeding it withdraw garrison troops.
            army.garrison_troops = min(garrison_before, army.total_troops)
        if cmd.type == "defend" and force.location == target and world_state.territories[target].owner_id == faction_id:
            force.garrison_troops = force.total_troops
        if armies[0].total_troops > 0:
            force.commander_id = ""
        # Consolidate friendly reinforcements so combat sees the entire defending force.
        existing = self._find_faction_army_at(faction_id, force.location, world_state)
        if existing:
            if cmd.type == "attack":
                existing.siege_target = force.siege_target
            garrison = existing.stationed_garrison + force.stationed_garrison
            combined_troops = existing.total_troops + force.total_troops
            existing.morale = round((existing.morale * existing.total_troops + force.morale * force.total_troops)
                                    / combined_troops)
            for unit, count in force.units.items():
                existing.units[unit] = existing.units.get(unit, 0) + count
            existing.garrison_troops = garrison
            force = existing
        else:
            world_state.armies[force.id] = force
        self._march_days[force.id] = max(self._march_days.get(force.id, 0), elapsed_days + result.travel_days)
        return {**outcome, "army_id": force.id, "to": result.to_location,
                "success": True, "amount": requested, "reason": result.reason,
                "requested_destination": target, "arrived_troops": requested - result.troops_lost,
                "path": result.path, "travel_days": round(result.travel_days, 2),
                "food_required": result.food_required, "march_food_spent": result.food_spent,
                "march_troops_lost": result.troops_lost}

    def _execute_domestic(
        self, cmd: Command, world_state: WorldState, resource_changes: dict
    ) -> dict | None:
        faction_id = cmd.faction_id
        faction = world_state.factions.get(faction_id)
        if not faction:
            return

        record = {"faction": faction_id, "action": cmd.type}
        if cmd.type == "recruit":
            tid = cmd.params.get("territory", "")
            unit_type_str = cmd.params.get("unit_type", "infantry")
            amount = cmd.params.get("amount", 500)

            try:
                unit_type = UnitType(unit_type_str)
            except ValueError:
                return {**record, "status": "rejected", "reason": "invalid_unit_type"}

            territory = world_state.territories.get(tid)
            if not territory:
                return {**record, "status": "rejected", "reason": "invalid_territory"}

            rec_result = self.military_engine.apply_territory_recruitment(
                world_state, faction_id, tid, unit_type, amount,
                budgets=self._territory_recruitment_budgets,
            )
            if rec_result.success:
                changes = resource_changes.setdefault(faction_id, {"food_delta": 0, "tax_revenue": 0})
                changes["treasury_spent"] = changes.get("treasury_spent",0)+rec_result.cost
                changes["food_spent"] = changes.get("food_spent", 0) + rec_result.food_cost

            return {**record, "territory": tid, "status": "applied" if rec_result.success else "rejected",
                    "requested": amount, "amount": rec_result.amount if rec_result.success else 0,
                    "treasury_delta": -rec_result.cost if rec_result.success else 0,
                    "food_delta": -rec_result.food_cost if rec_result.success else 0,
                    "reason": rec_result.reason}

        elif cmd.type in ("conscript", "disband"):
            from ..military.recruitment import apply_recruitment_commands

            rules = self.military_engine.recruitment_rules
            budgets = self._mobilization_budgets.setdefault(faction_id, {})
            results = apply_recruitment_commands(
                world_state, faction_id, [{"type": cmd.type, "params": cmd.params}], rules, budgets=budgets
            )
            if not results:
                return {**record, "status": "rejected", "reason": "invalid_amount"}
            result = results[0]
            if result.accepted and cmd.type == "conscript" and world_state.resource_units and faction.territories:
                location = cmd.params.get("territory") or faction.capital
                if location not in faction.territories:
                    location = faction.territories[0]
                army = self._find_or_create_army(faction_id, location, world_state)
                army.garrison_troops = army.stationed_garrison
                army.units[UnitType.INFANTRY] = army.units.get(UnitType.INFANTRY, 0) + result.amount
            changes = resource_changes.setdefault(faction_id, {"food_delta": 0, "tax_revenue": 0})
            changes["treasury_spent"] = changes.get("treasury_spent", 0) - result.treasury_delta
            changes["food_spent"] = changes.get("food_spent", 0) - result.food_delta
            return {**record, "status": "applied" if result.accepted else "rejected",
                    "amount": result.amount, "treasury_delta": result.treasury_delta,
                    "food_delta": result.food_delta, "morale_delta": result.morale_delta, "reason": result.reason}

        elif cmd.type == "fortify" or (cmd.type == "develop" and cmd.params.get("focus") == "fortification"):
            tid = cmd.params.get("territory", "")
            territory = world_state.territories.get(tid)
            record["territory"] = tid
            if not territory or territory.owner_id != faction_id:
                return {**record, "status": "rejected", "reason": "not_owned"}
            if territory.pending_fortification:
                return {**record, "status": "rejected", "reason": "fortification_in_progress"}
            points, treasury_cost, food_cost = self.domestic_engine.plan_fortification(territory)
            if not points:
                return {**record, "status": "rejected", "reason": "no_fortification_capacity"}
            if faction.treasury < treasury_cost:
                return {**record, "status": "rejected", "reason": "insufficient_treasury"}
            if faction.food < food_cost:
                return {**record, "status": "rejected", "reason": "insufficient_food"}
            faction.treasury -= treasury_cost
            faction.food -= food_cost
            territory.pending_fortification = points
            changes = resource_changes.setdefault(faction_id, {"food_delta": 0, "tax_revenue": 0})
            changes["treasury_spent"] = changes.get("treasury_spent", 0) + treasury_cost
            changes["food_spent"] = changes.get("food_spent", 0) + food_cost
            changes["food_delta"] -= food_cost
            return {**record, "status": "applied", "pending_fortification": points,
                    "treasury_delta": -treasury_cost, "food_delta": -food_cost}

        elif cmd.type == "develop":
            tid = cmd.params.get("territory", "")
            territory = world_state.territories.get(tid)
            if not territory or territory.owner_id != faction_id:
                return {**record, "territory": tid, "status": "rejected", "reason": "not_owned"}

            if cmd.params.get("focus") == "reclamation":
                record["territory"] = tid
                if territory.cultivated_hectares is None:
                    return {**record, "status": "rejected", "reason": "farmland_unavailable"}
                if territory.pending_reclamation_hectares:
                    return {**record, "status": "rejected", "reason": "reclamation_in_progress"}
                hectares, treasury_cost, food_cost = self.domestic_engine.plan_reclamation(territory)
                if not hectares:
                    return {**record, "status": "rejected", "reason": "no_reclamation_capacity"}
                if faction.treasury < treasury_cost:
                    return {**record, "status": "rejected", "reason": "insufficient_treasury"}
                if faction.food < food_cost:
                    return {**record, "status": "rejected", "reason": "insufficient_food"}

                faction.treasury -= treasury_cost
                faction.food -= food_cost
                territory.pending_reclamation_hectares = hectares
                changes = resource_changes.setdefault(faction_id, {"food_delta": 0, "tax_revenue": 0})
                changes["treasury_spent"] = changes.get("treasury_spent", 0) + treasury_cost
                changes["food_spent"] = changes.get("food_spent", 0) + food_cost
                return {
                    **record, "status": "applied", "pending_reclamation_hectares": hectares,
                    "treasury_delta": -treasury_cost, "food_delta": -food_cost,
                }

            # Calculate development cost
            current_dev = territory.development
            target_dev = min(100, current_dev + 5)
            cost = self.domestic_engine.calculate_development_cost(territory, target_dev)

            if faction.treasury >= cost:
                faction.treasury -= cost
                territory.development = target_dev
                if faction_id not in resource_changes:
                    resource_changes[faction_id] = {"food_delta": 0, "tax_revenue": 0}
                resource_changes[faction_id]["treasury_spent"] = (
                    resource_changes[faction_id].get("treasury_spent", 0) + cost
                )

                return {**record, "territory": tid, "status": "applied" if target_dev != current_dev else "unchanged", "before": current_dev,
                        "after": target_dev, "treasury_delta": -cost}
            return {**record, "territory": tid, "status": "rejected", "reason": "insufficient_treasury"}

        elif cmd.type == "tax":
            # H38d: 统一键名 (rate | tax_rate | new_rate), 区间与校验器一致 [0.05, 0.6]
            rate = cmd.params.get(
                "rate", cmd.params.get("tax_rate", cmd.params.get("new_rate", 0.3))
            )
            old_rate = faction.tax_rate
            faction.tax_rate = max(0.05, min(0.6, rate))
            return {**record, "status": "applied" if old_rate != faction.tax_rate else "unchanged",
                    "before": old_rate, "after": faction.tax_rate}

        # H38b: New domestic command handlers — deterministic portion only.
        # Full effects (diplomacy/reform consequences) are handled by MacroPolicyEngine.
        elif cmd.type == "reward":
            amount = cmd.params.get("amount", 1000)
            if faction.treasury >= amount:
                faction.treasury -= amount
                faction.morale_actual = min(100, getattr(faction, "morale_actual", 50) + 5)
                if faction_id not in resource_changes:
                    resource_changes[faction_id] = {"food_delta": 0, "tax_revenue": 0}
                resource_changes[faction_id]["treasury_spent"] = (
                    resource_changes[faction_id].get("treasury_spent", 0) + amount
                )
        elif cmd.type == "train":
            faction.morale_actual = min(100, getattr(faction, "morale_actual", 50) + 3)
        elif cmd.type == "reform":
            # Reforms reduce treasury short-term but boost morale/population
            cost = 2000
            if faction.treasury >= cost:
                faction.treasury -= cost
                faction.morale_actual = min(100, getattr(faction, "morale_actual", 50) + 2)
                if faction_id not in resource_changes:
                    resource_changes[faction_id] = {"food_delta": 0, "tax_revenue": 0}
                resource_changes[faction_id]["treasury_spent"] = (
                    resource_changes[faction_id].get("treasury_spent", 0) + cost
                )
        elif cmd.type == "relief":
            # Relief: food -2000, morale +3
            cost_food = 2000
            if faction.food >= cost_food:
                faction.food -= cost_food
                faction.morale_actual = min(100, getattr(faction, "morale_actual", 50) + 3)

    @staticmethod
    def _are_allies(world_state: WorldState, first: str, second: str) -> bool:
        """Honor either side of an alliance, including asymmetric legacy saves."""
        a, b = world_state.factions.get(first), world_state.factions.get(second)
        return bool(a and b and (second in a.allies or first in b.allies))

    def _end_inactive_sieges(self, world_state: WorldState) -> None:
        for city in world_state.territories.values():
            attacker = city.siege_attacker_id
            if not attacker:
                continue
            active = any(a.faction_id == attacker and a.location == city.id and a.siege_target == city.id
                         and a.total_troops > 0 for a in world_state.armies.values())
            if active and city.owner_id != attacker and not self._are_allies(world_state, attacker, city.owner_id):
                continue
            owner = world_state.factions.get(city.owner_id)
            if owner:
                owner.food += city.siege_food
            city.siege_food = 0
            city.siege_attacker_id = ""
            city.siege_quarters = 0
            city.siege_breached = False

    def _resolve_siege_battle(self, attacker: Army, defender: Army, city, world_state: WorldState) -> CombatResult:
        from ..military.siege import SiegeState, resolve_siege_tick

        attacking_faction = world_state.factions[attacker.faction_id]
        defending_faction = world_state.factions[defender.faction_id]
        if attacker.total_troops < defender.total_troops or attacking_faction.food <= 0:
            # An undersized or unfed force cannot maintain a blockade.
            attacker.siege_target = ""
            losses = self.military_engine._apply_casualties(attacker, 0.05)
            return CombatResult(f"siege-{city.id}-{world_state.turn_number}", city.id,
                                attacker.faction_id, defender.faction_id, BattleResult.DEFEAT,
                                attacker_casualties=losses)
        if city.siege_attacker_id != attacker.faction_id:
            # A single siege may isolate the city's proportional share of existing stores.
            # Transfer it once; the owner cannot spend the same grain elsewhere.
            if city.siege_attacker_id:
                defending_faction.food += city.siege_food
            local_population = max(1, city.population)
            total_population = sum(t.population for t in world_state.territories.values()
                                   if t.owner_id == defender.faction_id)
            reserve = min(defending_faction.food, int(defending_faction.food * local_population / max(1, total_population)))
            city.siege_food = max(0, reserve)
            defending_faction.food -= city.siege_food
            city.siege_attacker_id = attacker.faction_id
            city.siege_quarters = 0
            city.siege_breached = False

        state = SiegeState(city.id, attacker.faction_id, defender.faction_id,
                           turns_under_siege=city.siege_quarters, walls_breached=city.siege_breached)
        neighboring = set(self.map_engine.get_neighbors(city.id))
        relief = any(a.location in neighboring and a.total_troops > 0 and
                     (a.faction_id == defender.faction_id or self._are_allies(world_state, a.faction_id, defender.faction_id))
                     for a in world_state.armies.values())
        result = resolve_siege_tick(state, attacker.total_troops, defender.total_troops,
                                    city.fortification, city.siege_food, defender.morale,
                                    relief_army_nearby=relief, season=world_state.season)
        city.siege_quarters = result.turns_under_siege
        city.siege_breached = result.walls_breached
        city.fortification = max(0, city.fortification - (15 if result.walls_breached else 5))
        city.population = max(0, city.population - result.civilian_loss)
        defender.morale = max(0, min(100, defender.morale + result.morale_change_defender))
        attacker.morale = max(0, min(100, attacker.morale + result.morale_change_attacker))
        defender_loss_pct = 1.0 if result.defender_surrendered else result.defender_troops_lost / max(1, defender.total_troops)
        losses = self.military_engine._apply_casualties(defender, defender_loss_pct)
        attacker_losses = self.military_engine._apply_casualties(attacker, 0.02)
        captured = result.defender_surrendered or defender.total_troops == 0
        return CombatResult(f"siege-{city.id}-{world_state.turn_number}", city.id,
                            attacker.faction_id, defender.faction_id,
                            BattleResult.VICTORY if captured else BattleResult.DRAW,
                            attacker_casualties=attacker_losses, defender_casualties=losses,
                            territory_captured=captured)

    def _resolve_all_battles(self, world_state: WorldState) -> list:
        """Find all territories with armies from different factions and resolve battles."""
        battles = []

        # Group armies by location
        location_armies: dict[str, list[Army]] = {}
        for army in world_state.armies.values():
            if army.total_troops <= 0:
                continue
            location_armies.setdefault(army.location, []).append(army)

        for location, armies in location_armies.items():
            faction_ids = {a.faction_id for a in armies}
            if len(faction_ids) == 1:
                # Fortifications alone cannot defend an empty city.
                city = world_state.territories.get(location)
                attacker = armies[0]
                if city and city.owner_id != attacker.faction_id and not self._are_allies(world_state, attacker.faction_id, city.owner_id):
                    from ..world import sync_faction_territories

                    battles.append(CombatResult(f"occupation-{location}-{world_state.turn_number}", location,
                                                attacker.faction_id, city.owner_id, BattleResult.UNOPPOSED_OCCUPATION,
                                                territory_captured=True))
                    winner = world_state.factions.get(attacker.faction_id)
                    loser = world_state.factions.get(city.owner_id)
                    if winner:
                        winner.morale_actual = min(100, winner.morale_actual + 3)
                    if loser:
                        loser.morale_actual = max(0, loser.morale_actual - 5)
                    city.owner_id = attacker.faction_id
                    sync_faction_territories(world_state)
                continue

            # Resolve battles pairwise between hostile factions
            resolved_pairs: set[tuple[str, str]] = set()

            for i, army_a in enumerate(armies):
                for army_b in armies[i + 1 :]:
                    if (army_a.location != location or army_b.location != location or
                            army_a.total_troops <= 0 or army_b.total_troops <= 0 or
                            army_a.faction_id == army_b.faction_id or
                            self._are_allies(world_state, army_a.faction_id, army_b.faction_id)):
                        continue
                    pair = tuple(sorted([army_a.faction_id, army_b.faction_id]))
                    if pair in resolved_pairs:
                        continue
                    resolved_pairs.add(pair)

                    # Determine who is attacker and defender based on territory ownership
                    territory = world_state.territories.get(location)
                    if territory and territory.owner_id == army_b.faction_id:
                        attacker = army_a
                        defender = army_b
                    elif territory and territory.owner_id == army_a.faction_id:
                        attacker = army_b
                        defender = army_a
                    else:
                        # Fallback if neutral/unowned
                        attacker = army_a
                        defender = army_b

                    # An allied contingent defending the same city joins the owner's battle.
                    # Settle it once and keep casualty accounting by formation.
                    support = []
                    defending_owner = next((a for a in armies if territory and a.faction_id == territory.owner_id
                                            and a.location == location and a.total_troops), None)
                    if (self.regional_diplomacy.get("coalition_defense") and defending_owner
                            and defender.faction_id != defending_owner.faction_id
                            and self._are_allies(world_state, defender.faction_id, defending_owner.faction_id)
                            and not self._are_allies(world_state, attacker.faction_id, defending_owner.faction_id)):
                        defender = defending_owner
                    primary_pair = tuple(sorted([attacker.faction_id, defender.faction_id]))
                    if primary_pair != pair and primary_pair in resolved_pairs:
                        continue
                    resolved_pairs.add(primary_pair)
                    if (territory and territory.owner_id == defender.faction_id and
                            attacker.siege_target == location):
                        combat = self._resolve_siege_battle(attacker, defender, territory, world_state)
                    else:
                        if (self.regional_diplomacy.get("coalition_defense") and territory
                                and territory.owner_id == defender.faction_id):
                            support = [a for a in armies if a.location == location and a.total_troops
                                       and a.faction_id not in (attacker.faction_id, defender.faction_id)
                                       and self._are_allies(world_state, a.faction_id, defender.faction_id)
                                       and not self._are_allies(world_state, a.faction_id, attacker.faction_id)]
                            resolved_pairs.update(tuple(sorted([attacker.faction_id, a.faction_id])) for a in support)
                        combat = self.military_engine.resolve_battle(
                            attacker, defender, location, self.map_engine, self.char_engine,
                            defender_support=support,
                        )
                    # A beaten formation leaves the hostile city, or surrenders if cut off.
                    defeated = [defender, *support] if combat.territory_captured else (
                        [attacker] if combat.result in (BattleResult.DEFEAT, BattleResult.DECISIVE_DEFEAT) else []
                    )
                    for formation in defeated:
                        if not formation.total_troops:
                            continue
                        retreat = next((tid for tid in sorted(self.map_engine.get_neighbors(location))
                                        if (world_state.territories[tid].owner_id == formation.faction_id or
                                            self._are_allies(world_state, formation.faction_id, world_state.territories[tid].owner_id))), None)
                        formation.siege_target = ""
                        formation.garrison_troops = 0
                        if retreat:
                            formation.location = retreat
                        else:
                            remaining = self.military_engine._apply_casualties(formation, 1.0)
                            if formation is attacker:
                                losses = combat.attacker_casualties
                            elif formation is defender:
                                losses = combat.defender_casualties
                            else:
                                losses = combat.defender_support_casualties[formation.id]
                            for unit, count in remaining.items():
                                losses[unit] = losses.get(unit, 0) + count
                    battles.append(combat)

                    # Captures already affect public support in the conquest
                    # settlement below. A repelled assault affects it once here.
                    if not combat.territory_captured and combat.result in (BattleResult.DEFEAT, BattleResult.DECISIVE_DEFEAT):
                        winner = world_state.factions.get(defender.faction_id)
                        loser = world_state.factions.get(attacker.faction_id)
                        if winner:
                            winner.morale_actual = min(100, winner.morale_actual + 5)
                        if loser:
                            loser.morale_actual = max(0, loser.morale_actual - 5)

                    # ── Sync faction.strength_actual with actual army totals ──
                    # Previously strength_actual only increased (via recruit) but never
                    # decreased when troops died in battle — causing infinite phantom manpower.
                    for _army, _casualties in [
                        (attacker, combat.attacker_casualties),
                        (defender, combat.defender_casualties),
                        *((a, combat.defender_support_casualties[a.id]) for a in support),
                    ]:
                        fid = _army.faction_id
                        _f = world_state.factions.get(fid)
                        if _f:
                            total_lost = sum(_casualties.values())
                            _f.strength_actual = max(0, _f.strength_actual - total_lost)

                    # If territory captured, change ownership to attacker
                    if combat.territory_captured:
                        territory = world_state.territories.get(location)
                        if territory:
                            old_owner = territory.owner_id
                            territory.owner_id = attacker.faction_id
                            from ..world import sync_faction_territories

                            sync_faction_territories(world_state)
                            if attacker.faction_id in world_state.factions:
                                atk_faction = world_state.factions[attacker.faction_id]

                                # ── Defection mechanic: decisive victories can trigger
                                # nearby territories to surrender (historical: Qing bribery
                                # of Ming generals like Wu Sangui, Liu Liangzuo) ──
                                if combat.result == BattleResult.DECISIVE_VICTORY:
                                    atk_aggression = getattr(atk_faction, "aggression", 0.5)
                                    if atk_aggression > 0.6 and self._rng.random() < 0.25:
                                        # Find a neighboring territory owned by the defender
                                        # that is weakly defended
                                        for neighbor_id in self.map_engine.get_neighbors(location):
                                            nt = world_state.territories.get(neighbor_id)
                                            if nt and nt.owner_id == old_owner:
                                                # Check if this neighbor has no defending army
                                                has_garrison = any(
                                                    a.faction_id == old_owner and a.total_troops > 0
                                                    for a in world_state.armies.values()
                                                    if a.location == neighbor_id
                                                )
                                                if not has_garrison:
                                                    # Defection! Territory switches sides
                                                    nt.owner_id = attacker.faction_id
                                                    sync_faction_territories(world_state)
                                                    def_faction = world_state.factions.get(old_owner) if old_owner else None
                                                    if def_faction:
                                                        def_faction.morale_actual = max(
                                                            0, def_faction.morale_actual - 15
                                                        )
                                                    atk_faction.morale_actual = min(
                                                        100, atk_faction.morale_actual + 5
                                                    )
                                                    break  # One defection per decisive victory

                                # ── Victory looting: capturing a territory yields food + morale ──
                                # Historical: armies looted captured cities. But defenders
                                # sometimes practiced "scorched earth" (坚壁清野).
                                def_faction = (
                                    world_state.factions.get(old_owner) if old_owner else None
                                )
                                if self._rng.random() < 0.30:
                                    # Scorched earth: defender destroyed supplies before retreat
                                    loot_food = 0
                                else:
                                    loot_food = (
                                        min(max(0, def_faction.food), 5000, int(def_faction.food * 0.15) + 2000)
                                        if def_faction
                                        else 0
                                    )
                                atk_faction.food += loot_food
                                # Conquest momentum: consecutive victories build morale
                                conquest_bonus = getattr(atk_faction, "_conquest_streak", 0)
                                atk_faction._conquest_streak = conquest_bonus + 1
                                morale_gain = min(3 + conquest_bonus, 10)
                                atk_faction.morale_actual = min(
                                    100, atk_faction.morale_actual + morale_gain
                                )
                                if def_faction:
                                    def_faction.morale_actual = max(
                                        0, def_faction.morale_actual - 5
                                    )
                                    def_faction.food = max(0, def_faction.food - loot_food)
                                    def_faction._conquest_streak = 0  # Reset defender's streak
                                    # ── Morale collapse: extended demoralization triggers defection ──
                                    if (def_faction.morale_actual <= 0
                                        and self._rng.random() < 0.15 and len(def_faction.territories) > 1):
                                        # Find a border territory without garrison
                                        for tid in list(def_faction.territories):
                                            if tid == location:
                                                continue  # Not the one just captured
                                            has_garr = any(
                                                a.faction_id == old_owner and a.total_troops > 0
                                                for a in world_state.armies.values()
                                                if a.location == tid
                                            )
                                            if not has_garr and self._rng.random() < 0.5:
                                                # Territory defects to attacker
                                                t = world_state.territories.get(tid)
                                                if t:
                                                    t.owner_id = attacker.faction_id
                                                    sync_faction_territories(world_state)
                                                    atk_faction.morale_actual = min(100, atk_faction.morale_actual + 3)
                                                break

        return battles

    def _find_faction_army(
        self, faction_id: str, world_state: WorldState, prefer_border: bool = False
    ) -> Army | None:
        """Find an army belonging to a faction, optionally preferring border armies."""
        faction_armies = [
            a
            for a in world_state.armies.values()
            if a.faction_id == faction_id and a.total_troops > 0
        ]

        if not faction_armies:
            return None

        mobile_armies = [a for a in faction_armies if a.total_troops > a.stationed_garrison]
        if mobile_armies:
            return max(mobile_armies, key=lambda a: a.total_troops - a.stationed_garrison)
        if prefer_border:
            borders = self.map_engine.get_border_territories(faction_id)
            border_armies = [a for a in faction_armies if a.location in borders]
            if border_armies:
                return border_armies[0]

        return faction_armies[0]

    def _find_faction_army_at(
        self, faction_id: str, territory_id: str, world_state: WorldState
    ) -> Army | None:
        """Find an army belonging to a faction at a specific territory (no creation)."""
        for army in world_state.armies.values():
            if (
                army.faction_id == faction_id
                and army.location == territory_id
                and army.total_troops > 0
            ):
                return army
        return None

    def _find_or_create_army(
        self, faction_id: str, territory_id: str, world_state: WorldState
    ) -> Army:
        """Find an existing army in the territory or create a new one."""
        for army in world_state.armies.values():
            if army.faction_id == faction_id and army.location == territory_id:
                return army

        army_id = f"army_{faction_id}_{territory_id}"
        army = Army(
            id=army_id,
            faction_id=faction_id,
            location=territory_id,
            garrison_troops=0,
        )
        world_state.armies[army_id] = army
        return army

    def _advance_season(self, world_state: WorldState) -> None:
        """Advance to the next season."""
        seasons = [Season.SPRING, Season.SUMMER, Season.AUTUMN, Season.WINTER]
        idx = seasons.index(world_state.season)
        next_idx = (idx + 1) % 4
        world_state.season = seasons[next_idx]
        if next_idx == 0:
            world_state.year += 1
        world_state.turn_number += 1
