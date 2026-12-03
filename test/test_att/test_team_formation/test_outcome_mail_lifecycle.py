"""Formation outcomes remain ordinary mail across retained lifecycle states."""

import asyncio
from unittest.mock import patch

from ai_team_team import Agent, TeamFormationRevisionPatch
from test.test_att.test_agent_activity._support import ActivityTestCase
from test.test_att.test_institutional_runtime._lock_support import ObservedLock


class FormationOutcomeMailTests(ActivityTestCase):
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
