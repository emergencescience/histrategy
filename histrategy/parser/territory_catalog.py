"""Scenario-derived territory aliases and LLM output schemas.

The catalog is the boundary between player-facing place names and canonical
territory IDs. Models may only emit values advertised by the schema, while the
server remains responsible for exact resolution and rejection.
"""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_log = logging.getLogger("histrategy.territory_catalog")

TERRITORY_PARAM_KEYS = (
    "territory",
    "target_territory",
    "source_territory",
    "destination",
    "from_territory",
    "to_territory",
)


def normalize_place_name(value: str) -> str:
    """Normalize exact place-name matching without fuzzy geographic guesses."""
    normalized = unicodedata.normalize("NFKC", value).casefold()
    return re.sub(r"\s+", " ", normalized).strip()


@dataclass
class TerritoryCatalog:
    """Accepted names for one scenario, with fail-closed exact resolution."""

    aliases: dict[str, str]
    ambiguous: frozenset[str] = frozenset()
    names_by_id: dict[str, tuple[str, ...]] | None = None

    @property
    def ids(self) -> tuple[str, ...]:
        return tuple(sorted(set(self.aliases.values())))

    @property
    def accepted_values(self) -> list[str]:
        canonical = sorted(set(self.ids))
        canonical_keys = {normalize_place_name(value) for value in canonical}
        alternate = {
            name
            for names in (self.names_by_id or {}).values()
            for name in names
            if normalize_place_name(name) not in canonical_keys and normalize_place_name(name) not in self.ambiguous
        }
        return canonical + sorted(alternate, key=lambda value: (normalize_place_name(value), value))

    def resolve(self, value: Any) -> str | None:
        if not isinstance(value, str):
            return None
        key = normalize_place_name(value)
        if not key or key in self.ambiguous:
            return None
        return self.aliases.get(key)

    def names_for(self, territory_id: str) -> tuple[str, ...]:
        if self.names_by_id is not None:
            return tuple(
                name
                for name in self.names_by_id.get(territory_id, (territory_id,))
                if normalize_place_name(name) not in self.ambiguous
            )
        return tuple(value for value in self.accepted_values if self.resolve(value) == territory_id)


def _scenario_records(scenario: str | None) -> tuple[list[dict], dict[str, list[str]]]:
    if not scenario:
        return [], {}
    knowledge_dir = Path(__file__).resolve().parents[2] / "scenarios" / scenario / "knowledge"
    records: list[dict] = []
    sidecar: dict[str, list[str]] = {}
    try:
        territory_file = knowledge_dir / "territories.json"
        if territory_file.exists():
            with territory_file.open(encoding="utf-8") as handle:
                loaded = json.load(handle)
            if isinstance(loaded, list):
                records = [record for record in loaded if isinstance(record, dict)]
        alias_file = knowledge_dir / "territory_aliases.json"
        if alias_file.exists():
            with alias_file.open(encoding="utf-8") as handle:
                loaded_aliases = json.load(handle)
            if isinstance(loaded_aliases, dict):
                sidecar = {
                    str(territory_id): [str(alias) for alias in values if str(alias).strip()]
                    for territory_id, values in loaded_aliases.items()
                    if isinstance(values, list)
                }
    except (OSError, ValueError) as exc:
        _log.warning("Unable to load territory catalog for %s: %s", scenario, exc)
    return records, sidecar


def _world_ids(world_state: Any) -> set[str]:
    territories = getattr(world_state, "territories", None)
    if not isinstance(territories, Mapping):
        return set()
    return {str(territory_id) for territory_id in territories}


def load_territory_catalog(
    scenario: str | None = None,
    world_state: Any = None,
    legacy_aliases: Mapping[str, str] | None = None,
) -> TerritoryCatalog:
    """Build an isolated catalog from scenario data and the live map.

    Scenario records and the optional alias sidecar are authoritative. Legacy
    mappings fill only names not already declared, and are filtered to IDs on
    the current map so one scenario cannot leak aliases into another.
    """
    records, sidecar = _scenario_records(scenario)
    record_by_id = {
        str(record.get("id", "")).strip(): record for record in records if str(record.get("id", "")).strip()
    }
    live_ids = _world_ids(world_state)
    scenario_ids = set(record_by_id) | set(sidecar)
    ids = live_ids or scenario_ids

    declarations: list[tuple[str, Iterable[str]]] = []
    names_by_id: dict[str, tuple[str, ...]] = {}
    for territory_id in sorted(ids):
        record = record_by_id.get(territory_id, {})
        names = [territory_id]
        for field in ("name", "name_en"):
            value = record.get(field)
            if isinstance(value, str) and value.strip():
                names.append(value.strip())
        for field in ("cities", "aliases"):
            values = record.get(field)
            if isinstance(values, list):
                names.extend(str(value).strip() for value in values if str(value).strip())
        # A saved room keeps its own historical territory IDs and names even
        # when a later scenario version merges two districts into one node.
        if live_ids and territory_id not in record_by_id:
            live_territory = world_state.territories[territory_id]
            live_name = getattr(live_territory, "name", None)
            if live_name:
                names.append(live_name)
        names.extend(sidecar.get(territory_id, []))
        unique_names = tuple(dict.fromkeys(name for name in names if name))
        names_by_id[territory_id] = unique_names
        declarations.append((territory_id, unique_names))

    if not declarations and legacy_aliases:
        for alias, territory_id in legacy_aliases.items():
            territory_id = str(territory_id)
            if str(alias).strip() and territory_id and (not ids or territory_id in ids):
                declarations.append((territory_id, (str(alias), territory_id)))

    if live_ids:
        # Prefer the saved district's exact name if it still exists separately.
        live_only_names = {
            normalize_place_name(name): tid
            for tid in live_ids - set(record_by_id)
            for name in names_by_id.get(tid, ())
        }
        declarations = [
            (tid, [name for name in names if live_only_names.get(normalize_place_name(name), tid) == tid])
            for tid, names in declarations
        ]
        names_by_id = {tid: tuple(names) for tid, names in declarations}

    # Legacy aliases are a compatibility fallback, never an override for
    # authoritative scenario declarations.
    authoritative_keys = {normalize_place_name(name) for _, names in declarations for name in names}
    if legacy_aliases:
        for alias, territory_id in legacy_aliases.items():
            territory_id = str(territory_id)
            key = normalize_place_name(str(alias))
            if territory_id in ids and key and key not in authoritative_keys:
                declarations.append((territory_id, (str(alias),)))
                authoritative_keys.add(key)

    candidates: dict[str, set[str]] = {}
    display_names: dict[str, dict[str, str]] = {}
    canonical_keys = {normalize_place_name(territory_id): territory_id for territory_id in ids}
    for territory_id, names in declarations:
        for name in names:
            key = normalize_place_name(name)
            if not key:
                continue
            # Canonical IDs are reserved. An alias may not steal another
            # territory's ID, even if it appears in legacy data.
            if key in canonical_keys and canonical_keys[key] != territory_id:
                names_by_id[territory_id] = tuple(
                    existing for existing in names_by_id.get(territory_id, ()) if normalize_place_name(existing) != key
                )
                continue
            candidates.setdefault(key, set()).add(territory_id)
            display_names.setdefault(key, {})[territory_id] = name

    ambiguous = frozenset(key for key, targets in candidates.items() if len(targets) > 1)
    aliases: dict[str, str] = {}
    for key, targets in candidates.items():
        if len(targets) == 1:
            territory_id = next(iter(targets))
            aliases[key] = territory_id
            display = display_names[key][territory_id]
            current = names_by_id.setdefault(territory_id, (territory_id,))
            if display not in current:
                names_by_id[territory_id] = current + (display,)

    if ambiguous:
        _log.warning("Ignoring ambiguous territory aliases: %s", ", ".join(sorted(ambiguous)))
    return TerritoryCatalog(
        aliases=aliases,
        ambiguous=ambiguous,
        names_by_id={territory_id: tuple(names) for territory_id, names in names_by_id.items()},
    )


def territory_value_schema(catalog: TerritoryCatalog) -> dict[str, Any]:
    values = catalog.accepted_values
    if not values:
        return {"type": "string"}
    return {
        "type": "string",
        "enum": values,
        "description": (
            "Exact scenario place name or canonical territory ID. "
            "City aliases are resolved to canonical IDs by the server."
        ),
    }


def build_orders_schema(
    catalog: TerritoryCatalog,
    command_specs: Mapping[str, Mapping[str, Any]],
    *,
    wrapper: str = "commands",
    schema_name: str = "histrategy_orders",
) -> dict[str, Any]:
    """Generate a closed command schema from parser-supported command specs.

    A shared definition keeps the alias enum out of the prompt and avoids
    repeating a large city catalog in every parameter branch. ``anyOf`` and
    ``enum`` stay within the commonly supported Structured Outputs subset.
    """
    city = territory_value_schema(catalog)

    def _shared_refs(value: Any) -> Any:
        if "enum" in city and value == city:
            return {"$ref": "#/$defs/TerritoryName"}
        if isinstance(value, list):
            return [_shared_refs(item) for item in value]
        if isinstance(value, dict):
            return {key: _shared_refs(item) for key, item in value.items()}
        return value

    variants = []
    for command_type, spec in command_specs.items():
        params_spec = spec.get("params", {})
        required_params = list(spec.get("required", ()))
        variants.append(
            {
                "type": "object",
                "properties": {
                    "type": {"type": "string", "enum": [command_type]},
                    "params": _shared_refs({
                        "type": "object",
                        "properties": dict(params_spec),
                        "required": required_params,
                        "additionalProperties": False,
                    }),
                    "notes": {"type": "string"},
                    "source_text": {"type": "string"},
                },
                "required": ["type", "params"],
                "additionalProperties": False,
            }
        )
    return {
        "type": "object",
        "properties": {
            wrapper: {
                "type": "array",
                "items": {"anyOf": variants},
            }
        },
        "required": [wrapper],
        "additionalProperties": False,
        "$defs": {"TerritoryName": city},
    }


def json_schema_response_format(schema_name: str, schema: dict[str, Any]) -> dict[str, Any]:
    """Wrap a schema in the OpenAI-compatible structured-output format."""
    return {
        "type": "json_schema",
        "json_schema": {
            "name": schema_name,
            "schema": schema,
            "strict": False,
        },
    }
