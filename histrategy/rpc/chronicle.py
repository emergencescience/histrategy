"""Public replay projection. Never hydrates rooms or runs the simulation."""

from __future__ import annotations

import base64
import json
import math

from histrategy.db.connection import execute, execute_one
from histrategy.engine.scenario_loader import ScenarioLoader

from .v1 import chronicle_pb2 as pb


class RoomUnavailable(Exception):
    """Private and missing rooms deliberately have the same response."""


def public_room(room_id: str) -> dict:
    row = execute_one("SELECT id, scenario FROM game_room WHERE id = ? AND is_public = 1", (room_id,))
    if not row:
        raise RoomUnavailable
    return row


def catalog(room: dict):
    loader = ScenarioLoader(room["scenario"])
    hidden = set(loader.npc_only_factions)
    factions = {
        fid: data for fid, data in loader.load_factions().items()
        if fid not in hidden and not data.get("npc_only", False)
    }
    return loader, factions


def get_room(room_id: str) -> pb.PublicRoom:
    room = public_room(room_id)
    _, factions = catalog(room)
    return pb.PublicRoom(
        room_id=room_id, scenario=room["scenario"],
        factions=[pb.Faction(id=fid, name=data.get("name", fid)) for fid, data in sorted(factions.items())],
    )


def get_manifest(room_id: str) -> pb.MapManifest:
    room = public_room(room_id)
    loader, _ = catalog(room)
    return pb.MapManifest(
        scenario=room["scenario"],
        territories=[
            pb.MapTerritory(id=tid, name=t.name, neighbors=list(t.neighbors))
            for tid, t in sorted(loader.load_territories().items())
        ],
    )


def _json(value):
    return json.loads(value) if isinstance(value, str) else value


def _texts(value, allowed: set[str], *, decisions: bool = False) -> dict[str, str]:
    try:
        data = _json(value)
    except (ValueError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}
    result = {}
    for key, value in data.items():
        if key not in allowed:
            continue
        if decisions and isinstance(value, dict):
            value = value.get("decision")
        if isinstance(value, str):
            result[key] = value[:20000]
    return result


def _number(value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError("Invalid numeric snapshot")
    return value


def project_turn(
    row: dict, states: list[dict], visible: set[str], required: set[str], expected_factions: set[str],
) -> pb.PublicTurn:
    turn = pb.PublicTurn(
        quarter_number=row["quarter_number"], year=row["year"], season=row["season"],
        faction_decisions=_texts(row.get("faction_decisions"), visible, decisions=True),
        narratives=_texts(row.get("narratives"), visible | {"global"}),
    )
    ownership: dict[str, pb.CitySnapshot] = {}
    seen = set()
    for state in states:
        fid = state["faction_id"]
        if fid not in visible:
            continue
        if fid in seen:
            turn.issues.append("duplicate_faction_snapshot")
        seen.add(fid)
        try:
            territories = _json(state["territories"])
            if not isinstance(territories, list):
                raise ValueError
            snapshot = pb.FactionSnapshot(
                faction_id=fid,
                **{key: _number(state[key]) for key in ("population", "troops", "food", "treasury", "morale")},
            )
            turn.factions.append(snapshot)
            for territory in territories:
                if not isinstance(territory, dict):
                    raise ValueError
                tid = territory.get("id") or territory.get("territory_id")
                if not isinstance(tid, str) or not tid:
                    raise ValueError
                if tid in ownership:
                    turn.issues.append("duplicate_territory_owner")
                city = pb.CitySnapshot(territory_id=tid, owner_id=fid)
                for key in ("population", "development"):
                    if key in territory:
                        setattr(city, key, _number(territory[key]))
                ownership[tid] = city
        except (ValueError, TypeError, KeyError):
            turn.issues.append("invalid_snapshot")
    if not states or not required.issubset(ownership):
        turn.issues.append("missing_territory_snapshot")
    if not expected_factions.issubset(seen):
        turn.issues.append("missing_faction_snapshot")
    turn.complete = not turn.issues
    # Never paint a partial or contradictory map as a final state.
    if turn.complete:
        turn.cities.extend(ownership[tid] for tid in sorted(ownership))
    return turn


def list_turns(room_id: str, page_size: int = 0, page_token: str = "") -> pb.PublicTurns:
    room = public_room(room_id)
    loader, factions = catalog(room)
    visible = set(factions)
    expected_factions = (set(loader.available_factions) | set(loader.major_npc_factions)) & visible
    required = {tid for tid, t in loader.load_territories().items() if t.owner_id in visible}
    after = -1
    if page_token:
        try:
            token_room, after = json.loads(base64.urlsafe_b64decode(page_token).decode())
            if token_room != room_id or type(after) is not int or after < 0:
                raise ValueError
        except (ValueError, TypeError, UnicodeError) as exc:
            raise ValueError("Invalid page token") from exc
    size = min(page_size or 50, 100)
    # Select unique quarters first, so duplicate legacy rows cannot skip a page.
    quarters = execute(
        """SELECT DISTINCT quarter_number FROM quarter_turn
           WHERE room_id = ? AND quarter_number > ? ORDER BY quarter_number LIMIT ?""",
        (room_id, after, size + 1),
    )
    result = pb.PublicTurns()
    if not quarters:
        return result
    last = quarters[min(size, len(quarters)) - 1]["quarter_number"]
    rows = execute(
        """SELECT quarter_number, year, season, faction_decisions, narratives FROM quarter_turn
           WHERE room_id = ? AND quarter_number > ? AND quarter_number <= ?
           ORDER BY quarter_number, created_at DESC, id DESC""", (room_id, after, last),
    )
    states = execute(
        """SELECT quarter_number, faction_id, population, troops, food, treasury, morale, territories
           FROM game_state WHERE room_id = ? AND quarter_number > ? AND quarter_number <= ?""",
        (room_id, after, last),
    )
    by_quarter: dict[int, list] = {}
    for state in states:
        by_quarter.setdefault(state["quarter_number"], []).append(state)
    seen = set()
    for row in rows:
        quarter = row["quarter_number"]
        if quarter not in seen:
            result.turns.append(project_turn(row, by_quarter.get(quarter, []), visible, required, expected_factions))
            seen.add(quarter)
    if len(quarters) > size:
        result.next_page_token = base64.urlsafe_b64encode(json.dumps([room_id, last]).encode()).decode()
    # Recheck after projection so a concurrent unpublish does not bypass the gate.
    public_room(room_id)
    return result
