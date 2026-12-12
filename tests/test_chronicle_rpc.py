"""Read-only replay tests against an isolated SQLite database and real gRPC."""

import json

import pytest

grpc = pytest.importorskip("grpc", reason="Install histrategy[rpc] for Chronicle integration tests")

from histrategy.db import connection as db
from histrategy.rpc import chronicle
from histrategy.rpc.server import create_server
from histrategy.rpc.v1 import chronicle_pb2 as pb
from histrategy.rpc.v1 import chronicle_pb2_grpc as rpc


@pytest.fixture
def replay(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_URL", f"sqlite:///{tmp_path}/replay.db")
    monkeypatch.setattr(db, "_IS_SQLITE", True)
    monkeypatch.setattr(db, "_SCHEMA_LOADED", False)
    db.init_db()
    db.execute_write("INSERT INTO game_room (id, scenario, is_public) VALUES (?, ?, 1)", ("public", "three-kingdoms"))
    room = chronicle.get_room("public")
    visible = {f.id for f in room.factions}
    loader, _ = chronicle.catalog({"scenario": "three-kingdoms"})
    territories = loader.load_territories()
    groups = {fid: [] for fid in visible}
    for tid, territory in territories.items():
        if territory.owner_id in visible:
            groups[territory.owner_id].append({"id": tid, "population": 50})
    transferred = next(tid for tid, t in territories.items() if t.owner_id == "cao")
    for quarter in (1, 2):
        decisions = json.dumps({
            "cao": {"decision": "public decision", "commands": "secret", "_option": "secret"},
            "dongzhuo": "secret", "_internal": "secret",
        })
        narratives = json.dumps({"global": "public story", "_npc_actions": "secret"})
        db.execute_write(
            """INSERT INTO quarter_turn (id, room_id, quarter_number, year, season,
               faction_decisions, narratives, baseline_result) VALUES (?, 'public', ?, 208, '春', ?, ?, ?)""",
            (str(quarter), quarter, decisions, narratives, '{"player_decision":"secret"}'),
        )
        for fid, cities in groups.items():
            owned = [city for city in cities if quarter == 1 or city["id"] != transferred]
            if quarter == 2 and fid == "shu":
                owned = [*owned, {"id": transferred, "population": 40}]
            db.execute_write(
                """INSERT INTO game_state (id, room_id, quarter_number, faction_id, territories)
                   VALUES (?, 'public', ?, ?, ?)""", (f"{quarter}-{fid}", quarter, fid, json.dumps(owned)),
            )
    server = create_server("test-token")
    port = server.add_insecure_port("127.0.0.1:0")
    server.start()
    with grpc.insecure_channel(f"127.0.0.1:{port}") as channel:
        yield rpc.ChronicleReadServiceStub(channel), transferred
    server.stop(0).wait()


AUTH = (("authorization", "Bearer test-token"),)


def test_paginated_final_ownership_and_whitelist(replay):
    stub, city = replay
    first = stub.ListPublicTurns(pb.ListPublicTurnsRequest(room_id="public", page_size=1), metadata=AUTH)
    second = stub.ListPublicTurns(
        pb.ListPublicTurnsRequest(room_id="public", page_token=first.next_page_token), metadata=AUTH,
    )
    assert [t.quarter_number for t in first.turns] == [1]
    assert [t.quarter_number for t in second.turns] == [2]
    for page, owner in ((first, "cao"), (second, "shu")):
        turn = page.turns[0]
        assert turn.complete, turn.issues
        assert next(c.owner_id for c in turn.cities if c.territory_id == city) == owner
        assert dict(turn.faction_decisions) == {"cao": "public decision"}
        assert dict(turn.narratives) == {"global": "public story"}
        assert b"secret" not in page.SerializeToString()


def test_authentication_and_revoked_access_on_every_method(replay):
    stub, _ = replay
    with pytest.raises(grpc.RpcError) as error:
        stub.GetPublicRoom(pb.RoomRequest(room_id="public"))
    assert error.value.code() == grpc.StatusCode.UNAUTHENTICATED
    db.execute_write("UPDATE game_room SET is_public = 0 WHERE id = 'public'")
    for room_id in ("public", "missing"):
        for method, request in (
            (stub.GetPublicRoom, pb.RoomRequest(room_id=room_id)),
            (stub.GetScenarioMapManifest, pb.RoomRequest(room_id=room_id)),
            (stub.ListPublicTurns, pb.ListPublicTurnsRequest(room_id=room_id)),
        ):
            with pytest.raises(grpc.RpcError) as error:
                method(request, metadata=AUTH)
            assert error.value.code() == grpc.StatusCode.NOT_FOUND
            assert error.value.details() == "Room unavailable"


@pytest.mark.parametrize("damage", ["missing", "duplicate", "json", "shape"])
def test_incomplete_quarter_does_not_invent_ownership(replay, damage):
    _, city = replay
    if damage == "missing":
        db.execute_write("DELETE FROM game_state WHERE quarter_number = 1 AND faction_id = 'cao'")
    else:
        data = {"duplicate": json.dumps([{"id": city}]), "json": "{", "shape": "[null]"}[damage]
        db.execute_write(
            "UPDATE game_state SET territories = ? WHERE quarter_number = 1 AND faction_id = 'shu'", (data,),
        )
    turns = chronicle.list_turns("public").turns
    assert not turns[0].complete
    assert turns[0].issues
    assert not turns[0].cities
    assert turns[1].complete


def test_invalid_and_cross_room_cursor(replay):
    stub, _ = replay
    for token in ("bad", "W10=", "WyJvdGhlciIsMV0="):
        with pytest.raises(grpc.RpcError) as error:
            stub.ListPublicTurns(pb.ListPublicTurnsRequest(room_id="public", page_token=token), metadata=AUTH)
        assert error.value.code() == grpc.StatusCode.INVALID_ARGUMENT


def test_manifest_uses_scenario_ids_and_never_hydrates_room(replay):
    stub, city = replay
    manifest = stub.GetScenarioMapManifest(pb.RoomRequest(room_id="public"), metadata=AUTH)
    assert city in {t.id for t in manifest.territories}
    assert db.execute_one("SELECT world_state FROM game_room WHERE id = 'public'")["world_state"] is None


def test_api_lifespan_starts_authenticated_listener_and_stops_it(replay, monkeypatch):
    from fastapi.testclient import TestClient

    from histrategy.rpc import server as server_module
    from histrategy.server.api import create_app

    servers = []
    ports = []
    original_factory = server_module.create_server

    def factory(token):
        server = original_factory(token)
        bind = server.add_insecure_port

        def record_port(address):
            port = bind(address)
            ports.append(port)
            return port

        monkeypatch.setattr(server, "add_insecure_port", record_port)
        servers.append(server)
        return server

    monkeypatch.setattr(server_module, "create_server", factory)
    monkeypatch.setenv("HISTRATEGY_CHRONICLE_BIND", "127.0.0.1:0")
    monkeypatch.setenv("HISTRATEGY_CHRONICLE_TOKEN", "test-token")
    with TestClient(create_app()):
        with grpc.insecure_channel(f"127.0.0.1:{ports[0]}") as channel:
            stub = rpc.ChronicleReadServiceStub(channel)
            assert stub.GetPublicRoom(pb.RoomRequest(room_id="public"), metadata=AUTH).room_id == "public"
    assert servers[0].stop(0).wait(timeout=1)
