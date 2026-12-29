"""Persistent claims, bounded retries, and unacknowledged local provider waits."""

import asyncio
import sqlite3
from collections import UserDict
from contextlib import closing
from types import MappingProxyType
from unittest.mock import patch

from ai_team_team import LLMResponse, TransientLLMError
from test.test_att.test_runtime_contracts._fixtures import AsyncBarrier, ModelStep

from ._support import ActivityTestCase, idle


async def observed(predicate):
    async with asyncio.timeout(10):
        while not predicate():
            await asyncio.sleep(0)


class ModelRequestTests(ActivityTestCase):
    async def test_presentation_and_invocation_end_follow_the_accepted_model_settlement(self):
        await self.manager.close()
        self.manager = self.make_manager(self.root, durable=True)
        self.clock.advance(1000)
        self.manager.register_runtime_clock(self.clock)
        provider = AsyncBarrier()
        self.client.steps.append(ModelStep(idle(), provider))
        settle = self.manager.token_budget.settle_claim

        async def roll_back_after_settlement(*args, **kwargs):
            await settle(*args, **kwargs)
            self.clock.move_wall_back(75)

        await self.manager.deliver_agent_mail(self.root.agent_id, message_type="note", payload={})
        with patch.object(self.manager.token_budget, "settle_claim", roll_back_after_settlement):
            admission = await self.manager.activate_agent(self.root.agent_id)
            try:
                await provider.wait_entered()
                self.clock.advance(5)
            finally:
                provider.release()
            await self.wait(admission)
            await self.settle()

        with closing(sqlite3.connect(self.manager.db_path)) as database:
            self.assertEqual(database.execute("SELECT dispatched_at FROM model_requests").fetchone(), (1000.0,))
            self.assertEqual(database.execute("SELECT settled_at FROM model_token_claims").fetchone(), (1005.0,))
            self.assertEqual(database.execute("SELECT status, observed_at FROM notification_claims").fetchone(),
                             ("presented", 1005.0))
            self.assertEqual(database.execute("SELECT boundary_at FROM activity_invocations").fetchone(), (1005.0,))

    async def test_successful_claim_settlement_uses_the_registered_clock(self):
        self.clock.advance(3_000_000_000)
        self.manager.register_runtime_clock(self.clock)
        response = idle()
        response.usage = {"total_tokens": 17}
        self.steps(response)

        admission = await self.manager.activate_agent(self.root.agent_id)
        await self.wait(admission)

        claim, = self.records("model_token_claims")
        request, = self.records("model_requests")
        self.assertEqual(claim.values["settled_at"], self.clock.wall_time())
        self.assertGreaterEqual(claim.values["settled_at"], request.values["dispatched_at"])
        self.assertEqual(claim.values["actual_usage"], 17)

    async def test_read_only_usage_mapping_settles_reported_input_and_output(self):
        self.manager.config.model_token_limits["fixture"] = 1_000_000
        response = idle()
        response.usage = MappingProxyType({"input_tokens": 42, "output_tokens": 0})
        self.steps(response)

        admission = await self.manager.activate_agent(self.root.agent_id)
        await self.wait(admission)

        claim, = self.records("model_token_claims")
        self.assertEqual((claim.values["settlement"], claim.values["actual_usage"]), ("known_usage", 42))
        self.assertEqual(self.manager.token_budget.available("fixture"), 1_000_000 - 42)

    async def test_provider_failure_settles_usage_in_an_observed_mapping_response(self):
        from ai_team_team.core.manager.activity.values import ModelUnavailable

        self.manager.config.activity.llm.max_retries = 0
        self.manager.config.model_token_limits["fixture"] = 1_000_000
        self.manager.register_runtime_clock(self.clock)
        error = TransientLLMError("Synthetic provider failure with reported usage")
        error.observed_response = UserDict({"usage": UserDict({"total_token_count": 42})})
        self.steps(error)

        admission = await self.manager.activate_agent(self.root.agent_id)
        with self.assertRaises(ModelUnavailable):
            await self.wait(admission)

        claim, = self.records("model_token_claims")
        request, = self.records("model_requests")
        self.assertEqual(request.values["outcome"], "failed")
        self.assertEqual((claim.values["settlement"], claim.values["actual_usage"]), ("known_usage", 42))
        self.assertEqual(self.manager.token_budget.available("fixture"), 1_000_000 - 42)

    async def test_confirmed_unsent_settles_mail_selection_without_marking_presentation(self):
        from ai_team_team.core.manager.activity.values import ModelUnavailable

        self.manager.config.activity.llm.max_retries = 0
        self.clock.advance(1000)
        self.manager.register_runtime_clock(self.clock)
        error = TransientLLMError("provider confirmed no send")
        error.request_sent = False
        dispatch = AsyncBarrier()
        self.client.steps.append(ModelStep(error, dispatch))
        receipt = await self.manager.deliver_agent_mail(self.root.agent_id, message_type="note", payload={})
        admission = await self.manager.activate_agent(self.root.agent_id)
        try:
            await dispatch.wait_entered()
            dispatched_at = self.records("model_requests")[0].values["dispatched_at"]
            self.clock.move_wall_back(75)
        finally:
            dispatch.release()
        with self.assertRaises(ModelUnavailable):
            await self.wait(admission)
        request = self.records("model_requests")[0]
        self.assertEqual(request.values["dispatch_state"], "confirmed_unsent")
        self.assertIsNone(request.values["dispatched_at"])
        claim = self.records("model_token_claims")[0]
        self.assertEqual(claim.values["settlement"], "confirmed_unsent")
        self.assertEqual(claim.values["settled_at"], dispatched_at)
        notice = next(row for row in self.records("notification_claims") if row.values["notification_id"] in receipt.notification_ids)
        self.assertEqual(notice.values["status"], "reserved")
        self.assertIsNone(self.root.agent_inbox[0]["read_at"])

    async def test_accepted_usage_overrun_emits_factual_event_and_blocks_new_requests(self):
        limit = 1_000_000
        self.manager.config.model_token_limits["fixture"] = limit
        events = []
        self.manager.on_system_event = lambda event, data: events.append((event, data))
        response = idle()
        response.usage = {"total_tokens": limit + 7}
        self.steps(response)
        admission = await self.manager.activate_agent(self.root.agent_id)
        await self.wait(admission)
        await self.manager.flush_callbacks()
        overrun = [data for event, data in events if event == "token_budget_overrun"]
        self.assertEqual(len(overrun), 1)
        self.assertEqual(overrun[0]["actual_usage"], limit + 7)
        self.assertEqual(overrun[0]["settled_usage"], limit + 7)
        self.assertEqual(self.manager.token_budget.available("fixture"), 0)

    async def test_full_jitter_bounds_per_model_deadline_and_exact_framework_attempts(self):
        self.manager.register_runtime_clock(self.clock)
        policy = self.manager.config.activity.llm
        policy.max_retries = 2
        policy.backoff_base_seconds = 1.0
        policy.backoff_cap_seconds = 1.5
        policy.model_timeouts["fixture"] = 7.0
        ranges = []

        def minimum_jitter(low, high):
            ranges.append((low, high))
            return low

        self.manager._activity.models.jitter = minimum_jitter
        self.steps(TransientLLMError("Synthetic first attempt"), TransientLLMError("Synthetic second attempt"), idle())
        admission = await self.manager.activate_agent(self.root.agent_id)
        await self.wait(admission)
        self.assertEqual(ranges, [(0, 1.0), (0, 1.5)])
        self.assertEqual(len(self.client.requests), 3)
        self.assertEqual([row.values["request_budget"] for row in self.records("model_requests")], [7.0, 7.0, 7.0])
        self.assertEqual([row.values["attempt_index"] for row in self.records("model_requests")], [1, 2, 3])
        self.assertEqual(self.client.unexpected_requests, 0)

    async def test_transient_exhaustion_obeys_the_configured_recovery_admission_delay(self):
        from ai_team_team.core.manager.activity.values import ModelUnavailable
        self.manager.register_runtime_clock(self.clock)
        self.manager.config.activity.llm.max_retries = 0
        self.steps(TransientLLMError("Synthetic unavailable provider"), idle())
        admission = await self.manager.activate_agent(self.root.agent_id)
        with self.assertRaises(ModelUnavailable):
            await self.wait(admission)
        self.assertEqual(self.records("model_availability")[0].values["earliest_admission_at"], 60.0)
        self.clock.advance(59)
        self.assertEqual(len(self.client.requests), 1)
        self.clock.advance(1)
        await observed(lambda: len(self.client.requests) == 2)
        await self.settle()
        self.assertEqual(self.manager.inspect_agent_activity(self.root.agent_id).intent, "idle")
        self.assertEqual(self.client.maximum_in_flight, 1)

    async def test_explicit_input_and_schema_are_reserved_and_usage_settles_once(self):
        self.manager.config.model_token_limits["fixture"] = 1_000_000
        self.manager.config.model_max_output_tokens["fixture"] = 20
        response = idle()
        response.usage = {"total_tokens": 17}
        self.steps(response)
        admission = await self.manager.activate_agent(self.root.agent_id)
        await self.wait(admission)
        claims = self.records("model_token_claims")
        self.assertEqual(len(claims), 1)
        self.assertGreater(claims[0].values["prompt_budget"], 100)
        self.assertEqual(claims[0].values["output_budget"], 20)
        self.assertEqual(claims[0].values["settlement"], "known_usage")
        self.assertEqual(claims[0].values["actual_usage"], 17)
        self.assertEqual(self.manager.token_budget.available("fixture"), 1_000_000 - 17)
        self.assertEqual(self.client.requests[0].max_output_tokens, 20)
        self.assertEqual(self.records("model_requests")[0].values["outcome"], "completed")

    async def test_disabled_budget_stops_before_dispatch_and_requires_remediation(self):
        self.manager.config.model_token_limits["fixture"] = 0
        admission = await self.manager.activate_agent(self.root.agent_id)
        from ai_team_team.core.manager.activity.values import ModelUnavailable

        with self.assertRaises(ModelUnavailable):
            await self.wait(admission)
        self.assertFalse(self.client.requests)
        self.assertEqual(
            self.manager.inspect_agent_activity(self.root.agent_id).intent, "continuing"
        )
        self.assertEqual(
            self.records("model_availability")[0].values["status"], "remediation_required"
        )

    async def test_provider_wait_overrides_jitter_cap_and_refreshes_arrivals_on_retry(self):
        self.manager.register_runtime_clock(self.clock)
        self.manager._activity.models.jitter = lambda low, high: high
        error = TransientLLMError("Synthetic rate limit")
        error.retry_after = 90
        self.steps(error, idle())
        admission = await self.manager.activate_agent(self.root.agent_id)
        await observed(
            lambda: (
                self.records("model_requests")
                and self.records("model_requests")[0].values["outcome"] == "failed"
            )
        )
        await observed(lambda: self.clock.pending_waits == 1)
        receipt = await self.manager.deliver_agent_mail(
            self.root.agent_id, message_type="note", payload={}
        )
        self.clock.advance(89)
        self.assertEqual(len(self.client.requests), 1)
        self.clock.advance(1)
        await self.wait(admission)
        self.assertEqual(len(self.client.requests), 2)
        self.assertIn(receipt.message_id, str(self.client.requests[1].prompt))
        self.assertEqual(
            [row.values["attempt_index"] for row in self.records("model_requests")], [1, 2]
        )

    async def test_provider_wait_beyond_sequence_budget_defers_without_early_dispatch(self):
        self.manager.register_runtime_clock(self.clock)
        error = TransientLLMError("Synthetic rate limit")
        error.retry_after = 900
        self.steps(error, idle())
        admission = await self.manager.activate_agent(self.root.agent_id)
        from ai_team_team.core.manager.activity.values import ModelUnavailable

        with self.assertRaises(ModelUnavailable):
            await self.wait(admission)
        availability = self.records("model_availability")[0]
        self.assertEqual(availability.values["earliest_admission_at"], 900)
        self.assertEqual(self.records("model_requests")[0].values["earliest_retry_at"], 900)
        self.clock.advance(899)
        self.assertEqual(len(self.client.requests), 1)
        self.clock.advance(1)
        await observed(lambda: len(self.client.requests) == 2)
        await self.settle()
        self.assertEqual(self.manager.inspect_agent_activity(self.root.agent_id).intent, "idle")

    async def test_permanent_provider_error_has_no_periodic_recovery(self):
        self.manager.register_runtime_clock(self.clock)
        self.steps(ValueError("Synthetic invalid provider configuration"))
        admission = await self.manager.activate_agent(self.root.agent_id)
        from ai_team_team.core.manager.activity.values import ModelUnavailable

        with self.assertRaises(ModelUnavailable):
            await self.wait(admission)
        self.clock.advance(10_000)
        self.assertFalse(self.manager._activity.timers)
        self.assertEqual(len(self.client.requests), 1)
        with self.assertRaises(ModelUnavailable):
            await self.manager.activate_agent(self.root.agent_id)

    async def test_timeout_preserves_unknown_usage_and_never_overlaps_a_live_local_request(self):
        self.manager.register_runtime_clock(self.clock)
        self.manager.config.activity.llm.max_retries = 0
        self.manager.config.activity.llm.request_timeout_seconds = 1.0
        entered, release = asyncio.Event(), asyncio.Event()
        calls, maximum, active = 0, 0, 0

        class Uncooperative:
            def supports_output_token_limit(self):
                return True

            async def generate(inner, **kwargs):
                nonlocal calls, maximum, active
                calls += 1
                active += 1
                maximum = max(maximum, active)
                try:
                    if calls == 1:
                        entered.set()
                        while not release.is_set():
                            try:
                                await release.wait()
                            except asyncio.CancelledError:
                                continue
                        return LLMResponse(text="LATE_OUTPUT_MUST_NOT_ENTER_MEMORY")
                    return idle()
                finally:
                    active -= 1

        client = Uncooperative()
        self.manager.register_llm_client("uncooperative", client)
        self.root.llm_client = client
        self.manager.config.model_token_limits["uncooperative"] = 1_000_000
        self.manager.config.model_max_output_tokens["uncooperative"] = 10
        try:
            admission = await self.manager.activate_agent(self.root.agent_id)
            await asyncio.wait_for(entered.wait(), 5)
            self.clock.advance(1)
            from ai_team_team.core.manager.activity.values import ModelUnavailable

            with self.assertRaises(ModelUnavailable):
                await self.wait(admission)
            claim = self.records("model_token_claims")[0]
            self.assertEqual(claim.values["settlement"], "unknown_sent")
            self.assertIsNone(claim.values["actual_usage"])
            self.clock.advance(60)
            with self.assertRaises(ModelUnavailable):
                await self.manager.activate_agent(self.root.agent_id)
            self.assertEqual(calls, 1)
            release.set()
            await observed(lambda: calls == 2)
            await self.settle()
            self.assertEqual(maximum, 1)
            self.assertNotIn("LATE_OUTPUT_MUST_NOT_ENTER_MEMORY", str(self.root.messages))
            self.assertNotIn("LATE_OUTPUT_MUST_NOT_ENTER_MEMORY", str(self.root.message_history))
        finally:
            release.set()
            await asyncio.gather(
                *tuple(self.manager._activity.models.tasks), return_exceptions=True
            )

    async def test_close_does_not_wait_for_an_uncooperative_provider(self):
        entered, release = asyncio.Event(), asyncio.Event()

        class NeverUntilReleased:
            async def generate(inner, **kwargs):
                entered.set()
                while not release.is_set():
                    try:
                        await release.wait()
                    except asyncio.CancelledError:
                        continue
                return LLMResponse(text="late after close")

        client = NeverUntilReleased()
        self.manager.register_llm_client("hanging", client)
        self.root.llm_client = client
        try:
            await self.manager.activate_agent(self.root.agent_id)
            await asyncio.wait_for(entered.wait(), 5)
            await asyncio.wait_for(self.manager.close(), 3)
            self.assertTrue(self.manager._closed)
            self.assertFalse(self.manager._activity.workers)
            self.assertEqual(
                self.records("model_token_claims")[0].values["settlement"], "unknown_sent"
            )
        finally:
            release.set()
            await asyncio.gather(
                *tuple(self.manager._activity.models.tasks), return_exceptions=True
            )
        self.assertNotIn("late after close", str(self.root.message_history))
