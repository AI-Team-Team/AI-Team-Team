"""Keep invocation requests and resource decisions on their admitted provider."""

import asyncio
from unittest.mock import patch

from ai_team_team import Agent, LLMResponse
from ai_team_team.core.adapters import ManagerDefaultClientAdapter
from ai_team_team.core.manager.activity.values import ModelUnavailable
from ai_team_team.core.utils import generate_with_retry
from test.async_waits import wait_for_runtime
from test.test_att.test_runtime_contracts._fixtures import AsyncBarrier, ModelStep, ScriptedModelClient

from ._support import ActivityTestCase, call, idle, personal_control_contract


class InvocationProviderBindingTests(ActivityTestCase):
    def forwarded_actor(self):
        self.manager.config.tool_calling_mode = "auto"
        self.manager.register_model("default", {})
        adapter = ManagerDefaultClientAdapter(self.manager)
        return self.manager.register_agent(Agent("Forwarded", "Reviewer", adapter))

    async def activate_across_handler_change(self, actor, replacement):
        activity = self.manager._activity
        prepare_frame = activity.prepare_frame
        barrier = AsyncBarrier()

        async def pause_after_probe(session):
            await barrier.pause()
            await prepare_frame(session)

        with patch.object(activity, "prepare_frame", pause_after_probe):
            admission = await self.manager.activate_agent(actor.agent_id)
            try:
                await barrier.wait_entered()
                self.manager.register_generator_handler(replacement)
            finally:
                barrier.release()
        return admission

    async def test_exhausted_old_provider_resumes_with_current_binding(self):
        actor = self.forwarded_actor()
        adapter = actor.llm_client
        alternate = ScriptedModelClient(ModelStep(idle(native=False)), native=False)
        self.manager.register_llm_client("z-alternate", alternate)
        self.manager.config.model_token_limits.update({"fixture": 0, "default": 100_000})
        self.manager.config.model_max_output_tokens["default"] = 20
        called = asyncio.Event()
        requests = []
        binding_changes = []

        def observe(event, data):
            if event == "model_binding_changed":
                binding_changes.append(data)

        async def replacement(model_name, tools=None, max_output_tokens=None, **kwargs):
            requests.append((model_name, tools, max_output_tokens))
            response = idle(native=tools is not None)
            response.usage = {"total_tokens": 17}
            called.set()
            return response

        replacement.supports_native_tool_calling = lambda: False
        self.manager.on_system_event = observe
        admission = await self.activate_across_handler_change(actor, replacement)
        with self.assertRaises(ModelUnavailable) as raised:
            await self.wait(admission)
        self.assertEqual(raised.exception.__cause__.model_alias, "fixture")
        self.assertTrue(raised.exception.recoverable)
        self.assertIs(actor.llm_client, adapter)

        await wait_for_runtime(self.manager, called.wait(), label="Readmission with the replacement handler")
        await self.settle()
        await self.manager.flush_callbacks()
        self.assertEqual(requests, [("default", None, 20)])
        self.assertEqual(self.manager.inspect_agent_activity(actor.agent_id).intent, "idle")
        self.assertFalse(binding_changes)
        self.assertFalse(alternate.requests)
        self.assertFalse(self.client.requests)
        self.assertEqual(self.manager.token_budget.available("default"), 100_000 - 17)

    async def test_auxiliary_generation_uses_the_captured_invocation_provider(self):
        actor = self.forwarded_actor()
        self.steps(call("nested_probe"), LLMResponse(text="Captured provider answered."), idle())
        answers = []
        replacement_requests = []

        async def nested_probe() -> str:
            answer = await generate_with_retry(actor.llm_client, "Auxiliary model request.", manager=self.manager)
            answers.append(answer)
            return answer

        async def replacement(model_name, **kwargs):
            replacement_requests.append(model_name)
            return LLMResponse(text="Replacement provider answered.")

        replacement.supports_native_tool_calling = lambda: False
        self.manager.register_tool("nested_probe", func=nested_probe,
            execution_contract=personal_control_contract(), resource_resolver=lambda scope, arguments: ())

        admission = await self.activate_across_handler_change(actor, replacement)
        await self.wait(admission)
        await self.settle()
        self.assertEqual(answers, ["Captured provider answered."])
        self.assertEqual(len(self.client.requests), 3)
        self.assertEqual(self.client.requests[1].prompt, "Auxiliary model request.")
        self.assertFalse(replacement_requests)
        self.assertEqual(len(self.records("activity_invocations")), 1)
        self.assertEqual([row.values["model_alias"] for row in self.records("model_requests")], ["fixture"] * 3)
        self.assertIsNone(self.manager._activity.sessions[actor.agent_id].provider_binding)
