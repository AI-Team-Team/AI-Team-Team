"""Relationship changes alter invocation authority without replacing a person."""

import asyncio
import json
from unittest.mock import Mock, patch

from ai_team_team import Agent, LLMResponse, ToolCall
from ai_team_team.core.activity.contracts import AgentTeamScope, SuppressionPreference
from test.test_att.test_agent_activity._support import ActivityTestCase, call, idle
from test.test_att.test_runtime_contracts._fixtures import AsyncBarrier, ModelStep, ScriptedModelClient


class ScopeBoundaryTests(ActivityTestCase):
    def team_with_root(self, prefix):
        return self.manager.bootstrap_agent_team(self.root, existing_members=[self.root],
            member_configs={f"{prefix}Peer{index}": {"model": "fixture"} for index in range(1, 4)})

    def pause_pending_scope_boundary(self):
        barrier = AsyncBarrier()
        activity = self.manager._activity
        original = activity.end_invocation

        async def hold(session, **kwargs):
            if session.pending_scope is not None:
                await barrier.pause()
            return await original(session, **kwargs)

        return barrier, patch.object(activity, "end_invocation", hold)

    async def test_a_silent_member_does_not_hold_another_member_at_a_team_barrier(self):
        self.manager._activity.schedule_notice = Mock()
        gate = AsyncBarrier()
        self.client.steps.append(ModelStep(idle(), gate))
        other_client = ScriptedModelClient(ModelStep(idle()))
        other = self.manager.register_agent(Agent("IndependentMember", "Researcher", other_client))
        self.manager.register_llm_client("independent-member", other_client)
        team = self.manager.bootstrap_agent_team(self.root, existing_members=[self.root, other],
            member_configs={"Third": {"model": "fixture"}})
        first = await self.manager.activate_agent(self.root.agent_id, scope=AgentTeamScope(team_id=team.team_id))
        await gate.wait_entered()
        try:
            second = await self.manager.activate_agent(other.agent_id, scope=AgentTeamScope(team_id=team.team_id))
            await self.wait(second)
            self.assertEqual(len(other_client.requests), 1)
            self.assertTrue(self.manager._activity.sessions[self.root.agent_id].active)
            self.assertEqual(self.manager.inspect_agent_activity(other.agent_id).intent, "idle")
            self.assertFalse(self.records("chat_messages"))
        finally:
            gate.release()
        await self.wait(first)

    async def test_dissolution_during_a_provider_wait_closes_the_old_scope_before_tools_execute(self):
        self.manager._activity.schedule_notice = Mock()
        team = self.manager.bootstrap_agent_team(self.root, existing_members=[self.root],
            member_configs={"Peer1": {"model": "fixture"}, "Peer2": {"model": "fixture"}})
        barrier = AsyncBarrier()
        self.client.steps.extend((ModelStep(call("send_team_message", {"markdown": "must not publish"}), barrier), ModelStep(idle())))
        admission = await self.manager.activate_agent(self.root.agent_id, scope=AgentTeamScope(team_id=team.team_id))
        await barrier.wait_entered()
        try:
            await self.manager.close_team_conversation(team.team_id)
        finally:
            barrier.release()
        await self.wait(admission)
        self.assertFalse(self.records("chat_messages"))
        self.assertEqual(self.manager.inspect_agent_activity(self.root.agent_id).scope.kind, "personal")
        self.assertEqual(self.root.lifecycle_state, "active")
        self.assertEqual(len(self.client.requests), 2)
        observations = [message for message in self.client.requests[1].prompt if message.get("role") == "tool"]
        self.assertEqual(len(observations), 1)
        self.assertEqual(observations[0]["tool_status"], "denied")
        self.assertEqual(observations[0]["tool_error_kind"], "scope_ended")

    async def test_the_same_valid_publication_succeeds_while_its_scope_remains_active(self):
        self.manager._activity.schedule_notice = Mock()
        team = self.manager.bootstrap_agent_team(self.root, existing_members=[self.root],
            member_configs={"Peer1": {"model": "fixture"}, "Peer2": {"model": "fixture"}})
        self.steps(call("send_team_message", {"markdown": "must publish"}), idle())
        admission = await self.manager.activate_agent(self.root.agent_id,
            scope=AgentTeamScope(team_id=team.team_id))
        await self.wait(admission)
        messages = self.records("chat_messages")
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0].values["author_agent_id"], self.root.agent_id)
        stream = next(row for row in self.records("chat_streams") if row.values["team_id"] == team.team_id)
        self.assertEqual(messages[0].values["stream_id"], stream.values["stream_id"])
        self.assertEqual(self.client.unexpected_requests, 0)

    async def test_leaving_the_requested_team_keeps_the_current_scope_and_the_answer_observer(self):
        manager = self.manager
        manager._activity.schedule_notice = Mock()
        manager._activity.schedule_activation = Mock()
        first, second = self.team_with_root("First"), self.team_with_root("Second")
        pending, hold = self.pause_pending_scope_boundary()
        resumed = AsyncBarrier()
        target = {"kind": "agent_team", "team_id": second.team_id}
        self.client.steps.extend((
            ModelStep(call("set_operation_scope", {"scope": target})),
            ModelStep(LLMResponse(text="Answer in the original scope"), resumed),
            ModelStep(idle()),
        ))

        with hold:
            observer = asyncio.create_task(manager.execute_agent_interaction(self.root, "Reply when ready", team=first))
            try:
                await pending.wait_entered()
                remaining = [member for member in second.members if member is not self.root]
                await manager._messaging.replace_members(second, remaining, actor=self.root)
                pending.release()
                await resumed.wait_entered()
                self.assertFalse(observer.done())
                self.assertEqual(manager.inspect_agent_activity(self.root.agent_id).scope.team_id, first.team_id)
                resumed.release()
                result = await asyncio.wait_for(observer, 10)
            finally:
                pending.release()
                resumed.release()
                if not observer.done():
                    observer.cancel()
                await asyncio.gather(observer, return_exceptions=True)

        await self.settle()
        first_invocation, later_invocation = self.records("activity_invocations")
        self.assertEqual(first_invocation.values["scope_team_id"], first.team_id)
        self.assertEqual(result.invocation_id, later_invocation.values["invocation_id"])
        self.assertEqual(result.team_id, first.team_id)
        self.assertEqual(result.answer, "Answer in the original scope")
        self.assertEqual(self.root.last_context["activity_scope"], {"kind": "agent_team", "team_id": first.team_id})

    async def test_sleep_commits_in_personal_scope_when_both_teams_dissolve_at_the_boundary(self):
        manager = self.manager
        manager.register_runtime_clock(self.clock)
        manager._activity.schedule_notice = Mock()
        manager._activity.schedule_activation = Mock()
        first, second = self.team_with_root("First"), self.team_with_root("Second")
        pending, hold = self.pause_pending_scope_boundary()
        self.steps(LLMResponse(tool_calls=[
            ToolCall("scope", "set_operation_scope", {"scope": {"kind": "agent_team", "team_id": second.team_id}}),
            ToolCall("sleep", "set_activity_intent", {"intent": {"kind": "sleep", "countdown": {"minutes": 5}}}),
        ]))
        with hold:
            observer = asyncio.create_task(manager.execute_agent_interaction(self.root, "You may sleep", team=first))
            try:
                await pending.wait_entered()
                await manager.close_team_conversation(second.team_id)
                await manager.close_team_conversation(first.team_id)
                pending.release()
                result = await asyncio.wait_for(observer, 10)
            finally:
                pending.release()
                if not observer.done():
                    observer.cancel()
                await asyncio.gather(observer, return_exceptions=True)

        await self.settle()
        view = manager.inspect_agent_activity(self.root.agent_id)
        self.assertEqual((view.intent, view.scope.kind), ("sleep", "personal"))
        self.assertEqual(self.root.last_context["activity_scope"], {"kind": "personal"})
        self.assertEqual(result.team_id, first.team_id)
        invocation, = self.records("activity_invocations")
        self.assertEqual(invocation.values["invocation_id"], result.invocation_id)
        self.assertEqual(invocation.values["scope_team_id"], first.team_id)
        self.assertEqual(invocation.values["interrupted"], 0)
        self.assertEqual(self.records("sleep_plans")[0].values["remaining_seconds"], 300)
        self.assertIn(self.root.agent_id, manager._activity.timers)

    async def test_cancelling_after_a_scope_checkpoint_keeps_the_committed_scope(self):
        self.manager = self.make_manager(self.root, durable=True)
        manager = self.manager
        team = self.team_with_root("Target")
        scope = {"kind": "agent_team", "team_id": team.team_id}
        self.steps(call("set_operation_scope", {"scope": scope}))
        accepted = AsyncBarrier()
        original = manager._records.commit

        async def hold_receipt(records, **kwargs):
            receipt = await original(records, **kwargs)
            if any(row.table_name == "activity_invocations" and row.values["boundary_at"] is not None for row in records):
                await accepted.pause()
            return receipt

        with patch.object(manager._records, "commit", hold_receipt):
            await manager.activate_agent(self.root.agent_id)
            try:
                await accepted.wait_entered()
                worker = manager._activity.sessions[self.root.agent_id].worker
                worker.cancel()
                accepted.release()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(worker, 10)
            finally:
                accepted.release()

        self.assertEqual(manager.inspect_agent_activity(self.root.agent_id).scope.model_dump(), scope)
        self.assertEqual(self.root.last_context["activity_scope"], scope)
        self.assertEqual(self.records("activity_invocations")[0].values["scope_kind"], "personal")
        saved = await manager._persistence.read(manager.db_path)
        owner = next(row for row in saved["agents"] if row["agent_id"] == self.root.agent_id)
        self.assertEqual(json.loads(owner["last_context"])["activity_scope"], scope)

    async def test_two_deaths_in_shared_teams_complete_without_a_lock_cycle(self):
        self.manager._activity.schedule_notice = Mock()
        team = self.manager.create_agent_team(self.root, parent=self.root)
        first, second = team.members[:2]
        shared = self.manager.bootstrap_agent_team(self.root, existing_members=[first, second],
            member_configs={"Third": {"model": "fixture"}})
        await asyncio.wait_for(asyncio.gather(
            self.manager.mark_agent_dead(first.agent_id, confirm=True),
            self.manager.mark_agent_dead(second.agent_id, confirm=True)), 10)
        self.assertEqual(first.lifecycle_state, "dead")
        self.assertEqual(second.lifecycle_state, "dead")
        self.assertEqual(len(team.members), 1)
        self.assertEqual(len(shared.members), 1)
        self.assertIs(self.manager._agents_by_id[first.agent_id], first)

    async def test_notification_filter_for_an_external_at_confers_no_membership_or_file_rights(self):
        self.manager._activity.schedule_notice = Mock()
        team = self.manager.create_agent_team(self.root, parent=self.root)
        result = await self.manager.set_notification_suppression(
            SuppressionPreference(scope="agent_team", source_id=team.team_id), actor=self.root)
        self.assertEqual(result["source_id"], team.team_id)
        self.assertNotIn(self.root, team.members)
        self.assertEqual(self.manager.inspect_agent_activity(self.root.agent_id).intent, "idle")
