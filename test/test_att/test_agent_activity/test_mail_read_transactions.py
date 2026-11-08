"""Only the accepted read operation can publish a personal mail receipt."""

import asyncio
import sqlite3
import threading
from contextlib import closing
from unittest.mock import patch

from test.async_waits import wait_for_runtime
from test.test_att.test_conversations._support import ChatTestCase
from test.test_att.test_runtime_contracts._fixtures import LogicalClock


class MailReadTransactionTests(ChatTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.clock = LogicalClock(wall_time=1000)
        self.addCleanup(self.clock.close)
        self.manager.register_runtime_clock(self.clock)
        self.mail = await self.manager.deliver_agent_mail(
            self.other.agent_id, message_type="note", payload={"text": "An ordinary email."},
        )

    def runtime_read_time(self):
        return self.manager.open_agent_mail(self.mail.message_id, actor=self.other)["read_at"]

    def stored_read_time(self):
        with closing(sqlite3.connect(self.path)) as database:
            return database.execute(
                "SELECT read_at FROM agent_inbox WHERE message_id=?", (self.mail.message_id,),
            ).fetchone()[0]

    async def test_revoked_read_is_excluded_from_an_overlapping_formation_snapshot(self):
        entered = asyncio.Event()
        authority = None
        original = self.manager._commit_dirty_state

        async def observe(*args, **kwargs):
            entered.set()
            return await original(*args, **kwargs)

        async def mark_read():
            nonlocal authority
            with self.manager._resources.execution() as authority:
                return await self.manager.mark_agent_inbox_read(self.other.agent_id, [self.mail.message_id])

        self.clock.advance(1)
        with patch.object(self.manager, "_commit_dirty_state", observe):
            async with self.manager._activity.lock:
                reading = asyncio.create_task(mark_read())
                try:
                    await wait_for_runtime(self.manager, entered.wait(), label="Read waiting for acceptance")
                    self.assertIsNone(self.runtime_read_time())
                    request = self.manager.create_agent_team(self.root, existing_members=[self.other], member_configs={
                        "Researcher": {"model": "fixture"}, "Developer": {"model": "fixture"},
                    })
                finally:
                    if authority is not None:
                        self.manager._resources.revoke(authority)
            with self.assertRaisesRegex(PermissionError, "authority is no longer active"):
                await reading

        await self.manager.flush_state()
        self.assertIsNone(self.runtime_read_time())
        self.assertIsNone(self.stored_read_time())
        self.assertTrue(any(mail.payload.get("request_id") == request.request_id
                            for mail in self.manager.list_agent_inbox(self.other.agent_id)))
        self.clock.advance(1)
        self.assertEqual(await self.manager.mark_agent_inbox_read(self.other.agent_id, [self.mail.message_id]), 1)
        self.assertEqual(self.runtime_read_time(), 1002.0)
        self.assertEqual(self.stored_read_time(), 1002.0)

    async def test_cancellation_before_and_after_the_writer_accepts_a_read(self):
        entered = asyncio.Event()
        original = self.manager._commit_dirty_state

        async def observe(*args, **kwargs):
            entered.set()
            return await original(*args, **kwargs)

        with patch.object(self.manager, "_commit_dirty_state", observe):
            async with self.manager._activity.lock:
                reading = asyncio.create_task(self.manager.mark_agent_inbox_read(self.other.agent_id))
                try:
                    await wait_for_runtime(self.manager, entered.wait(), label="Read queued before cancellation")
                finally:
                    reading.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await reading
        self.assertIsNone(self.runtime_read_time())
        self.assertIsNone(self.stored_read_time())

        committed, release = threading.Event(), threading.Event()
        store = self.manager._persistence._store(self.path)
        write = store.write

        def hold_acknowledgement(snapshot, **kwargs):
            receipts = write(snapshot, **kwargs)
            committed.set()
            if not release.wait(30):
                raise TimeoutError("The test did not release the read receipt.")
            return receipts

        self.clock.advance(1)
        with patch.object(store, "write", hold_acknowledgement):
            reading = asyncio.create_task(self.manager.mark_agent_inbox_read(self.other.agent_id))
            try:
                self.assertTrue(await asyncio.to_thread(committed.wait, 20))
                self.assertEqual(self.stored_read_time(), 1001.0)
                self.assertIsNone(self.runtime_read_time())
            finally:
                reading.cancel()
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await reading
        self.assertEqual(self.runtime_read_time(), 1001.0)
        await self.manager.load_state(self.path)
        self.other = self.manager._agents_by_id[self.other.agent_id]
        self.assertEqual(self.runtime_read_time(), 1001.0)
