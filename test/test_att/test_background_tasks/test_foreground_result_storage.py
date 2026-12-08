"""Foreground tool bodies live in their invocation and outside durable capture."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

from ai_team_team import LLMResponse, StateRestoreError
from test.test_att.test_agent_activity._support import call, idle
from test.test_att.test_runtime_contracts._fixtures import AsyncBarrier, ModelStep

from ._support import BackgroundTestCase, contract


class ForegroundResultStorageTests(BackgroundTestCase):
    async def assert_transient_capture(self, *, native):
        secret = "INVOCATION_ONLY_OBSERVATION_私有正文"
        events = []
        self.manager.on_system_event = lambda *event: events.append(event)
        self.manager.config.tool_calling_mode = "native" if native else "react"

        async def temporary() -> str:
            return secret

        self.manager.register_tool("temporary", func=temporary, result_storage="transient", memory_capture="content",
            execution_contract=contract())
        action = call("temporary") if native else LLMResponse(text="The notation Action: starts a call.\nAction: temporary()")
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
