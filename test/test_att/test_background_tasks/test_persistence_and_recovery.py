"""History restores without executable bindings, replay, or silent reference repair."""

import asyncio
import json
import sqlite3
from pathlib import Path
from unittest.mock import Mock, patch
from contextlib import closing

from ai_team_team import Agent, RetryableToolError, StateRestoreError
from test.test_att.test_agent_activity._support import idle
from test.test_att.test_runtime_contracts._fixtures import AsyncBarrier, ModelStep

from ._support import BackgroundTestCase, contract


class PersistenceTests(BackgroundTestCase):
    async def durable(self):
        await self.manager.close()
        self.manager = self.make_manager(self.root, durable=True)
        self.manager._activity.schedule_notice = Mock()
        self.manager.register_token_counter("fixture", lambda text: len(text))

    async def completed(self):
        async def operation() -> str:
            return "DURABLE_TASK_RESULT"
        self.manager.register_tool("operation", func=operation, execution_contract=contract(),
                                   resource_resolver=lambda scope, arguments: ())
        handle = await self.start("operation", description="Retained operation", labels=("one", "two"))
        await self.finish(handle)
        return handle

    async def test_attempts_and_completed_outcome_keep_causal_order_after_restore(self):
        await self.durable()
        self.clock.advance(1000)
        self.manager.register_runtime_clock(self.clock)
        self.manager.config.tool_execution_retry_policy = "typed_transient"
        self.manager.config.max_tool_execution_retries = 2
        self.manager.config.tool_execution_retry_backoff_factor = 0
        queued = AsyncBarrier()
        run = self.manager._executions.run
        attempts = 0

        async def operation():
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                self.clock.advance(150)
                execution_id = self.manager._executions.current.get().execution_id
                await self.manager.report_execution_health(execution_id, "healthy", "progress", {"units_completed": 1})
                self.clock.move_wall_back(50)
                await self.manager.report_execution_health(execution_id, "degraded", "progress", {"units_completed": 1})
                raise RetryableToolError("Retry after recording progress and a wall-clock correction.")
            if attempts == 2:
                self.clock.move_wall_back(200)
                raise RetryableToolError("Retry after a wall-clock correction.")
            return "Completed."

        async def run_after_admission(job):
            await queued.pause()
            return await run(job)

        self.manager.register_tool("operation", func=operation,
                                   execution_contract=contract(health_signals=("progress",)))
        with patch.object(self.manager._executions, "run", run_after_admission):
            handle = await self.start("operation")
            try:
                await queued.wait_entered()
                self.clock.move_wall_back(50)
            finally:
                queued.release()
            await self.finish(handle)

        self.steps(idle())
        await self.manager.load_state(self.manager.db_path)
        await self.settle()
        execution = self.manager._records.index[("executions", (handle.execution_id,))].values
        attempts = sorted((row.values for row in self.records("execution_attempts")
                           if row.values["execution_id"] == handle.execution_id), key=lambda row: row["attempt_index"])
        observations = sorted((row.values for row in self.records("execution_observations")
                               if row.values["execution_id"] == handle.execution_id), key=lambda row: row["observation_index"])
        notices = [row.values for row in self.records("agent_notifications")
                   if row.values["execution_id"] == handle.execution_id]
        self.assertEqual((execution["created_at"], execution["started_at"], execution["finished_at"]), (1000, 1000, 1100))
        self.assertEqual([row["started_at"] for row in attempts], [1000, 1100, 1100])
        self.assertEqual([row["observed_at"] for row in observations], [1100, 1100, 1100])
        self.assertEqual([row["created_at"] for row in notices], [1100, 1100])

    async def test_restored_queued_stop_keeps_acknowledgement_after_its_request(self):
        await self.durable()
        self.clock.advance(1000)
        self.manager.register_runtime_clock(self.clock)
        calls = []

        async def operation():
            calls.append(True)
            raise AssertionError("A restored queued execution must not run.")

        self.manager.register_tool("operation", func=operation, execution_contract=contract())
        with patch.object(self.manager._executions, "enqueue"):
            handle = await self.start("operation")
        path = str(Path(self.workspace.name) / "queued.sqlite")
        await self.manager.save_state(path)
        await self.manager.close()

        self.manager = self.make_manager(Agent("StagingRoot", "Architect", self.client))
        self.manager.register_runtime_clock(self.clock)
        self.steps(idle())
        await self.manager.load_state(path)
        await self.settle()
        self.assertNotIn(handle.execution_id, self.manager._executions.jobs)
        commit = self.manager._executions.commit_outcome

        async def move_after_stop_request(records, **options):
            receipt = await commit(records, **options)
            if any(row.table_name == "execution_controls" and row.values["acknowledgement"] == "requested"
                   for row in records):
                self.clock.move_wall_back(100)
            return receipt

        self.clock.advance(50)
        with patch.object(self.manager._executions, "commit_outcome", move_after_stop_request):
            result = await self.manager.cancel_background_task(handle.execution_id, actor=self.manager.root_ai)

        self.assertEqual(result.status, "CANCELLED")
        control, = self.records("execution_controls")
        execution = self.manager._records.index[("executions", (handle.execution_id,))].values
        self.assertEqual((control.values["requested_at"], control.values["acknowledged_at"], execution["finished_at"]),
                         (1050, 1050, 1050))
        self.assertIsNone(execution["started_at"])
        self.assertEqual(calls, [])

    async def test_result_attention_config_and_provenance_round_trip(self):
        await self.durable()
        handle = await self.completed()
        await self.manager.acknowledge_background_task(handle.execution_id, actor=self.root)
        self.manager.config.executions.retain_results_after_source_revocation = False
        await self.manager.save_state()
        await self.manager.load_state(self.manager.db_path)
        self.root = self.manager.root_ai
        view = self.manager.inspect_background_task(handle.execution_id, actor=self.root)
        self.assertEqual((view.execution_state, view.attention_state, view.labels), ("completed", "acknowledged", ("one", "two")))
        self.assertFalse(self.manager.config.executions.retain_results_after_source_revocation)
        self.assertIn("DURABLE_TASK_RESULT", (await self.manager.read_background_task_result(handle.execution_id, actor=self.root)).content)
        self.assertFalse(self.manager._executions.jobs)
        with closing(sqlite3.connect(self.manager.db_path)) as database:
            self.assertEqual(database.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(database.execute("SELECT count(*) FROM execution_payloads").fetchone(), (2,))

    async def test_unfinished_host_task_wakes_same_owner_without_replay_or_reconnect(self):
        await self.durable()
        self.clock.advance(1000)
        self.manager.register_runtime_clock(self.clock)
        started, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def operation() -> str:
            calls.append(True)
            self.clock.advance(80)
            execution_id = self.manager._executions.current.get().execution_id
            await self.manager.report_execution_health(execution_id, "healthy", "progress", {"units_completed": 1})
            started.set()
            await release.wait()
            return "old execution"

        self.manager.register_tool("operation", func=operation, execution_contract=contract(health_signals=("progress",)))
        handle = await self.start("operation")
        await asyncio.wait_for(started.wait(), 5)
        path = str(Path(self.workspace.name) / "running.sqlite")
        await self.manager.save_state(path)
        self.clock.move_wall_back(120)
        owner = self.root.agent_id
        await self.manager.close()
        restored = self.make_manager(Agent("StagingRoot", "Architect", self.client))
        restored.register_runtime_clock(self.clock)
        restored.register_token_counter("fixture", lambda text: len(text))
        self.client.steps.append(ModelStep(idle()))
        self.manager = restored
        await restored.load_state(path)
        await self.settle()
        view = restored.inspect_background_task(handle.execution_id, actor=restored.root_ai)
        self.assertEqual(view.execution_state, "running")
        self.assertTrue(view.outcome_unconfirmed)
        self.assertEqual(calls, [True])
        self.assertNotIn("operation", restored.global_tools)
        self.assertEqual(restored.root_ai.agent_id, owner)
        self.assertIn("1 unconfirmed outcomes", restored._executions.summary(restored.root_ai))
        self.assertTrue(restored._activity.sessions[owner].intent == "idle")
        self.assertNotIn(handle.execution_id, restored._executions.jobs)
        self.assertTrue(all(job.tool.name == "set_activity_intent"
            and job.context.generation == restored._resources.generation for job in restored._executions.jobs.values()))
        self.assertTrue(any(row.values["execution_id"] == handle.execution_id for row in self.records("recovery_incidents")))
        control = await restored.cancel_background_task(handle.execution_id, actor=restored.root_ai)
        self.assertEqual(control.status, "UNCONFIRMED")
        execution = self.manager._records.index[("executions", (handle.execution_id,))]
        self.assertEqual(control.state_version, execution.version)
        stop = next(row for row in self.records("execution_controls") if row.values["execution_id"] == handle.execution_id)
        self.assertEqual(stop.values["acknowledgement"], "uncertain")
        self.assertEqual(stop.values["requested_at"], 1080)

    async def test_private_background_result_restores_without_rereading_original_file(self):
        await self.durable()
        library = self.manager.libraries[self.root.private_doc_library_id]
        library.write_file("private.txt", "TRANSIENT_RESULT_BODY")
        handle = await self.start("read_private_file", {"path": "private.txt"})
        await self.finish(handle)
        library.delete_file("private.txt")
        await self.manager.save_state()
        await self.manager.load_state(self.manager.db_path)
        result = await self.manager.read_background_task_result(handle.execution_id, actor=self.manager.root_ai)
        self.assertIn("TRANSIENT_RESULT_BODY", result.content)
        self.assertNotIn(handle.execution_id, self.manager._executions.jobs)

    async def test_schema_thirteen_is_rejected_before_any_database_mutation(self):
        await self.durable()
        await self.completed()
        target = str(Path(self.workspace.name) / "old-schema.sqlite")
        await self.manager.save_state(target)
        with closing(sqlite3.connect(target)) as database:
            database.execute("UPDATE manager_config SET config_value='13' WHERE config_key='schema_version'")
            database.commit()
        before = Path(target).read_bytes()
        with self.assertRaisesRegex(StateRestoreError, "Unsupported state schema"):
            await self.manager.load_state(target)
        self.assertEqual(Path(target).read_bytes(), before)

    async def test_corrupt_execution_matrix_preserves_original_manager_and_files(self):
        await self.durable()
        handle = await self.completed()
        original_root = self.manager.root_ai
        cases = (
            ("UPDATE executions SET metadata=? WHERE execution_id=?", (json.dumps({"description": "invalid", "labels": [], "origin": "model"}), handle.execution_id)),
            ("UPDATE executions SET source_references=? WHERE execution_id=?", (json.dumps([{"kind": "library", "lib_id": "missing", "path": "file.txt", "scope_team_id": None}]), handle.execution_id)),
            ("UPDATE executions SET contract_snapshot=? WHERE execution_id=?", (json.dumps({"effects": ["self_modification"], "background_allowed": True, "required_scope": "personal", "executor": "callable"}), handle.execution_id)),
            ("UPDATE executions SET started_at=-1 WHERE execution_id=?", (handle.execution_id,)),
            ("UPDATE execution_payloads SET digest='wrong' WHERE execution_id=?", (handle.execution_id,)),
        )
        for index, (statement, arguments) in enumerate(cases):
            with self.subTest(case=index):
                target = str(Path(self.workspace.name) / f"corrupt-{index}.sqlite")
                await self.manager.save_state(target)
                with closing(sqlite3.connect(target)) as database:
                    database.execute(statement, arguments)
                    database.commit()
                with self.assertRaises(StateRestoreError):
                    await self.manager.load_state(target)
                self.assertIs(self.manager.root_ai, original_root)
                self.assertEqual(self.manager.inspect_background_task(handle.execution_id, actor=original_root).execution_state, "completed")
