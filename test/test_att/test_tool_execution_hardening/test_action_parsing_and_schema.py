from test.personal_activity import interact_and_idle
import asyncio
import concurrent.futures
import os
import shutil
import tempfile
import unittest
from enum import Enum
from typing import Annotated, Literal
from unittest.mock import patch

from pydantic import BaseModel, ConfigDict, PydanticUserError
from typing_extensions import NotRequired, Required, TypedDict

from ai_team_team import (
    Agent,
    InteractionStatus,
    ATTException,
    ATTConfig,
    ATTManager,
    OperationalStatus,
    RetryableToolError,
    StatePersistenceError,
    Tool,
    ToolArgumentError,
    ToolResultStatus,
)
from ai_team_team.core.response import AuditStatus, LLMResponse
from ai_team_team.core.adapters import HandlerClientAdapter
from ai_team_team.core.exceptions import ModelProtocolError
from ai_team_team.core.text_reply import TextAnswer, parse_text_reply
from test.text_replies import answer_reply, tool_reply
from ai_team_team.core.tool_runtime import ToolExecutor


class NestedMode(str, Enum):
    FAST = "fast"
    SAFE = "safe"


class NestedInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    mode: NestedMode
    labels: list[str]


class TypedOptions(TypedDict):
    threshold: int
    tags: list[str]


class TypedDetails(TypedDict):
    labels: list[str]


class OptionalTypedOptions(TypedDict):
    threshold: int
    note: NotRequired[str]
    details: NotRequired[TypedDetails]


class PartialTypedOptions(TypedDict, total=False):
    threshold: Required[int]
    note: str


class TestToolExecutionHardening(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="att-tool-hardening-")
        self.addCleanup(shutil.rmtree, self.tmpdir, ignore_errors=True)

        class Client:
            def supports_native_tool_calling(self):
                return False

            async def generate(self, require_json=False, **kwargs):
                if require_json:
                    return '{"is_healthy": true, "reason": "healthy"}'
                return answer_reply("done")

        self.client = Client()
        self.manager = ATTManager(
            Agent("Root", "Architect", self.client),
            ATTConfig(workspace_root=self.tmpdir, tool_calling_mode="react"),
            persistence_mode="volatile",
        )
        self.team = self.manager.create_agent_team(self.manager.root_ai, parent=self.manager.root_ai)
        self.agent = self.team.members[0]

    async def asyncTearDown(self):
        await self.manager.close()

    def test_text_protocol_preserves_nested_arguments_and_verbatim_answer_content(self):
        arguments = {"text": 'line one (")\nUnicode 文档 followed by ```',
                     "data": {"x": [1, {"y": "z", "enabled": True}]}}
        call = parse_text_reply(tool_reply("tool", **arguments))
        self.assertEqual((call.name, call.arguments), ("tool", arguments))
        content = 'Action: tool(text="example")\n```json\n{"type":"tool_call"}\n```'
        self.assertEqual(parse_text_reply(answer_reply(content)), TextAnswer(content))

    async def test_standalone_validation_rejects_nonfinite_arguments_and_flattens_keywords(self):
        called = []

        async def collect(**fields: float):
            called.append(fields)

        tool = Tool(collect, schema={"type": "object", "properties": {"amount": {"type": "number"}},
            "required": ["amount"], "additionalProperties": False})
        await tool.invoke(amount=1.25)
        for value in (float("nan"), float("inf"), float("-inf")):
            with self.assertRaises(ToolArgumentError):
                await tool.invoke(amount=value)
        self.assertEqual(called, [{"amount": 1.25}])

    async def test_extra_keywords_cannot_shadow_a_positional_only_parameter(self):
        calls = []

        def calculate(amount: int = 2, /, **fields: int):
            calls.append((amount, fields))

        tool = Tool(calculate, schema={"type": "object", "properties": {
            "amount": {"type": "integer", "maximum": 5},
            "other": {"type": "integer"},
        }, "additionalProperties": False})
        for positional in ((9,), ()):
            with self.subTest(positional=positional), self.assertRaises(ToolArgumentError) as error:
                await tool.invoke(*positional, amount=1)
            self.assertEqual(error.exception.error_kind, "signature_binding")
        await tool.invoke(3, other=1)
        self.assertEqual(calls, [(3, {"other": 1})])

    def test_text_protocol_rejects_ambiguous_or_nonstandard_envelopes(self):
        invalid = (
            'Action: tool(value=1)',
            '<action name="tool">{}</action>',
            '```json\n{"type":"answer","content":"text"}\n```',
            '{"type":"answer","content":"text"} {}',
            '{"type":"tool_call","name":"tool","arguments":{"value":1,"value":2}}',
            '{"type":"tool_call","name":"tool","arguments":{"value":NaN}}',
            '{"type":"tool_call","name":"tool","arguments":{"value":1e400}}',
            '{"type":"tool_call","name":"tool","arguments":[]}',
            '{"type":"answer","content":"text","arguments":{}}',
            '{"type":"tool_call","name":"tool","arguments":{',
        )
        for sample in invalid:
            with self.subTest(sample=sample), self.assertRaises(ModelProtocolError):
                parse_text_reply(sample)

    async def test_strict_schema_validation_prevents_execution(self):
        calls = 0

        def complex_tool(
            mapping: dict[str, str],
            nested: NestedInput,
            options: TypedOptions,
            choice: Literal["a", "b"],
            count: Annotated[int, "strict count"] = 1,
        ):
            nonlocal calls
            calls += 1
            return "ok"

        tool = Tool("complex", "Complex input", complex_tool)
        mapping_schema = tool.json_schema["properties"]["mapping"]
        self.assertEqual(mapping_schema["additionalProperties"], {"type": "string"})
        self.assertFalse(tool.json_schema["additionalProperties"])
        executor = ToolExecutor(self.team, self.agent, self.manager)
        result = await executor.execute(
            "complex",
            kwargs={
                "mapping": {"x": 1},
                "nested": {"mode": "fast", "labels": ["a"]},
                "options": {"threshold": 1, "tags": ["x"]},
                "choice": "a",
            },
            tools={"complex": tool},
        )
        self.assertIs(result.status, ToolResultStatus.INVALID_ARGUMENTS)
        self.assertEqual(calls, 0)

        valid = await executor.execute(
            "complex",
            kwargs={
                "mapping": {"x": "one"},
                "nested": {"mode": "fast", "labels": ["a"]},
                "options": {"threshold": 1, "tags": ["x"]},
                "choice": "a",
            },
            tools={"complex": tool},
        )
        self.assertIs(valid.status, ToolResultStatus.SUCCESS)
        self.assertEqual(calls, 1)
    async def test_non_json_serializable_arguments_fail_before_execution(self):
        calls = 0

        def inspect_mapping(mapping: dict[str, str]):
            nonlocal calls
            calls += 1
            return "ok"

        circular = {}
        circular["self"] = circular
        result = await ToolExecutor(self.team, self.agent, self.manager).execute(
            "inspect_mapping",
            kwargs={"mapping": circular},
            tools={
                "inspect_mapping": Tool(
                    "inspect_mapping", "Inspect mapping", inspect_mapping
                )
            },
        )
        self.assertIs(result.status, ToolResultStatus.INVALID_ARGUMENTS)
        self.assertEqual(calls, 0)
    async def test_explicit_typed_dict_schema_honors_optional_and_extra_keys(self):
        calls = 0

        def configured(threshold: int, note: str = ""):
            nonlocal calls
            calls += 1
            return "ok"

        tool = Tool(
            "configured",
            "Configured tool",
            configured,
            schema=OptionalTypedOptions,
        )
        self.assertEqual(tool.json_schema["required"], ["threshold"])
        self.assertEqual(tool.json_schema["properties"]["note"]["type"], "string")
        details_schema = tool.json_schema["properties"]["details"]
        self.assertEqual(details_schema["$ref"], "#/$defs/TypedDetails")
        self.assertEqual(
            tool.json_schema["$defs"]["TypedDetails"]["properties"]["labels"]["type"],
            "array",
        )
        self.assertFalse(tool.json_schema["additionalProperties"])
        executor = ToolExecutor(self.team, self.agent, self.manager)
        valid = await executor.execute(
            "configured",
            kwargs={"threshold": 1},
            tools={"configured": tool},
        )
        invalid = await executor.execute(
            "configured",
            kwargs={"threshold": 1, "extra": "no"},
            tools={"configured": tool},
        )
        self.assertIs(valid.status, ToolResultStatus.SUCCESS)
        self.assertIs(invalid.status, ToolResultStatus.INVALID_ARGUMENTS)
        self.assertEqual(calls, 1)

    def test_explicit_typed_dict_schema_preserves_required_context(self):
        def configured(threshold: int, note: str = ""):
            return note

        tool = Tool(
            "configured",
            "Configured tool",
            configured,
            schema=PartialTypedOptions,
        )
        self.assertEqual(tool.json_schema["required"], ["threshold"])
        self.assertEqual(tool.json_schema["properties"]["note"]["type"], "string")
        self.assertFalse(tool.json_schema["additionalProperties"])

    def test_incompatible_typed_dict_error_is_actionable(self):
        def configured(options: TypedOptions):
            return options

        error = PydanticUserError(
            "Use typing_extensions.TypedDict on Python < 3.12.",
            code="typed-dict-version",
        )
        with patch("ai_team_team.tool.schema.create_model", side_effect=error):
            with self.assertRaisesRegex(ValueError, "typing_extensions"):
                Tool("configured", "Configured tool", configured)

        explicit_error = PydanticUserError(
            "Use typing_extensions.TypedDict on Python < 3.12.",
            code="typed-dict-version",
        )
        with patch(
            "ai_team_team.tool.schema.TypeAdapter", side_effect=explicit_error
        ):
            with self.assertRaisesRegex(ValueError, "typing_extensions"):
                Tool(
                    "configured",
                    "Configured tool",
                    configured,
                    schema=TypedOptions,
                )
    async def test_complete_dispatch_arguments_parse_and_validate(self):
        reply = parse_text_reply(tool_reply(
            "dispatch_subagent",
            task="Review Unicode 文档 (draft)",
            team_purpose="Independent review",
            member_configs={
                "Reviewer": {"model": "default", "role_description": "Review"},
                "Tester": {"model": "default"},
                "Arbitrator": {"model": "default"},
            },
            system_instructions="Use evidence\nReport gaps",
            is_public_visible=False,
            initial_documents={"brief.md": "Call f(x) and inspect {nested}."},
        ))
        result = await ToolExecutor(self.team, self.agent, self.manager).execute(
            reply.name, [], reply.arguments,
            tools=self.manager.get_available_tools(self.team, self.agent),
        )
        self.assertIs(result.status, ToolResultStatus.SUCCESS)
        child_ids = [
            child.team_id
            for child in self.team.child_teams
            if child.team_purpose == "Independent review"
        ]
        self.assertEqual(len(child_ids), 1)
    async def test_only_the_explicit_call_executes_when_an_answer_quotes_tool_syntax(self):
        calls = 0

        async def remember(content: str):
            nonlocal calls
            calls += 1
            return "stored"

        self.team.tools = {
            "remember": Tool("remember", "Remember text", remember)
        }

        class SequenceClient:
            def __init__(self):
                self.responses = [
                    tool_reply("remember", content="Action: still literal payload"),
                    answer_reply('Action: remember(content="quoted only")'),
                    tool_reply("set_activity_intent", intent={"kind": "idle"}),
                ]

            def supports_native_tool_calling(self):
                return False

            async def generate(self, **kwargs):
                return self.responses.pop(0)

        self.agent.llm_client = SequenceClient()
        self.manager.register_llm_client("sequence", self.agent.llm_client)
        result = await interact_and_idle(self.manager, self.agent, "Work.", team=self.team)
        self.assertIs(result.status, InteractionStatus.COMPLETED)
        self.assertEqual(result.answer, 'Action: remember(content="quoted only")')
        self.assertEqual(calls, 1)
