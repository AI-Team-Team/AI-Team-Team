"""Published organizational changes revalidate affected pending requests."""

import asyncio
import json
import sqlite3
import threading
import unittest
from contextlib import closing
from unittest.mock import patch

from ai_team_team import Agent, StatePersistenceError
from test.governance_client import settle_governance_activity, submit_case_ballots
from test.test_att.test_runtime_contracts._fixtures import LogicalClock
from test.test_att.test_state_integrity._support import make_manager


class MigrationRouteReviewTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.manager, self.path, self.client = make_manager(self)
        self.root = self.manager.root_ai
        self.clock = LogicalClock(wall_time=100)
        self.addCleanup(self.clock.close)
        self.manager.register_runtime_clock(self.clock)
        self.manager.config.migration_policy = "permissive"
        self.enterContext(patch.object(self.manager._activity, "schedule_notice"))

    async def request_migration(self, team, target):
        pending = await self.manager.negotiate_and_execute_migration(team, target, "Request a new parent.")
        self.assertEqual(pending.status, "PENDING")
        await settle_governance_activity(self.manager)
        return pending.request_id

    async def restart(self):
        restored, _, _ = make_manager(self, volatile=True)
        clock = self.clock.restarted(offline_seconds=0)
        self.addCleanup(clock.close)
        restored.register_runtime_clock(clock)
        with patch.object(restored._activity, "schedule_notice"):
            await restored.load_state(self.path)
            await settle_governance_activity(restored)
        return restored

    async def test_target_team_dissolution_marks_pending_request_stale_and_persists_it(self):
        manager = self.manager
        moving = manager.create_agent_team(self.root)
        target = manager.create_agent_team(self.root)
        request_id = await self.request_migration(moving, target)
        case, = manager._governance.cases.values()
        self.assertEqual(case.status, "PENDING")

        await manager.close_team_conversation(target.team_id)
        await settle_governance_activity(manager)

        self.assertEqual(manager.inspect_migration_request(request_id).status, "STALE")
        self.assertEqual(manager._governance.cases[case.case_id].status, "EXPIRED")
        self.assertIsNone(moving.organizational_parent)
        checkpoint = await manager._persistence.read(self.path, reconcile=False)
        saved, = checkpoint["migration_requests"]
        self.assertEqual((saved["request_id"], saved["status"]), (request_id, "STALE"))
        await manager.load_state(self.path)
        self.assertEqual(manager.inspect_migration_request(request_id).status, "STALE")

    async def test_stale_request_and_case_share_the_sqlite_receipt_through_shutdown(self):
        manager = self.manager
        moving = manager.create_agent_team(self.root)
        target = manager.create_agent_team(self.root)
        request_id = await self.request_migration(moving, target)
        case, = manager._governance.cases.values()
        first_voter = case.model_copy(update={"voter_agent_ids": case.voter_agent_ids[:1]})
        await submit_case_ballots(manager, first_voter)
        case = manager._governance.cases[case.case_id]
        self.assertEqual(case.status, "PENDING")
        self.assertEqual(len(case.ballots), 1)
        self.clock.advance(100)

        operation_id = f"TOPOLOGY-{request_id}"
        prepared, written, fenced = asyncio.Event(), asyncio.Event(), asyncio.Event()
        allow_acceptance, allow_publication = threading.Event(), asyncio.Event()
        loop = asyncio.get_running_loop()
        accept = manager._persistence._acceptance_time
        publish = manager._records._settle_publication
        fence = manager._resources.fence

        def wait_for_clock(operation):
            if operation == operation_id:
                loop.call_soon_threadsafe(prepared.set)
                if not allow_acceptance.wait(10):
                    raise TimeoutError("The test did not release the acceptance clock.")
            return accept(operation)

        async def wait_for_publication(future, initial, records, operation, *args, **kwargs):
            if operation == operation_id:
                await asyncio.shield(future)
                written.set()
                await allow_publication.wait()
            return await publish(future, initial, records, operation, *args, **kwargs)

        def observe_fence():
            fence()
            fenced.set()

        shutdown = None
        with (patch.object(manager._persistence, "_acceptance_time", wait_for_clock),
              patch.object(manager._records, "_settle_publication", wait_for_publication),
              patch.object(manager._resources, "fence", observe_fence)):
            try:
                await manager.close_team_conversation(target.team_id)
                await asyncio.wait_for(prepared.wait(), 10)
                self.clock.advance(50)
                allow_acceptance.set()
                await asyncio.wait_for(written.wait(), 10)
                saved = await manager._persistence.read(self.path, reconcile=False)
                saved_request, = saved["migration_requests"]
                saved_case, = saved["governance_cases"]
                self.assertEqual((saved_request["status"], saved_case["status"]), ("STALE", "EXPIRED"))
                self.assertEqual((saved_request["resolved_at"], saved_case["resolved_at"]), (250, 250))
                self.assertEqual(manager.inspect_migration_request(request_id).status, "PENDING")
                self.assertEqual(manager._governance.cases[case.case_id], case)
                shutdown = asyncio.create_task(manager.close())
                await asyncio.wait_for(fenced.wait(), 10)
            finally:
                allow_acceptance.set()
                allow_publication.set()
                if shutdown is not None:
                    await asyncio.wait_for(shutdown, 10)

        restored = await self.restart()
        self.assertEqual(restored.inspect_migration_request(request_id).status, "STALE")
        settled = restored._governance.cases[case.case_id]
        self.assertEqual((settled.status, settled.resolved_at), ("EXPIRED", 250))
        self.assertEqual(settled.ballots, case.ballots)

    async def test_stale_time_follows_committed_dissolution_after_wall_clock_rollback(self):
        manager = self.manager
        moving = manager.create_agent_team(self.root)
        target = manager.create_agent_team(self.root)
        request_id = await self.request_migration(moving, target)
        self.clock.advance(100)
        async with manager._migration.lock:
            await manager.close_team_conversation(target.team_id)
            self.clock.move_wall_back(50)
        await settle_governance_activity(manager)

        checkpoint = await manager._persistence.read(self.path, reconcile=False)
        dissolution, = (row for row in checkpoint["records"]
                        if row.table_name == "chat_events" and row.values["event_kind"] == "dissolve")
        request, = checkpoint["migration_requests"]
        case, = checkpoint["governance_cases"]
        self.assertEqual((request["request_id"], request["status"], case["status"]), (request_id, "STALE", "EXPIRED"))
        self.assertEqual((dissolution.values["created_at"], request["resolved_at"], case["resolved_at"]), (200, 200, 200))

    async def test_target_agent_retirement_rechecks_only_after_a_successful_receipt(self):
        manager = self.manager
        moving = manager.create_agent_team(self.root)
        target = manager.register_agent(Agent("Prospective parent", "Organizer", self.client))
        request_id = await self.request_migration(moving, target)
        case, = manager._governance.cases.values()

        with patch.object(manager._persistence, "submit", side_effect=StatePersistenceError("Rejected retirement")):
            with self.assertRaisesRegex(StatePersistenceError, "Rejected retirement"):
                await manager.retire_agent(target.agent_id, policy="retain")
        await settle_governance_activity(manager)
        self.assertEqual(target.lifecycle_state, "active")
        self.assertEqual(manager.inspect_migration_request(request_id).status, "PENDING")
        self.assertEqual(manager._governance.cases[case.case_id].status, "PENDING")

        await manager.retire_agent(target.agent_id, policy="retain")
        await settle_governance_activity(manager)

        self.assertEqual(target.lifecycle_state, "retained")
        self.assertEqual(manager.inspect_migration_request(request_id).status, "STALE")
        self.assertEqual(manager._governance.cases[case.case_id].status, "EXPIRED")
        self.assertIsNone(moving.organizational_parent)

    async def test_restored_pending_request_uses_committed_parent_retirement_time(self):
        manager = self.manager
        moving = manager.create_agent_team(self.root)
        target = manager.register_agent(Agent("Prospective parent", "Organizer", self.client))
        request_id = await self.request_migration(moving, target)
        case_id, = manager._governance.cases
        self.clock.advance(100)
        # Checkpoint the state that remains when shutdown prevents the review from starting.
        with patch.object(manager._migration, "organization_changed"):
            await manager.retire_agent(target.agent_id, policy="retain")
        self.assertEqual(manager.inspect_migration_request(request_id).status, "PENDING")
        await manager.close()
        self.clock.move_wall_back(50)

        restored = await self.restart()
        request = restored.inspect_migration_request(request_id)
        case = restored._governance.cases[case_id]
        self.assertEqual((request.status, case.status), ("STALE", "EXPIRED"))
        self.assertEqual((request.resolved_at, case.resolved_at), (200, 200))

    async def test_restore_finishes_a_case_left_pending_by_an_earlier_settlement(self):
        manager = self.manager
        moving = manager.create_agent_team(self.root)
        target = manager.create_agent_team(self.root)
        request_id = await self.request_migration(moving, target)
        case_id, = manager._governance.cases
        await manager.close_team_conversation(target.team_id)
        await settle_governance_activity(manager)
        resolution = manager.inspect_migration_request(request_id).resolved_at
        await manager.close()

        with closing(sqlite3.connect(self.path)) as database:
            data, = database.execute("SELECT data FROM governance_cases WHERE case_id = ?", (case_id,)).fetchone()
            open_case = {**json.loads(data), "status": "PENDING", "reason": "", "resolved_at": None}
            database.execute("UPDATE governance_cases SET data = ? WHERE case_id = ?", (json.dumps(open_case), case_id))
            database.commit()

        self.clock.advance(100)
        restored = await self.restart()
        snapshot = await restored._persistence.read(self.path, reconcile=False)
        saved_case, = snapshot["governance_cases"]
        self.assertEqual(restored.inspect_migration_request(request_id).status, "STALE")
        self.assertEqual((saved_case["case_id"], saved_case["status"], saved_case["resolved_at"]),
                         (case_id, "EXPIRED", resolution))

    async def test_captured_ancestor_position_changes_recheck_only_affected_requests(self):
        manager = self.manager
        manager.config.migration_policy = "lineage_path"
        moving = manager.create_agent_team(self.root, parent=self.root)
        ancestor = manager.create_agent_team(self.root, parent=self.root)
        target = manager.create_agent_team(self.root, parent=ancestor)
        unrelated = manager.create_agent_team(self.root)
        request_id = await self.request_migration(moving, target)

        with patch.object(manager._migration, "complete_request", wraps=manager._migration.complete_request) as review:
            await manager.close_team_conversation(unrelated.team_id)
            await settle_governance_activity(manager)
            review.assert_not_called()
        self.assertEqual(manager.inspect_migration_request(request_id).status, "PENDING")

        self.clock.advance(100)
        complete = manager._migration.complete_request

        async def rollback_before_review(identity, *, stale_only=False):
            if identity == request_id and stale_only:
                self.clock.move_wall_back(50)
            await complete(identity, stale_only=stale_only)

        with patch.object(manager._migration, "complete_request", rollback_before_review):
            detached = await manager.negotiate_and_execute_migration(ancestor, None, "Become independent.")
            self.assertEqual(detached.status, "EXECUTED")
            await settle_governance_activity(manager)

        stale = manager.inspect_migration_request(request_id)
        self.assertEqual(stale.status, "STALE")
        self.assertIn("approval path changed", stale.reason)
        self.assertEqual(stale.resolved_at, 200)
        self.assertIs(target.parent_team, ancestor)

    async def test_route_review_leaves_an_approved_request_with_a_valid_path_for_normal_resolution(self):
        manager = self.manager
        manager.config.max_delegation_depth = 3
        target = manager.create_agent_team(self.root, parent=self.root)
        original = manager.create_agent_team(self.root, parent=target)
        moving = manager.create_agent_team(self.root, parent=original)
        request_id = await self.request_migration(moving, target)
        case, = manager._governance.cases.values()
        with patch.object(manager._governance, "schedule_resolution"):
            await submit_case_ballots(manager, case)
        self.assertEqual(manager._governance.cases[case.case_id].status, "APPROVED")

        detached = await manager.negotiate_and_execute_migration(target, None, "Become independent.")
        self.assertEqual(detached.status, "EXECUTED")
        await settle_governance_activity(manager)

        self.assertEqual(manager.inspect_migration_request(request_id).status, "PENDING")
        self.assertIs(moving.parent_team, original)
        await manager._migration.complete_request(request_id)
        await settle_governance_activity(manager)
        self.assertEqual(manager.inspect_migration_request(request_id).status, "EXECUTED")
        self.assertIs(moving.parent_team, target)
