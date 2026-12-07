"""Read-only geographic attack constraints, independent of model proposals."""

from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class AttackAccess:
    allowed: bool
    reason: str
    attacker: str
    target: str
    source: str = ""
    relation: str = ""

    def to_dict(self) -> dict:
        return {"rule": "attack_access_v1", **asdict(self)}


def check_attack_access(
    world_state, attacker_id: str, target_id: str, *, source_id: str | None = None
) -> AttackAccess:
    """Require an owned neighboring city or the existing port-to-port rule.

    Territory ownership is authoritative; faction.territories may be stale.
    Accept a land edge declared at either endpoint, as existing scenarios do.
    This is access eligibility, not proof of supply, fleet capacity or victory.
    """
    target = world_state.territories.get(target_id)
    if target is None:
        return AttackAccess(False, "invalid_location", attacker_id, target_id)
    if target.owner_id == attacker_id:
        return AttackAccess(False, "already_owned", attacker_id, target_id)
    owned = sorted(
        tid
        for tid, territory in world_state.territories.items()
        if territory.owner_id == attacker_id
    )
    if source_id is not None:
        if source_id not in owned:
            return AttackAccess(False, "invalid_source", attacker_id, target_id, source=source_id)
        owned = [source_id]
    for source_id in owned:
        source = world_state.territories[source_id]
        if target_id in source.neighbors:
            return AttackAccess(
                True, "land_border", attacker_id, target_id, source_id, "source_neighbors"
            )
        if source_id in target.neighbors:
            return AttackAccess(
                True, "land_border", attacker_id, target_id, source_id, "target_neighbors"
            )
    if target.has_coast:
        for source_id in owned:
            if world_state.territories[source_id].has_coast:
                return AttackAccess(
                    True, "port_connection", attacker_id, target_id, source_id, "port_to_port"
                )
    return AttackAccess(False, "not_adjacent", attacker_id, target_id)
