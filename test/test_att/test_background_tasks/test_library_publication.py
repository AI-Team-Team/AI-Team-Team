"""Library provisioning publishes only under its live captured authority."""

import asyncio
import errno
import sqlite3
import threading
from concurrent.futures import Future
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from sqlalchemy.exc import IntegrityError

from ai_team_team import ATTConfig, ATTManager, StatePersistenceError
from ai_team_team.core.activity.contracts import AgentTeamScope
from ai_team_team.core.exceptions import RuntimeAdmissionClosedError, ToolBusinessError, ToolPermissionError
from ai_team_team.core.manager.libraries import factory

from ._support import BackgroundTestCase


class LibraryPublicationTests(BackgroundTestCase):
    def team(self):
        return self.manager.bootstrap_agent_team(self.root,
            member_configs={f"Member{i}": {"model": "fixture"} for i in range(3)})

    async def create(self, team):
        return await self.manager.start_background_task("create_doc_library",
            {"name": "Independent library", "description": "Background provisioning"},
            actor=team.members[0], scope=AgentTeamScope(team_id=team.team_id))

    def manager_for_failed_write(self, name, *expected_errors):
        manager = self.manager = ATTManager(
            self.root, ATTConfig(workspace_root=self.workspace.name),
            db_path=str(Path(self.workspace.name) / name), persistence_mode="durable",
        )
        manager.register_llm_client("fixture", self.client)

        async def close_failed_writer():
            try:
                await manager.close()
            except expected_errors:
                pass

        self.addAsyncCleanup(close_failed_writer)
        return manager

    async def test_successful_creation_registers_one_owned_library(self):
        team = self.team()
        before = set(self.manager.libraries)
        handle = await self.create(team)
        await self.finish(handle)
        added = set(self.manager.libraries) - before
        self.assertEqual(len(added), 1)
        library = self.manager.libraries[added.pop()]
        self.assertEqual(library.owner_team_id, team.team_id)
        self.assertTrue(Path(library.root_dir).is_dir())
        self.assertIs(library._resource_gate, self.manager._resources)

    async def test_failed_staging_leaves_no_library_or_directory(self):
        team = self.team()
        managed = Path(self.workspace.name) / ".att_doc_libs"
        before = set(self.manager.libraries), set(managed.iterdir())
        with patch.object(self.manager, "_build_document_library", side_effect=RuntimeError("Provisioning failed.")):
            handle = await self.create(team)
            await self.finish(handle)
        self.assertEqual(before, (set(self.manager.libraries), set(managed.iterdir())))
        self.assertEqual(self.manager.inspect_background_task(handle.execution_id, actor=team.members[0]).execution_state, "failed")

    async def test_metadata_commit_survives_observer_cancellation_and_concurrent_file_save(self):
        self.manager = self.make_manager(self.root, durable=True)
        manager = self.manager
        team = self.team()
        library = team.doc_library
        update = team.tools["update_library_metadata"]
        discover = team.tools["list_public_libraries"]
        description = library.description
        metadata_version = ("Accepted description", 1)
        await manager.flush_state()
        submit = manager._persistence.submit
        acknowledgement = Future()
        submitted = asyncio.Event()
        writer_future = None

        def delay_acknowledgement(path, snapshot, **kwargs):
            nonlocal writer_future
            future = submit(path, snapshot, **kwargs)
            if any(row["lib_id"] == library.lib_id and row["description"] == metadata_version[0]
                   for row in snapshot["libraries"]):
                writer_future = future
                submitted.set()
                return acknowledgement
            return future

        with patch.object(manager._persistence, "submit", delay_acknowledgement):
            changing = asyncio.create_task(update(
                library.lib_id, description=metadata_version[0], is_public=True,
            ))
            try:
                await asyncio.wait_for(submitted.wait(), 10)
                await asyncio.wrap_future(writer_future)
                changing.cancel()
                await manager.write_library_file(team.team_id, library.lib_id, "notes.txt", "Concurrent content.")
                await manager.flush_state()
                self.assertFalse(changing.done())
                self.assertEqual(library.description, description)
                self.assertNotIn(library.lib_id, await discover())
                with closing(sqlite3.connect(manager.db_path)) as connection:
                    row = connection.execute(
                        "SELECT description, is_public_visible FROM libraries WHERE lib_id = ?", (library.lib_id,)
                    ).fetchone()
                    self.assertEqual(row, metadata_version)
            finally:
                changing.cancel()
                if writer_future is not None:
                    try:
                        acknowledgement.set_result(await asyncio.wrap_future(writer_future))
                    except Exception as error:
                        acknowledgement.set_exception(error)
                outcome, = await asyncio.gather(changing, return_exceptions=True)

        self.assertIsInstance(outcome, asyncio.CancelledError)
        self.assertIn(metadata_version[0], await discover())
        self.assertEqual(library.read_file("notes.txt"), "Concurrent content.")
        await manager.load_state(manager.db_path)
        restored = manager.libraries[library.lib_id]
        self.assertEqual((restored.description, restored.is_public_visible), metadata_version)
        self.assertEqual(restored.read_file("notes.txt"), "Concurrent content.")

    async def test_rejected_metadata_commit_stays_out_of_the_live_directory(self):
        manager = self.manager_for_failed_write("rejection.sqlite", IntegrityError)
        path = manager.db_path
        team = self.team()
        library = team.doc_library
        old = library.description, library.is_public_visible
        await manager.flush_state()
        with closing(sqlite3.connect(path)) as connection:
            connection.execute("""
                CREATE TRIGGER reject_metadata BEFORE UPDATE OF description ON libraries
                WHEN NEW.description = 'Rejected'
                BEGIN SELECT RAISE(ABORT, 'Rejected metadata write'); END
            """)
            connection.commit()
        with self.assertRaises(StatePersistenceError) as failure:
            await team.tools["update_library_metadata"](library.lib_id, description="Rejected", is_public=True)
        self.assertIsInstance(failure.exception.__cause__, IntegrityError)
        self.assertEqual((library.description, library.is_public_visible), old)
        self.assertNotIn(library.lib_id, await team.tools["list_public_libraries"]())
        with closing(sqlite3.connect(path)) as connection:
            stored = connection.execute("SELECT description, is_public_visible FROM libraries WHERE lib_id = ?",
                                        (library.lib_id,)).fetchone()
        self.assertEqual(stored, old)

    async def test_filesystem_writer_error_does_not_create_a_tool_cooldown(self):
        manager = self.manager_for_failed_write("storage-error.sqlite", OSError, StatePersistenceError)
        team = self.team()
        library = team.doc_library
        owner = team.members[0]
        old = library.description, library.is_public_visible
        await manager.flush_state()
        write = manager._persistence._write
        error = OSError(errno.ENOSPC, "Injected workspace write error")

        def reject_only_metadata(path, snapshot):
            if any(row["description"] == "Rejected metadata" for row in snapshot.get("libraries", ())):
                raise error
            return write(path, snapshot)

        with patch.object(manager._persistence, "_write", reject_only_metadata):
            handle = await manager.start_background_task("update_library_metadata",
                {"lib_id": library.lib_id, "description": "Rejected metadata", "is_public": True},
                actor=owner, scope=AgentTeamScope(team_id=team.team_id))
            with self.assertRaises(StatePersistenceError) as failure:
                await self.finish(handle)
        self.assertIs(failure.exception.__cause__, error)
        self.assertNotIn(("tool_cooldowns", (owner.agent_id, "update_library_metadata")), manager._records.index)
        self.assertEqual((library.description, library.is_public_visible), old)

    async def test_metadata_receipt_requires_the_written_description_and_visibility(self):
        manager = self.manager_for_failed_write("retained-metadata.sqlite", StatePersistenceError)
        team = self.team()
        library = team.doc_library
        old = library.description, library.is_public_visible
        await manager.flush_state()
        with closing(sqlite3.connect(manager.db_path)) as connection:
            connection.execute("""
                CREATE TRIGGER retain_metadata AFTER UPDATE OF description ON libraries
                WHEN NEW.description = 'Proposed metadata'
                BEGIN
                    UPDATE libraries SET description = OLD.description, is_public_visible = OLD.is_public_visible
                    WHERE lib_id = NEW.lib_id;
                END
            """)
            receipts = connection.execute("SELECT COUNT(*) FROM commit_receipts").fetchone()
            connection.commit()

        with self.assertRaisesRegex(StatePersistenceError, "stored library metadata differs"):
            await team.tools["update_library_metadata"](
                library.lib_id, description="Proposed metadata", is_public=True,
            )
        self.assertEqual((library.description, library.is_public_visible), old)
        with closing(sqlite3.connect(manager.db_path)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM commit_receipts").fetchone(), receipts)
            stored = connection.execute("SELECT description, is_public_visible FROM libraries WHERE lib_id = ?",
                                        (library.lib_id,)).fetchone()
        self.assertEqual(stored, old)

    async def test_metadata_checks_current_membership_and_team_availability(self):
        team = self.team()
        library = team.doc_library
        update = team.tools["update_library_metadata"].invoke
        token = self.manager._active_tool_agent.set(self.root)
        scope = self.manager._active_team.set(team)
        try:
            with self.assertRaises(ToolPermissionError):
                await update(library.lib_id, is_public=True)
        finally:
            self.manager._active_team.reset(scope)
            self.manager._active_tool_agent.reset(token)
        with patch.object(self.manager, "_restore_in_progress", True):
            with self.assertRaises(RuntimeAdmissionClosedError):
                await update(library.lib_id, is_public=True)
        await self.manager.close_team_conversation(team.team_id)
        with self.assertRaises(ToolBusinessError) as unavailable:
            await update(library.lib_id, is_public=True)
        self.assertEqual(unavailable.exception.error_kind, "team_unavailable")
        self.assertFalse(library.is_public_visible)

    async def test_cancelled_staging_cannot_publish_a_late_library(self):
        team = self.team()
        entered, release, cleaned = threading.Event(), threading.Event(), threading.Event()
        build = self.manager._build_document_library
        cleanup = factory.shutil.rmtree
        managed = Path(self.workspace.name) / ".att_doc_libs"
        before = set(self.manager.libraries), set(managed.iterdir())

        def delayed(**kwargs):
            library = build(**kwargs)
            entered.set()
            if not release.wait(10):
                raise TimeoutError("Library staging was not released.")
            return library

        def record_cleanup(path, **kwargs):
            cleanup(path, **kwargs)
            if ".att-library-stage-" in str(path):
                cleaned.set()

        with patch.object(self.manager, "_build_document_library", delayed), patch.object(factory.shutil, "rmtree", record_cleanup):
            handle = await self.create(team)
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 5))
                await self.manager.cancel_background_task(handle.execution_id, actor=team.members[0])
                await asyncio.wait_for(self.manager._executions.jobs[handle.execution_id].finished.wait(), 5)
            finally:
                release.set()
                self.assertTrue(await asyncio.to_thread(cleaned.wait, 5))
        self.assertEqual(before, (set(self.manager.libraries), set(managed.iterdir())))
