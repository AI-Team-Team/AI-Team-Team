"""Keep invocation requests and resource decisions on their admitted provider."""

import asyncio
from pathlib import Path
from unittest.mock import patch

from ai_team_team import Agent, LLMResponse, ToolCall, TransientLLMError
from ai_team_team.core.adapters import ManagerDefaultClientAdapter
from ai_team_team.core.manager.activity.values import ModelUnavailable
from ai_team_team.core.utils import generate_with_retry
from test.async_waits import wait_for_runtime
from test.test_att.test_runtime_contracts._fixtures import AsyncBarrier, ModelStep, ScriptedModelClient

from ._support import ActivityTestCase, call, idle, personal_control_contract
from .test_model_requests import observed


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

    async def test_auxiliary_retry_keeps_its_input_and_does_not_claim_mail_or_break_native_pairing(self):
        self.clock.advance(1000)
        self.manager.register_runtime_clock(self.clock)
        self.manager._activity.models.jitter = lambda low, high: low
        self.manager.config.activity.llm.max_retries = 1
        frames = []

        async def consult() -> str:
            session = self.manager._activity.current.get()
            frames.append((session.frame_id, session.context_version, session.last_request_id))
            self.clock.advance(5)
            answer = await generate_with_retry(self.client, "Independent helper input", manager=self.manager,
                system_instruction="Independent helper instruction", require_json=True)
            self.clock.move_wall_back(25)
            frames.append((session.frame_id, session.context_version, session.last_request_id))
            return answer

        self.manager.register_tool("consult", func=consult, execution_contract=personal_control_contract(),
            resource_resolver=lambda scope, arguments: ())
        self.steps(call("consult", call_id="consult-call"), TransientLLMError("retry the helper"),
            LLMResponse(text='{"answer":"helper succeeded"}'), idle())
        mail = await self.manager.deliver_agent_mail(self.root.agent_id, message_type="note", payload={"text": "Ordinary mail."})
        admission = await self.manager.activate_agent(self.root.agent_id)
        await self.wait(admission)
        await self.settle()
        self.assertEqual(len(frames), 2)
        self.assertEqual(frames[0], frames[1])
        self.assertEqual(len(self.client.requests), 4)
        for request in self.client.requests[1:3]:
            self.assertEqual(request.prompt, "Independent helper input")
            self.assertEqual(request.system_instruction, "Independent helper instruction")
            self.assertTrue(request.require_json)
        prompt = self.client.requests[3].prompt
        self.assertTrue(any(message.get("tool_call_id") == "consult-call" and "helper succeeded" in message["content"] for message in prompt))

        requests = self.records("model_requests")
        auxiliary = [row for row in requests if row.values["auxiliary_invocation_id"] is not None]
        self.assertEqual([row.values["attempt_index"] for row in auxiliary], [1, 2])
        self.assertEqual([row.values["dispatched_at"] for row in auxiliary], [1005.0, 1005.0])
        invocation, = self.records("activity_invocations")
        self.assertEqual(invocation.values["boundary_at"], 1005.0)
        self.assertEqual(len({row.values["auxiliary_execution_id"] for row in auxiliary}), 1)
        for row in auxiliary:
            self.assertIsNone(row.values["frame_id"])
            execution = self.manager._records.index[("executions", (row.values["auxiliary_execution_id"],))]
            self.assertEqual(execution.values["invocation_id"], row.values["auxiliary_invocation_id"])
        claims = [row for row in self.records("notification_claims") if row.values["notification_id"] in mail.notification_ids]
        self.assertEqual([(row.values["model_request_id"], row.values["status"]) for row in claims], [(frames[0][2], "presented")])
        path = str(Path(self.workspace.name) / "auxiliary.sqlite")
        await self.manager.save_state(path)
        await self.manager.load_state(path)
        self.assertEqual(self.records("model_requests"), requests)

    async def test_parallel_native_tools_serialize_auxiliary_dispatch_without_false_sent_claims(self):
        first_helper = AsyncBarrier()

        async def consult(subject: str) -> str:
            return await generate_with_retry(self.client, subject, manager=self.manager)

        self.manager.register_tool("consult", func=consult, execution_contract=personal_control_contract(),
            resource_resolver=lambda scope, arguments: ())
        self.client.steps.extend((
            ModelStep(LLMResponse(tool_calls=[ToolCall("one", "consult", {"subject": "alpha"}),
                ToolCall("two", "consult", {"subject": "beta"})])),
            ModelStep("one helper answer", first_helper),
            ModelStep("other helper answer"),
            ModelStep(idle()),
        ))
        admission = await self.manager.activate_agent(self.root.agent_id)
        try:
            await first_helper.wait_entered()
            await observed(lambda: len(self.records("model_requests")) == 3)
            auxiliary = [row for row in self.records("model_requests") if row.values["auxiliary_invocation_id"] is not None]
            self.assertCountEqual([row.values["dispatch_state"] for row in auxiliary], ["sent", "unsent"])
            self.assertEqual(len(self.client.requests), 2)
        finally:
            first_helper.release()
        await self.wait(admission)
        self.assertCountEqual([request.prompt for request in self.client.requests[1:3]], ["alpha", "beta"])
        self.assertEqual(self.client.maximum_in_flight, 1)
        self.assertTrue(all(row.values["settlement"] == "known_usage" for row in self.records("model_token_claims")))
