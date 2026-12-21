"""A vanished organizational scope cannot remove personal wake guarantees."""

import asyncio
import sqlite3
from contextlib import closing
from unittest.mock import Mock, patch

from sqlalchemy.exc import IntegrityError

from ai_team_team import Agent, StatePersistenceError
from ai_team_team.core.activity.contracts import AgentTeamScope
from test.test_att.test_agent_activity._support import ActivityTestCase, call, idle
from ai_team_team.core.manager.activity.values import capture
from test.test_att.test_runtime_contracts._fixtures import AsyncBarrier, ModelStep, ScriptedModelClient


class SleepScopeTests(ActivityTestCase):
    def sleep_waiting_for(self, person):
        return call("set_activity_intent", {"intent": {"kind": "sleep", "countdown": {"minutes": 5},
            "early_conditions": [{"kind": "message", "source_kind": "agent", "source_id": person.agent_id}]}})

    async def test_sleep_matches_only_the_named_message_source(self):
        self.manager.register_runtime_clock(self.clock)
        named = self.manager.register_agent(Agent("Named", "Peer", self.client))
        other = self.manager.register_agent(Agent("Other", "Peer", self.client))
        self.steps(self.sleep_waiting_for(named), idle())
        admission = await self.manager.activate_agent(self.root.agent_id)
        await self.wait(admission, "sleep")

        await self.manager.deliver_agent_mail(self.root.agent_id, message_type="ordinary",
            payload={"sender_agent_id": named.agent_id})
        await self.manager.send_direct_message(self.root.agent_id, "Unrelated sender.", actor=other)
        await self.settle()
        self.assertEqual(self.manager.inspect_agent_activity(self.root.agent_id).intent, "sleep")
        self.assertEqual(len(self.client.requests), 1)

        await self.manager.send_direct_message(self.root.agent_id, "Matching sender.", actor=named)
        await self.settle()
        self.assertEqual(self.records("sleep_plans")[0].values["status"], "cancelled")
        self.assertEqual(self.manager.inspect_agent_activity(self.root.agent_id).intent, "idle")
        self.assertEqual(len(self.client.requests), 2)

    async def test_sleep_rejects_an_inactive_message_source(self):
        peer = self.manager.register_agent(Agent("Retained", "Peer", self.client))
        await self.manager.retire_agent(peer.agent_id, policy="archive")
        self.steps(self.sleep_waiting_for(peer), idle())
        admission = await self.manager.activate_agent(self.root.agent_id)
        await self.wait(admission)
        self.assertFalse(self.records("sleep_plans"))
        self.assertIn("requires an active ordinary Agent source", str(self.client.requests[-1].prompt))

    async def test_protected_arrival_during_the_sleep_response_is_not_lost_at_the_boundary(self):
        self.manager.register_runtime_clock(self.clock)
        barrier = AsyncBarrier()
        sleep = call("set_activity_intent", {"intent": {"kind": "sleep", "countdown": {"minutes": 5}}})
        self.client.steps.extend((ModelStep(sleep, barrier), ModelStep(idle())))
        admission = await self.manager.activate_agent(self.root.agent_id)
        await barrier.wait_entered()
        try:
            event = self.manager._memory.record_event("permission_changed", agent=self.root,
                persist=False, inherit_context=False, payload={"resource_id": "changed-resource"})
            notice_id = await self.manager._activity.deliver_system_event(event)
        finally:
            barrier.release()
        await self.wait(admission, "sleep")
        await self.settle()
        self.assertEqual(len(self.client.requests), 2)
        self.assertEqual(self.manager.inspect_agent_activity(self.root.agent_id).intent, "idle")
        self.assertEqual(self.records("sleep_plans")[0].values["status"], "cancelled")
        self.assertTrue(any(row.values["notification_id"] == notice_id and row.values["status"] == "presented"
            for row in self.records("notification_claims")))

    async def sleep_with_unavailable_model(self, *, earliest=None, scope=None):
        self.manager.register_runtime_clock(self.clock)
        self.steps(call("set_activity_intent", {"intent": {"kind": "sleep", "countdown": {"minutes": 5}}}), idle())
        admitted = await self.manager.activate_agent(self.root.agent_id, scope=scope)
        await self.wait(admitted, "sleep")
        await self.manager._records.commit((capture(self.manager, "model_availability", agent_id=self.root.agent_id,
            model_alias="fixture", sequence_id="host-resource-repair",
            status="remediation_required" if earliest is None else "recoverable",
            reason="configuration", request_budget=120, sequence_budget=600, last_confirmed={},
            earliest_admission_at=earliest),))
        return self.manager._activity.timers[self.root.agent_id]

    async def test_provider_unavailability_does_not_extend_voluntary_sleep(self):
        timer = await self.sleep_with_unavailable_model()
        self.clock.advance(300)
        await asyncio.wait_for(timer, 10)
        current = self.manager.inspect_agent_activity(self.root.agent_id)
        self.assertEqual(current.intent, "continuing")
        self.assertEqual(current.availability, "unavailable")
        self.assertEqual(self.records("sleep_plans")[0].values["status"], "expired")
        self.assertEqual(len(self.client.requests), 1)
        await self.manager.clear_agent_model_unavailability(self.root.agent_id)
        await self.settle()
        self.assertEqual(len(self.client.requests), 2)
        self.assertEqual(self.manager.inspect_agent_activity(self.root.agent_id).intent, "idle")

    async def test_rejected_sqlite_sleep_expiry_is_reported_and_recovers_after_restart(self):
        self.manager = self.make_manager(self.root, durable=True)
        manager = self.manager
        owner = self.root.agent_id
        observed = Mock()
        manager.on_system_event = observed
        timer = await self.sleep_with_unavailable_model()
        session = manager._activity.sessions[owner]
        sleep_id, deadline = session.sleep_id, session.sleep_deadline

        with closing(sqlite3.connect(manager.db_path)) as connection:
            connection.execute("""
                CREATE TRIGGER reject_sleep_expiry BEFORE UPDATE OF status ON sleep_plans
                WHEN NEW.status = 'expired'
                BEGIN
                    SELECT RAISE(ABORT, 'Rejected sleep expiry');
                END
            """)
            connection.commit()

        self.clock.advance(300)
        await asyncio.wait_for(timer, 10)
        await manager.flush_callbacks()
        observed.assert_any_call("activity_timer_deferred", {
            "agent_id": owner, "error_type": "IntegrityError", "recovery": False,
        })
        self.assertEqual(manager.inspect_agent_activity(owner).intent, "sleep")
        self.assertEqual((session.sleep_id, session.sleep_deadline), (sleep_id, deadline))
        self.assertEqual(len(self.client.requests), 1)
        with self.assertRaisesRegex(IntegrityError, "Rejected sleep expiry"):
            await manager.flush_state()

        with closing(sqlite3.connect(manager.db_path)) as connection:
            self.assertEqual(connection.execute("SELECT status FROM sleep_plans").fetchone(), ("active",))
            connection.execute("DROP TRIGGER reject_sleep_expiry")
            connection.commit()

        with self.assertRaisesRegex(IntegrityError, "Rejected sleep expiry"):
            await manager.close()
        with closing(sqlite3.connect(manager.db_path)) as connection:
            self.assertEqual(connection.execute("SELECT status, remaining_seconds FROM sleep_plans").fetchone(), ("active", 0))

        self.manager = self.make_manager(Agent("Restart", "Architect", self.client), durable=True)
        restarted_clock = self.clock.restarted(offline_seconds=600)
        self.addCleanup(restarted_clock.close)
        self.manager.register_runtime_clock(restarted_clock)
        await self.manager.load_state(manager.db_path)
        self.assertEqual(self.manager.root_ai.agent_id, owner)
        async with asyncio.timeout(10):
            while self.manager.inspect_agent_activity(owner).intent == "sleep":
                await asyncio.sleep(0)
        self.assertEqual(self.manager.inspect_agent_activity(owner).availability, "unavailable")
        await self.manager.clear_agent_model_unavailability(owner)
        await self.settle()
        self.assertEqual(self.manager.inspect_agent_activity(owner).intent, "idle")
        self.assertEqual(len(self.client.requests), 2)
        with closing(sqlite3.connect(manager.db_path)) as connection:
            self.assertEqual(connection.execute("SELECT status FROM sleep_plans").fetchone(), ("expired",))

    async def reject_sleep_expiry(self, *, earliest=None):
        manager = self.manager
        original = manager._records.commit
        timer = await self.sleep_with_unavailable_model(earliest=earliest)

        async def reject_expiry(records, **kwargs):
            if any(row.table_name == "sleep_plans" and row.values["status"] == "expired" for row in records):
                raise StatePersistenceError("Rejected sleep expiry")
            return await original(records, **kwargs)

        with patch.object(manager._records, "commit", reject_expiry):
            self.clock.advance(300)
            await asyncio.wait_for(timer, 10)

    async def test_accepted_model_repair_rearms_overdue_sleep_even_if_observer_is_cancelled(self):
        manager = self.manager
        owner = self.root.agent_id
        await self.reject_sleep_expiry()
        self.assertEqual(manager.inspect_agent_activity(owner).intent, "sleep")
        self.assertNotIn(owner, manager._activity.timers)
        original = manager._records.commit
        accepted = AsyncBarrier()

        async def pause_after_repair(records, **kwargs):
            receipt = await original(records, **kwargs)
            if any(row.table_name == "model_availability" and row.values["reason"] == "host_remediation" for row in records):
                await accepted.pause()
            return receipt

        with patch.object(manager._records, "commit", pause_after_repair):
            repair = asyncio.create_task(manager.clear_agent_model_unavailability(owner))
            try:
                await accepted.wait_entered()
                repair.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await repair
            finally:
                accepted.release()

        await asyncio.wait_for(manager._activity.timers[owner], 10)
        await self.settle()
        self.assertEqual(manager.inspect_agent_activity(owner).intent, "idle")
        self.assertEqual(self.records("sleep_plans")[0].values["status"], "expired")
        self.assertEqual(len(self.client.requests), 2)

    async def test_recoverable_model_can_wake_at_its_retry_time_after_rejected_sleep_expiry(self):
        manager = self.manager
        owner = self.root.agent_id
        await self.reject_sleep_expiry(earliest=360)

        recovery = manager._activity.timers[owner]
        self.clock.advance(59)
        await asyncio.sleep(0)
        self.assertFalse(recovery.done())
        self.assertEqual(len(self.client.requests), 1)

        self.clock.advance(1)
        await asyncio.wait_for(recovery, 10)
        await self.settle()
        self.assertEqual(manager.inspect_agent_activity(owner).intent, "idle")
        self.assertEqual(self.records("sleep_plans")[0].values["status"], "expired")
        self.assertEqual(len(self.client.requests), 2)

    async def test_cancelled_timer_keeps_an_already_accepted_sleep_expiry(self):
        self.manager = self.make_manager(self.root, durable=True)
        manager = self.manager
        owner = self.root.agent_id
        activity = manager._activity
        timer = await self.sleep_with_unavailable_model()
        session = activity.sessions[owner]
        original = manager._records.commit
        accepted = AsyncBarrier()

        async def pause_after_expiry(records, **kwargs):
            receipt = await original(records, **kwargs)
            if any(row.table_name == "sleep_plans" and row.values["status"] == "expired" for row in records):
                await accepted.pause()
            return receipt

        with patch.object(manager._records, "commit", pause_after_expiry):
            self.clock.advance(300)
            try:
                await accepted.wait_entered()
                timer.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(timer, 10)
            finally:
                accepted.release()

        self.assertEqual((session.intent, session.availability), ("continuing", "unavailable"))
        self.assertEqual((session.sleep_id, session.sleep_deadline), (None, None))
        self.assertEqual(self.records("sleep_plans")[0].values["status"], "expired")
        self.assertNotIn(owner, activity.timers)

    async def test_dissolution_during_sleep_wakes_the_same_person_in_personal_scope(self):
        self.manager.register_runtime_clock(self.clock)
        self.manager._activity.schedule_notice = Mock()
        team = self.manager.bootstrap_agent_team(self.root, existing_members=[self.root],
            member_configs={"Research": {"model": "fixture"}, "Review": {"model": "fixture"}})
        self.steps(call("set_activity_intent", {"intent": {"kind": "sleep", "countdown": {"minutes": 5}}}), idle())
        admitted = await self.manager.activate_agent(self.root.agent_id, scope=AgentTeamScope(team_id=team.team_id))
        await self.wait(admitted, "sleep")
        timer = self.manager._activity.timers[self.root.agent_id]
        await self.manager.close_team_conversation(team.team_id)
        self.clock.advance(300)
        await asyncio.wait_for(timer, 10)
        await self.settle()
        self.assertEqual(self.manager.inspect_agent_activity(self.root.agent_id).intent, "idle")
        self.assertEqual(self.manager.inspect_agent_activity(self.root.agent_id).scope.kind, "personal")
        self.assertEqual(len(self.client.requests), 2)
        self.assertEqual(self.root.lifecycle_state, "active")

    async def test_dissolution_ahead_of_wake_admission_preserves_expiry_and_provider_retry(self):
        manager, owner = self.manager, self.root.agent_id
        activity = manager._activity
        manager.register_llm_client("peer", ScriptedModelClient(*(ModelStep(idle()) for _ in range(4))))
        team = manager.bootstrap_agent_team(self.root, existing_members=[self.root],
            member_configs={"Peer1": {"model": "peer"}, "Peer2": {"model": "peer"}})
        wake = await self.sleep_with_unavailable_model(earliest=360, scope=AgentTeamScope(team_id=team.team_id))
        dissolving, wake_queued = AsyncBarrier(), asyncio.Event()
        commit, acquire = manager._records.commit, activity.lock.acquire

        async def hold_dissolution(records, **kwargs):
            if (kwargs.get("operation_id") or "").startswith("DISSOLUTION-"):
                await dissolving.pause()
            return await commit(records, **kwargs)

        async def observe_wait_for_admission():
            if asyncio.current_task() is wake and activity.lock.locked():
                wake_queued.set()
            return await acquire()

        with patch.object(manager._records, "commit", hold_dissolution), patch.object(activity.lock, "acquire", observe_wait_for_admission):
            closing_team = asyncio.create_task(manager.close_team_conversation(team.team_id))
            try:
                await dissolving.wait_entered()
                self.clock.advance(300)
                await asyncio.wait_for(wake_queued.wait(), 10)
            finally:
                dissolving.release()
                await asyncio.wait_for(closing_team, 10)
            await asyncio.wait_for(wake, 10)

        await self.settle()
        view = manager.inspect_agent_activity(owner)
        self.assertEqual((view.intent, view.availability), ("continuing", "unavailable"))
        self.assertEqual(self.records("sleep_plans")[0].values["status"], "expired")
        retry = activity.timers[owner]
        self.clock.advance(59)
        await asyncio.sleep(0)
        self.assertFalse(retry.done())
        self.assertEqual(len(self.client.requests), 1)
        self.clock.advance(1)
        await asyncio.wait_for(retry, 10)
        await self.settle()
        view = manager.inspect_agent_activity(owner)
        self.assertEqual((view.intent, view.scope.kind), ("idle", "personal"))
        self.assertEqual(len(self.client.requests), 2)
