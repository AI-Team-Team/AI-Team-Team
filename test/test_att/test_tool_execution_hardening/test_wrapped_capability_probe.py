"""Exercise capability decisions through actual handler requests."""

import asyncio
import inspect
import warnings
from unittest.mock import Mock, patch

from ai_team_team import Agent, Tool
from ai_team_team.core.adapters import HandlerClientAdapter, ManagerDefaultClientAdapter
from test.test_att.test_agent_activity._support import ActivityTestCase, idle
from test.test_att.test_runtime_contracts._fixtures import AsyncBarrier


def recording_handler():
    requests = []

    async def handler(model_name, tools=None, max_output_tokens=None, system_instruction=None, **kwargs):
        requests.append((model_name, tools, max_output_tokens, system_instruction))
        response = idle(native=tools is not None)
        response.usage = {"total_tokens": 17}
        return response

    return handler, requests


class WrappedCapabilityProbeTests(ActivityTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.manager.config.tool_calling_mode = "auto"
        self.probe_events = []

        def observe(event, payload):
            if event == "tool_capability_probe_failed":
                self.probe_events.append(payload)

        self.manager.on_system_event = observe

    def default_actor(self):
        return self.manager.register_agent(Agent(
            f"DefaultRoute{len(self.manager.agents)}", "Reviewer", ManagerDefaultClientAdapter(self.manager),
        ))

    def bind_handler(self, alias, handler, *, configured=None):
        self.manager.register_generator_handler(handler)
        self.manager.register_model(alias, {} if configured is None else {"supports_native_tool_calling": configured})
        if alias == "default":
            return self.default_actor()
        team = self.manager.create_agent_team(self.root, parent=self.root, member_configs={
            f"Reviewer{index}": {"model": alias} for index in range(3)
        })
        return team.members[0]

    async def invoke(self, actor):
        self.probe_events.clear()
        admission = await self.manager.activate_agent(actor.agent_id)
        await self.wait(admission)
        await self.settle()
        await self.manager.flush_callbacks()

    def assert_request_protocol(self, request, alias, native):
        self.assertEqual(request[0], alias)
        if native:
            self.assertTrue(request[1])
            self.assertTrue(all(isinstance(tool, Tool) for tool in request[1]))
        else:
            self.assertIsNone(request[1])

    async def test_wrapped_auto_uses_explicit_booleans_and_reports_invalid_probes(self):
        def broken():
            raise RuntimeError("Private probe failure detail")

        async def async_probe():
            return True

        cases = (
            ("true", lambda: True, True, None),
            ("false", lambda: False, False, None),
            ("integer", lambda: 1, False, "TypeError"),
            ("string", lambda: "true", False, "TypeError"),
            ("noncallable", None, False, "TypeError"),
            ("exception", broken, False, "RuntimeError"),
            ("awaitable", async_probe, False, "TypeError"),
        )
        for alias in ("named", "default"):
            handler, requests = recording_handler()
            actor = self.bind_handler(alias, handler, configured=True)
            for index, (case, probe, native, error_type) in enumerate(cases, start=1):
                with self.subTest(alias=alias, case=case):
                    handler.supports_native_tool_calling = probe
                    with warnings.catch_warnings(record=True) as captured:
                        warnings.simplefilter("always", RuntimeWarning)
                        await self.invoke(actor)
                    self.assertEqual(len(requests), index)
                    self.assert_request_protocol(requests[-1], alias, native)
                    expected_events = [] if error_type is None else [{
                        "agent_id": actor.agent_id, "team_id": None, "error_type": error_type,
                    }]
                    self.assertEqual(self.probe_events, expected_events)
                    self.assertFalse(any("never awaited" in str(item.message) for item in captured))

    async def test_missing_probe_uses_only_the_bound_handlers_literal_flag(self):
        self.assertTrue(self.client.supports_native_tool_calling())
        for alias in ("named", "default"):
            for configured in (True, False, None, "true"):
                with self.subTest(alias=alias, configured=configured):
                    handler, requests = recording_handler()
                    actor = self.bind_handler(alias, handler, configured=configured)
                    await self.invoke(actor)
                    self.assertEqual(len(requests), 1)
                    self.assert_request_protocol(requests[0], alias, configured is True)
                    self.assertFalse(self.probe_events)
        self.assertFalse(self.client.requests)

    async def test_default_forwarding_probes_and_calls_root_when_it_is_the_provider(self):
        actor = self.default_actor()
        self.steps(idle())
        await self.invoke(actor)
        self.assertEqual(len(self.client.requests), 1)
        self.assertTrue(self.client.requests[0].tools)
        self.assertEqual(self.records("model_requests")[0].values["model_alias"], "fixture")
        self.assertFalse(self.probe_events)

    async def test_direct_probe_reports_attribute_access_failure(self):
        class BrokenProbe:
            @property
            def supports_native_tool_calling(self):
                raise AttributeError("Private getter failure detail")

        self.assertFalse(self.manager.probe_native_tool_capability(BrokenProbe(), agent=self.root))
        await self.manager.flush_callbacks()
        self.assertEqual(self.probe_events, [{
            "agent_id": self.root.agent_id, "team_id": None, "error_type": "AttributeError",
        }])

    async def test_invalid_probe_preserves_coroutines_owned_by_tasks(self):
        handler, _ = recording_handler()
        adapter = HandlerClientAdapter("named", handler)
        for started in (False, True):
            with self.subTest(started=started):
                entered = asyncio.Event()
                release = asyncio.get_running_loop().create_future()

                async def work():
                    entered.set()
                    return await release

                task = asyncio.create_task(work())
                try:
                    if started:
                        await entered.wait()
                    expected = inspect.CORO_SUSPENDED if started else inspect.CORO_CREATED
                    self.assertEqual(inspect.getcoroutinestate(task.get_coro()), expected)
                    handler.supports_native_tool_calling = task.get_coro
                    self.assertFalse(self.manager.probe_native_tool_capability(adapter, agent=self.root))
                    release.set_result("Task completed normally.")
                    self.assertEqual(await asyncio.wait_for(task, 5), "Task completed normally.")
                finally:
                    if not task.done():
                        task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
        await self.manager.flush_callbacks()
        self.assertEqual([event["error_type"] for event in self.probe_events], ["TypeError", "TypeError"])

    async def test_invalid_probe_closes_fresh_coroutine_attributes_and_returns(self):
        async def value():
            return True

        async def return_coroutine():
            return value()

        class CoroutineAttribute:
            supports_native_tool_calling = value()

        attribute = CoroutineAttribute.supports_native_tool_calling
        producer = asyncio.create_task(return_coroutine())
        returned = await producer
        self.addCleanup(attribute.close)
        self.addCleanup(returned.close)
        handler, _ = recording_handler()
        handler.supports_native_tool_calling = producer.result
        self.assertFalse(self.manager.probe_native_tool_capability(CoroutineAttribute(), agent=self.root))
        self.assertFalse(self.manager.probe_native_tool_capability(HandlerClientAdapter("named", handler), agent=self.root))
        self.assertEqual(inspect.getcoroutinestate(attribute), inspect.CORO_CLOSED)
        self.assertEqual(inspect.getcoroutinestate(returned), inspect.CORO_CLOSED)
        await self.manager.flush_callbacks()
        self.assertEqual([event["error_type"] for event in self.probe_events], ["TypeError", "TypeError"])

    async def test_forced_modes_skip_handler_probe(self):
        handler, requests = recording_handler()
        probe = Mock(side_effect=RuntimeError("The forced mode must skip probing."))
        handler.supports_native_tool_calling = probe
        actor = self.bind_handler("default", handler)
        for mode in ("native", "text_react"):
            with self.subTest(mode=mode):
                self.manager.config.tool_calling_mode = mode
                await self.invoke(actor)
                self.assert_request_protocol(requests[-1], "default", mode == "native")
                self.assertFalse(self.probe_events)
        self.assertEqual(len(requests), 2)
        probe.assert_not_called()

    async def test_invocation_keeps_negotiated_provider_and_quota_alias_after_rebind(self):
        original, original_requests = recording_handler()
        original_probe = Mock(return_value=True)
        original.supports_native_tool_calling = original_probe
        replacement, replacement_requests = recording_handler()
        replacement_probe = Mock(return_value=False)
        replacement.supports_native_tool_calling = replacement_probe
        actor = self.bind_handler("default", original)
        self.manager.config.model_token_limits["default"] = 1_000_000
        self.manager.config.model_max_output_tokens["default"] = 20
        activity = self.manager._activity
        prepare_frame = activity.prepare_frame
        barrier = AsyncBarrier()

        async def pause_before_frame(session):
            await barrier.pause()
            await prepare_frame(session)

        with patch.object(activity, "prepare_frame", pause_before_frame):
            admission = await self.manager.activate_agent(actor.agent_id)
            try:
                await barrier.wait_entered()
                original_probe.assert_called_once_with()
                self.manager.register_generator_handler(replacement)
            finally:
                barrier.release()
            await self.wait(admission)
            await self.settle()

        self.assertEqual(len(original_requests), 1)
        self.assert_request_protocol(original_requests[0], "default", True)
        self.assertEqual(original_requests[0][2], 20)
        self.assertIn("Current model binding: default", original_requests[0][3])
        self.assertFalse(replacement_requests)
        replacement_probe.assert_not_called()
        claim, = self.records("model_token_claims")
        self.assertEqual((claim.values["model_alias"], claim.values["actual_usage"]), ("default", 17))
        self.assertEqual(self.manager.token_budget.available("default"), 1_000_000 - 17)

        await self.invoke(actor)
        self.assertEqual(len(replacement_requests), 1)
        self.assert_request_protocol(replacement_requests[0], "default", False)
        replacement_probe.assert_called_once_with()
        self.assertEqual(self.manager.token_budget.available("default"), 1_000_000 - 34)
        self.assertFalse(self.probe_events)
