# Histrategy development instructions

## Python comments

- Prefer English for new or substantially edited comments and docstrings in Python files under `histrategy/` and `histrategy-engine/`, including nested packages and tests.
- When editing a block of code, translate nearby comments to English if doing so helps explain the change. Leave unrelated comments alone.
- Keep localized player-facing text, historical quotations, and scenario terminology in their intended language.

## Branch and commit discipline

- Check `git branch --show-current` and `git status --short` before editing; use the branch requested for the task.
- Never bypass hooks with `--no-verify`, a disabled hooksPath, or equivalent environment overrides. Fix failures or report the blocker.
- `.githooks/pre-commit` runs Ruff without auto-fixing and the full pytest suite. Install with `git config core.hooksPath .githooks`. Existing failing tests block commits until fixed; do not remove or skip them merely to commit.

## Referencing files and tests

- Use exact repository-relative file paths and test names in reviews and reports. Avoid nicknames and invented abbreviations for files or test groups.
