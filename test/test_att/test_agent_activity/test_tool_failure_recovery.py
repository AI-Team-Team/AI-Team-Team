"""Expected built-in failures leave the same tool ready for a corrected call."""

import sqlite3
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import UUID, uuid4

from ai_team_team import Agent
from ai_team_team.core.health import HealthSubject
from ai_team_team.core.manager.libraries import factory

from ._support import ActivityTestCase, call, idle


class ToolFailureRecoveryTests(ActivityTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.manager = self.make_manager(self.root, durable=True)
        # Keep independent notice recipients from consuming these scripted replies.
        self.manager._activity.schedule_notice = Mock()

    async def run_calls(self, person, *responses, team=None):
        scope = None if team is None else {"kind": "agent_team", "team_id": team.team_id}
        self.steps(*responses, idle())
        admission = await self.manager.activate_agent(person.agent_id, scope=scope)
        await self.wait(admission)
        await self.settle()
        return {row["tool_call_id"]: row for row in person.message_history if row.get("role") == "tool"}

    def assert_no_cooldown(self):
        self.assertFalse(self.records("tool_cooldowns"))
        with closing(sqlite3.connect(self.manager.db_path)) as database:
            self.assertEqual(database.execute("SELECT count(*) FROM tool_cooldowns").fetchone(), (0,))
        self.assertFalse([row for row in self.records("execution_observations") if row.values["health"] == "error"])

    async def test_health_lookup_and_acknowledgement_failures_allow_valid_followups(self):
        manager = self.manager
        team = manager.create_agent_team(self.root, parent=self.root)
        subject = HealthSubject(kind="agent_team", subject_id=team.team_id)
        evidence = {"kind": "fixture"}
        row = await manager.supervisor.record_incident(subject, manager.supervisor.fingerprint(subject, evidence),
                                                       evidence, occurrence_id="OCC-FIXTURE")
        incident_id = row.values["incident_id"]
        claim = await manager.claim_health_incident(incident_id, actor=self.root)
        missing = {"incident_id": "INCIDENT-MISSING"}
        acknowledgement = {"incident_id": incident_id, "occurrence_count": 1, "claim_token": claim["token"]}

        results = await self.run_calls(self.root,
            call("inspect_health_incident", missing, call_id="missing-inspect"),
            call("inspect_health_incident", {"incident_id": incident_id}, call_id="inspect"),
            call("claim_health_incident", missing, call_id="missing-claim"),
            call("claim_health_incident", {"incident_id": incident_id}, call_id="claim"),
            call("acknowledge_health_incident", {**acknowledgement, **missing}, call_id="missing-ack"),
            call("acknowledge_health_incident", {**acknowledgement, "occurrence_count": 0}, call_id="invalid-ack"),
            call("acknowledge_health_incident", acknowledgement, call_id="ack"),
        )
        self.assertEqual((results["missing-inspect"]["tool_status"], results["missing-inspect"]["tool_error_kind"]),
                         ("denied", "permission_denied"))
        for call_id in ("missing-claim", "missing-ack"):
            self.assertEqual((results[call_id]["tool_status"], results[call_id]["tool_error_kind"]), ("business_error", "not_found"))
        self.assertEqual(results["invalid-ack"]["tool_status"], "invalid_arguments")
        self.assertEqual([results[key]["tool_status"] for key in ("inspect", "claim", "ack")], ["success"] * 3)
        self.assertEqual(manager.inspect_health_incident(incident_id)["status"], "acknowledged")
        self.assert_no_cooldown()

    async def test_empty_peer_message_can_be_corrected_immediately(self):
        manager = self.manager
        sender = manager.create_agent_team(self.root, parent=self.root)
        recipient = manager.create_agent_team(self.root, parent=self.root)
        results = await self.run_calls(sender.members[0],
            call("send_peer_message", {"team_id": recipient.team_id, "message": ""}, call_id="empty"),
            call("send_peer_message", {"team_id": recipient.team_id, "message": "An update."}, call_id="send"),
            team=sender,
        )
        self.assertEqual((results["empty"]["tool_status"], results["send"]["tool_status"]), ("invalid_arguments", "success"))
        (message,) = tuple(manager.broker.peer_messages.values())
        self.assertEqual((message.recipient_team_id, message.content), (recipient.team_id, "An update."))
        self.assert_no_cooldown()

    async def test_unavailable_library_grantee_does_not_block_a_valid_grant_or_revoke(self):
        manager = self.manager
        owner = manager.create_agent_team(self.root, parent=self.root)
        dissolved = manager.create_agent_team(self.root, parent=self.root)
        recipient = manager.create_agent_team(self.root, parent=self.root)
        await manager.close_team_conversation(dissolved.team_id)
        reference = {"lib_id": owner.doc_library.lib_id, "path": "/", "target_team_id": recipient.team_id}
        results = await self.run_calls(owner.members[0],
            call("grant_library_permission", {**reference, "target_team_id": dissolved.team_id, "permission": "READ"}, call_id="dissolved"),
            call("grant_library_permission", {**reference, "permission": "READ"}, call_id="grant"),
            call("revoke_library_permission", reference, call_id="revoke"),
            team=owner,
        )
        self.assertEqual((results["dissolved"]["tool_status"], results["dissolved"]["tool_error_kind"]), ("business_error", "team_unavailable"))
        self.assertEqual((results["grant"]["tool_status"], results["revoke"]["tool_status"]), ("success", "success"))
        self.assertFalse(manager.check_library_access(recipient.team_id, owner.doc_library.lib_id, "/", "READ"))
        self.assert_no_cooldown()

    async def test_occupied_library_identity_does_not_block_another_creation(self):
        manager = self.manager
        team = manager.create_agent_team(self.root, parent=self.root)
        existing = await manager._library_service.create_team_library(team, "First", "Existing library")
        fresh_id = uuid4()
        identifiers = Mock(side_effect=(UUID(existing.lib_id.removeprefix("DL-")), fresh_id))
        arguments = {"name": "Second", "description": "New library"}
        with patch.object(factory, "uuid", SimpleNamespace(uuid4=identifiers)):
            results = await self.run_calls(team.members[0],
                call("create_doc_library", arguments, call_id="occupied"),
                call("create_doc_library", arguments, call_id="created"),
                team=team,
            )
        self.assertEqual((results["occupied"]["tool_status"], results["occupied"]["tool_error_kind"]), ("business_error", "library_conflict"))
        self.assertEqual(results["created"]["tool_status"], "success")
        self.assertIs(manager.libraries[existing.lib_id], existing)
        self.assertEqual(manager.libraries[f"DL-{fresh_id.hex}"].name, "Second")
        self.assert_no_cooldown()

    async def test_chat_cursor_and_range_errors_leave_the_current_revision_readable(self):
        manager = self.manager
        reader = manager.register_agent(Agent("Reader", "Researcher", self.client))
        receipt = await manager.send_direct_message(reader.agent_id, "Before", actor=self.root)
        initial = await manager.read_chat_message(receipt.message_id, actor=reader)
        await manager.edit_chat_message(receipt.message_id, "After", actor=self.root)
        args = {"message_id": receipt.message_id}
        results = await self.run_calls(reader,
            call("read_chat_message", {**args, "expected_file_version": initial.file_version}, call_id="stale"),
            call("read_chat_message", {**args, "start_line": 999}, call_id="range"),
            call("read_chat_message", args, call_id="current"),
        )
        self.assertEqual((results["stale"]["tool_status"], results["stale"]["tool_error_kind"]), ("business_error", "file_version_changed"))
        self.assertEqual((results["range"]["tool_status"], results["range"]["tool_error_kind"]), ("invalid_arguments", "invalid_file_range"))
        self.assertEqual(results["current"]["tool_status"], "success")
        self.assertIn("After", results["current"]["content"])
        self.assertEqual(manager.list_direct_messages(self.root.agent_id, actor=reader).unread_count, 0)
        self.assert_no_cooldown()
