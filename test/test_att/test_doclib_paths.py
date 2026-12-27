"""One exact namespace for DocLib access, publication, and checkpoints."""

import asyncio
import os
import sqlite3
import threading
import unittest
from contextlib import closing, nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

from ai_team_team import DocumentLibrary, StateRestoreError
from ai_team_team.core.activity.contracts import AgentTeamScope
from ai_team_team.core.response import ToolResultStatus
from test.test_att.test_state_integrity._support import make_manager


class DocLibPathTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.manager, self.database, _client = make_manager(self)
        self.manager._activity.schedule_notice = lambda _notice_id: None

    def make_team(self, **kwargs):
        return self.manager.create_agent_team(creator=self.manager.root_ai, **kwargs)

    async def test_control_characters_are_rejected_before_file_publication(self):
        library = self.make_team(initial_docs={"café draft.md": "content\twith\ncontrol characters"}).doc_library
        for codepoint in (*range(0x20), 0x7F):
            with self.subTest(codepoint=codepoint):
                with self.assertRaisesRegex(PermissionError, "Control characters"):
                    self.manager.normalize_library_path(f"/Reports{chr(codepoint)}/Draft.md")

        with self.assertRaisesRegex(PermissionError, "Control characters"):
            library.write_file("Draft.md\n[LINK] /forged.md", "unaccepted")
        self.assertEqual(library.list_contents(), ["[FILE] /café draft.md"])
        await self.manager.flush_state()
        state = await self.manager._persistence.read(self.database)
        row = next(item for item in state["libraries"] if item["lib_id"] == library.lib_id)
        self.assertEqual(row["files"], {"café draft.md": "content\twith\ncontrol characters"})

    async def test_native_entries_with_control_characters_are_omitted_from_listings(self):
        library = self.make_team().doc_library
        entries = []
        for name in ("legitimate.md", "draft.md\n[FILE] forged.md"):
            entry = Mock()
            entry.name = name
            entry.is_symlink.return_value = False
            entry.is_dir.return_value = False
            entries.append(entry)
        # Supply native names through the scanner on every supported filesystem.
        with patch("ai_team_team.doc_library.os.scandir") as scan:
            scan.return_value.__enter__.return_value = entries
            self.assertEqual(library.list_contents(), ["[FILE] /legitimate.md"])

    async def test_restore_rejects_a_file_path_with_control_characters_before_publication(self):
        team = self.make_team(initial_docs={"Notes/Draft.md": "accepted"})
        library = team.doc_library
        await self.manager.save_state()
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("INSERT INTO doc_lib_files (lib_id, path, content) VALUES (?, ?, ?)",
                               (library.lib_id, "Notes/legacy\x7f.md", "invalid checkpoint entry"))

        with self.assertRaisesRegex(StateRestoreError, "invalid file path"):
            await self.manager.load_state(self.database)
        self.assertIs(self.manager.libraries[library.lib_id], library)
        self.assertEqual(library.list_contents("Notes"), ["[FILE] /Notes/Draft.md"])
        self.assertEqual(library.read_text("Notes/Draft.md"), "accepted")

    async def test_original_spelling_is_required_in_both_filesystem_backends(self):
        for portable in (False, True):
            with self.subTest(portable=portable):
                library = self.make_team().doc_library
                backend = patch.object(DocumentLibrary, "_supports_secure_dir_fd", return_value=False) if portable else nullcontext()
                with backend:
                    library.write_file("Reports/Overview.md", "first")
                    self.assertEqual(library.read_text("Reports/Overview.md"), "first")
                    with self.assertRaises(PermissionError):
                        library.read_text("Reports/overview.md")
                    with self.assertRaises(PermissionError):
                        library.write_file("reports/Another.md", "different directory spelling")
                    with self.assertRaises(PermissionError):
                        library.write_file_atomic("Reports/overview.md", "overwrite", overwrite=True)
                    with self.assertRaises(PermissionError):
                        library.list_contents("reports")
                    library.write_file("Reports/Another.md", "second")
                    self.assertEqual(library.list_contents("Reports"), [
                        "[FILE] /Reports/Another.md", "[FILE] /Reports/Overview.md",
                    ])
                    self.assertEqual(library.read_text("Reports/Overview.md"), "first")

    async def test_case_only_rename_updates_disk_and_one_exact_persisted_key(self):
        team = self.make_team()
        library = team.doc_library
        library.write_file("Notes/Draft.md", "draft")
        await self.manager.move_library_file(team.team_id, library.lib_id, "Notes/Draft.md", "Notes/draft.md")
        self.assertEqual(library.list_contents("Notes"), ["[FILE] /Notes/draft.md"])
        self.assertEqual(library.read_file("Notes/draft.md"), "draft")
        with self.assertRaises(PermissionError):
            library.read_text("Notes/Draft.md")
        await self.manager.flush_state()
        state = await self.manager._persistence.read(self.database)
        row = next(item for item in state["libraries"] if item["lib_id"] == library.lib_id)
        self.assertEqual(row["files"], {"Notes/draft.md": "draft"})

    async def test_concurrent_publication_accepts_one_spelling_of_an_implicit_directory(self):
        library = self.make_team().doc_library
        await self.manager.flush_state()
        barrier = threading.Barrier(2, timeout=5)
        fsync = os.fsync

        def stage(descriptor):
            fsync(descriptor)
            barrier.wait()

        with patch("ai_team_team.doc_library.os.fsync", stage):
            results = await asyncio.gather(
                asyncio.to_thread(library.write_file, "Drafts/First.txt", "first"),
                asyncio.to_thread(library.write_file, "drafts/Second.txt", "second"),
                return_exceptions=True,
            )
        self.assertEqual(sum(result is None for result in results), 1)
        self.assertEqual(sum(isinstance(result, PermissionError) for result in results), 1)
        await self.manager.flush_state()
        state = await self.manager._persistence.read(self.database)
        row = next(item for item in state["libraries"] if item["lib_id"] == library.lib_id)
        accepted = "Drafts/First.txt" if results[0] is None else "drafts/Second.txt"
        content = "first" if results[0] is None else "second"
        self.assertEqual(row["files"], {accepted: content})
        self.assertEqual(library.read_text(accepted), content)
        self.assertEqual(os.listdir(library.root_dir), [accepted.split("/")[0]])

    async def test_conflicting_initial_documents_leave_registries_and_storage_untouched(self):
        managed_root = Path(self.manager.config.workspace_root) / ".att_doc_libs"
        before = set(self.manager.teams), set(self.manager.agents), set(managed_root.iterdir())
        for paths in (("Outline.md", "outline.md"), ("Plans/One.md", "plans/Two.md"),
                      ("Notes", "Notes/One.md"), ("Notes/One.md", "/Notes/One.md")):
            with self.subTest(paths=paths):
                with self.assertRaisesRegex(ValueError, "Conflicting DocLib entries"):
                    self.make_team(initial_docs=dict.fromkeys(paths, "text"))
                self.assertEqual((set(self.manager.teams), set(self.manager.agents), set(managed_root.iterdir())), before)

    async def test_initial_document_path_keeps_its_spelling_across_save_and_restore(self):
        name = "café Draft.md"
        content = "initial draft"
        team = self.make_team(initial_docs={f"/./{name}": content})
        library = team.doc_library
        self.assertEqual(os.listdir(library.root_dir), [name])
        self.assertEqual(library.read_text(name), content)
        with self.assertRaises(FileNotFoundError):
            library.read_text("Draft.md")

        await self.manager.flush_state()
        for full_save in (False, True):
            if full_save:
                await self.manager.save_state()
            state = await self.manager._persistence.read(self.database)
            row = next(item for item in state["libraries"] if item["lib_id"] == library.lib_id)
            self.assertEqual(row["files"], {name: content})

        await self.manager.load_state(self.database)
        restored = self.manager.teams[team.team_id].doc_library
        self.assertEqual(os.listdir(restored.root_dir), [name])
        self.assertEqual(restored.read_text(name), content)

    async def test_portable_names_allow_internal_ascii_spaces_and_reject_other_whitespace(self):
        for name in ("COM².txt", "con.md", "NUL", "bad:name", "trailing.", "trailing ",
                     " leading", "\u2003Draft.md", "team\u00a0draft.md"):
            with self.subTest(name=name):
                with self.assertRaises(PermissionError):
                    self.manager.normalize_library_path(f"/{name}/Notes.md")
        self.assertEqual(self.manager.normalize_library_path("Café draft.md"), "/Café draft.md")

    async def test_rejected_file_mutations_restore_the_previous_namespace(self):
        original = {"Review/Draft.md": "draft", "Review/Notes.md": "notes"}
        library = self.make_team(initial_docs=original).doc_library
        await self.manager.flush_state()
        root = Path(library.root_dir)

        def entries():
            return {
                path.relative_to(root).as_posix(): path.read_bytes() if path.is_file() else None
                for path in root.rglob("*")
            }

        before = entries()
        directories = set(root.parent.iterdir())
        rejection = RuntimeError("Test writer rejected the file delta.")
        operations = {
            "new file": lambda: library.write_file("New/Folder/File.md", "new"),
            "overwrite": lambda: library.write_file("Review/Draft.md", "replacement"),
            "move to new directory": lambda: library.move_file("Review/Draft.md", "New/Folder/File.md"),
            "move over another file": lambda: library.move_file("Review/Draft.md", "Review/Notes.md", overwrite=True),
            "case-only move": lambda: library.move_file("Review/Draft.md", "Review/draft.md"),
            "delete": lambda: library.delete_file("Review/Draft.md"),
            "replace directory": lambda: library.replace_all_files({"New/Replacement.md": "replacement"}),
        }
        for name, operation in operations.items():
            with self.subTest(operation=name):
                with patch.object(self.manager._persistence, "submit", side_effect=rejection):
                    with self.assertRaises(RuntimeError) as error:
                        operation()
                self.assertIs(error.exception, rejection)
                self.assertEqual(entries(), before)
                self.assertEqual(set(root.parent.iterdir()), directories)
                self.assertEqual(self.manager._library_files[library.lib_id], original)

        for full_save in (False, True):
            if full_save:
                await self.manager.save_state()
            state = await self.manager._persistence.read(self.database)
            row = next(item for item in state["libraries"] if item["lib_id"] == library.lib_id)
            self.assertEqual(row["files"], original)

    async def test_rejected_initial_document_delta_rolls_back_team_creation(self):
        await self.manager.flush_state()
        managed_root = Path(self.manager.config.workspace_root) / ".att_doc_libs"
        before = (
            set(self.manager.teams), set(self.manager.agents), set(self.manager.libraries),
            set(self.manager._memory.events), set(managed_root.iterdir()),
        )
        with patch.object(self.manager._persistence, "submit", side_effect=RuntimeError("Test writer rejected the delta.")):
            with self.assertRaisesRegex(RuntimeError, "Test writer rejected"):
                self.make_team(initial_docs={"Review/Draft.md": "draft"})
        self.assertEqual((
            set(self.manager.teams), set(self.manager.agents), set(self.manager.libraries),
            set(self.manager._memory.events), set(managed_root.iterdir()),
        ), before)

    async def test_file_overwrite_rollback_works_without_hard_links(self):
        library = self.make_team(initial_docs={"Draft.md": "original"}).doc_library
        await self.manager.flush_state()
        with (
            patch("ai_team_team.doc_library.os.link", side_effect=OSError("Hard links are unavailable.")),
            patch.object(self.manager._persistence, "submit", side_effect=RuntimeError("Test writer rejected the file delta.")),
        ):
            with self.assertRaisesRegex(RuntimeError, "Test writer rejected"):
                library.write_file("Draft.md", "replacement")

        self.assertEqual(library.read_text("Draft.md"), "original")
        self.assertEqual(self.manager._library_files[library.lib_id], {"Draft.md": "original"})

    async def test_restore_rejects_an_ambiguous_checkpoint_before_replacing_live_resources(self):
        team = self.make_team(initial_docs={"Reports/One.md": "accepted"})
        library = team.doc_library
        await self.manager.save_state()
        connection = sqlite3.connect(self.database)
        try:
            with connection:
                connection.execute("INSERT INTO doc_lib_files (lib_id, path, content) VALUES (?, ?, ?)",
                                   (library.lib_id, "reports/Two.md", "invalid checkpoint entry"))
        finally:
            connection.close()

        with self.assertRaisesRegex(StateRestoreError, "Conflicting DocLib entries"):
            await self.manager.load_state(self.database)
        self.assertIs(self.manager.teams[team.team_id], team)
        self.assertIs(self.manager.libraries[library.lib_id], library)
        self.assertEqual(library.list_contents("Reports"), ["[FILE] /Reports/One.md"])
        self.assertEqual(library.read_text("Reports/One.md"), "accepted")

    async def test_ordinary_listing_reports_a_typed_name_rejection(self):
        team = self.make_team(initial_docs={"Reports/One.md": "accepted"})
        handle = await self.manager.start_background_task(
            "list_library_files", {"lib_id": team.doc_library.lib_id, "path": "reports"},
            actor=team.members[0], scope=AgentTeamScope(team_id=team.team_id),
        )
        job = self.manager._executions.jobs[handle.execution_id]
        await asyncio.wait_for(job.finished.wait(), 10)
        self.assertEqual(job.result.status, ToolResultStatus.DENIED)
