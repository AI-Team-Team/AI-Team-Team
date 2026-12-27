"""Foreground tool bodies live in their invocation and outside durable capture."""

import json
import sqlite3
from contextlib import asynccontextmanager, closing
from pathlib import Path
from unittest.mock import patch

from ai_team_team import Agent, LLMResponse, StateRestoreError, ToolCall
from test.test_att.test_agent_activity._support import call, idle
from test.test_att.test_runtime_contracts._fixtures import AsyncBarrier, ModelStep

from ._support import BackgroundTestCase, contract

from test.text_replies import tool_reply


class ForegroundResultStorageTests(BackgroundTestCase):
    async def test_fair_yield_carries_only_the_pending_observation_to_its_owner(self):
        manager = self.manager
        manager.config.activity.max_concurrent_activities = 1
        manager.config.working_context_message_limit = 1
        library = manager.libraries[self.root.private_doc_library_id]
        for native, budget in ((True, "model_requests_per_invocation"), (False, "tool_batches_per_invocation")):
            with self.subTest(native=native):
                manager.config.tool_calling_mode = "native" if native else "react"
                manager.config.activity.model_requests_per_invocation = 5
                manager.config.activity.tool_batches_per_invocation = 5
                setattr(manager.config.activity, budget, 1)
                secret = f"ONE_DELIVERY_SECRET_{native}"
                library.write_file("note.txt", secret)
                peer = manager.register_agent(Agent(f"Peer{native}", "Reader", self.client))
                action = call("read_private_file", {"path": "note.txt"}) if native else LLMResponse(
                    text=tool_reply('read_private_file', path='note.txt')
                )
                first, delivered = AsyncBarrier(), AsyncBarrier()
                start = len(self.client.requests)
                self.client.steps.extend((
                    ModelStep(action, first), ModelStep(idle(native=native)),
                    ModelStep(LLMResponse(text=secret), delivered), ModelStep(idle(native=native)),
                ))
                owner = await manager.activate_agent(self.root.agent_id)
                try:
                    await first.wait_entered()
                    other = await manager.activate_agent(peer.agent_id)
                    first.release()
                    await delivered.wait_entered()
                    await self.wait(other)
                    requests = self.client.requests[start:]
                    self.assertIn(peer.agent_id, requests[1].system_instruction)
                    self.assertNotIn(secret, repr(requests[1].prompt))
                    self.assertIn(self.root.agent_id, requests[2].system_instruction)
                    self.assertIn(secret, repr(requests[2].prompt))
                    self.assertNotIn(secret, repr(self.root.messages))

                    path = str(Path(self.workspace.name) / f"one-delivery-{native}.sqlite")
                    await manager.save_state(path)
                    with closing(sqlite3.connect(path)) as database:
                        for table in ("agent_messages", "system_memory_events", "execution_payloads"):
                            self.assertNotIn(secret, repr(database.execute(f"SELECT * FROM {table}").fetchall()))
                finally:
                    first.release()
                    delivered.release()
                await self.wait(owner)
                await self.settle()
                self.assertNotIn(secret, repr(self.client.requests[-1].prompt))
                self.assertNotIn(secret, repr(self.root.message_history))

    async def test_retained_result_authority_is_rechecked_after_waiting_for_dispatch(self):
        manager = self.manager
        manager.config.activity.model_requests_per_invocation = 1
        secret = "PROTECTED_RESULT_WHILE_SOURCE_IS_READABLE"
        manager.register_tool("external_result", func=lambda: secret, execution_contract=contract())
        handle = await self.start("external_result")
        await self.finish(handle)
        ready = AsyncBarrier()
        provider_slot = manager._activity.models.provider_slot

        @asynccontextmanager
        async def hold_delivery_slot(session, timeout):
            async with provider_slot(session, timeout):
                if session.transient_delivery:
                    await ready.pause()
                yield

        with patch.object(manager._activity.models, "provider_slot", hold_delivery_slot):
            self.steps(call("read_background_task_result", {"execution_id": handle.execution_id}), idle())
            admission = await manager.activate_agent(self.root.agent_id)
            try:
                await ready.wait_entered()
                manager.config.executions.retain_results_after_source_revocation = False
            finally:
                ready.release()
            await self.wait(admission)
        observation = next(item for item in self.client.requests[-1].prompt if item.get("source_execution_id"))
        self.assertEqual(observation["tool_status"], "success")
        self.assertEqual(observation["content"], "[transient tool result expired before presentation]")
        self.assertNotIn(secret, repr(self.client.requests[-1].prompt))

    async def test_same_batch_scope_change_ends_transient_delivery(self):
        manager = self.manager
        manager.config.activity.model_requests_per_invocation = 1
        team = manager.bootstrap_agent_team(
            self.root, existing_members=[self.root],
            member_configs={"ScopeA": {"model": "fixture"}, "ScopeB": {"model": "fixture"}},
        )
        secret = "ORIGINAL_SCOPE_FILE_CONTENT"
        manager.libraries[self.root.private_doc_library_id].write_file("scope.txt", secret)
        self.steps(LLMResponse(tool_calls=[
            ToolCall("read", "read_private_file", {"path": "scope.txt"}),
            ToolCall("scope", "set_operation_scope", {"scope": {"kind": "agent_team", "team_id": team.team_id}}),
        ]), idle())
        admission = await manager.activate_agent(self.root.agent_id)
        await self.wait(admission)
        self.assertIn(team.team_id, self.client.requests[-1].system_instruction)
        self.assertNotIn(secret, repr(self.client.requests[-1].prompt))

    async def assert_transient_capture(self, *, native):
        secret = "INVOCATION_ONLY_OBSERVATION_私有正文"
        events = []
        self.manager.on_system_event = lambda *event: events.append(event)
        self.manager.config.tool_calling_mode = "native" if native else "react"

        async def temporary() -> str:
            return secret

        self.manager.register_tool("temporary", func=temporary, result_storage="transient", memory_capture="content",
            execution_contract=contract())
        action = call("temporary") if native else LLMResponse(text=tool_reply('temporary'))
        checkpoint = AsyncBarrier()
        self.client.steps.extend((ModelStep(action), ModelStep(idle(native=native), checkpoint)))
        admitted = await self.manager.activate_agent(self.root.agent_id)
        export = str(Path(self.workspace.name) / "open-invocation.sqlite")
        try:
            await checkpoint.wait_entered()
            self.assertIn(secret, repr(self.client.requests[-1].prompt))
            self.assertIn(secret, repr(self.root.messages))
            self.assertNotIn(secret, repr(self.root.message_history))
            await self.manager.save_state(export)
            with closing(sqlite3.connect(export)) as database:
                for table in ("agent_messages", "system_memory_events", "execution_payloads"):
                    rows = database.execute(f"SELECT * FROM {table}").fetchall()
                    self.assertTrue(rows, table)
                    self.assertNotIn(secret, repr(rows), table)
                self.assertIn("transient tool result omitted", repr(database.execute("SELECT * FROM agent_messages").fetchall()))
        finally:
            checkpoint.release()
        await self.wait(admitted)
        await self.settle()
        await self.manager.flush_callbacks()
        self.assertNotIn(secret, repr(events))
        self.assertNotIn(secret, repr(self.root.messages))
        job = next(job for job in self.manager._executions.jobs.values() if job.tool.name == "temporary")
        self.assertIsNone(job.result)
        self.assertIsNone(job.outcome_task)
        self.assertFalse(self.manager.inspect_background_task(job.execution_id, actor=self.root).result_available)

    async def test_native_transient_body_is_absent_from_mid_invocation_save(self):
        await self.assert_transient_capture(native=True)

    async def test_text_transient_body_is_absent_from_mid_invocation_save(self):
        await self.assert_transient_capture(native=False)

    async def test_private_filenames_are_transient_in_foreground_and_protected_in_background(self):
        name = "INVOCATION_ONLY_PRIVATE_FILENAME.txt"
        self.manager.libraries[self.root.private_doc_library_id].write_file(name, "private content")
        self.steps(call("list_private_files"), idle())
        admission = await self.manager.activate_agent(self.root.agent_id)
        await self.wait(admission)
        await self.settle()
        self.assertIn(name, repr(self.client.requests[-1].prompt))
        self.assertNotIn(name, repr(self.root.message_history))
        self.assertNotIn(name, repr(self.records("execution_payloads")))

        handle = await self.start("list_private_files")
        await self.finish(handle)
        result = await self.manager.read_background_task_result(handle.execution_id, actor=self.root)
        self.assertIn(name, result.content)

    async def test_reading_a_protected_task_result_creates_only_a_transient_observation(self):
        secret = "LAWFULLY_RETAINED_TASK_BODY"
        self.manager.register_tool("produce", func=lambda: secret, execution_contract=contract(), result_storage="transient")
        handle = await self.start("produce")
        await self.finish(handle)
        self.steps(call("read_background_task_result", {"execution_id": handle.execution_id}), idle())
        admission = await self.manager.activate_agent(self.root.agent_id)
        await self.wait(admission)
        await self.settle()
        self.assertIn(secret, repr(self.client.requests[-1].prompt))
        self.assertNotIn(secret, repr(self.root.message_history))
        self.assertNotIn(secret, repr(self.manager._memory.events))
        bodies = [row for row in self.records("execution_payloads") if secret in repr(row.values)]
        self.assertEqual([row.values["execution_id"] for row in bodies], [handle.execution_id])
        self.assertEqual((await self.manager.read_background_task_result(handle.execution_id, actor=self.root)).content, secret)
        path = str(Path(self.workspace.name) / "task-result.sqlite")
        await self.manager.save_state(path)
        await self.manager.load_state(path)
        reader = next(row for row in self.records("executions") if row.values["tool_name"] == "read_background_task_result")
        self.assertEqual(reader.values["source_references"][0]["execution_id"], handle.execution_id)
        restored_owner = self.manager.root_ai
        result = await self.manager.read_background_task_result(handle.execution_id, actor=restored_owner)
        self.assertEqual(result.content, secret)

        altered = str(Path(self.workspace.name) / "wrong-task-source.sqlite")
        await self.manager.save_state(altered)
        unrelated = next(row for row in self.records("executions") if row.values["tool_name"] == "set_activity_intent")
        with closing(sqlite3.connect(altered)) as database:
            database.execute("UPDATE executions SET source_references=? WHERE execution_id=?", (
                json.dumps([{"kind": "execution_result", "execution_id": unrelated.values["execution_id"]}]),
                reader.values["execution_id"],
            ))
            database.commit()
        with self.assertRaisesRegex(StateRestoreError, "source differs from its bound input"):
            await self.manager.load_state(altered)
        self.assertIs(self.manager.root_ai, restored_owner)
