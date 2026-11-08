"""Native and Text activity receive membership voting through ordinary mail."""

import json
from unittest.mock import patch

from ai_team_team import ATTConfig, LLMResponse
from ai_team_team.core.activity.contracts import AgentTeamScope
from ai_team_team.core.membership import MEMBERSHIP_VOTE_MAIL
from test.test_att.test_agent_activity._support import ActivityTestCase, call, idle
from test.test_att.test_runtime_contracts._fixtures import ModelStep, ScriptedModelClient


def action(native, name, **arguments):
    if native:
        return call(name, arguments, call_id=name)
    values = ", ".join(f"{key}={value!r}" for key, value in arguments.items())
    return LLMResponse(text=f"Action: {name}({values})")


class MembershipVoteMailTests(ActivityTestCase):
    async def exercise_mail(self, *, native):
        await self.manager.close()
        self.client.native = native
        self.manager = self.make_manager(self.root, config=ATTConfig(
            workspace_root=self.workspace.name, enable_membership_voting=True,
            tool_calling_mode="native" if native else "text_react",
        ))
        recipient_client = ScriptedModelClient(ModelStep(idle(native=native)), native=native)
        observer_client = ScriptedModelClient(ModelStep(idle(native=native)), native=native)
        self.manager.register_llm_client("recipient", recipient_client)
        self.manager.register_llm_client("observer", observer_client)
        with patch.object(self.manager._activity, "schedule_notice"):
            team = self.manager.create_agent_team(self.root, member_configs={
                "Author": {"model": "fixture"}, "Recipient": {"model": "recipient"},
                "Observer": {"model": "observer"},
            })
            await self.manager.flush_state()
        author, recipient, observer = team.members
        scope = AgentTeamScope(team_id=team.team_id)

        self.steps(action(native, "initiate_membership_vote", action="add", target="Reviewer",
                          rationale="Inspect the deliberate proposal body", show_votes_during=False), idle(native=native))
        await self.wait(await self.manager.activate_agent(author.agent_id, scope=scope))
        await self.settle()
        (proposal_id,) = team.proposals
        (email,) = [mail for mail in self.manager.list_agent_inbox(recipient.agent_id) if mail.message_type == MEMBERSHIP_VOTE_MAIL]
        self.assertEqual(email.payload, {"team_id": team.team_id, "proposal_id": proposal_id})
        self.assertEqual(len(recipient_client.requests), 1)
        self.assertEqual(len(observer_client.requests), 1)
        frame = json.dumps(recipient_client.requests[0].prompt)
        self.assertIn("You received a system email", frame)
        self.assertIn(email.message_id, frame)
        self.assertIn("open_agent_mail", frame)
        self.assertNotIn("Inspect the deliberate proposal body", frame)
        notice = self.manager._records.index[("agent_notifications", (f"NOTICE-{email.message_id}",))]
        self.assertEqual((notice.values["source_kind"], notice.values["classification"]), ("personal_mail", "ordinary"))
        with self.assertRaises(PermissionError):
            self.manager.open_agent_mail(email.message_id, actor=observer)

        recipient_client.steps.extend(ModelStep(response) for response in (
            action(native, "open_agent_mail", message_id=email.message_id),
            action(native, "mark_agent_inbox_read", message_ids=[email.message_id]),
            idle(native=native),
        ))
        await self.wait(await self.manager.activate_agent(recipient.agent_id))
        await self.settle()
        self.assertIn(proposal_id, json.dumps(recipient_client.requests[2].prompt))
        opened = self.manager.open_agent_mail(email.message_id, actor=recipient)
        self.assertIsNotNone(opened["read_at"])
        self.assertTrue(opened["system_mail"])
        self.assertEqual(set(team.proposals[proposal_id]["votes"]), {author.agent_id})

        recipient_client.steps.extend(ModelStep(response) for response in (
            action(native, "inspect_membership_vote", proposal_id=proposal_id),
            action(native, "cast_vote", proposal_id=proposal_id, vote="Abstain", public=False),
            idle(native=native),
        ))
        await self.wait(await self.manager.activate_agent(recipient.agent_id, scope=scope))
        await self.settle()
        self.assertIn("Inspect the deliberate proposal body", json.dumps(recipient_client.requests[-2].prompt))
        self.assertEqual(team.proposals[proposal_id]["votes"][recipient.agent_id]["vote"], "Abstain")
        self.assertEqual(self.manager.open_agent_mail(email.message_id, actor=recipient)["read_at"], opened["read_at"])
        self.assertEqual([client.unexpected_requests for client in (self.client, recipient_client, observer_client)], [0, 0, 0])

    async def test_native_membership_notice_is_ordinary_mail_and_opening_does_not_vote(self):
        await self.exercise_mail(native=True)

    async def test_text_membership_notice_is_ordinary_mail_and_opening_does_not_vote(self):
        await self.exercise_mail(native=False)
