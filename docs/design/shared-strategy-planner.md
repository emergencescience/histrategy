# Shared strategy planning for advisor and NPC decisions

## Proposed boundary

Share a strategy service, while keeping human and NPC adapters. Human advice
returns alternatives and waits for selection; an NPC selects and submits a plan.
Both paths should use one validated action registry, candidate representation,
forecast engine, scoring model, and settlement contract. They should not share
an unconditional auto-submit workflow or gain additional hidden intelligence.

The current change shares the advisor action schema with NPC structured output,
including scenario territory and policy enums. NPC recruitment additionally
supports conscript/disband through its existing dedicated domain phase. Saved
legacy command names remain readable. This is a contract improvement, not an
implementation of the planner described below.

## Planning stages

1. Build an actor-specific observable state and explicit goals. Human goals come
   from the user; NPC goals come from scenario objectives and personality. Never
   use enemy private state that the actor cannot observe.
2. Generate legal candidates deterministically: defend threatened cities,
   concentrate forces, recruit within budget, attack neighboring targets,
   improve production, change policy, or negotiate. Apply resource, geography,
   policy-conflict, and ownership constraints before forecasting.
3. Simulate each candidate on isolated copies for two to four quarters. The
   planning interface must be pure: no database writes, real LLM calls, room
   advancement, audit logging, or shared-state mutation. Reuse the actual engine
   rules through an extracted transition function, not a second economic model.
4. Evaluate survival, food coverage, treasury, losses, territorial value, legitimacy,
   and goal progress. Personality changes weights and risk tolerance. Compare
   several plausible enemy reactions and uncertain enemy strengths; use expected
   utility plus downside risk rather than assuming perfect enemy predictions.
5. Return ranked plans with executable commands, forecast ranges, costs, rejection
   reasons, and a state/rules version. The LLM explains alternatives and maps goals
   into the bounded objective vocabulary. It does not invent mechanical bonuses
   or forecast facts.
6. Human adapters show alternatives; NPC adapters select by utility/risk. Both
   submit through the same live revalidation and authoritative settlement path.

## Incremental rollout

Start with one-turn military feasibility and a no-action baseline. Check that an
attack can reach its target and that losses, garrison commitments, recruitment,
and food costs are visible. Then introduce bounded beam search over two to four
quarters, retaining only a small number of legal branches per step. Keep opponents
simple and deterministic initially; add multiple response scenarios later.

Do not describe this as an optimal strategy solver. Forecasts depend on incomplete
information, the scoring function, and the search budget. Report the best evaluated
candidate and its assumptions. Test choices against stronger/weaker neighbors,
starvation, simultaneous orders, retreats, and alliance changes.

Cache forecasts by observable state hash, goal weights, scenario/rules version,
and search settings. Revalidate selected plans at execution. Keep the existing
LLM policy/goal interpretation outside the inner simulation loop.

## User-prompt data contract

Keep scenario identity, strategy principles and personality interpretation in the
system prompt. Build a bounded, versioned decision packet in the user message:

- `actor`: faction ID, personality/risk weights, explicit short/medium-term goals.
- `observation`: own local units and resources; only permitted enemy estimates,
  with their observation turn and uncertainty. Do not label actual enemy private
  treasury or troop counts as estimates. The current legacy NPC world-intelligence
  formatter needs a separate visibility audit before claiming full fog-of-war.
- `constraints`: source availability, legal neighbors, allies, movement order,
  recruitment timing, policy conflicts, budgets, and rejected candidate reasons.
- `candidates`: stable IDs, concrete validated orders, required resources and a
  state/rules hash. Include a defend/no-action baseline and alternatives.
- `forecasts`: per-candidate horizon, resource/loss/territory ranges, score
  components, enemy-response assumptions and evidence IDs. Omit these fields when
  no deterministic rollout exists; never ask the model to invent them as facts.
- `memory`: bounded facts from committed receipts: failed assaults, observed
  losses, broken alliances and outstanding plans.
- `retrieved_context`: optional scenario facts with source IDs, era, validity and
  visibility labels. These cannot override observed state or engine rules.

The model should return candidate IDs and explanations citing packet evidence.
Server validation must bind those IDs to the current state hash. A stable response
schema can use a candidate-ID string with server-side membership validation;
regenerating per-turn schema enums is optional and may reduce prompt-cache reuse.
Human and NPC adapters use the same packet; only selection and presentation differ.

This PR adds a small shared `military_decision_context` to both advisor and NPC
user prompts: owned units by source, public adjacent non-allied targets, and
execution-order constraints. It is explicitly not a forecast or full planner.

## Graph retrieval versus GraphRAG

For current ownership, paths, available troops and policy effects, use exact
queries against the authoritative world graph. That data is already structured;
LLM graph extraction and embedding retrieval add no necessary correctness.

GraphRAG may help retrieve scenario-specific character/faction relationships,
long-lived promises and multi-hop political context from a large historical
corpus. Start with deterministic one/two-hop retrieval and ordinary source
retrieval; evaluate whether it changes decision quality before indexing a large
corpus. Microsoft GraphRAG's local search combines extracted graph entities and
source text; global search aggregates community reports and is resource-intensive:
https://microsoft.github.io/graphrag/query/overview/

Keep historical possibilities separate from committed game events. Use scenario,
era, actor visibility and evidence provenance filters. Retrieval should supply
background to candidate generation/explanation, not replace numerical rollouts,
become a second world-state store, or guarantee a predicted victory.
