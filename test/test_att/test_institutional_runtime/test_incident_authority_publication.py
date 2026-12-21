"""Incident handling is serialized with committed changes to its authority."""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, patch

from ai_team_team.core.health import HealthSubject
from test.test_att.test_agent_activity._support import ActivityTestCase
from test.test_att.test_runtime_contracts._fixtures import AsyncBarrier
from ._lock_support import ObservedLock


class IncidentAuthorityPublicationTests(ActivityTestCase):
    async def test_incident_delivery_stages_the_journal_with_its_notice(self):
        manager = self.manager
        team = manager.create_agent_team(self.root, parent=self.root)
        incident = await manager.supervisor.record_incident(HealthSubject(kind="agent_team", subject_id=team.team_id),
            "exact-outbox", {"kind": "host"}, occurrence_id="needs-attention", delivery_mode="queue")
        barrier = AsyncBarrier()
        commit = manager._records.commit

        async def hold(records, **kwargs):
            if (kwargs.get("operation_id") or "").startswith("HEALTH-NOTICE-"):
                await barrier.pause()
            return await commit(records, **kwargs)

        with patch.object(manager._records, "commit", hold):
            delivery = asyncio.create_task(manager.supervisor.deliver_incident(incident, "queue"))
            try:
                await barrier.wait_entered()
                self.assertFalse(any(event.event_type == "health_incident" for event in manager._memory.events.values()))
                path = str(Path(self.workspace.name, "pending-health.sqlite"))
                await manager.save_state(path)
                snapshot = await manager._persistence.read(path)
                self.assertFalse(any(event["event_type"] == "health_incident" for event in snapshot["memory_events"]))
                self.assertFalse(self.records("agent_notifications"))
            finally:
                barrier.release()
                await delivery
        (notice,) = self.records("agent_notifications")
        self.assertIn(notice.values["system_event_id"], manager._memory.events)
        self.assertFalse(self.records("activity_admissions"))

    async def test_one_deceased_recipient_does_not_strand_the_rest_of_its_parent_team(self):
        manager = self.manager
        parent = manager.create_agent_team(self.root)
        child = manager.create_agent_team(self.root, parent=parent)
        dead = parent.members[0]
        incident = await manager.supervisor.record_incident(HealthSubject(kind="agent_team", subject_id=child.team_id),
            "changing-recipients", {"kind": "host"}, occurrence_id="needs-attention", delivery_mode="queue")
        activity = ObservedLock(manager._activity.lock)
        incidents = ObservedLock(manager.supervisor.incident_lock)
        with (patch.object(manager._activity, "lock", activity), patch.object(manager.supervisor, "incident_lock", incidents),
              patch.object(manager._activity, "schedule_notice")):
            async with activity:
                death = asyncio.create_task(manager.mark_agent_dead(dead.agent_id, confirm=True))
                async with asyncio.timeout(5):
                    while dead.agent_id not in manager._agent_registry.death_tasks:
                        await asyncio.sleep(0)
                await activity.wait_for_attempt(manager._agent_registry.death_tasks[dead.agent_id])
                delivery = asyncio.create_task(manager.supervisor.deliver_incident(incident, "queue"))
                await incidents.wait_for_attempt(delivery)
            await asyncio.gather(death, delivery)
        notices = [row for row in self.records("agent_notifications") if row.values["classification"] == "health"]
        self.assertEqual({row.values["agent_id"] for row in notices}, {person.agent_id for person in parent.members})
        self.assertEqual(len(notices), 2)

    async def assert_parent_change_fences(self, action, *, durable):
        if durable:
            self.manager = self.make_manager(self.root, durable=True)
        manager = self.manager
        parent = manager.create_agent_team(self.root)
        subject_team = manager.create_agent_team(self.root, parent=parent)
        actor = parent.members[0]
        incident = await manager.supervisor.record_incident(
            HealthSubject(kind="agent_team", subject_id=subject_team.team_id),
            "changing-parent-authority", {"kind": "host"}, occurrence_id="parent-evidence")
        incident_id = incident.values["incident_id"]

        async def act(kind, *, claim_token=None):
            actor_token = manager._active_tool_agent.set(actor)
            team_token = manager._active_team.set(parent)
            try:
                if kind == "claim":
                    return await manager.claim_health_incident(incident_id)
                return await manager.acknowledge_health_incident(incident_id, 1, claim_token=claim_token)
            finally:
                manager._active_team.reset(team_token)
                manager._active_tool_agent.reset(actor_token)

        claim = await act("claim") if action == "acknowledge" else {}
        previous = manager._records.index[incident.identity]
        event_count = len(self.records("health_incident_events"))
        # Preserve an admitted request before its normal asynchronous finalizer.
        with patch.object(manager._migration, "complete_request", new=AsyncMock()):
            migration = await manager.negotiate_and_execute_migration(subject_team, None, "Voluntary independence.")
            await asyncio.sleep(0)
        gate = ObservedLock(manager._runtime_gate)
        incidents = ObservedLock(manager.supervisor.incident_lock)
        with (patch.object(manager._activity, "schedule_notice"), patch.object(manager, "_runtime_gate", gate),
              patch.object(manager.supervisor, "incident_lock", incidents)):
            async with gate:
                moving = asyncio.create_task(manager._migration.complete_request(migration.request_id))
                await gate.wait_for_attempt(moving)
                self.assertTrue(manager._topology.transition_lock.locked())
                mutation = asyncio.create_task(act(action, claim_token=claim.get("token")))
                await incidents.wait_for_attempt(mutation)
                self.assertFalse(mutation.done())
            await moving
            self.assertTrue(subject_team.is_independent)
            with self.assertRaises(PermissionError):
                await mutation
        settled = manager._records.index[incident.identity]
        if action == "acknowledge":
            self.assertEqual(settled.values["status"], "pending")
            self.assertNotIn("claim", settled.values["evidence"])
            self.assertEqual(settled.values["occurrence_count"], previous.values["occurrence_count"])
            self.assertEqual(len(self.records("health_incident_events")), event_count + 1)
            _receipt, records = manager._records.receipts[f"TOPOLOGY-{migration.request_id}"]
            (released,) = [row for row in records if row.table_name == "health_incident_events"]
            self.assertEqual(released.values["event_kind"], "released")
            self.assertEqual(released.values["actor_agent_id"], actor.agent_id)
        else:
            self.assertEqual(settled, previous)
            self.assertEqual(len(self.records("health_incident_events")), event_count)
        if durable:
            state = await manager._persistence.read(manager.db_path, reconcile=False)
            stored = next(row for row in state["records"] if row.identity == incident.identity)
            self.assertEqual(stored, settled)
        new_claim = await manager.claim_health_incident(incident_id)
        self.assertEqual(new_claim["status"], "CLAIMED")
        self.assertNotEqual(new_claim["token"], claim.get("token"))

    async def test_claim_rechecks_parent_authority_before_volatile_acceptance(self):
        await self.assert_parent_change_fences("claim", durable=False)

    async def test_claim_rechecks_parent_authority_before_durable_acceptance(self):
        await self.assert_parent_change_fences("claim", durable=True)

    async def test_acknowledgement_rechecks_parent_authority_before_volatile_acceptance(self):
        await self.assert_parent_change_fences("acknowledge", durable=False)

    async def test_acknowledgement_rechecks_parent_authority_before_durable_acceptance(self):
        await self.assert_parent_change_fences("acknowledge", durable=True)
