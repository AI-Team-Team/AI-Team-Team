"""Host lifecycle history maps accepted execution and stop evidence separately."""

import asyncio
from unittest.mock import Mock, patch

from ai_team_team import Agent, ExecutionHistoryEntry
from ai_team_team.core.exceptions import ToolPermissionError

from ._support import BackgroundTestCase, contract


class HostExecutionHistoryTests(BackgroundTestCase):
    async def test_retained_archived_and_dead_history_survives_reopening_sqlite(self):
        self.manager = self.make_manager(self.root, durable=True)
        manager = self.manager
        manager.register_runtime_clock(self.clock)
        manager._activity.schedule_notice = Mock()
        retained, archived, dead = [manager.register_agent(Agent(name, "Researcher", self.client))
                                     for name in ("Retained", "Archived", "Dead")]

        async def private_operation(secret: str) -> str:
            return f"private result for {secret}"

        manager.register_tool("private_operation", func=private_operation, execution_contract=contract())
        completed = await manager.start_background_task("private_operation", {"secret": "private input"},
            actor=retained, description="private description", labels=("private label",))
        await self.finish(completed)
        await manager.retire_agent(retained.agent_id, policy="retain")

        with patch.object(manager._executions, "enqueue"):
            queued = await manager.start_background_task("private_operation", {"secret": "queued input"}, actor=archived)
        self.assertEqual((await manager.cancel_background_task(queued.execution_id, actor=archived)).status, "CANCELLED")
        await manager.retire_agent(archived.agent_id, policy="archive")

        started = asyncio.Event()

        class Provider:
            async def execute(self, call):
                started.set()
                await asyncio.Event().wait()

            async def cancel(self, execution_id):
                return False

        manager.register_executor("unconfirmed", Provider())
        manager.register_tool("external_operation", func=lambda: "unused", executor="unconfirmed",
            execution_contract=contract(cancellation="provider"))
        running = await manager.start_background_task("external_operation", {}, actor=dead)
        await asyncio.wait_for(started.wait(), 10)
        self.assertEqual((await manager.mark_agent_dead(dead.agent_id, confirm=True))["tasks"][0]["status"], "UNCONFIRMED")

        history = {}
        before = manager._state_version, manager._records.snapshot(), dict(manager._records.receipts)
        for person, state, handle, execution_state, stop_status in (
            (retained, "retained", completed, "completed", "not_requested"),
            (archived, "archived", queued, "cancelled", "confirmed"),
            (dead, "dead", running, "running", "unconfirmed"),
        ):
            owner_id = person.agent_id
            entry, = manager.list_agent_execution_history(owner_id)
            self.assertIsInstance(entry, ExecutionHistoryEntry)
            self.assertEqual((entry.owner_agent_id, entry.execution_id), (owner_id, handle.execution_id))
            self.assertEqual((entry.execution_state, entry.stop_status), (execution_state, stop_status))
            self.assertEqual(entry.stop_requested, stop_status != "not_requested")
            self.assertEqual(entry.stop_confirmed, stop_status == "confirmed")
            self.assertEqual(entry.outcome_unconfirmed, stop_status == "unconfirmed")
            self.assertEqual(entry.started_at is None, execution_state == "cancelled")
            self.assertEqual(entry.finished_at is None, execution_state == "running")
            self.assertEqual(person.lifecycle_state, state)
            self.assertEqual(set(entry.model_dump()), {"execution_id", "owner_agent_id", "execution_state", "outcome_unconfirmed",
                "created_at", "started_at", "finished_at", "stop_status", "stop_requested", "stop_confirmed"})
            with self.assertRaises(PermissionError):
                await manager.read_background_task_result(handle.execution_id, actor=person)
            history[owner_id] = state, entry
        self.assertEqual((manager._state_version, manager._records.snapshot(), dict(manager._records.receipts)), before)
        path = manager.db_path
        await manager.close()

        self.manager = self.make_manager(Agent("Placeholder", "Host", self.client))
        await self.manager.load_state(path)
        for owner_id, (state, entry) in history.items():
            self.assertEqual(self.manager.list_agent_execution_history(owner_id), (entry,))
            self.assertEqual(self.manager._agents_by_id[owner_id].lifecycle_state, state)
        self.assertFalse(self.client.requests)

    async def complete_while_stopping(self, *, provider_confirms):
        manager = self.manager
        person = manager.register_agent(Agent("Person", "Researcher", self.client))
        started, stop_requested, release_stop = asyncio.Event(), asyncio.Event(), asyncio.Event()

        class Provider:
            async def execute(self, call):
                started.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    return "The operation completed independently."

            async def cancel(self, execution_id):
                stop_requested.set()
                await release_stop.wait()
                return provider_confirms

        manager.register_executor("provider", Provider())
        manager.register_tool("operation", func=lambda: "unused", executor="provider", execution_contract=contract(cancellation="provider"))
        manager.config.executions.cancellation_grace_seconds = 10.0
        handle = await manager.start_background_task("operation", {}, actor=person)
        await asyncio.wait_for(started.wait(), 10)
        cancelling = asyncio.create_task(manager.cancel_background_task(handle.execution_id, actor=person))
        try:
            await asyncio.wait_for(stop_requested.wait(), 10)
            await self.finish(handle)
            identity = ("executions", (handle.execution_id,))
            terminal = manager._records.index[identity]
        finally:
            release_stop.set()
            result = await cancelling
        self.assertEqual(result.status, "ALREADY_TERMINAL")
        self.assertEqual(manager._records.index[identity], terminal)
        await manager.retire_agent(person.agent_id, policy="retain")
        return person

    async def test_committed_completion_does_not_confirm_an_unacknowledged_stop(self):
        person = await self.complete_while_stopping(provider_confirms=False)
        entry, = self.manager.list_agent_execution_history(person.agent_id)
        self.assertEqual((entry.execution_state, entry.stop_status), ("completed", "unconfirmed"))
        self.assertTrue(entry.stop_requested)
        self.assertFalse(entry.stop_confirmed)
        self.assertFalse(entry.outcome_unconfirmed)

    async def test_confirmed_stop_is_retained_alongside_concurrent_completion_after_restore(self):
        self.manager = self.make_manager(self.root, durable=True)
        self.manager._activity.schedule_notice = Mock()
        person = await self.complete_while_stopping(provider_confirms=True)
        entry, = self.manager.list_agent_execution_history(person.agent_id)
        self.assertEqual((entry.execution_state, entry.stop_status), ("completed", "confirmed"))
        self.assertTrue(entry.stop_requested and entry.stop_confirmed)
        self.assertFalse(entry.outcome_unconfirmed)
        path = self.manager.db_path
        await self.manager.close()
        self.manager = self.make_manager(Agent("Placeholder", "Host", self.client))
        await self.manager.load_state(path)
        self.assertEqual(self.manager.list_agent_execution_history(person.agent_id), (entry,))

    async def test_history_requires_the_host_even_inside_a_root_agent_executor(self):
        manager = self.manager
        person = manager.register_agent(Agent("Person", "Researcher", self.client))
        await manager.retire_agent(person.agent_id, policy="archive")
        self.assertEqual(manager.list_agent_execution_history(person.agent_id), ())
        with self.assertRaisesRegex(ValueError, "retained, archived, or dead"):
            manager.list_agent_execution_history(self.root.agent_id)
        with self.assertRaises(KeyError):
            manager.list_agent_execution_history("unknown-owner")
        self.assertNotIn("list_agent_execution_history", manager.get_available_tools(None, self.root))
        denied = asyncio.Event()

        async def try_history():
            try:
                manager.list_agent_execution_history(person.agent_id)
            except ToolPermissionError:
                denied.set()
            return "Query attempted."

        manager.register_tool("try_history", func=try_history, execution_contract=contract())
        await self.finish(await self.start("try_history"))
        self.assertTrue(denied.is_set())
        self.assertEqual(person.lifecycle_state, "archived")
