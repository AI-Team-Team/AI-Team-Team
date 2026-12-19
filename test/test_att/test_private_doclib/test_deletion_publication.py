"""Permanent deletion settles the identity and private directory against its own receipt."""

import asyncio
import sqlite3
import threading
import uuid
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from ai_team_team import Agent
from ai_team_team.core.formation import LateJoinPolicy, TeamFormationDraftCandidate, UnanimousAcceptanceAction
from ai_team_team.database.persistence.publication import PublicationJournal

from ._support import PrivateAgentDocLibTestCase


class DeletionPublicationTests(PrivateAgentDocLibTestCase):
    async def prepare_deletion(self):
        self.manager.db_path = str(Path(self.temp_dir) / "deletion.sqlite")
        agent = self.manager.register_agent(Agent("Unused", "Temporary", self.client))
        library = self.manager.libraries[agent.private_doc_library_id]
        library.write_file("notes.txt", "Test fixture")
        await self.manager.save_state()
        return agent, library

    def saved_agent(self, agent_id):
        with closing(sqlite3.connect(self.manager.db_path)) as database:
            return database.execute("SELECT agent_id FROM agents WHERE agent_id=?", (agent_id,)).fetchone()

    async def test_delete_commits_independently_of_autosave_suppression(self):
        agent, library = await self.prepare_deletion()
        async with self.manager.suppress_auto_save():
            other = self.manager.register_agent(Agent("Buffered", "Temporary", self.client))
            await self.manager.retire_agent(agent.agent_id, "delete", confirm_delete=True)
            self.assertIsNone(self.saved_agent(agent.agent_id))
            self.assertIsNone(self.saved_agent(other.agent_id))
            self.assertEqual(agent.lifecycle_state, "deleted")
            self.assertFalse(Path(library.root_dir).exists())
        await self.manager.flush_state()
        self.assertIsNotNone(self.saved_agent(other.agent_id))

    async def test_deletion_reserves_creator_and_membership_before_the_receipt(self):
        agent, _library = await self.prepare_deletion()
        entered, release = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()
        prepare = PublicationJournal.prepare

        def hold_preparation(journal, libraries, old_libraries):
            prepared = prepare(journal, libraries, old_libraries)
            loop.call_soon_threadsafe(entered.set)
            if not release.wait(10):
                raise TimeoutError("Test did not release deletion preparation.")
            return prepared

        with patch.object(PublicationJournal, "prepare", hold_preparation):
            task = asyncio.create_task(self.manager.retire_agent(agent.agent_id, "delete", confirm_delete=True))
            try:
                await asyncio.wait_for(entered.wait(), 10)
                self.assertIsNotNone(self.saved_agent(agent.agent_id))
                with self.assertRaises(ValueError):
                    self.manager.create_agent_team(agent, parent=self.root)
                with self.assertRaises(ValueError):
                    self.manager.bootstrap_agent_team(self.root, existing_members=[agent])
                self.assertFalse(self.manager.teams)
            finally:
                release.set()
                await task
        self.assertIsNone(self.saved_agent(agent.agent_id))
        await self.manager.flush_state()

    async def test_cancellation_after_acceptance_does_not_abandon_file_cleanup(self):
        agent, library = await self.prepare_deletion()
        entered, release = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()
        finish = PublicationJournal.finish

        def hold_cleanup(journal):
            loop.call_soon_threadsafe(entered.set)
            if not release.wait(10):
                raise TimeoutError("Test did not release deletion cleanup.")
            finish(journal)

        with patch.object(PublicationJournal, "finish", hold_cleanup):
            task = asyncio.create_task(self.manager.retire_agent(agent.agent_id, "delete", confirm_delete=True))
            try:
                await asyncio.wait_for(entered.wait(), 10)
                self.assertIsNone(self.saved_agent(agent.agent_id))
                with self.assertRaisesRegex(ValueError, "unsettled lifecycle"):
                    self.manager.register_agent(Agent("Replacement", "Analyst", self.client, agent_id=agent.agent_id))
                task.cancel()
                await asyncio.sleep(0)
                task.cancel()
                await asyncio.sleep(0)
                self.assertFalse(task.done())
            finally:
                release.set()
                result, = await asyncio.gather(task, return_exceptions=True)
        self.assertIsInstance(result, asyncio.CancelledError)
        self.assertEqual(agent.lifecycle_state, "deleted")
        self.assertIsNone(agent.llm_client)
        self.assertFalse(Path(library.root_dir).exists())
        self.assertFalse(list(Path(library.root_dir).parent.glob(f".{library.lib_id}-publication-*")))

    async def test_load_resolves_deletion_journal_by_its_receipt(self):
        agent, library = await self.prepare_deletion()
        root = Path(library.root_dir).parent
        journal = PublicationJournal(root, uuid.uuid4().hex, deleted_agent_id=agent.agent_id)
        journal.database_path = self.manager.db_path
        try:
            journal.prepare({}, {library.lib_id: library})
            journal.publish({})
        finally:
            journal.release()
        await self.manager.load_state(self.manager.db_path)
        self.assertEqual(self.manager.libraries[library.lib_id].read_text("notes.txt"), "Test fixture")

        with patch.object(PublicationJournal, "publish", side_effect=OSError("Cleanup interrupted")):
            with self.assertRaisesRegex(OSError, "Cleanup interrupted"):
                await self.manager.retire_agent(agent.agent_id, "delete", confirm_delete=True)
        self.assertIsNone(self.saved_agent(agent.agent_id))
        self.assertTrue((root / ".att-publication.json").exists())
        self.assertTrue(Path(library.root_dir).exists())
        with self.assertRaisesRegex(ValueError, "unsettled lifecycle"):
            self.manager.register_agent(Agent("Replacement", "Analyst", self.client, agent_id=agent.agent_id))
        await self.manager.load_state(self.manager.db_path)
        self.assertNotIn(agent.agent_id, self.manager._agents_by_id)
        self.assertFalse(Path(library.root_dir).exists())
        self.assertFalse((root / ".att-publication.json").exists())
        self.assertFalse(list(root.glob(f".{library.lib_id}-publication-*")))

    async def test_identity_remains_reserved_if_clearing_the_checkpoint_intent_fails(self):
        agent, library = await self.prepare_deletion()
        with patch.object(self.manager._persistence, "clear_agent_deletion_intent", side_effect=OSError("Intent clear interrupted")):
            with self.assertRaisesRegex(OSError, "Intent clear interrupted"):
                await self.manager.retire_agent(agent.agent_id, "delete", confirm_delete=True)
        self.assertIsNone(self.saved_agent(agent.agent_id))
        self.assertFalse(Path(library.root_dir).exists())
        with self.assertRaisesRegex(ValueError, "unsettled lifecycle"):
            self.manager.register_agent(Agent("Replacement", "Analyst", self.client, agent_id=agent.agent_id))
        await self.manager.load_state(self.manager.db_path)
        self.assertNotIn(agent.agent_id, self.manager._agents_by_id)
        self.assertFalse(self.manager._agent_registry.is_deleting(agent.agent_id))

    async def test_formation_parent_reference_is_rejected_before_file_staging(self):
        agent, library = await self.prepare_deletion()
        candidate = TeamFormationDraftCandidate(
            team_purpose="Review a proposal", member_count=3, initiator_joins=True,
            member_configs={"Reviewer": {"model": "default"}, "Editor": {"model": "default"}},
            preset_name="custom", system_instructions="", is_public_visible=False,
            unanimous_acceptance_action=UnanimousAcceptanceAction.REQUIRE_CONFIRMATION,
            late_join_policy=LateJoinPolicy.DISABLED,
        )
        draft = await self.manager.prepare_team_formation_draft(
            actor=self.root, objective="Prepare a draft", candidate=candidate, parent=agent,
        )
        with self.assertRaisesRegex(ValueError, draft.draft_id):
            await self.manager.retire_agent(agent.agent_id, "delete", confirm_delete=True)
        await self.manager.save_state()
        self.assertIsNotNone(self.saved_agent(agent.agent_id))
        self.assertEqual(library.read_text("notes.txt"), "Test fixture")

    async def test_pending_migration_target_cannot_be_deleted(self):
        agent, library = await self.prepare_deletion()
        team = self.manager.create_agent_team(self.root, parent=self.root)
        with patch.object(self.manager._migration, "schedule"):
            request = await self.manager.negotiate_and_execute_migration(team, agent, "Request a new parent.")
        self.assertEqual(request.status, "PENDING")
        with self.assertRaisesRegex(ValueError, request.request_id):
            await self.manager.retire_agent(agent.agent_id, "delete", confirm_delete=True)
        await self.manager.flush_state()
        self.assertIsNotNone(self.saved_agent(agent.agent_id))
        self.assertEqual(library.read_text("notes.txt"), "Test fixture")
