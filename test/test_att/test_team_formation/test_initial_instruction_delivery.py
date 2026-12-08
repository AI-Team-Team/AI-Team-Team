"""Committed formation mail uses personal notification admission per recipient."""

import asyncio
from unittest.mock import patch

from ai_team_team import Agent
from ai_team_team.core.manager.activity.values import capture
from test.health_client import HealthModelClient
from test.test_att.test_agent_activity._support import ActivityTestCase, call, idle
from test.test_att.test_runtime_contracts._fixtures import ModelStep, ScriptedModelClient


class InitialInstructionDeliveryTests(ActivityTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.root = Agent("Root", "Architect", HealthModelClient())
        self.manager = self.make_manager(self.root, durable=True)
        self.manager.register_runtime_clock(self.clock)

    async def accept_invitation(self, client):
        manager = self.manager
        manager.register_llm_client("founder", client)
        founder = manager.register_agent(Agent("Founder", "Researcher", client))
        with patch.object(manager._activity, "schedule_notice"):
            request = await manager.create_agent_team_async(self.root, existing_members=[founder],
                member_configs={name: {"model": "fixture"} for name in ("NewA", "NewB")}, task="Read the team brief.")
            await manager.respond_team_invitation(request.request_id, actor=founder, proposal_revision=1, attitude="accepted")
        return founder, request

    async def create_and_settle(self, request):
        result = await self.manager.create_team_from_formation(request.request_id, actor=self.root, proposal_revision=1)
        self.assertEqual(result.status, "CREATED")
        await self.settle()
        return self.manager.teams[result.team_id]

    def assert_team_admissions(self, team, expected_owners):
        owners = {row.values["agent_id"] for row in self.records("activity_admissions")
                  if row.values["scope_team_id"] == team.team_id}
        self.assertEqual(owners, set(expected_owners))

    async def test_initial_instruction_respects_sleep_at_creation_and_after_restore(self):
        sleep = call("set_activity_intent", {"intent": {"kind": "sleep", "countdown": {"minutes": 5}}})
        client = ScriptedModelClient(ModelStep(sleep), ModelStep(idle()))
        founder, request = await self.accept_invitation(client)
        owner = founder.agent_id
        admission = await self.manager.activate_agent(owner)
        await self.wait(admission, "sleep")

        team = await self.create_and_settle(request)
        self.assert_team_admissions(team, (member.agent_id for member in team.members if member is not founder))
        self.assertEqual(self.records("sleep_plans")[0].values["status"], "active")
        self.assertEqual(len(client.requests), 1)
        self.assertTrue(any(mail.message_type == "team_initial_instruction"
                            for mail in self.manager.list_agent_inbox(owner)))

        await self.manager.load_state(self.manager.db_path)
        await self.settle()
        self.assertEqual(len(client.requests), 1)
        self.assertEqual(self.manager.inspect_agent_activity(owner).intent, "sleep")
        timer = self.manager._activity.timers[owner]
        self.clock.advance(300)
        await asyncio.wait_for(timer, 10)
        await self.settle()
        self.assertEqual(self.records("sleep_plans")[0].values["status"], "expired")
        self.assertEqual(len(client.requests), 2)

    async def test_unavailable_founding_member_does_not_block_the_rest(self):
        founder, request = await self.accept_invitation(HealthModelClient())
        await self.manager._records.commit((capture(self.manager, "model_availability", agent_id=founder.agent_id,
            model_alias="founder", sequence_id="host-resource-repair", status="remediation_required",
            reason="configuration", request_budget=120, sequence_budget=600, last_confirmed={}),))

        team = await self.create_and_settle(request)
        self.assert_team_admissions(team, (member.agent_id for member in team.members if member is not founder))
        notices = self.manager._activity.pending_notices(founder.agent_id)
        self.assertTrue(any(self.manager._activity.notice_source(notice) == ("agent_team", team.team_id)
                            for notice in notices))

    async def test_synchronous_creation_reconciles_initial_mail_in_team_scope(self):
        team = self.manager.create_agent_team(self.root, task="Read the team brief.")
        await asyncio.gather(*tuple(self.manager._formations.tasks))
        await self.settle()
        self.assert_team_admissions(team, (member.agent_id for member in team.members))
