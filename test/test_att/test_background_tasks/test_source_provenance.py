"""Resource exclusion never certifies that a custom operation has no source."""

import asyncio
from pathlib import Path
from unittest.mock import patch

from ai_team_team import ResourceClaim, StatePersistenceError
from ai_team_team.core.activity.contracts import AgentTeamScope
from ai_team_team.core.health import HealthSubject
from ai_team_team.database.persistence.records import thaw
from ai_team_team.tool.libraries import build_library_tools
from test.test_att.test_agent_activity._support import call, idle
from test.test_att.test_runtime_contracts._fixtures import AsyncBarrier

from ._support import BackgroundTestCase, contract


class SourceProvenanceTests(BackgroundTestCase):
    def team(self, prefix, *, parent=None, size=3):
        return self.manager.bootstrap_agent_team(self.root, parent=parent,
            member_configs={f"{prefix}{index}": {"model": "fixture"} for index in range(size)})

    async def test_task_result_delivery_uses_original_source_policy_at_acceptance(self):
        for retain in (False, True):
            with self.subTest(retain=retain):
                source, recipient = self.team(f"Source{retain}"), self.team(f"Reader{retain}")
                owner, library = recipient.members[0], source.doc_library
                secret = "ORIGINAL_LIBRARY_RESULT"
                library.write_file("source.txt", secret)
                change_permission = self.manager._library_service.change_permission
                await change_permission(source, library.lib_id, "/", recipient.team_id, "READ")
                handle = await self.manager.start_background_task("read_library_file",
                    {"lib_id": library.lib_id, "path": "source.txt"}, actor=owner,
                    scope=AgentTeamScope(team_id=recipient.team_id))
                await self.finish(handle)
                self.manager.config.executions.retain_results_after_source_revocation = retain
                self.steps(call("read_background_task_result", {"execution_id": handle.execution_id}), idle())
                preparing = AsyncBarrier()
                prepare = self.manager._executions.prepare_result

                async def pause_delivery(result, *, transient):
                    if result.name == "read_background_task_result" and not result.failed:
                        await preparing.pause()
                    return await prepare(result, transient=transient)

                with patch.object(self.manager._executions, "prepare_result", pause_delivery):
                    admission = await self.manager.activate_agent(owner.agent_id)
                    try:
                        await preparing.wait_entered()
                        await change_permission(source, library.lib_id, "/", recipient.team_id, None)
                    finally:
                        preparing.release()
                    await self.wait(admission)
                await self.settle()
                observation = next(message for message in self.client.requests[-1].prompt
                                   if message.get("name") == "read_background_task_result")
                self.assertEqual(observation["tool_status"], "success" if retain else "denied")
                self.assertEqual(secret in observation["content"], retain)
                delivery = self.manager._records.index[("executions", (observation["source_execution_id"],))]
                self.assertEqual(thaw(delivery.values["source_references"]), [
                    {"kind": "execution_result", "execution_id": handle.execution_id},
                ])

    async def test_retained_peer_message_uses_its_original_team_authority(self):
        origin, recipient = self.team("Sender"), self.team("Recipient", size=4)
        owner = recipient.members[0]
        delivery = await self.manager.broker.send_peer_message(origin, recipient, origin.members[0].agent_id, "TEAM_PEER_PAYLOAD")
        handle = await self.manager.start_background_task("read_peer_message", {"message_id": delivery.message_id},
            actor=owner, scope=AgentTeamScope(team_id=recipient.team_id))
        await self.finish(handle)
        await self.manager._messaging.replace_members(recipient, recipient.members[1:], actor=self.root)
        result = await self.manager.read_background_task_result(handle.execution_id, actor=owner)
        self.assertIn("TEAM_PEER_PAYLOAD", result.content)
        self.manager.config.executions.retain_results_after_source_revocation = False
        with self.assertRaises(PermissionError):
            await self.manager.read_background_task_result(handle.execution_id, actor=owner)
        self.assertFalse(self.manager.inspect_background_task(handle.execution_id, actor=owner).result_available)

    async def test_public_metadata_result_revalidates_public_visibility_after_restore(self):
        team = self.team("LibraryOwner")
        team.doc_library.is_public_visible = True
        team.doc_library.description = "PUBLIC_METADATA_RESULT"
        handle = await self.start("list_public_libraries")
        await self.finish(handle)
        self.manager.config.executions.retain_results_after_source_revocation = False
        path = str(Path(self.workspace.name) / "public-result.sqlite")
        await self.manager.save_state(path)
        await self.manager.load_state(path)
        root = self.manager.root_ai
        library = self.manager.libraries[team.doc_library.lib_id]
        self.assertIn("PUBLIC_METADATA_RESULT", (await self.manager.read_background_task_result(handle.execution_id, actor=root)).content)
        library.is_public_visible = False
        with self.assertRaises(PermissionError):
            await self.manager.read_background_task_result(handle.execution_id, actor=root)

    async def test_public_library_list_and_provenance_wait_for_owning_team_receipt(self):
        self.manager = self.make_manager(self.root, durable=True)
        manager = self.manager
        accepted = await manager.create_agent_team_async(self.root, is_public_visible=True)
        accepted_library_id = accepted.doc_library.lib_id
        list_public = build_library_tools(manager, self.root)["list_public_libraries"].func
        original = manager._activity.commit_inbox_delta

        for reject in (True, False):
            with self.subTest(reject=reject):
                barrier = AsyncBarrier()

                async def hold(dirty, **kwargs):
                    if (kwargs.get("operation_id") or "").startswith("TEAM-CREATION-"):
                        await barrier.pause()
                        if reject:
                            raise StatePersistenceError("Rejected creation receipt")
                    return await original(dirty, **kwargs)

                with patch.object(manager._activity, "commit_inbox_delta", hold):
                    creation = asyncio.create_task(manager.create_agent_team_async(self.root, is_public_visible=True))
                    try:
                        await barrier.wait_entered()
                        staged = next(team for team in manager.teams.values() if team is not accepted)
                        library_id = staged.doc_library.lib_id
                        self.assertNotIn(library_id, await list_public())
                        handle = await self.start("list_public_libraries")
                        await self.finish(handle)
                        record = manager._records.index[("executions", (handle.execution_id,))]
                        self.assertEqual(thaw(record.values["source_references"]), [
                            {"kind": "public_library", "lib_id": accepted_library_id},
                        ])
                        result = await manager.read_background_task_result(handle.execution_id, actor=self.root)
                        self.assertIn(accepted_library_id, result.content)
                        self.assertNotIn(library_id, result.content)
                    finally:
                        barrier.release()
                        if reject:
                            with self.assertRaisesRegex(StatePersistenceError, "Rejected creation receipt"):
                                await creation
                        else:
                            await creation

                handle = await self.start("list_public_libraries")
                await self.finish(handle)
                record = manager._records.index[("executions", (handle.execution_id,))]
                self.assertEqual(any(source["lib_id"] == library_id for source in record.values["source_references"]),
                    not reject)
                self.assertEqual(library_id in await list_public(), not reject)

    async def test_retained_incident_uses_original_observer_role_even_from_a_personal_read(self):
        team = self.team("IncidentSubject", size=4)
        owner = team.members[0]
        scope = AgentTeamScope(team_id=team.team_id)
        incident = await self.manager.supervisor.record_incident(
            HealthSubject(kind="agent_team", subject_id=team.team_id), "fixture-fingerprint",
            {"kind": "fixture", "fact": "INCIDENT_RESULT"}, occurrence_id="fixture-occurrence")
        self.manager.config.executions.retain_results_after_source_revocation = False
        handle = await self.manager.start_background_task("inspect_health_incident",
            {"incident_id": incident.values["incident_id"]}, actor=owner, scope=scope)
        await self.finish(handle)
        result = await self.manager.read_background_task_result(handle.execution_id, actor=owner)
        self.assertIn("INCIDENT_RESULT", result.content)
        await self.manager._messaging.replace_members(team, team.members[1:], actor=self.root)
        with self.assertRaises(PermissionError):
            await self.manager.read_background_task_result(handle.execution_id, actor=owner)

    async def test_nonlibrary_claims_are_opaque_under_restrictive_result_access(self):
        async def operation() -> str:
            return "OPAQUE_EXTERNAL_RESULT"

        cases = ("global", "external", "host_resource")
        for namespace in cases:
            with self.subTest(namespace=namespace):
                name = f"read_{namespace}"
                self.manager.register_tool(name, func=operation, execution_contract=contract(),
                    resource_resolver=lambda scope, arguments, ns=namespace: (
                        ResourceClaim(namespace=ns, resource_id="shared", access="read"),))
                handle = await self.start(name)
                await self.finish(handle)
                row = self.manager._records.index[("executions", (handle.execution_id,))]
                self.assertEqual(thaw(row.values["source_references"]), [{"kind": "external", "executor": "callable"}])
                self.assertIn("OPAQUE_EXTERNAL_RESULT", (await self.manager.read_background_task_result(handle.execution_id, actor=self.root)).content)
                self.manager.config.executions.retain_results_after_source_revocation = False
                try:
                    with self.assertRaises(PermissionError):
                        await self.manager.read_background_task_result(handle.execution_id, actor=self.root)
                    self.assertFalse(self.manager.inspect_background_task(handle.execution_id, actor=self.root).result_available)
                finally:
                    self.manager.config.executions.retain_results_after_source_revocation = True

    async def test_explicit_empty_resolution_preserves_source_free_access(self):
        async def operation() -> str:
            return "SOURCE_FREE_RESULT"

        self.manager.register_tool("source_free", func=operation, execution_contract=contract(),
            resource_resolver=lambda scope, arguments: ())
        handle = await self.start("source_free")
        await self.finish(handle)
        self.manager.config.executions.retain_results_after_source_revocation = False
        row = self.manager._records.index[("executions", (handle.execution_id,))]
        self.assertEqual(row.values["source_references"], ())
        self.assertIn("SOURCE_FREE_RESULT", (await self.manager.read_background_task_result(handle.execution_id, actor=self.root)).content)

    async def test_global_source_provenance_survives_save_and_restore(self):
        async def operation() -> str:
            return "OPAQUE_PERSISTED_RESULT"

        self.manager.register_tool("global_read", func=operation, execution_contract=contract(),
            resource_resolver=lambda scope, arguments: (ResourceClaim(namespace="global", resource_id="external", access="read"),))
        handle = await self.start("global_read")
        await self.finish(handle)
        self.manager.config.executions.retain_results_after_source_revocation = False
        path = str(Path(self.workspace.name) / "opaque.sqlite")
        await self.manager.save_state(path)
        await self.manager.load_state(path)
        with self.assertRaises(PermissionError):
            await self.manager.read_background_task_result(handle.execution_id, actor=self.manager.root_ai)
        self.assertFalse(self.manager.inspect_background_task(handle.execution_id, actor=self.manager.root_ai).result_available)
