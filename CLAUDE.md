# Histrategy development guide

Follow [AGENTS.md](AGENTS.md) for Python comment and docstring conventions.

## Local development

```bash
python -m pip install -e ./histrategy-engine -e '.[web,db]' pytest
python -m uvicorn histrategy.server.api:create_app --factory
python -m pytest tests/ histrategy/tests/ -m 'not llm_e2e'
```

Use a temporary `HISTRATEGY_DATA_DIR` for local runs that write game state. Keep live LLM checks separate from the offline regression suite.

## Architecture

- `histrategy/server/api.py` exposes the web API. Single-player and multiplayer rooms use the same quarterly resolver.
- `histrategy-engine/` provides the rules and state models for deterministic settlement. V3 is the default and adds LLM-assisted macro simulation and narrative. Set `HISTRATEGY_ENGINE=v2` to select deterministic settlement explicitly.
- `histrategy/llm/adapter.py` configures the model provider. See `.env.example` for configuration.
- `scenarios/<id>/` contains rules, prompts, and scenario knowledge. Use canonical scenario IDs such as `three-kingdoms` and `rome-triumvirate`.
- `histrategy/db/` persists web rooms and turn history. The in-process engine also supports local JSON saves.
