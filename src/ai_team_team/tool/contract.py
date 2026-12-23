"""Provider-neutral Tool contract and argument validation."""

import asyncio
import inspect
import json
import logging
import typing
from collections.abc import Mapping
from copy import copy, deepcopy
from typing import Any, Callable, Dict, List, Optional, Tuple

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError, ValidationError as JSONSchemaValidationError
from pydantic import BaseModel, PydanticUserError, TypeAdapter, ValidationError
from typing_extensions import is_typeddict

from ..core.exceptions import ATTException, ResourceNotFoundError, RuntimeAdmissionClosedError, ToolArgumentError, ToolError
from .schema import _resolve_schema


logger = logging.getLogger("ATT.Tools")


class Tool:
    """Encapsulates an AI tool with name, description, and execution logic."""

    name: str
    description: str
    func: Callable[..., Any]
    schema_source: Optional[Any]
    json_schema: Dict[str, Any]
    prompt_schema_mode: Optional[str]
    examples: List[Dict[str, Any]]
    retry_safe: bool
    memory_capture: str

    def __init__(
        self,
        name: Any = None,
        description: Optional[str] = None,
        func: Optional[Callable[..., Any]] = None,
        schema: Optional[Any] = None,
        *,
        prompt_schema_mode: Optional[str] = None,
        examples: Optional[List[Dict[str, Any]]] = None,
        retry_safe: bool = False,
        memory_capture: str = "metadata_only",
        execution_contract: Optional[Any] = None,
        executor: str = "callable",
        resource_resolver: Optional[Callable[..., Any]] = None,
        result_storage: str = "protected",
    ):
        # Resolve positional arguments vs keyword arguments
        if callable(name):
            func = name
            name = getattr(func, "__name__", "custom_tool")

        if func is None:
            raise ValueError("A callable function must be provided to create a Tool.")

        if not name:
            name = getattr(func, "__name__", "custom_tool")

        if not description:
            doc = getattr(func, "__doc__", None)
            if doc:
                description = doc.strip().split("\n")[0].strip()
            else:
                description = f"Execute function {name}"

        self.name = name
        self.description = description
        self.func = func
        self.schema_source = schema
        self._signature = inspect.signature(func)
        argument_schema = self._prepare_schema()
        self.json_schema = argument_schema
        if prompt_schema_mode not in {
            None,
            "compact",
            "full",
            "compact_with_examples",
        }:
            raise ValueError("Invalid tool prompt schema mode.")
        if not isinstance(retry_safe, bool):
            raise ValueError("retry_safe must be a boolean.")
        if (
            not isinstance(memory_capture, str)
            or memory_capture not in {"content", "metadata_only"}
        ):
            raise ValueError(
                "memory_capture must be content or metadata_only."
            )
        self.prompt_schema_mode = prompt_schema_mode
        self.examples = list(examples or [])
        self.retry_safe = retry_safe
        self.memory_capture = memory_capture
        from ..core.activity.contracts.execution import ToolExecutionContract
        self.execution_contract = (
            ToolExecutionContract(effects=("undeclared",), background_allowed=False, required_scope="either")
            if execution_contract is None else ToolExecutionContract.model_validate(execution_contract)
        )
        self._variadic_keywords = next((p.name for p in self._signature.parameters.values()
                                        if p.kind is inspect.Parameter.VAR_KEYWORD), None)
        if type(executor) is not str or not executor.strip():
            raise ValueError("Executor bindings require a nonblank registered name.")
        if resource_resolver is not None and not callable(resource_resolver):
            raise ValueError("A resource resolver must be a trusted callable.")
        self.executor = executor
        self.resource_resolver = resource_resolver
        if type(result_storage) is not str or result_storage not in {"protected", "transient"}:
            raise ValueError("result_storage must be protected or transient.")
        self.result_storage = result_storage
        self._builtin = False
        try:
            self._type_hints = typing.get_type_hints(func, include_extras=True)
        except (NameError, TypeError):
            self._type_hints = {}
        self._json_validator = Draft202012Validator(argument_schema)

    def _copy_for_provider(self) -> "Tool":
        """Give one request its own declaration while retaining the callable binding."""
        declaration = copy(self)
        schema, source, examples = deepcopy((self.json_schema, self.schema_source, self.examples))
        declaration.json_schema = schema
        declaration.schema_source = source
        declaration.examples = examples
        declaration._type_hints = self._type_hints.copy()
        declaration._json_validator = Draft202012Validator(schema)
        return declaration

    def _prepare_schema(self) -> Dict[str, Any]:
        try:
            schema = _resolve_schema(self.func, self.description, self.schema_source)
        except PydanticUserError as exc:
            if exc.code == "typed-dict-version":
                raise ValueError(
                    f"Tool {self.name!r} uses typing.TypedDict, which Pydantic does not support "
                    "before Python 3.12. Import TypedDict, Required, and NotRequired "
                    "from typing_extensions."
                ) from exc
            raise
        try:
            Draft202012Validator.check_schema(schema)
        except SchemaError as exc:
            raise ValueError(f"Invalid JSON Schema for tool {self.name!r}: {exc}") from exc
        return schema

    def validate_arguments(
        self, args: List[Any], kwargs: Dict[str, Any]
    ) -> Tuple[List[Any], Dict[str, Any]]:
        """Strictly validates one invocation before any tool code runs."""
        try:
            bound = self._signature.bind(*args, **kwargs)
        except TypeError as exc:
            raise ToolArgumentError(str(exc), error_kind="signature_binding") from exc

        mapping = dict(bound.arguments)
        variadic = self._variadic_keywords
        raw_mapping = {key: value for key, value in mapping.items() if key != variadic}
        if variadic is not None:
            named_parameters = set(self._signature.parameters) - {variadic}
            extra_keywords = mapping.get(variadic, {})
            if not named_parameters.isdisjoint(extra_keywords):
                raise ToolArgumentError(
                    "Extra keywords cannot share names with declared parameters.",
                    error_kind="signature_binding",
                )
            raw_mapping.update(extra_keywords)
        try:
            serialized = json.dumps(raw_mapping, allow_nan=False)
            validated_fields = None
            if isinstance(self.schema_source, type) and issubclass(
                self.schema_source, BaseModel
            ):
                validated = self.schema_source.model_validate_json(
                    serialized, strict=True
                )
                validated_fields = validated.model_dump(
                    mode="python", exclude_unset=True
                )
            elif is_typeddict(self.schema_source):
                validated_fields = TypeAdapter(self.schema_source).validate_json(serialized, strict=True)
            else:
                for name, value in list(mapping.items()):
                    hint = self._type_hints.get(name, Any)
                    if hint is not Any:
                        kind = self._signature.parameters[name].kind
                        if kind is inspect.Parameter.VAR_KEYWORD:
                            hint = dict[str, hint]
                        elif kind is inspect.Parameter.VAR_POSITIONAL:
                            hint = tuple[hint, ...]
                        mapping[name] = TypeAdapter(hint).validate_json(
                            json.dumps(value, allow_nan=False), strict=True
                        )
            if validated_fields is not None:
                if variadic is None:
                    mapping.update(validated_fields)
                else:
                    mapping.update({key: value for key, value in validated_fields.items() if key in named_parameters})
                    mapping[variadic] = {key: value for key, value in validated_fields.items() if key not in named_parameters}
            self._json_validator.validate(raw_mapping)
        except (
            ValidationError,
            JSONSchemaValidationError,
            TypeError,
            ValueError,
            OverflowError,
        ) as exc:
            kind = ("pydantic:" + exc.errors(include_input=False)[0]["type"] if isinstance(exc, ValidationError)
                    else "json_schema:" + str(exc.validator) if isinstance(exc, JSONSchemaValidationError)
                    else "argument_serialization")
            raise ToolArgumentError("Tool arguments do not match the declared input schema.", error_kind=kind) from exc

        for name, value in mapping.items():
            bound.arguments[name] = value
        return list(bound.args), dict(bound.kwargs)

    async def invoke(self, *args: Any, **kwargs: Any) -> Any:
        checked_args, checked_kwargs = self.validate_arguments(
            list(args), dict(kwargs)
        )
        return await self.invoke_validated(*checked_args, **checked_kwargs)

    async def invoke_validated(self, *args: Any, **kwargs: Any) -> Any:
        """Invokes a callable after the shared executor has validated input."""
        if inspect.iscoroutinefunction(self.func):
            return await self.func(*args, **kwargs)
        return await asyncio.to_thread(
            self.func, *args, **kwargs
        )

    @staticmethod
    def serialize_result(res: Any) -> str:
        if isinstance(res, BaseModel):
            return res.model_dump_json()
        if isinstance(res, Mapping):
            return json.dumps(dict(res), sort_keys=True)
        return str(res)

    async def __call__(self, *args, **kwargs) -> str:
        try:
            return self.serialize_result(await self.invoke(*args, **kwargs))
        except ToolError as exc:
            return f"Error: {exc}"
        except ResourceNotFoundError:
            return "Error: The requested resource does not exist."
        except Exception as e:
            if isinstance(e, (ATTException, RuntimeAdmissionClosedError)):
                raise
            logger.error("Error executing tool '%s' (%s).", self.name, type(e).__name__)
            return f"Error executing tool '{self.name}' ({type(e).__name__})."
