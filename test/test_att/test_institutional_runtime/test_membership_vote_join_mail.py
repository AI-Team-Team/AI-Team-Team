"""Membership publication solicits newly eligible voters through ordinary mail."""

import unittest
from unittest.mock import patch

from ai_team_team import Agent, StatePersistenceError
from ai_team_team.core.membership import MEMBERSHIP_VOTE_MAIL
from ai_team_team.tool import get_default_tools
from test.test_att.test_state_integrity._support import make_manager


class MembershipVoteJoinMailTests(unittest.IsolatedAsyncioTestCase):
    def make_manager(self, *, volatile=False):
        manager, path, client = make_manager(self, volatile=volatile)
        manager.config.enable_membership_voting = True
        # Check the durable arrival handoff without admitting unrelated model work.
        manager._activity.schedule_notice = lambda _notice_id: None
        return manager, path, client

    async def propose(self, manager, actor, target):
        response = await get_default_tools(manager.tools_context, actor)["initiate_membership_vote"].invoke(
            "add", target, "A new member is needed.", proposed_details={"model": "fixture"},
        )
        return response.split("'")[1]

    def vote_mail(self, manager, owner):
        return [mail for mail in manager.list_agent_inbox(owner, unread_only=False)
                if mail.message_type == MEMBERSHIP_VOTE_MAIL]

    async def test_staged_new_membership_mail_rolls_back_and_can_be_retried(self):
        manager, path, _client = self.make_manager()
        root = manager.root_ai
        parent = manager.create_agent_team(root)
        team = manager.create_agent_team(parent, parent=parent)
        await manager.flush_state()
        proposal_id = await self.propose(manager, team.members[0], "Reviewer")
        add = get_default_tools(manager.tools_context, parent.members[0])["add_team_member"]
        staged = None

        async def reject(*args, **kwargs):
            nonlocal staged
            (registration,) = kwargs["agent_registrations"].values()
            staged = registration.agent
            self.assertNotIn(staged.agent_id, manager._agents_by_id)
            self.assertNotIn(staged, team.members)
            with self.assertRaises(KeyError):
                manager.list_agent_inbox(staged.agent_id)
            self.assertEqual(staged.agent_inbox[0]["payload"]["proposal_id"], proposal_id)
            raise StatePersistenceError("Rejected membership and mail receipt")

        with patch.object(manager._records, "commit", reject):
            with self.assertRaisesRegex(StatePersistenceError, "Rejected membership and mail receipt"):
                await add.invoke(team.team_id, "NewVoter", "fixture", "Review work.", "")
        self.assertIsNotNone(staged)
        self.assertFalse(staged.agent_inbox)
        self.assertFalse(manager._agent_registry.pending)
        self.assertFalse(manager._inbox._staged_mail_ids)
        self.assertEqual(len(team.members), 3)

        await add.invoke(team.team_id, "NewVoter", "fixture", "Review work.", "")
        newcomer = next(member for member in team.members if member.role == "NewVoter")
        (mail,) = self.vote_mail(manager, newcomer.agent_id)
        self.assertEqual(mail.payload, {"team_id": team.team_id, "proposal_id": proposal_id})
        notice = manager._records.index[("agent_notifications", (f"NOTICE-{mail.message_id}",))]
        self.assertEqual((notice.values["source_kind"], notice.values["classification"]), ("personal_mail", "ordinary"))
        await manager.load_state(path)
        self.assertEqual(self.vote_mail(manager, newcomer.agent_id), [mail])

    async def test_member_added_by_a_vote_receives_only_still_open_proposals_in_volatile_mode(self):
        manager, _path, _client = self.make_manager(volatile=True)
        team = manager.create_agent_team(manager.root_ai)
        author, second, third = team.members
        open_id = await self.propose(manager, author, "PendingReviewer")
        resolved_id = await self.propose(manager, author, "NewVoter")
        for voter in (second, third):
            outcome = await get_default_tools(manager.tools_context, voter)["cast_vote"].invoke(resolved_id, "Agree")
        self.assertIn("approved", outcome)
        newcomer = next(member for member in team.members if member.role == "NewVoter")
        (mail,) = self.vote_mail(manager, newcomer.agent_id)
        self.assertEqual(mail.payload["proposal_id"], open_id)
        self.assertIn(("agent_notifications", (f"NOTICE-{mail.message_id}",)), manager._records.index)

    async def test_consensual_late_join_delivers_vote_mail_with_distinct_notice_generations(self):
        manager, path, client = self.make_manager()
        root = manager.root_ai
        founder = manager.register_agent(Agent("Founder", "Researcher", client))
        newcomer = manager.register_agent(Agent("LateInvitee", "Reviewer", client))
        request = manager.create_agent_team(root, existing_members=[founder, newcomer], late_join_policy="open",
            member_configs={"Researcher": {"model": "fixture"}, "Developer": {"model": "fixture"}})
        revision = request.proposal_revision
        await manager.respond_team_invitation(request.request_id, proposal_revision=revision, actor=founder, attitude="accepted")
        created = await manager.create_team_from_formation(request.request_id, proposal_revision=revision, actor=root)
        team = manager.teams[created.team_id]
        proposal_id = await self.propose(manager, founder, "Reviewer")
        owner = newcomer.agent_id
        before = set(manager._records.index)

        result = await manager.respond_team_invitation(request.request_id, proposal_revision=revision, actor=newcomer, attitude="accepted")
        self.assertEqual(result.status, "JOINED")
        (mail,) = self.vote_mail(manager, owner)
        self.assertEqual(mail.payload, {"team_id": team.team_id, "proposal_id": proposal_id})
        arrivals = [record.values for key, record in manager._records.index.items()
                    if key not in before and record.table_name == "agent_notifications" and record.values["agent_id"] == owner]
        self.assertEqual({row["classification"] for row in arrivals}, {"membership", "ordinary"})
        self.assertIn(f"NOTICE-{mail.message_id}", {row["notification_id"] for row in arrivals})
        generations = {row["arrival_generation"] for row in arrivals}
        self.assertEqual(len(generations), len(arrivals))
        self.assertEqual(manager._records.index[("agent_activities", (owner,))].values["arrival_generation"], max(generations))

        await manager.load_state(path)
        team = manager.teams[team.team_id]
        newcomer = manager._agents_by_id[owner]
        # Exercise the trusted relationship boundary directly for a rejoin.
        await manager._messaging.replace_members(team, [person for person in team.members if person is not newcomer], actor=manager.root_ai)
        await manager._messaging.replace_members(team, [*team.members, newcomer], actor=manager.root_ai)
        self.assertEqual(self.vote_mail(manager, owner), [mail])
