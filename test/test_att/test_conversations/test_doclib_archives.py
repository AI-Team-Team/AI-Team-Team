"""Accepted DocLib snapshots and exact personal and team archive authority."""

import asyncio
from pathlib import Path
from unittest.mock import patch

from ai_team_team import Agent, StatePersistenceError
from test.test_att.test_agent_activity._support import idle
from test.test_att.test_runtime_contracts._fixtures import ModelStep

from ._support import ChatTestCase


class TeamDocLibArchives(ChatTestCase):
    async def test_archive_notifications_explain_external_read_grants_and_personal_entries(self):
        manager = self.manager
        team = self.team()
        external = manager.create_agent_team(self.root)
        library = team.doc_library
        unshared = await manager._library_service.create_team_library(team, "Unshared", "", False)
        library.write_file("Private materials.txt", "Archive body is available through explicitly authorized file reads.")
        await manager._library_service.change_permission(team, library.lib_id, "/", external.team_id, "WRITE")
        await manager.close_team_conversation(team.team_id)

        self.client.steps.extend((ModelStep(idle()), ModelStep(idle())))
        for person in (external.members[0], self.other):
            admission = await manager.activate_agent(person.agent_id)
            await asyncio.wait_for(manager.wait_for_activity_checkpoint(admission.admission_id, intent="idle"), 10)
        receiving, departing = ("\n".join(item.get("content", "") for item in request.prompt) for request in self.client.requests)
        self.assertIn(f"AgentTeam {team.team_id} dissolved", receiving)
        self.assertIn(f"AgentTeam {external.team_id} retained its read grants for archived DocLibs {library.lib_id}", receiving)
        self.assertNotIn(unshared.lib_id, receiving)
        self.assertNotIn("Private materials.txt", receiving)
        self.assertNotIn("Archive body", receiving)
        self.assertIn("Use list_personal_file_archives to see your archive entries", departing)

    async def test_dissolution_archives_all_libraries_and_preserves_only_existing_read_authority(self):
        manager = self.manager
        team = self.team()
        external = manager.create_agent_team(self.root)
        primary = team.doc_library
        secondary = await manager._library_service.create_team_library(team, "Review files", "", True)
        outsider = external.members[0]
        primary.write_file("Draft.md", "final team document")
        secondary.write_file("Notes.md", "accepted notes")
        (Path(secondary.root_dir) / "Empty").mkdir()
        await manager._library_service.change_permission(team, secondary.lib_id, "/", external.team_id, "WRITE")
        await manager._library_service.change_permission(team, primary.lib_id, "/Draft.md", external.team_id, "READ")
        await manager.create_library_link(team.team_id, primary.lib_id, "Shared/Notes.md", secondary.lib_id, "Notes.md")

        await manager.close_team_conversation(team.team_id)
        self.assertTrue(all(lib.lifecycle_state == "archived" for lib in (primary, secondary)))
        self.assertNotIn(secondary, manager._library_service.public_libraries())
        self.assertEqual(manager.library_permissions[secondary.lib_id]["/"][external.team_id], "READ")
        self.assertEqual(await manager.list_library_contents(external.team_id, secondary.lib_id), [
            "[DIR] /Empty", "[FILE] /Notes.md",
        ])
        with self.assertRaises(PermissionError):
            await manager.write_library_file(external.team_id, secondary.lib_id, "Notes.md", "overwrite")
        with self.assertRaises(PermissionError):
            primary.delete_file("Draft.md")
        self.assertEqual({entry["lib_id"] for entry in manager.list_personal_file_archives(actor=self.other)},
                         {primary.lib_id, secondary.lib_id})
        self.assertEqual(manager.list_personal_file_archives(actor=outsider), [])
        with self.assertRaises(PermissionError):
            await manager.read_archived_library_file(secondary.lib_id, "Notes.md", actor=outsider)

        member_id = self.other.agent_id
        manager.config.expose_dissolved_team_archives_to_members = False
        await manager.save_state()
        await manager.load_state(self.path)
        member = manager._agents_by_id[member_id]
        manager.register_token_counter("fixture", len)
        self.assertEqual(await manager.list_archived_library_files(secondary.lib_id, actor=member), [
            "[DIR] /Empty", "[FILE] /Notes.md",
        ])
        read = await manager.read_archived_library_file(primary.lib_id, "Shared/Notes.md", actor=member)
        self.assertEqual(read.content, "accepted notes")
        external_notice, = [event for event in manager._memory.events.values()
                            if event.agent_id == outsider.agent_id and event.payload.get("reason") == "library_archived"]
        self.assertEqual(set(external_notice.payload["external_library_access"][external.team_id]),
                         {primary.lib_id, secondary.lib_id})

    async def test_disabled_member_entries_stay_absent_and_rejection_releases_archive_fence(self):
        manager = self.manager
        team = self.team()
        library = team.doc_library
        manager.config.expose_dissolved_team_archives_to_members = False
        with patch.object(manager._records, "commit", side_effect=StatePersistenceError("Rejected archive")):
            with self.assertRaisesRegex(StatePersistenceError, "Rejected archive"):
                await manager.close_team_conversation(team.team_id)
        library.write_file("draft.txt", "still active")
        self.assertEqual(library.lifecycle_state, "active")
        self.assertIn(self.other, team.members)
        self.assertEqual(manager.list_personal_file_archives(actor=self.other), [])

        await manager.close_team_conversation(team.team_id)
        manager.config.expose_dissolved_team_archives_to_members = True
        self.assertEqual(manager.list_personal_file_archives(actor=self.other), [])
        with self.assertRaises(PermissionError):
            await manager.list_archived_library_files(library.lib_id, actor=self.other)

    async def test_virtual_directory_requires_a_visible_descendant(self):
        manager = self.manager
        team = self.team()
        other_team = manager.create_agent_team(self.root)
        source = team.doc_library
        target = await manager._library_service.create_team_library(team, "Targets", "", False)
        target.write_file("note.md", "target")
        (Path(source.root_dir) / "Empty").mkdir()
        await manager.create_library_link(team.team_id, source.lib_id, "Virtual/Nested/link.md", target.lib_id, "note.md")
        await manager._library_service.change_permission(team, source.lib_id, "/", other_team.team_id, "READ")
        self.assertEqual(await manager.list_library_contents(other_team.team_id, source.lib_id), ["[DIR] /Empty"])
        self.assertEqual(await manager.list_library_contents(other_team.team_id, source.lib_id, "Virtual"), [])
        await manager._library_service.change_permission(team, target.lib_id, "/note.md", other_team.team_id, "READ")
        self.assertEqual(await manager.list_library_contents(other_team.team_id, source.lib_id), [
            "[DIR] /Empty", "[DIR] /Virtual",
        ])
        self.assertEqual(await manager.list_library_contents(other_team.team_id, source.lib_id, "Virtual"), [
            "[DIR] /Virtual/Nested",
        ])
        await manager._library_service.change_permission(team, target.lib_id, "/note.md", other_team.team_id, None)
        self.assertEqual(await manager.list_library_contents(other_team.team_id, source.lib_id), ["[DIR] /Empty"])

    async def test_background_archive_read_preserves_its_personal_source_under_strict_access(self):
        manager = self.manager
        manager.config.executions.retain_results_after_source_revocation = False
        manager.register_token_counter("fixture", len)
        team = self.team()
        library = team.doc_library
        library.write_file("record.txt", "historical team record")
        await manager.close_team_conversation(team.team_id)
        task = await manager.start_background_task("read_archived_library_file",
            {"lib_id": library.lib_id, "path": "record.txt"}, actor=self.other)
        await asyncio.wait_for(manager._executions.jobs[task.execution_id].finished.wait(), 5)
        view = manager.inspect_background_task(task.execution_id, actor=self.other)
        self.assertEqual(view.execution_state, "completed")
        self.assertTrue(view.result_available)
        source, = manager._records.index[("executions", (task.execution_id,))].values["source_references"]
        self.assertEqual((source["kind"], source["lib_id"]), ("archive_library", library.lib_id))
        result = await manager.read_background_task_result(task.execution_id, actor=self.other)
        self.assertIn("historical team record", result.content)
