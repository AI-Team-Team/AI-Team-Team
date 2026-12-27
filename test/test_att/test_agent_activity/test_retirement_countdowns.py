"""A retained Agent resumes the exact remaining personal countdowns."""

import asyncio
import sqlite3
import threading
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from ai_team_team import Agent, StatePersistenceError
from ai_team_team.core.activity.contracts import SuppressionPreference, WakeDuration
from ai_team_team.core.manager.activity.values import ModelUnavailable
from ai_team_team.database.persistence.records import record_digest
from test.test_att.test_agent_activity._support import ActivityTestCase, call, idle
from test.test_att.test_runtime_contracts._fixtures import AsyncBarrier, ModelStep, ScriptedModelClient


class RetirementCountdownTests(ActivityTestCase):
    async def start_countdowns(self):
        manager = self.manager
        manager.register_runtime_clock(self.clock)
        person = manager.register_agent(Agent("Sleeper", "Researcher", self.client))
        owner = person.agent_id
        preferences = [
            await manager.set_notification_suppression(preference, actor=person)
            for preference in (
                SuppressionPreference(scope="all", countdown=WakeDuration(minutes=6)),
                SuppressionPreference(scope="agent", source_id=self.root.agent_id, countdown=WakeDuration(minutes=6)),
                SuppressionPreference(scope="all"),
            )
        ]
        self.steps(call("set_activity_intent", {"intent": {"kind": "sleep", "countdown": {"minutes": 5}}}), idle())
        admission = await manager.activate_agent(owner)
        await self.wait(admission, "sleep")
        await self.settle()
        return person, [item["preference_id"] for item in preferences]

    def script_cooldown(self):
        async def faulty():
            raise RuntimeError("Fixture tool execution failure.")

        self.manager.register_tool("faulty", func=faulty)
        self.steps(call("faulty"))

    async def restart_countdowns(self, offline_seconds):
        path = self.manager.db_path
        await self.manager.close()
        clock = self.clock.restarted(offline_seconds=offline_seconds)
        self.addCleanup(clock.close)
        client = ScriptedModelClient(ModelStep(idle()))
        self.manager = self.make_manager(Agent("Restore", "Fixture", client))
        self.manager.register_runtime_clock(clock)
        await self.manager.load_state(path)
        return clock, client

    async def test_active_sleep_suppression_and_cooldown_count_offline_time_by_default(self):
        self.manager = self.make_manager(self.root, durable=True)
        self.script_cooldown()
        person, preferences = await self.start_countdowns()
        self.clock.advance(60)
        _, client = await self.restart_countdowns(3_600)
        manager = self.manager
        async with asyncio.timeout(10):
            while (manager._activity.timers or manager._activity.suppression_timers):
                await asyncio.sleep(0)
        await self.settle()
        self.assertEqual(manager.inspect_agent_activity(person.agent_id).intent, "idle")
        self.assertEqual(len(client.requests), 1)
        cooldown, = self.records("tool_cooldowns")
        self.assertEqual(manager._activity.cooldown_remaining(cooldown), 0)
        live, = manager.list_notification_suppressions(actor=manager._agents_by_id[person.agent_id])
        self.assertEqual(live["preference_id"], preferences[-1])

    async def test_retirement_freezes_the_tool_cooldown_even_across_included_downtime(self):
        self.manager = self.make_manager(self.root, durable=True)
        self.script_cooldown()
        person, preferences = await self.start_countdowns()
        owner = person.agent_id
        self.clock.advance(60)
        await self.manager.retire_agent(owner, policy="archive")
        cooldown, = self.records("tool_cooldowns")
        self.assertEqual(cooldown.values["paused_remaining_seconds"], 540)
        clock, client = await self.restart_countdowns(3_600)
        manager = self.manager
        self.assertFalse(client.requests)
        self.assertEqual(manager._agents_by_id[owner].lifecycle_state, "archived")
        await manager.reactivate_agent(owner, "fixture")
        cooldown, = self.records("tool_cooldowns")
        self.assertIsNone(cooldown.values["paused_remaining_seconds"])
        self.assertEqual(manager._activity.cooldown_remaining(cooldown), 540)
        self.assertEqual(manager._activity.sessions[owner].sleep_deadline, clock.monotonic() + 240)
        self.assertEqual(manager._activity.suppression_deadlines[preferences[0]], clock.monotonic() + 300)
        clock.move_wall_back(100)
        clock.advance(10)
        self.assertEqual(manager._activity.cooldown_remaining(cooldown), 530)

    async def test_continuing_countdowns_do_not_admit_a_retired_owner(self):
        self.manager = self.make_manager(self.root, durable=True)
        activity = self.manager.config.activity
        activity.sleep_during_retirement = "continue"
        activity.suppression_during_retirement = "continue"
        activity.cooldown_during_retirement = "continue"
        self.script_cooldown()
        person, _ = await self.start_countdowns()
        owner = person.agent_id
        await self.manager.retire_agent(owner, policy="retain")
        _, client = await self.restart_countdowns(3_600)
        self.assertFalse(client.requests)
        self.assertEqual(self.manager._agents_by_id[owner].lifecycle_state, "retained")
        await self.manager.reactivate_agent(owner, "fixture")
        async with asyncio.timeout(10):
            while self.manager._activity.timers or self.manager._activity.suppression_timers:
                await asyncio.sleep(0)
        await self.settle()
        self.assertEqual(self.manager.inspect_agent_activity(owner).intent, "idle")
        self.assertEqual(len(client.requests), 1)
        self.assertEqual(self.manager._activity.cooldown_remaining(self.records("tool_cooldowns")[0]), 0)

    def countdown_records(self, owner):
        return {row.identity: row for row in self.manager._records.snapshot()
                if row.table_name in {"sleep_plans", "notification_suppression"} and row.values["agent_id"] == owner}

    def assert_frozen(self, person, preferences, *, sleep_remaining, suppression_remaining):
        activity = self.manager._activity
        owner = person.agent_id
        self.assertIsNone(activity.sessions[owner].sleep_deadline)
        self.assertNotIn(owner, activity.timers)
        (sleep,) = self.records("sleep_plans")
        self.assertEqual((sleep.values["status"], sleep.values["remaining_seconds"]), ("active", sleep_remaining))
        for preference_id in preferences[:2]:
            self.assertNotIn(preference_id, activity.suppression_timers)
            self.assertNotIn(preference_id, activity.suppression_deadlines)
            preference = self.manager._records.index[("notification_suppression", (preference_id,))]
            self.assertEqual(preference.values["remaining_seconds"], suppression_remaining)
            self.assertEqual(activity.suppression_remaining(preference), suppression_remaining)
            self.assertNotIn(preference_id, activity.suppression_deadlines)
        permanent = self.manager._records.index[("notification_suppression", (preferences[-1],))]
        self.assertIsNone(permanent.values["remaining_seconds"])
        self.assertTrue(permanent.values["permanent"])

    async def assert_resumed(self, person, preferences, clock, *, sleep_remaining, suppression_remaining):
        manager = self.manager
        owner = person.agent_id
        activity = manager._activity
        wake = activity.timers[owner]
        expirations = [activity.suppression_timers[preference_id] for preference_id in preferences[:2]]
        self.assertEqual(activity.sessions[owner].sleep_deadline, clock.monotonic() + sleep_remaining)
        for preference_id in preferences[:2]:
            self.assertEqual(activity.suppression_deadlines[preference_id], clock.monotonic() + suppression_remaining)
        clock.advance(sleep_remaining - 1)
        self.assertEqual(manager.inspect_agent_activity(owner).intent, "sleep")
        clock.advance(1)
        await asyncio.wait_for(wake, 10)
        await self.settle()
        self.assertEqual(manager.inspect_agent_activity(owner).intent, "idle")
        self.assertEqual(self.records("sleep_plans")[0].values["status"], "expired")
        clock.advance(suppression_remaining - sleep_remaining)
        await asyncio.wait_for(asyncio.gather(*expirations), 10)
        live, = manager.list_notification_suppressions(actor=person)
        self.assertEqual(live["preference_id"], preferences[-1])

    async def test_sleep_expired_with_an_unavailable_model_can_reactivate(self):
        self.manager = self.make_manager(self.root, durable=True)
        manager = self.manager
        manager.register_runtime_clock(self.clock)
        blocked_client = ScriptedModelClient(ModelStep(ValueError("Provider rejected the request.")))
        manager.register_llm_client("blocked", blocked_client)
        person = manager.register_agent(Agent("Sleeper", "Researcher", blocked_client))
        owner = person.agent_id

        first = await manager.activate_agent(owner)
        with self.assertRaises(ModelUnavailable):
            await self.wait(first)
        await self.settle()
        await manager.retire_agent(owner, policy="retain")

        self.steps(call("set_activity_intent", {"intent": {"kind": "sleep", "countdown": {"minutes": 5}}}))
        await manager.reactivate_agent(owner, "fixture")
        admitted = await manager.activate_agent(owner)
        await self.wait(admitted, "sleep")
        await self.settle()
        await manager.retire_agent(owner, policy="archive")
        await manager.reactivate_agent(owner, "blocked")

        wake = manager._activity.timers[owner]
        self.clock.advance(300)
        await asyncio.wait_for(wake, 10)
        (expired,) = self.records("sleep_plans")
        view = manager.inspect_agent_activity(owner)
        session = manager._activity.sessions[owner]
        self.assertEqual((expired.values["status"], view.intent, view.availability), ("expired", "continuing", "unavailable"))
        self.assertEqual((session.sleep_id, session.sleep_deadline), (None, None))

        await manager.retire_agent(owner, policy="retain")
        self.steps(idle())
        await manager.reactivate_agent(owner, "fixture")
        admitted = await manager.activate_agent(owner)
        await self.wait(admitted)
        await self.settle()
        self.assertEqual(self.records("sleep_plans"), [expired])
        self.assertEqual(len(blocked_client.requests), 1)
        self.assertEqual(len(self.client.requests), 2)
        await manager.flush_state()

    async def test_retain_pauses_sleep_and_suppression_through_repeated_reactivation(self):
        person, preferences = await self.start_countdowns()
        manager = self.manager
        self.clock.advance(60)
        await manager.retire_agent(person.agent_id, policy="retain")
        self.assert_frozen(person, preferences, sleep_remaining=240, suppression_remaining=300)
        frozen = self.countdown_records(person.agent_id)
        self.clock.advance(3_600)
        await manager._activity.sample_countdowns()
        self.assertEqual(self.countdown_records(person.agent_id), frozen)
        self.assertEqual(len(self.client.requests), 1)

        await manager.reactivate_agent(person.agent_id, "fixture")
        self.clock.advance(30)
        await manager.retire_agent(person.agent_id, policy="retain")
        self.assert_frozen(person, preferences, sleep_remaining=210, suppression_remaining=270)
        self.clock.advance(1_200)
        await manager.reactivate_agent(person.agent_id, "fixture")
        await self.assert_resumed(person, preferences, self.clock, sleep_remaining=210, suppression_remaining=270)

    async def test_reactivation_anchors_countdowns_while_a_later_death_is_pending(self):
        self.manager = self.make_manager(self.root, durable=True)
        manager = self.manager
        activity = manager._activity
        person, preferences = await self.start_countdowns()
        owner = person.agent_id
        self.clock.advance(50)
        await manager.retire_agent(owner, policy="archive")
        self.clock.advance(400)
        barrier = AsyncBarrier()
        commit = manager._records.commit

        async def order_lifecycle_commits(records, **kwargs):
            operation_id = kwargs.get("operation_id") or ""
            if operation_id.startswith("REACTIVATE-"):
                await barrier.pause()
            if operation_id.startswith("DEATH-"):
                raise StatePersistenceError("Rejected death")
            return await commit(records, **kwargs)

        with patch.object(manager._records, "commit", order_lifecycle_commits):
            reactivating = asyncio.create_task(manager.reactivate_agent(owner, "fixture"))
            dying = None
            try:
                async with manager._failover.lock:
                    await barrier.wait_entered()
                    dying = asyncio.create_task(manager.mark_agent_dead(owner, confirm=True))
                    async with asyncio.timeout(10):
                        while owner not in manager._agent_registry.lifecycle_pending:
                            await asyncio.sleep(0)
                    barrier.release()
                    await reactivating
                    self.assertEqual(person.lifecycle_state, "active")
                    self.assertEqual(activity.sessions[owner].sleep_deadline, 700)
                    self.assertNotIn(owner, activity.timers)
                    for preference_id in preferences[:2]:
                        self.assertEqual(activity.suppression_deadlines[preference_id], 760)
                        self.assertNotIn(preference_id, activity.suppression_timers)
                    self.clock.advance(120)
                with self.assertRaisesRegex(StatePersistenceError, "Rejected death"):
                    await dying
            finally:
                barrier.release()
                tasks = (reactivating,) if dying is None else (reactivating, dying)
                await asyncio.gather(*tasks, return_exceptions=True)

        self.assertEqual(person.lifecycle_state, "active")
        self.assertEqual(len(self.client.requests), 1)
        await self.assert_resumed(person, preferences, self.clock, sleep_remaining=130, suppression_remaining=190)

    async def test_archive_binds_durations_to_the_sqlite_receipt_and_resumes_after_restart(self):
        self.manager = self.make_manager(self.root, durable=True)
        manager = self.manager
        person, preferences = await self.start_countdowns()
        owner = person.agent_id
        store = manager._persistence._store(manager.db_path)
        original = store._materialize
        entered, release = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()

        def delay_retirement(snapshot):
            if any(receipt.operation_id.startswith("RETIRE-") for receipt in snapshot.get("_operations", ())):
                loop.call_soon_threadsafe(entered.set)
                if not release.wait(20):
                    raise AssertionError("The retirement writer was not released.")
            return original(snapshot)

        self.clock.advance(45)
        with patch.object(store, "_materialize", delay_retirement):
            retiring = asyncio.create_task(manager.retire_agent(owner, policy="archive"))
            try:
                await asyncio.wait_for(entered.wait(), 10)
                self.assertEqual(person.lifecycle_state, "active")
                self.clock.advance(55)
                retiring.cancel()
            finally:
                release.set()
            with self.assertRaises(asyncio.CancelledError):
                await retiring
        self.assertEqual(person.lifecycle_state, "archived")
        self.assert_frozen(person, preferences, sleep_remaining=200, suppression_remaining=260)
        receipt, records = next(value for key, value in manager._records.receipts.items() if key.startswith("RETIRE-"))
        self.assertEqual(receipt.record_digest, record_digest(records))
        self.assertTrue(all(row.values["sampled_at"] == 100 for row in records))
        frozen = self.countdown_records(owner)

        self.clock.advance(1_200)
        await manager.save_state()
        path = str(Path(self.workspace.name) / "retired-export.sqlite")
        await manager.save_state(path)
        await manager.close()

        clock = self.clock.restarted(offline_seconds=3_600)
        self.addCleanup(clock.close)
        client = ScriptedModelClient(ModelStep(idle()))
        self.manager = self.make_manager(Agent("Placeholder", "Host", client))
        self.manager.register_runtime_clock(clock)
        await self.manager.load_state(path)
        person = self.manager._agents_by_id[owner]
        clock.advance(900)
        self.assertEqual(person.lifecycle_state, "archived")
        self.assert_frozen(person, preferences, sleep_remaining=200, suppression_remaining=260)
        self.assertEqual(self.countdown_records(owner), frozen)
        self.assertFalse(client.requests)
        await self.manager.reactivate_agent(owner, "fixture")
        await self.assert_resumed(person, preferences, clock, sleep_remaining=200, suppression_remaining=260)

    async def assert_sqlite_countdown_rewrite_rolls_back(self, trigger):
        self.manager = self.make_manager(self.root, durable=True)
        manager = self.manager
        person, _preferences = await self.start_countdowns()
        owner = person.agent_id
        await manager.flush_state()
        before = self.countdown_records(owner)
        (sleep,) = self.records("sleep_plans")
        with closing(sqlite3.connect(manager.db_path)) as connection:
            connection.execute(trigger)
            connection.commit()

        self.clock.advance(20)
        with self.assertRaisesRegex(StatePersistenceError, "Final sleep_plans values do not match the timed acceptance"):
            await manager.retire_agent(owner, policy="archive")
        self.assertEqual(person.lifecycle_state, "active")
        self.assertEqual(self.countdown_records(owner), before)
        self.assertFalse(any(key.startswith("RETIRE-") for key in manager._records.receipts))
        with closing(sqlite3.connect(manager.db_path)) as connection:
            stored = connection.execute("SELECT remaining_seconds, sampled_at, state_version FROM sleep_plans WHERE sleep_id = ?",
                (sleep.values["sleep_id"],)).fetchone()
            self.assertEqual(stored, (sleep.values["remaining_seconds"], sleep.values["sampled_at"], sleep.version))
            self.assertEqual(connection.execute("SELECT lifecycle_state FROM agents WHERE agent_id = ?", (owner,)).fetchone(), ("active",))
            self.assertEqual(connection.execute("SELECT count(*) FROM commit_receipts WHERE operation_id LIKE 'RETIRE-%'").fetchone(), (0,))

        with self.assertRaises(StatePersistenceError):
            await manager.close()

    async def test_sqlite_countdown_update_trigger_cannot_change_the_frozen_duration(self):
        await self.assert_sqlite_countdown_rewrite_rolls_back("""
            CREATE TRIGGER change_countdown AFTER UPDATE OF sampled_at ON sleep_plans
            WHEN NEW.sampled_at <> OLD.sampled_at
                AND (SELECT lifecycle_state FROM agents WHERE agent_id = NEW.agent_id) = 'archived'
            BEGIN
                UPDATE sleep_plans SET remaining_seconds = 23.0 WHERE sleep_id = NEW.sleep_id;
            END
        """)

    async def test_sqlite_retirement_receipt_trigger_cannot_change_the_frozen_duration(self):
        await self.assert_sqlite_countdown_rewrite_rolls_back("""
            CREATE TRIGGER change_countdown AFTER INSERT ON commit_receipts
            WHEN NEW.operation_id LIKE 'RETIRE-%'
            BEGIN
                UPDATE sleep_plans SET remaining_seconds = 23.0
                WHERE agent_id IN (SELECT agent_id FROM agents WHERE lifecycle_state = 'archived');
            END
        """)

    async def test_rejected_retirement_leaves_running_deadlines_and_countdown_records(self):
        person, preferences = await self.start_countdowns()
        manager = self.manager
        owner = person.agent_id
        before = self.countdown_records(owner)
        sleep = manager._activity.timers[owner]
        suppression = dict(manager._activity.suppression_timers)
        commit = manager._records.commit

        async def reject_retirement(records, **kwargs):
            if (kwargs.get("operation_id") or "").startswith("RETIRE-"):
                self.clock.advance(60)
                raise StatePersistenceError("Rejected retirement")
            return await commit(records, **kwargs)

        with patch.object(manager._records, "commit", reject_retirement):
            with self.assertRaisesRegex(StatePersistenceError, "Rejected retirement"):
                await manager.retire_agent(owner, policy="archive")
        self.assertEqual(person.lifecycle_state, "active")
        self.assertEqual(self.countdown_records(owner), before)
        self.assertIs(manager._activity.timers[owner], sleep)
        self.assertEqual(manager._activity.suppression_timers, suppression)
        await self.assert_resumed(person, preferences, self.clock, sleep_remaining=240, suppression_remaining=300)
