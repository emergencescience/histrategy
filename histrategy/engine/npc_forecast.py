"""One-quarter, actor-observable V2 planning without room or model side effects."""

from __future__ import annotations

import hashlib
import json
import random
from copy import deepcopy
from dataclasses import dataclass

from histrategy_engine import __version__ as engine_version
from histrategy_engine.actions import diplomacy_action, validate_v2_action_type
from histrategy_engine.economy import QuarterlyEngine
from histrategy_engine.policies import policy_catalog_for_faction, prepare_policies
from histrategy_engine.rules.interpreter import RuleInterpreter
from histrategy_engine.world import Army, ClimateEvent, Command, FactionState, UnitType, WorldState, WorldStateSnapshot

from histrategy.engine.scenario_loader import ScenarioLoader
from histrategy.engine.services import build_turn_controller
from histrategy.parser.intent import IntentParser


class ForecastClimate:
    """Common hypothetical weather for all candidates, independent of live seeds."""

    def __init__(self, drought_at=None):
        self.drought_at = drought_at

    def roll_all(self, territories, *_args):
        return {tid: ClimateEvent.DROUGHT if tid == self.drought_at else ClimateEvent.NORMAL for tid in territories}


def observation(ws: WorldState, actor: str) -> WorldState:
    """Copy the actor's situation and replace enemy private state with explicit estimates."""
    projected = deepcopy(ws)
    own = projected.factions[actor]
    own.territories = sorted(tid for tid, city in projected.territories.items() if city.owner_id == actor)
    projected.settled_faction_ids = [actor]
    projected.armies = {aid: army for aid, army in projected.armies.items() if army.faction_id == actor}
    # A faction can scout its own positions and adjacent strategic corridors.
    # Foreign armies beyond this front remain aggregate estimates.
    origins = set(own.territories) | {a.location for a in projected.armies.values() if a.total_troops}
    visible = origins | {neighbor for tid in origins if tid in ws.territories
                         for neighbor in ws.territories[tid].neighbors}
    projected.characters = {cid: char for cid, char in projected.characters.items() if char.faction_id == actor}
    opening = (ScenarioLoader(ws.scenario).load_initial_state() or {}).get("factions", {})
    if not isinstance(opening, dict):
        opening = {entry["id"]: entry for entry in opening if "id" in entry}
    for fid, faction in ws.factions.items():
        if fid == actor:
            continue
        cities = sorted(tid for tid, city in ws.territories.items() if city.owner_id == fid)
        initial = opening.get(fid, {})
        estimate = faction.strength_estimated or initial.get(
            "strength_actual", initial.get("strength", len(cities) * 5000)
        )
        estimated = max(0, int(estimate)) if faction.is_active else 0
        contacts = {}
        for army in ws.armies.values():
            if army.faction_id == fid and army.location in visible and army.total_troops:
                contacts.setdefault(army.location, []).append(army)
        observed = sum(a.total_troops for armies in contacts.values() for a in armies)
        hidden_cities = [city for city in cities if city not in visible]
        remaining = max(0, estimated - observed) if hidden_cities else 0
        estimated = observed + remaining
        projected.factions[fid] = FactionState(
            id=fid,
            name=faction.name,
            name_en=faction.name_en,
            ruler_id=faction.ruler_id,
            capital=faction.capital,
            territories=cities,
            is_active=faction.is_active,
            strength_actual=estimated,
            strength_estimated=estimated,
            morale_actual=faction.morale_estimated,
            treasury=0,
            food=0,
            allies=sorted(faction.allies),
            relations={actor: own.relations.get(fid, 0)},
        )
        for city, armies in sorted(contacts.items()):
            units = {}
            for army in armies:
                for unit, count in army.units.items():
                    units[unit] = units.get(unit, 0) + count
            aid = f"observed-{fid}-{city}"
            projected.armies[aid] = Army(
                aid, fid, city, units=units, morale=faction.morale_estimated,
                garrison_troops=sum(a.stationed_garrison for a in armies),
            )
        # Distribute only the unobserved remainder, preserving known concentrations.
        for index, city in enumerate(hidden_cities):
            amount = remaining // len(hidden_cities) + (index < remaining % len(hidden_cities))
            if amount:
                aid = f"estimated-{fid}-{city}"
                projected.armies[aid] = Army(
                    aid, fid, city, units={UnitType.INFANTRY: amount},
                    morale=faction.morale_estimated, garrison_troops=amount,
                )
        for city in cities:
            territory = projected.territories[city]
            territory.siege_food = 0
    return projected


def rules_version(scenario):
    rules = RuleInterpreter(scenario=scenario).rules
    fingerprint = hashlib.sha256(json.dumps(rules, sort_keys=True, default=str).encode()).hexdigest()[:16]
    return f"{engine_version}:{fingerprint}"


def observation_hash(ws: WorldState, actor: str) -> str:
    projected = observation(ws, actor)
    # Project only facts relevant to planning; private narrative/history is excluded.
    data = WorldStateSnapshot.from_world_state(projected).to_dict()
    payload = {
        key: data.get(key)
        for key in (
            "scenario",
            "year",
            "season",
            "turn_number",
            "resource_units",
            "factions",
            "armies",
            "territories",
            "characters",
            "pending_regional_submissions",
        )
    }
    payload["rules_version"] = rules_version(ws.scenario)
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


def normalize_v2_orders(ws, actor, commands, *, parser=None, catalog=None):
    """Normalize unambiguous old names, then check scenario IDs and ownership."""
    normalized = []
    rejected = []
    for command in commands:
        if isinstance(command, Command):
            order = {"type": command.type, "params": deepcopy(command.params)}
        else:
            order = deepcopy(command.to_dict() if hasattr(command, "to_dict") else command)
        if not isinstance(order, dict) or not isinstance(order.get("params"), dict):
            rejected.append("invalid_command")
            continue
        kind, params = order.get("type"), order["params"]
        if kind == "diplomacy":
            kind = "negotiate"
        if kind == "wait":
            kind = "rest"
        if kind == "negotiate":
            params["action"] = diplomacy_action(params)
            target = params.get("target_faction")
            if (
                not isinstance(target, str)
                or target == actor
                or target not in ws.factions
                or not ws.factions[target].is_active
            ):
                rejected.append("invalid_diplomatic_target")
                continue
        reason = validate_v2_action_type(kind, params)
        if reason:
            rejected.append(f"{kind}: {reason}")
            continue
        normalized.append({"type": kind, "params": params, "faction_id": actor})
    parser = parser or IntentParser(None, scenario=ws.scenario)
    validated = parser.revalidate(normalized, actor, ws, catalog=catalog)
    rejected.extend(getattr(parser, "_validation_warnings", []))
    if len(validated) != len(normalized):
        rejected.append("orders_removed_during_validation")
    return validated, rejected


@dataclass
class Candidate:
    id: str
    title: str
    commands: list[dict]
    forecasts: dict
    eligible: bool
    reasons: list[str]
    score: float = 0.0
    rollout: dict | None = None

    def packet(self):
        return {
            "id": self.id,
            "strategy": self.title,
            "orders": self.commands,
            "forecast": self.forecasts,
            "eligible": self.eligible,
            "reasons": self.reasons,
            "score": round(self.score, 3),
            **({"rollout": self.rollout} if self.rollout is not None else {}),
        }


class NPCForecast:
    """Compare a small set of candidate orders through the same V2 domain engines."""

    def __init__(self, ws: WorldState, actor: str):
        self.actor = actor
        self.world = observation(ws, actor)
        self.state_hash = observation_hash(ws, actor)
        self.rules = RuleInterpreter(scenario=ws.scenario)
        self.scenario = ws.scenario
        self.penalties = QuarterlyEngine(scenario=self.scenario)
        self.parser = IntentParser(None, scenario=self.scenario)
        self.catalog = self.parser._catalog_for(self.world)
        own = self.world.factions[actor]
        self.drought_at = own.capital if own.capital in own.territories else next(iter(sorted(own.territories)), None)
        self.seed = int(self.state_hash[:16], 16)
        self.candidates: list[Candidate] = []
        self.horizon = 1

    def _run(self, orders, drought=False):
        _, metrics = self.simulate(self.world, orders, drought=drought)
        return metrics

    def simulate(self, snapshot, orders, *, opponent_orders=(), drought=False, depth=0):
        """Advance an independent projected state and return its actual quarter receipt metrics."""
        world = deepcopy(snapshot)
        controller = build_turn_controller(
            self.rules,
            rng=random.Random(self.seed + depth),
            climate_system=ForecastClimate(self.drought_at if drought else None),
            trace_reconciliation=False,
        )
        commands = [Command(type=o["type"], params=deepcopy(o["params"]), faction_id=self.actor) for o in orders]
        commands.extend(Command(type=o["type"], params=deepcopy(o["params"]), faction_id=o["faction_id"])
                        for o in opponent_orders)
        before = world.factions[self.actor]
        original = (before.treasury, before.food, before.strength_actual)
        original_cities = set(before.territories)
        result = controller.execute_turn(world, commands, year=world.year, turn_number=world.turn_number)
        self.penalties.execute_treasury_penalties(world, result, apply_to_player=True)
        faction = world.factions[self.actor]
        ledger = result.resource_changes.get(self.actor, {})
        own_outcomes = [o for o in result.command_outcomes if o.get("faction") == self.actor]
        policy_events = [e for e in result.policy_events if e.get("faction_id") == self.actor and e.get("action")]
        rejected = [o.get("reason", "rejected") for o in own_outcomes + policy_events if o.get("status") == "rejected"]
        return world, {
            "treasury": round(faction.treasury, 2),
            "treasury_delta": round(faction.treasury - original[0], 2),
            "food": faction.food,
            "food_delta": faction.food - original[1],
            "troops": faction.strength_actual,
            "troop_delta": faction.strength_actual - original[2],
            "public_support": faction.morale_actual,
            "tax_revenue": ledger.get("tax_revenue", 0),
            "recurring_treasury_due": ledger.get("recurring_treasury_paid", 0)
            + ledger.get("recurring_treasury_unpaid", 0),
            "treasury_unpaid": ledger.get("recurring_treasury_unpaid", 0),
            "food_unmet": ledger.get("food_unmet", 0),
            "food_demand": ledger.get("food_demand", 0),
            "treasury_spent": ledger.get("treasury_spent", 0),
            "cities_gained": sorted(set(faction.territories) - original_cities),
            "cities_lost": sorted(original_cities - set(faction.territories)),
            "outcomes": [
                {
                    k: o[k]
                    for k in (
                        "action",
                        "status",
                        "reason",
                        "amount",
                        "to",
                        "treasury_delta",
                        "food_delta",
                        "march_troops_lost",
                        "travel_days",
                        "march_food_spent",
                        "requested_destination",
                        "path",
                        "pending_reclamation_hectares",
                        "pending_fortification",
                    )
                    if k in o
                }
                for o in own_outcomes
            ],
            "policies": [
                {k: e[k] for k in ("policy_id", "status", "reason", "treasury_delta") if k in e} for e in policy_events
            ],
            "battles": [
                {
                    "location": b.location,
                    "result": b.result.value,
                    "attacker": b.attacker_id,
                    "defender": b.defender_id,
                    "own_losses": sum(
                        (b.attacker_casualties if b.attacker_id == self.actor else b.defender_casualties).values()
                    ),
                }
                for b in result.battles
                if self.actor in (b.attacker_id, b.defender_id)
            ],
            "rejected": rejected,
        }

    @staticmethod
    def budget_reasons(metrics, base):
        reasons = []
        if metrics["food_unmet"] > base["food_unmet"] or metrics["treasury_unpaid"] > base["treasury_unpaid"]:
            reasons.append("increased_resource_shortfall")
        if metrics["treasury"] < 2 * metrics["recurring_treasury_due"] and metrics["treasury"] < base["treasury"]:
            reasons.append("inadequate_treasury_reserve")
        if metrics["food"] < metrics["food_demand"] and metrics["food"] < base["food"]:
            reasons.append("inadequate_food_reserve")
        return reasons

    def normalize(self, world, orders):
        return normalize_v2_orders(world, self.actor, orders, parser=self.parser, catalog=self.catalog)

    def evaluate(self, cid, title, orders, baseline=None):
        commands, errors = self.normalize(self.world, orders)
        forecasts = {name: self._run(commands, drought=(name == "adverse")) for name in ("normal", "adverse")}
        reasons = list(errors)
        for name, metrics in forecasts.items():
            reasons.extend(f"{name}: {reason}" for reason in metrics["rejected"])
            if baseline:
                reasons.extend(f"{name}: {reason}" for reason in self.budget_reasons(metrics, baseline.forecasts[name]))
        candidate = Candidate(cid, title, commands, forecasts, not reasons, sorted(set(reasons)))
        if baseline:
            own = self.world.factions[self.actor]
            base, result = baseline.forecasts["normal"], forecasts["normal"]
            candidate.score = (
                (result["treasury"] - base["treasury"]) / max(1, result["recurring_treasury_due"])
                + (result["food"] - base["food"]) / max(1, result["food_demand"])
                + (result["troops"] - base["troops"]) / max(1, own.strength_actual)
                + (result["public_support"] - base["public_support"]) / 100
                + len(result["cities_gained"]) * own.aggression * 2
                - len(result["cities_lost"]) * 3
            )
            if any(o["type"] == "move" for o in commands):
                candidate.score += own.aggression * 0.35
            if any(o["type"] == "negotiate" for o in commands):
                candidate.score += own.diplomacy * 0.25
        return candidate

    def _orders(self, baseline_metrics, world=None):
        world, actor = world if world is not None else self.world, self.actor
        own = world.factions[actor]
        cities = [tid for tid in sorted(world.territories) if world.territories[tid].owner_id == actor]
        city = own.capital if own.capital in cities else next(iter(cities), "")

        def order(kind, **params):
            return {"type": kind, "params": params}

        hostile_expeditions = sorted({
            army.location for army in world.armies.values()
            if army.faction_id == actor and army.total_troops > 0 and army.location in world.territories
            and world.territories[army.location].owner_id not in {actor, *own.allies}
        })
        if hostile_expeditions:
            yield "Recall hostile expeditions", [order("withdraw", source_territory=tid) for tid in hostile_expeditions]

        policy_world = deepcopy(world)
        prepare_policies(policy_world, [], world.turn_number)
        policies = {p["id"]: p for p in policy_catalog_for_faction(policy_world, actor, self.scenario)}
        metrics = baseline_metrics
        if metrics["treasury"] < 2 * metrics["recurring_treasury_due"] and own.strength_actual >= 2000:
            yield "Reduce military payroll", [order("disband", amount=max(1, own.strength_actual // 20))]
        for pid in ("trade_monopoly", "emergency_taxation"):
            policy = policies.get(pid)
            if policy and not policy["enactment_blocker"]:
                yield "Increase recurring fiscal income", [order("enact_policy", policy_id=pid)]
                break
        for pid in ("agricultural_settlement", "irrigation"):
            policy = policies.get(pid)
            if policy and not policy["enactment_blocker"]:
                yield "Invest in agriculture", [order("enact_policy", policy_id=pid)]
                break
        relief = policies.get("tax_relief")
        if relief and not relief["enactment_blocker"]:
            yield "Ease taxation and improve public support", [order("enact_policy", policy_id="tax_relief")]
        if city:
            territory = world.territories[city]
            focus = "reclamation" if territory.cultivated_hectares is not None else "agriculture"
            yield "Increase productive capacity", [order("develop", territory=city, focus=focus)]
        frontier = []
        for source in cities:
            for target in sorted(world.territories[source].neighbors):
                other = world.territories.get(target)
                if other and other.owner_id and other.owner_id != actor and other.owner_id not in own.allies:
                    frontier.append((own.relations.get(other.owner_id, 0), source, target, other.owner_id))
        frontier.sort()
        if frontier:
            _, source, target, enemy = frontier[0]
            yield "Strengthen the threatened frontier", [order("develop", territory=source, focus="fortification")]
            available = {}
            for army in world.armies.values():
                if army.faction_id == actor:
                    available[army.location] = (
                        available.get(army.location, 0) + army.total_troops - army.stationed_garrison
                    )
            reserves = sorted(
                ((count, tid) for tid, count in available.items() if tid != source and count > 0), reverse=True
            )
            if reserves:
                count, origin = reserves[0]
                yield (
                    "Concentrate mobile troops on the frontier",
                    [order("move", source_territory=origin, destination=source, amount=count, unit_type="all")],
                )
            defenders = sum(
                a.total_troops for a in world.armies.values() if a.location == target and (a.faction_id == enemy or
                    a.faction_id in world.factions[enemy].allies and a.faction_id not in own.allies)
            )
            if available.get(source, 0) > max(100, defenders * 1.5) and own.relations.get(enemy, 0) < -30:
                yield (
                    "Exploit an estimated weak hostile position",
                    [
                        order(
                            "attack",
                            source_territory=source,
                            target_territory=target,
                            amount=available[source],
                            unit_type="all",
                        )
                    ],
                )
            pressure = self.rules.get_constant("regional_diplomacy", {}).get("pressure", {})
            if pressure.get("candidate") == actor:
                pressure_frontier = [(src, dst) for _, src, dst, fid in frontier
                                     if fid == self.rules.get_constant("regional_diplomacy")["observer"]
                                     and dst in pressure["territories"]]
                if pressure_frontier:
                    src, dst = max(pressure_frontier, key=lambda pair: (available.get(pair[0], 0), pair))
                    mobile = available.get(src, 0)
                    if mobile >= pressure["minimum_troops"]:
                        yield ("Seek regional submission through military pressure",
                               [order("attack", source_territory=src, target_territory=dst,
                                      amount=mobile, unit_type="all")])
                    elif reserves and src != source:
                        count, origin = reserves[0]
                        if origin != src:
                            yield ("Concentrate mobile troops on the frontier",
                                   [order("move", source_territory=origin, destination=src,
                                          amount=count, unit_type="all")])
            friendly = next((fid for _, _, _, fid in reversed(frontier) if own.relations.get(fid, 0) >= 0), None)
            if friendly:
                yield (
                    "Seek a mutually acceptable alliance",
                    [order("negotiate", target_faction=friendly, action="form_alliance")],
                )
        if self.rules.get_constant("regional_diplomacy", {}) and own.allies:
            # A mobile force can defend the allied corridor facing a common enemy.
            mobile = {a.location: a.total_troops - a.stationed_garrison for a in world.armies.values()
                      if a.faction_id == actor and a.total_troops > a.stationed_garrison}
            allied_fronts = [(src, dst) for src, count in mobile.items() if count > 0
                             for dst in world.territories[src].neighbors
                             if world.territories[dst].owner_id in own.allies
                             and any(own.relations.get(world.territories[n].owner_id, 0) < -20
                                     for n in world.territories[dst].neighbors)]
            if allied_fronts:
                src, dst = max(allied_fronts, key=lambda pair: (mobile[pair[0]], pair))
                yield ("Reinforce an allied frontier against a common enemy",
                       [order("move", source_territory=src, destination=dst,
                              amount=mobile[src], unit_type="all")])
        for observer, pending in world.pending_regional_submissions.items():
            if pending.get("target") == actor and observer in world.factions:
                yield ("Negotiate regional incorporation",
                       [order("negotiate", target_faction=observer, action="improve_relations")])
        if city and own.population > own.strength_actual * 5:
            amount = min(1000, int(own.population * 0.01))
            if amount:
                yield "Limited mobilization", [order("conscript", amount=amount, territory=city)]

    def build(self):
        baseline = self.evaluate("hold", "Continue current policies and rest", [])
        self.candidates = [baseline]
        seen = {json.dumps([], sort_keys=True)}
        for title, orders in self._orders(baseline.forecasts["normal"]):
            key = json.dumps(orders, sort_keys=True)
            if key in seen:
                continue
            seen.add(key)
            self.candidates.append(self.evaluate(f"plan_{len(self.candidates)}", title, orders, baseline))
            if len(self.candidates) >= 9:
                break
        return self

    @property
    def eligible(self):
        return [c for c in self.candidates if c.eligible or c.id == "hold"]

    def select(self, candidate_id=None):
        return next((c for c in self.eligible if c.id == candidate_id), max(self.eligible, key=lambda c: c.score))

    def compact_prompt(self, language: str) -> str:
        """Summarize the existing forecasts without changing scores or eligibility."""
        lines = [
            f"\n{self.horizon}-quarter conditional forecasts, not settled events.",
            "Figures use the actor's stated resource units. Larger score is better.",
            "Worst shortages cover every modeled scenario and quarter; possible city changes are unions.",
        ]
        for candidate in self.eligible:
            if candidate.rollout:
                paths = list(candidate.rollout["scenarios"].values())
                followups = candidate.rollout["followups"]
            else:
                paths = [[result] for result in candidate.forecasts.values()]
                followups = []
            ends = [path[-1] for path in paths]
            quarters = [quarter for path in paths for quarter in path]
            ranges = ", ".join(
                f"{metric}={min(row[metric] for row in ends)}..{max(row[metric] for row in ends)}"
                for metric in ("treasury", "food", "troops", "public_support")
            )
            worst_food = max(row["food_unmet"] for row in quarters)
            worst_treasury = max(row["treasury_unpaid"] for row in quarters)
            gains = sorted({city for row in quarters for city in row["cities_gained"]})
            losses = sorted({city for row in quarters for city in row["cities_lost"]})
            title = candidate_strategy_label(candidate.title, language)
            orders = json.dumps(candidate.commands, ensure_ascii=False, separators=(",", ":"))
            lines.extend([
                f"- {candidate.id} | {title} | score={candidate.score:.3f} | first-quarter orders: {orders}",
                f"  Terminal ranges: {ranges}. Worst unpaid treasury={worst_treasury}; "
                f"worst unmet food={worst_food}. Possible cities gained={gains}; lost={losses}.",
            ])
            if candidate.reasons:
                lines.append("  Warnings: " + "; ".join(candidate.reasons))
            if followups:
                lines.append("  Conditional followups: " + "; ".join(
                    f"Q+{step['quarter_offset']} {candidate_strategy_label(step['strategy'], language)} "
                    + json.dumps(step["orders"], ensure_ascii=False, separators=(",", ":"))
                    for step in followups
                ))
        return "\n".join(lines)

    def prompt(self):
        packet = {
            "schema_version": 1,
            "horizon_quarters": 1,
            "scenario": self.scenario,
            "state_hash": self.state_hash,
            "rules_version": rules_version(self.scenario),
            "resource_units": self.world.resource_units,
            "assumptions": [
                "Opponents hold. Frontline sightings retain local forces and alliances; unseen forces are estimated.",
                "Normal weather versus one hypothetical drought; actual future weather is unknown.",
            ],
            "candidates": [c.packet() for c in self.candidates],
        }
        return "\nOne-quarter V2 forecast (conditional estimates computed by the engine):\n" + json.dumps(
            packet, ensure_ascii=False, separators=(",", ":")
        )


def candidate_strategy_label(title, language):
    if language != "zh":
        return title
    titles = {
        "Continue current policies and rest": "维持现行政策，休养生息",
        "Reduce military payroll": "适度裁军以减轻军费",
        "Recall hostile expeditions": "撤回深入敌境的部队",
        "Increase recurring fiscal income": "改善持续财政收入",
        "Invest in agriculture": "发展农业",
        "Ease taxation and improve public support": "减轻税负，改善民心",
        "Increase productive capacity": "扩大生产能力",
        "Strengthen the threatened frontier": "加固前线城防",
        "Concentrate mobile troops on the frontier": "向前线集结机动兵力",
        "Exploit an estimated weak hostile position": "进攻据估计较薄弱的敌方阵地",
        "Seek a mutually acceptable alliance": "寻求联盟",
        "Seek regional submission through military pressure": "进军争取地方归附",
        "Negotiate regional incorporation": "协商接管归附地区",
        "Reinforce an allied frontier against a common enemy": "驰援盟友共同防御",
        "Limited mobilization": "适度扩军",
    }
    return titles.get(title, title)


def candidate_decision(candidate, language):
    prefix = ("按多季度预演选择：" if candidate.rollout else "按本季度预演选择：") if language == "zh" else (
        "Multi-quarter forecast: " if candidate.rollout else "One-quarter forecast: "
    )
    return prefix + candidate_strategy_label(candidate.title, language)


def validate_cached_orders(ws, actor, orders):
    """Apply the same execution and cash-flow checks to old Q0 plans and heuristics."""
    planner = NPCForecast(ws, actor)
    baseline = planner.evaluate("hold", "Continue current policies and rest", [])
    reviewed = planner.evaluate("cached", "Cached orders", orders, baseline)
    # A previously prefetched assault can become suicidal when a visible army reinforces the target.
    doomed = any(battle.get("attacker") == actor and battle.get("result") == "decisive_defeat"
                 for battle in reviewed.forecasts["normal"]["battles"])
    return reviewed if reviewed.eligible and not doomed else planner.build().select()
