# Histrategy development instructions

## Python comments

- Prefer English for new or substantially edited comments and docstrings in Python files under `histrategy/` and `histrategy-engine/`, including nested packages and tests.
- When editing a block of code, translate nearby comments to English if doing so helps explain the change. Leave unrelated comments alone.
- Keep localized player-facing text, historical quotations, and scenario terminology in their intended language.

## Simulation design and scenario calibration

- Histrategy is a quarterly macro simulation of factions and their strategic decisions. Prefer aggregate, interpretable state and deterministic settlement. Officer-level or other tactical simulation should be introduced only when it materially changes strategic outcomes.
- Geographic routes, local forces, alliances, and strategic chokepoints already provide meaningful constraints. Be very cautious about adding further spatial or political micro constraints or operations that require players to micromanage individual cities, armies, or officers. Prefer strategic orders with automatic allocation and transparent results.
- Use one faction-level public support score (`morale_actual`) for popular and political support; the legacy legitimacy name is a compatibility alias. Army morale belongs to military formations and is automatically settled from combat and supply conditions.
- A quarter is a strategic planning horizon. Prefer resolving long movements within it where feasible. Use the existing territory graph to assess access through roads, hostile forces, and controlled passes and crossings. Distance, difficult terrain, weather, and supply can affect travel time, grain consumption and attrition. Do not impose arbitrary per-quarter tile limits or universal reachability without historically motivated evidence and gameplay tests.
- Keep shared settlement algorithms scenario-independent. Store historically variable coefficients, costs, units and opening assumptions in the relevant scenario configuration (`knowledge/initial_state.json`, `rules/economy.yaml`, `rules/military.yaml`). Preserve other scenarios' behavior when calibrating one scenario and run comparative regression checks. Keep units consistent through settlement, persistence, and presentation; explicitly version changes that would reinterpret saved states.
- Calibrate peaceful openings against deterministic normal-year and multi-year runs, with stable troop totals, plausible population growth, recurrent seasonal food balances, and sustainable fiscal flows. Distinguish historical observations and uncertainty ranges from gameplay calibration. Document the sources, units, assumptions, and reproducible test cases when changing parameters; do not infer historical stock levels from gameplay balance alone.

## Branch and commit discipline

- Check `git branch --show-current` and `git status --short` before editing; use the branch requested for the task.
- Before starting development, fetch the latest `origin/main` and base the work on it while preserving any existing local changes.
- Never bypass hooks with `--no-verify`, a disabled hooksPath, or equivalent environment overrides. Fix failures or report the blocker.
- `.githooks/pre-commit` runs Ruff without auto-fixing and the full pytest suite. Install with `git config core.hooksPath .githooks`. Existing failing tests block commits until fixed; do not remove or skip them merely to commit.

## Analytics authorization boundary

- The Orchestrator owns user authentication and ADMIN authorization. Analytics routes must not accept or forward `user_id` or `user_role`; they use only the trusted service-to-service credential and remain game-level.
- If user-level analytics is ever needed, aggregate, minimize, and anonymize it at the Orchestrator.
- This principle does not change existing gameplay endpoints, which currently use user context and `host_user_id`; preserve that behavior unless separately reviewed.

## Referencing files and tests

- Use exact repository-relative file paths and test names in reviews and reports. Avoid nicknames and invented abbreviations for files or test groups.
