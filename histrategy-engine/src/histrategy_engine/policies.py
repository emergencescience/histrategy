"""Canonical policy catalog and deterministic enactment for all factions.

Only catalog definitions supply mechanics. Model output supplies an action and
an ID, never coefficients. Policies take effect before the season's economy.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass

from .world import is_settled

POLICY_ACTIONS = frozenset({"enact_policy", "repeal_policy"})


@dataclass(frozen=True)
class PolicyDefinition:
    id: str
    name: str
    name_en: str
    description: str
    description_en: str
    category: str
    enactment_cost: int
    food_multiplier: float = 1.0
    tax_multiplier: float = 1.0
    morale_per_turn: int = 0
    duration_turns: int = 0  # Zero means active until repealed.
    requires_territory: bool = True
    scenarios: tuple[str, ...] = ()  # Empty means a generic program valid in all scenarios.


POLICY_CATALOG = {p.id: p for p in (
    PolicyDefinition(
        "agricultural_settlement", "屯田与农垦", "Tuntian agricultural settlement",
        "组织军民屯田、农垦：每季粮食产出增加10%，税收减少5%。",
        "Organize farming: seasonal food production +10%, tax revenue -5%.",
        "agriculture", 300, food_multiplier=1.10, tax_multiplier=0.95,
    ),
    PolicyDefinition(
        "irrigation", "水利建设", "Irrigation program",
        "兴修水利：每季粮食产出增加15%。", "Build irrigation: seasonal food production +15%.",
        "infrastructure", 800, food_multiplier=1.15,
    ),
    PolicyDefinition(
        "tax_relief", "休养生息", "Tax relief",
        "减轻负担：每季税收减少20%，民心增加2。", "Ease burdens: seasonal tax revenue -20%, morale +2.",
        "taxation", 0, tax_multiplier=0.80, morale_per_turn=2,
    ),
    PolicyDefinition(
        "trade_monopoly", "官营专卖", "State trade monopoly",
        "实行专卖：每季税收增加15%，民心减少2；与休养生息互斥。",
        "State monopoly: seasonal tax revenue +15%, morale -2; conflicts with tax relief.",
        "taxation", 200, tax_multiplier=1.15, morale_per_turn=-2,
    ),
    PolicyDefinition(
        "household_registration", "清查隐匿户口", "Household registration survey",
        "重新核实户籍及赋役登记：四季内税收增加12%，每季民心减少1（总人口不变）。",
        "Audit household and tax registers: tax revenue +12% and morale -1 each quarter for four quarters.",
        "administration", 600, tax_multiplier=1.12, morale_per_turn=-1, duration_turns=4,
        scenarios=("three-kingdoms",),
    ),
    PolicyDefinition(
        "emergency_taxation", "临时加征", "Emergency taxation",
        "临时筹款：本季及下季税收增加25%，每季民心减少4；与其他税政互斥。",
        "Emergency levy: tax revenue +25%, morale -4 for this season and the next; conflicts with other tax policies.",
        "taxation", 0, tax_multiplier=1.25, morale_per_turn=-4, duration_turns=2,
    ),
)}


def active_policy_ids(faction) -> list[str]:
    return [pid for pid, state in (getattr(faction, "policies", {}) or {}).items()
            if pid in POLICY_CATALOG and isinstance(state, dict) and state.get("status") == "active"]


def policy_error(ws, faction_id: str, action: str, policy_id: str, scenario: str = "") -> str | None:
    """Validate against authoritative state; repeat immediately before enactment."""
    faction = ws.factions.get(faction_id)
    if not faction or not faction.is_active or not is_settled(ws, faction_id):
        return "faction_not_settled"
    if action not in POLICY_ACTIONS or not isinstance(policy_id, str) or policy_id not in POLICY_CATALOG:
        return "unknown_policy"
    definition = POLICY_CATALOG[policy_id]
    active = active_policy_ids(faction)
    if action == "repeal_policy":
        return None if policy_id in active else "policy_not_active"
    if policy_id in active:
        return "policy_already_active"
    scenario = scenario or getattr(ws, "scenario", "")
    if definition.scenarios and scenario not in definition.scenarios:
        return "policy_not_available_in_scenario"
    if definition.requires_territory and not any(getattr(t, "owner_id", "") == faction_id for t in ws.territories.values()):
        return "policy_requires_territory"
    if getattr(faction, "treasury", 0) < definition.enactment_cost:
        return "insufficient_treasury"
    if any(POLICY_CATALOG[pid].category == definition.category for pid in active):
        return "conflicting_policy_repeal_first"
    return None


def policy_catalog_for_faction(ws, faction_id: str, scenario: str = "") -> list[dict]:
    faction = ws.factions.get(faction_id)
    if not faction:
        return []
    active_ids = set(active_policy_ids(faction))
    entries = []
    for pid, definition in POLICY_CATALOG.items():
        entry = asdict(definition)
        entry["active"] = pid in active_ids
        entry["enactment_blocker"] = policy_error(ws, faction_id, "enact_policy", pid, scenario)
        if entry["active"]:
            params = faction.policies[pid].get("params") or {}
            entry["activated_turn"] = params.get("activated_turn")
            entry["expires_turn"] = params.get("expires_turn")
        entries.append(entry)
    return entries


def policy_context(ws, faction_id: str, scenario: str = "") -> str:
    """Send IDs, descriptions, costs, effects and current eligibility to a model."""
    import json

    entries = policy_catalog_for_faction(ws, faction_id, scenario)
    if not entries:
        return ""
    return (
        '\nRecommend policies only when useful. Use commands {"type":"enact_policy" or "repeal_policy",'
        ' "params":{"policy_id":"catalog ID"}}. Repeal a conflicting active policy first. '
        "Active policies continue automatically until expiry or repeal. Never enact them again to maintain them. "
        "Check active and enactment_blocker before issuing any policy command. "
        "Costs are paid once; effects start this settlement. No action is also valid. "
        "Never invent policy IDs or numeric effects. Explain selected policies in the decision.\n"
        "\nPolicy catalog (authoritative mechanics):\n" + json.dumps(entries, ensure_ascii=False)
    )


def prepare_policies(ws, commands, turn: int) -> list[dict]:
    """Expire old policies, then process ordered actions without charging duplicates."""
    events = []
    for fid, faction in ws.factions.items():
        if not faction.is_active or not is_settled(ws, fid):
            continue
        for pid in active_policy_ids(faction):
            state = faction.policies[pid]
            expires = state.get("params", {}).get("expires_turn")
            if expires is not None and turn >= expires:
                state["status"] = "expired"
                events.append({"faction_id": fid, "policy_id": pid, "status": "expired"})
    for cmd in commands:
        if cmd.type not in POLICY_ACTIONS:
            continue
        pid = cmd.params.get("policy_id")
        error = policy_error(ws, cmd.faction_id, cmd.type, pid)
        event = {"faction_id": cmd.faction_id, "policy_id": pid, "action": cmd.type}
        if set(cmd.params) != {"policy_id"}:
            error = "invalid_policy_parameters"
        if error:
            events.append({**event, "status": "rejected", "reason": error})
            continue
        faction = ws.factions[cmd.faction_id]
        definition = POLICY_CATALOG[pid]
        if cmd.type == "repeal_policy":
            faction.policies[pid]["status"] = "revoked"
            events.append({**event, "status": "revoked"})
        else:
            faction.treasury -= definition.enactment_cost
            faction.policies[pid] = {
                "type": "catalog", "level": 1, "status": "active",
                "params": {"activated_turn": turn, "expires_turn":
                           turn + definition.duration_turns if definition.duration_turns else None},
            }
            events.append({**event, "status": "enacted", "treasury_delta": -definition.enactment_cost})
    return events


def policy_modifiers(faction) -> dict:
    result = {"food_multiplier": 1.0, "tax_multiplier": 1.0, "morale_per_turn": 0}
    for pid in sorted(active_policy_ids(faction)):
        definition = POLICY_CATALOG[pid]
        result["food_multiplier"] *= definition.food_multiplier
        result["tax_multiplier"] *= definition.tax_multiplier
        result["morale_per_turn"] += definition.morale_per_turn
    return result
