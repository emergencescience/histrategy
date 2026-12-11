# V2 simulation wiring fixes — 2026-12-10

## Changes

- TurnController loads the current world territories into MapEngine at each turn,
  including changed topology after reload. Pathfinding and terrain/fortification
  calculations now use the actual scenario graph.
- Movement selects troops at the explicit source, validates ownership, quantity
  and unit type, and detaches only the requested force. Failed routing leaves
  armies untouched. Successful transfers consolidate friendly reinforcements;
  partial departures do not duplicate commanders.
- Movement and rejected command outcomes are included in baseline results,
  settlement receipts, narrative evidence, and readable reports. An impossible
  attack now reports its reason instead of disappearing.
- Proportional LLM-change clamps only run when a macro simulation contributes a
  delta. V2 deterministic food consumption and battle losses are no longer
  overwritten by those stock-preservation rules. Existing nonnegative bounds and
  deterministic economic penalties still apply.

These changes restore combat execution; they do not guarantee that an attacker
captures a defended city. Insufficient troops and unavailable routes remain
explicitly rejected orders.

## NPC and prompt contracts

NPC structured output reuses the advisor's command grammar, territory catalog,
and policy IDs. NPC levies/demobilization retain schema branches for their
existing recruitment phase. The server validates model output and canonicalizes
territory aliases before execution. Legacy types remain readable for saved data.

NPC prompts no longer duplicate the available-command list. Strategic examples
use canonical parameter names. The Southern Ming section was removed from the
Three Kingdoms prompt. All existing `scenarios/*/prompts/*_en.md` files are checked
for CJK text by regression tests; mixed-language titles and instructions were
translated. NPC output allowance was increased to 1,600 tokens to accommodate
structured commands without changing the prompt's brevity requirements.

## Verification

`tests/test_v2_multiturn_audit.py` covers:

- Four turns of deterministic economy and policy effects against a control.
- Adjacent Xinye-to-Wancheng attack entering real combat (former expected failure).
- Partial source-specific transfer and troop conservation.
- Atomic rejection of insufficient troops and readable failure receipts.
- V2 starvation without a proportional food floor.
- Live graph refresh and disconnected movement rejection.
- Four single-player API turns with persisted attack proposals, actual battles,
  committed baseline outcomes and room reloads. NPC choices in this regression
  are controlled; the deterministic engine and database path are real.

`tests/test_prompt_contracts.py` covers prompt language isolation, removal of
foreign scenario content, shared action constraints, invalid model actions,
and canonicalization of schema-advertised territory aliases.

Current full-suite validation is recorded in the PR; Ruff and diff checks pass.

The separate live-model replay exercised real combat in quarters 2 and 3. It also
encountered invalid model JSON, including council responses requiring a retry and
NPC responses falling back to heuristics. These are recorded as model failures,
not deterministic engine successes. See the separate live-run evidence for the
final replay status. No production room was used.

The live replay settled three quarters. The fourth council failed after three
attempts, so no fourth live-model settlement is claimed. Raw evidence:
`internal/histrategy/live-runs/2026-12-10-v2-fixed-replay.json` in the parent repository.

## Subsequent reliability fixes

The current PR also binds live characters, accepts schema-advertised `source_text`
command provenance, repairs invalid/missing council choices once with detailed
feedback, and supplies local army availability to both decision paths. The new
six-quarter replay completed; see `docs/testing/v2-live-results.md`. The stopped
three-quarter replay above is historical pre-repair evidence.
