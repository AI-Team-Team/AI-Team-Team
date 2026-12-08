"""Open auto-save scopes settle exactly once at a runtime boundary."""

import asyncio
import contextvars
import sqlite3
import unittest
from contextlib import closing
from unittest.mock import patch

from ai_team_team import StateRestoreError
from ai_team_team.database.persistence.lease import WriterLease
from test.test_att.test_state_integrity._support import make_manager


class AutosaveLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.manager, self.path, _ = make_manager(self)
        self.library = self.manager.libraries[self.manager.root_ai.private_doc_library_id]
        await self.manager.save_state()

    def saved_files(self):
        with closing(sqlite3.connect(self.path)) as database:
            return dict(database.execute(
                "SELECT path, content FROM doc_lib_files WHERE lib_id=?", (self.library.lib_id,),
            ))

    async def test_dirty_open_batch_rejects_restore_and_can_submit_on_exit(self):
        original = self.manager.root_ai
        async with self.manager.suppress_auto_save():
            self.library.write_file("Draft.md", "buffered")
            with self.assertRaisesRegex(StateRestoreError, "open auto-save batch"):
                await self.manager.load_state(self.path)
            self.assertIs(self.manager.root_ai, original)
            self.assertEqual(self.library.read_text("Draft.md"), "buffered")
            self.assertEqual(self.saved_files(), {})

        await self.manager.flush_state()
        await self.manager.load_state(self.path)
        self.assertEqual(self.manager.libraries[self.library.lib_id].read_text("Draft.md"), "buffered")

    async def test_late_batch_captures_newer_file_values_and_deletions(self):
        def newer_changes():
            self.library.write_file("Draft.md", "latest")
            self.library.delete_file("Temporary.md")

        async with self.manager.suppress_auto_save():
            self.library.write_file("Draft.md", "earlier")
            self.library.write_file("Temporary.md", "earlier")
            await asyncio.create_task(asyncio.to_thread(newer_changes), context=contextvars.Context())
            await self.manager.flush_state()
            self.assertEqual(self.saved_files(), {"Draft.md": "latest"})
        await self.manager.flush_state()
        self.assertEqual(self.saved_files(), {"Draft.md": "latest"})

    async def test_close_drains_nested_and_independent_scopes_once(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def independent_batch():
            async with self.manager.suppress_auto_save():
                self.library.write_file("Other.md", "other scope")
                entered.set()
                await release.wait()

        other = asyncio.create_task(independent_batch())
        submit = self.manager._persistence.submit
        with patch.object(self.manager._persistence, "submit", wraps=submit) as submitted:
            try:
                await asyncio.wait_for(entered.wait(), 5)
                async with self.manager.suppress_auto_save():
                    async with self.manager.suppress_auto_save():
                        self.library.write_file("Local.md", "nested scope")
                        await asyncio.wait_for(self.manager.close(), 10)
                self.assertEqual(self.saved_files(), {"Local.md": "nested scope", "Other.md": "other scope"})
            finally:
                release.set()
                await other
        file_writes = [call for call in submitted.call_args_list if call.args[1].get("file_changes")]
        self.assertEqual(len(file_writes), 1)

    async def test_close_reports_a_rejected_batch_and_releases_its_writer(self):
        async with self.manager.suppress_auto_save():
            self.library.write_file("Draft.md", "accepted locally")
            with patch.object(self.manager._persistence, "_write", side_effect=OSError("Injected writer fault")):
                with self.assertRaisesRegex(OSError, "Injected writer fault"):
                    await self.manager.close()
        with WriterLease(self.path):
            self.assertEqual(self.saved_files(), {})

    async def test_shutdown_cleanup_error_still_settles_buffered_changes(self):
        async with self.manager.suppress_auto_save():
            self.library.write_file("Draft.md", "accepted locally")
            with patch.object(self.manager._memory, "close", side_effect=OSError("Injected cleanup fault")):
                with self.assertRaisesRegex(OSError, "Injected cleanup fault"):
                    await self.manager.close()
        with WriterLease(self.path):
            self.assertEqual(self.saved_files(), {"Draft.md": "accepted locally"})
