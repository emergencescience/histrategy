"""The opening political and military mechanics work through quarterly settlement."""

from histrategy_engine.world import BattleResult, Command, Season

from histrategy.engine.scenario_loader import ScenarioLoader
from histrategy.engine.services import EngineServices
from histrategy.engine.settlement_receipt import build_settlement_receipt, ownership_snapshot, render_receipt_section


def test_northern_submission_and_southern_coalition_victory():
    world = ScenarioLoader("three-kingdoms").build_world_state("shu")
    controller = EngineServices(scenario=world.scenario).turn_controller
    assert world.year == 208 and world.season == Season.SPRING
    assert world.factions["shu"].strength_actual == 20_000
    assert world.factions["shu"].population == 100_000
    assert world.characters["zhugeliang"].faction_id == "shu"
    assert world.characters["liubiao"].death is None
    assert "liubiao" not in world.factions["cao"].allies
    assert "liubiao" not in world.factions["shu"].allies

    def order(actor, kind, **params):
        return Command(type=kind, faction_id=actor, params=params)

    # Spring: mobilize Cao's northern expedition and Sun's relief army.
    controller.execute_turn(world, [
        order("cao", "move", source_territory="ye", destination="wancheng", amount=60_000),
        order("wu", "move", source_territory="chaisang", destination="jiangxia", amount=30_000),
        order("shu", "develop", territory="jiangxia", focus="fortification"),
    ], 208, 1)
    # Summer: Liu's outpost retreats into the river defenses.
    controller.execute_turn(world, [
        order("shu", "move", source_territory="xinye", destination="jiangxia", amount=5_000),
        order("cao", "attack", source_territory="wancheng", target_territory="xinye", amount=59_000),
        order("shu", "develop", territory="jiangxia", focus="fortification"),
    ], 208, 2)
    assert world.territories["xinye"].owner_id == "cao"
    # Autumn: a strong expedition reaches Xiangyang and the receptive minor faction submits.
    north = controller.execute_turn(world, [
        order("cao", "attack", source_territory="xinye", target_territory="xiangyang", amount=59_000),
        order("shu", "develop", territory="jiangxia", focus="fortification"),
    ], 208, 3)
    assert world.territories["xiangyang"].owner_id == "cao"
    assert not north.battles
    assert any(e["type"] == "regional_submission" and e["target"] == "cao" for e in north.diplomatic_events)

    # Winter: attack the prepared allied defenses instead of continuing toward Jiangling.
    before = ownership_snapshot(world)
    previous = {fid: world.factions[fid].strength_actual for fid in ("shu", "cao", "wu", "liubiao")}
    winter = controller.execute_turn(world, [
        order("cao", "attack", source_territory="xiangyang", target_territory="jiangxia", amount=80_000),
    ], 208, 4)
    battle = winter.battles[0]
    assert battle.result in (BattleResult.DEFEAT, BattleResult.DECISIVE_DEFEAT)
    assert battle.defender_id == "shu" and "wu" in battle.defender_support_factions.values()
    assert winter.campaign_losses[0]["territory"] == "jiangxia"
    assert winter.campaign_losses[0]["troops_lost"] > 0
    assert world.factions["liubiao"].relations["shu"] == 80
    assert world.factions["liubiao"].relations["cao"] == 30
    assert world.factions["shu"].relations["liubiao"] == 80
    assert world.factions["cao"].relations["liubiao"] == 30
    jingnan = ("changsha", "guiyang", "lingling", "wuling")
    assert all(world.territories[tid].owner_id == "liubiao" for tid in jingnan)
    assert any(e["type"] == "regional_submission_pending" for e in winter.diplomatic_events)
    assert world.pending_regional_submissions["liubiao"]["target"] == "shu"
    receipt = build_settlement_receipt(world, 4, before, baseline=winter)
    from histrategy.db.models import _serialize_world_state, deserialize_world_state
    world = deserialize_world_state(_serialize_world_state(world))
    following = controller.execute_turn(world, [
        order("shu", "negotiate", target_faction="liubiao", action="improve_relations"),
    ], 209, 5)
    assert any(e["type"] == "regional_submission" for e in following.diplomatic_events)
    assert all(world.territories[tid].owner_id == "shu" for tid in jingnan)
    assert not world.pending_regional_submissions
    assert world.territories["jiangxia"].owner_id == "shu"
    assert world.factions["liubiao"].strength_actual == previous["liubiao"] - 7000
    assert world.factions["shu"].strength_actual == previous["shu"] + 7000 - sum(battle.defender_casualties.values())
    for fid in previous:
        assert world.factions[fid].strength_actual == sum(a.total_troops for a in world.armies.values()
                                                         if a.faction_id == fid)
    rendered = render_receipt_section(receipt, world)
    assert "水土不服" in rendered and "盟军协防" in rendered and "归附意向" in rendered


def test_other_scenarios_do_not_inherit_the_three_kingdoms_rules():
    for scenario in ("nanming", "rome-triumvirate"):
        controller = EngineServices(scenario=scenario).turn_controller
        assert not controller.regional_diplomacy
        assert not controller.military_engine.campaign_environment


def test_pledge_waits_for_diplomacy_and_is_cancelled_if_the_base_is_lost():
    from histrategy_engine.turn.regional_diplomacy import settle_regional_diplomacy

    world = ScenarioLoader("three-kingdoms").build_world_state("shu")
    rules = EngineServices(scenario=world.scenario).turn_controller.regional_diplomacy
    world.factions["liubiao"].relations.update(shu=80, cao=30)
    world.pending_regional_submissions["liubiao"] = {"target": "shu", "turn": 1, "location": "jiangxia"}
    world.turn_number = 2
    assert not settle_regional_diplomacy(world, [], rules)
    assert world.pending_regional_submissions["liubiao"]["target"] == "shu"
    assert world.territories["changsha"].owner_id == "liubiao"
    world.territories["jiangxia"].owner_id = "cao"
    events = settle_regional_diplomacy(world, [], rules, [
        {"type": "relations_improved", "source": "shu", "target": "liubiao"},
    ])
    assert events[0]["type"] == "regional_submission_cancelled"
    assert world.territories["changsha"].owner_id == "liubiao"
    assert not world.pending_regional_submissions
