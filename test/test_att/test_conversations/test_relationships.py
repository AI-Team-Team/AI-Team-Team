"""History is retained independently from current pair-owned delivery authority."""

import asyncio
from pathlib import Path
from unittest.mock import patch

from ai_team_team import Agent, ToolBusinessError
from test.test_att.test_runtime_contracts._fixtures import AsyncBarrier, LogicalClock
from ._support import ChatTestCase


class RelationshipTests(ChatTestCase):
    async def test_rolled_back_wall_clock_preserves_friendship_response_order(self):
        clock = LogicalClock(wall_time=1000)
        self.addCleanup(clock.close)
        self.manager.register_runtime_clock(clock)
        expected = {}
        for decision in ("accept", "reject", "ignore", "cancel"):
            peer = self.manager.register_agent(Agent(f"Peer-{decision}", "Researcher", self.client))
            clock.advance(30)
            request = await self.manager.request_friendship(peer.agent_id, actor=self.root)
            expected[request.request_id] = clock.wall_time()
            clock.move_wall_back(10)
            await self.manager.respond_friendship(request.request_id, decision,
                actor=self.root if decision == "cancel" else peer)

        await self.manager.load_state(self.path)
        restored = self.manager.list_friendship_requests(actor=self.manager.root_ai)
        self.assertEqual({request.request_id for request in restored}, set(expected))
        for request in restored:
            with self.subTest(status=request.status):
                self.assertEqual((request.created_at, request.responded_at), (expected[request.request_id],) * 2)

    async def test_friendship_mail_and_request_publish_at_the_same_receipt(self):
        barrier = AsyncBarrier()
        commit = self.manager._records.commit

        async def hold(rows, **kwargs):
            if any(row.table_name == "friendship_requests" for row in rows):
                await barrier.pause()
            return await commit(rows, **kwargs)

        export = str(Path(self.path).with_name("other-checkpoint.sqlite"))
        with patch.object(self.manager._records, "commit", hold):
            sending = asyncio.create_task(self.manager.request_friendship(self.other.agent_id, actor=self.root))
            try:
                await barrier.wait_entered()
                self.assertFalse(self.manager.list_agent_inbox(self.other.agent_id))
                self.assertFalse(self.manager.list_friendship_requests(actor=self.other))
                await self.manager.save_state(export)
                state = await self.manager._persistence.read(export)
                self.assertFalse(state["agent_inboxes"].get(self.other.agent_id))
                self.assertNotIn("friendship_requests", {row.table_name for row in state["records"]})
            finally:
                barrier.release()
                result = await sending
        (mail,) = self.manager.list_agent_inbox(self.other.agent_id)
        self.assertEqual(mail.payload["request_id"], result.request_id)
        await self.manager.mark_agent_inbox_read(self.other.agent_id, [mail.message_id])
        self.assertEqual(self.manager.list_friendship_requests(actor=self.other)[0].status, "pending")

    async def friendship(self):
        request = await self.manager.request_friendship(self.other.agent_id, actor=self.root)
        await self.manager.respond_friendship(request.request_id, "accept", actor=self.other)
        return request

    async def test_historical_acceptance_survives_removal_and_restore_without_restoring_authority(self):
        request = await self.friendship()
        await self.manager.send_direct_message(self.other.agent_id, "Retained history", actor=self.root)
        await self.manager.control_direct_relationship(self.other.agent_id, "remove_friendship", actor=self.root)
        stale = await self.manager.respond_friendship(request.request_id, "accept", actor=self.other)
        self.assertEqual(stale.status, "STALE_REQUEST")
        self.assertFalse(self.manager.inspect_direct_relationship(self.other.agent_id, actor=self.root).friendship)
        self.assertEqual(self.manager.list_friendship_requests(actor=self.root)[0].status, "accepted")
        await self.manager.save_state()
        await self.manager.load_state(self.path)
        root, other = self.manager.root_ai, self.manager._agents_by_id[self.other.agent_id]
        self.assertEqual(self.manager.list_friendship_requests(actor=root)[0].status, "accepted")
        self.assertEqual(self.manager.inspect_direct_relationship(other.agent_id, actor=root).generation, 2)
        new_request = await self.manager.request_friendship(other.agent_id, actor=root)
        self.assertNotEqual(new_request.request_id, request.request_id)
        await self.manager.respond_friendship(new_request.request_id, "accept", actor=other)
        self.assertTrue(self.manager.inspect_direct_relationship(other.agent_id, actor=root).friendship)

    async def test_blocks_are_independently_owned_and_only_final_clear_starts_a_new_period(self):
        request = await self.friendship()
        await self.manager.control_direct_relationship(self.other.agent_id, "block_agent", actor=self.root)
        await self.manager.control_direct_relationship(self.root.agent_id, "block_agent", actor=self.other)
        for sender, recipient in ((self.root, self.other), (self.other, self.root)):
            with self.assertRaises(ToolBusinessError):
                await self.manager.send_direct_message(recipient.agent_id, "Denied", actor=sender)
        await self.manager.control_direct_relationship(self.other.agent_id, "unblock_agent", actor=self.root)
        self.assertEqual(self.manager.inspect_direct_relationship(self.other.agent_id, actor=self.root).generation, 1)
        await self.manager.control_direct_relationship(self.root.agent_id, "unblock_agent", actor=self.other)
        relation = self.manager.inspect_direct_relationship(self.other.agent_id, actor=self.root)
        self.assertEqual(relation.generation, 2)
        self.assertFalse(relation.friendship)
        await self.manager.control_direct_relationship(self.root.agent_id, "unblock_agent", actor=self.other)
        self.assertEqual(self.manager.inspect_direct_relationship(self.other.agent_id, actor=self.root).generation, 2)
        self.assertEqual((await self.manager.respond_friendship(request.request_id, "accept", actor=self.other)).status, "STALE_REQUEST")

    async def test_crossed_requests_are_not_consent_and_cancellation_does_not_reset_allowance(self):
        await self.manager.send_direct_message(self.other.agent_id, "One", actor=self.root)
        first = await self.manager.request_friendship(self.other.agent_id, actor=self.root)
        same = await self.manager.request_friendship(self.other.agent_id, actor=self.root)
        self.assertEqual(first.request_id, same.request_id)
        await self.manager.request_friendship(self.root.agent_id, actor=self.other)
        self.assertFalse(self.manager.inspect_direct_relationship(self.other.agent_id, actor=self.root).friendship)
        await self.manager.respond_friendship(first.request_id, "cancel", actor=self.root)
        await self.manager.control_direct_relationship(self.other.agent_id, "remove_friendship", actor=self.root)
        relation = self.manager.inspect_direct_relationship(self.other.agent_id, actor=self.root)
        self.assertEqual((relation.generation, relation.remaining_messages), (1, 2))

    async def test_refusal_is_recipient_owned_and_requires_explicit_lifting(self):
        request = await self.manager.request_friendship(self.other.agent_id, actor=self.root)
        await self.manager.respond_friendship(request.request_id, "reject", actor=self.other)
        with self.assertRaises(ToolBusinessError):
            await self.manager.send_direct_message(self.other.agent_id, "Denied", actor=self.root)
        await self.manager.control_direct_relationship(self.other.agent_id, "lift_direct_refusal", actor=self.root)
        with self.assertRaises(ToolBusinessError):
            await self.manager.send_direct_message(self.other.agent_id, "Still denied", actor=self.root)
        await self.manager.control_direct_relationship(self.root.agent_id, "lift_direct_refusal", actor=self.other)
        await self.manager.send_direct_message(self.other.agent_id, "Allowed", actor=self.root)

    async def test_failed_write_does_not_consume_allowance_or_publish_an_arrival(self):
        await self.manager.save_state()
        before = self.manager._records.snapshot()
        with patch.object(self.manager._persistence, "submit", side_effect=RuntimeError("Injected writer failure")):
            with self.assertRaises(RuntimeError):
                await self.manager.send_direct_message(self.other.agent_id, "Not committed", actor=self.root)
        self.assertEqual(self.manager._records.snapshot(), before)
        self.assertEqual(self.manager.inspect_direct_relationship(self.other.agent_id, actor=self.root).remaining_messages, 3)
        self.assertFalse(self.records("chat_messages"))

    async def test_acceptance_racing_block_cannot_restore_friendship_through_block(self):
        request = await self.manager.request_friendship(self.other.agent_id, actor=self.root)
        await asyncio.gather(self.manager.respond_friendship(request.request_id, "accept", actor=self.other),
            self.manager.control_direct_relationship(self.other.agent_id, "block_agent", actor=self.root), return_exceptions=True)
        relation = self.manager.inspect_direct_relationship(self.other.agent_id, actor=self.root)
        self.assertTrue(relation.blocked_by_self)
        self.assertFalse(relation.friendship)
