"""Accepted executions own their inputs and return only owner-authorized results."""

import asyncio
from unittest.mock import patch

from ai_team_team import Agent, ExecutionConfig, StatePersistenceError, ToolArgumentError, ToolPermissionError
from ai_team_team.core.activity.contracts import AgentTeamScope

from ._support import BackgroundTestCase, contract


class AdmissionTests(BackgroundTestCase):
    async def test_query_matches_only_tool_name_description_and_label_values(self):
        self.manager.register_tool("calculate", func=lambda: "RESULT_BODY_ONLY", execution_contract=contract())
        handle = await self.start("calculate", description="Count documents", labels=("inventory",))
        await self.finish(handle)
        for term in ("CULATE", "DOCU", "INVENT"):
            page = self.manager.list_background_tasks(actor=self.root, query=term)
            self.assertEqual([item.execution_id for item in page.items], [handle.execution_id])
        for term in ("origin", "description", "labels", "host", "RESULT_BODY_ONLY"):
            self.assertEqual(self.manager.list_background_tasks(actor=self.root, query=term).total_count, 0)

    async def test_task_cursors_evict_old_entries_and_keep_owner_and_query_bindings(self):
        manager = self.manager
        manager.register_tool("calculate", func=lambda: "done", execution_contract=contract())
        for _ in range(2):
            await self.finish(await self.start("calculate"))
        other = manager.register_agent(Agent("Other", "Researcher", self.client))
        listing = manager.list_background_tasks
        expected = listing(actor=self.root).items

        with patch("ai_team_team.core.manager.executions.queries._MAX_TASK_CURSORS", 2):
            cursors = [listing(actor=self.root, limit=1).next_cursor for _ in range(3)]
            self.assertTrue(all(cursors))
            self.assertEqual(len(manager._executions.cursors), 2)
            with self.assertRaisesRegex(ToolArgumentError, "Start a fresh listing"):
                listing(actor=self.root, cursor=cursors[0])
            with self.assertRaises(ToolArgumentError):
                listing(actor=other, cursor=cursors[1])
            with self.assertRaises(ToolArgumentError):
                listing(actor=self.root, query="calculate", cursor=cursors[1])
            for cursor in cursors[1:]:
                self.assertEqual(listing(actor=self.root, limit=1, cursor=cursor).items, expected[1:])

    async def test_explicit_admission_has_no_fake_personal_invocation(self):
        seen = []

        async def operation(value: str) -> str:
            seen.append((value, self.manager._activity.current.get(), self.manager._active_tool_agent.get()))
            return "RESULT-" + value

        self.manager.register_tool("operation", func=operation, execution_contract=contract())
        handle = await self.start("operation", {"value": "one"}, description="Personal task", labels=("research",))
        await self.finish(handle)
        view = self.manager.inspect_background_task(handle.execution_id, actor=self.root)
        self.assertEqual(view.execution_state, "completed")
        self.assertEqual(view.attention_state, "required")
        self.assertEqual(view.description, "Personal task")
        self.assertEqual(view.labels, ("research",))
        self.assertEqual(seen, [("one", None, self.root)])
        self.assertFalse(self.records("activity_invocations"))
        self.assertEqual(len(self.records("execution_attempts")), 1)
        self.assertEqual(len(self.records("execution_payloads")), 2)
        result = await self.manager.read_background_task_result(handle.execution_id, actor=self.root, character_count=4)
        self.assertEqual(result.content, "RESU")
        self.assertEqual(self.manager.inspect_background_task(handle.execution_id, actor=self.root).attention_state, "required")
        await self.manager.acknowledge_background_task(handle.execution_id, actor=self.root)
        self.assertEqual(self.manager.inspect_background_task(handle.execution_id, actor=self.root).execution_state, "completed")
        self.assertEqual(self.manager.list_background_tasks(actor=self.root).total_count, 1)
        self.assertEqual(len(self.records("agent_notifications")), 1)

    async def test_invalid_unknown_and_foreground_only_tools_never_dispatch(self):
        invoked = []

        def operation(value: str) -> str:
            invoked.append(value)
            return value

        self.manager.register_tool("operation", func=operation, execution_contract=contract())
        self.manager.register_tool("undeclared", func=operation)
        for name in ("undeclared", "missing", "keep_memory_in_context"):
            with self.assertRaises(ToolPermissionError):
                await self.start(name, {"value": "never"})
        with self.assertRaises(ToolArgumentError):
            await self.start("operation", {"value": ["wrong"]})
        self.assertFalse(invoked)
        self.assertFalse(self.records("executions"))

    async def test_auditor_denial_is_not_an_execution_attempt(self):
        invoked = []

        def operation() -> str:
            invoked.append(True)
            return "never"

        self.manager.register_tool("operation", func=operation, execution_contract=contract())
        self.manager.register_tool_auditor("operation", lambda: (False, "Not permitted"))
        handle = await self.start("operation")
        await self.finish(handle)
        self.assertFalse(invoked)
        self.assertFalse(self.records("execution_attempts"))
        self.assertEqual(self.manager.inspect_background_task(handle.execution_id, actor=self.root).execution_state, "failed")

    async def test_other_owner_cannot_inspect_search_read_or_cancel(self):
        other = Agent("Other", "Researcher", self.client)
        self.manager.register_agent(other)

        async def operation() -> str:
            return "PRIVATE_RESULT"

        self.manager.register_tool("operation", func=operation, execution_contract=contract())
        handle = await self.start("operation")
        await self.finish(handle)
        self.assertEqual(self.manager.list_background_tasks(actor=other).total_count, 0)
        with self.assertRaises(PermissionError):
            self.manager.inspect_background_task(handle.execution_id, actor=other)
        with self.assertRaises(PermissionError):
            await self.manager.read_background_task_result(handle.execution_id, actor=other)
        with self.assertRaises(PermissionError):
            await self.manager.cancel_background_task(handle.execution_id, actor=other)

    async def test_rejected_admission_does_not_dispatch(self):
        invoked = []

        async def operation() -> str:
            invoked.append(True)
            return "never"

        self.manager.register_tool("operation", func=operation, execution_contract=contract())
        with patch.object(self.manager._records, "commit", side_effect=StatePersistenceError("rejected")):
            with self.assertRaises(StatePersistenceError):
                await self.start("operation")
        self.assertFalse(invoked)
        self.assertFalse(self.manager._executions.jobs)
        self.assertFalse(self.records("executions"))

    def test_configuration_validates_construction_and_assignment(self):
        from pydantic import ValidationError
        for values in ({"automatic_detachment_seconds": 0}, {"max_concurrent_executions": -1},
                       {"retain_results_after_source_revocation": "true"}, {"cancellation_grace_seconds": float("inf")}):
            with self.assertRaises(ValidationError):
                ExecutionConfig(**values)
        with self.assertRaises(ValidationError):
            self.manager.config.executions.retain_results_after_source_revocation = 1

    async def test_tool_result_metadata_never_automatically_publishes_output(self):
        events = []
        self.manager.on_system_event = lambda *args: events.append(args)

        async def operation(secret: str) -> str:
            return secret

        self.manager.register_tool("operation", func=operation, execution_contract=contract())
        handle = await self.start("operation", {"secret": "SENSITIVE_BODY"})
        await self.finish(handle)
        await self.manager.flush_callbacks()
        self.assertNotIn("SENSITIVE_BODY", str(events))
        self.assertNotIn("SENSITIVE_BODY", self.manager.list_background_tasks(actor=self.root).model_dump_json())
        self.assertNotIn("SENSITIVE_BODY", self.manager._executions.summary(self.root))
        self.assertFalse(self.records("chat_messages"))
        self.assertNotIn("SENSITIVE_BODY", str(self.root.message_history))

    async def test_live_cooldown_remains_closed_across_a_large_wall_clock_rollback(self):
        from ai_team_team import RetryableToolError, ToolBusinessError

        self.manager.register_runtime_clock(self.clock)
        self.manager.config.activity.tool_cooldown_seconds = 1e308

        async def operation() -> str:
            raise RetryableToolError("Synthetic service failure.")

        self.manager.register_tool("operation", func=operation, execution_contract=contract())
        handle = await self.start("operation")
        await self.finish(handle)
        cooldowns = self.records("tool_cooldowns")
        self.assertEqual(len(cooldowns), 1)
        self.assertEqual(cooldowns[0].values["deadline"], 1e308)

        with patch.object(self.clock, "wall_time", return_value=-1e308):
            self.assertEqual(self.manager._activity.cooldown_remaining(cooldowns[0]), 1e308)
            with self.assertRaisesRegex(ToolBusinessError, "cooling down") as rejected:
                await self.start("operation")

        self.assertEqual(rejected.exception.error_kind, "tool_cooldown")
        self.assertEqual(self.records("tool_cooldowns"), cooldowns)
        self.assertEqual(self.manager.list_background_tasks(actor=self.root).total_count, 1)
