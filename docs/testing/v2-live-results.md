# Live v2 integration results — 2026-12-10

## Configuration and scope

A fresh Three Kingdoms single-player room with Cao Cao was played for six quarters
through real FastAPI endpoints, real configured Ark model calls, persisted
council choices, independent NPC decisions, deterministic settlement, and SQLite
reloads. The database was isolated; no production room or production data was used.
The runner preferred aggressive selectable plans but did not alter armies, model
orders, resources or ownership to force a favorable result.

## Observed results

| Quarter | Actual battles | Ownership changes | New NPC attack commands |
| --- | ---: | --- | ---: |
| 1 | 1 | xinye: shu → cao | 0 |
| 2 | 2 | jiangxia: shu → cao | 0 |
| 3 | 3 | jiangkou: liubiao → cao; jiangxia: cao → shu | 0 |
| 4 | 4 | None | 0 |
| 5 | 4 | xiangyang: liubiao → cao; xinye: cao → shu | 0 |
| 6 | 4 | xiangyang: cao → liubiao; xinye: shu → cao | 0 |

Six quarters advanced with a complete deterministic baseline in every persisted
turn. There were **18 actual battles**, **8 ownership changes** across four
territories, and **zero newly submitted NPC attack commands**. Captures were read
from pre/post world ownership, not model narratives.

NPC armies did fight and retake cities through continuing co-location combat.
That is not evidence of new strategic attack decisions. In this run NPCs mainly
chose development, policies, defense and diplomacy, citing shortages and Cao Cao's
strength. The sample demonstrates working capture mechanics but **does not pass
an NPC proactive-aggression criterion**. It does not establish that all factions,
scenarios, budgets and personality settings are always passive.

## Execution evidence

| Engine function | Q1 | Q2 | Q3 | Q4 | Q5 | Q6 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| TurnController.execute_turn | 1 | 1 | 1 | 1 | 1 | 1 |
| MapEngine.load_territories | 1 | 1 | 1 | 1 | 1 | 1 |
| CharacterEngine.load_characters | 1 | 1 | 1 | 1 | 1 | 1 |
| DomesticEngine.process_season | 1 | 1 | 1 | 1 | 1 | 1 |
| MilitaryEngine.resolve_battle | 1 | 2 | 3 | 4 | 4 | 4 |
| calculate_loyalty_change | 0 | 0 | 0 | 10 | 0 | 0 |

The separate control regressions verify actual governor/production differences,
policy effects, partial troop conservation and ownership round trips. Function
counts alone are not assertions that every module affects every turn.

## Model and repair behavior

The final run logged 6 primary advisor calls and 6 bounded advisor-repair calls.
All six turns yielded executable persisted choices. A missing custom tier or an
invalid secondary choice was repaired without modifying already valid choices.
There were 24 completed NPC decision calls and one failed NPC call, which used the
existing heuristic fallback. A completed provider call can still be semantically
invalid; these counters are transport/audit statuses, not strategic quality scores.

Earlier failed local attempts found missing custom choices, redundant enactment
of active policies, and a `source_text` metadata mismatch that could empty the
baseline. These were fixed and regression tested before this final fresh run.
The runner now rejects a persisted fallback baseline even if the quarter advanced.

## Interpretation and next steps

Do not force an attack every turn to improve the metric. Add legal candidate
construction, resource forecasts, multiple enemy-response assumptions and
personality-weighted utility, then evaluate offensive opportunities against
inaction. Track attempted attacks, actual dispatches, battles, captures, losses
and objective progress separately. Continued combat and newly chosen aggression
are different metrics.

`docs/testing/v2-engine-evidence.md` maps the Python call chain and regression
coverage. `docs/design/shared-strategy-planner.md` specifies a decision packet and
optional retrieval architecture. Raw local evidence is in the parent workspace:
`internal/histrategy/live-runs/2026-12-10-v2-pr-verified.json`; only this concise
summary is included in the application PR.
