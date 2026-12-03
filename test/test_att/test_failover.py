"""A parent remedy is an independent bounded case, never a nested discussion."""

import asyncio
from pathlib import Path
from unittest.mock import patch

from ai_team_team import Agent, TokenLimitExceededError
from ai_team_team.core.adapters import ManagerDefaultClientAdapter
from test.async_waits import wait_for_runtime
from test.governance_client import PersonalGovernanceClient, settle_governance_activity, submit_case_ballots
from test.test_att.test_agent_activity._support import ActivityTestCase, idle
from test.test_att.test_runtime_contracts._fixtures import AsyncBarrier, ModelStep, ScriptedModelClient


class TestATTFailover(ActivityTestCase):
    def exhausted(self):
        error = TokenLimitExceededError("The configured model quota is exhausted.")
        error.required_tokens = 1
        return error

    def setup_models(self, *, respond=True):
        governor = PersonalGovernanceClient(native=True, model_alias="replacement", respond=respond)
        limited = ScriptedModelClient()
        replacement = ScriptedModelClient(*(ModelStep(idle()) for _ in range(8)))
        self.root.llm_client = governor
        self.manager.llm_clients.pop("fixture")
        self.manager.register_llm_client("governor", governor)
        self.manager.register_llm_client("limited", limited)
        self.manager.register_llm_client("replacement", replacement)
        self.manager.config.model_token_limits["limited"] = 0
        self.manager.config.failover_policy = "parent"
        return limited, replacement

    def child(self, parent=None):
        return self.manager.create_agent_team(self.root, parent=parent,
            member_configs={name: {"model": "limited"} for name in ("A", "B", "C")})

    def forwarded_child(self, handler):
        team = self.child(self.root)
        person = team.members[0]
        person.llm_client = ManagerDefaultClientAdapter(self.manager)
        self.manager.register_model("default", {})
        self.manager.config.model_token_limits["default"] = 0
        self.manager.register_generator_handler(handler)
        return team, person

    async def test_disabled_remedy_leaves_the_person_and_quota_unchanged(self):
        limited, _ = self.setup_models()
        self.manager.config.failover_policy = "none"
        team = self.child(self.root)
        person = team.members[0]
        result = await self.manager.request_model_resource(person, team, self.exhausted())
        self.assertEqual(result.status, "UNAVAILABLE")
        self.assertIs(person.llm_client, limited)
        self.assertFalse(self.records("resource_decisions"))

    async def test_auto_is_an_independent_policy_using_the_same_atomic_ledger(self):
        limited, replacement = self.setup_models()
        self.manager.config.failover_policy = "auto"
        self.manager.config.model_token_limits["governor"] = 0
        team = self.child()
        person = team.members[0]
        result = await self.manager.request_model_resource(person, team, self.exhausted())
        self.assertEqual(result.status, "APPLIED")
        self.assertIs(person.llm_client, replacement)
        self.assertFalse(self.manager._governance.cases)
        self.assertFalse(self.records("resource_decisions"))

    async def test_parent_team_requires_every_explicit_ballot_before_alias_application(self):
        _, replacement = self.setup_models()
        parent = self.manager.create_agent_team(self.root)
        child = self.child(parent)
        person = child.members[0]
        before = person.agent_id, person.private_doc_library_id
        result = await self.manager.request_model_resource(person, child, self.exhausted())
        self.assertEqual(result.status, "PENDING")
        await settle_governance_activity(self.manager)
        row = self.manager._records.index[("resource_decisions", (result.attempt_id,))]
        self.assertEqual(row.values["status"], "applied")
        self.assertIs(person.llm_client, replacement)
        self.assertEqual((person.agent_id, person.private_doc_library_id), before)
        case = self.manager._governance.cases[row.values["decision_case_id"]]
        self.assertEqual(case.principal.kind, "agent_team")
        self.assertEqual(len(case.ballots), 3)
        self.assertFalse(any(key.startswith("deadline:") and not task.done() for key, task in self.manager._failover.tasks.items()))

    async def test_explicit_root_agent_votes_as_itself_not_as_a_team_replacement(self):
        self.setup_models()
        child = self.child(self.root)
        result = await self.manager.request_model_resource(child.members[0], child, self.exhausted())
        await settle_governance_activity(self.manager)
        row = self.manager._records.index[("resource_decisions", (result.attempt_id,))]
        case = self.manager._governance.cases[row.values["decision_case_id"]]
        self.assertEqual((case.principal.kind, case.principal.principal_id), ("agent", self.root.agent_id))
        self.assertEqual(case.voter_agent_ids, [self.root.agent_id])
        self.assertEqual(row.values["status"], "applied")

    async def test_no_parent_and_self_parent_fail_closed_without_an_automatic_fallback(self):
        self.setup_models()
        child = self.child()
        person = child.members[0]
        result = await self.manager.request_model_resource(person, child, self.exhausted())
        self.assertEqual(result.status, "UNAVAILABLE")
        shared_parent = self.manager.bootstrap_agent_team(self.root,
            existing_members=[person], member_configs={"Helper1": {}, "Helper2": {}})
        target = self.manager.bootstrap_agent_team(self.root, parent=shared_parent,
            existing_members=[person], member_configs={"Helper3": {}, "Helper4": {}})
        result = await self.manager.request_model_resource(person, target, self.exhausted())
        self.assertEqual(result.status, "UNAVAILABLE")
        self.assertFalse(self.records("resource_decisions"))

    async def test_requester_joining_the_parent_closes_the_existing_case_without_self_votes(self):
        limited, _replacement = self.setup_models(respond=False)
        manager = self.manager
        parent = manager.create_agent_team(self.root)
        child = self.child(parent)
        person = child.members[0]
        with patch.object(manager._activity, "schedule_notice"):
            attempt = await manager.request_model_resource(person, child, self.exhausted())
            await manager._failover.tasks[f"prepare:{attempt.attempt_id}"]
            (original,) = manager._governance.cases.values()
            voter = parent.members[0]
            token = manager._active_tool_agent.set(voter)
            try:
                await manager.submit_governance_choice(original.case_id, {"model_alias": "replacement"}, actor=voter)
            finally:
                manager._active_tool_agent.reset(token)
            await manager._messaging.replace_members(parent, [*parent.members, person], actor=self.root)
            await settle_governance_activity(manager)
        (decision,) = self.records("resource_decisions")
        self.assertEqual(decision.values["status"], "cancelled")
        (case,) = manager._governance.cases.values()
        self.assertEqual((case.case_id, case.status), (original.case_id, "CANCELLED"))
        self.assertEqual([item.voter_agent_id for item in case.ballots], [voter.agent_id])
        self.assertNotIn(person.agent_id, case.voter_agent_ids)
        self.assertIs(person.llm_client, limited)
        self.assertFalse(manager.list_agent_inbox(person.agent_id))
        self.assertFalse(manager._failover.tasks or manager._failover._pending_bindings)

    async def test_retained_death_receipt_closes_the_attempt_case_and_timer(self):
        self.manager = self.make_manager(self.root, durable=True)
        self.setup_models(respond=False)
        manager = self.manager
        child = self.child(self.root)
        person = child.members[0]
        await manager.save_state()
        with patch.object(manager._activity, "schedule_notice"):
            attempt = await manager.request_model_resource(person, child, self.exhausted())
            await manager._failover.tasks[f"prepare:{attempt.attempt_id}"]
            timer = manager._failover.tasks[f"deadline:{attempt.attempt_id}"]
            (case,) = manager._governance.cases.values()
            await manager.mark_agent_dead(person.agent_id, confirm=True)
            await asyncio.gather(timer, return_exceptions=True)
            self.assertTrue(timer.cancelled())
            self.assertEqual(person.lifecycle_state, "dead")
            self.assertEqual(manager._governance.cases[case.case_id].status, "CANCELLED")
            self.assertEqual(self.records("resource_decisions")[0].values["status"], "cancelled")
            self.assertNotIn(attempt.attempt_id, manager._failover._pending_bindings)
            state = await manager._persistence.read(manager.db_path)
            self.assertEqual(state["governance_cases"][0]["status"], "CANCELLED")
            recorded = next(row for row in state["records"] if row.table_name == "resource_decisions")
            self.assertEqual(recorded.values["status"], "cancelled")
            await manager.load_state(manager.db_path)
            self.assertFalse(manager._failover.tasks)
            self.assertEqual(manager._agents_by_id[person.agent_id].lifecycle_state, "dead")

    async def test_application_waiting_on_the_requester_uses_the_latest_approved_case(self):
        self.setup_models(respond=False)
        manager = self.manager
        parent = manager.create_agent_team(self.root)
        child = self.child(parent)
        person = child.members[0]
        with patch.object(manager._activity, "schedule_notice"), patch.object(manager._activity, "schedule_activation"):
            attempt = await manager.request_model_resource(person, child, self.exhausted())
            await manager._failover.tasks[f"prepare:{attempt.attempt_id}"]
            (original,) = manager._governance.cases.values()
            async with person.invocation_guard():
                await submit_case_ballots(manager, original, model_alias="replacement")
                async with asyncio.timeout(10):
                    while f"apply:{attempt.attempt_id}" not in manager._failover.tasks:
                        await asyncio.sleep(0)
                new_voter = manager.register_agent(Agent("NewVoter", "Researcher", self.root.llm_client))
                await manager._messaging.replace_members(parent, [*parent.members, new_voter], actor=self.root)
                async with asyncio.timeout(10):
                    while (renewed := manager._governance.latest("failover", attempt.attempt_id,
                            original.principal)).case_id == original.case_id:
                        await asyncio.sleep(0)
                await submit_case_ballots(manager, renewed, model_alias="governor")
                task = manager._governance.tasks.get(f"resolve:{renewed.case_id}")
                if task is not None:
                    await task
            await settle_governance_activity(manager)
        (record,) = self.records("resource_decisions")
        self.assertEqual(record.values["decision_case_id"], renewed.case_id)
        self.assertEqual(record.values["selected_alias"], "governor")
        self.assertIs(person.llm_client, self.root.llm_client)

    async def test_returning_pending_does_not_expire_the_attempt_but_its_own_deadline_does(self):
        self.manager.register_runtime_clock(self.clock)
        self.setup_models(respond=False)
        child = self.child(self.root)
        result = await self.manager.request_model_resource(child.members[0], child, self.exhausted())
        async with asyncio.timeout(5):
            while not any(case.business_id == result.attempt_id for case in self.manager._governance.cases.values()):
                await asyncio.sleep(0)
        self.assertEqual(self.records("resource_decisions")[0].values["status"], "pending")
        self.clock.advance(120)
        await settle_governance_activity(self.manager)
        row = self.records("resource_decisions")[0]
        self.assertEqual(row.values["status"], "expired")
        case = self.manager._governance.cases[row.values["decision_case_id"]]
        self.assertEqual(case.status, "EXPIRED")

    async def test_restore_interrupts_an_old_attempt_without_replaying_ballots_or_provider_calls(self):
        self.setup_models(respond=False)
        child = self.child(self.root)
        result = await self.manager.request_model_resource(child.members[0], child, self.exhausted())
        async with asyncio.timeout(5):
            while not any(case.business_id == result.attempt_id for case in self.manager._governance.cases.values()):
                await asyncio.sleep(0)
        await self.settle()
        path = str(Path(self.workspace.name) / "resource.sqlite")
        await self.manager.save_state(path)
        calls = len(self.root.llm_client.calls)
        await self.manager.load_state(path)
        await self.settle()
        row = self.records("resource_decisions")[0]
        self.assertEqual(row.values["status"], "interrupted")
        self.assertEqual(len(self.root.llm_client.calls), calls)
        self.assertTrue(all(item.status == "EXPIRED" for item in self.manager._governance.cases.values()))

    async def test_deadline_is_independent_of_delayed_case_preparation(self):
        self.manager.register_runtime_clock(self.clock)
        self.setup_models(respond=False)
        child = self.child(self.root)
        entered = asyncio.Event()

        async def blocked(*args, **kwargs):
            entered.set()
            await asyncio.Event().wait()

        with patch.object(self.manager.broker.decision_provider, "request_model_choice", blocked):
            result = await self.manager.request_model_resource(child.members[0], child, self.exhausted())
            await entered.wait()
            self.clock.advance(120)
            await settle_governance_activity(self.manager)
        row = self.manager._records.index[("resource_decisions", (result.attempt_id,))]
        self.assertEqual(row.values["status"], "expired")
        self.assertFalse(self.manager._governance.cases)

    async def test_parent_approval_cannot_replace_a_new_handler_under_the_same_alias(self):
        self.setup_models()

        async def original(**kwargs):
            return idle()

        async def replacement(**kwargs):
            return idle()

        team, person = self.forwarded_child(original)
        adapter = person.llm_client
        service = self.manager._failover
        commit = self.manager._records.commit
        barrier = AsyncBarrier()

        async def pause_approved_publication(records, **kwargs):
            operation_id = kwargs.get("operation_id") or ""
            if operation_id.startswith("RESOURCE-APPLY-") and kwargs.get("agent_models"):
                await barrier.pause()
            return await commit(records, **kwargs)

        with patch.object(self.manager._records, "commit", pause_approved_publication):
            result = await self.manager.request_model_resource(person, team, self.exhausted())
            self.assertEqual(result.status, "PENDING")
            try:
                await barrier.wait_entered()
                self.manager.register_generator_handler(replacement)
            finally:
                barrier.release()
            await settle_governance_activity(self.manager)

        row = self.manager._records.index[("resource_decisions", (result.attempt_id,))]
        self.assertEqual(row.values["status"], "cancelled")
        self.assertIs(person.llm_client, adapter)
        self.assertFalse(service._pending_bindings)

    async def test_parent_requests_share_a_case_for_the_same_provider_only(self):
        self.setup_models(respond=False)

        async def original(**kwargs):
            return idle()

        async def replacement(**kwargs):
            return idle()

        team, person = self.forwarded_child(original)
        old = await self.manager.request_model_resource(person, team, self.exhausted())
        service = self.manager._failover
        preparation = service.tasks.get(f"prepare:{old.attempt_id}")
        if preparation is not None:
            await wait_for_runtime(self.manager, asyncio.shield(preparation), label="Resource case preparation")
        await self.settle()
        duplicate = await self.manager.request_model_resource(person, team, self.exhausted())
        self.assertEqual(duplicate.attempt_id, old.attempt_id)

        self.manager.register_generator_handler(replacement)
        current = await self.manager.request_model_resource(person, team, self.exhausted())
        self.assertEqual(current.status, "PENDING")
        self.assertNotEqual(current.attempt_id, old.attempt_id)
        rows = {row.values["attempt_id"]: row.values for row in self.records("resource_decisions")}
        self.assertEqual(rows[old.attempt_id]["status"], "cancelled")
        self.assertEqual(rows[current.attempt_id]["status"], "pending")
        self.assertEqual(set(service._pending_bindings), {current.attempt_id})
