"""Bounded personal resource decisions, independent of issuing call stacks."""

import asyncio
import contextvars
from dataclasses import dataclass

from pydantic import BaseModel, ConfigDict
from typing import Literal

from ..adapters import HandlerClientAdapter
from ..communication import ApprovalPrincipal
from ..exceptions import RuntimeAdmissionClosedError, StateRestoreError
from .activity.values import capture, identifier
from .timing import causal_wall_time, wait_until


class ResourceDecisionResult(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    status: Literal["PENDING", "APPLIED", "UNAVAILABLE"]
    attempt_id: str | None = None
    model_alias: str | None = None
    reason: str = ""


class _ResourceBindingChanged(Exception):
    """A resource request belongs to a superseded provider binding."""


@dataclass(frozen=True)
class _PendingResourceBinding:
    provider: tuple
    monotonic_deadline: float


def _same_provider(left, right):
    if left is right:
        return True
    return (type(left) is type(right) is HandlerClientAdapter
        and left.handler is right.handler and left.model_name == right.model_name)


class FailoverService:
    def __init__(self, manager):
        self.manager = manager
        self.lock = asyncio.Lock()
        self.tasks = {}
        self._pending_bindings = {}
        self._active_requests = 0

    def deadline_elapsed(self, attempt, case=None, *, wall_time=None):
        """Use the live budget and the case's accepted expiry evidence."""
        clock = self.manager._activity.clock
        deadline = attempt.values["deadline"]
        pending = self._pending_bindings.get(attempt.values["attempt_id"])
        return ((clock.wall_time() if wall_time is None else wall_time) >= deadline
                or case is not None and (case.status == "EXPIRED" or case.last_recorded_at >= deadline)
                or pending is not None and clock.monotonic() >= pending.monotonic_deadline)

    def assert_restore_ready(self):
        """Preparation and application own a generation; sleeping timers do not."""
        if self._active_requests or self.lock.locked() or any(
            not task.done() for key, task in self.tasks.items() if not key.startswith("deadline:")
        ):
            raise StateRestoreError("Cannot restore while a model resource operation is active.")

    def _binding_is_current(self, agent, binding):
        alias, client = self.manager._runtime.provider_binding(agent.llm_client)
        return alias == binding[0] and _same_provider(client, binding[1])

    def _require_current_binding(self, agent, binding):
        if not self._binding_is_current(agent, binding):
            raise _ResourceBindingChanged

    def can_resume_with_rebound_provider(self, agent, failed_binding):
        alias, client = self.manager._runtime.provider_binding(agent.llm_client)
        if client is None or _same_provider(client, failed_binding[1]):
            return False
        remaining = self.manager.token_budget.available(alias)
        return remaining is None or remaining > 0

    def binding(self, alias):
        return self.manager._runtime.client_for_alias(alias)

    def candidates(self, old, required):
        aliases = sorted(set(self.manager.llm_clients) | set(self.manager.model_configs))
        result = []
        for alias in aliases:
            remaining = self.manager.token_budget.available(alias)
            if alias != old and self.binding(alias) is not None and (remaining is None or remaining >= required):
                result.append(alias)
        return result

    def track(self, key, coroutine):
        current = self.tasks.get(key)
        if self.manager._closing or self.manager._restore_in_progress or current is not None and not current.done():
            coroutine.close()
            return
        task = asyncio.create_task(coroutine, context=contextvars.Context(), name=f"att-resource-{key}")
        self.tasks[key] = task
        self.manager._institutional_tasks.add(task)
        def finished(done):
            if self.tasks.get(key) is done:
                self.tasks.pop(key, None)
            self.manager._institutional_tasks.discard(done)
            if done.cancelled():
                return
            error = done.exception()
            if isinstance(error, RuntimeAdmissionClosedError):
                self.manager._emit_callback("on_system_event", "resource_decision_admission_deferred",
                    {"operation_key": key, "reason": "runtime_admission_closed"})
            elif error is not None:
                self.manager.logger.error("Resource decision failed (%s).", type(error).__name__)
        task.add_done_callback(finished)

    @staticmethod
    def principal(row):
        if row.values["principal_agent_id"]:
            return ApprovalPrincipal(kind="agent", principal_id=row.values["principal_agent_id"])
        return ApprovalPrincipal(kind="agent_team", principal_id=row.values["principal_team_id"])

    def has_parent_authority(self, row, principal):
        manager = self.manager
        owner = row.values["agent_id"]
        agent = manager._agents_by_id.get(owner)
        team = manager.teams.get(row.values["scope_team_id"])
        return (agent is not None and agent.lifecycle_state == "active" and team is not None
                and getattr(team, "_lifecycle_state", "active") == "active" and agent in team.members
                and team.organizational_parent == principal
                and team._position_revision == row.values["scope_position_revision"]
                and all(voter.agent_id != owner for voter in manager._governance.electorate(principal)))

    def organization_changed(self, team_ids):
        for row in self.manager._records.snapshot():
            if (row.table_name == "resource_decisions" and row.values["status"] == "pending"
                    and team_ids.intersection((row.values["principal_team_id"], row.values["scope_team_id"]))
                    and not self.has_parent_authority(row, self.principal(row))):
                attempt_id = row.values["attempt_id"]
                self.track(f"cancel:{attempt_id}", self.finish(attempt_id, "cancelled",
                    reason="The current organization or electorate cannot authorize this resource attempt."))

    async def request(self, agent, team, error, *, failed_binding=None):
        manager = self.manager
        manager._activity.check_open()
        current = manager._active_tool_agent.get()
        if current is not None and current is not agent:
            raise PermissionError("A tool cannot change another person's model binding.")
        if manager._agents_by_id.get(agent.agent_id) is not agent or agent.lifecycle_state != "active":
            raise PermissionError("Resource remedies require this manager's active person.")
        if team is not None and (manager.teams.get(team.team_id) is not team or agent not in team.members
                or getattr(team, "_lifecycle_state", "active") != "active"):
            raise PermissionError("A resource scope must be a current active membership.")
        binding = failed_binding if failed_binding is not None else manager._runtime.provider_binding(agent.llm_client)
        reported_alias = getattr(error, "model_alias", None)
        required = max(1, getattr(error, "required_tokens", 1))
        self._active_requests += 1
        try:
            if reported_alias is not None and reported_alias != binding[0]:
                raise _ResourceBindingChanged
            return await self._request_for_binding(agent, team, binding, required)
        except _ResourceBindingChanged:
            return ResourceDecisionResult(status="UNAVAILABLE", reason="The exhausted model binding has changed.")
        finally:
            self._active_requests -= 1

    async def _request_for_binding(self, agent, team, binding, required):
        manager = self.manager
        self._require_current_binding(agent, binding)
        old = binding[0]
        candidates = self.candidates(old, required)
        if not candidates or manager.config.failover_policy == "none":
            return ResourceDecisionResult(status="UNAVAILABLE", reason="No configured resource remedy is available.")
        if manager.config.failover_policy == "auto":
            from contextlib import AsyncExitStack
            async with AsyncExitStack() as gates:
                session = manager._activity.current.get()
                if session is None or session.agent_id != agent.agent_id:
                    await gates.enter_async_context(agent.invocation_guard())
                await gates.enter_async_context(agent.lifecycle_lock)
                await gates.enter_async_context(manager._activity.lock)
                self._require_current_binding(agent, binding)
                candidates = self.candidates(old, required)
                if not candidates or agent.lifecycle_state != "active":
                    return ResourceDecisionResult(status="UNAVAILABLE", reason="No eligible live resource remains.")
                alias = candidates[0]
                dirty = manager._new_dirty_state()
                dirty["agents"].add(agent.agent_id)
                def authorized():
                    self._require_current_binding(agent, binding)
                    if alias not in self.candidates(old, required):
                        raise RuntimeError("The atomic quota changed before resource acceptance.")
                await manager._records.commit((), dirty=dirty, agent_models={agent.agent_id: (alias, self.binding(alias))},
                    authority_check=authorized)
            manager._emit_callback("on_system_event", "model_binding_changed",
                {"agent_id": agent.agent_id, "old_model": old, "model_alias": alias, "policy": "auto"})
            return ResourceDecisionResult(status="APPLIED", model_alias=alias)
        while True:
            async with self.lock, manager._activity.lock:
                self._require_current_binding(agent, binding)
                principal = team.organizational_parent if team is not None else None
                if principal is None:
                    return ResourceDecisionResult(status="UNAVAILABLE", reason="No explicit organizational parent supplies resources.")
                electorate = manager._governance.electorate(principal)
                if not electorate or any(voter.agent_id == agent.agent_id for voter in electorate):
                    return ResourceDecisionResult(status="UNAVAILABLE", reason="The required parent electorate cannot decide without self-reentry.")
                existing = next((row for row in manager._records.snapshot() if row.table_name == "resource_decisions"
                    and row.values["agent_id"] == agent.agent_id and row.values["status"] == "pending"), None)
                if existing is None:
                    return await self._admit_parent_attempt(agent, team, principal, binding, required)
                attempt_id = existing.values["attempt_id"]
                pending = self._pending_bindings.get(attempt_id)
                existing_principal = self.principal(existing)
                case = manager._governance.latest("failover", attempt_id, existing_principal)
                expired = self.deadline_elapsed(existing, case)
                if (pending is not None and not expired and self._binding_is_current(agent, pending.provider)
                        and self.has_parent_authority(existing, existing_principal)):
                    return ResourceDecisionResult(status="PENDING", attempt_id=attempt_id)
            await self.finish(attempt_id, "expired" if expired else "cancelled")

    async def _admit_parent_attempt(self, agent, team, principal, binding, required):
        manager = self.manager
        candidates = self.candidates(binding[0], required)
        if not candidates:
            return ResourceDecisionResult(status="UNAVAILABLE", reason="No eligible live resource remains.")
        clock = manager._activity.clock
        now = clock.wall_time()
        duration = manager.config.parent_failover_timeout_seconds
        pending = _PendingResourceBinding(binding, clock.monotonic() + duration)
        attempt_id = identifier("FAILOVER")
        row = capture(manager, "resource_decisions", attempt_id=attempt_id, agent_id=agent.agent_id,
            scope_team_id=team.team_id, exhausted_alias=binding[0],
            scope_position_revision=team._position_revision,
            principal_agent_id=principal.principal_id if principal.kind == "agent" else None,
            principal_team_id=principal.principal_id if principal.kind == "agent_team" else None,
            candidates=candidates, required_tokens=required, created_at=now,
            deadline=now + duration, status="pending")

        def authorized():
            self._require_current_binding(agent, binding)
            if (manager._topology.is_agent_pending(agent.agent_id)
                    or not self.has_parent_authority(row, principal) or not manager._governance.electorate(principal)):
                raise PermissionError("The resource requester or explicit parent changed before admission.")

        self._pending_bindings[attempt_id] = pending
        try:
            await manager._records.commit((row,), operation_id=f"RESOURCE-{attempt_id}", authority_check=authorized)
        finally:
            if row.identity in manager._records.index:
                self.arm_deadline(attempt_id, pending.monotonic_deadline)
                self.track(f"prepare:{attempt_id}", self.prepare(attempt_id))
            else:
                self._pending_bindings.pop(attempt_id, None)
        return ResourceDecisionResult(status="PENDING", attempt_id=attempt_id)

    def arm_deadline(self, attempt_id, deadline):
        generation = self.manager._resources.generation
        self.track(f"deadline:{attempt_id}", self.expire_at(attempt_id, deadline, generation))

    async def prepare(self, attempt_id):
        row = self.manager._records.index[("resource_decisions", (attempt_id,))]
        if row.values["status"] != "pending":
            return
        agent = self.manager._agents_by_id.get(row.values["agent_id"])
        pending = self._pending_bindings.get(attempt_id)
        principal = self.principal(row)
        if (agent is None or pending is None or not self._binding_is_current(agent, pending.provider)
                or not self.has_parent_authority(row, principal)):
            await self.finish(attempt_id, "cancelled")
            return
        if self.deadline_elapsed(row):
            await self.finish(attempt_id, "expired")
            return
        await self.manager.broker.decision_provider.request_model_choice(principal, attempt_id,
            "Explicitly choose an eligible replacement model for resource request " + attempt_id,
            list(row.values["candidates"]), expires_at=row.values["deadline"])
        await self.resolve(attempt_id)

    async def expire_at(self, attempt_id, deadline, generation):
        activity = self.manager._activity
        await wait_until(activity.clock, deadline)
        await activity.restore_finished.wait()
        with activity.countdown_handoff():
            if not self.manager._closing and activity.generation == generation:
                await self.finish(attempt_id, "expired")

    def finish_records(self, attempts, status, dirty, *, reason):
        """Capture terminal resource state and close only its unresolved cases."""
        manager = self.manager
        now = manager._activity.clock.wall_time()
        resolution_times = {row.values["attempt_id"]: max(now, row.values["created_at"]) for row in attempts}
        cases = tuple(case for case in manager._governance.cases.values()
                      if case.business_kind == "failover" and case.business_id in resolution_times)
        for case in cases:
            resolution_times[case.business_id] = max(resolution_times[case.business_id], case.last_recorded_at)
        for case in cases:
            if case.status == "PENDING":
                manager._governance.cases[case.case_id] = case.model_copy(update={
                    "status": "CANCELLED" if status == "cancelled" else "EXPIRED",
                    "reason": reason,
                    "resolved_at": resolution_times[case.business_id],
                })
                dirty["governance_cases"].add(case.case_id)
        return [capture(manager, "resource_decisions", attempt_id=row.values["attempt_id"],
            status=status, resolved_at=resolution_times[row.values["attempt_id"]]) for row in attempts]

    async def finish(self, attempt_id, status, *, reason=None):
        manager = self.manager
        async with self.lock, manager._governance.lock, manager._activity.lock, manager._governance.stage() as cases:
            row = manager._records.index[("resource_decisions", (attempt_id,))]
            if row.values["status"] != "pending":
                return
            if status == "interrupted":
                case = manager._governance.latest("failover", attempt_id, self.principal(row))
                if case is not None and case.status == "EXPIRED":
                    status = "expired"
            dirty = manager._new_dirty_state()
            records = self.finish_records((row,), status, dirty, reason=reason or f"Resource attempt {status}.")
            try:
                await manager._records.commit(records, dirty=dirty,
                    governance_state=cases if dirty["governance_cases"] else None, allow_closing=True)
            finally:
                if manager._records.index[row.identity].values["status"] != "pending":
                    self.stop_attempt_tasks(attempt_id)

    def stop_attempt_tasks(self, attempt_id):
        self._pending_bindings.pop(attempt_id, None)
        self.cancel_deadline(attempt_id)
        for stage in ("prepare", "apply"):
            task = self.tasks.get(f"{stage}:{attempt_id}")
            if task is not None and task is not asyncio.current_task() and not task.done():
                task.cancel()

    def cancel_deadline(self, attempt_id):
        task = self.tasks.get(f"deadline:{attempt_id}")
        if task is not None and task is not asyncio.current_task() and not task.done():
            task.cancel()

    async def resolve(self, attempt_id):
        row = self.manager._records.index.get(("resource_decisions", (attempt_id,)))
        if row is None or row.values["status"] != "pending":
            return
        principal = self.principal(row)
        if not self.has_parent_authority(row, principal):
            await self.finish(attempt_id, "cancelled")
            return
        case = self.manager._governance.latest("failover", attempt_id, principal)
        if self.deadline_elapsed(row, case):
            await self.finish(attempt_id, "expired")
            return
        if case is None or not self.manager._governance.electorate_valid(case):
            return
        if case.status == "DENIED":
            await self.finish(attempt_id, "denied")
        elif case.status == "APPROVED":
            self.track(f"apply:{attempt_id}", self.apply(attempt_id))

    async def apply(self, attempt_id):
        manager = self.manager
        row = manager._records.index[("resource_decisions", (attempt_id,))]
        agent = manager._agents_by_id.get(row.values["agent_id"])
        if agent is None:
            await self.finish(attempt_id, "cancelled")
            return
        async with (agent.invocation_guard(), agent.lifecycle_lock, self.lock,
                    manager._governance.lock, manager._activity.lock, manager._governance.stage() as cases):
            row = manager._records.index[("resource_decisions", (attempt_id,))]
            if row.values["status"] != "pending":
                return
            pending = self._pending_bindings.get(attempt_id)
            expected = self.principal(row)
            # An existing application task can wait across case renewal.
            # Select the accepted case after acquiring its publication locks.
            case = manager._governance.latest("failover", attempt_id, expected)
            clock = manager._activity.clock
            now = causal_wall_time(clock, row.values["created_at"], case.last_recorded_at if case is not None else None)
            expired = self.deadline_elapsed(row, case, wall_time=now)
            if not expired and self.has_parent_authority(row, expected) and (
                case is None or case.status != "APPROVED" or not manager._governance.electorate_valid(case)
            ):
                return
            alias = manager.broker.decision_provider.outcome(case).selected_value
            live = manager._activity.models.live.get(agent.agent_id)

            def eligible():
                return (not manager._closing and self.has_parent_authority(row, expected)
                    and case is not None and agent.agent_id not in case.voter_agent_ids
                    and pending is not None and self._binding_is_current(agent, pending.provider)
                    and manager._governance.latest("failover", attempt_id, expected) is case
                    and row.values["decision_case_id"] == case.case_id
                    and manager._governance.electorate_valid(case) and (live is None or live.done())
                    and alias in self.candidates(row.values["exhausted_alias"], row.values["required_tokens"]))
            status = "expired" if expired else "applied" if eligible() else "cancelled"
            dirty = manager._new_dirty_state()
            agent_models = None
            application_deadline = None
            if status == "applied":
                agent_models = {agent.agent_id: (alias, self.binding(alias))}
                application_deadline = pending.monotonic_deadline
                records = (capture(manager, "resource_decisions", attempt_id=attempt_id,
                    status=status, selected_alias=alias, resolved_at=now),)
            else:
                records = self.finish_records((row,), status, dirty, reason=f"Resource attempt {status} before model publication.")

            def authorized():
                if status == "applied":
                    self._require_current_binding(agent, pending.provider)
                    if not eligible():
                        raise PermissionError("The resource authority or atomic quota changed before model publication.")

            operation_id = f"RESOURCE-APPLY-{attempt_id}"
            try:
                await manager._records.commit(records, dirty=dirty, agent_models=agent_models,
                    governance_state=cases if dirty["governance_cases"] else None,
                    operation_id=operation_id, authority_check=authorized, resource_application_deadline=application_deadline)
            except _ResourceBindingChanged:
                pass
            else:
                return
            finally:
                if operation_id in manager._records.receipts:
                    self.stop_attempt_tasks(attempt_id)
                    final_status = manager._records.index[row.identity].values["status"]
                    if final_status == "applied":
                        manager._activity.schedule_activation(agent.agent_id)
                    manager._emit_callback("on_system_event", "resource_decision_resolved",
                        {"attempt_id": attempt_id, "agent_id": agent.agent_id, "status": final_status})
        await self.finish(attempt_id, "cancelled")

    async def interrupt_pending(self):
        tasks = [task for task in tuple(self.tasks.values()) if task is not asyncio.current_task() and not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for row in self.manager._records.snapshot():
            if row.table_name == "resource_decisions" and row.values["status"] == "pending":
                await self.finish(row.values["attempt_id"], "interrupted")
