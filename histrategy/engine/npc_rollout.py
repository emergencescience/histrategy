"""Bounded, actor-observable multi-quarter strategy search for the V2 engine."""

from __future__ import annotations

import json
import os
from copy import deepcopy
from dataclasses import dataclass

from histrategy_engine.world import WorldState

from histrategy.engine.npc_forecast import NPCForecast, rules_version
from histrategy.engine.scenario_loader import ScenarioLoader

DEFAULT_HORIZON = 2
BEAM_WIDTH = 3
RESPONSES = ("hold", "mobilize", "develop")
WEATHERS = ("normal", "adverse")
TRAJECTORY_COLUMNS = (
    "treasury",
    "food",
    "troops",
    "public_support",
    "treasury_unpaid",
    "food_unmet",
    "cities_gained",
    "cities_lost",
    "rejected",
)


def configured_horizon():
    """A value of 1 retains the P1 planner for comparison or a tight latency budget."""
    try:
        return max(1, min(4, int(os.environ.get("HISTRATEGY_NPC_FORECAST_HORIZON", DEFAULT_HORIZON))))
    except ValueError:
        return DEFAULT_HORIZON


def build_strategy_planner(world, actor, *, horizon=None):
    horizon = configured_horizon() if horizon is None else horizon
    if horizon == 1:
        return NPCForecast(world, actor).build()
    return RollingNPCForecast(world, actor, horizon=horizon).build()


@dataclass
class SearchPath:
    world: WorldState
    orders: list[list[dict]]
    titles: list[str]
    metrics: list[dict]
    value: float


class RollingNPCForecast(NPCForecast):
    """Search future own orders under a common reference, then stress-test each sequence."""

    def __init__(self, world, actor, *, horizon=DEFAULT_HORIZON):
        super().__init__(world, actor)
        if not 2 <= horizon <= 4:
            raise ValueError("Rollout horizon must be two to four quarters")
        self.horizon = horizon
        self.rival = self._select_rival()
        self.initial = self._initial_projection()
        self.baselines = {}
        self.baseline_first = {}

    def _select_rival(self):
        own = self.world.factions[self.actor]
        neighbors = {
            other.owner_id
            for city in self.world.territories.values()
            if city.owner_id == self.actor
            for tid in city.neighbors
            if (other := self.world.territories.get(tid))
            and other.owner_id in self.world.factions
            and other.owner_id != self.actor
            and other.owner_id not in own.allies
        }
        active = [fid for fid in neighbors if self.world.factions[fid].is_active]
        return min(
            active,
            key=lambda fid: (own.relations.get(fid, 0), -self.world.factions[fid].strength_estimated, fid),
            default=None,
        )

    def _initial_projection(self):
        """Give only the modeled rival declared scenario-opening resources, never live private balances."""
        world = deepcopy(self.world)
        if self.rival is None:
            return world
        faction = world.factions[self.rival]
        opening = (ScenarioLoader(world.scenario).load_initial_state() or {}).get("factions", {})
        if isinstance(opening, list):
            opening = {entry["id"]: entry for entry in opening if "id" in entry}
        # Known coalition partners may provide a reinforcing expedition in the stress case.
        # Use public opening balances for them too, while keeping their economy outside settlement.
        coalition = {self.rival, *faction.allies} - {self.actor, *world.factions[self.actor].allies}
        for fid in sorted(coalition):
            if fid not in world.factions:
                continue
            member = world.factions[fid]
            data = opening.get(fid, {})
            share = len(member.territories) / max(1, len(data.get("territories", [])))
            member.treasury = max(0, int(data.get("treasury", 0) * share))
            member.food = max(0, int(data.get("food", 0) * share))
            member.tax_rate = data.get("tax_rate", member.tax_rate)
            member.morale_baseline = member.morale_actual
            member.baseline_tax_rate = member.tax_rate
            member.population_floor = data.get("population", 0) or 0
            member.tech_levels = deepcopy(data.get("tech_levels", {}))
        world.settled_faction_ids = [self.actor, self.rival]
        return world

    def _opponent_orders(self, world, response):
        if response == "hold" or self.rival is None:
            return []
        rival = world.factions[self.rival]
        actor = world.factions[self.actor]
        if not rival.is_active or self.actor in rival.allies or self.rival in actor.allies:
            return []
        cities = sorted(tid for tid, city in world.territories.items() if city.owner_id == self.rival)
        if not cities:
            return []

        def order(kind, **params):
            return [{"type": kind, "params": params, "faction_id": self.rival}]

        if response == "develop":
            city = rival.capital if rival.capital in cities else cities[0]
            focus = "reclamation" if world.territories[city].cultivated_hectares is not None else "agriculture"
            return order("develop", territory=city, focus=focus)

        # Aggregate local estimates, leaving half the source force as a defensive reserve.
        strengths = {}
        for army in world.armies.values():
            if army.faction_id == self.rival:
                strengths[army.location] = strengths.get(army.location, 0) + army.total_troops
        defended = {self.actor}
        if self.rules.get_constant("regional_diplomacy", {}):
            defended.update(actor.allies)
        fronts = sorted(
            (source, target)
            for source in cities
            for target in world.territories[source].neighbors
            if target in world.territories and world.territories[target].owner_id in defended
        )
        if not fronts:
            return []
        source, target = max(fronts, key=lambda pair: (strengths.get(pair[0], 0), pair))
        defenders = sum(
            a.total_troops for a in world.armies.values() if a.faction_id in defended and a.location == target
        )
        available = strengths.get(source, 0) // 2
        if available > max(100, defenders * 1.25) and actor.relations.get(self.rival, 0) < 0:
            return order("attack", source_territory=source, target_territory=target, amount=available, unit_type="all")
        reserves = [(count // 2, tid) for tid, count in strengths.items() if tid in cities and tid != source]
        amount, origin = max(reserves, default=(0, ""))
        if amount:
            return order("move", source_territory=origin, destination=source, amount=amount, unit_type="all")
        return []

    def _allied_reinforcement(self, world, orders):
        """Stress-test one nearby, politically eligible relief army if the actor attacks."""
        if not self.rules.get_constant("regional_diplomacy", {}).get("coalition_defense"):
            return []
        for order in orders:
            if order["type"] != "attack":
                continue
            destination = order["params"].get("target_territory")
            city = world.territories.get(destination)
            if not city or city.owner_id not in world.factions:
                continue
            allies = set(world.factions[city.owner_id].allies) - {self.actor, *world.factions[self.actor].allies}
            forces = {}
            for army in world.armies.values():
                if (army.faction_id in allies and army.location in city.neighbors
                        and world.territories[army.location].owner_id == army.faction_id):
                    key = (army.faction_id, army.location)
                    forces[key] = forces.get(key, 0) + army.total_troops
            if forces:
                (fid, origin), count = max(forces.items(), key=lambda item: (item[1], item[0]))
                if count >= 200:
                    return [{"type": "move", "faction_id": fid,
                             "params": {"source_territory": origin, "destination": destination,
                                        "amount": count // 2, "unit_type": "all"}}]
        return []

    def _advance(self, world, orders, response, weather, depth):
        if not world.factions[self.actor].is_active:
            orders = []
        commands, errors = self.normalize(world, orders)
        opponent = self._opponent_orders(world, response)
        if response == "mobilize":
            opponent.extend(self._allied_reinforcement(world, commands))
        next_world, metrics = self.simulate(
            world,
            commands,
            opponent_orders=opponent,
            drought=weather == "adverse" and depth == 0,
            depth=depth,
        )
        metrics["rejected"] = errors + metrics["rejected"]
        return next_world, metrics

    def _utility(self, world, metrics):
        """Dimensionless survival/resource utility with cumulative shortage and rejection penalties."""
        actor = world.factions[self.actor]
        opening = self.world.factions[self.actor]
        last = metrics[-1]
        treasury_scale = max(1, last["recurring_treasury_due"], opening.treasury / 4)
        food_scale = max(1, last["food_demand"], opening.food / 4)
        treasury = (actor.treasury - opening.treasury) / treasury_scale
        food = (actor.food - opening.food) / food_scale
        troops = (actor.strength_actual - opening.strength_actual) / max(1, opening.strength_actual)
        support = (actor.morale_actual - opening.morale_actual) / 100
        owned = set(actor.territories)
        opening_owned = set(opening.territories)
        territory = len(owned - opening_owned) * (1 + opening.aggression) - 3 * len(opening_owned - owned)
        core_loss = 5 if opening.capital in opening_owned and opening.capital not in owned else 0
        if self.rules.get_constant("regional_diplomacy", {}):
            for ally in opening.allies:
                if ally in world.factions and ally in self.world.factions:
                    lost = set(self.world.factions[ally].territories) - set(world.factions[ally].territories)
                    territory -= 2 * len(lost)

        deficits = sum(
            m["treasury_unpaid"] / max(1, m["recurring_treasury_due"]) + m["food_unmet"] / max(1, m["food_demand"])
            for m in metrics
        )
        rejected = sum(len(m["rejected"]) for m in metrics)
        return (
            treasury
            + food
            + troops
            + support
            + territory
            - core_loss
            - 3 * deficits
            - rejected
            - (20 if not actor.is_active else 0)
        )

    def _followups(self, path, title):
        """Limit each expansion to three strategically distinct continuations."""
        hold = ("Continue current policies and rest", [])
        if not path.world.factions[self.actor].is_active:
            return [hold]
        alternatives = list(self._orders(path.metrics[-1], world=path.world))
        military = {
            "Concentrate mobile troops on the frontier",
            "Exploit an estimated weak hostile position",
            "Strengthen the threatened frontier",
            "Recall hostile expeditions",
            "Seek regional submission through military pressure",
            "Negotiate regional incorporation",
            "Reinforce an allied frontier against a common enemy",
        }
        # An investment or deployment should be allowed to mature; test the next
        # matching action and one other alternative against the passive continuation.
        alternatives.sort(
            key=lambda item: (
                0
                if item[0] == "Exploit an estimated weak hostile position" and title in military
                else 1
                if item[0] == title
                else 2
                if item[0] == "Increase recurring fiscal income"
                else 3
                if item[0] in military and title in military
                else 4,
                item[0],
            )
        )
        return [hold, *alternatives[: BEAM_WIDTH - 1]]

    def _search(self, candidate):
        world, first = self._advance(self.initial, candidate.commands, "hold", "normal", 0)
        initial = SearchPath(world, [candidate.commands], [candidate.title], [first], self._utility(world, [first]))
        paths = [initial]
        for depth in range(1, self.horizon):
            expanded = []
            for path in paths:
                options = self._followups(path, candidate.title)
                passive = None
                for title, orders in options:
                    world, metrics = self._advance(path.world, orders, "hold", "normal", depth)
                    if passive is None:
                        passive = metrics
                    elif self.budget_reasons(metrics, passive):
                        continue
                    history = [*path.metrics, metrics]
                    if metrics["rejected"]:
                        continue
                    expanded.append(
                        SearchPath(
                            world, [*path.orders, orders], [*path.titles, title], history, self._utility(world, history)
                        )
                    )
            # Continuing without orders remains a valid baseline even when the faction collapses.
            if not expanded:
                break
            paths = sorted(expanded, key=lambda node: node.value, reverse=True)[:BEAM_WIDTH]
        return paths[0]

    def _replay(self, sequence, response, weather):
        world = self.initial
        history = []
        for depth, orders in enumerate(sequence):
            world, metrics = self._advance(world, orders, response, weather, depth)
            history.append(metrics)
        return world, history

    @staticmethod
    def _compact(metrics):
        return {key: metrics[key] for key in TRAJECTORY_COLUMNS}

    def _stress_test(self, candidate, path):
        sequence = path.orders + [[] for _ in range(self.horizon - len(path.orders))]
        cases = {}
        values = []
        for response in RESPONSES:
            for weather in WEATHERS:
                key = f"{response}/{weather}"
                if response == "hold" and weather == "normal" and len(path.metrics) == self.horizon:
                    world, metrics = path.world, path.metrics
                else:
                    world, metrics = self._replay(sequence, response, weather)
                delta = self._utility(world, metrics) - self.baselines[key]
                values.append(delta)
                cases[key] = [self._compact(m) for m in metrics]
                reasons = [*metrics[0]["rejected"], *self.budget_reasons(metrics[0], self.baseline_first[key])]
                if reasons:
                    candidate.reasons.extend(f"{key}: {reason}" for reason in reasons)
                    candidate.eligible = False
        mean, worst = sum(values) / len(values), min(values)
        caution = self.world.factions[self.actor].caution
        candidate.score = (1 - caution) * mean + caution * worst
        endings = [quarters[-1] for quarters in cases.values()]
        candidate.rollout = {
            "followups": [
                {"quarter_offset": index, "strategy": title, "orders": orders}
                for index, (title, orders) in enumerate(zip(path.titles[1:], sequence[1:], strict=False), 1)
            ],
            "scenarios": cases,
            "terminal_range": {
                key: [min(m[key] for m in endings), max(m[key] for m in endings)]
                for key in ("treasury", "food", "troops", "public_support")
            },
            "relative_utility": {"mean": round(mean, 3), "worst": round(worst, 3)},
        }

    def build(self):
        super().build()
        for response in RESPONSES:
            for weather in WEATHERS:
                world, metrics = self._replay([[] for _ in range(self.horizon)], response, weather)
                key = f"{response}/{weather}"
                self.baselines[key] = self._utility(world, metrics)
                self.baseline_first[key] = metrics[0]
        for candidate in self.eligible:
            path = self._search(candidate)
            self._stress_test(candidate, path)
        return self

    def prompt(self):
        # Shared columns keep six trajectories per candidate compact and readable by the model.
        columns = TRAJECTORY_COLUMNS
        candidates = []
        for candidate in self.candidates:
            packet = candidate.packet()
            if candidate.rollout:
                # Forecast trajectories already include stocks and shortages; keep the
                # original one-quarter executor receipts only for explaining feasibility.
                packet["forecast"] = {
                    name: {
                        key: metrics[key]
                        for key in (
                            "outcomes",
                            "policies",
                            "battles",
                            "tax_revenue",
                            "recurring_treasury_due",
                            "food_demand",
                            "treasury_spent",
                        )
                    }
                    for name, metrics in candidate.forecasts.items()
                }
                if packet["forecast"]["normal"] == packet["forecast"]["adverse"]:
                    packet["forecast"].pop("adverse")
                groups = {}
                for case, quarters in candidate.rollout["scenarios"].items():
                    rows = [[quarter[key] for key in columns] for quarter in quarters]
                    key = json.dumps(rows, ensure_ascii=False, separators=(",", ":"))
                    group = groups.setdefault(key, {"cases": [], "quarters": rows})
                    group["cases"].append(case)
                packet["rollout"] = {**candidate.rollout, "scenarios": list(groups.values())}
            candidates.append(packet)
        packet = {
            "schema_version": 2,
            "horizon_quarters": self.horizon,
            "beam_width": BEAM_WIDTH,
            "trajectory_columns": columns,
            "scenario": self.scenario,
            "state_hash": self.state_hash,
            "rules_version": rules_version(self.scenario),
            "resource_units": self.world.resource_units,
            "modeled_rival": self.rival,
            "assumptions": [
                "Frontline forces and alliances are visible; unseen forces use public estimates.",
                "Rival food/treasury are public scenario opening estimates scaled by owned cities.",
                "Rival holds, mobilizes/attacks or develops; mobilization may include nearby allied relief.",
                "Normal weather versus a hypothetical first-quarter drought at the actor's capital.",
                "Trajectory rows are ordered quarters; cells use trajectory_columns. Identical cases share rows.",
                "First-quarter screening receipts are shown separately; adverse is omitted when identical.",
                "Future followups are hypothetical, and are re-planned from the actual settlement next quarter.",
                "Utility is measured against no new orders in each scenario; caution weights the worst result.",
                "Candidates without a rollout failed initial screening and have only preliminary scores.",
            ],
            "candidates": candidates,
        }
        return "\nMulti-quarter V2 forecast (conditional estimates computed by the engine):\n" + json.dumps(
            packet, ensure_ascii=False, separators=(",", ":")
        )
