"""Managed file aliases keep exact paths and live ACLs across changes and restore."""

import asyncio
import os
import threading
import unittest
from unittest.mock import patch

from ai_team_team.gated_reader import FileVersionChangedError
from test.test_att.test_state_integrity._support import make_manager


class ManagedDocLibLinkTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.manager, self.database, _client = make_manager(self)
        self.manager._activity.schedule_notice = lambda _notice_id: None
        self.manager.register_token_counter("fixture", len)

    def make_team(self):
        return self.manager.create_agent_team(
            creator=self.manager.root_ai,
            member_configs={f"Member {index}": {"model": "fixture"} for index in range(3)},
        )

    async def grant(self, owner, path, guest, mode="WRITE"):
        await self.manager._library_service.change_permission(owner, owner.doc_library.lib_id, path, guest.team_id, mode)

    async def link(self, source, path, target, target_path):
        await self.manager.create_library_link(source.team_id, source.doc_library.lib_id, path, target.doc_library.lib_id, target_path)

    async def read(self, team, path, **kwargs):
        team_token = self.manager._active_team.set(team)
        agent_token = self.manager._active_tool_agent.set(team.members[0])
        try:
            return await self.manager.read_library_file(team.team_id, team.doc_library.lib_id, path, **kwargs)
        finally:
            self.manager._active_tool_agent.reset(agent_token)
            self.manager._active_team.reset(team_token)

    async def test_unavailable_chain_restores_and_recovers_only_at_the_original_path(self):
        owner, relay, reader = (self.make_team() for _ in range(3))
        file = "Shared/Measure.txt"
        owner.doc_library.write_file(file, "first version")
        await self.grant(owner, "Shared", relay)
        await self.grant(owner, "Shared", reader)
        await self.grant(relay, "Reference.txt", reader)
        await self.link(relay, "Reference.txt", owner, file)
        await self.link(reader, "Reference.txt", relay, "Reference.txt")
        prior = await self.read(reader, "Reference.txt")
        self.assertEqual(prior.content, "first version")

        target_id = owner.doc_library.lib_id
        reader_id = reader.doc_library.lib_id
        moved = "Shared/measure.txt"
        await self.manager.move_library_file(owner.team_id, target_id, file, moved)
        self.assertEqual(await self.manager.list_library_contents(reader.team_id, reader_id),
                         ["[LINK UNAVAILABLE] /Reference.txt"])
        with self.assertRaisesRegex(FileNotFoundError, "unavailable"):
            await self.manager.write_library_file(reader.team_id, reader_id, "Reference.txt", "unavailable edit")
        self.assertEqual(owner.doc_library.read_text(moved), "first version")

        await self.manager.save_state()
        await self.manager.load_state(self.database)
        owner, relay, reader = (self.manager.teams[team.team_id] for team in (owner, relay, reader))
        before = dict(self.manager.library_links[reader_id])
        with self.assertRaisesRegex(FileNotFoundError, "unavailable"):
            await self.read(reader, "Reference.txt")
        await self.manager.delete_library_path(owner.team_id, target_id, moved)
        with self.assertRaisesRegex(FileNotFoundError, "unavailable"):
            await self.manager.write_library_file(reader.team_id, reader_id, "Reference.txt", "unavailable edit")
        self.assertEqual(self.manager._library_files[target_id], {})

        owner.doc_library.write_file(file, "second version")
        await self.manager.write_library_file(reader.team_id, reader_id, "Reference.txt", "accepted edit")
        self.assertEqual((await self.read(reader, "Reference.txt")).content, "accepted edit")
        self.assertEqual(self.manager.library_links[reader_id], before)
        with self.assertRaises(FileVersionChangedError):
            await self.read(reader, "Reference.txt", expected_file_version=prior.file_version)

        await self.grant(relay, "Reference.txt", reader, None)
        with self.assertRaises(PermissionError):
            await self.read(reader, "Reference.txt")
        self.assertEqual(await self.manager.list_library_contents(reader.team_id, reader_id), [])

    async def test_link_and_file_publication_share_the_namespace_at_the_commit_boundary(self):
        source, target = self.make_team(), self.make_team()
        target.doc_library.write_file("Source.txt", "reference")
        await self.grant(target, "Source.txt", source)
        entered, release = threading.Event(), threading.Event()
        fsync = os.fsync

        def stage(descriptor):
            fsync(descriptor)
            entered.set()
            if not release.wait(5):
                raise TimeoutError("The test did not release the staged file.")

        await self.manager.flush_state()
        with patch("ai_team_team.doc_library.os.fsync", stage):
            pending = asyncio.create_task(asyncio.to_thread(source.doc_library.write_file, "Drafts/A.txt", "staged"))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 5))
                await self.link(source, "drafts/Reference.txt", target, "Source.txt")
            finally:
                release.set()
                with self.assertRaises(PermissionError):
                    await pending

        library = source.doc_library
        self.assertEqual(library.list_contents("/"), ["[DIR] /drafts"])
        with self.assertRaises(FileExistsError):
            library.write_file_atomic("drafts/Reference.txt", "occupied", overwrite=True)
        with self.assertRaises(PermissionError):
            await self.link(source, "drafts/reference.txt", target, "Source.txt")
        library.write_file("drafts/A.txt", "ordinary")
        self.assertEqual(library.read_file("drafts/A.txt"), "ordinary")

    async def test_subtree_deletion_publishes_local_files_and_links_in_one_delta(self):
        source, target = self.make_team(), self.make_team()
        lib_id = source.doc_library.lib_id
        source.doc_library.write_file("Review/Draft.txt", "draft")
        target.doc_library.write_file("Source.txt", "reference")
        await self.grant(target, "Source.txt", source)
        await self.grant(source, "Review", target)
        await self.link(source, "Review/Reference.txt", target, "Source.txt")
        await self.link(source, "Virtual/Reference.txt", target, "Source.txt")
        await self.link(target, "Incoming.txt", source, "Review/Draft.txt")
        await self.manager.flush_state()

        submit = self.manager._persistence.submit
        with patch.object(self.manager._persistence, "submit", wraps=submit) as recorded:
            await self.manager.delete_library_path(source.team_id, lib_id, "Review")
        recorded.assert_called_once()
        delta = recorded.call_args.args[1]
        self.assertEqual(dict(delta["file_changes"][lib_id]), {"Review/Draft.txt": None})
        self.assertEqual(set(delta["links"][lib_id]), {"Virtual/Reference.txt"})
        await self.manager.delete_library_path(source.team_id, lib_id, "Virtual")
        self.assertEqual(target.doc_library.read_file("Source.txt"), "reference")
        self.assertEqual(self.manager.library_links[lib_id], {})
        self.assertIn("Incoming.txt", self.manager.library_links[target.doc_library.lib_id])

        await self.manager.flush_state()
        state = await self.manager._persistence.read(self.database)
        self.assertFalse(state["links"].get(lib_id))
        self.assertIn("Incoming.txt", state["links"][target.doc_library.lib_id])
        row = next(item for item in state["libraries"] if item["lib_id"] == lib_id)
        self.assertEqual(row["files"], {})
        await self.manager.load_state(self.database)

    async def test_writer_rejection_preserves_files_and_managed_links(self):
        source, target = self.make_team(), self.make_team()
        library = source.doc_library
        library.write_file("Review/Draft.txt", "draft")
        target.doc_library.write_file("Source.txt", "reference")
        await self.grant(target, "Source.txt", source)
        await self.link(source, "Review/Reference.txt", target, "Source.txt")
        await self.manager.flush_state()
        links = dict(self.manager.library_links[library.lib_id])

        with patch.object(self.manager._persistence, "submit", side_effect=RuntimeError("Test writer rejected the delta.")):
            with self.assertRaisesRegex(RuntimeError, "Test writer rejected"):
                await self.manager.delete_library_path(source.team_id, library.lib_id, "Review")
            with self.assertRaisesRegex(RuntimeError, "Test writer rejected"):
                await self.link(source, "Other/Reference.txt", target, "Source.txt")

        self.assertEqual(library.read_text("Review/Draft.txt"), "draft")
        self.assertEqual((await self.read(source, "Review/Reference.txt")).content, "reference")
        self.assertEqual(self.manager.library_links[library.lib_id], links)
        state = await self.manager._persistence.read(self.database)
        self.assertEqual(state["links"][library.lib_id], links)
        row = next(item for item in state["libraries"] if item["lib_id"] == library.lib_id)
        self.assertEqual(row["files"], {"Review/Draft.txt": "draft"})

        await self.manager.delete_library_path(source.team_id, library.lib_id, "Review")
        await self.manager.flush_state()
        state = await self.manager._persistence.read(self.database)
        self.assertFalse(state["links"].get(library.lib_id))
        self.assertEqual(target.doc_library.read_text("Source.txt"), "reference")

    async def test_owner_can_revoke_existing_grant_to_dissolved_recipient(self):
        owner, recipient = self.make_team(), self.make_team()
        await self.grant(owner, "/", recipient)
        await self.manager.close_team_conversation(recipient.team_id)
        result = await owner.tools["revoke_library_permission"](owner.doc_library.lib_id, "/", recipient.team_id)
        self.assertIn("Successfully revoked", result)
        self.assertNotIn(recipient.team_id, self.manager.library_permissions[owner.doc_library.lib_id]["/"])
        with self.assertRaises(ValueError):
            await self.grant(owner, "/", recipient)
