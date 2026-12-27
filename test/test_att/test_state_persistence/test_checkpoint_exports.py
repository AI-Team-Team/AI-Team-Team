"""Checkpoint copies have independent writer admission and settlement."""

import asyncio
import sqlite3
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from ai_team_team import Agent, ATTConfig, ATTManager, DatabaseOwnershipError
from ai_team_team.database.persistence.lease import WriterLease
from ai_team_team.database.persistence.store import DatabaseStore
from test.test_att.test_state_integrity._support import make_manager


class CheckpointExportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.manager, self.path, _ = make_manager(self)
        self.destination = str(Path(self.path).with_name("export.sqlite").resolve())
        self.library = self.manager.libraries[self.manager.root_ai.private_doc_library_id]
        self.library.write_file("Draft.md", "original")
        await self.manager.save_state()

    def saved_draft(self, path):
        with closing(sqlite3.connect(path)) as database:
            return database.execute(
                "SELECT content FROM doc_lib_files WHERE lib_id=? AND path='Draft.md'", (self.library.lib_id,),
            ).fetchone()[0]

    async def test_slow_export_coalesces_its_target_without_delaying_primary_writes(self):
        entered, release = threading.Event(), threading.Event()
        submitted = asyncio.Queue()
        write = DatabaseStore.write
        submit_export = self.manager._persistence.submit_export

        def slow_export(store, snapshot, **kwargs):
            if store.db_path == self.destination:
                entered.set()
                if not release.wait(15):
                    raise TimeoutError("The export was not released.")
            return write(store, snapshot, **kwargs)

        def observe_export(*args, **kwargs):
            future = submit_export(*args, **kwargs)
            submitted.put_nowait(future)
            return future

        exports = []
        with (
            patch.object(DatabaseStore, "write", slow_export),
            patch.object(self.manager._persistence, "submit_export", observe_export),
        ):
            try:
                exports.append(asyncio.create_task(self.manager.save_state(self.destination)))
                active = await asyncio.wait_for(submitted.get(), 5)
                self.assertTrue(await asyncio.to_thread(entered.wait, 5))
                with self.assertRaises(DatabaseOwnershipError):
                    WriterLease(self.destination)

                pending = []
                for content in ("second", "latest"):
                    self.library.write_file("Draft.md", content)
                    await asyncio.wait_for(self.manager.flush_state(), 5)
                    exports.append(asyncio.create_task(self.manager.save_state(self.destination)))
                    pending.append(await asyncio.wait_for(submitted.get(), 5))
                self.assertIs(pending[0], pending[1])
                self.assertIsNot(active, pending[0])
                self.assertEqual(self.saved_draft(self.path), "latest")
                self.assertFalse(active.done())
            finally:
                release.set()
                await asyncio.gather(*exports)
        with WriterLease(self.destination):
            self.assertEqual(self.saved_draft(self.destination), "latest")
        self.assertEqual(self.manager.db_path, self.path)

    async def test_export_fault_is_reported_only_by_its_save(self):
        write = DatabaseStore.write

        def fail_export(store, snapshot, **kwargs):
            if store.db_path == self.destination:
                raise OSError("Injected export fault")
            return write(store, snapshot, **kwargs)

        with patch.object(DatabaseStore, "write", fail_export):
            with self.assertRaisesRegex(OSError, "Injected export fault"):
                await self.manager.save_state(self.destination)
            self.library.write_file("Draft.md", "primary is healthy")
            await self.manager.flush_state()
            self.assertEqual(self.saved_draft(self.path), "primary is healthy")
        with WriterLease(self.destination):
            pass
        await self.manager.save_state(self.destination)
        await self.manager.close()

    async def test_export_of_former_primary_releases_only_that_database(self):
        await self.manager.save_state(self.destination)
        await self.manager.load_state(self.destination)
        current = self.manager.libraries[self.library.lib_id]
        current.write_file("Draft.md", "restored runtime")
        await self.manager.save_state(self.path)
        await self.manager.flush_state()
        with WriterLease(self.path):
            self.assertEqual(self.saved_draft(self.path), "restored runtime")
        with self.assertRaises(DatabaseOwnershipError):
            WriterLease(self.destination)
        self.assertEqual(self.manager.db_path, self.destination)

    async def test_switch_releases_former_writer_and_keeps_two_workspaces_independent(self):
        await self.manager.save_state(self.destination)
        await self.manager.load_state(self.destination)
        with WriterLease(self.path):
            self.assertNotIn(str(Path(self.path).resolve()), self.manager._persistence._stores)
        workspace = str(Path(self.path).parent / "handoff")
        client = self.manager.root_ai.llm_client
        async with ATTManager(Agent("Restoring", "Fixture", client), ATTConfig(workspace_root=workspace),
                              persistence_mode="volatile") as other:
            other.register_llm_client("fixture", client)
            await other.load_state(self.path, workspace_root=workspace)
            other.libraries[self.library.lib_id].write_file("Draft.md", "former primary")
            self.manager.libraries[self.library.lib_id].write_file("Draft.md", "current primary")
            await asyncio.gather(other.flush_state(), self.manager.flush_state())
            self.assertEqual(other.config.workspace_root, workspace)
            self.assertEqual(self.saved_draft(self.path), "former primary")
            self.assertEqual(self.saved_draft(self.destination), "current primary")
            self.assertEqual(self.manager.libraries[self.library.lib_id].read_text("Draft.md"), "current primary")
        async with ATTManager(Agent("Restart", "Fixture", client), persistence_mode="volatile",
                              config=ATTConfig(workspace_root=workspace)) as restored:
            restored.register_llm_client("fixture", client)
            await restored.load_state(self.path)
            self.assertEqual(restored.config.workspace_root, workspace)
            self.assertEqual(restored.libraries[self.library.lib_id].read_text("Draft.md"), "former primary")

    async def test_cancelled_switch_settles_lease_disposal_after_publication(self):
        await self.manager.save_state(self.destination)
        entered, release = threading.Event(), threading.Event()
        close = DatabaseStore.close

        def pause_close(store):
            if Path(store.db_path) == Path(self.path).resolve():
                entered.set()
                if not release.wait(10):
                    raise TimeoutError("The former primary engine was not released.")
            close(store)

        with patch.object(DatabaseStore, "close", pause_close):
            task = asyncio.create_task(self.manager.load_state(self.destination))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 5))
                self.assertEqual(self.manager.db_path, self.destination)
                task.cancel()
                await asyncio.sleep(0)
                self.assertFalse(task.done())
                with self.assertRaises(DatabaseOwnershipError):
                    WriterLease(self.path)
            finally:
                release.set()
                outcome, = await asyncio.gather(task, return_exceptions=True)
        self.assertIsInstance(outcome, asyncio.CancelledError)
        with WriterLease(self.path):
            pass
        with self.assertRaises(DatabaseOwnershipError):
            WriterLease(self.destination)

    async def test_restoring_the_same_checkpoint_retains_its_writer(self):
        await self.manager.load_state(str(Path(self.path).parent) + "/./" + Path(self.path).name)
        with self.assertRaises(DatabaseOwnershipError):
            WriterLease(self.path)

    async def test_old_store_close_failure_reports_diagnostic_and_resumes_the_accepted_checkpoint(self):
        await self.manager.save_state(self.destination)
        close = DatabaseStore.close
        events = []
        self.manager.on_system_event = lambda name, details: events.append((name, details))

        def fail_old_disposal(store):
            close(store)
            if Path(store.db_path) == Path(self.path).resolve():
                raise OSError("Injected former store disposal failure.")

        with (patch.object(DatabaseStore, "close", fail_old_disposal),
              patch.object(self.manager._activity, "resume_after_restore",
                           wraps=self.manager._activity.resume_after_restore) as resume,
              self.assertLogs(self.manager.logger, level="WARNING")):
            await self.manager.load_state(self.destination)
            resume.assert_called_once_with()

        self.assertEqual(self.manager.db_path, self.destination)
        self.assertEqual(self.manager.libraries[self.library.lib_id].read_text("Draft.md"), "original")
        with WriterLease(self.path):
            pass
        with self.assertRaises(DatabaseOwnershipError):
            WriterLease(self.destination)
        await self.manager.flush_callbacks()
        self.assertIn(("checkpoint_release_failed", {"checkpoint_role": "former_primary", "error_type": "OSError"}), events)

    async def test_switch_drains_an_accepted_old_primary_write_before_handoff(self):
        await self.manager.save_state(self.destination)
        entered, release = threading.Event(), threading.Event()
        write = DatabaseStore.write

        def pause_old_write(store, snapshot, **kwargs):
            if Path(store.db_path) == Path(self.path).resolve():
                entered.set()
                if not release.wait(10):
                    raise TimeoutError("The old primary write was not released.")
            return write(store, snapshot, **kwargs)

        with patch.object(DatabaseStore, "write", pause_old_write):
            self.library.write_file("Draft.md", "accepted before switching")
            switch = asyncio.create_task(self.manager.load_state(self.destination))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 5))
                self.assertFalse(switch.done())
                with self.assertRaises(DatabaseOwnershipError):
                    WriterLease(self.path)
            finally:
                release.set()
                await switch
        with WriterLease(self.path):
            self.assertEqual(self.saved_draft(self.path), "accepted before switching")
        self.assertEqual(self.saved_draft(self.destination), "original")

    async def test_export_cannot_transfer_a_store_with_a_live_reader(self):
        await self.manager.save_state(self.destination)
        await self.manager.load_state(self.destination)
        entered, release = threading.Event(), threading.Event()
        read = self.manager._persistence._read

        def pause_read(path, reconcile):
            entered.set()
            if not release.wait(10):
                raise TimeoutError("The authoritative reader was not released.")
            return read(path, reconcile)

        with patch.object(self.manager._persistence, "_read", pause_read):
            reading = asyncio.create_task(self.manager._persistence.read(self.path, reconcile=False))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 5))
                reading.cancel()
                await asyncio.sleep(0)
                with self.assertRaisesRegex(DatabaseOwnershipError, "still in use"):
                    await self.manager.save_state(self.path)
                with self.assertRaises(DatabaseOwnershipError):
                    WriterLease(self.path)
            finally:
                release.set()
                outcome, = await asyncio.gather(reading, return_exceptions=True)
        self.assertIsInstance(outcome, asyncio.CancelledError)
        await self.manager.save_state(self.path)
        with WriterLease(self.path):
            self.assertEqual(self.saved_draft(self.path), "original")

    async def test_slow_export_cleanup_keeps_admission_and_primary_writes_responsive(self):
        another = str(Path(self.destination).with_name("another.sqlite"))
        entered, release = threading.Event(), threading.Event()
        attempts = asyncio.Queue()
        close = DatabaseStore.close
        submit = self.manager._persistence.submit_export

        def slow_close(store):
            if store.db_path == self.destination and not entered.is_set():
                entered.set()
                if not release.wait(10):
                    raise TimeoutError("The export engine disposal was not released.")
            close(store)

        def observe(path, snapshot):
            result = submit(path, snapshot)
            attempts.put_nowait(path)
            return result

        exports = []
        with (
            patch.object(DatabaseStore, "close", slow_close),
            patch.object(self.manager._persistence, "submit_export", observe),
        ):
            try:
                exports.append(asyncio.create_task(self.manager.save_state(self.destination)))
                self.assertEqual(await asyncio.wait_for(attempts.get(), 5), self.destination)
                self.assertTrue(await asyncio.to_thread(entered.wait, 5))
                for path in (self.destination, another):
                    exports.append(asyncio.create_task(self.manager.save_state(path)))
                    self.assertEqual(await asyncio.wait_for(attempts.get(), 5), path)
                self.library.write_file("Draft.md", "accepted while the copy closes")
                await asyncio.wait_for(self.manager.flush_state(), 5)
                self.assertEqual(self.saved_draft(self.path), "accepted while the copy closes")
                self.assertFalse(any(task.done() for task in exports))
                with self.assertRaises(DatabaseOwnershipError):
                    WriterLease(self.destination)
            finally:
                release.set()
                await asyncio.gather(*exports)
        with WriterLease(self.destination), WriterLease(another):
            self.assertEqual(self.saved_draft(self.destination), "accepted while the copy closes")
            self.assertEqual(self.saved_draft(another), "original")

    async def test_export_can_snapshot_accepted_runtime_after_a_primary_fault(self):
        with patch.object(self.manager._persistence, "_write", side_effect=OSError("Injected primary fault")):
            self.library.write_file("Draft.md", "accepted locally")
            with self.assertRaisesRegex(OSError, "Injected primary fault"):
                await self.manager.flush_state()
        await self.manager.save_state(self.destination)
        self.assertEqual(self.saved_draft(self.destination), "accepted locally")
        self.assertEqual(self.saved_draft(self.path), "original")
        with self.assertRaisesRegex(OSError, "Injected primary fault"):
            await self.manager.close()

    async def test_cancelled_export_and_close_wait_for_local_settlement(self):
        entered, release = threading.Event(), threading.Event()
        write = DatabaseStore.write

        def slow_export(store, snapshot, **kwargs):
            entered.set()
            if not release.wait(10):
                raise TimeoutError("The export was not released.")
            return write(store, snapshot, **kwargs)

        shutting_down = None
        with patch.object(DatabaseStore, "write", slow_export):
            saving = asyncio.create_task(self.manager.save_state(self.destination))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 5))
                saving.cancel()
                shutting_down = asyncio.create_task(self.manager.close())
                async with asyncio.timeout(5):
                    while not self.manager._closing:
                        await asyncio.sleep(0)
                self.assertFalse(saving.done())
                self.assertFalse(shutting_down.done())
                with self.assertRaises(DatabaseOwnershipError):
                    WriterLease(self.destination)
            finally:
                release.set()
                results = await asyncio.gather(saving, *([shutting_down] if shutting_down else []), return_exceptions=True)
        self.assertIsInstance(results[0], asyncio.CancelledError)
        self.assertEqual(results[1:], [None])
        with WriterLease(self.destination):
            self.assertEqual(self.saved_draft(self.destination), "original")
