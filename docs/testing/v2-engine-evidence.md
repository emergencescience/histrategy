# Evidence that v2 engine code affects settlement

Imports, constructors and a successful HTTP response do not prove simulation
success. Check the executed transition, observed effects, and persisted receipt.

## Call path

`POST /api/single-player/{id}/command`
→ `single_player.command`
→ `room_manager.submit_decision`
→ `_resolve_and_advance`
→ `_resolve_v2_or_v3` (EngineMode.V2)
→ `QuarterlyResolver.resolve`
→ `_execute_baseline`
→ `TurnController.execute_turn`.

`EngineServices` passes actual MapEngine, CharacterEngine, DomesticEngine,
MilitaryEngine and DecisionEngine instances to TurnController. V2 does not receive
MacroPolicyEngine. TurnController binds the current territory and character
collections before calculation, so constructors with empty dictionaries cannot
silently neutralize routing, terrain, governors and commanders.

| System | Python entry points | Trigger/effect evidence |
| --- | --- | --- |
| Geography | `turn.execute_turn`, `map.load_territories`, `military.move_army` | Live topology refresh; an adjacent attack reaches combat; disconnected movement changes no armies |
| Economy | `domestic.process_season` | Exactly once per turn in the four-turn profile; resource changes and policy/control comparison |
| Rules | `rules.interpreter.RuleInterpreter.evaluate` | Domestic calculations obtain configured production, consumption, tax and population parameters |
| Policies | `policies.prepare_policies`, `policy_modifiers` | Enactment, recurring tax/morale effects, expiration; one charge and reload tests |
| Recruitment | `military.apply_territory_recruitment`, `military.recruitment` | Requested/actual recruits and costs recorded; NPC recruitment is a separate domain phase |
| Battles | `turn._resolve_all_battles`, `military.resolve_battle` | Conditional on opposing armies at one location; losses and authoritative ownership written |
| Characters | `character.load_characters`, `get_governor_bonus` | A live governor produces more food than the same world with politics=0 |
| Loyalty | `character.loyalty.calculate_loyalty_change` | Winter only, not an every-turn requirement |
| Persistence | `settlement_receipt.build_settlement_receipt`, `_save_quarter_state`, `save_room` | Four API settlements survive reloads; controlled capture changes snapshot, faction territory cache and receipt |

The military capture regression deliberately supplies overwhelming attacker
strength. It proves the capture mechanics, not that an ordinary live-model game
will necessarily capture a city. The real-model run reports captures separately.

`tests/test_v2_multiturn_audit.py` contains the corresponding executable checks.
The live runner records `histrategy_engine.*` function counts for each turn and
checks that persisted baseline results contain `parsed_commands` and
`command_outcomes`. A fallback empty baseline is a failed audit even if the
quarter advanced. Policy validation may execute on shadow copies, so profiler
counts alone must not be interpreted as repeated policy application.

## Modules that should not be assumed active

V2 does not invoke the macro economy simulator, history/black-swan stage, or every
standalone siege/grain/recon helper merely because those files exist. The
TurnController's legacy DecisionEngine does not generate competing NPC orders;
NPC decisions arrive through the separate decision workflow. Natural character
death is explicitly disabled by the game's immortality rule. These are trigger
and ownership distinctions, not evidence that every zero-call module is broken.

A full per-module audit would require individual rule/trigger contracts and
scenario coverage. This PR proves the listed core paths, not universal module
coverage or optimal game balance.

## Reproduce the real-model audit

```bash
PYTHONPATH=.:histrategy-engine/src .venv/bin/python scripts/e2e_v2_aggressive.py \
  --env-file .env --faction cao --turns 6 --output /tmp/v2-audit.json
```

This is opt-in, incurs provider costs, reads only OPENAI_API_* model settings,
and always creates an isolated SQLite database. Importing the script does not
read credentials or run a game. Its JSON reports player/NPC submitted attacks,
actual battles, source and result worlds, ownership changes, model errors,
and function-call evidence. Raw local runs are not committed as ordinary tests.
