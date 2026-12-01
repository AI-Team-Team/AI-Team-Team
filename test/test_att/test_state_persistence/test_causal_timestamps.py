"""Backward wall-clock corrections preserve committed causal history."""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from ai_team_team import Agent, ToolBusinessError
from ai_team_team.core.manager.formations.lifecycle import state as formation_state
from test.test_att.test_runtime_contracts._fixtures import LogicalClock
from test.test_att.test_state_integrity._support import make_manager


class AdjustableClock(LogicalClock):
    def move_wall_back(self, seconds):
        self._wall -= seconds


class CausalTimestampTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.manager, self.path, client = make_manager(self)
        self.manager._activity.schedule_notice = lambda _identifier: None
        self.root = self.manager.root_ai
        self.peer = self.manager.register_agent(Agent("Peer", "Researcher", client))

    async def test_edit_after_wall_clock_rollback_keeps_revision_order(self):
        clock = AdjustableClock(wall_time=1000)
        self.manager.register_runtime_clock(clock)
        self.addCleanup(clock.close)
        sent = await self.manager.send_direct_message(self.peer.agent_id, "Original note", actor=self.root)
        clock.move_wall_back(60)
        edited = await self.manager.edit_chat_message(sent.message_id, "Revised note", actor=self.root)
        self.assertEqual(edited.status, "EDITED")
        clock.advance(1)
        result = await self.manager.withdraw_chat_message(sent.message_id, actor=self.root)
        self.assertEqual(result.status, "WITHDRAWN")
        await self.manager.load_state(self.path)
        revisions = sorted((row.values for row in self.manager._records.snapshot()
                            if row.table_name == "chat_revisions"), key=lambda values: values["revision_number"])
        self.assertEqual([row["markdown"] for row in revisions], ["Original note", "Revised note"])
        self.assertGreaterEqual(revisions[1]["committed_at"], revisions[0]["committed_at"])
        withdrawal = next(row.values for row in self.manager._records.snapshot() if row.table_name == "chat_withdrawals")
        self.assertEqual(withdrawal["committed_at"] - revisions[1]["committed_at"], 1)

    async def test_rollback_cannot_extend_an_expired_live_withdrawal_window(self):
        clock = AdjustableClock(wall_time=1000)
        self.addCleanup(clock.close)
        self.manager.register_runtime_clock(clock)
        self.manager.config.conversations.withdrawal_window_seconds = 5
        sent = await self.manager.send_direct_message(self.peer.agent_id, "Original note", actor=self.root)
        clock.advance(6)
        clock.move_wall_back(50)
        await self.manager.load_state(self.path)
        with self.assertRaisesRegex(ToolBusinessError, "has elapsed"):
            await self.manager.withdraw_chat_message(sent.message_id, actor=self.manager.root_ai)

    async def test_restarted_runtime_uses_the_saved_edit_event_time(self):
        clock = AdjustableClock(wall_time=1000)
        self.addCleanup(clock.close)
        self.manager.register_runtime_clock(clock)
        self.manager.config.conversations.withdrawal_window_seconds = 5
        sent = await self.manager.send_direct_message(self.peer.agent_id, "Original note", actor=self.root)
        clock.move_wall_back(60)
        await self.manager.edit_chat_message(sent.message_id, "Edited note", actor=self.root)
        await self.manager.close()

        restored, _, _ = make_manager(self, volatile=True)
        restored._activity.schedule_notice = lambda _identifier: None
        resumed_clock = clock.restarted(offline_seconds=3)
        self.addCleanup(resumed_clock.close)
        restored.register_runtime_clock(resumed_clock)
        await restored.load_state(self.path)
        result = await restored.withdraw_chat_message(sent.message_id, actor=restored.root_ai)
        self.assertEqual(result.status, "WITHDRAWN")
        withdrawal = next(row.values for row in restored._records.snapshot() if row.table_name == "chat_withdrawals")
        revision = restored._records.index[("chat_revisions", (withdrawal["revision_id"],))]
        self.assertEqual(withdrawal["committed_at"] - revision.values["committed_at"], 3)

    async def test_backwards_and_equal_response_times_keep_latest_formation_attitude(self):
        proposal = self.manager.create_agent_team(
            self.root, existing_members=[self.peer],
            member_configs={"Writer": {"model": "fixture"}, "Reviewer": {"model": "fixture"}},
        )
        for seconds, attitude in ((60, "accepted"), (20, "declined"), (20, "explicitly_ignored")):
            with patch.object(formation_state, "time", SimpleNamespace(time=lambda: proposal.created_at + seconds)):
                await self.manager.respond_team_invitation(
                    proposal.request_id, proposal_revision=proposal.proposal_revision, actor=self.peer, attitude=attitude,
                )
        await self.manager.load_state(self.path)
        decisions = self.manager.list_team_formation_decisions(proposal.request_id)
        self.assertEqual([item.attitude.value for item in decisions], ["accepted", "declined", "explicitly_ignored"])
        self.assertTrue(all(left.created_at < right.created_at for left, right in zip(decisions, decisions[1:])))

    async def test_retained_legacy_audit_item_restores_as_an_ordinary_inbox_entry(self):
        team = self.manager.create_agent_team(self.root)
        item = {"type": "audit_unknown_escalation", "fingerprint": "host-retained", "content": "Previous notice"}
        team.receive_message(item)
        await self.manager.save_state()
        await self.manager.load_state(self.path)
        self.assertEqual(self.manager.teams[team.team_id].message_inbox, [item])
