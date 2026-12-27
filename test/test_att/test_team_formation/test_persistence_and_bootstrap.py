import asyncio
from contextlib import closing
import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from test.governance_client import approve_pending_business, settle_governance_activity
from test.personal_activity import probe_in_activity

from ai_team_team import (
    ATTConfig,
    ATTManager,
    Agent,
    StateRestoreError,
    TeamFormationDraftCandidate,
    TeamFormationRevisionPatch,
)

from test.text_replies import answer_reply, tool_reply


class EchoClient:
    async def generate(self, prompt, require_json=False, **kwargs):
        if getattr(self, "responses", None):
            return self.responses.pop(0)
        if require_json:
            return '{"is_healthy":true,"reason":"Synthetic audit."}'
        if "Activity continues by default." in (kwargs.get("system_instruction") or ""):
            return tool_reply('set_activity_intent', intent={'kind': 'idle'})
        return answer_reply('completed')

    def supports_native_tool_calling(self):
        return False


class TestFormationPersistenceAndBootstrap(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="att-formation-state-")
        self.db_path = os.path.join(self.tmpdir, "state.db")
        self.client = EchoClient()
        self.root = Agent("Root", "Architect", self.client)
        self.manager = ATTManager(
            self.root,
            ATTConfig(workspace_root=self.tmpdir),
            db_path=self.db_path,
            persistence_mode=("durable" if (self.db_path) else "volatile"),
        )
        self.manager.register_llm_client("echo", self.client)

    async def asyncTearDown(self):
        if not self.manager._closed:
            await self.manager.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def test_retrying_creation_preserves_abandoned_formation_history(self):
        manager = self.manager
        invitee = manager.register_agent(Agent("Invitee", "Reader", self.client))
        reason = "The initiating Agent changed its plan."
        with patch.object(manager._activity, "schedule_notice"):
            request = await manager.create_agent_team_async(
                self.root,
                existing_members=[invitee],
                member_configs={role: {"model": "echo"} for role in ("One", "Two")},
            )
            await manager.abandon_team_formation(
                request.request_id, actor=self.root, proposal_revision=request.proposal_revision, reason=reason,
            )
        abandoned = manager.get_team_formation(request.request_id)
        self.assertEqual(abandoned.decision_reason, reason)
        self.assertIsNotNone(abandoned.resolved_at)

        with self.assertRaisesRegex(ValueError, "An abandoned formation cannot be created"):
            await manager.create_team_from_formation(
                request.request_id, actor=self.root, proposal_revision=request.proposal_revision,
            )
        with self.subTest(source="live"):
            self.assertEqual(manager.get_team_formation(request.request_id), abandoned)

        await manager.close()
        async with ATTManager(
            Agent("Temporary", "Temporary", self.client),
            ATTConfig(workspace_root=self.tmpdir),
            persistence_mode="volatile",
        ) as restored:
            restored.register_llm_client("echo", self.client)
            await restored.load_state(self.db_path)
            with self.subTest(source="restored"):
                self.assertEqual(restored.get_team_formation(request.request_id), abandoned)

    async def test_historical_formation_aliases_restore_without_the_old_client(self):
        obsolete = EchoClient()
        self.manager.register_llm_client("obsolete", obsolete)
        invitee = self.manager.register_agent(Agent("Invitee", "Reader", self.client))
        old_configs = {role: {"model": "obsolete"} for role in ("One", "Two")}
        with patch.object(self.manager._activity, "schedule_notice"):
            abandoned = await self.manager.create_agent_team_async(self.root, existing_members=[invitee], member_configs=old_configs)
            revised = await self.manager.create_agent_team_async(self.root, existing_members=[invitee], member_configs=old_configs)
            await self.manager.abandon_team_formation(abandoned.request_id, actor=self.root, proposal_revision=1)
            await self.manager.revise_team_formation(revised.request_id, actor=self.root, base_revision=1,
                changes=TeamFormationRevisionPatch(member_configs={role: {"model": "echo"} for role in old_configs}))
        await self.manager.save_state()
        await self.manager.close()
        restored = ATTManager(Agent("Temporary", "Temporary", self.client), ATTConfig(workspace_root=self.tmpdir),
            persistence_mode="volatile")
        restored.register_llm_client("echo", self.client)
        async with restored:
            await restored.load_state(self.db_path)
            self.assertEqual(restored.get_team_formation(abandoned.request_id).status.value, "abandoned")
            history = restored.list_team_formation_revisions(revised.request_id)
            self.assertEqual(history[0].proposal_snapshot["member_configs"], old_configs)
            self.assertEqual(history[1].proposal_snapshot["member_configs"]["One"]["model"], "echo")

    async def test_live_proposal_requires_an_actual_binding_at_admission_and_restore(self):
        manager = self.manager
        manager.register_model("generated", {})
        invitee = manager.register_agent(Agent("Invitee", "Reader", self.client))
        options = {"existing_members": [invitee], "member_configs": {role: {"model": "generated"} for role in ("One", "Two")}}
        with self.assertRaisesRegex(ValueError, "no usable runtime binding: generated"):
            await manager.create_agent_team_async(self.root, **options)
        self.assertFalse(manager._formations.requests)

        async def generator(*_args, **_kwargs):
            return tool_reply('set_activity_intent', intent={'kind': 'idle'})

        manager.register_generator_handler(generator)
        with patch.object(manager._activity, "schedule_notice"):
            request = await manager.create_agent_team_async(self.root, **options)
        await manager.save_state()
        await manager.close()
        restored = ATTManager(Agent("Temporary", "Temporary", self.client), ATTConfig(workspace_root=self.tmpdir),
            persistence_mode="volatile")
        restored.register_llm_client("echo", self.client)
        async with restored:
            with self.assertRaisesRegex(StateRestoreError, "unavailable model aliases: generated"):
                await restored.load_state(self.db_path)
            self.assertFalse(restored._formations.requests)
            restored.register_generator_handler(generator)
            await restored.load_state(self.db_path)
            self.assertEqual(restored.get_team_formation(request.request_id), request)

    async def test_dead_initiators_proposal_and_ready_candidate_restore_without_old_providers(self):
        manager = self.manager
        initiator = manager.register_agent(Agent("Initiator", "Architect", self.client))
        invitee = manager.register_agent(Agent("Invitee", "Reader", self.client))
        manager.register_llm_client("proposal-only", EchoClient())
        manager.register_llm_client("candidate-only", EchoClient())
        with patch.object(manager._activity, "schedule_notice"):
            request = await manager.create_agent_team_async(initiator, existing_members=[invitee],
                member_configs={role: {"model": "proposal-only"} for role in ("One", "Two")})
            draft = await manager.prepare_team_formation_draft(actor=initiator, request_id=request.request_id,
                objective="Keep the exact proposed work as evidence.",
                candidate=TeamFormationDraftCandidate.model_validate_json(json.dumps({
                    "member_count": 3, "preset_name": "custom", "system_instructions": "", "team_purpose": "Review",
                    "member_configs": {role: {"model": "candidate-only"} for role in ("One", "Two")},
                    "existing_member_ids": [invitee.agent_id], "is_public_visible": False, "initiator_joins": False,
                    "unanimous_acceptance_action": "require_confirmation", "late_join_policy": "disabled",
                })))
            await manager.retire_agent(initiator.agent_id, policy="archive")
            archived_path = os.path.join(self.tmpdir, "archived.db")
            await manager.save_state(archived_path)
            await manager.mark_agent_dead(initiator.agent_id, confirm=True)
        await manager.close()

        restored = ATTManager(Agent("Temporary", "Temporary", self.client), ATTConfig(workspace_root=self.tmpdir),
            persistence_mode="volatile")
        restored.register_llm_client("echo", self.client)
        async with restored:
            with self.assertRaisesRegex(StateRestoreError, "unavailable model aliases: proposal-only"):
                await restored.load_state(archived_path)
            await restored.load_state(self.db_path)
            self.assertEqual(restored._agents_by_id[initiator.agent_id].lifecycle_state, "dead")
            self.assertEqual(restored.get_team_formation(request.request_id), request)
            self.assertEqual(restored._formations.drafts[draft.draft_id], draft)
            self.assertEqual(restored.list_team_formation_revisions(request.request_id)[0].revision_fingerprint,
                             request.revision_fingerprint)

    async def test_falsey_callable_binds_proposed_and_restored_members(self):
        class Generator:
            def __bool__(self):
                return False

            async def __call__(self, *, model_name, **kwargs):
                return f"Generated by {model_name}."

        manager = self.manager
        generator = Generator()
        manager.register_generator_handler(generator)
        manager.register_model("wrapped", {})
        invitee = manager.register_agent(Agent("Invitee", "Reader", self.client))
        with patch.object(manager._activity, "schedule_notice"):
            request = await manager.create_agent_team_async(self.root, existing_members=[invitee],
                member_configs={role: {"model": "wrapped"} for role in ("One", "Two")})
            await manager.respond_team_invitation(request.request_id, actor=invitee, proposal_revision=1, attitude="accepted")
            self.assertTrue(manager.inspect_team_formation(request.request_id, actor=self.root).summary.can_create)
            created = await manager.create_team_from_formation(request.request_id, actor=self.root, proposal_revision=1)
            await manager.load_state(self.db_path)
        new_members = [agent for agent in manager.teams[created.team_id].members if agent.agent_id != invitee.agent_id]
        self.assertEqual(len(new_members), 2)
        for agent in new_members:
            self.assertEqual(manager.resolve_model_alias(agent.llm_client), "wrapped")
            self.assertIs(agent.llm_client.handler, generator)
            self.assertEqual((await agent.llm_client.generate("Ready?")).text, "Generated by wrapped.")

    async def test_formation_authority_loss_releases_draft_and_proposal_binding_requirements(self):
        manager = self.manager
        agent_parent, invitee = [manager.register_agent(Agent(name, "Researcher", self.client))
                                 for name in ("Parent", "Invitee")]
        manager.register_llm_client("proposal-only", EchoClient())
        manager.register_llm_client("candidate-only", EchoClient())
        team_parent = manager.create_agent_team(self.root)
        other_team = manager.create_agent_team(self.root)
        options = {"existing_members": [invitee],
                   "member_configs": {role: {"model": "proposal-only"} for role in ("One", "Two")}}
        with patch.object(manager._activity, "schedule_notice"):
            with_agent_parent = await manager.create_agent_team_async(self.root, parent=agent_parent, **options)
            with_team_parent = await manager.create_agent_team_async(other_team, parent=team_parent,
                initiating_agent=other_team.members[0], **options)
            with_team_creator = await manager.create_agent_team_async(team_parent, initiating_agent=team_parent.members[0], **options)
            draft = await manager.prepare_team_formation_draft(actor=self.root, request_id=with_agent_parent.request_id,
                objective="Retain the proposed revision.", candidate=TeamFormationDraftCandidate.model_validate_json(json.dumps({
                    "member_count": 3, "preset_name": "custom", "system_instructions": "", "team_purpose": "Review",
                    "member_configs": {role: {"model": "candidate-only"} for role in ("One", "Two")},
                    "existing_member_ids": [invitee.agent_id], "is_public_visible": False, "initiator_joins": False,
                    "unanimous_acceptance_action": "require_confirmation", "late_join_policy": "disabled",
                })))
            await manager.close_team_conversation(team_parent.team_id)
            await manager.retire_agent(agent_parent.agent_id, policy="archive")
            archived = os.path.join(self.tmpdir, "archived-parent.db")
            await manager.save_state(archived)
            await manager.mark_agent_dead(agent_parent.agent_id, confirm=True)
        await manager.close()

        restored = ATTManager(Agent("Temporary", "Temporary", self.client), ATTConfig(workspace_root=self.tmpdir),
            persistence_mode="volatile")
        restored.register_llm_client("echo", self.client)
        async with restored:
            with self.assertRaisesRegex(StateRestoreError, "unavailable model aliases: proposal-only"):
                await restored.load_state(archived)
            await restored.load_state(self.db_path)
            for request in (with_agent_parent, with_team_parent, with_team_creator):
                self.assertEqual(restored.get_team_formation(request.request_id), request)
                initiator = restored._agents_by_id[request.initiator_agent_id]
                self.assertEqual(initiator.lifecycle_state, "active")
                summary = restored.inspect_team_formation(request.request_id, actor=initiator).summary
                self.assertFalse(summary.can_create)
            self.assertEqual(restored._formations.drafts[draft.draft_id], draft)

    async def test_request_attitudes_and_agent_inboxes_restore(self):
        first = Agent("First", "Researcher", self.client)
        second = Agent("Second", "Reviewer", self.client)
        self.manager.register_agent(first)
        self.manager.register_agent(second)
        request = self.manager.create_agent_team(
            self.root, parent=self.root,
            member_configs={"NewMember": {"model": "echo"}},
            existing_members=[first, second],
            late_join_policy="open",
        )
        await self.manager.respond_team_invitation(
            request.request_id,
            proposal_revision=request.proposal_revision,
            actor=first,
            attitude="accepted",
        )
        await self.manager.save_state()
        await self.manager.close()

        restored = ATTManager(
            Agent("Temporary", "Temporary", self.client),
            ATTConfig(workspace_root=self.tmpdir),
            persistence_mode="volatile",
        )
        restored.register_llm_client("echo", self.client)
        try:
            await restored.load_state(self.db_path)
            loaded = restored.get_team_formation(request.request_id)
            self.assertEqual(loaded.status.value, "collecting_responses")
            self.assertEqual(
                restored.get_team_formation_invitation(
                    request.request_id,
                    first.agent_id,
                ).attitude.value,
                "accepted",
            )
            self.assertTrue(restored.list_agent_inbox(first.agent_id))
            self.assertTrue(restored.list_agent_inbox(second.agent_id))
        finally:
            await restored.close()

    async def test_restore_rejects_active_detached_formation_work(self):
        await self.manager.save_state()
        blocker = asyncio.Event()
        task = asyncio.create_task(blocker.wait())
        self.manager._formations.tasks.add(task)
        try:
            with self.assertRaisesRegex(
                StateRestoreError,
                "detached team-formation work",
            ):
                await self.manager.load_state(self.db_path)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self.manager._formations.tasks.discard(task)

    async def test_explicit_empty_optional_maps_preserve_their_restore_fingerprint(self):
        invitees = [
            Agent(f"EmptyMapInvitee{index}", "Researcher", self.client)
            for index in range(3)
        ]
        for invitee in invitees:
            self.manager.register_agent(invitee)
        request = self.manager.create_agent_team(
            self.root, parent=self.root,
            existing_members=invitees,
            member_configs={},
            roles_and_models={},
            initial_docs={},
        )
        await self.manager.save_state()
        await self.manager.close()

        restored = ATTManager(
            Agent("Temporary", "Temporary", self.client),
            ATTConfig(workspace_root=self.tmpdir),
            persistence_mode="volatile",
        )
        restored.register_llm_client("echo", self.client)
        try:
            await restored.load_state(self.db_path)
            loaded = restored.get_team_formation(request.request_id)
            self.assertEqual(loaded.member_configs, {})
            self.assertEqual(loaded.roles_and_models, {})
            self.assertEqual(loaded.initial_docs, {})
        finally:
            await restored.close()

    async def test_revision_and_explicit_decision_histories_restore(self):
        invitees = [
            Agent(f"HistoryInvitee{index}", "Researcher", self.client)
            for index in range(2)
        ]
        for invitee in invitees:
            self.manager.register_agent(invitee)
        request = self.manager.create_agent_team(
            self.root, parent=self.root,
            member_configs={"NewMember": {"model": "echo"}},
            existing_members=invitees,
            team_purpose="Initial purpose",
        )
        await self.manager.respond_team_invitation(
            request.request_id,
            proposal_revision=1,
            actor=invitees[0],
            attitude="accepted",
        )
        await self.manager.revise_team_formation(
            request.request_id,
            actor=self.root,
            base_revision=1,
            changes=TeamFormationRevisionPatch(team_purpose="Revised purpose"),
        )
        await self.manager.respond_team_invitation(
            request.request_id,
            proposal_revision=2,
            actor=invitees[0],
            attitude=None,
        )
        await self.manager.save_state()
        await self.manager.close()

        restored = ATTManager(
            Agent("Temporary", "Temporary", self.client),
            ATTConfig(workspace_root=self.tmpdir),
            persistence_mode="volatile",
        )
        restored.register_llm_client("echo", self.client)
        try:
            await restored.load_state(self.db_path)
            loaded = restored.get_team_formation(request.request_id)
            self.assertEqual(loaded.proposal_revision, 2)
            self.assertEqual(loaded.team_purpose, "Revised purpose")
            revisions = restored.list_team_formation_revisions(request.request_id)
            self.assertEqual([item.proposal_revision for item in revisions], [1, 2])
            decisions = restored.list_team_formation_decisions(request.request_id)
            self.assertEqual(
                [(item.proposal_revision, item.attitude.value) for item in decisions],
                [(1, "accepted"), (2, "no_response")],
            )
        finally:
            await restored.close()

    async def test_incremental_revision_removes_obsolete_invitation_rows(self):
        invitees = [
            Agent(f"RemovedInvitee{index}", "Researcher", self.client)
            for index in range(2)
        ]
        for invitee in invitees:
            self.manager.register_agent(invitee)
        request = self.manager.create_agent_team(
            self.root, parent=self.root,
            member_configs={
                "NewAnalyst": {"model": "echo"},
                "NewReviewer": {"model": "echo"},
            },
            existing_members=invitees,
        )
        await self.manager.flush_state()

        await self.manager.revise_team_formation(
            request.request_id,
            actor=self.root,
            base_revision=request.proposal_revision,
            changes=TeamFormationRevisionPatch(
                existing_member_ids=[invitees[0].agent_id]
            ),
        )
        await self.manager.flush_state()

        with closing(sqlite3.connect(self.db_path)) as connection:
            rows = connection.execute(
                "SELECT agent_id FROM team_formation_invitations "
                "WHERE request_id = ? ORDER BY agent_id",
                (request.request_id,),
            ).fetchall()
        self.assertEqual(rows, [(invitees[0].agent_id,)])

    async def test_higher_live_team_minimum_restores_open_request_as_ineligible(self):
        invitees = [
            Agent(f"MinimumInvitee{index}", "Researcher", self.client)
            for index in range(2)
        ]
        for invitee in invitees:
            self.manager.register_agent(invitee)
        request = self.manager.create_agent_team(
            self.root, parent=self.root,
            member_configs={"NewAnalyst": {"model": "echo"}},
            existing_members=invitees,
        )
        self.manager.config.min_subagent_team_size = 10
        await self.manager.save_state()
        await self.manager.close()

        restored = ATTManager(
            Agent("TemporaryMinimumRoot", "Temporary", self.client),
            ATTConfig(workspace_root=self.tmpdir),
            persistence_mode="volatile",
        )
        restored.register_llm_client("echo", self.client)
        try:
            await restored.load_state(self.db_path)
            summary = restored.inspect_team_formation(
                request.request_id,
                actor=restored.root_ai,
            ).summary
            self.assertFalse(summary.can_create)
            self.assertEqual(summary.minimum_member_count, 10)
            self.assertIn("at least 10", summary.eligibility_reason)
        finally:
            await restored.close()

    async def test_corrupt_historical_revision_shape_fails_before_restore_commit(self):
        invitees = [
            Agent(f"RevisionCorruptionInvitee{index}", "Researcher", self.client)
            for index in range(2)
        ]
        for invitee in invitees:
            self.manager.register_agent(invitee)
        request = self.manager.create_agent_team(
            self.root, parent=self.root,
            member_configs={"NewMember": {"model": "echo"}},
            existing_members=invitees,
            team_purpose="Initial purpose",
        )
        await self.manager.revise_team_formation(
            request.request_id,
            actor=self.root,
            base_revision=1,
            changes=TeamFormationRevisionPatch(team_purpose="Current purpose"),
        )
        await self.manager.save_state()
        await self.manager.close()

        with closing(sqlite3.connect(self.db_path)) as connection:
            raw_snapshot = connection.execute(
                "SELECT proposal_snapshot FROM team_formation_revisions "
                "WHERE request_id = ? AND proposal_revision = 1",
                (request.request_id,),
            ).fetchone()[0]
            snapshot = json.loads(raw_snapshot)
            snapshot["unexpected_authority"] = "corrupt"
            encoded = json.dumps(
                snapshot,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
            content_fingerprint = hashlib.sha256(encoded).hexdigest()
            revision_payload = {
                "request_id": request.request_id,
                "proposal_revision": 1,
                "content_fingerprint": content_fingerprint,
            }
            revision_fingerprint = hashlib.sha256(
                json.dumps(
                    revision_payload,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()
            connection.execute(
                "UPDATE team_formation_revisions SET proposal_snapshot = ?, "
                "content_fingerprint = ?, revision_fingerprint = ? "
                "WHERE request_id = ? AND proposal_revision = 1",
                (
                    json.dumps(snapshot),
                    content_fingerprint,
                    revision_fingerprint,
                    request.request_id,
                ),
            )
            connection.commit()

        target_root = Agent("TargetRoot", "Architect", self.client)
        target = ATTManager(
            target_root,
            ATTConfig(workspace_root=self.tmpdir),
            persistence_mode="volatile",
        )
        target.register_llm_client("echo", self.client)
        try:
            with self.assertRaisesRegex(StateRestoreError, "exact material field set"):
                await target.load_state(self.db_path)
            self.assertIs(target.root_ai, target_root)
            self.assertFalse(target._formations.requests)
        finally:
            await target.close()

    async def test_corrupt_current_invitation_projection_conflicts_with_decision_history(self):
        invitees = [
            Agent(f"DecisionProjectionInvitee{index}", "Researcher", self.client)
            for index in range(2)
        ]
        for invitee in invitees:
            self.manager.register_agent(invitee)
        request = self.manager.create_agent_team(
            self.root, parent=self.root,
            member_configs={"NewMember": {"model": "echo"}},
            existing_members=invitees,
        )
        await self.manager.respond_team_invitation(
            request.request_id,
            proposal_revision=1,
            actor=invitees[0],
            attitude="accepted",
        )
        await self.manager.save_state()
        await self.manager.close()

        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute(
                "UPDATE team_formation_invitations SET attitude = 'declined' "
                "WHERE request_id = ? AND agent_id = ?",
                (request.request_id, invitees[0].agent_id),
            )
            connection.commit()

        target = ATTManager(
            Agent("TargetRoot", "Architect", self.client),
            ATTConfig(workspace_root=self.tmpdir),
            persistence_mode="volatile",
        )
        target.register_llm_client("echo", self.client)
        try:
            with self.assertRaisesRegex(StateRestoreError, "decision history"):
                await target.load_state(self.db_path)
            self.assertFalse(target._formations.requests)
        finally:
            await target.close()

    async def test_corrupt_persisted_no_op_revision_is_rejected(self):
        invitees = [
            Agent(f"NoOpRevisionInvitee{index}", "Researcher", self.client)
            for index in range(2)
        ]
        for invitee in invitees:
            self.manager.register_agent(invitee)
        request = self.manager.create_agent_team(
            self.root, parent=self.root,
            member_configs={"NewMember": {"model": "echo"}},
            existing_members=invitees,
            team_purpose="Initial purpose",
        )
        await self.manager.revise_team_formation(
            request.request_id,
            actor=self.root,
            base_revision=1,
            changes=TeamFormationRevisionPatch(team_purpose="Revised purpose"),
        )
        await self.manager.save_state()
        await self.manager.close()

        with closing(sqlite3.connect(self.db_path)) as connection:
            revision_two = connection.execute(
                "SELECT proposal_snapshot, content_fingerprint "
                "FROM team_formation_revisions "
                "WHERE request_id = ? AND proposal_revision = 2",
                (request.request_id,),
            ).fetchone()
            revision_fingerprint = hashlib.sha256(
                json.dumps(
                    {
                        "request_id": request.request_id,
                        "proposal_revision": 1,
                        "content_fingerprint": revision_two[1],
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()
            connection.execute(
                "UPDATE team_formation_revisions SET proposal_snapshot = ?, "
                "content_fingerprint = ?, revision_fingerprint = ? "
                "WHERE request_id = ? AND proposal_revision = 1",
                (
                    revision_two[0],
                    revision_two[1],
                    revision_fingerprint,
                    request.request_id,
                ),
            )
            connection.commit()

        target = ATTManager(
            Agent("TargetRoot", "Architect", self.client),
            ATTConfig(workspace_root=self.tmpdir),
            persistence_mode="volatile",
        )
        target.register_llm_client("echo", self.client)
        try:
            with self.assertRaisesRegex(StateRestoreError, "no-op revision"):
                await target.load_state(self.db_path)
            self.assertFalse(target._formations.requests)
        finally:
            await target.close()

    async def test_corrupt_missing_invitation_fails_before_mutating_manager(self):
        invitees = [
            Agent(f"Invitee{index}", "Researcher", self.client)
            for index in range(3)
        ]
        for invitee in invitees:
            self.manager.register_agent(invitee)
        request = self.manager.create_agent_team(
            self.root, parent=self.root,
            existing_members=invitees,
        )
        await self.manager.save_state()
        await self.manager.close()
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute(
                "DELETE FROM team_formation_invitations WHERE request_id = ? AND agent_id = ?",
                (request.request_id, invitees[0].agent_id),
            )
            connection.commit()

        target = ATTManager(
            Agent("TargetRoot", "Architect", self.client),
            ATTConfig(workspace_root=self.tmpdir),
            persistence_mode="volatile",
        )
        target.register_llm_client("echo", self.client)
        baseline_root = target.root_ai
        baseline_agents = dict(target._agents_by_id)
        try:
            with self.assertRaises(StateRestoreError):
                await target.load_state(self.db_path)
            self.assertIs(target.root_ai, baseline_root)
            self.assertEqual(target._agents_by_id, baseline_agents)
            self.assertFalse(target._formations.requests)
        finally:
            await target.close()

    async def test_corrupt_non_boolean_formation_flag_is_not_coerced_during_restore(self):
        invitees = [
            Agent(f"BooleanInvitee{index}", "Researcher", self.client)
            for index in range(3)
        ]
        for invitee in invitees:
            self.manager.register_agent(invitee)
        request = self.manager.create_agent_team(
            self.root, parent=self.root,
            existing_members=invitees,
        )
        await self.manager.save_state()
        await self.manager.close()
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute("PRAGMA ignore_check_constraints = ON")
            connection.execute(
                "UPDATE team_formation_requests SET initiator_joins = 2 WHERE request_id = ?",
                (request.request_id,),
            )
            connection.commit()

        target = ATTManager(
            Agent("TargetRoot", "Architect", self.client),
            ATTConfig(workspace_root=self.tmpdir),
            persistence_mode="volatile",
        )
        target.register_llm_client("echo", self.client)
        try:
            with self.assertRaisesRegex(StateRestoreError, "team formation record|checkpoint constraint evidence in team_formation_requests"):
                await target.load_state(self.db_path)
            self.assertFalse(target._formations.requests)
        finally:
            await target.close()

    async def test_trusted_bootstrap_is_explicit_audited_and_not_agent_callable(self):
        member = Agent("Provisioned", "Researcher", self.client)
        self.manager.register_agent(member)
        identity_before = (
            member.name,
            member.role,
            member.llm_client,
            member.private_doc_library_id,
            member.lifecycle_state,
        )
        team = self.manager.bootstrap_agent_team(
            self.root, parent=self.root,
            member_configs={"PeerOne": {}, "PeerTwo": {}},
            existing_members=[member],
        )
        self.assertIn(member, team.members)
        self.assertEqual(
            identity_before,
            (
                member.name,
                member.role,
                member.llm_client,
                member.private_doc_library_id,
                member.lifecycle_state,
            ),
        )
        events = [
            event
            for event in self.manager._memory.events.values()
            if event.event_type == "trusted_team_bootstrap"
            and event.team_id == team.team_id
        ]
        self.assertEqual(len(events), 1)
        self.assertIsNone(events[0].agent_id)
        self.assertNotIn("bootstrap_agent_team", team.tools)

    async def test_created_formation_rejects_corrupt_creator_provenance(self):
        invitees = [
            Agent(f"ProvenanceFounder{index}", "Researcher", self.client)
            for index in range(3)
        ]
        for invitee in invitees:
            self.manager.register_agent(invitee)
        request = self.manager.create_agent_team(
            self.root, parent=self.root,
            existing_members=invitees,
        )
        for invitee in invitees:
            await self.manager.respond_team_invitation(
                request.request_id,
                proposal_revision=request.proposal_revision,
                actor=invitee,
                attitude="accepted",
            )
        created = await self.manager.create_team_from_formation(
            request.request_id,
            proposal_revision=request.proposal_revision,
            actor=self.root,
        )
        await self.manager.save_state()
        await self.manager.close()
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute(
                "UPDATE teams SET creator_agent_id = ? WHERE team_id = ?",
                (invitees[0].agent_id, created.team_id),
            )
            connection.commit()

        target = ATTManager(
            Agent("TargetRoot", "Architect", self.client),
            ATTConfig(workspace_root=self.tmpdir),
            persistence_mode="volatile",
        )
        target.register_llm_client("echo", self.client)
        try:
            with self.assertRaisesRegex(StateRestoreError, "creator provenance"):
                await target.load_state(self.db_path)
            self.assertFalse(target._formations.requests)
        finally:
            await target.close()

    async def test_failed_authoritative_formation_commit_rolls_back_runtime_and_files(self):
        invitees = [
            Agent(f"RollbackFounder{index}", "Researcher", self.client)
            for index in range(3)
        ]
        for invitee in invitees:
            self.manager.register_agent(invitee)
        request = self.manager.create_agent_team(
            self.root, parent=self.root,
            existing_members=invitees,
        )
        for invitee in invitees:
            await self.manager.respond_team_invitation(
                request.request_id,
                proposal_revision=request.proposal_revision,
                actor=invitee,
                attitude="accepted",
            )
        await self.manager.save_state()
        teams_before = set(self.manager.teams)
        agents_before = set(self.manager._agents_by_id)
        libraries_before = set(self.manager.libraries)
        managed_root = os.path.join(self.tmpdir, ".att_doc_libs")
        directories_before = set(os.listdir(managed_root))
        original_commit = self.manager._commit_dirty_state

        async def fail_commit(_dirty, **_commit_options):
            raise OSError("Injected authoritative formation failure.")

        self.manager._commit_dirty_state = fail_commit
        try:
            with self.assertRaisesRegex(OSError, "authoritative formation"):
                await self.manager.create_team_from_formation(
                    request.request_id,
                    proposal_revision=request.proposal_revision,
                    actor=self.root,
                )
        finally:
            self.manager._commit_dirty_state = original_commit

        self.assertEqual(set(self.manager.teams), teams_before)
        self.assertEqual(set(self.manager._agents_by_id), agents_before)
        self.assertEqual(set(self.manager.libraries), libraries_before)
        self.assertEqual(set(os.listdir(managed_root)), directories_before)
        restored_request = self.manager.get_team_formation(request.request_id)
        self.assertEqual(restored_request.status.value, "ready_for_confirmation")
        self.assertIsNone(restored_request.created_team_id)

    async def test_leaving_after_consent_does_not_rewrite_invitation_history(self):
        invitees = [
            Agent(f"Founder{index}", "Researcher", self.client)
            for index in range(3)
        ]
        for invitee in invitees:
            self.manager.register_agent(invitee)
        request = self.manager.create_agent_team(
            self.root, parent=self.root,
            existing_members=invitees,
        )
        for invitee in invitees:
            await self.manager.respond_team_invitation(
                request.request_id,
                proposal_revision=request.proposal_revision,
                actor=invitee,
                attitude="accepted",
            )
        result = await self.manager.create_team_from_formation(
            request.request_id,
            proposal_revision=request.proposal_revision,
            actor=self.root,
        )
        team = self.manager.teams[result.team_id]
        team.members.remove(invitees[0])
        self.manager._auto_save(teams={team.team_id})
        await self.manager.save_state()
        joined_at = self.manager.get_team_formation_invitation(
            request.request_id,
            invitees[0].agent_id,
        ).joined_at
        await self.manager.close()

        restored = ATTManager(
            Agent("Temporary", "Temporary", self.client),
            ATTConfig(workspace_root=self.tmpdir),
            persistence_mode="volatile",
        )
        restored.register_llm_client("echo", self.client)
        try:
            await restored.load_state(self.db_path)
            restored_team = restored.teams[team.team_id]
            self.assertNotIn(invitees[0].agent_id, {agent.agent_id for agent in restored_team.members})
            self.assertEqual(
                restored.get_team_formation_invitation(
                    request.request_id,
                    invitees[0].agent_id,
                ).joined_at,
                joined_at,
            )
        finally:
            await restored.close()

    async def test_migration_after_formation_does_not_rewrite_formation_provenance(self):
        original_parent = self.manager.create_agent_team(self.root, parent=self.root)
        target_parent = self.manager.create_agent_team(self.root, parent=self.root)
        invitees = [
            Agent(f"Migrant{index}", "Researcher", self.client)
            for index in range(3)
        ]
        for invitee in invitees:
            self.manager.register_agent(invitee)
        request = self.manager.create_agent_team(
            original_parent, parent=original_parent,
            existing_members=invitees,
            initiating_agent=original_parent.members[0],
        )
        for invitee in invitees:
            await self.manager.respond_team_invitation(
                request.request_id,
                proposal_revision=request.proposal_revision,
                actor=invitee,
                attitude="accepted",
            )
        result = await self.manager.create_team_from_formation(
            request.request_id,
            proposal_revision=request.proposal_revision,
            actor=original_parent.members[0],
        )
        formed_team = self.manager.teams[result.team_id]
        self.manager.config.migration_policy = "permissive"
        result = await self.manager.negotiate_and_execute_migration(
            formed_team,
            target_parent,
            "Move the established AgentTeam.",
        )
        self.assertEqual(result.status, "PENDING", result.reason)
        await approve_pending_business(self.manager, result.request_id)
        self.assertEqual(self.manager.inspect_migration_request(result.request_id).status, "EXECUTED")
        self.assertIs(formed_team.parent_team, target_parent)
        self.assertEqual(request.parent_team_id, original_parent.team_id)
        await self.manager.save_state()
        await self.manager.close()

        restored = ATTManager(
            Agent("Temporary", "Temporary", self.client),
            ATTConfig(workspace_root=self.tmpdir),
            persistence_mode="volatile",
        )
        restored.register_llm_client("echo", self.client)
        try:
            await restored.load_state(self.db_path)
            restored_request = restored.get_team_formation(request.request_id)
            restored_team = restored.teams[formed_team.team_id]
            self.assertEqual(restored_request.parent_team_id, original_parent.team_id)
            self.assertEqual(restored_team.parent_team.team_id, target_parent.team_id)
        finally:
            await restored.close()

    async def test_self_membership_returns_without_reentering_the_initiator(self):
        parent = self.manager.create_agent_team(self.root, parent=self.root)
        initiator = parent.members[0]
        request = self.manager.create_agent_team(
            parent, parent=parent,
            member_configs={"PeerOne": {}, "PeerTwo": {}},
            initiating_agent=initiator,
            initiator_joins=True,
            task="Complete deferred work.",
        )
        await self.manager.save_state()

        async def create_from_current_activity():
            self.assertTrue(initiator.lock.locked())
            invocation_id = self.manager._activity.current.get().invocation_id
            result = await self.manager.create_team_from_formation(
                request.request_id, proposal_revision=request.proposal_revision, actor=initiator,
            )
            self.assertEqual(result.status, "CREATED")
            self.assertIn(initiator, self.manager.teams[result.team_id].members)
            self.assertEqual(self.manager._activity.current.get().invocation_id, invocation_id)
            return result

        result = await probe_in_activity(self.manager, initiator, create_from_current_activity, team=parent)
        if self.manager._formations.tasks:
            await asyncio.gather(*tuple(self.manager._formations.tasks))
        await settle_governance_activity(self.manager)
        notices = [mail for mail in initiator.agent_inbox
            if mail["message_type"] == "team_initial_instruction" and mail["payload"]["team_id"] == result.team_id]
        self.assertEqual(len(notices), 1)

    async def test_failed_restore_rolls_back_the_original_agent_inbox(self):
        invitee = Agent("PersistedInvitee", "Researcher", self.client)
        self.manager.register_agent(invitee)
        self.manager.create_agent_team(
            self.root, parent=self.root,
            member_configs={"PeerOne": {}, "PeerTwo": {}},
            existing_members=[invitee],
        )
        await self.manager.save_state()
        await self.manager.close()

        target_root = Agent("TargetRoot", "Architect", self.client)
        target = ATTManager(
            target_root,
            ATTConfig(workspace_root=self.tmpdir),
            persistence_mode="volatile",
        )
        target.register_llm_client("echo", self.client)
        target._formations._notify_agent(
            target_root.agent_id,
            "preexisting_notification",
            {"stable": True},
        )
        original_inbox = [dict(message) for message in target_root.agent_inbox]
        install_activity = target._activity.install_restored_state

        def fail_after_inbox_switch(staged, generation):
            install_activity(staged, generation)
            self.assertIsNot(target.root_ai, target_root)
            self.assertTrue(target._agents_by_id[invitee.agent_id].agent_inbox)
            raise RuntimeError("Injected post-inbox restore failure.")

        try:
            with patch.object(target._activity, "install_restored_state", fail_after_inbox_switch):
                with self.assertRaisesRegex(StateRestoreError, "Injected post-inbox restore failure"):
                    await target.load_state(self.db_path)
            self.assertIs(target.root_ai, target_root)
            self.assertEqual(target_root.agent_inbox, original_inbox)
        finally:
            await target.close()
