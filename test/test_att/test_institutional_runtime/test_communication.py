"""Explicit mail cases and receipt-published channels replace team discussions."""

import asyncio
from pathlib import Path
from unittest.mock import patch

from ai_team_team import ATTConfig, Agent, ParentApprovalCommunicationConfig, StatePersistenceError
from test.governance_client import PersonalGovernanceClient, settle_governance_activity, submit_case_ballots
from test.test_att.test_agent_activity._support import ActivityTestCase
from test.test_att.test_runtime_contracts._fixtures import AsyncBarrier


class InstitutionalCommunicationTests(ActivityTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.root = Agent("Governor", "Architect", PersonalGovernanceClient(native=True))
        self.manager = self.make_manager(self.root, config=ATTConfig(
            workspace_root=self.workspace.name, tool_calling_mode="native",
            communication=ParentApprovalCommunicationConfig(),
        ))

    async def test_ballots_and_committed_channel_history_follow_the_runtime_clock(self):
        manager = self.manager
        self.clock.advance(1000)
        manager.register_runtime_clock(self.clock)
        parent = manager.create_agent_team(self.root)
        sender, recipient = (manager.create_agent_team(parent, parent=parent) for _ in range(2))

        async def vote(case_id, actor):
            token = manager._active_tool_agent.set(actor)
            try:
                await manager.submit_governance_choice(case_id, {"approved": True}, actor=actor)
            finally:
                manager._active_tool_agent.reset(token)

        with patch.object(manager._activity, "schedule_notice"):
            operation = await manager.broker.request_peer_communication(
                sender, recipient, sender.members[0].agent_id, "Approve a continuing peer channel."
            )
            self.clock.move_wall_back(50)
            await settle_governance_activity(manager)
            case, = manager._governance.cases.values()
            first, second, third = parent.members
            await vote(case.case_id, first)
            self.clock.advance(75)
            await vote(case.case_id, second)
            self.clock.move_wall_back(125)
            await vote(case.case_id, third)
            await settle_governance_activity(manager)

            agreement, = manager.broker.agreements.values()
            self.clock.advance(150)
            sent = await manager.broker.send_peer_message(sender, recipient, sender.members[0].agent_id, "Committed delivery.")
            self.clock.move_wall_back(200)
            revoked = await manager.broker.revoke_agreement(agreement.agreement_id, recipient.team_id, "Finished.")
            self.assertEqual(revoked.status, "REVOKED")

            path = str(Path(self.workspace.name) / "channel-timestamps.sqlite")
            await manager.save_state(path)
            await manager.load_state(path)

        request = manager.broker.communication_requests[operation.request_id]
        case = manager._governance.cases[case.case_id]
        approval, = manager.broker.approvals_for_request(request.request_id)
        agreement = manager.broker.agreements[agreement.agreement_id]
        message = manager.broker.peer_messages[sent.message_id]
        self.assertEqual((request.created_at, approval.created_at, case.created_at), (1000, 1000, 1000))
        self.assertEqual([ballot.created_at for ballot in case.ballots], [1000, 1025, 1025])
        self.assertEqual((case.resolved_at, approval.resolved_at, request.resolved_at, agreement.created_at),
                         (1025, 1025, 1025, 1025))
        self.assertEqual((message.created_at, agreement.revoked_at), (1050, 1050))

    async def test_queue_delivers_personal_ballots_without_a_discussion(self):
        parent = self.manager.create_agent_team(self.root)
        sender = self.manager.create_agent_team(self.root, parent=parent)
        recipient = self.manager.create_agent_team(self.root, parent=self.root)
        result = await self.manager.broker.request_peer_communication(
            sender, recipient, sender.members[0].agent_id, "Choose a voluntary channel."
        )
        self.assertEqual(result.status, "PENDING_APPROVAL")
        await settle_governance_activity(self.manager)
        request = self.manager.broker.communication_requests[result.request_id]
        self.assertEqual(request.status.value, "APPROVED")
        self.assertEqual(len(self.manager.broker.agreements), 1)
        cases = [case for case in self.manager._governance.cases.values() if case.business_id == result.request_id]
        self.assertEqual(sorted(len(case.ballots) for case in cases), [1, 3])
        self.assertTrue(all(approval.case_id for approval in self.manager.broker.approvals_for_request(result.request_id)))
        self.assertFalse(any(item.get("type") == "communication_approval_request" for item in parent.message_inbox))
        self.assertFalse(hasattr(self.manager, "execute_team_discussion"))
        self.assertFalse(hasattr(parent, "discussion_lock"))

    async def test_independent_pair_needs_neither_request_nor_channel(self):
        sender = self.manager.create_agent_team(self.root)
        recipient = self.manager.create_agent_team(self.root)
        result = await self.manager.broker.request_peer_communication(
            sender, recipient, sender.members[0].agent_id, "Independent peers."
        )
        self.assertEqual(result.status, "APPROVED")
        self.assertIsNone(result.request_id)
        self.assertFalse(self.manager.broker.communication_requests)
        self.assertFalse(self.manager.broker.agreements)
        with patch.object(self.manager._activity, "schedule_notice"):
            result = await self.manager.broker.send_peer_message(
                sender, recipient, sender.members[0].agent_id, "A deliberately addressed peer body.", invocation_id="peer-once"
            )
            repeated = await self.manager.broker.send_peer_message(
                sender, recipient, sender.members[0].agent_id, "A deliberately addressed peer body.", invocation_id="peer-once"
            )
        self.assertEqual(result.message_id, repeated.message_id)
        self.assertEqual(len(recipient.message_inbox), 1)
        self.assertEqual(len(self.records("agent_notifications")), 3)
        for member in recipient.members:
            self.assertNotIn("A deliberately addressed peer body.", str(member.messages))
            self.assertNotIn("A deliberately addressed peer body.", str(member.agent_inbox))

    async def test_failed_request_or_delivery_never_publishes_candidates(self):
        sender = self.manager.create_agent_team(self.root, parent=self.root)
        recipient = self.manager.create_agent_team(self.root, parent=self.root)
        with patch.object(self.manager._records, "commit", side_effect=StatePersistenceError("Synthetic failed receipt")):
            with self.assertRaises(StatePersistenceError):
                await self.manager.broker.request_peer_communication(
                    sender, recipient, sender.members[0].agent_id, "Must not appear."
                )
        self.assertFalse(self.manager.broker.communication_requests)
        self.manager.config.communication = {"policy": "permissive"}
        with patch.object(self.manager._records, "commit", side_effect=StatePersistenceError("Synthetic failed receipt")):
            with self.assertRaises(StatePersistenceError):
                await self.manager.broker.send_peer_message(
                    sender, recipient, sender.members[0].agent_id, "Must not appear."
                )
        self.assertFalse(self.manager.broker.peer_messages)
        self.assertFalse(recipient.message_inbox)
        self.assertTrue(all(not member.agent_inbox for member in recipient.members))

    async def test_relevant_detachment_stales_even_before_any_ballot(self):
        self.root.llm_client.respond = False
        self.clock.advance(3_000_000_000)
        self.manager.register_runtime_clock(self.clock)
        sender = self.manager.create_agent_team(self.root, parent=self.root)
        recipient = self.manager.create_agent_team(self.root)
        result = await self.manager.broker.request_peer_communication(
            sender, recipient, sender.members[0].agent_id, "Pending before departure."
        )
        await settle_governance_activity(self.manager)
        self.clock.move_wall_back(50)
        migration = await self.manager.negotiate_and_execute_migration(sender, None, "Choose independence.")
        self.assertEqual(migration.status, "EXECUTED")
        await settle_governance_activity(self.manager)
        prior = self.manager.broker.communication_requests[result.request_id]
        self.assertEqual(prior.status.value, "STALE")
        successor = self.manager.broker.communication_requests[prior.superseded_by_request_id]
        self.assertEqual(successor.status.value, "APPROVED")
        self.assertFalse(successor.approval_principals)
        self.assertFalse(self.manager.broker.agreements)
        cancelled, = self.manager.broker.approvals_for_request(prior.request_id)
        case, = self.manager._governance.cases.values()
        self.assertEqual(case.status, "EXPIRED")
        self.assertEqual((prior.resolved_at, cancelled.resolved_at, successor.created_at, successor.resolved_at,
                          case.resolved_at), (3_000_000_000,) * 5)

    async def test_case_and_channel_restore_keep_exact_ballot_provenance(self):
        sender = self.manager.create_agent_team(self.root, parent=self.root)
        recipient = self.manager.create_agent_team(self.root, parent=self.root)
        result = await self.manager.broker.request_peer_communication(
            sender, recipient, sender.members[0].agent_id, "Retained exact authority."
        )
        await settle_governance_activity(self.manager)
        path = str(Path(self.workspace.name) / "communication.sqlite")
        await self.manager.save_state(path)
        await self.manager.load_state(path)
        self.assertEqual(self.manager.broker.communication_requests[result.request_id].status.value, "APPROVED")
        self.assertEqual(len(self.manager.broker.agreements), 1)
        approval = self.manager.broker.approvals_for_request(result.request_id)[0]
        self.assertEqual(self.manager._governance.cases[approval.case_id].principal.principal_id, self.root.agent_id)

    async def test_agreement_publishes_latest_accepted_electorate_with_its_ballots(self):
        self.manager = self.make_manager(self.root, durable=True, config=self.manager.config)
        manager = self.manager
        first_parent, second_parent = [manager.create_agent_team(self.root) for _ in range(2)]
        sender = manager.create_agent_team(first_parent, parent=first_parent)
        recipient = manager.create_agent_team(second_parent, parent=second_parent)
        with patch.object(manager._activity, "schedule_notice"):
            result = await manager.broker.request_peer_communication(sender, recipient, sender.members[0].agent_id,
                "Both electorates must approve this channel.")
            request_id = result.request_id
            await settle_governance_activity(manager)
            original, other = [next(case for case in manager._governance.cases.values()
                if case.principal.principal_id == parent.team_id) for parent in (first_parent, second_parent)]
            await submit_case_ballots(manager, original)
            await settle_governance_activity(manager)
            first_case = manager._governance.cases[original.case_id]
            self.assertEqual(first_case.status, "APPROVED")
            extra = manager.register_agent(Agent("New voter", "Reviewer", self.root.llm_client))
            await manager._messaging.replace_members(first_parent, [*first_parent.members, extra], actor=self.root)
            await settle_governance_activity(manager)
            renewed = manager._governance.latest("communication", request_id, original.principal)
            self.assertNotEqual(renewed.case_id, original.case_id)

            barrier = AsyncBarrier()
            resolve = manager._governance.resolve

            async def wait_for_other_principal(case_id):
                if case_id == renewed.case_id:
                    await barrier.pause()
                return await resolve(case_id)

            with patch.object(manager._governance, "resolve", wait_for_other_principal):
                try:
                    await submit_case_ballots(manager, renewed)
                    await barrier.wait_entered()
                    await submit_case_ballots(manager, other)
                    resolution = manager._governance.tasks.get(f"resolve:{other.case_id}")
                    if resolution is not None:
                        await resolution

                    state = await manager._persistence.read(manager.db_path)
                    self.assertEqual(len(state["communication_agreements"]), 1)
                    approval, = [row for row in state["communication_approvals"]
                        if row["principal"]["principal_id"] == first_parent.team_id]
                    self.assertEqual(approval["case_id"], renewed.case_id)
                    self.assertEqual({row["voter_agent_id"] for row in state["communication_ballots"]
                        if row["principal"]["principal_id"] == first_parent.team_id}, set(renewed.voter_agent_ids))
                finally:
                    barrier.release()
                await settle_governance_activity(manager)

            await manager.load_state(manager.db_path)
        approvals = {approval.principal: approval.case_id for approval in manager.broker.approvals_for_request(request_id)}
        self.assertEqual(approvals[original.principal], renewed.case_id)
        self.assertEqual(manager._governance.cases[original.case_id], first_case)
