# V2 settlement consistency verification (2026-12-11)

This change addresses five failures found while auditing an existing production
campaign. Verification uses fresh local fixtures and temporary SQLite databases.
No production room, snapshot, historical turn, or scenario population constant
is rewritten. No live model calls are required or made.

## Settlement contracts

- Allied armies may share a location without fighting or changing ownership.
  An attack on an ally returns `allied_target` before any troop movement.
  Either side's alliance list protects asymmetric legacy saves. An explicit
  `break_alliance` processed this turn permits subsequent combat.
- Seasonal food is pooled within a faction: opening stocks plus harvest and
  off-territory food cover civilian/military demand. Population mortality and
  food-related unrest depend on actual unmet rations, not negative seasonal
  production balance. Fully supplied low-yield seasons use the existing slow
  population-growth rule. This assumes internal grain distribution; the game
  does not yet model territorial granaries or transport bottlenecks.
- Local tax/harvest/stability morale effects are population-weighted and applied
  once per faction. Policy, diplomacy and fiscal effects remain separate,
  intentional sources. Population weighting uses opening territorial population.
- The baseline records food demand, production, consumption and unmet rations.
  The quarterly penalty phase owns military starvation losses and morale loss,
  scaled by the unmet fraction. The old baseline 15% troop / 5% population famine
  pass is removed. A zero closing stock with fully met rations is not starvation.
  Bankruptcy and low-morale penalties remain distinct mechanisms.
- All actors' `recruit` orders use `MilitaryEngine.apply_territory_recruitment`,
  including unit price, immediate food cost, ownership/resource checks and one
  territorial budget per turn. Recruitment requires a named territory in the
  response schema. Explicit `conscript` and `disband` orders also share an
  actor-independent phase and cumulative per-turn budgets. The separate cheap
  NPC recruitment phase no longer runs.
- Morale-only fiscal penalties appear in narrative evidence even when no troops
  are lost. Frozen scenery factions report their trial economy as unapplied,
  with zero applied food/tax income.

## Regression tests

`tests/test_v2_settlement_consistency.py` verifies stocked winter survival,
exactly sufficient rations, proportional real-shortage mortality/attrition,
shared stocks, morale independence from map partitioning, morale-only receipts,
asymmetric alliances, same-turn diplomacy, explicit alliance termination, and
unapplied scenery income.

`tests/test_recruitment_boundary.py` compares player/NPC infantry and navy costs,
food and troop outcomes; checks the complete resolver applies recruitment once;
and verifies repeated levies cannot reset their per-turn budget.

`histrategy-engine/tests/test_balance_and_legitimacy.py` now checks actual ration
shortfall and the division of responsibility between baseline and penalty phase.
Its previous expectations encoded winter mortality with grain still in store
and a separate 15% baseline troop-loss pass.

Full suite: **968 passed, 1 skipped**. Ruff and `git diff --check` pass. Existing
warnings concern dependency deprecations, not failed simulation assertions.

## Multi-turn verification

1. **20-quarter stocked control:** a fresh Three Kingdoms single-player world
   with food/cash reserves, and Wu troops co-located with allied Liu Bei troops
   in Jiangxia. Each turn runs `QuarterlyResolver` and serializes/deserializes
   the world. No allied battles or ownership changes occur; food balances match
   the baseline; stocked populations do not suffer seasonal hunger mortality.
2. **Four-quarter API campaign:** actual FastAPI single-player start/command
   routes, isolated SQLite, structured player attacks on Wancheng each turn,
   scripted Cao recruitment and Wu allied reinforcements. All four attacks
   reach combat and persist their receipts. Cao recruitment is applied exactly
   once each turn; Wu/Liu Bei allied reinforcements never fight. Model generation
   is stubbed so this verifies settlement and persistence, not advisor quality.
3. **Capture control:** an overwhelming, explicitly constructed attack captures
   Wancheng, updates the receipt and survives world-state serialization. This
   fixture verifies capture mechanics independently of historical force balance.
4. **20-quarter default-resource observation:** a separate fresh Three Kingdoms
   world, no orders or replenishment, normal climate rolls, local database and
   a save reload each quarter. Actual shortfalls still occur: Cao in quarter 17;
   Liu Bei in 6, 8, 9, 10, 13, 16, 17; Wu in 8, 9, 12, 13, 16, 17 in this run.
   After quarter 20 troops were respectively 148,974 / 9,129 / 45,270, rather
   than all remaining unchanged. This observation is not a fixed historical
   calibration target or a guarantee of exact replay across future rule versions.

The default-resource observation shows that maintaining an army can still exhaust
supplies. These repairs do not establish historical accuracy of population scale,
annual demographic growth, army-to-population ratios, wages, or food production.
Those require a separate versioned calibration exercise, with historical ranges
and sensitivity analysis rather than silently multiplying resources in old saves.

## Reproduce

From `apps/histrategy`, use a disposable database:

```bash
HISTRATEGY_DATABASE_URL=sqlite:////tmp/histrategy-settlement-check.db \
PYTHONPATH=.:histrategy-engine/src .venv/bin/python -m pytest \
  --import-mode=importlib -q tests/test_v2_settlement_consistency.py \
  tests/test_recruitment_boundary.py tests/test_v2_multiturn_audit.py
```

The pre-commit hook runs Ruff and the entire test suite with a fresh temporary
SQLite database. The default-resource observation was an additional local run,
not a live-model evaluation and not a production migration.
