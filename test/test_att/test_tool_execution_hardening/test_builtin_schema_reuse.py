"""Built-in schema reuse must keep callable authority and adapter data local."""

from pathlib import Path
from unittest.mock import patch

from jsonschema import Draft202012Validator

from ai_team_team import ATTConfig, Agent, InteractionStatus, LLMResponse, Tool, ToolArgumentError, TransientLLMError
from ai_team_team.core.utils import generate_with_retry
from test.test_att.test_agent_activity._support import ActivityTestCase, idle


class BuiltinSchemaReuseTests(ActivityTestCase):
    async def test_warm_personal_activity_reuses_schemas_and_keeps_live_controls(self):
        self.steps(LLMResponse(text="First answer."), idle(), LLMResponse(text="Second answer."), idle())

        async def interact(text):
            answer = await self.manager.execute_agent_interaction(self.root, text)
            await self.settle()
            self.assertEqual(self.manager.inspect_agent_activity(self.root.agent_id).intent, "idle")
            return answer

        self.assertEqual((await interact("First prompt")).answer, "First answer.")
        with patch.object(Draft202012Validator, "check_schema",
                          side_effect=AssertionError("A warm built-in schema was checked again.")):
            self.assertEqual((await interact("Second prompt")).answer, "Second answer.")
        self.assertEqual(len(self.client.requests), 4)

    async def test_schema_copies_and_bound_tools_are_independent_across_managers(self):
        first = self.manager.get_available_tools(None, self.root)
        other_root = Agent("Other", "Architect", self.client)
        other = self.make_manager(other_root,
            config=ATTConfig(workspace_root=str(Path(self.workspace.name) / "other")))

        with patch.object(Draft202012Validator, "check_schema",
                          side_effect=AssertionError("A separate binding recompiled a built-in schema.")):
            second = other.get_available_tools(None, other_root)
        first_tool, second_tool = first["list_entities"], second["list_entities"]
        self.assertIsNot(first_tool.func, second_tool.func)

        adapter_schema = first_tool.json_schema
        adapter_schema["properties"]["start_index"]["minimum"] = 0
        self.assertEqual(first_tool.json_schema["properties"]["start_index"]["minimum"], 1)
        self.assertEqual(second_tool.json_schema, first_tool.json_schema)
        with self.assertRaises(ToolArgumentError):
            first_tool.validate_arguments([], {"start_index": 0})

        for manager, actor, tool in ((self.manager, self.root, first_tool), (other, other_root, second_tool)):
            token = manager._active_tool_agent.set(actor)
            try:
                result = await tool.invoke(entity_type="agent")
            finally:
                manager._active_tool_agent.reset(token)
            self.assertEqual([item.agent_id for item in result.items], [actor.agent_id])

        with self.assertRaisesRegex(ValueError, "Invalid JSON Schema"):
            Tool("list_entities", func=lambda: None, schema={"type": "invalid"})

    async def test_provider_schema_assignment_is_local_to_a_team_request(self):
        team = self.manager.create_agent_team(self.root, parent=self.root)
        bound = team.tools["list_entities"]
        definitions = []

        async def generate(prompt, *, tools, **kwargs):
            declaration = next(item for item in tools if item.name == bound.name)
            schema = declaration.json_schema
            definitions.append(schema["properties"]["start_index"]["minimum"])
            schema["properties"]["start_index"]["minimum"] = 0
            declaration.json_schema = schema
            return idle()

        with patch.object(self.client, "generate", generate):
            for member in team.members[:2]:
                result = await self.manager.execute_agent_interaction(member, "Inspect your tools.", team=team)
                self.assertIs(result.status, InteractionStatus.COMPLETED)
                await self.settle()

        self.assertEqual(definitions, [1, 1])
        self.assertEqual(bound.json_schema["properties"]["start_index"]["minimum"], 1)
        with self.assertRaises(ToolArgumentError):
            bound.validate_arguments([], {"start_index": 0})

    async def test_sync_provider_retries_receive_independent_custom_tool_metadata(self):
        received = []

        def describe(value: str):
            return value

        bound = Tool(describe, schema={"type": "object", "properties": {"value": {"type": "string"}}},
                     examples=[{"value": "original"}])

        def generate(prompt, *, tools, **kwargs):
            declaration, = tools
            received.append((declaration.json_schema["properties"]["value"]["type"], declaration.examples[0]["value"]))
            declaration.schema_source["properties"]["value"]["type"] = "integer"
            declaration.json_schema["properties"]["value"]["type"] = "integer"
            declaration.examples[0]["value"] = "translated"
            if len(received) == 1:
                raise TransientLLMError("Retry this synthetic request.")
            return LLMResponse(text="Done.")

        with self.assertLogs("ATT.CoreUtils", level="WARNING") as retry_log:
            answer = await generate_with_retry(generate, "List available functions.", tools=[bound], retries=1, backoff_factor=0)
        self.assertEqual(len(retry_log.output), 1)
        self.assertEqual(answer, "Done.")
        self.assertEqual(received, [("string", "original"), ("string", "original")])
        self.assertEqual(bound.json_schema["properties"]["value"]["type"], "string")
        self.assertEqual(bound.schema_source["properties"]["value"]["type"], "string")
        self.assertEqual(bound.examples, [{"value": "original"}])
