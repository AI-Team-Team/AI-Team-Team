"""Resource, formation, and ACL handoffs retain their originating generation."""

import asyncio
import json
import sqlite3
import time
import unittest
from contextlib import closing
from unittest.mock import patch

from ai_team_team import Agent, StateRestoreError, TokenLimitExceededError
from ai_team_team.core.exceptions import RuntimeAdmissionClosedError
from ai_team_team.core.manager.restore import preparation
from test.test_att.test_institutional_runtime._lock_support import ObservedLock
from test.test_att.test_runtime_contracts._fixtures import LogicalClock, ScriptedModelClient
from ._support import make_manager


class RestoreAdmissionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.manager, self.path, self.client = make_manager(self)
        self.manager._activity.schedule_notice = lambda _identifier: None
        self.clock = LogicalClock(wall_time=time.time())
        self.addCleanup(self.clock.close)
        self.manager.register_runtime_clock(self.clock)

    def resource_state(self, attempt):
        return self.manager._records.index[("resource_decisions", (attempt,))].values["status"]

    async def parent_resource_request(self):
        self.manager.config.failover_policy = "parent"
        self.manager.register_llm_client("replacement", ScriptedModelClient())
        team = self.manager.create_agent_team(self.manager.root_ai, parent=self.manager.root_ai)
        await self.manager.save_state()
        result = await self.manager.request_model_resource(
            team.members[0], team, TokenLimitExceededError("Fixture exhaustion"),
        )
        self.assertEqual(result.status, "PENDING")
        return result.attempt_id

    async def test_live_resource_preparation_blocks_restore_and_dormant_deadline_does_not(self):
        entered, release = asyncio.Event(), asyncio.Event()
        prepare = self.manager._failover.prepare

        async def held(attempt):
            entered.set()
            await release.wait()
            await prepare(attempt)

        with patch.object(self.manager._failover, "prepare", held):
            attempt = await self.parent_resource_request()
            worker = self.manager._failover.tasks[f"prepare:{attempt}"]
            try:
                await asyncio.wait_for(entered.wait(), 5)
                with self.assertRaisesRegex(StateRestoreError, "model resource operation"):
                    await self.manager.load_state(self.path)
                self.assertEqual(self.resource_state(attempt), "pending")
            finally:
                release.set()
                await asyncio.wait_for(worker, 10)

        timer = self.manager._failover.tasks[f"deadline:{attempt}"]
        self.assertFalse(timer.done())
        await self.manager.load_state(self.path)
        self.assertEqual(self.resource_state(attempt), "interrupted")
        self.assertFalse(self.manager._failover._pending_bindings)
        with self.assertRaises(asyncio.CancelledError):
            await timer

    async def test_failed_restore_keeps_the_original_resource_deadline(self):
        attempt = await self.parent_resource_request()
        if worker := self.manager._failover.tasks.get(f"prepare:{attempt}"):
            await asyncio.wait_for(worker, 10)
        timer = self.manager._failover.tasks[f"deadline:{attempt}"]
        entered, release = asyncio.Event(), asyncio.Event()

        async def rejected(*args, **kwargs):
            entered.set()
            await release.wait()
            raise OSError("Injected recovery rejection")

        with patch.object(preparation, "prepare_domain_recovery", rejected):
            restore = asyncio.create_task(self.manager.load_state(self.path))
            try:
                await asyncio.wait_for(entered.wait(), 10)
                self.clock.advance(self.manager.config.parent_failover_timeout_seconds)
                await asyncio.sleep(0)
                self.assertFalse(timer.done())
                self.assertEqual(self.resource_state(attempt), "pending")
            finally:
                release.set()
                with self.assertRaisesRegex(StateRestoreError, "Injected recovery rejection"):
                    await restore
        await asyncio.wait_for(timer, 10)
        self.assertEqual(self.resource_state(attempt), "expired")

    async def test_queued_formation_response_cannot_use_a_replaced_runtime(self):
        peer = self.manager.register_agent(Agent("Invitee", "Researcher", self.client))
        proposal = self.manager.create_agent_team(
            self.manager.root_ai, existing_members=[peer],
            member_configs={"Writer": {"model": "fixture"}, "Reviewer": {"model": "fixture"}},
        )
        await self.manager.save_state()
        gate = ObservedLock(self.manager._runtime_gate)
        with patch.object(self.manager, "_runtime_gate", gate):
            async with gate:
                restoring = asyncio.create_task(self.manager.load_state(self.path))
                await gate.wait_for_attempt(restoring)
                responding = asyncio.create_task(self.manager.respond_team_invitation(
                    proposal.request_id, proposal_revision=proposal.proposal_revision, actor=peer, attitude="accepted",
                ))
                await gate.wait_for_attempt(responding)
            with self.assertRaises(RuntimeAdmissionClosedError):
                await responding
            await restoring
        self.assertEqual(self.manager.list_team_formation_decisions(proposal.request_id), [])

    async def test_queued_acl_change_cannot_use_a_replaced_runtime(self):
        owner, recipient = (self.manager.create_agent_team(self.manager.root_ai) for _ in range(2))
        await self.manager.save_state()
        permissions = self.manager._library_service
        gate = ObservedLock(permissions.permission_lock)
        with patch.object(permissions, "permission_lock", gate):
            async with gate:
                changing = asyncio.create_task(permissions.change_permission(
                    owner, owner.doc_library.lib_id, "/", recipient.team_id, "READ",
                ))
                await gate.wait_for_attempt(changing)
                await self.manager.load_state(self.path)
            with self.assertRaises(RuntimeAdmissionClosedError):
                await changing
        self.assertFalse(self.manager.check_library_access(recipient.team_id, owner.doc_library.lib_id, "A.md", "READ"))

    async def test_persistent_registrations_reject_before_mutation_during_restore(self):
        await self.manager.save_state()
        entered, release = asyncio.Event(), asyncio.Event()
        recovery = preparation.prepare_domain_recovery
        client = ScriptedModelClient()

        async def pause(*args, **kwargs):
            entered.set()
            await release.wait()
            return await recovery(*args, **kwargs)

        with patch.object(preparation, "prepare_domain_recovery", pause):
            restore = asyncio.create_task(self.manager.load_state(self.path))
            try:
                await asyncio.wait_for(entered.wait(), 5)
                with self.assertRaisesRegex(RuntimeError, "being published"):
                    self.manager.register_preset("waiting", "Fixture", "Cooperate.", [("Reader", "Reads")])
                with self.assertRaisesRegex(RuntimeError, "being published"):
                    self.manager.register_model("waiting", {"ai_note": "Fixture"}, client)
                self.assertNotIn("waiting", self.manager.presets)
                self.assertNotIn("waiting", self.manager.model_configs)
                self.assertNotIn("waiting", self.manager.llm_clients)
            finally:
                release.set()
                await restore

        with closing(sqlite3.connect(self.path)) as database:
            for key in ("presets", "model_configs"):
                stored, = database.execute("SELECT config_value FROM manager_config WHERE config_key=?", (key,)).fetchone()
                self.assertNotIn("waiting", json.loads(stored))
        self.manager.register_preset("waiting", "Fixture", "Cooperate.", [("Reader", "Reads")])
        self.manager.register_model("waiting", {"ai_note": "Fixture"}, client)
        await self.manager.flush_state()
        await self.manager.load_state(self.path)
        self.assertEqual(self.manager.presets["waiting"]["description"], "Fixture")
        self.assertEqual(self.manager.model_configs["waiting"]["ai_note"], "Fixture")
