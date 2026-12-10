# Deterministic settlement and narrative contract

## Scope

V2 is the preferred settlement baseline for evaluating deterministic world rules.
Advisor and NPC decision models propose commands; the chronicle reads settled facts.
V3 remains supported for historical compatibility. No macro model proposals enter the chronicle as facts.

## Narrative input

- One shared prompt builder for streaming and synchronous paths.
- Persist the full settlement receipt for auditing. Project a readable, bounded-by-domain view:
  intended orders (not execution evidence), final ownership, recorded battle outcome and losses,
  final faction resources and changes, recorded historical events.
- Prefer frozen receipt values over current live state or earlier baseline values.
- Do not include raw audit graphs, command IDs, model proposals, or redundant state snapshots.
- Missing evidence is unknown, not proof that an action succeeded or failed.
- Legacy turns without a receipt use partial baseline evidence.
- Preserve localized faction and territory names and exact numeric changes.

## Acceptance and follow-up

Test both prompt paths for equality, frozen values after subsequent world mutations,
valid and rejected graph battles, and V2 API settlement with persisted receipts.
A real provider benchmark is separate: compare prompt tokens, latency, factual errors
and key-event recall on identical receipts.

V2 is not yet proven replay-deterministic: randomness must be injected/seeded and
all operations must have explicit command execution receipts. Diplomacy, climate,
political and other event coverage requires authoritative event records, not inferred
model proposals. A complete simulation specification should cover those domains and
transactional settlement/retry before retiring V3.

## Local verification (2026-12-09)

The V2 API integration test starts a Three Kingdoms game, submits a persisted
validated defense proposal, checks the settlement receipt against the reloaded
world, consumes the narrative SSE endpoint and checks the saved chronicle.
Chinese and English regression tests also compare enum and serialized seasons
and ensure an offline chronicle uses frozen resources (including zero morale)
when live state changes.

Full local suite with `HISTRATEGY_ENGINE=v2`, an isolated SQLite database,
`PYTHONPATH=.:histrategy-engine/src`, and `pytest --import-mode=importlib -q`:
908 passed, 1 skipped. Ruff passed. No external LLM quality benchmark was run.
