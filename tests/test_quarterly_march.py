from copy import deepcopy
from dataclasses import replace

from histrategy_engine.world import (
    Army,
    Command,
    FactionState,
    StrategicPoint,
    TerrainType,
    Territory,
    UnitType,
    WorldState,
)

from histrategy.engine.scenario_loader import ScenarioLoader
from histrategy.engine.services import EngineServices
from histrategy.engine.settlement_receipt import build_settlement_receipt, render_receipt_section


def campaign(*, food=500, terrain=TerrainType.PLAINS):
    world = WorldState(scenario='three-kingdoms', factions={
        'cao': FactionState(id='cao', name='Cao', ruler_id='cao', strength_actual=10_000, food=food,
                            territories=['a', 'b', 'c', 'd']),
        'shu': FactionState(id='shu', name='Shu', ruler_id='shu', strength_actual=1000),
    }, territories={
        tid: Territory(id=tid, name=tid, owner_id='cao', terrain_type=terrain, neighbors=neighbors)
        for tid, neighbors in {'a': ['b'], 'b': ['a', 'c'], 'c': ['b', 'd'], 'd': ['c']}.items()
    }, armies={'army': Army(id='army', faction_id='cao', location='a', units={UnitType.INFANTRY: 10_000},
                             garrison_troops=1000)})
    controller = EngineServices(scenario=world.scenario).turn_controller
    controller.map_engine.load_territories(world.territories)
    return world, controller


def order(controller, world, source='a', target='d', amount=9000, action='move'):
    return controller._execute_move(Command(action, {'source_territory': source, 'destination': target,
                                                     'amount': amount}, 'cao'), world)


def test_strategic_march_crosses_multiple_edges_and_reconciles_losses():
    world, controller = campaign()
    outcome = order(controller, world)
    assert outcome['success'] and outcome['path'] == ['a', 'b', 'c', 'd']
    assert 15 < outcome['travel_days'] < 90
    assert outcome['march_food_spent'] > 0 and outcome['march_troops_lost'] > 0
    assert world.factions['cao'].food == 500 - outcome['march_food_spent']
    assert world.factions['cao'].strength_actual == 10_000 - outcome['march_troops_lost']
    assert sum(a.total_troops for a in world.armies.values()) == world.factions['cao'].strength_actual
    assert world.armies['army'].stationed_garrison == 1000
    assert world.armies[outcome['army_id']].location == 'd'


def test_hostile_guard_blocks_transit_but_can_be_attacked_or_bypassed():
    world, controller = campaign()
    world.territories['b'].owner_id = 'shu'
    world.armies['guard'] = Army(id='guard', faction_id='shu', location='b', units={UnitType.INFANTRY: 1000})
    before = deepcopy(world)
    result = order(controller, world)
    assert not result['success'] and result['reason'] == 'route_blocked'
    assert world == before
    # A direct assault reaches the blocking city, where normal combat resolves it.
    result = order(controller, world, target='b', action='attack')
    assert result['success'] and result['to'] == 'b'
    assert controller._resolve_all_battles(world)

    world, controller = campaign()
    world.territories['b'].owner_id = 'shu'
    world.armies['guard'] = Army(id='guard', faction_id='shu', location='b', units={UnitType.INFANTRY: 1000})
    world.territories['a'].neighbors.append('c')
    controller.map_engine.load_territories(world.territories)
    assert order(controller, world)['path'] == ['a', 'c', 'd']


def test_controlled_crossing_blocks_both_directions_and_allies_may_pass():
    world, controller = campaign()
    world.territories['b'].neighbor_crossings['a'] = 'pass'
    world.territories['b'].strategic_points = [StrategicPoint('pass', 'Pass', 'pass', owner_id='shu', garrison=100)]
    assert order(controller, world)['reason'] == 'route_blocked'
    world.factions['shu'].allies.append('cao')
    assert order(controller, world)['success']


def test_rough_terrain_and_shortage_increase_march_time_and_losses():
    plain, controller = campaign()
    baseline = order(controller, plain)
    mountain, controller = campaign(food=0, terrain=TerrainType.MOUNTAIN)
    result = order(controller, mountain)
    assert result['success'] and result['travel_days'] > baseline['travel_days']
    assert result['food_required'] > baseline['food_required'] and result['march_food_spent'] == 0
    assert result['march_troops_lost'] > baseline['march_troops_lost']
    assert mountain.factions['cao'].food == 0


def test_quarter_budget_prevents_chaining_moves_beyond_ninety_days():
    world, controller = campaign()
    military = controller.military_engine
    military.march_rules = replace(military.march_rules, fallback_leg_km=1000)
    first = order(controller, world)
    assert first['success'] and first['to'] == 'b' and first['reason'] == 'quarter_travel_limit'
    before = deepcopy(world)
    second = order(controller, world, source='b', target='c', amount=first['arrived_troops'])
    assert not second['success'] and second['reason'] == 'quarter_travel_limit'
    assert world == before


def test_real_scenario_march_metadata_and_receipt():
    world = ScenarioLoader('three-kingdoms').build_world_state('cao')
    assert world.factions['shu'].treasury == 12000
    controller = EngineServices(scenario=world.scenario).turn_controller
    assert set(world.territories) <= set(controller.military_engine.march_rules.coordinates)
    result = controller.execute_turn(world, [Command('move', {'source_territory': 'ye', 'destination': 'changshan',
                                                            'amount': 1000}, 'cao')], 208, 1)
    outcome = next(c for c in result.command_outcomes if c.get('command_type') == 'move')
    assert outcome['success'] and result.resource_changes['cao']['march_food_spent'] == outcome['march_food_spent']
    receipt = build_settlement_receipt(world, 1, {}, baseline=result)
    assert '行军：' in render_receipt_section(receipt, world, is_en=False)
    assert EngineServices(scenario='rome-triumvirate').military_engine.march_rules is None
