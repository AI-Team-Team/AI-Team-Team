"""Shutdown fencing rejects new effects, not factual outcomes already returned."""

import asyncio
import sqlite3
from contextlib import asynccontextmanager, closing
from dataclasses import replace
from unittest.mock import AsyncMock, patch

from ai_team_team import Agent, AuditStatus
from ai_team_team.core.exceptions import RuntimeAdmissionClosedError, StatePersistenceError, ToolPermissionError
from ai_team_team.core.health import HealthSubject
from test.async_waits import wait_for_runtime
from test.governance_client import settle_governance_activity
from test.health_client import HealthModelClient
from test.test_att.test_agent_activity._support import ActivityTestCase, call, personal_control_contract
from test.test_att.test_runtime_contracts._fixtures import AsyncBarrier
from ._lock_support import ObservedLock


class InstitutionalShutdownSettlementTests(ActivityTestCase):
    async def test_shutdown_persists_audit_checkpoints_despite_repeated_worker_cancellation(self):
        providers = AsyncBarrier()
        all_waiting = asyncio.Event()

        class PausedAuditClient(HealthModelClient):
            async def generate(self, *args, **kwargs):
                if self.calls:
                    if providers.entries == 2:
                        all_waiting.set()
                    await providers.pause()
                return await super().generate(*args, **kwargs)

        self.root.llm_client = PausedAuditClient()
        self.manager = self.make_manager(self.root, durable=True)
        manager = self.manager
        admission = await manager.request_health_assessment(HealthSubject(kind="att"), {"kind": "host"})
        try:
            await wait_for_runtime(manager, all_waiting.wait(), label="All auditors await model responses")
            sessions = tuple(session for session in manager._activity.sessions.values() if session.audit_profile)
            self.assertEqual(len(sessions), 3)
            self.assertEqual(len(self.records("audit_findings")), 1)
            observed = sessions[0]
            invocation_id = observed.invocation_id
            checkpoint = AsyncBarrier()
            finalization = AsyncBarrier()
            commit = manager._records.commit
            finish = manager.supervisor.finish_assessment

            async def wait_before_checkpoint(records, **kwargs):
                if any(row.table_name == "audit_activity_checkpoints" and row.values["interrupted"]
                       and row.values["invocation_id"] == invocation_id for row in records):
                    await checkpoint.pause()
                return await commit(records, **kwargs)

            async def wait_before_finalization(*args):
                await finalization.pause()
                await finish(*args)

            with (self.assertNoLogs(manager.logger, level="ERROR"), patch.object(manager._records, "commit", wait_before_checkpoint),
                  patch.object(manager.supervisor, "finish_assessment", wait_before_finalization)):
                shutdown = asyncio.create_task(manager.close())
                try:
                    await checkpoint.wait_entered()
                    with self.assertRaises(ToolPermissionError):
                        manager._activity.require_audit_profile(observed.agent_id)
                    with self.assertRaises(ToolPermissionError):
                        await manager._activity.audit_checkpoint(replace(observed, invocation_id="foreign-invocation"),
                            end_invocation=True, interrupted=True)
                    observed.worker.cancel()
                    checkpoint.release()
                    await finalization.wait_entered()
                    manager.supervisor.audit_tasks[admission.audit_id].cancel()
                finally:
                    checkpoint.release()
                    finalization.release()
                    await wait_for_runtime(manager, shutdown, label="Shutdown settles audit checkpoints")
        finally:
            providers.release()

        owners = {session.agent_id for session in sessions}
        self.assertTrue(all(session.audit_finished.is_set() for session in sessions))
        self.assertTrue(owners.isdisjoint(manager._agents_by_id))
        self.assertFalse(any(team.team_kind == "supervisory" for team in manager.teams.values()))
        self.assertEqual((await manager.wait_for_health_assessment(admission.audit_id)).status, AuditStatus.UNKNOWN)
        with closing(sqlite3.connect(manager.db_path)) as connection:
            stored = connection.execute("SELECT scoped_agent_id FROM audit_activity_checkpoints WHERE audit_id = ? AND interrupted = 1",
                (admission.audit_id,)).fetchall()
            self.assertCountEqual([owner for (owner,) in stored], owners)
            self.assertEqual(connection.execute("SELECT count(*) FROM audit_findings WHERE audit_id = ?", (admission.audit_id,)).fetchone(), (1,))

    async def assert_shutdown_defers_auditor_invocation(self, *, wait_for_invocation_guard):
        client = HealthModelClient()
        self.root.llm_client = client
        self.manager = self.make_manager(self.root, durable=True)
        manager = self.manager
        waiting, fenced = AsyncBarrier(), AsyncBarrier()
        queued_workers = []
        prepare = manager._persistence.prepare_runtime
        guard = Agent.invocation_guard
        stop_executions = manager._executions.close
        finish = manager.supervisor.finish_assessment

        async def wait_for_admission():
            queued_workers.append(asyncio.current_task())
            await waiting.pause()

        async def wait_after_preparation(path):
            await prepare(path)
            if asyncio.current_task().get_name().startswith("att-person-"):
                await wait_for_admission()

        @asynccontextmanager
        async def wait_before_entering_guard(agent):
            if manager.supervisor.is_supervisory_agent(agent.agent_id):
                await wait_for_admission()
            async with guard(agent):
                yield

        async def stop_after_the_fence():
            await fenced.pause()
            await stop_executions()

        async def finish_after_observing_worker(*args):
            await fenced.released.wait()
            await finish(*args)

        admission_wait = (patch.object(Agent, "invocation_guard", wait_before_entering_guard) if wait_for_invocation_guard
                          else patch.object(manager._persistence, "prepare_runtime", wait_after_preparation))
        shutdown = None
        with (self.assertNoLogs(manager.logger, level="ERROR"), admission_wait,
              patch.object(manager._executions, "close", stop_after_the_fence),
              patch.object(manager.supervisor, "finish_assessment", finish_after_observing_worker)):
            try:
                audit = await manager.request_health_assessment(HealthSubject(kind="att"), {"kind": "host"})
                await waiting.wait_entered()
                shutdown = asyncio.create_task(manager.close())
                await fenced.wait_entered()
                waiting.release()
                (error,) = await wait_for_runtime(manager, asyncio.gather(queued_workers[0], return_exceptions=True),
                    label="Queued auditor observes the shutdown fence")
                self.assertIsInstance(error, RuntimeAdmissionClosedError)
            finally:
                waiting.release()
                fenced.release()
                if shutdown is not None:
                    await wait_for_runtime(manager, shutdown, label="Shutdown settles the rejected invocation")

        self.assertFalse(client.calls)
        self.assertFalse(manager._starting_invocations)
        self.assertFalse(manager._agent_wait_edge_counts)
        self.assertEqual((await manager.wait_for_health_assessment(audit.audit_id)).status, AuditStatus.UNKNOWN)
        self.assertTrue(any(row.values["audit_id"] == audit.audit_id and row.values["interrupted"]
                            for row in self.records("audit_activity_checkpoints")))

    async def test_shutdown_defers_auditor_waiting_to_enter_invocation_admission(self):
        await self.assert_shutdown_defers_auditor_invocation(wait_for_invocation_guard=False)

    async def test_shutdown_defers_auditor_waiting_for_its_invocation_guard(self):
        await self.assert_shutdown_defers_auditor_invocation(wait_for_invocation_guard=True)

    async def test_queued_migration_defers_during_shutdown_and_resumes_after_restore(self):
        self.manager = self.make_manager(self.root, durable=True)
        manager = self.manager
        parent = manager.create_agent_team(self.root)
        child = manager.create_agent_team(self.root, parent=parent)
        migration = manager._migration
        with patch.object(migration, "schedule"), patch.object(migration, "complete_request", new=AsyncMock()):
            request = await manager.negotiate_and_execute_migration(child, None, "Become independent.")
        request_id = request.request_id
        queued = ObservedLock(migration.lock)
        fenced = AsyncBarrier()
        stop_executions = manager._executions.close

        async def pause_after_fence():
            await fenced.pause()
            await stop_executions()

        shutdown = None
        with self.assertNoLogs(manager.logger, level="ERROR"), patch.object(migration, "lock", queued), patch.object(
                manager._executions, "close", pause_after_fence):
            try:
                async with queued:
                    migration.schedule(migration.requests[request_id])
                    task = manager._governance.tasks[f"migration:resolve:{request_id}"]
                    await queued.wait_for_attempt(task)
                    shutdown = asyncio.create_task(manager.close())
                    await fenced.wait_entered()
                await wait_for_runtime(manager, task, label="Queued migration defers during shutdown")
                self.assertEqual(manager.inspect_migration_request(request_id).status, "PENDING")
                self.assertIs(child.parent_team, parent)
                self.assertNotIn(f"TOPOLOGY-{request_id}", manager._records.receipts)
            finally:
                fenced.release()
                if shutdown is not None:
                    await wait_for_runtime(manager, shutdown, label="Shutdown releases the migration's database")

        restored = self.make_manager(Agent("Restoring", "Architect", self.client))
        with patch.object(restored._activity, "schedule_notice"):
            await restored.load_state(manager.db_path)
            await settle_governance_activity(restored)
        self.assertTrue(restored.teams[child.team_id].is_independent)
        self.assertEqual(restored.inspect_migration_request(request_id).status, "EXECUTED")

    async def test_returned_foreground_outcome_settles_while_close_waits_for_runtime_gate(self):
        events = []
        self.manager.on_system_event = lambda name, payload: events.append((name, payload))

        async def rejected_notice(error):
            raise error

        for error in (RuntimeAdmissionClosedError("Admission closed"), StatePersistenceError("Writer failed")):
            with patch.object(self.manager.logger, "exception") as errors:
                self.manager._governance.track("retained-position-outbox", rejected_notice(error))
                await asyncio.gather(*tuple(self.manager._governance.tasks.values()), return_exceptions=True)
                if isinstance(error, RuntimeAdmissionClosedError):
                    errors.assert_not_called()
                else:
                    errors.assert_called_once()
        await self.manager.flush_callbacks()
        self.assertTrue(any(name == "governance_admission_deferred" for name, _ in events))
        started, release, settling = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def accepted_operation():
            started.set()
            await release.wait()
            return "The already accepted operation returned."

        self.manager.register_tool("accepted_operation", func=accepted_operation,
            execution_contract=personal_control_contract())
        self.steps(call("accepted_operation"))
        finish = self.manager._executions.finish_result

        async def observe_settlement(job, result):
            settling.set()
            return await finish(job, result)

        with patch.object(self.manager._executions, "finish_result", observe_settlement), patch.object(self.manager.logger, "error") as errors:
            await self.manager.activate_agent(self.root.agent_id)
            await wait_for_runtime(self.manager, started.wait(), label="Accepted tool begins")
            await self.manager._runtime_gate.acquire()
            try:
                closing = asyncio.create_task(self.manager.close())
                async def fenced():
                    while not self.manager._closing:
                        await asyncio.sleep(0)
                await wait_for_runtime(self.manager, fenced(), label="Shutdown fences the current generation")
                release.set()
                await wait_for_runtime(self.manager, settling.wait(), label="Returned outcome reaches local settlement")
            finally:
                self.manager._runtime_gate.release()
                release.set()
            await wait_for_runtime(self.manager, closing, label="Shutdown drains the returned outcome")
            errors.assert_not_called()
        execution = self.records("executions")[0]
        self.assertEqual(execution.values["status"], "completed")
        self.assertFalse(execution.values["outcome_unconfirmed"])
        self.assertEqual(len(self.records("execution_payloads")), 2)
