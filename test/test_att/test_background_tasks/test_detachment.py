"""Text and Native close the original call exactly once without replay."""

import asyncio
import unittest
from unittest.mock import patch

from ai_team_team import LLMResponse, ToolCall
from ai_team_team.core.activity.contracts import BackgroundTaskHandle
from ai_team_team.gated_reader import FileReadRangeError
from test.test_att.test_agent_activity._support import ActivityTestCase, idle
from test.test_att.test_runtime_contracts._fixtures import AsyncBarrier, ControlledExecutor, ModelStep

from ._support import BackgroundTestCase, contract

from test.text_replies import tool_reply


class DetachmentTests(ActivityTestCase):
    async def test_text_detachment_continues_without_a_second_execution(self):
        self.manager.config.tool_calling_mode = "react"
        self.manager.register_runtime_clock(self.clock)
        executor = ControlledExecutor()
        self.addCleanup(executor.close)

        async def slow() -> str:
            return (await executor()).value

        self.manager.register_tool("slow", func=slow, execution_contract=contract(), result_storage="transient")
        next_request = AsyncBarrier()
        self.client.steps.extend((ModelStep(LLMResponse(text=tool_reply('slow'))), ModelStep(idle(native=False), next_request)))
        admission = await self.manager.activate_agent(self.root.agent_id)
        await asyncio.wait_for(executor.started.wait(), 5)
        self.clock.advance(120)
        await next_request.wait_entered()
        self.assertEqual(executor.calls, 1)
        self.assertIn('"status":"BACKGROUND"', str(self.client.requests[-1].prompt))
        execution = next(row for row in self.records("executions") if row.values["tool_name"] == "slow")
        self.assertEqual(execution.values["visibility"], "detached")
        next_request.release()
        await self.wait(admission)
        executor.complete("original result")
        job = self.manager._executions.jobs[execution.values["execution_id"]]
        await asyncio.wait_for(job.finished.wait(), 5)
        protected = await self.manager.read_background_task_result(job.execution_id, actor=self.root)
        self.assertEqual(protected.content, "original result")

    async def test_fast_native_sibling_and_one_handle_close_a_complete_batch(self):
        self.manager.register_runtime_clock(self.clock)
        started, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def slow() -> str:
            calls.append("slow")
            started.set()
            await release.wait()
            return "slow result"

        async def fast() -> str:
            calls.append("fast")
            return "fast result"

        self.manager.register_tool("slow", func=slow, execution_contract=contract())
        self.manager.register_tool("fast", func=fast, execution_contract=contract())
        boundary = AsyncBarrier()
        self.client.steps.extend((ModelStep(LLMResponse(tool_calls=[ToolCall("slow-call", "slow", {}), ToolCall("fast-call", "fast", {})])),
                                  ModelStep(idle(), boundary)))
        admitted = await self.manager.activate_agent(self.root.agent_id)
        await asyncio.wait_for(started.wait(), 5)
        self.clock.advance(120)
        await boundary.wait_entered()
        observations = [item for item in self.client.requests[-1].prompt if item.get("role") == "tool"]
        self.assertEqual({item["tool_call_id"] for item in observations}, {"slow-call", "fast-call"})
        self.assertEqual(len(observations), 2)
        handle = next(item for item in observations if item["tool_call_id"] == "slow-call")
        BackgroundTaskHandle.model_validate_json(handle["content"])
        self.assertEqual(sorted(calls), ["fast", "slow"])
        release.set()
        boundary.release()
        await self.wait(admitted)


class CompletionRaceTests(BackgroundTestCase):
    async def test_detachment_during_transient_result_preparation_selects_protected_storage(self):
        self.manager.register_runtime_clock(self.clock)
        preparing, following_request = AsyncBarrier(), AsyncBarrier()
        preparation_modes = []
        service = self.manager._executions
        prepare = service.prepare_result

        async def delayed(result, *, transient):
            if result.name == "quick":
                preparation_modes.append(transient)
                if transient:
                    await preparing.pause()
            return await prepare(result, transient=transient)

        self.manager.register_tool("quick", func=lambda: "DETACHED_DURING_PREPARATION",
            execution_contract=contract(), result_storage="transient")
        self.client.steps.extend((ModelStep(LLMResponse(tool_calls=[ToolCall("race", "quick", {})])),
            ModelStep(idle(), following_request)))
        with patch.object(service, "prepare_result", delayed):
            admission = await self.manager.activate_agent(self.root.agent_id)
            try:
                await preparing.wait_entered()
                self.clock.advance(self.manager.config.executions.automatic_detachment_seconds)
                await following_request.wait_entered()
                observation = next(message for message in self.client.requests[-1].prompt if message.get("tool_call_id") == "race")
                handle = BackgroundTaskHandle.model_validate_json(observation["content"])
            finally:
                preparing.release()
                following_request.release()
            await self.wait(admission)
            await self.finish(handle)
        self.assertEqual(preparation_modes, [True, False])
        self.assertEqual((await self.manager.read_background_task_result(handle.execution_id, actor=self.root)).content, "DETACHED_DURING_PREPARATION")

    async def test_explicit_native_task_retains_the_actual_invocation_and_call_identity(self):
        async def operation() -> str:
            return "EARLY_PROTECTED_RESULT"

        self.manager.register_tool("operation", func=operation, execution_contract=contract(), result_storage="transient")
        boundary = AsyncBarrier()
        self.client.steps.extend((ModelStep(LLMResponse(tool_calls=[ToolCall("explicit-call", "start_background_task",
            {"tool_name": "operation", "arguments": {}})])), ModelStep(idle(), boundary)))
        admitted = await self.manager.activate_agent(self.root.agent_id)
        try:
            await boundary.wait_entered()
            observations = [message for message in self.client.requests[-1].prompt
                            if message.get("role") == "tool" and message.get("tool_call_id") == "explicit-call"]
            self.assertEqual(len(observations), 1)
            handle = BackgroundTaskHandle.model_validate_json(observations[0]["content"])
            await self.finish(handle)
        finally:
            boundary.release()
        await self.wait(admitted)
        execution = self.manager._records.index[("executions", (handle.execution_id,))]
        self.assertEqual(execution.values["call_id"], "explicit-call")
        self.assertEqual(execution.values["invocation_id"], observations[0]["invocation_id"])
        self.assertEqual(execution.values["visibility"], "explicit_background")
        with self.assertRaises(FileReadRangeError):
            await self.manager.read_background_task_result(handle.execution_id, actor=self.root, start_line=100)
        first = await self.manager.read_background_task_result(handle.execution_id, actor=self.root)
        second = await self.manager.read_background_task_result(handle.execution_id, actor=self.root)
        self.assertEqual(first.content, "EARLY_PROTECTED_RESULT")
        self.assertEqual(second, first)

    async def test_fast_result_stays_foreground_without_a_task_notice(self):
        self.manager.register_runtime_clock(self.clock)

        async def fast() -> str:
            return "fast"

        self.manager.register_tool("fast", func=fast, execution_contract=contract())
        self.steps(LLMResponse(tool_calls=[ToolCall("fast", "fast", {})]), idle())
        admitted = await self.manager.activate_agent(self.root.agent_id)
        await self.wait(admitted)
        view = self.manager.list_background_tasks(actor=self.root, include_foreground=True)
        result = next(item for item in view.items if item.tool_name == "fast")
        self.assertEqual(result.visibility, "foreground")
        self.assertEqual(result.execution_state, "completed")
        self.assertFalse(self.records("agent_notifications"))
