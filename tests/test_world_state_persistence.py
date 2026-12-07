"""
Unit tests for Rome V3 world-state persistence fixes (PR #151).

Covers:
- _serialize_world_state() handling both local and engine WorldState flavors
- deserialize_world_state() roundtrip preserving territories/armies/characters
- deserialize_world_state() raising instead of silently falling back to 207 AD
- load_room() full persistence path for a rome-triumvirate room
"""

import json

import pytest
from histrategy_engine.world import WorldStateSnapshot

from histrategy.db import init_db
from histrategy.db.models import deserialize_world_state, get_game_state, load_room, save_room
from histrategy.engine.scenario_loader import ScenarioLoader
from histrategy.server.room_manager import _serialize_world_state


@pytest.fixture(autouse=True)
def setup_db(tmp_path, monkeypatch):
    """Use isolated DB for each test."""
    import histrategy.db.connection as conn_module

    url = f"sqlite:///{tmp_path / 'test_ws.db'}"
    monkeypatch.setenv("HISTRATEGY_DATABASE_URL", url)
    monkeypatch.setattr(conn_module, "DATABASE_URL", url)
    monkeypatch.setattr(conn_module, "_IS_SQLITE", True)
    monkeypatch.setattr(conn_module, "_SCHEMA_LOADED", False)
    init_db()


def _build_rome_ws():
    """Build a full Rome engine WorldState via ScenarioLoader."""
    loader = ScenarioLoader("rome-triumvirate")
    return loader.build_world_state("senate")


def test_snapshot_is_versioned_json_friendly_and_owner_canonical():
    ws = _build_rome_ws()
    ws.territories["campania"].owner_id = "senate"
    ws.factions["senate"].territories = ["stale-territory"]

    encoded = WorldStateSnapshot.from_world_state(ws).to_dict()

    assert encoded["schema_version"] == 1
    assert "campania" in encoded["factions"]["senate"]["territories"]
    assert "stale-territory" not in encoded["factions"]["senate"]["territories"]
    json.dumps(encoded)

    restored = WorldStateSnapshot.from_dict(json.loads(json.dumps(encoded)))
    assert restored.data["territories"]["campania"]["owner_id"] == "senate"


def test_snapshot_accepts_unversioned_legacy_payload():
    snapshot = WorldStateSnapshot.from_dict({"year": -44, "scenario": "rome-triumvirate"})
    assert snapshot.schema_version == 1
    assert snapshot.data["year"] == -44


class TestSerializeWorldState:
    """_serialize_world_state handles both WorldState flavors."""

    def test_serialization_never_calls_to_dict(self):
        """不变式：序列化**不得**依赖 `to_dict()`（它会丢 territories/armies/characters，Bug H35l）。

        原断言是 `assert not hasattr(ws, "to_dict")` —— 一个"引擎版没有 to_dict"的**前提检查**。
        WorldState 两种实现合并后这个前提不再成立（现在有 to_dict），测试因此长期挂红。
        但真正的意图不是"没有 to_dict"，而是"**不能用** to_dict"。
        所以改成给 to_dict 装一颗地雷：实现若回退到 it，这里立刻炸。
        """
        ws = _build_rome_ws()

        def _boom(*_a, **_k):
            raise AssertionError(
                "_serialize_world_state 调用了 to_dict() —— 它会丢掉 "
                "territories/armies/characters（Bug H35l），必须用 dataclasses.asdict()"
            )

        if hasattr(ws, "to_dict"):
            try:
                ws.to_dict = _boom  # 普通 dataclass 实例可写
            except (AttributeError, TypeError):
                pass  # slots/冻结对象不可覆写 —— 那就退化为只验产物（见下）

        d = _serialize_world_state(ws)
        assert d is not None
        assert d["year"] == -44
        assert d["scenario"] == "rome-triumvirate"
        # Must be JSON-serializable (enums unwrapped)
        json.dumps(d)
        # Territories/armies preserved
        assert len(d["territories"]) >= 10
        assert len(d["armies"]) > 0

    def test_local_world_state_serializes_via_to_dict(self):
        from histrategy.state.world_state import WorldState as LocalWS

        ws = LocalWS()
        ws.year = -44
        ws.player_faction_id = "senate"
        ws.scenario = "rome-triumvirate"
        d = _serialize_world_state(ws)
        assert d is not None
        assert d["year"] == -44

    def test_none_returns_none(self):
        assert _serialize_world_state(None) is None


class TestDeserializeWorldState:
    """deserialize_world_state rebuilds the FULL world state."""

    def test_roundtrip_preserves_territories_and_armies(self):
        ws = _build_rome_ws()
        d = _serialize_world_state(ws)

        ws2 = deserialize_world_state(json.loads(json.dumps(d)))

        assert ws2.year == -44
        assert ws2.scenario == "rome-triumvirate"
        # The key fix: territories and armies survive the roundtrip
        assert len(ws2.territories) == len(ws.factions) or len(ws2.territories) >= 10
        assert len(ws2.armies) > 0
        # Factions restored
        assert "senate" in ws2.factions
        assert "octavian" in ws2.factions
        # Territory enums restored (not raw strings)
        roma = ws2.territories.get("roma")
        if roma is not None:
            assert hasattr(roma.terrain_type, "value")

    def test_missing_year_raises_instead_of_fallback_207(self):
        """PR review: must NOT silently fall back to 207 AD."""
        ws = _build_rome_ws()
        d = _serialize_world_state(ws)
        del d["year"]

        with pytest.raises(ValueError, match="year"):
            deserialize_world_state(d)

    def test_missing_scenario_raises(self):
        ws = _build_rome_ws()
        d = _serialize_world_state(ws)
        del d["scenario"]

        with pytest.raises(ValueError, match="scenario"):
            deserialize_world_state(d)

    def test_invalid_season_raises(self):
        ws = _build_rome_ws()
        d = _serialize_world_state(ws)
        d["season"] = "not-a-season"
        d.pop("season_index", None)

        with pytest.raises(ValueError, match="season"):
            deserialize_world_state(d)

    def test_empty_factions_ok(self):
        d = {"year": -44, "scenario": "rome-triumvirate", "season": "spring", "factions": {}}
        ws = deserialize_world_state(d)
        assert ws.year == -44
        assert ws.factions == {}


class TestLoadRoomPersistence:
    """Full save_room → load_room roundtrip with Rome world state."""

    def test_save_and_load_rome_room_preserves_world_state(self):
        from histrategy.engine.faction_slot import create_human_slot
        from histrategy.engine.game_room import GameRoom, RoomPhase

        room = GameRoom(
            id="test-rome-room",
            scenario="rome-triumvirate",
            year=-44,
            season="spring",
            quarter_number=0,
            phase=RoomPhase.WAITING,
            host_user_id="tester",
        )
        room.slots = {"senate": create_human_slot("senate", "tester")}
        room.world_state = _build_rome_ws()

        save_room(room, _serialize_world_state(room.world_state))

        loaded = load_room("test-rome-room")
        assert loaded is not None
        assert loaded.scenario == "rome-triumvirate"
        assert loaded.world_state is not None
        assert loaded.world_state.year == -44
        assert len(loaded.world_state.territories) >= 10
        assert len(loaded.world_state.armies) > 0
        assert "senate" in loaded.world_state.factions

    def test_save_after_submit_keeps_world_state_non_null(self):
        """Regression: submit_decision used to NULL out world_state."""
        from histrategy.db.models import load_world_state_dict
        from histrategy.engine.faction_slot import create_human_slot
        from histrategy.engine.game_room import GameRoom, RoomPhase

        room = GameRoom(
            id="test-submit-room",
            scenario="rome-triumvirate",
            year=-44,
            season="spring",
            quarter_number=0,
            phase=RoomPhase.WAITING,
            host_user_id="tester",
        )
        room.slots = {"senate": create_human_slot("senate", "tester")}
        room.world_state = _build_rome_ws()

        # First save with explicit ws_dict
        save_room(room, _serialize_world_state(room.world_state))
        # Simulate submit_decision's _try_save path: save WITHOUT ws_dict,
        # letting save_room extract from room.world_state
        save_room(room)

        loaded_ws = load_world_state_dict(room.id)
        assert loaded_ws is not None, "world_state must not be NULL after save without ws_dict"
        assert loaded_ws["year"] == -44


@pytest.mark.parametrize("map_missing", [False, True], ids=["lost-all-cities", "world-map-missing"])
def test_settled_owners_match_room_snapshot_and_turn_record(map_missing, monkeypatch):
    from fastapi.testclient import TestClient

    from histrategy.engine.quarterly_resolver import QuarterlyResolver
    from histrategy.server import room_manager
    from histrategy.server.api import create_app

    monkeypatch.setattr(room_manager, "_check_rate_limit", lambda _: True)
    monkeypatch.setattr(room_manager, "_get_llm", lambda: None)
    execute_baseline = QuarterlyResolver._execute_baseline

    def simulate(resolver, ws, commands, room):
        baseline = execute_baseline(resolver, ws, commands, room)
        if map_missing:
            ws.territories.clear()
        else:
            for territory in ws.territories.values():
                if territory.owner_id == "shu":
                    territory.owner_id = "cao"
        return baseline

    monkeypatch.setattr(QuarterlyResolver, "_execute_baseline", simulate)
    with TestClient(create_app()) as client:
        start = client.post("/api/single-player/start", json={"faction": "shu", "scenario": "three-kingdoms"})
        room_id = start.json()["game_id"]
        before = load_room(room_id).world_state.factions["shu"].territories
        assert before
        command = client.post(
            f"/api/single-player/{room_id}/command",
            json={"decision": "固守新野", "suggestion_id": _persist_defend_proposal(room_id)},
        )
        assert command.json()["ok"], command.json()
        assert client.get(f"/api/rooms/{room_id}/narrative-live-stream?quarter=1").status_code == 200
        turn = client.get(f"/api/rooms/{room_id}/turns").json()["turns"][0]

    expected = set(before) if map_missing else set()
    world = load_room(room_id).world_state
    assert {tid for tid, city in world.territories.items() if city.owner_id == "shu"} == expected
    assert set(world.factions["shu"].territories) == expected
    snapshot = get_game_state(room_id, 1, "shu")
    assert {city["id"] for city in snapshot["territories"]} == expected
    assert turn["state_changes"]["faction_stats"]["shu"]["troops"] == snapshot["troops"]


def _persist_defend_proposal(room_id):
    import json
    import uuid

    from histrategy.db.connection import execute_write
    from histrategy.server.council import state_hash
    from histrategy.server.room_manager import _get_room

    room = _get_room(room_id)
    sid = str(uuid.uuid4())
    execute_write(
        """INSERT INTO council_proposal
        (id,room_id,faction_id,quarter_number,state_hash,tier,title,decision,commands)
        VALUES (?,?,?,?,?,?,?,?,?)""",
        (sid, room_id, "shu", room.quarter_number, state_hash(room), "bottom", "固守", "固守新野",
         json.dumps([{"type": "defend", "params": {"territory": "xinye"}}])),
    )
    return sid
