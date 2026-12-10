"""Actor-owned military facts for advisor and NPC decision prompts.

This is state projection, not a forecast or an optimal strategy solver.
"""

from __future__ import annotations

import json


def military_decision_context(ws, faction_id: str) -> str:
    forces = {}
    for army in (getattr(ws, "armies", {}) or {}).values():
        if army.faction_id != faction_id or army.total_troops <= 0:
            continue
        units = forces.setdefault(army.location, {})
        for unit, count in army.units.items():
            key = getattr(unit, "value", str(unit))
            units[key] = units.get(key, 0) + count
    faction = ws.factions.get(faction_id)
    allies = set(getattr(faction, "allies", []) or [])
    frontiers = []
    for tid, territory in sorted(ws.territories.items()):
        if getattr(territory, "owner_id", "") != faction_id:
            continue
        for target in sorted(getattr(territory, "neighbors", []) or []):
            other = ws.territories.get(target)
            owner = getattr(other, "owner_id", "")
            if other and owner != faction_id and owner not in allies:
                frontiers.append({"source": tid, "target": target, "owner": owner})
    return "\nMilitary execution facts (authoritative own forces; no combat forecast):\n" + json.dumps(
        {
            "own_units_by_source": forces,
            "adjacent_non_allied_targets": frontiers,
            "constraints": [
                "A faction's total troops cannot be dispatched from a single city unless already stationed there.",
                "Use source_territory and amounts supported by the listed local unit counts.",
                "Movement and combat occur before this turn's recruitment; newly recruited troops cannot attack yet.",
                "Orders share troops: a transfer changes availability for later orders. Retain a defensive reserve.",
                "An adjacent target is reachable geography, not evidence that an attack will win.",
            ],
        },
        ensure_ascii=False,
        sort_keys=True,
    )
