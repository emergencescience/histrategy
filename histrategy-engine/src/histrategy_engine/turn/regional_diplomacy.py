"""Political allegiance changes following successful regional defense."""
from ..world import BattleResult, sync_faction_territories


def _transfer_region(world, observer_id, winner, territories):
    observer, faction = world.factions[observer_id], world.factions[winner]
    transferred = []
    troops = 0
    for tid in territories:
        city = world.territories.get(tid)
        if not city or city.owner_id != observer_id:
            continue
        local_armies = [a for a in world.armies.values() if a.location == tid and a.total_troops]
        if city.siege_attacker_id or any(a.faction_id not in (observer_id, winner) for a in local_armies):
            continue
        city.owner_id = winner
        transferred.append(tid)
        for army in local_armies:
            if army.siege_target == tid:
                army.siege_target = ""
            if army.faction_id == observer_id:
                army.faction_id = winner
                army.commander_id = ""
                troops += army.total_troops
    if not transferred:
        return None
    observer.strength_actual = max(0, observer.strength_actual - troops)
    faction.strength_actual += troops
    sync_faction_territories(world)
    return {"type": "regional_submission", "source": observer_id, "target": winner,
            "territories": transferred, "troops": troops}


def settle_submission_pressure(world, rules, move_results):
    """An arriving expedition can secure submission from a receptive regional power."""
    if not rules or not rules.get("pressure"):
        return []
    pressure = rules["pressure"]
    observer_id = rules["observer"]
    observer = world.factions.get(observer_id)
    if not observer or not observer.is_active:
        return []
    winner = pressure["candidate"]
    if observer.relations.get(winner, 0) < pressure["minimum_relation"]:
        return []
    for result in move_results:
        tid = result.get("to")
        if (not result.get("success") or result.get("command_type") != "attack"
                or result.get("faction_id") != winner or tid not in pressure["territories"]
                or result.get("requested_destination") != tid
                or world.territories[tid].owner_id != observer_id):
            continue
        attackers = sum(a.total_troops for a in world.armies.values()
                        if a.location == tid and a.faction_id == winner)
        defenders = sum(a.total_troops for a in world.armies.values()
                        if a.location == tid and a.faction_id == observer_id)
        if attackers >= max(pressure["minimum_troops"], defenders * pressure["force_ratio"]):
            event = _transfer_region(world, observer_id, winner, [tid])
            if event:
                return [event]
    return []


def settle_regional_diplomacy(world, battles, rules):
    if not rules:
        return []
    observer_id = rules["observer"]
    observer = world.factions.get(observer_id)
    if not observer or not observer.is_active:
        return []
    candidates = set(rules["candidates"])
    locations = set(rules["defense_locations"])
    events = []
    successful_pairs = set()
    for battle in battles:
        defender, loser = battle.defender_id, battle.attacker_id
        if battle.location not in locations or battle.location not in world.territories:
            continue
        winner = world.territories[battle.location].owner_id
        if winner not in candidates or loser not in candidates:
            continue
        if winner != defender and (
            defender not in world.factions[winner].allies and winner not in world.factions[defender].allies
        ):
            continue
        if (battle.result not in (BattleResult.DEFEAT, BattleResult.DECISIVE_DEFEAT)
                or sum(battle.attacker_casualties.values()) < rules["minimum_attacker_losses"]):
            continue
        successful_pairs.add((winner, loser))

    # Simultaneous victories in opposing directions offset rather than depend on iteration order.
    shifts = {}
    for winner, loser in successful_pairs:
        shifts[winner] = shifts.get(winner, 0) + rules["relation_shift"]
        shifts[loser] = shifts.get(loser, 0) - rules["relation_shift"]
    for candidate, delta in sorted(shifts.items()):
        before = observer.relations.get(candidate, 0)
        after = max(-100, min(100, before + delta))
        observer.relations[candidate] = after
        candidate_state = world.factions[candidate]
        candidate_state.relations[observer_id] = max(-100, min(100, candidate_state.relations.get(observer_id, 0) + delta))
        events.append({"type": "regional_influence", "source": observer_id, "target": candidate,
                       "relation_delta": after - before, "relation_after": after})

    # Only a successful defender can earn submission through military protection.
    for winner in sorted({winner for winner, _ in successful_pairs}):
        relation = observer.relations.get(winner, 0)
        rival_relation = max((observer.relations.get(fid, 0) for fid in candidates - {winner}), default=-100)
        if relation < rules["submission_relation"] or relation - rival_relation < rules["submission_margin"]:
            continue
        event = _transfer_region(world, observer_id, winner, rules["submission_territories"])
        if event:
            events.append(event)
    return events
