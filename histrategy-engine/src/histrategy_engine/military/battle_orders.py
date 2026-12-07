"""Freeze explicit attack orders before simulation can propose battle events."""

from dataclasses import asdict, dataclass

from .attack_access import check_attack_access


@dataclass(frozen=True)
class BattleOrder:
    command_id: str
    attacker: str
    target: str
    defender: str
    source: str

    def to_dict(self):
        return asdict(self)


def compile_battle_orders(
    world_state, commands_by_faction, turn_ref: str
) -> tuple[BattleOrder, ...]:
    """Freeze explicit attack intent; execution still checks geography and ownership.

    A declaration of war or offensive posture is not approval of an arbitrary
    city attack. The caller owns confirmation; model battle IDs grant nothing.
    """
    orders = []
    for actor, commands in sorted(commands_by_faction.items()):
        for index, command in enumerate(commands):
            kind = (
                command.get("type") if isinstance(command, dict) else getattr(command, "type", None)
            )
            params = (
                command.get("params")
                if isinstance(command, dict)
                else getattr(command, "params", None)
            )
            if kind != "attack" or not isinstance(params, dict):
                continue
            target = (
                params.get("target_territory")
                or params.get("destination")
                or params.get("territory")
            )
            if not isinstance(target, str):
                continue
            source = params.get("source_territory") or params.get("from_territory")
            if source is not None and not isinstance(source, str):
                continue
            access = check_attack_access(world_state, actor, target, source_id=source)
            if target not in world_state.territories:
                continue
            orders.append(
                BattleOrder(
                    command_id=f"{turn_ref}:{actor}:{index}",
                    attacker=actor,
                    target=target,
                    defender=world_state.territories[target].owner_id,
                    source=source or access.source,
                )
            )
    return tuple(orders)
