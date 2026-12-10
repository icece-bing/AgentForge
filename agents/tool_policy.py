"""Per-Agent tool grants, activation and argument validation.

This is a boundary for model tool calls, not an OS sandbox. Permission modes
can relax confirmation but never add tools to the Agent's grants.
"""
from __future__ import annotations

from copy import deepcopy
import json
from typing import Any, Iterable

from jsonschema import Draft202012Validator, validators
from referencing import Registry
from referencing.exceptions import NoSuchResource


def _deny_schema_retrieval(uri: str):
    # Local $defs are supported; validation must never download remote schemas.
    raise NoSuchResource(ref=uri)


def parse_allowed_tools(value: str | list[str] | None) -> list[str] | None:
    """None inherits; an explicitly empty value grants no tools."""
    if value is None:
        return None
    if isinstance(value, str):
        raw = value.strip()
        value = json.loads(raw) if raw.startswith("[") else raw.split(",")
    if not isinstance(value, list) or any(not isinstance(name, str) for name in value):
        raise ValueError("allowed-tools must be a list of tool names")
    return list(dict.fromkeys(name.strip() for name in value if name.strip()))


class ToolRegistry:
    def __init__(self, definitions: Iterable[dict]):
        self._definitions: dict[str, dict] = {}
        self._validators: dict[str, Any] = {}
        self._activated: set[str] = set()
        self.register(definitions)

    def register(self, definitions: Iterable[dict]) -> None:
        """Register a batch atomically; duplicate names are rejected."""
        pending = {}
        compiled = {}
        for definition in definitions:
            item = deepcopy(definition)
            name = item.get("name")
            if not isinstance(name, str) or not name:
                raise ValueError("Tool definitions require a non-empty name")
            if name in self._definitions or name in pending:
                raise ValueError(f"Duplicate tool definition: {name}")
            schema = item.get("input_schema", {"type": "object"})
            validator_type = validators.validator_for(schema, default=Draft202012Validator)
            validator_type.check_schema(schema)
            compiled[name] = validator_type(schema, registry=Registry(retrieve=_deny_schema_retrieval))
            pending[name] = item
        self._definitions.update(pending)
        self._validators.update(compiled)

    @property
    def definitions(self) -> list[dict]:
        return deepcopy(list(self._definitions.values()))

    def active_definitions(self) -> list[dict]:
        return [
            {key: deepcopy(value) for key, value in item.items() if key != "deferred"}
            for name, item in self._definitions.items()
            if not item.get("deferred") or name in self._activated
        ]

    def check_call(self, name: str, arguments: Any) -> str | None:
        if not isinstance(name, str) or name not in self._definitions:
            return "Tool is not assigned to this Agent"
        definition = self._definitions[name]
        if definition.get("deferred") and name not in self._activated:
            return f"Tool {name} is not activated; use tool_search first"
        if not isinstance(arguments, dict):
            return "Tool arguments must be a valid JSON object"
        try:
            json.dumps(arguments, allow_nan=False)
        except (ValueError, TypeError):
            return "Tool arguments must contain finite JSON values"
        try:
            error = next(self._validators[name].iter_errors(arguments), None)
        except Exception:
            return f"Cannot validate the parameter schema for tool {name}"
        if error is not None:
            location = ".".join(str(part) for part in error.absolute_path) or "$"
            # Never echo parameter values, which may include credentials.
            return f"Invalid arguments for {name}: {error.validator} constraint at {location}"
        return None

    def search_and_activate(self, query: str) -> list[dict]:
        query = query.lower()
        matches = [
            item for item in self._definitions.values()
            if item.get("deferred")
            and (query in item["name"].lower() or query in item.get("description", "").lower())
        ]
        self._activated.update(item["name"] for item in matches)
        return [
            {key: deepcopy(value) for key, value in item.items() if key != "deferred"}
            for item in matches
        ]

    def inherited_definitions(self, allowed_names: Iterable[str] | None, *, exclude: Iterable[str] = ()) -> list[dict]:
        allowed = None if allowed_names is None else set(allowed_names)
        excluded = set(exclude)
        return [
            deepcopy(item) for name, item in self._definitions.items()
            if name not in excluded and (allowed is None or name in allowed)
        ]
