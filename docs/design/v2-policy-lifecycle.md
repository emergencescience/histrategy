# V2 policy lifecycle

The advisor and each NPC decision call select policy actions. The macro simulator
is not needed for policy enactment or recurring effects.

The canonical catalog and lifecycle live in
`histrategy-engine/src/histrategy_engine/policies.py`. The unused
`histrategy/engine/policy_evaluator.py` has been removed. Its old localized-name
bonuses are not automatically migrated: legacy political events are not evidence
that a faction enacted a catalog policy.

## Model contract

Council proposals and NPC decisions may contain `enact_policy` and
`repeal_policy` commands with exactly one parameter, `policy_id`. The output
schemas constrain that ID to the catalog. Models receive bilingual descriptions,
costs, duration, effects, active state, and eligibility blockers. A policy need
not be proposed if none helps. Existing scenario-specific tactical commands
remain available.

Recommendations do not change state. Council choices use the existing persisted
proposal ID and stale-state validation. A shadow state validates ordered policy
actions, including repeal followed by enactment and cumulative costs. The
settlement engine repeats those checks against current state. Parameter values
cannot override catalog mechanics. Policy actions bind to the deciding faction.

## Settlement

Before seasonal production, TurnController expires policies and executes policy
actions in order. New policies affect the current settlement. Duplicate enactment
is rejected without charging again. Policies in one category conflict; switching
requires an explicit repeal before enactment. Only active, settled factions can
use policies. Territory requirements use live ownership.

Production and tax multipliers apply in DomesticEngine before food balance,
population growth, and unrest calculations. They multiply seasonal flows, never
stored food or treasury. Effects from different categories multiply, in stable ID
order. Morale applies once per faction per season and is bounded to 0–100.

Initial programs are intentionally generic across scenarios:

| ID | Initial treasury cost | Recurring effects | Duration |
| --- | ---: | --- | --- |
| `agricultural_settlement` | 300 | Food production +10%, tax revenue -5% | Until repealed |
| `irrigation` | 800 | Food production +15% | Until repealed |
| `tax_relief` | 0 | Tax revenue -20%, morale +2 | Until repealed |
| `trade_monopoly` | 200 | Tax revenue +15%, morale -2 | Until repealed |
| `emergency_taxation` | 0 | Tax revenue +25%, morale -4 | Two settlements |

The final three share the taxation category. Scenario-restricted definitions can
use the catalog's `scenarios` field. Constants are initial balance settings, not
historical estimates.

## Persistence and reporting

`FactionState.policies` is part of the canonical world snapshot. Each entry stores
its status and activation/expiry turn. The legacy world serializer also restores
it. `policy_state` is a current-state projection for API consumers; quarterly
world/game snapshots and receipts retain history. Projection writes share the
outer settlement transaction and replace earlier catalog rows so revoked or
expired policies cannot appear active. The legacy automatic four-quarter expiry
does not apply to catalog policies.

Policy lifecycle events, rejected actions, production deltas, and morale effects
are recorded in the baseline and settlement receipt. Narrative prompts and the
deterministic report receive those facts. Legacy v3 model-derived policy records
remain separate and do not gain catalog mechanics by name matching.

## Intent precompute

`HISTRATEGY_PRECOMPUTE_INTENT` defaults to true and retains an explicit false
opt-out. Persisted council proposals already include executable commands and do
not need a second intent parse or precompute call. The cache remains useful for
legacy suggestion paths; cache hits still require live validation.

## Verification

`tests/test_v2_policies.py` exercises council proposal persistence and selection,
NPC structured generation, v2 settlement without macro simulation, production
modifiers, one-time costs, serialization, ordered switches, affordability,
expiry, repeal, unknown IDs, scenery factions, database projection rollback,
and authoritative receipts. Model calls are mocked; production model behavior
and game balance require separate live evaluation.
