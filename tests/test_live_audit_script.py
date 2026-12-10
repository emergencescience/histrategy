"""Importing the opt-in live runner must not read credentials or make calls."""

import importlib.util
from pathlib import Path


def test_live_runner_import_has_no_model_or_database_side_effects(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("HISTRATEGY_DATABASE_URL", raising=False)
    path = Path(__file__).resolve().parents[1] / "scripts/e2e_v2_aggressive.py"
    spec = importlib.util.spec_from_file_location("audit_runner", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert callable(module.main) and callable(module.run)
    import os

    assert "HISTRATEGY_DATABASE_URL" not in os.environ
