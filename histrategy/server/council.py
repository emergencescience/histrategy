"""Generate, validate and persist executable council proposals in one model call."""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import uuid

from jsonschema import ValidationError, validate

from histrategy.db.connection import execute_one, execute_write, transaction
from histrategy.db.models import finish_advisor_request
from histrategy.parser.intent import IntentParser, _intent_orders_schema, _uses_v2_actions
from histrategy.parser.territory_catalog import json_schema_response_format, load_territory_catalog
from histrategy.server.json_markdown import MarkdownFieldDecoder, unique_json_object

_log = logging.getLogger("histrategy.council")


def state_hash(room) -> str:
    payload = json.dumps(room.world_state.to_dict(), sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(payload.encode()).hexdigest()


def proposal_schema(room) -> dict:
    orders = _intent_orders_schema(load_territory_catalog(room.scenario, room.world_state), v2=_uses_v2_actions())
    plan = {
        "type": "object",
        "properties": {
            "tier": {"type": "string", "enum": ["top", "bottom", "custom"]},
            "title": {"type": "string", "minLength": 1},
            "decision": {"type": "string", "minLength": 1},
            "commands": {**orders["properties"]["commands"], "minItems": 1, "maxItems": 12},
        },
        "required": ["tier", "title", "decision", "commands"],
        "additionalProperties": False,
    }
    return {
        "type": "object",
        "properties": {
            "analysis_markdown": {"type": "string"},
            "plans": {"type": "array", "items": plan, "minItems": 1, "maxItems": 2},
        },
        "required": ["analysis_markdown", "plans"],
        "additionalProperties": False,
        "$defs": orders.get("$defs", {}),
    }


def _v2_location_variants(variant, world, actor):
    """Restrict model-generated locations to the current executable domain."""
    action = variant["properties"]["type"]["enum"][0]
    owned = {tid for tid, city in world.territories.items() if city.owner_id == actor}
    occupied = {army.location for army in world.armies.values()
                if army.faction_id == actor and army.total_troops > 0}
    faction = world.factions[actor]
    allies = {fid for fid, other in world.factions.items()
              if fid in faction.allies or actor in other.allies}
    friendly = {tid for tid, city in world.territories.items() if city.owner_id in {actor, *allies}}
    hostile = set(world.territories) - friendly

    def restrict(base, field, allowed, *, required=False):
        params = base["properties"]["params"]
        if field not in params["properties"]:
            return True
        if not allowed:
            if required or field in params["required"]:
                return False
            del params["properties"][field]
            return True
        params["properties"][field] = {"type": "string", "enum": sorted(allowed)}
        if required and field not in params["required"]:
            params["required"].append(field)
        return True

    if action == "attack":
        choices = []
        if owned and hostile:
            branch = copy.deepcopy(variant)
            restrict(branch, "source_territory", owned, required=True)
            restrict(branch, "target_territory", hostile, required=True)
            choices.append(branch)
        # Troops in a contested city may update their existing assault/siege.
        # They cannot start a new attack on a different city from enemy soil.
        for tid in sorted(occupied & hostile):
            branch = copy.deepcopy(variant)
            restrict(branch, "source_territory", {tid}, required=True)
            restrict(branch, "target_territory", {tid}, required=True)
            choices.append(branch)
        return choices
    if action == "move":
        if not restrict(variant, "source_territory", owned | occupied, required=True):
            return []
        restrict(variant, "destination", set(world.territories), required=True)
    elif action == "withdraw":
        if not restrict(variant, "source_territory", occupied, required=True):
            return []
        restrict(variant, "destination", friendly)
    elif action in {"recruit", "develop", "fortify", "defend", "tax", "conscript", "disband"}:
        if not restrict(variant, "territory", owned, required=action in {"recruit", "develop", "fortify", "defend"}):
            return []
    elif action == "negotiate":
        targets = {fid for fid, other in world.factions.items() if fid != actor and other.is_active}
        if not restrict(variant, "target_faction", targets, required=True):
            return []
    return [variant]


def _generation_schema(schema, room, faction_id):
    """Constrain policy actions to the current settlement's possible IDs."""
    from histrategy_engine.policies import policy_catalog_for_faction, prepare_policies

    world = copy.deepcopy(room.world_state)
    prepare_policies(world, [], world.turn)
    policies = policy_catalog_for_faction(world, faction_id, room.scenario)
    allowed = {
        "enact_policy": sorted(p["id"] for p in policies if p["enactment_blocker"] in (
            None, "conflicting_policy_repeal_first",
        )),
        "repeal_policy": sorted(p["id"] for p in policies if p["active"]),
    }
    schema = copy.deepcopy(schema)
    if "analysis_markdown" in schema["properties"]:
        schema["properties"]["plans"]["minItems"] = 2
    items = schema["properties"]["plans"]["items"]["properties"]["commands"]["items"]
    variants = []
    for variant in items["anyOf"]:
        action = variant["properties"]["type"]["enum"][0]
        if action == "research":
            continue  # No deterministic research settlement exists yet.
        if action in allowed:
            if not allowed[action]:
                continue
            variant["properties"]["params"]["properties"]["policy_id"]["enum"] = allowed[action]
        variants.extend(_v2_location_variants(variant, world, faction_id) if _uses_v2_actions() else [variant])
    items["anyOf"] = variants
    return schema


def checked_commands(commands, room, faction_id, *, tier=None):
    def reject(details):
        _log.warning(
            "Council command validation failed room=%s quarter=%s faction=%s tier=%s error=%s commands=%s",
            room.id, room.quarter_number + 1, faction_id, tier, details,
            json.dumps(commands, ensure_ascii=False),
        )
        raise ValueError(details)

    for command in commands:
        if _uses_v2_actions():
            from histrategy_engine.actions import validate_v2_action_type

            reason = validate_v2_action_type(command.get("type"), command.get("params", {}))
            if reason:
                reject(f"{command.get('type')}: {reason}")
        if command.get("type") == "research":
            reject("Research does not have an executable settlement mechanism")
        target = command.get("params", {}).get("target_faction")
        if target is not None and (target not in room.world_state.factions or target == faction_id):
            reject(f"Council proposal has an invalid target faction: {target!r}")
    parser = IntentParser(None, scenario=room.scenario)
    result = parser.revalidate(copy.deepcopy(commands), faction_id, room.world_state)
    if not result or len(result) != len(commands) or parser._validation_warnings:
        details = "; ".join(getattr(parser, "_validation_warnings", [])) or "missing or empty commands"
        reject(f"Council proposal contains invalid or unauthorized commands: {details}")
    return result


def generate_proposals(advisor, room, faction_id, local_state, personality, query, goal, *, request_id=None):
    """Yield decoded Markdown previews, then persist and publish validated choices."""
    goal = goal.strip()
    schema = proposal_schema(room)
    expected = ["top", "custom"] if goal else ["top", "bottom"]
    schema["properties"]["plans"]["items"]["properties"]["tier"]["enum"] = expected
    snapshot = state_hash(room)
    quarter = room.quarter_number
    parser = IntentParser(None, scenario=room.scenario)
    if _uses_v2_actions():
        world = room.world_state
        actor = world.factions[faction_id]
        # Older narrative summaries contain intentions and model prose. Use current
        # state and the actor's actual receipts as the factual planning context.
        state = {
            "scenario": room.scenario, "turn": world.turn_number, "year": world.year,
            "season": world.season.value, "actor": faction_id, "name": actor.name,
            "population": actor.population, "troops": actor.strength_actual,
            "treasury": actor.treasury, "food": actor.food, "resource_units": world.resource_units,
            "public_support": actor.morale_actual, "tax_rate": actor.tax_rate,
            "relations": actor.relations, "personality": personality,
        }
        memory = [{"quarter": item.get("turn"),
                   "own_outcomes": item.get("npc_command_outcomes", {}).get(faction_id, [])}
                  for item in getattr(room, "turn_summaries", [])[-3:]]
        context = "Current actor state (authoritative):\n" + json.dumps(
            {"actor_state": state, "recent_settled_receipts": memory}, ensure_ascii=False,
        )
    else:
        context = advisor._build_context(local_state, personality, query)
    context += "\n\n" + parser._build_state_context(room.world_state, faction_id)
    context += "\n\nPlayer goal (request data): " + json.dumps(goal or None, ensure_ascii=False)
    withdrawals = parser.requested_withdrawal_sources(goal, faction_id, room.world_state)
    if withdrawals:
        context += ("\nEvery selectable plan must honor the player's explicit cancellation of these ongoing "
                    "campaigns using withdraw with source_territory: " + json.dumps(withdrawals))
    system_prompt = advisor._system_prompt
    if _uses_v2_actions():
        from histrategy_engine.world import WorldState

        from histrategy.engine.npc_rollout import build_strategy_planner
        from histrategy.engine.strategy_context import V2_WITHDRAWAL_CONTRACT

        system_prompt += "\n" + V2_WITHDRAWAL_CONTRACT
        system_prompt += (
            "\nThe current territory owner_id map is the only authority for ownership. A troop location in "
            "enemy territory does not confer ownership. Never treat historical intentions or forecast captures "
            "as completed events. Use the action-specific city IDs permitted by the schema. "
            "An existing expedition may withdraw or update its in-place assault; it cannot launch an attack "
            "from a city controlled by another faction into a different city. If a goal is impossible, "
            "explain why and offer legal actions (or rest)."
        )
        if isinstance(room.world_state, WorldState):
            try:
                planner = build_strategy_planner(room.world_state, faction_id)
                context += planner.prompt()
                system_prompt += ("\nUse the deterministic candidate forecasts as conditional evidence. "
                                  "Compare longer-term risks and explain hypothetical followups separately; "
                                  "only include current-quarter executable orders in the selectable proposals. "
                                  "Do not apply a forecast to a different set of orders.")
            except Exception:
                _log.exception("Council forecast unavailable for room %s faction %s", room.id, faction_id)
    def check_plan(plan):
        # A recommended alternative may differ on economic policy but must honor an
        # explicitly cancelled campaign, even if the model omitted withdrawal.
        commands = plan["commands"]
        if withdrawals:
            catalog = parser._catalog_for(room.world_state)
            for source in withdrawals:
                if any(c["type"] in ("attack", "move") and catalog.resolve(
                    c["params"].get("target_territory") or c["params"].get("destination")) == source for c in commands):
                    raise ValueError(f"Plan conflicts with explicit withdrawal from {source}")
                if not any(c["type"] == "withdraw" and catalog.resolve(
                    c["params"].get("source_territory")) == source for c in commands):
                    movement = next((c for c in commands if c["type"] == "move" and
                                     catalog.resolve(c["params"].get("source_territory")) == source), None)
                    params = {"source_territory": source}
                    if movement and movement["params"].get("destination"):
                        params["destination"] = movement["params"]["destination"]
                    commands = [c for c in commands if c["type"] != "rest" and c is not movement]
                    commands.insert(0, {"type": "withdraw", "params": params})
                    city = room.world_state.territories[source]
                    prefix = (f"撤离{city.name}的全部己方部队。" if advisor._language == "zh"
                              else f"Withdraw all own troops from {source}. ")
                    plan["decision"] = prefix + plan["decision"]
            plan["commands"] = commands
        return checked_commands(commands, room, faction_id, tier=plan["tier"])
    chunks = advisor._llm.chat_stream(
        [{"role": "system", "content": system_prompt},
         {"role": "user", "content": context}],
        temperature=0.4, max_tokens=6000,
        metadata={"category": "advisor", "system_prompt_type": "advisor", "faction_id": faction_id},
        response_format=json_schema_response_format("council_proposals", _generation_schema(schema, room, faction_id)),
    )
    decoder = MarkdownFieldDecoder()
    raw_chunks: list[str] = []
    preview: list[str] = []
    analysis_finished = False
    try:
        for chunk in chunks:
            raw_chunks.append(chunk)
            text = decoder.feed(chunk)
            if text:
                preview.append(text)
                yield text
            if decoder.complete and not analysis_finished:
                analysis_finished = True
                # Flush even a short analysis before waiting for the remaining plans.
                yield {"type": "analysis_complete"}
    finally:
        close = getattr(chunks, "close", None)
        if close is not None:
            close()
    decoder.finish()
    data = json.loads("".join(raw_chunks), object_pairs_hook=unique_json_object)
    validate(data, schema)
    analysis = data["analysis_markdown"]
    if decoder.started and "".join(preview) != analysis:
        raise ValueError("Streamed council analysis differs from the final response")
    returned = [p["tier"] for p in data["plans"]]
    if len(set(returned)) != len(returned) or set(returned) - set(expected):
        raise ValueError("Council response is duplicating or adding an unexpected strategy")
    for tier in expected:
        if tier not in returned:
            data["plans"].append({
                "tier": tier, "title": "Missing required choice", "decision": goal or query, "commands": [],
            })
    if room.quarter_number != quarter or state_hash(room) != snapshot:
        raise ValueError("World changed while the council was deliberating; ask again")
    # Repair only invalid choices once; already valid choices and streamed analysis stay unchanged.
    verified = {}
    invalid = []
    for p in data["plans"]:
        try:
            verified[p["tier"]] = check_plan(p)
        except ValueError as exc:
            invalid.append({"plan": p, "validation_error": str(exc)})
    if invalid:
        repair = getattr(advisor._llm, "chat_structured", None)
        if not callable(repair):
            raise ValueError(invalid[0]["validation_error"])
        repair_schema = {
            "type": "object", "properties": {
                "plans": {**schema["properties"]["plans"], "minItems": len(invalid), "maxItems": len(invalid)},
            }, "required": ["plans"], "additionalProperties": False, "$defs": schema["$defs"],
        }
        fixed = repair(
            [{"role": "system", "content": system_prompt},
             {"role": "user", "content": context + "\nInvalid choices (these are errors, not current facts):\n" +
                 json.dumps(invalid, ensure_ascii=False)}],
            response_format=json_schema_response_format(
                "council_repair", _generation_schema(repair_schema, room, faction_id),
            ),
            temperature=0.2, max_tokens=2000,
            metadata={"category": "advisor_repair", "faction_id": faction_id},
        )
        if isinstance(fixed, str):
            fixed = json.loads(fixed, object_pairs_hook=unique_json_object)
        validate(fixed, repair_schema)
        needed = sorted(item["plan"]["tier"] for item in invalid)
        if sorted(p["tier"] for p in fixed["plans"]) != needed:
            raise ValueError("Repair duplicated or changed council tiers")
        for p in fixed["plans"]:
            verified[p["tier"]] = check_plan(p)
        replacements = {p["tier"]: p for p in fixed["plans"]}
        data["plans"] = [replacements.get(p["tier"], p) for p in data["plans"]]
    if room.quarter_number != quarter or state_hash(room) != snapshot:
        raise ValueError("World changed while the council was deliberating; ask again")
    plans = [{**p, "commands": verified[p["tier"]], "suggestion_id": str(uuid.uuid4())}
             for p in data["plans"]]
    plans.sort(key=lambda p: expected.index(p["tier"]))
    with transaction():
        for p in plans:
            execute_write(
                """INSERT INTO council_proposal
                (id,room_id,faction_id,quarter_number,state_hash,tier,title,decision,commands)
                VALUES (?,?,?,?,?,?,?,?,?)""",
                (p["suggestion_id"], room.id, faction_id, quarter, snapshot, p["tier"], p["title"],
                 p["decision"], json.dumps(p["commands"], ensure_ascii=False)),
            )
        if request_id is not None and not finish_advisor_request(
            request_id, "completed", analysis=analysis, plans=plans,
        ):
            raise ValueError("Advisor request is no longer active")
    strategies = [p for p in plans if p["tier"] != "custom"]
    custom = next((p for p in plans if p["tier"] == "custom"), None)
    if advisor._language == "zh":
        labels = {"top": "军师建议" if goal else "偏进取的策略", "bottom": "偏保守的策略"}
    else:
        labels = {"top": "Advisor recommendation" if goal else "More ambitious", "bottom": "More cautious"}
    frame = {"type": "strategies", "analysis": analysis, "analysis_markdown": analysis,
             "intercepts": [], "parsed": True,
             "strategies": [{"tier": labels[p["tier"]], "option": p["tier"], "title": p["title"],
                             "command": p["decision"],
                             "suggestion_id": p["suggestion_id"], "structured_commands": p["commands"]}
                            for p in strategies],
             "custom": {"understanding": custom["title"], "commands": [custom["decision"]],
                        "suggestion_id": custom["suggestion_id"], "structured_commands": custom["commands"]}
             if custom else None}
    if not decoder.started:
        # Providers may reorder object properties. Defer display safely in that case.
        yield analysis
    yield frame


def load_proposal(suggestion_id, room, faction_id):
    proposal = execute_one("SELECT * FROM council_proposal WHERE id=? AND room_id=? AND faction_id=?",
                           (suggestion_id, room.id, faction_id))
    if not proposal:
        raise ValueError("Council proposal not found; ask the council again")
    if proposal["quarter_number"] != room.quarter_number or proposal["state_hash"] != state_hash(room):
        raise ValueError("Council proposal is stale; ask the council again")
    commands = json.loads(proposal["commands"])
    try:
        catalog = load_territory_catalog(room.scenario, room.world_state)
        validate({"commands": commands}, _intent_orders_schema(catalog, v2=_uses_v2_actions()))
    except ValidationError as exc:
        raise ValueError("Stored council proposal is invalid; ask the council again") from exc
    return proposal["decision"], checked_commands(commands, room, faction_id)
