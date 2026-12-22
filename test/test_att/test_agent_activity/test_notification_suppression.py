"""Suppression is personal reminder state, separate from delivered sources."""

import asyncio
from pathlib import Path
from unittest.mock import Mock, patch

from ai_team_team import ATTConfig, ATTManager, Agent, InteractionStatus, LLMResponse, ToolCall, TransientLLMError
from ai_team_team.core.activity.contracts import SuppressionPreference, WakeDuration
from ai_team_team.core.adapters import ManagerDefaultClientAdapter
from ai_team_team.core.exceptions import ToolPermissionError
from ai_team_team.core.utils import _count_request_input_tokens
from test.test_att.test_agent_activity._support import ActivityTestCase, call, idle
from test.test_att.test_runtime_contracts._fixtures import AsyncBarrier, ModelStep, ScriptedModelClient


class SuppressionTests(ActivityTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.manager.register_runtime_clock(self.clock)
        self.manager._activity.schedule_notice = Mock()

    async def test_timed_expiration_emits_one_count_summary_without_reading_mail(self):
        preference = await self.manager.set_notification_suppression(
            SuppressionPreference(scope="all", countdown=WakeDuration(minutes=5)), actor=self.root)
        receipt = await self.manager.deliver_agent_mail(self.root.agent_id, message_type="ordinary", payload={"secret": "private body"})
        notice = self.manager._records.index[("agent_notifications", (receipt.notification_ids[0],))]
        self.assertTrue(self.manager._activity.suppressed(notice))
        timer = self.manager._activity.suppression_timers[preference["preference_id"]]
        self.clock.advance(300)
        await asyncio.wait_for(timer, 10)
        pending = self.manager._activity.pending_notices(self.root.agent_id)
        self.assertEqual(len(pending), 1)
        self.assertEqual(self.manager._activity.summary_counts(pending[0]), [
            {"source_kind": "personal_mail", "source_id": None, "count": 1}])
        self.assertIsNone(self.root.agent_inbox[-1]["read_at"])
        self.assertNotIn("private body", str(self.records("notification_summary_items")))
        await self.manager.remove_notification_suppression(preference["preference_id"], actor=self.root)
        self.assertEqual(len(self.records("notification_summary_items")), 1)

    async def test_overlapping_permanent_preferences_do_not_replay_suppressed_arrivals(self):
        first, second = [await self.manager.set_notification_suppression(SuppressionPreference(scope="all"), actor=self.root)
                         for _ in range(2)]
        await self.manager.deliver_agent_mail(self.root.agent_id, message_type="ordinary", payload={})
        await self.manager.remove_notification_suppression(first["preference_id"], actor=self.root)
        self.assertFalse(self.manager._activity.pending_notices(self.root.agent_id))
        self.assertFalse(self.records("notification_summary_items"))
        await self.manager.remove_notification_suppression(second["preference_id"], actor=self.root)
        self.assertEqual(len(self.manager._activity.pending_notices(self.root.agent_id)), 1)
        self.assertEqual(len(self.records("notification_summary_items")), 1)

    async def test_preferences_cannot_select_another_owner_or_bypass_protected_notices(self):
        other = self.manager.register_agent(Agent("Other", "Researcher", self.client))
        preference = await self.manager.set_notification_suppression(SuppressionPreference(scope="all"), actor=self.root)
        with self.assertRaises(ToolPermissionError):
            await self.manager.remove_notification_suppression(preference["preference_id"], actor=other)
        event = self.manager._memory.record_event("permission_changed", agent=self.root, payload={}, persist=False)
        notice_id = await self.manager._activity.deliver_system_event(event)
        self.assertEqual([row.values["notification_id"] for row in self.manager._activity.pending_notices(self.root.agent_id)], [notice_id])

    async def test_native_control_exposes_only_the_current_person(self):
        self.steps(call("set_notification_suppression", {"preference": {"scope": "all"}}), idle())
        admitted = await self.manager.activate_agent(self.root.agent_id)
        await self.wait(admitted)
        preferences = self.manager.list_notification_suppressions(actor=self.root)
        self.assertEqual(len(preferences), 1)
        self.assertTrue(preferences[0]["permanent"])

    async def test_host_interaction_defers_committed_mail_without_waking_the_agent(self):
        self.manager = self.make_manager(self.root, durable=True)
        prompt = "Order the lab notes."
        await self.manager.set_notification_suppression(SuppressionPreference(scope="all"), actor=self.root)
        result = await asyncio.wait_for(self.manager.execute_agent_interaction(self.root, prompt), 10)
        self.assertIs(result.status, InteractionStatus.DEFERRED)
        self.assertIsNone(result.invocation_id)
        self.assertIsNone(result.answer)
        self.assertFalse(self.records("activity_admissions"))
        self.assertFalse(self.records("notification_claims"))
        self.assertFalse(self.client.requests)
        self.assertEqual(self.manager.open_agent_mail(result.message_id, actor=self.root)["payload"]["text"], prompt)

        await self.manager.load_state(self.manager.db_path)
        mail, = self.manager.list_agent_inbox(result.agent_id)
        self.assertEqual(mail.message_id, result.message_id)
        self.assertEqual(mail.payload["text"], prompt)
        self.assertFalse(self.records("activity_admissions"))

    async def test_suppression_committed_while_host_admission_is_queued_prevents_the_wake(self):
        activity = self.manager._activity
        acquire = activity.lock.acquire
        handoff = AsyncBarrier()

        async def wait_at_admission():
            if asyncio.current_task().get_name().startswith("att-interact-"):
                await handoff.pause()
            return await acquire()

        with patch.object(activity.lock, "acquire", wait_at_admission):
            observing = asyncio.create_task(self.manager.execute_agent_interaction(self.root, "Review later."))
            try:
                await handoff.wait_entered()
                await self.manager.set_notification_suppression(SuppressionPreference(scope="all"), actor=self.root)
                result = await asyncio.wait_for(observing, 10)
                self.assertIs(result.status, InteractionStatus.DEFERRED)
            finally:
                handoff.release()
                if not observing.done():
                    observing.cancel()
                    await asyncio.gather(observing, return_exceptions=True)
            await self.settle()
        self.assertFalse(self.records("activity_admissions"))
        self.assertFalse(self.client.requests)

    async def test_suppression_after_frame_capture_keeps_instruction_out_of_provider_input(self):
        ongoing, dispatch = AsyncBarrier(), AsyncBarrier()
        stopping = idle()
        self.client.steps.extend((ModelStep(LLMResponse(text="Unrelated work."), ongoing), ModelStep(stopping)))
        admitted = await self.manager.activate_agent(self.root.agent_id)
        await ongoing.wait_entered()
        activity = self.manager._activity
        call_provider = activity.models.bounded_call
        prompt = "Withheld instruction."

        async def pause_with_captured_instruction(session, *args):
            if session.frame_instructions and not dispatch.released.is_set():
                await dispatch.pause()
            return await call_provider(session, *args)

        with patch.object(activity.models, "bounded_call", pause_with_captured_instruction):
            observing = asyncio.create_task(self.manager.execute_agent_interaction(self.root, prompt))
            try:
                async with asyncio.timeout(10):
                    while not self.manager.list_agent_inbox(self.root.agent_id):
                        await asyncio.sleep(0)
                ongoing.release()
                await dispatch.wait_entered()
                await self.manager.set_notification_suppression(SuppressionPreference(scope="all"), actor=self.root)
                result = await asyncio.wait_for(observing, 10)
                self.assertIs(result.status, InteractionStatus.DEFERRED)
                self.assertNotIn(prompt, repr(self.root.messages))
            finally:
                ongoing.release()
                dispatch.release()
                if not observing.done():
                    observing.cancel()
                    await asyncio.gather(observing, return_exceptions=True)
            await self.wait(admitted)
        await self.settle()
        self.assertNotIn(prompt, repr(self.client.requests))
        self.assertNotIn(prompt, repr(self.root.message_history))
        claim, = self.records("notification_claims")
        self.assertEqual(claim.values["notification_id"], f"NOTICE-{result.message_id}")
        self.assertEqual(claim.values["status"], "reserved")
        outbound = self.client.requests[-1]
        actual_input = _count_request_input_tokens(
            self.manager, "fixture", outbound.prompt, outbound.system_instruction, outbound.tools,
        )
        unsent, completed = self.records("model_token_claims")[-2:]
        self.assertEqual(unsent.values["settlement"], "confirmed_unsent")
        self.assertEqual(completed.values["prompt_budget"], actual_input)
        self.assertEqual(
            completed.values["actual_usage"], actual_input + activity.models.estimated_output_usage(stopping, "fixture"),
        )

    async def test_late_suppression_preserves_sleep_when_only_the_host_instruction_would_wake(self):
        self.steps(call("set_activity_intent", {"intent": {"kind": "sleep", "countdown": {"minutes": 10}}}), idle())
        admission = await self.manager.activate_agent(self.root.agent_id)
        await self.wait(admission, "sleep")
        activity = self.manager._activity
        original_deadline = activity.sessions[self.root.agent_id].sleep_deadline
        sleep_plan, = self.records("sleep_plans")
        handoff = AsyncBarrier()
        dispatch = activity.models.bounded_call

        async def pause_provider(*args):
            await handoff.pause()
            return await dispatch(*args)

        with patch.object(activity.models, "bounded_call", pause_provider):
            observing = asyncio.create_task(self.manager.execute_agent_interaction(self.root, "Read these notes."))
            try:
                await handoff.wait_entered()
                await self.manager.set_notification_suppression(SuppressionPreference(scope="all"), actor=self.root)
                result = await asyncio.wait_for(observing, 10)
                self.assertIs(result.status, InteractionStatus.DEFERRED)
            finally:
                handoff.release()
            await self.settle()
        self.assertEqual(len(self.client.requests), 1)
        self.assertEqual(self.manager.inspect_agent_activity(self.root.agent_id).intent, "sleep")
        self.assertEqual(activity.sessions[self.root.agent_id].sleep_deadline, original_deadline)
        self.assertEqual(self.records("sleep_plans"), [sleep_plan])
        self.assertEqual(self.records("activity_admissions")[-1].values["disposition"], "cancelled")
        self.assertEqual(self.records("model_token_claims")[-1].values["settlement"], "confirmed_unsent")
        timer = activity.timers[self.root.agent_id]
        self.clock.advance(600)
        await asyncio.wait_for(timer, 10)
        await self.settle()
        self.assertEqual(len(self.client.requests), 2)
        self.assertNotIn("Read these notes.", repr(self.client.requests[-1].prompt))
        self.assertEqual(self.records("sleep_plans")[0].values["status"], "expired")

    async def test_explicit_activation_coalesces_with_preparation_for_a_suppressed_instruction(self):
        self.steps(idle())
        activity = self.manager._activity
        handoff = AsyncBarrier()
        dispatch = activity.models.bounded_call

        async def pause_provider(*args):
            if not handoff.released.is_set():
                await handoff.pause()
            return await dispatch(*args)

        prompt = "Instruction suppressed before entry."
        with patch.object(activity.models, "bounded_call", pause_provider):
            observing = asyncio.create_task(self.manager.execute_agent_interaction(self.root, prompt))
            try:
                await handoff.wait_entered()
                await self.manager.set_notification_suppression(SuppressionPreference(scope="all"), actor=self.root)
                self.assertIs((await asyncio.wait_for(observing, 10)).status, InteractionStatus.DEFERRED)
                admission = await self.manager.activate_agent(self.root.agent_id)
                self.assertEqual(admission.status, "COALESCED")
            finally:
                handoff.release()
            await self.wait(admission)
        await self.settle()
        self.assertEqual(len(self.records("activity_admissions")), 1)
        self.assertEqual(len(self.client.requests), 1)
        self.assertNotIn(prompt, repr(self.client.requests[0].prompt))

    async def test_restore_does_not_wake_a_sleeping_agent_from_preparation_without_dispatch(self):
        self.manager = self.make_manager(self.root, durable=True)
        self.manager.register_runtime_clock(self.clock)
        self.steps(call("set_activity_intent", {"intent": {"kind": "sleep", "countdown": {"minutes": 10}}}))
        admission = await self.manager.activate_agent(self.root.agent_id)
        await self.wait(admission, "sleep")
        reserve = self.manager.token_budget.reserve_request
        queued = AsyncBarrier()

        async def pause_reservation(*args, **kwargs):
            await queued.pause()
            return await reserve(*args, **kwargs)

        path = str(Path(self.workspace.name) / "preparation.sqlite")
        with patch.object(self.manager.token_budget, "reserve_request", pause_reservation):
            observing = asyncio.create_task(self.manager.execute_agent_interaction(self.root, "Held before quota."))
            try:
                await queued.wait_entered()
                await self.manager.set_notification_suppression(SuppressionPreference(scope="all"), actor=self.root)
                result = await asyncio.wait_for(observing, 10)
                self.assertIs(result.status, InteractionStatus.DEFERRED)
                await self.manager.save_state(path)
            finally:
                queued.release()
            await self.settle()

        client = ScriptedModelClient()
        config = ATTConfig(workspace_root=str(Path(self.workspace.name) / "restored"), tool_calling_mode="native")
        async with ATTManager(Agent("Restorer", "Reader", client), config, persistence_mode="volatile") as restored:
            restored.register_llm_client("fixture", client)
            await restored.load_state(path)
            self.assertEqual(restored.inspect_agent_activity(result.agent_id).intent, "sleep")
            self.assertEqual(restored.list_agent_inbox(result.agent_id)[0].message_id, result.message_id)
            self.assertFalse(client.requests)
            self.assertFalse([row for row in restored._records.snapshot() if row.table_name == "recovery_incidents"])

    async def test_quota_wait_recalculates_after_an_instruction_is_suppressed(self):
        ongoing, reserving = AsyncBarrier(), AsyncBarrier()
        self.client.steps.extend((ModelStep(LLMResponse(text="Unrelated work."), ongoing), ModelStep(idle())))
        config = self.manager.config
        config.failover_policy = "none"
        config.model_max_output_tokens["fixture"] = 20
        activity = self.manager._activity
        reserve = self.manager.token_budget.reserve_request
        prompt = "Material for the Host interaction. " * 4000
        plan = []

        async def pause_reservation(request, input_tokens, output_tokens, **kwargs):
            if activity.sessions[self.root.agent_id].frame_instructions and not plan:
                plan.append(input_tokens + output_tokens)
                await reserving.pause()
            return await reserve(request, input_tokens, output_tokens, **kwargs)

        with patch.object(self.manager.token_budget, "reserve_request", pause_reservation):
            admission = await self.manager.activate_agent(self.root.agent_id)
            await ongoing.wait_entered()
            observing = asyncio.create_task(self.manager.execute_agent_interaction(self.root, prompt))
            try:
                async with asyncio.timeout(10):
                    while not self.manager.list_agent_inbox(self.root.agent_id):
                        await asyncio.sleep(0)
                ongoing.release()
                await reserving.wait_entered()
                prior_usage = self.records("model_token_claims")[0].values["actual_usage"]
                available = plan[0] - self.manager.count_tokens(prompt, "fixture") + 500
                self.assertLess(available, plan[0])
                config.model_token_limits["fixture"] = prior_usage + available
                await self.manager.set_notification_suppression(SuppressionPreference(scope="all"), actor=self.root)
                result = await asyncio.wait_for(observing, 10)
                self.assertIs(result.status, InteractionStatus.DEFERRED)
            finally:
                ongoing.release()
                reserving.release()
            await self.wait(admission)
        await self.settle()
        self.assertEqual(len(self.client.requests), 2)
        self.assertNotIn("Material for the Host interaction.", repr(self.client.requests[-1].prompt))
        self.assertFalse(self.records("model_availability"))
        charge = self.records("model_token_claims")[-1].values
        self.assertLessEqual(charge["prompt_budget"] + charge["output_budget"], available)

    async def test_invalid_response_to_presented_instruction_keeps_the_answer_observer(self):
        responding = AsyncBarrier()
        invalid = LLMResponse(
            tool_calls=[ToolCall("duplicate", "set_activity_intent", {}), ToolCall("duplicate", "set_activity_intent", {})],
            usage={"total_tokens": 17},
        )
        self.client.steps.extend((ModelStep(invalid, responding),
                                  ModelStep(LLMResponse(text="Corrected answer.")), ModelStep(idle())))
        prompt = "The provider received this instruction."
        observing = asyncio.create_task(self.manager.execute_agent_interaction(self.root, prompt))
        try:
            await responding.wait_entered()
            await self.manager.set_notification_suppression(SuppressionPreference(scope="all"), actor=self.root)
            self.assertFalse(observing.done())
        finally:
            responding.release()
        result = await asyncio.wait_for(observing, 10)
        await self.settle()
        self.assertIs(result.status, InteractionStatus.COMPLETED)
        self.assertEqual(result.answer, "Corrected answer.")
        self.assertIn(prompt, repr(self.client.requests[1].prompt))
        request = self.records("model_requests")[0].values
        claim, = self.records("notification_claims")
        self.assertEqual(request["outcome"], "failed")
        self.assertEqual(claim.values["model_request_id"], request["model_request_id"])
        self.assertEqual(claim.values["status"], "presented")

    async def test_possible_send_without_a_response_is_incomplete_when_suppressed(self):
        responding = AsyncBarrier()
        unknown = TransientLLMError("The sent request lost its connection.")
        unknown.request_sent = True
        self.manager._activity.models.jitter = lambda low, high: low
        self.client.steps.extend((ModelStep(unknown, responding), ModelStep(idle())))
        prompt = "Instruction with an unconfirmed presentation."
        observing = asyncio.create_task(self.manager.execute_agent_interaction(self.root, prompt))
        try:
            await responding.wait_entered()
            await self.manager.set_notification_suppression(SuppressionPreference(scope="all"), actor=self.root)
            self.assertFalse(observing.done())
        finally:
            responding.release()
        result = await asyncio.wait_for(observing, 10)
        await self.settle()
        self.assertIs(result.status, InteractionStatus.INCOMPLETE)
        self.assertEqual(result.error_kind, "presentation_unconfirmed")
        self.assertNotIn(prompt, repr(self.client.requests[1].prompt))
        self.assertEqual(self.records("notification_claims")[0].values["status"], "uncertain")

    async def test_malformed_handler_response_retains_presentation_and_usage(self):
        responding = AsyncBarrier()
        requests = []

        async def handler(model_name, prompt, **kwargs):
            requests.append(prompt)
            if len(requests) == 1:
                await responding.pause()
                return {
                    "tool_calls": [{"id": "invalid", "name": "set_activity_intent", "arguments": "{"}],
                    "usage": {"total_tokens": 17},
                }
            if len(requests) == 2:
                return "Corrected handler answer."
            return idle()

        self.manager.register_model("default", {})
        self.manager.register_generator_handler(handler)
        actor = self.manager.register_agent(Agent("Forwarded", "Reviewer", ManagerDefaultClientAdapter(self.manager)))
        instruction = "The generator handler received this instruction."
        observing = asyncio.create_task(self.manager.execute_agent_interaction(actor, instruction))
        try:
            await responding.wait_entered()
            await self.manager.set_notification_suppression(SuppressionPreference(scope="all"), actor=actor)
            self.assertFalse(observing.done())
        finally:
            responding.release()
        result = await asyncio.wait_for(observing, 10)
        await self.settle()
        self.assertIs(result.status, InteractionStatus.COMPLETED)
        self.assertEqual(result.answer, "Corrected handler answer.")
        self.assertIn(instruction, repr(requests[1]))
        claim, = self.records("notification_claims")
        self.assertEqual(claim.values["status"], "presented")
        usage = next(row for row in self.records("model_token_claims")
                     if row.values["model_request_id"] == claim.values["model_request_id"])
        self.assertEqual(usage.values["actual_usage"], 17)

    async def test_suppression_after_provider_entry_does_not_defer_the_presented_instruction(self):
        responding = AsyncBarrier()
        self.client.steps.extend((ModelStep(LLMResponse(text="Observed answer."), responding), ModelStep(idle())))
        prompt = "Already presented to the model."
        observing = asyncio.create_task(self.manager.execute_agent_interaction(self.root, prompt))
        try:
            await responding.wait_entered()
            await self.manager.set_notification_suppression(SuppressionPreference(scope="all"), actor=self.root)
            self.assertFalse(observing.done())
        finally:
            responding.release()
        result = await asyncio.wait_for(observing, 10)
        await self.settle()
        self.assertIs(result.status, InteractionStatus.COMPLETED)
        self.assertEqual(result.answer, "Observed answer.")
        self.assertEqual(result.message_id, self.root.agent_inbox[0]["message_id"])
        self.assertIn(prompt, repr(self.client.requests[0].prompt))
        self.assertIn(prompt, repr(self.root.message_history))

    async def test_short_suppression_during_an_unsent_attempt_preserves_the_pending_instruction(self):
        attempting = AsyncBarrier()
        error = TransientLLMError("The adapter could not submit the request.")
        error.request_sent = False
        self.manager._activity.models.jitter = lambda low, high: low
        self.manager.config.activity.llm.max_retries = 1
        self.client.steps.extend((
            ModelStep(error, attempting),
            ModelStep(LLMResponse(text="Answered on the next attempt.")),
            ModelStep(idle()),
        ))
        prompt = "Retry the original instruction when possible."
        observing = asyncio.create_task(self.manager.execute_agent_interaction(self.root, prompt))
        try:
            await attempting.wait_entered()
            preference = await self.manager.set_notification_suppression(SuppressionPreference(scope="all"), actor=self.root)
            await self.manager.remove_notification_suppression(preference["preference_id"], actor=self.root)
            self.assertFalse(observing.done())
            self.assertFalse(self.records("notification_summary_items"))
        finally:
            attempting.release()
        result = await asyncio.wait_for(observing, 10)
        await self.settle()
        self.assertIs(result.status, InteractionStatus.COMPLETED)
        self.assertEqual(result.answer, "Answered on the next attempt.")
        self.assertIn(prompt, repr(self.client.requests[1].prompt))
        self.assertEqual(
            [row.values["status"] for row in self.records("notification_claims")], ["reserved", "presented"]
        )

    async def test_countdown_sampler_persists_elapsed_sleep_without_an_explicit_save(self):
        self.steps(call("set_activity_intent", {"intent": {"kind": "sleep", "countdown": {"minutes": 5}}}))
        admission = await self.manager.activate_agent(self.root.agent_id)
        await self.wait(admission, "sleep")
        async with asyncio.timeout(10):
            while self.clock.pending_waits < 2:
                await asyncio.sleep(0)
        self.clock.advance(60)
        async with asyncio.timeout(10):
            while self.records("sleep_plans")[0].values["remaining_seconds"] != 240:
                await asyncio.sleep(0)
        self.assertEqual(self.records("sleep_plans")[0].values["remaining_seconds"], 240)
