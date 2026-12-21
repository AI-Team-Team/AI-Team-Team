"""Health claims follow the authority that can still handle the incident."""

import asyncio
import sqlite3
import threading
from contextlib import closing, contextmanager
from unittest.mock import AsyncMock, patch

from sqlalchemy.exc import IntegrityError

from ai_team_team import Agent
from ai_team_team.core.health import HealthSubject
from ai_team_team.database.persistence.records import thaw
from ai_team_team.tool.membership import build_membership_tools
from test.async_waits import DEFAULT_RUNTIME_TIMEOUT
from test.governance_client import settle_governance_activity, submit_case_ballots
from test.test_att.test_agent_activity._support import ActivityTestCase
from test.test_att.test_background_tasks._support import contract
from test.test_att.test_runtime_contracts._fixtures import AsyncBarrier
from ._lock_support import ObservedLock


class IncidentClaimLifecycleTests(ActivityTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.manager = self.make_manager(self.root, durable=True)
        self.enterContext(patch.object(self.manager._activity, "schedule_notice"))

    @contextmanager
    def scope(self, team, agent):
        manager = self.manager
        team_token = manager._active_team.set(team)
        agent_token = manager._active_tool_agent.set(agent)
        try:
            yield
        finally:
            manager._active_tool_agent.reset(agent_token)
            manager._active_team.reset(team_token)

    async def record_incident(self, team, occurrence_id, *, fingerprint="health-fault"):
        row = await self.manager.supervisor.record_incident(
            HealthSubject(kind="agent_team", subject_id=team.team_id),
            fingerprint, {"kind": "host", "report": occurrence_id}, occurrence_id=occurrence_id,
        )
        return row.values["incident_id"]

    def parent_with_member(self, person, label, *, parent=None):
        return self.manager.bootstrap_agent_team(self.root, parent=parent, existing_members=[person],
            member_configs={f"{label}Peer{number}": {"model": "fixture"} for number in range(3)})

    def release_events(self, incident_id):
        return [row for row in self.records("health_incident_events")
                if row.values["incident_id"] == incident_id and row.values["event_kind"] == "released"]

    async def assert_persisted_release(self, incident_id, before, prefix):
        manager = self.manager
        expected = {**before, "status": "pending", "state_version": before["state_version"] + 1}
        expected["evidence"] = {key: value for key, value in before["evidence"].items() if key != "claim"}
        self.assertEqual(manager.inspect_health_incident(incident_id), expected)
        (event,) = self.release_events(incident_id)
        self.assertEqual(event.values["actor_agent_id"], before["evidence"]["claim"]["agent_id"])
        self.assertEqual(event.values["occurrence_count"], before["occurrence_count"])
        snapshot = await manager._persistence.read(manager.db_path, reconcile=False)
        stored = {row.identity: row for row in snapshot["records"]}
        row = stored[("health_incidents", (incident_id,))]
        self.assertEqual(thaw(row.values), expected)
        self.assertEqual(stored[event.identity], event)
        (receipt,) = [receipt for key, (receipt, _records) in manager._records.receipts.items()
                      if key.startswith(prefix)]
        self.assertIn(row.receipt_key, receipt.dependencies)
        self.assertIn(event.receipt_key, receipt.dependencies)

    async def assert_retirement_releases_claim(self, policy):
        manager = self.manager
        person = manager.register_agent(Agent("Parent", "Organizer", self.client))
        team = manager.create_agent_team(self.root, parent=person)
        await self.record_incident(team, "original-evidence")
        incident_id = await self.record_incident(team, "recurring-evidence")
        claim = await manager.claim_health_incident(incident_id, actor=person)
        before = manager.inspect_health_incident(incident_id)
        await manager.retire_agent(person.agent_id, policy=policy)
        self.assertEqual(person.lifecycle_state, {"retain": "retained", "archive": "archived"}[policy])
        self.assertTrue(team.is_independent)
        await self.assert_persisted_release(incident_id, before, "RETIRE-")
        new_claim = await manager.claim_health_incident(incident_id)
        self.assertIsNone(new_claim["agent_id"])
        self.assertNotEqual(new_claim["token"], claim["token"])

    async def test_retain_releases_the_retired_agents_claim(self):
        await self.assert_retirement_releases_claim("retain")

    async def test_archive_releases_the_retired_agents_claim(self):
        await self.assert_retirement_releases_claim("archive")

    async def test_departure_releases_only_claims_owned_through_that_parent_team(self):
        manager = self.manager
        manager.config.max_delegation_depth = 3
        shared = manager.register_agent(Agent("Shared", "Researcher", self.client))
        administrator = manager.create_agent_team(self.root)
        first_parent = self.parent_with_member(shared, "First", parent=administrator)
        second_parent = self.parent_with_member(shared, "Second")
        first = await self.record_incident(manager.create_agent_team(self.root, parent=first_parent), "first")
        second = await self.record_incident(manager.create_agent_team(self.root, parent=second_parent), "second")
        peer_incident = await self.record_incident(manager.create_agent_team(self.root, parent=first_parent), "peer")
        peer = next(member for member in first_parent.members if member is not shared)
        with self.scope(first_parent, peer):
            await manager.claim_health_incident(peer_incident)
        with self.scope(first_parent, shared):
            first_claim = await manager.claim_health_incident(first)
        with self.scope(second_parent, shared):
            second_claim = await manager.claim_health_incident(second)
        before = manager.inspect_health_incident(first)
        unaffected = [manager.inspect_health_incident(incident_id) for incident_id in (second, peer_incident)]

        admin = administrator.members[0]
        with self.scope(administrator, admin):
            remove = build_membership_tools(manager, admin)["remove_team_member"].func
            await remove(first_parent.team_id, shared.name)

        self.assertNotIn(shared, first_parent.members)
        self.assertIn(shared, second_parent.members)
        await self.assert_persisted_release(first, before, "MEMBERSHIP-")
        self.assertEqual([manager.inspect_health_incident(incident_id) for incident_id in (second, peer_incident)], unaffected)
        with self.scope(first_parent, peer):
            peer_claim = await manager.claim_health_incident(first)
            self.assertNotEqual(peer_claim["token"], first_claim["token"])
        with self.scope(second_parent, shared):
            self.assertEqual(await manager.claim_health_incident(second), second_claim)
        await manager.supervisor.release_claims(peer.agent_id, incident_id=first, claim_token=peer_claim["token"])
        await manager._messaging.replace_members(first_parent, [*first_parent.members, shared], actor=self.root)
        with self.scope(first_parent, shared):
            fresh_claim = await manager.claim_health_incident(first)
            with self.assertRaisesRegex(PermissionError, "exact processing claim"):
                await manager.acknowledge_health_incident(first, 1, claim_token=first_claim["token"])
            result = await manager.acknowledge_health_incident(first, 1, claim_token=fresh_claim["token"])
        self.assertEqual(result["status"], "ACKNOWLEDGED")

    async def test_dissolution_releases_claims_held_by_the_former_parent_members(self):
        manager = self.manager
        parent = manager.create_agent_team(self.root)
        subject = manager.create_agent_team(self.root, parent=parent)
        incident_id = await self.record_incident(subject, "dissolving-parent")
        with self.scope(parent, parent.members[0]):
            await manager.claim_health_incident(incident_id)
        before = manager.inspect_health_incident(incident_id)
        await manager.close_team_conversation(parent.team_id)
        self.assertTrue(subject.is_independent)
        self.assertFalse(parent.members)
        await self.assert_persisted_release(incident_id, before, "DISSOLUTION-")

    async def test_reparenting_preserves_claims_with_authority_under_the_new_parent(self):
        manager = self.manager
        manager.config.migration_policy = "permissive"
        shared = manager.register_agent(Agent("Shared", "Researcher", self.client))
        original = self.parent_with_member(shared, "Original")
        target = self.parent_with_member(shared, "Target")
        subject = manager.create_agent_team(self.root, parent=original)
        sibling = manager.create_agent_team(self.root, parent=original)
        former = next(member for member in original.members if member is not shared)
        lost = await self.record_incident(subject, "former-parent")
        retained = await self.record_incident(subject, "shared-member", fingerprint="shared-member")
        host = await self.record_incident(subject, "host-claim", fingerprint="host-claim")
        unrelated = await self.record_incident(sibling, "unrelated-subject")
        with self.scope(original, former):
            previous_claim = await manager.claim_health_incident(lost)
            sibling_claim = await manager.claim_health_incident(unrelated)
        with self.scope(original, shared):
            shared_claim = await manager.claim_health_incident(retained)
        host_claim = await manager.claim_health_incident(host)
        before = manager.inspect_health_incident(lost)

        with patch.object(manager._migration, "complete_request", new=AsyncMock()):
            request = await manager.negotiate_and_execute_migration(subject, target, "Request a new parent.")
            await settle_governance_activity(manager)
            (case,) = [case for case in manager._governance.cases.values() if case.business_id == request.request_id]
            await submit_case_ballots(manager, case)
            await settle_governance_activity(manager)
        await manager._migration.complete_request(request.request_id)

        self.assertIs(subject.parent_team, target)
        await self.assert_persisted_release(lost, before, "TOPOLOGY-")
        with self.scope(target, shared):
            self.assertEqual(await manager.claim_health_incident(retained), shared_claim)
            self.assertNotEqual((await manager.claim_health_incident(lost))["token"], previous_claim["token"])
        with self.scope(original, former):
            self.assertEqual(await manager.claim_health_incident(unrelated), sibling_claim)
        self.assertEqual(await manager.claim_health_incident(host), host_claim)

    async def test_death_releases_claims_before_a_provider_confirms_stopping(self):
        manager = self.manager
        manager.config.executions.cancellation_grace_seconds = DEFAULT_RUNTIME_TIMEOUT
        running, stopping = AsyncBarrier(), AsyncBarrier()

        class Provider:
            async def execute(self, call):
                await running.pause()

            async def cancel(self, execution_id):
                await stopping.pause()
                return True

        manager.register_executor("provider", Provider())
        manager.register_tool("work", func=lambda: "unused", executor="provider",
                              execution_contract=contract(cancellation="provider"))
        person = manager.register_agent(Agent("Parent", "Organizer", self.client))
        subject = manager.create_agent_team(self.root, parent=person)
        incident_id = await self.record_incident(subject, "death-while-stopping")
        previous = await manager.claim_health_incident(incident_id, actor=person)
        before = manager.inspect_health_incident(incident_id)
        await manager.start_background_task("work", {}, actor=person)
        death = None
        try:
            await running.wait_entered()
            death = asyncio.create_task(manager.mark_agent_dead(person.agent_id, confirm=True))
            await stopping.wait_entered()
            self.assertEqual(person.lifecycle_state, "dead")
            self.assertTrue(subject.is_independent)
            self.assertFalse(death.done())
            await self.assert_persisted_release(incident_id, before, "DEATH-")
            new_claim = await manager.claim_health_incident(incident_id)
            self.assertNotEqual(new_claim["token"], previous["token"])
        finally:
            stopping.release()
            running.release()
            if death is not None:
                await death
        self.assertEqual(await manager.claim_health_incident(incident_id), new_claim)

    async def test_rejected_retirement_rolls_back_lifecycle_and_incident_release(self):
        manager = self.manager
        person = manager.register_agent(Agent("Parent", "Organizer", self.client))
        team = manager.create_agent_team(self.root, parent=person)
        incident_id = await self.record_incident(team, "retirement-rejected")
        claim = await manager.claim_health_incident(incident_id, actor=person)
        before = manager.inspect_health_incident(incident_id)
        await manager.flush_state()
        with closing(sqlite3.connect(manager.db_path)) as connection:
            connection.execute("""
                CREATE TRIGGER reject_claim_release BEFORE INSERT ON health_incident_events
                WHEN NEW.event_kind = 'released'
                BEGIN SELECT RAISE(ABORT, 'Rejected incident release'); END
            """)

        with self.assertRaisesRegex(IntegrityError, "Rejected incident release"):
            await manager.retire_agent(person.agent_id, policy="archive")

        self.assertEqual(person.lifecycle_state, "active")
        self.assertEqual(team.organizational_parent.principal_id, person.agent_id)
        self.assertEqual(manager.inspect_health_incident(incident_id), before)
        self.assertFalse(self.release_events(incident_id))
        self.assertEqual(await manager.claim_health_incident(incident_id, actor=person), claim)
        with closing(sqlite3.connect(manager.db_path)) as connection:
            self.assertEqual(connection.execute("SELECT lifecycle_state FROM agents WHERE agent_id = ?",
                (person.agent_id,)).fetchone(), ("active",))
            self.assertEqual(connection.execute("SELECT status FROM health_incidents WHERE incident_id = ?",
                (incident_id,)).fetchone(), ("claimed",))
            self.assertEqual(connection.execute("SELECT count(*) FROM health_incident_events WHERE event_kind = 'released'").fetchone(), (0,))
        with self.assertRaisesRegex(IntegrityError, "Rejected incident release"):
            await manager.close()

    async def test_cancelled_departure_settles_before_a_waiting_member_can_claim(self):
        manager = self.manager
        person = manager.register_agent(Agent("Leaving", "Researcher", self.client))
        parent = self.parent_with_member(person, "Remaining")
        subject = manager.create_agent_team(self.root, parent=parent)
        incident_id = await self.record_incident(subject, "departure-in-flight")
        with self.scope(parent, person):
            previous = await manager.claim_health_incident(incident_id)

        remaining = [member for member in parent.members if member is not person]
        await manager.flush_state()
        entered, proceed = threading.Event(), threading.Event()
        store = manager._persistence._store(manager.db_path)
        write = store.write

        def hold_write(snapshot):
            entered.set()
            if not proceed.wait(DEFAULT_RUNTIME_TIMEOUT):
                raise TimeoutError("The test did not release the membership transaction.")
            return write(snapshot)

        async def new_claim():
            with self.scope(parent, remaining[0]):
                return await manager.claim_health_incident(incident_id)

        incident_lock = ObservedLock(manager.supervisor.incident_lock)
        with patch.object(store, "write", hold_write), patch.object(manager.supervisor, "incident_lock", incident_lock):
            departure = asyncio.create_task(manager._messaging.replace_members(parent, remaining, actor=self.root))
            competing = None
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, DEFAULT_RUNTIME_TIMEOUT))
                departure.cancel()
                competing = asyncio.create_task(new_claim())
                await incident_lock.wait_for_attempt(competing)
                self.assertIn(person, parent.members)
                self.assertFalse(competing.done())
            finally:
                proceed.set()
                results = await asyncio.gather(*(task for task in (departure, competing) if task is not None),
                    return_exceptions=True)

        cancelled, replacement = results
        self.assertIsInstance(cancelled, asyncio.CancelledError)
        self.assertEqual(parent.members, remaining)
        self.assertEqual(replacement["agent_id"], remaining[0].agent_id)
        self.assertNotEqual(replacement["token"], previous["token"])
        self.assertEqual(len(self.release_events(incident_id)), 1)
