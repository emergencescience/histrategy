"""RuleInterpreter — safe formula evaluation from YAML rule configs.

All formulas are loaded from YAML files and evaluated with restricted
globals to prevent arbitrary code execution. Only basic math operations
and a small set of allowed functions are available.
"""

from __future__ import annotations

import logging
import math
import os
from pathlib import Path

import yaml

# Allowed functions in formula evaluation
_ALLOWED_FUNCTIONS = {
    "sqrt": math.sqrt,
    "abs": abs,
    "min": min,
    "max": max,
    "round": round,
    "int": int,
    "float": float,
}

# Safe globals: __builtins__ is empty to prevent imports and dangerous ops
_SAFE_GLOBALS = {"__builtins__": {}}
_SAFE_GLOBALS.update(_ALLOWED_FUNCTIONS)

_logger = logging.getLogger("histrategy_engine.rules")


def _resolve_dotted_key(data: dict, key_path: str):
    """Resolve a dotted key path like 'food_consumption.constants.civilian_per_capita'."""
    parts = key_path.split(".")
    current = data
    for part in parts:
        if isinstance(current, dict):
            current = current[part]
        elif isinstance(current, list):
            current = current[int(part)]
        else:
            raise KeyError(key_path)
    return current


class RuleInterpreter:
    """Safe evaluator for YAML-defined game formulas.

    Loads rules from YAML files in a directory and evaluates
    string expressions with injected variables.
    """

    def __init__(self, rules_dir: str | None = None, *, scenario: str = "three-kingdoms"):
        """Load scenario-owned economy rules; an explicit directory is isolated.

        Other scenarios inherit the reference mechanics and may override parameters.
        Wheel/sdist builds include generated resources from the canonical sources.
        """
        self._rules: dict = {}
        if rules_dir is not None:
            self._rules_dir = Path(rules_dir)
            self._load_directory(self._rules_dir)
            return
        root = self.scenario_root()
        if Path(scenario).name != scenario or scenario in {"", ".", ".."}:
            raise ValueError("Invalid scenario ID")
        selected = root / scenario / "rules"
        if not (root / scenario).is_dir():
            raise FileNotFoundError(f"Unknown scenario: {scenario}")
        self._rules_dir = selected
        # Historical event rules remain engine-owned until their separate migration.
        self._load_directory(Path(__file__).parent)
        base = root / "three-kingdoms" / "rules" / "economy.yaml"
        self._load_file(base)
        override = selected / "economy.yaml"
        if scenario != "three-kingdoms" and override.is_file():
            # Military YAML has a different schema and may reuse root names.
            # Do not flatten unrelated rule families into the economy mapping.
            self._load_file(override)
        climate = selected / "climate.yaml"
        if climate.is_file():
            self._load_file(climate)
        military = selected / "military.yaml"
        if military.is_file():
            with military.open(encoding="utf-8") as handle:
                military_rules = yaml.safe_load(handle) or {}
            for name in ("quarterly_march", "campaign_environment", "regional_diplomacy"):
                if name in military_rules:
                    self._rules[name] = military_rules[name]

    @staticmethod
    def scenario_root() -> Path:
        override = os.environ.get("HISTRATEGY_SCENARIOS_DIR")
        if override:
            root = Path(override)
        else:
            root = Path(__file__).resolve().parents[4] / "scenarios"
            if not root.is_dir():
                root = Path(__file__).resolve().parents[1] / "_scenario_data"
        if not (root / "three-kingdoms" / "rules" / "economy.yaml").is_file():
            raise FileNotFoundError(f"Scenario economy rules missing under {root}")
        return root

    def _load_directory(self, directory: Path) -> None:
        if not directory.is_dir():
            raise FileNotFoundError(f"Rule directory missing: {directory}")
        for path in sorted(directory.glob("*.yaml")):
            self._load_file(path)

    def _load_file(self, path: Path) -> None:
        with path.open(encoding="utf-8") as stream:
            data = yaml.safe_load(stream)
        if not isinstance(data, dict):
            raise ValueError(f"Rule file must contain a mapping: {path}")
        self._merge(self._rules, data)

    @classmethod
    def _merge(cls, target: dict, overrides: dict) -> None:
        for key, value in overrides.items():
            if isinstance(value, dict) and isinstance(target.get(key), dict):
                cls._merge(target[key], value)
            else:
                target[key] = value

    @property
    def rules(self) -> dict:
        """Access the loaded rules dict (for debugging)."""
        return self._rules

    def get_constant(self, key_path: str, default=None):
        """Retrieve a constant value by dotted key path.

        Example:
            interpreter.get_constant("food_consumption.constants.civilian_per_capita")
            → 0.02
        """
        try:
            return _resolve_dotted_key(self._rules, key_path)
        except (KeyError, TypeError, IndexError):
            if default is not None:
                return default
            raise KeyError(f"Constant not found: {key_path}") from None

    def evaluate(self, formula_key: str, variables: dict | None = None) -> float:
        """Evaluate a named formula with injected variables.

        Args:
            formula_key: Dotted path to the formula, e.g.
                "food_consumption.civilian_formula"
            variables: Dict of variable name → value for substitution

        Returns:
            The evaluated result as a float.

        Raises:
            KeyError: If the formula key is not found.
            ValueError: If the formula fails to evaluate safely.
        """
        try:
            formula_str = _resolve_dotted_key(self._rules, formula_key)
        except (KeyError, TypeError):
            raise KeyError(f"Formula not found: {formula_key}") from None

        if not isinstance(formula_str, str):
            return float(formula_str)

        # Inject variables into safe eval context
        local_vars = dict(_SAFE_GLOBALS)
        if variables:
            local_vars.update(variables)

        try:
            result = eval(formula_str, {"__builtins__": {}}, local_vars)
            _logger.debug(
                "Evaluated rule: %s | Formula: %s | Vars: %s | Result: %f",
                formula_key,
                formula_str,
                variables,
                float(result),
            )
        except Exception as e:
            raise ValueError(
                f"Failed to evaluate formula '{formula_key}': {e}\n"
                f"  Formula: {formula_str}\n"
                f"  Variables: {variables}"
            ) from e

        return float(result)

    def get_thresholds(self, key_path: str) -> list[dict] | None:
        """Retrieve threshold list (e.g., tax morale thresholds)."""
        try:
            return _resolve_dotted_key(self._rules, key_path)
        except (KeyError, TypeError, IndexError):
            return None
