"""Compile static built-in schemas separately from their live tool bindings."""

from copy import deepcopy
import json
from threading import Lock
from types import CodeType, FunctionType
from typing import Any

from .contract import Tool


_schemas: dict[CodeType, tuple[tuple, str]] = {}
_schema_lock = Lock()


class BuiltinTool(Tool):
    """A freshly bound tool with a reusable, validated argument schema."""

    @property
    def json_schema(self) -> dict[str, Any]:
        # Adapters may translate a schema in place, including its nested values.
        return deepcopy(self._argument_schema)

    @json_schema.setter
    def json_schema(self, schema: dict[str, Any]) -> None:
        self._argument_schema = schema

    def _prepare_schema(self) -> dict[str, Any]:
        if not isinstance(self.func, FunctionType) or isinstance(self.schema_source, dict):
            return deepcopy(super()._prepare_schema())

        # Keep one entry per declaration, independent of the bound closure.
        declaration = self.func.__code__
        schema_inputs = (self.func.__name__, self._signature, self.description, self.schema_source)
        with _schema_lock:
            cached = _schemas.get(declaration)
            if cached is None or cached[0] != schema_inputs:
                cached = schema_inputs, json.dumps(super()._prepare_schema(), ensure_ascii=False)
                _schemas[declaration] = cached
        return json.loads(cached[1])
