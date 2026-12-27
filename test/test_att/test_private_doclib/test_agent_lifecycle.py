from test.test_att.test_private_doclib._support import (
    ATTConfig,
    ATTManager,
    Agent,
    DummyClient,
    PrivateAgentDocLibTestCase,
    SequenceClient,
    StateRestoreError,
    asyncio,
    os,
    sqlite3,
)
from test.personal_activity import interact_and_idle

from test.text_replies import answer_reply, tool_reply


class TestPrivateAgentDocLib(PrivateAgentDocLibTestCase):
    async def test_archive_retain_reactivate_and_delete(self):
        with self.assertRaises(ValueError):
            await self.manager.retire_agent(self.root.agent_id)

        member = Agent("StillMember", "Member", self.client)
        self.manager.register_agent(member)
        self.manager.bootstrap_agent_team(
            self.root, parent=self.root,
            member_configs={
                "PeerE": {"model": "default"},
                "PeerF": {"model": "default"},
            },
            existing_members=[member],
        )
        with self.assertRaises(ValueError):
            await self.manager.retire_agent(member.agent_id)

        creator = Agent("Creator", "Lead", self.client)
        self.manager.register_agent(creator)
        self.manager.create_agent_team(creator, parent=creator)
        await self.manager.retire_agent(creator.agent_id)
        self.assertEqual(creator.lifecycle_state, "archived")
        await self.manager.reactivate_agent(creator.agent_id, "default")

        busy = Agent("Busy", "Worker", self.client)
        self.manager.register_agent(busy)
        async with busy.lock:
            with self.assertRaises(ValueError):
                await self.manager.retire_agent(busy.agent_id)

        archived = Agent("Archived", "Researcher", self.client)
        self.manager.register_agent(archived)
        archived_lib = self.manager.libraries[
            archived.private_doc_library_id
        ]
        tokens = self._activate(archived)
        try:
            await self.manager.write_private_file("memory.txt", "remember me")
        finally:
            self._deactivate(tokens)

        await self.manager.retire_agent(archived.agent_id, "archive")
        self.assertNotIn(archived.name, self.manager.agents)
        self.assertEqual(archived.lifecycle_state, "archived")
        with self.assertRaises(PermissionError):
            archived_lib.write_file("blocked.txt", "blocked")
        with self.assertRaises(PermissionError):
            archived_lib.write_file_atomic("blocked.txt", "blocked")
        with self.assertRaises(PermissionError):
            archived_lib.move_file("memory.txt", "moved.txt")
        with self.assertRaises(PermissionError):
            archived_lib.replace_all_files({"replacement.txt": "blocked"})
        await self.manager.reactivate_agent(archived.agent_id, "default")
        self.assertIs(self.manager.agents[archived.name], archived)
        self.assertIn("remember me", archived_lib.read_file("memory.txt"))

        retained = Agent("Retained", "Researcher", self.client)
        self.manager.register_agent(retained)
        await self.manager.retire_agent(retained.agent_id, "retain")
        self.assertEqual(retained.lifecycle_state, "retained")
        self.manager.libraries[retained.private_doc_library_id].write_file(
            "host-note.txt", "trusted host"
        )
        await self.manager.reactivate_agent(retained.agent_id, "default")

        doomed = Agent("Doomed", "Temporary", self.client)
        self.manager.register_agent(doomed)
        doomed_id = doomed.agent_id
        doomed_lib_id = doomed.private_doc_library_id
        doomed_root = self.manager.libraries[doomed_lib_id].root_dir
        with self.assertRaises(ValueError):
            await self.manager.retire_agent(doomed_id, "delete")
        await self.manager.retire_agent(
            doomed_id, "delete", confirm_delete=True
        )
        self.assertNotIn(doomed_id, self.manager._agents_by_id)
        self.assertNotIn(doomed_lib_id, self.manager.libraries)
        self.assertFalse(os.path.exists(doomed_root))

        unbound = Agent("Unbound", "Temporary", DummyClient())
        self.manager.register_agent(unbound)
        await self.manager.retire_agent(
            unbound.agent_id, "delete", confirm_delete=True
        )
        self.assertEqual(unbound.lifecycle_state, "deleted")

    async def test_lifecycle_operations_are_serialized_per_agent(self):
        agent = Agent("Lifecycle", "Researcher", self.client)
        self.manager.register_agent(agent)
        retire_results = await asyncio.gather(
            self.manager.retire_agent(agent.agent_id, "archive"),
            self.manager.retire_agent(agent.agent_id, "archive"),
            return_exceptions=True,
        )
        self.assertEqual(sum(result is None for result in retire_results), 1)
        self.assertEqual(
            sum(isinstance(result, ValueError) for result in retire_results),
            1,
        )

        reactivate_results = await asyncio.gather(
            self.manager.reactivate_agent(agent.agent_id, "default"),
            self.manager.reactivate_agent(agent.agent_id, "default"),
            return_exceptions=True,
        )
        self.assertEqual(sum(result is agent for result in reactivate_results), 1)
        self.assertEqual(
            sum(
                isinstance(result, ValueError)
                for result in reactivate_results
            ),
            1,
        )

    async def test_active_invocation_cannot_race_retirement(self):
        started = asyncio.Event()
        release = asyncio.Event()

        class BlockingClient:
            calls = 0

            async def generate(self, prompt, **kwargs):
                started.set()
                await release.wait()
                self.calls += 1
                return answer_reply('complete') if self.calls == 1 else tool_reply('set_activity_intent', intent={'kind': 'idle'})

        blocking_client = BlockingClient()
        self.manager.register_llm_client("blocking", blocking_client)
        worker = Agent("Blocking", "Worker", blocking_client)
        self.manager.register_agent(worker)
        team = self.manager.create_agent_team(self.root, parent=self.root)
        state_path = os.path.join(self.temp_dir, "active-invocation.db")
        self.manager.db_path = state_path
        await self.manager.save_state()
        task = asyncio.create_task(interact_and_idle(self.manager, worker, "Work."))
        await started.wait()
        with self.assertRaisesRegex(ValueError, "active model invocation"):
            await self.manager.retire_agent(worker.agent_id, "archive")
        with self.assertRaisesRegex(StateRestoreError, "personal activity"):
            await self.manager.load_state(state_path)
        release.set()
        self.assertEqual((await task).answer, "complete")
        await self.manager.retire_agent(worker.agent_id, "archive")

    async def test_delete_revalidates_membership_after_preflush(self):
        agent = Agent("DeleteRace", "Temporary", self.client)
        self.manager.register_agent(agent)
        started = asyncio.Event()
        release = asyncio.Event()
        original_flush = self.manager.flush_state

        async def delayed_flush():
            started.set()
            await release.wait()
            await original_flush()

        self.manager.flush_state = delayed_flush
        deletion = asyncio.create_task(
            self.manager.retire_agent(
                agent.agent_id, "delete", confirm_delete=True
            )
        )
        await started.wait()
        team = self.manager.bootstrap_agent_team(
            self.root, parent=self.root,
            member_configs={
                "PeerD1": {"model": "default"},
                "PeerD2": {"model": "default"},
            },
            existing_member_ids=[agent.agent_id],
        )
        release.set()
        with self.assertRaisesRegex(ValueError, "still belongs"):
            await deletion
        self.assertIs(self.manager._agents_by_id[agent.agent_id], agent)
        self.assertIn(agent, team.members)
        self.assertIn(agent.private_doc_library_id, self.manager.libraries)
