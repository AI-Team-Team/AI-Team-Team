"""Formation outcomes remain ordinary mail across retained lifecycle states."""

import asyncio
from unittest.mock import patch

from ai_team_team import Agent, TeamFormationRevisionPatch
from test.test_att.test_agent_activity._support import ActivityTestCase
from test.test_att.test_institutional_runtime._lock_support import ObservedLock


class FormationOutcomeMailTests(ActivityTestCase):
    async def test_creation_keeps_inactive_invitees_acceptance_separate_from_membership(self):
        self.manager = self.make_manager(self.root, durable=True)
        manager = self.manager
        founder, retained, archived, dead = [manager.register_agent(Agent(name, "Researcher", self.client))
            for name in ("Founder", "Retained", "Archived", "Dead")]
        with patch.object(manager._activity, "schedule_notice"):
            request = await manager.create_agent_team_async(self.root, existing_members=[founder, retained, archived, dead],
                member_configs={"NewA": {}, "NewB": {}}, late_join_policy="open")
            for invitee in (founder, retained, archived, dead):
                await manager.respond_team_invitation(request.request_id, actor=invitee, proposal_revision=1, attitude="accepted")
            await manager.retire_agent(retained.agent_id, policy="retain")
            await manager.retire_agent(archived.agent_id, policy="archive")
            await manager.mark_agent_dead(dead.agent_id, confirm=True)
            dead_history = manager.list_agent_inbox(dead.agent_id, unread_only=False)

            summary = manager.inspect_team_formation(request.request_id, actor=self.root).summary
            self.assertEqual((summary.accepted, summary.eligible_member_count), (4, 3))
            self.assertTrue(summary.can_create)
            result = await manager.create_team_from_formation(request.request_id, actor=self.root, proposal_revision=1)
            self.assertEqual(result.status, "CREATED")
            await manager.load_state(manager.db_path)

            team = manager.teams[result.team_id]
            self.assertEqual(len(team.members), 3)
            self.assertIn(founder.agent_id, {member.agent_id for member in team.members})
            self.assertEqual(len(manager.list_team_formation_decisions(request.request_id)), 4)
            self.assertEqual(manager.list_agent_inbox(dead.agent_id, unread_only=False), dead_history)
            for inactive in (retained, archived, dead):
                invitation = manager.get_team_formation_invitation(request.request_id, inactive.agent_id)
                self.assertEqual(invitation.attitude.value, "accepted")
                self.assertIsNone(invitation.joined_at)
                self.assertNotIn(inactive.agent_id, {member.agent_id for member in team.members})
            for inactive in (retained, archived):
                mail, = [mail for mail in manager.list_agent_inbox(inactive.agent_id)
                         if mail.message_type == "team_formation_created"]
                self.assertFalse(mail.payload["joined"])

            person = await manager.reactivate_agent(archived.agent_id, "fixture")
            self.assertNotIn(person, team.members)
            joined = await manager.respond_team_invitation(request.request_id, actor=person, proposal_revision=1, attitude="accepted")
            self.assertEqual(joined.status, "JOINED")
            self.assertIn(person, team.members)

    async def test_creation_rechecks_the_exact_roster_after_an_invitee_reactivates(self):
        manager = self.manager
        founder, inactive = [manager.register_agent(Agent(name, "Researcher", self.client))
            for name in ("Founder", "Inactive")]
        with patch.object(manager._activity, "schedule_notice"):
            request = await manager.create_agent_team_async(self.root, existing_members=[founder, inactive],
                member_configs={"NewA": {}, "NewB": {}})
            for invitee in (founder, inactive):
                await manager.respond_team_invitation(request.request_id, actor=invitee, proposal_revision=1, attitude="accepted")
            await manager.retire_agent(inactive.agent_id, policy="archive")
            prior_libraries = set(manager.libraries)
            activity = ObservedLock(manager._activity.lock)
            with patch.object(manager._activity, "lock", activity):
                async with activity:
                    reactivation = asyncio.create_task(manager.reactivate_agent(inactive.agent_id, "fixture"))
                    await activity.wait_for_attempt(reactivation)
                    creation = asyncio.create_task(manager.create_team_from_formation(request.request_id,
                        actor=self.root, proposal_revision=1))
                    await activity.wait_for_attempt(creation)
                await reactivation
                with self.assertRaisesRegex(ValueError, "eligible founding membership changed"):
                    await creation

            self.assertFalse(manager.teams)
            self.assertEqual(set(manager.libraries), prior_libraries)
            self.assertFalse(manager._inbox._staged_mail_ids)
            summary = manager.inspect_team_formation(request.request_id, actor=self.root).summary
            self.assertEqual((summary.accepted, summary.eligible_member_count), (2, 4))
            corrected = await manager.create_team_from_formation(request.request_id, actor=self.root, proposal_revision=1)
        self.assertIn(inactive, manager.teams[corrected.team_id].members)

    async def test_pending_death_cannot_remove_an_accepted_founder_from_creation(self):
        self.manager = self.make_manager(self.root, durable=True)
        manager = self.manager
        founder = manager.register_agent(Agent("Founder", "Researcher", self.client))
        commit = manager._records.commit

        async def reject_death(records, **kwargs):
            if (kwargs.get("operation_id") or "").startswith("DEATH-"):
                raise OSError("Rejected death receipt")
            return await commit(records, **kwargs)

        with patch.object(manager._activity, "schedule_notice"), patch.object(manager._records, "commit", reject_death):
            request = await manager.create_agent_team_async(self.root, existing_members=[founder],
                member_configs={name: {} for name in ("NewA", "NewB", "NewC")})
            await manager.respond_team_invitation(request.request_id, actor=founder, proposal_revision=1, attitude="accepted")
            lock = ObservedLock(founder.lifecycle_lock)
            with patch.object(founder, "_lifecycle_lock", lock):
                async with lock:
                    death = asyncio.create_task(manager.mark_agent_dead(founder.agent_id, confirm=True))
                    async with asyncio.timeout(5):
                        while founder.agent_id not in manager._agent_registry.death_tasks:
                            await asyncio.sleep(0)
                    await lock.wait_for_attempt(manager._agent_registry.death_tasks[founder.agent_id])
                    summary = manager.inspect_team_formation(request.request_id, actor=self.root).summary
                    self.assertEqual((summary.accepted, summary.eligible_member_count), (1, 4))
                    self.assertFalse(summary.can_create)
                    with self.assertRaisesRegex(ValueError, "pending lifecycle transition"):
                        await manager.create_team_from_formation(request.request_id, actor=self.root, proposal_revision=1)
                    self.assertFalse(manager.teams)
                with self.assertRaisesRegex(OSError, "Rejected death receipt"):
                    await death
            result = await manager.create_team_from_formation(request.request_id, actor=self.root, proposal_revision=1)
            await manager.load_state(manager.db_path)
        self.assertEqual(result.status, "CREATED")
        self.assertEqual(manager._agents_by_id[founder.agent_id].lifecycle_state, "active")
        self.assertIn(founder.agent_id, {member.agent_id for member in manager.teams[result.team_id].members})

    async def test_death_and_queued_creation_use_only_published_membership(self):
        self.manager = self.make_manager(self.root, durable=True)
        manager = self.manager
        founder = manager.register_agent(Agent("Founder", "Researcher", self.client))
        with patch.object(manager._activity, "schedule_notice"):
            request = await manager.create_agent_team_async(self.root, existing_members=[founder],
                member_configs={name: {} for name in ("NewA", "NewB", "NewC")})
            await manager.respond_team_invitation(request.request_id, actor=founder, proposal_revision=1, attitude="accepted")
            activity = ObservedLock(manager._activity.lock)
            with patch.object(manager._activity, "lock", activity):
                async with activity:
                    creation = asyncio.create_task(manager.create_team_from_formation(request.request_id,
                        actor=self.root, proposal_revision=1))
                    await activity.wait_for_attempt(creation)
                    provisional, = manager.teams.values()
                    self.assertTrue(provisional._publication_pending)
                    self.assertIn(founder, provisional.members)
                    death = asyncio.create_task(manager.mark_agent_dead(founder.agent_id, confirm=True))
                    async with asyncio.timeout(5):
                        while founder.agent_id not in manager._agent_registry.death_tasks:
                            await asyncio.sleep(0)
                    await activity.wait_for_attempt(manager._agent_registry.death_tasks[founder.agent_id])
                with self.assertRaisesRegex(ValueError, "changed during team staging|pending lifecycle transition"):
                    await creation
                self.assertEqual((await death)["state"], "dead")
            self.assertFalse(manager.teams)
            result = await manager.create_team_from_formation(request.request_id, actor=self.root, proposal_revision=1)
            await manager.load_state(manager.db_path)
        self.assertEqual(result.status, "CREATED")
        self.assertIsNone(manager.get_team_formation_invitation(request.request_id, founder.agent_id).joined_at)
        self.assertNotIn(founder.agent_id, {member.agent_id for member in manager.teams[result.team_id].members})

    async def test_automatic_creation_waits_for_unanimous_consent_and_uses_eligible_founders(self):
        manager = self.manager
        founder, retired = [manager.register_agent(Agent(name, "Researcher", self.client))
            for name in ("Founder", "Retired")]
        with patch.object(manager._activity, "schedule_notice"):
            request = await manager.create_agent_team_async(self.root, existing_members=[founder, retired],
                member_configs={"NewA": {}, "NewB": {}}, unanimous_acceptance_action="auto_create")
            first = await manager.respond_team_invitation(request.request_id, actor=retired, proposal_revision=1, attitude="accepted")
            self.assertEqual(first.status, "INVITATION_UPDATED")
            await manager.retire_agent(retired.agent_id, policy="archive")
            self.assertFalse(manager.teams)
            last = await manager.respond_team_invitation(request.request_id, actor=founder, proposal_revision=1, attitude="accepted")
        self.assertEqual(last.status, "CREATED")
        self.assertEqual(len(manager.teams[last.team_id].members), 3)
        self.assertNotIn(retired, manager.teams[last.team_id].members)

    async def test_reaffirming_consent_retries_automatic_creation_without_another_ballot(self):
        manager = self.manager
        first, second = [manager.register_agent(Agent(name, "Researcher", self.client)) for name in ("First", "Second")]
        with patch.object(manager._activity, "schedule_notice"):
            request = await manager.create_agent_team_async(self.root, existing_members=[first, second],
                member_configs={"New": {}}, unanimous_acceptance_action="auto_create")
            await manager.respond_team_invitation(request.request_id, actor=first, proposal_revision=1, attitude="accepted")
            await manager.retire_agent(first.agent_id, policy="archive")
            blocked = await manager.respond_team_invitation(request.request_id, actor=second, proposal_revision=1, attitude="accepted")
            self.assertEqual(blocked.status, "INVITATION_UPDATED")
            self.assertFalse(blocked.summary.can_create)
            self.assertFalse(manager.teams)
            decisions = manager.list_team_formation_decisions(request.request_id)
            await manager.reactivate_agent(first.agent_id, "fixture")
            self.assertFalse(manager.teams)
            created = await manager.respond_team_invitation(request.request_id, actor=first, proposal_revision=1, attitude="accepted")
        self.assertEqual(created.status, "CREATED")
        self.assertEqual(manager.list_team_formation_decisions(request.request_id), decisions)
        self.assertTrue({first, second}.issubset(manager.teams[created.team_id].members))

    async def test_creation_removal_and_abandonment_retain_outcome_mail_after_restore(self):
        self.manager = self.make_manager(self.root, durable=True)
        manager = self.manager
        founder, retained, archived, dead = [
            manager.register_agent(Agent(name, "Researcher", self.client))
            for name in ("Founder", "Retained", "Archived", "Dead")
        ]
        invited = [founder, retained, archived, dead]
        with patch.object(manager._activity, "schedule_notice"):
            requests = [
                await manager.create_agent_team_async(self.root, existing_members=invited,
                    member_configs={name: {"model": "fixture"} for name in ("NewA", "NewB")})
                for _ in range(3)
            ]
            await manager.respond_team_invitation(requests[0].request_id, actor=founder,
                proposal_revision=1, attitude="accepted")
            await manager.respond_team_invitation(requests[0].request_id, actor=retained,
                proposal_revision=1, attitude="declined")
            await manager.retire_agent(retained.agent_id, policy="retain")
            await manager.retire_agent(archived.agent_id, policy="archive")
            await manager.mark_agent_dead(dead.agent_id, confirm=True)
            dead_history = manager.list_agent_inbox(dead.agent_id, unread_only=False)

            created = await manager.create_team_from_formation(requests[0].request_id, actor=self.root, proposal_revision=1)
            revised = await manager.revise_team_formation(requests[1].request_id, actor=self.root, base_revision=1,
                changes=TeamFormationRevisionPatch(existing_member_ids=[founder.agent_id]))
            abandoned = await manager.abandon_team_formation(requests[2].request_id, actor=self.root, proposal_revision=1)
            self.assertEqual((created.status, revised.status, abandoned.status), ("CREATED", "REVISED", "ABANDONED"))
            self.assertIn(founder, manager.teams[created.team_id].members)
            self.assertFalse(set(manager.teams[created.team_id].members) & set(invited[1:]))
            self.assertEqual(manager.get_team_formation_invitation(requests[0].request_id, retained.agent_id).attitude.value, "declined")
            self.assertEqual(manager.list_agent_inbox(dead.agent_id, unread_only=False), dead_history)
            self.assertFalse(self.records("activity_admissions"))
            self.assertEqual(retained.lifecycle_state, "retained")
            self.assertEqual(archived.lifecycle_state, "archived")
            await manager.load_state(manager.db_path)
            self.assertEqual(manager.list_agent_inbox(dead.agent_id, unread_only=False), dead_history)
            for owner in (retained.agent_id, archived.agent_id):
                await manager.reactivate_agent(owner, "fixture")
                person = manager._agents_by_id[owner]
                mail = manager.list_agent_inbox(owner, unread_only=False)
                events = {item.message_type for item in mail}
                self.assertTrue({"team_formation_created", "team_formation_invitation_removed",
                    "team_formation_abandoned"}.issubset(events))
                item = next(item for item in mail if item.message_type == "team_formation_abandoned")
                self.assertEqual(manager.open_agent_mail(item.message_id, actor=person)["payload"]["request_id"],
                    requests[2].request_id)

    async def test_death_receipt_wins_over_a_waiting_formation_outcome(self):
        manager = self.manager
        person = manager.register_agent(Agent("Invitee", "Researcher", self.client))
        with patch.object(manager._activity, "schedule_notice"):
            request = await manager.create_agent_team_async(self.root, existing_members=[person], member_configs={
                "NewA": {"model": "fixture"}, "NewB": {"model": "fixture"}})
            before = manager.list_agent_inbox(person.agent_id, unread_only=False)
            activity = ObservedLock(manager._activity.lock)
            with patch.object(manager._activity, "lock", activity):
                async with activity:
                    death = asyncio.create_task(manager.mark_agent_dead(person.agent_id, confirm=True))
                    async with asyncio.timeout(5):
                        while person.agent_id not in manager._agent_registry.death_tasks:
                            await asyncio.sleep(0)
                    await activity.wait_for_attempt(manager._agent_registry.death_tasks[person.agent_id])
                    abandonment = asyncio.create_task(manager.abandon_team_formation(
                        request.request_id, actor=self.root, proposal_revision=1))
                    await activity.wait_for_attempt(abandonment)
                await death
                self.assertEqual((await abandonment).status, "ABANDONED")
        self.assertEqual(manager.list_agent_inbox(person.agent_id, unread_only=False), before)
        self.assertFalse(manager._inbox._staged_mail_ids)
