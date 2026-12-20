"""Actions with a deterministic V2 settlement stage."""

from .policies import POLICY_ACTIONS

MOVE_ACTIONS = frozenset({"move", "attack", "defend", "withdraw"})
DOMESTIC_ACTIONS = frozenset({"recruit", "conscript", "disband", "develop", "fortify", "tax"})
DIPLOMACY_ACTIONS = frozenset(
    {"form_alliance", "maintain_alliance", "improve_relations", "break_alliance"}
)
V2_ACTIONS = MOVE_ACTIONS | DOMESTIC_ACTIONS | POLICY_ACTIONS | {"negotiate", "rest"}

# Historical saved orders can still be translated to an unambiguous V2 action.
DIPLOMACY_ALIASES = {
    "ally": "form_alliance",
    "alliance_maintain": "maintain_alliance",
    "friendship": "improve_relations",
}


def diplomacy_action(params):
    action = params.get("action", "form_alliance")
    return DIPLOMACY_ALIASES.get(action, action) if isinstance(action, str) else ""


def validate_v2_action_type(command_type, params):
    if not isinstance(command_type, str) or command_type not in V2_ACTIONS:
        return "unsupported_action"
    if command_type == "negotiate" and diplomacy_action(params) not in DIPLOMACY_ACTIONS:
        return "unsupported_diplomatic_action"
    return None
