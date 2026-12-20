"""Share one in-flight NPC decision across workers for a persisted room state."""

from __future__ import annotations

import time
import uuid

from histrategy_engine.world import WorldState

from histrategy.db.connection import execute_one, execute_write, json_dumps, json_loads
from histrategy.engine.engine_switch import EngineMode, detect_engine_mode

LEASE_SECONDS = 600


def singleflight_decision(world, room_id, quarter, actor, generate):
    if not room_id or not isinstance(world, WorldState) or detect_engine_mode() != EngineMode.V2:
        return generate()
    if not execute_one("SELECT id FROM game_room WHERE id = ?", (room_id,)):
        return generate()

    from histrategy.engine.npc_forecast import observation_hash
    from histrategy.engine.npc_rollout import configured_horizon

    key = (room_id, quarter, actor, f"{observation_hash(world, actor)}:p2-h{configured_horizon()}")
    where = "room_id = ? AND quarter_number = ? AND faction_id = ? AND state_hash = ?"
    token = str(uuid.uuid4())
    while True:
        now = time.time()
        claimed = execute_write(
            """INSERT INTO npc_decision_cache
               (room_id, quarter_number, faction_id, state_hash, claim_token, lease_until)
               VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING""",
            (*key, token, now + LEASE_SECONDS),
        )
        if not claimed:
            row = execute_one(f"SELECT result_json FROM npc_decision_cache WHERE {where}", key)
            if row and row["result_json"] is not None:
                decision, commands = json_loads(row["result_json"])
                return decision, commands
            claimed = execute_write(
                f"""UPDATE npc_decision_cache SET claim_token = ?, lease_until = ?
                    WHERE {where} AND result_json IS NULL AND lease_until <= ?""",
                (token, now + LEASE_SECONDS, *key, now),
            )
        if claimed:
            break
        time.sleep(0.2)

    try:
        decision, commands = generate()
        execute_write(
            f"UPDATE npc_decision_cache SET result_json = ? WHERE {where} AND claim_token = ?",
            (json_dumps([decision, commands]), *key, token),
        )
        return decision, commands
    except Exception:
        execute_write(f"DELETE FROM npc_decision_cache WHERE {where} AND claim_token = ?", (*key, token))
        raise
