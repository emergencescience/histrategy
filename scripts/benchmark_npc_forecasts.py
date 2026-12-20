"""Compare V2 NPC plans over real in-memory settlements with common weather and RNG.

Run from apps/histrategy with PYTHONPATH=.:histrategy-engine/src.
Use --llm with the configured adapter for the same-model prompt ablation.
The control still screens first-quarter commands for safety, but shows no forecast values.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import time

from histrategy_engine.economy import QuarterlyEngine
from histrategy_engine.rules.interpreter import RuleInterpreter

from histrategy.engine.npc_forecast import ForecastClimate
from histrategy.engine.scenario_loader import ScenarioLoader
from histrategy.engine.services import build_turn_controller
from histrategy.llm.npc_decision_engine import NPCDecisionEngine


class ControlNPC(NPCDecisionEngine):
    def _build_planning_context(self, ws, faction_id, faction, turn_memory, planner):
        context = super()._build_planning_context(ws, faction_id, faction, turn_memory, planner)
        # Preserve the same public and own-state context and legal candidate IDs.
        candidates = [{"id": c.id, "strategy": c.title, "orders": c.commands} for c in planner.eligible]
        return (
            context.removesuffix(planner.prompt())
            + "\nCandidate orders:\n"
            + json.dumps(
                candidates,
                ensure_ascii=False,
            )
        )


def run(args, mode):
    os.environ["HISTRATEGY_ENGINE"] = "v2"
    os.environ["HISTRATEGY_NPC_FORECAST_HORIZON"] = "2" if mode == "p2" else "1"
    world = ScenarioLoader(args.scenario).build_world_state(args.actor)
    model = None
    if args.llm:
        from histrategy.llm.adapter import LLMAdapter

        model = LLMAdapter()
        if not model.is_available:
            raise RuntimeError("--llm requires a configured model")
    engine = (ControlNPC if mode == "control" else NPCDecisionEngine)(model, scenario=args.scenario, language="zh")
    rules = RuleInterpreter(scenario=args.scenario)
    penalties = QuarterlyEngine(scenario=args.scenario)
    memory = []
    records = []
    for quarter in range(args.quarters):
        t0 = time.monotonic()
        decision, orders = engine.generate(world, args.actor, memory, quarter_number=quarter)
        latency = time.monotonic() - t0
        controller = build_turn_controller(
            rules, rng=random.Random(208 + quarter), climate_system=ForecastClimate(), trace_reconciliation=False
        )
        result = controller.execute_turn(world, orders, world.year, world.turn_number)
        penalties.execute_treasury_penalties(world, result, apply_to_player=True)
        outcomes = [o for o in result.command_outcomes if o.get("faction", o.get("faction_id")) == args.actor]
        policy_events = [e for e in result.policy_events if e.get("faction_id") == args.actor and e.get("action")]
        rejected = [o.get("reason", "rejected") for o in outcomes + policy_events if o.get("status") == "rejected"]
        faction = world.factions[args.actor]
        ledger = result.resource_changes.get(args.actor, {})
        records.append(
            {
                "quarter": quarter + 1,
                "decision": decision,
                "orders": orders,
                "rejected": rejected,
                "seconds": round(latency, 3),
                "treasury": faction.treasury,
                "food": faction.food,
                "troops": faction.strength_actual,
                "public_support": faction.morale_actual,
                "cities": sorted(faction.territories),
                "treasury_unpaid": ledger.get("recurring_treasury_unpaid", 0),
                "food_unmet": ledger.get("food_unmet", 0),
            }
        )
        memory.append(
            {
                "turn": quarter + 1,
                "npc_decisions": {args.actor: decision},
                "npc_orders": {args.actor: orders},
                "npc_command_outcomes": {args.actor: outcomes},
            }
        )
    return {
        "mode": mode,
        "model": model.model if model else "deterministic fallback",
        "turns": records,
        "llm_calls": model.total_calls if model else 0,
        "prompt_tokens": model.total_prompt_tokens if model else 0,
        "completion_tokens": model.total_completion_tokens if model else 0,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", default="three-kingdoms")
    parser.add_argument("--actor", default="cao")
    parser.add_argument("--quarters", type=int, default=2)
    parser.add_argument("--modes", nargs="+", choices=["control", "p1", "p2"], default=["p1", "p2"])
    parser.add_argument("--llm", action="store_true")
    args = parser.parse_args()
    if args.quarters < 1:
        parser.error("--quarters must be positive")
    if "control" in args.modes and not args.llm:
        parser.error("control measures the LLM prompt and requires --llm")
    for mode in args.modes:
        print(json.dumps(run(args, mode), ensure_ascii=False, default=str), flush=True)


if __name__ == "__main__":
    main()
