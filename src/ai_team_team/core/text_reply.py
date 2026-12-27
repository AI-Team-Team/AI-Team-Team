"""The single-object JSON wire protocol for Text ReAct provider replies."""

import json
import math
import re
from dataclasses import dataclass
from typing import Any

from .exceptions import ModelProtocolError


TEXT_REPLY_FORMAT = (
    'Return exactly one JSON object. For a tool call use '
    '{"type":"tool_call","name":"tool_name","arguments":{"parameter":"value"}}. '
    'For an answer use {"type":"answer","content":"Your answer"}. '
    'Put code or examples inside the answer string and escape its quotes and line breaks as JSON.'
)


@dataclass(frozen=True)
class TextAnswer:
    content: str


@dataclass(frozen=True)
class TextToolCall:
    name: str
    arguments: dict[str, Any]


_SURROGATE = re.compile(r"[\ud800-\udfff]")


def _validate_unicode(value):
    if isinstance(value, str):
        if _SURROGATE.search(value):
            raise ValueError("JSON strings require valid Unicode characters.")
    elif isinstance(value, dict):
        for key, item in value.items():
            _validate_unicode(key)
            _validate_unicode(item)
    elif isinstance(value, list):
        for item in value:
            _validate_unicode(item)


def _unique_keys(pairs):
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError("Duplicate JSON object keys.")
    return values


def _finite_number(number):
    value = float(number)
    if not math.isfinite(value):
        raise ValueError("JSON numbers must be finite.")
    return value


def parse_text_reply(text: str) -> TextAnswer | TextToolCall:
    """Validate the complete reply envelope before examining any tool arguments."""
    try:
        value = json.loads(text, object_pairs_hook=_unique_keys, parse_float=_finite_number,
                           parse_constant=_finite_number)
        _validate_unicode(value)
    except (TypeError, ValueError, RecursionError) as exc:
        raise ModelProtocolError(TEXT_REPLY_FORMAT) from exc
    if type(value) is dict:
        if (value.get("type") == "answer" and set(value) == {"type", "content"}
                and type(value["content"]) is str):
            return TextAnswer(value["content"])
        if (value.get("type") == "tool_call" and set(value) == {"type", "name", "arguments"}
                and type(value["name"]) is str and value["name"].strip()
                and type(value["arguments"]) is dict):
            return TextToolCall(value["name"], value["arguments"])
    raise ModelProtocolError(TEXT_REPLY_FORMAT)
