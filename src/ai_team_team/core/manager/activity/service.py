"""One admitted continuing person, independent of memberships and observers."""

import asyncio
import contextvars

from pydantic import TypeAdapter

from ai_team_team.core.activity.contracts import (
    ActivityAdmission,
    ActivityView,
    OperationScope,
    PersonalScope,
)
from ai_team_team.core.exceptions import StateRestoreError
from ai_team_team.core.response import InteractionResult, InteractionStatus

from .checkpoints import CheckpointMixin
from .audit import AuditActivityMixin
from .context import ContextMixin
from .controls import ControlMixin
from .dependencies import InteractionDependencyMixin, WorkerResume
from .interaction_wake import InteractionWakeMixin
from .models import ModelRequestService
from .notifications import NotificationMixin
from .recovery import ActivityRecoveryMixin
from .runner import RunnerMixin
from .sleep import SleepMixin
from .suppression import SuppressionMixin
from .values import InteractionWake, ModelUnavailable, Session, SystemClock, capture, identifier, scope_fields


_CLOCK_ANCHORED_TABLES = frozenset({
    "activity_admissions", "model_requests", "model_availability", "sleep_plans",
    "executions", "tool_cooldowns", "memory_index_requests", "audit_model_requests",
    "audit_runs", "resource_decisions", "team_position_cooldowns",
    "health_observations", "health_detector_states", "notification_suppression", "chat_revisions",
})


class PersonalActivityService(
    AuditActivityMixin,
    CheckpointMixin,
    ContextMixin,
    ControlMixin,
    InteractionDependencyMixin,
    InteractionWakeMixin,
    NotificationMixin,
    RunnerMixin,
    SleepMixin,
    SuppressionMixin,
    ActivityRecoveryMixin,
):
    """Runtime queues are disposable indexes over committed personal evidence."""

    def __init__(self, manager):
        self.manager = manager
        self.clock = SystemClock()
        self._clock_frozen = False
        self.current = contextvars.ContextVar(f"att_personal_activity_{id(manager)}", default=None)
        self.lock = asyncio.Lock()
        self.ready = asyncio.Queue()
        self.capacity = asyncio.Event()
        self.capacity.set()
        self.sessions = {}
        self.admissions = {}
        self.checkpoints = {}
        self.waiters = {}
        self.unadmitted_interactions = {}
        self.workers = set()
        self.suspended_workers = {}
        self.dispatch_tasks = set()
        self.tool_tasks = set()
        self.activating = {}
        self.timers = {}
        self.suppression_timers = {}
        self.suppression_deadlines = {}
        self.countdown_sampler = None
        self.countdown_handoffs = set()
        self.cooldown_deadlines = {}
        self.scheduler = None
        self.closing = False
        self.recovery_required = False
        self._restored_actions = []
        self.restore_finished = asyncio.Event()
        self.restore_finished.set()
        self.fatal_errors = []
        self.models = ModelRequestService(self)

    @property
    def generation(self):
        return self.manager._resources.generation

    def check_open(self):
        self.manager._resources.check_authority()
        if (
            self.closing
            or self.manager._closing
            or self.manager._restore_in_progress
            or self.recovery_required
        ):
            from ...exceptions import RuntimeAdmissionClosedError
            raise RuntimeAdmissionClosedError("Personal activity admission is closed.")

    def require_agent(self, agent_id, *, allow_pending_lifecycle=False):
        """Only trusted returned-result settlement may pass a provisional death fence."""
        agent = self.manager._agents_by_id.get(agent_id)
        current = self.current.get()
        pending = self.manager._topology.is_agent_pending(agent_id, include_lifecycle=not allow_pending_lifecycle) and not (
            current is not None and current.agent_id == agent_id and current.active)
        if agent is None or agent.lifecycle_state != "active" or pending:
            raise PermissionError("Personal activity requires an active registered Agent.")
        if self.manager.supervisor.is_supervisory_agent(agent_id):
            self.require_audit_profile(agent_id)
        return agent

    def stop_dead_owner(self, owner):
        sessions = {id(session): session for session in self.admissions.values() if session.agent_id == owner}
        current = self.sessions.get(owner)
        if current is not None:
            sessions[id(current)] = current
        for _mail_id, future in self.unadmitted_interactions.pop(owner, ()):
            if not future.done():
                future.set_exception(asyncio.CancelledError("The owner's retained death ended personal activity."))
        for session in sessions.values():
            session.transient_delivery = ()
            session.new_transient_observations.clear()
            session.invocation_observations.clear()
            session.active = False
            session.failure = asyncio.CancelledError("The owner's retained death ended personal activity.")
            session.availability = "closing"
            self.fail_observers(session)
            worker = getattr(session, "worker", None)
            if worker is not None:
                worker.cancel()
        self.suspend_inactive_timers(owner)
        self.models.cancel_owner(owner)

    def countdown_owner_active(self, owner: str) -> bool:
        agent = self.manager._agents_by_id.get(owner)
        return agent is not None and agent.lifecycle_state == "active"

    def countdown_running(self, row):
        agent = self.manager._agents_by_id.get(row.values["agent_id"])
        return agent is not None and agent.lifecycle_state != "dead" and row.values["paused_remaining_seconds"] is None

    def suspend_inactive_timers(self, owner):
        timer = self.timers.pop(owner, None)
        if timer is not None:
            timer.cancel()
        session = self.sessions.get(owner)
        sleep = self.active_sleep_plan(session)
        if session is not None and (sleep is None or not self.countdown_running(sleep)):
            session.sleep_deadline = None
        for row in self.manager._records.snapshot():
            if row.values.get("agent_id") != owner:
                continue
            if row.table_name == "notification_suppression":
                preference_id = row.values["preference_id"]
                self.cancel_suppression_timer(preference_id)
                if not self.countdown_running(row):
                    self.suppression_deadlines.pop(preference_id, None)
            elif row.table_name == "tool_cooldowns" and not self.countdown_running(row):
                self.cooldown_deadlines.pop((owner, row.values["tool_name"]), None)

    def resume_owner_activity(self, owner):
        if not self.countdown_owner_active(owner):
            return

        # Accepted reactivation restarts elapsed accounting even while a
        # provisional lifecycle transition prevents scheduling this owner.
        now = self.clock.monotonic()
        session = self.sessions.get(owner)
        if session is not None and session.intent == "sleep" and session.sleep_deadline is None:
            sleep = self.active_sleep_plan(session)
            if sleep is not None:
                session.sleep_deadline = now + sleep.values["remaining_seconds"]
        preferences = tuple(
            row for row in self.manager._records.snapshot()
            if row.table_name == "notification_suppression" and row.values["agent_id"] == owner
            and row.values["status"] == "active" and not row.values["permanent"]
        )
        for row in preferences:
            self.suppression_deadlines.setdefault(row.values["preference_id"], now + row.values["remaining_seconds"])

        if (self.closing or self.manager._closing or self.manager._restore_in_progress
                or self.manager._topology.is_agent_pending(owner)):
            return
        if session is not None:
            if session.intent == "sleep" and session.sleep_deadline is not None:
                self.arm_timer(session, max(0, session.sleep_deadline - now))
            elif session.intent == "continuing" and not session.active:
                self.resume_continuation(session)
        for row in preferences:
            self.arm_suppression(row)
        for notice in self.pending_notices(owner):
            self.schedule_notice(notice.values["notification_id"])
        self.ensure_countdown_sampler()

    def validate_scope(self, agent_id, scope, *, allow_pending_lifecycle=False):
        scope = TypeAdapter(OperationScope).validate_python(scope)
        agent = self.require_agent(agent_id, allow_pending_lifecycle=allow_pending_lifecycle)
        if self.manager.supervisor.is_supervisory_agent(agent_id):
            profile = self.require_audit_profile(agent_id)
            if scope.kind != "agent_team" or scope.team_id != profile["temporary_team_id"]:
                raise PermissionError("An auditor cannot leave its exact restricted audit scope.")
            return scope
        if scope.kind == "agent_team":
            team = self.manager.teams.get(scope.team_id)
            if (
                team is None
                or team.team_kind != "ordinary"
                or getattr(team, "_publication_pending", False)
                or agent not in team.members
                or getattr(team, "_lifecycle_state", "active") != "active"
            ):
                raise PermissionError(
                    "The selected activity scope requires current active team membership."
                )
        return scope

    def continuation_scope(self, session, *, requested=None):
        """Choose the next valid scope for the same person's activity."""
        if requested is not None:
            try:
                return self.validate_scope(session.agent_id, requested)
            except PermissionError:
                pass
        try:
            return self.validate_scope(session.agent_id, session.scope)
        except PermissionError:
            return self.validate_scope(session.agent_id, PersonalScope())

    def check_generation(self, session, *, validate_scope=True):
        self.manager._resources.check_authority()
        if self.closing or self.manager._closing or session.generation != self.generation:
            raise asyncio.CancelledError("The personal runtime generation is no longer active.")
        owner = self.manager._agents_by_id.get(session.agent_id)
        if owner is None or owner.lifecycle_state != "active":
            raise asyncio.CancelledError("The personal activity owner is no longer active.")
        try:
            if validate_scope:
                self.validate_scope(session.agent_id, session.scope)
        except PermissionError:
            self.require_agent(session.agent_id)
            if session.scope.kind != "agent_team" or session.audit_profile is not None:
                raise
            session.pending_scope = PersonalScope()
            if self.current.get() is session and session.invocation_id is not None:
                from .values import ScopeUnavailable
                raise ScopeUnavailable()
            session.scope, session.pending_scope = PersonalScope(), None
        if session.audit_profile is not None and self.audit_time_remaining(session.audit_profile) <= 0:
            raise TimeoutError("The total health-assessment deadline elapsed.")

    def team_for(self, session):
        return (
            self.manager.teams.get(session.scope.team_id)
            if session.scope.kind == "agent_team"
            else None
        )

    def register_clock(self, clock):
        if self.manager._active_tool_agent.get() is not None or self.current.get() is not None:
            raise PermissionError("Only the Host may bind the runtime clock.")
        if self.manager._closing or self.manager._restore_in_progress:
            raise RuntimeError("The runtime clock cannot change during shutdown or restore.")
        if self._clock_frozen or self.sessions or self.workers or self.timers or self.models.tasks or self.manager._executions.jobs:
            raise RuntimeError("Bind the runtime clock before activity or timers are admitted.")
        for name in ("monotonic", "wall_time", "sleep"):
            if not callable(getattr(clock, name, None)):
                raise TypeError("A runtime clock must implement monotonic, wall_time, and sleep.")
        self.clock = clock

    def bind_clock_records(self, records, *, pending_factory=False):
        """Runtime time anchors outlive disposable tasks and scoped audit people."""
        if pending_factory or any(record.table_name in _CLOCK_ANCHORED_TABLES for record in records):
            self._clock_frozen = True

    async def activate(self, agent_id, *, scope=None):
        async with self.lock:
            return await self._activate_locked(agent_id, scope=scope)

    async def _activate_locked(self, agent_id, *, scope=None, instruction_notice_id=None):
        """Admission and arrival eligibility share the same mutation lock."""
        self.check_open()
        if self.manager.supervisor.is_supervisory_agent(agent_id):
            raise PermissionError("Public activity admission cannot select an audit profile.")
        agent = self.require_agent(agent_id)
        scope = self.validate_scope(agent_id, scope if scope is not None else PersonalScope())
        await self.reconcile_mail(agent_id)
        previous = self.sessions.get(agent_id)
        if previous is not None and previous.active:
            if instruction_notice_id is None:
                await self.confirm_interaction_wake_locked(previous)
            else:
                self.add_interaction_wake(previous, instruction_notice_id)
            return ActivityAdmission(
                admission_id=previous.admission_id,
                agent_id=agent_id,
                status="COALESCED",
                durability=self.manager.persistence_mode,
            )
        alias = self.manager.resolve_runtime_model_alias(agent.llm_client)
        unavailable = self.manager._records.index.get(("model_availability", (agent_id, alias)))
        if unavailable is not None and unavailable.values["status"] != "available":
            values = unavailable.values
            if values["status"] == "remediation_required":
                raise ModelUnavailable("The model requires Host remediation before admission.")
            earliest = values["earliest_admission_at"]
            if earliest is not None and earliest > self.clock.wall_time():
                raise ModelUnavailable(
                    "The provider recovery boundary has not elapsed.",
                    recoverable=True,
                    earliest=earliest,
                )
        live = self.models.live.get(agent_id)
        if live is not None and not live.done():
            raise ModelUnavailable(
                "A previous local model request has not stopped.", recoverable=True
            )
        marker = self.manager._records.index.get(("agent_activities", (agent_id,)))
        session = Session(
            agent_id,
            identifier("ADMISSION"),
            self.generation,
            scope=scope,
            context_version=marker.values["context_version"] if marker else 0,
        )
        if previous is not None:
            # Observers address accepted personal instructions, not a single
            # admission that may stop before that instruction is presented.
            session.interaction_waiters = previous.interaction_waiters
        else:
            session.interaction_waiters = self.unadmitted_interactions.get(agent_id, [])
        if instruction_notice_id is not None and (previous is None or previous.intent in {"idle", "sleep"}):
            session.interaction_wake = InteractionWake(
                frozenset({instruction_notice_id}),
                previous.scope if previous is not None else PersonalScope(),
                previous.availability if previous is not None else "ready",
            )
            if previous is not None:
                session.intent = previous.intent
                session.sleep_id, session.sleep_deadline = previous.sleep_id, previous.sleep_deadline
        records = [
            capture(
                self.manager,
                "activity_admissions",
                admission_id=session.admission_id,
                agent_id=agent_id,
                runtime_generation=session.generation,
                **scope_fields(scope),
                disposition="admitted",
                accepted_at=self.clock.wall_time(),
            ),
            self.marker(session),
        ]
        sleep = self.active_sleep_plan(previous)
        if sleep is not None and session.interaction_wake is None:
            deadline = previous.sleep_deadline
            remaining = sleep.values["remaining_seconds"] if deadline is None else deadline - self.clock.monotonic()
            records.append(
                capture(
                    self.manager,
                    "sleep_plans",
                    sleep_id=sleep.values["sleep_id"],
                    status="expired" if remaining <= 0 else "cancelled",
                )
            )
        if unavailable is not None and session.interaction_wake is None:
            records.append(
                capture(
                    self.manager,
                    "model_availability",
                    agent_id=agent_id,
                    model_alias=alias,
                    status="available",
                    reason="recovery_admitted",
                    earliest_admission_at=None,
                )
            )
        try:
            await self.commit(session, records, allow_closing=False)
        finally:
            if ("activity_admissions", (session.admission_id,)) in self.manager._records.index:
                self.sessions[agent_id] = session
                self.admissions[session.admission_id] = session
                self.unadmitted_interactions.pop(agent_id, None)
                if session.intent == "sleep" and session.sleep_deadline is not None:
                    self.arm_timer(session, session.sleep_deadline - self.clock.monotonic())
                else:
                    timer = self.timers.pop(agent_id, None)
                    if timer is not None and timer is not asyncio.current_task():
                        timer.cancel()
                self.enqueue(session)
        return ActivityAdmission(
            admission_id=session.admission_id,
            agent_id=agent_id,
            status="QUEUED",
            durability=self.manager.persistence_mode,
        )

    def inspect(self, agent_id):
        if self.manager.supervisor.is_supervisory_agent(agent_id):
            raise PermissionError("Temporary audit activity is not an ordinary personal profile.")
        self.require_agent(agent_id)
        session = self.sessions.get(agent_id)
        if session is None:
            marker = self.manager._records.index.get(("agent_activities", (agent_id,)))
            return ActivityView(
                agent_id=agent_id,
                admission_id=None,
                scope=None,
                intent=marker.values["intent"] if marker else "idle",
                availability=marker.values["availability"] if marker else "ready",
            )
        return ActivityView(
            agent_id=agent_id,
            admission_id=session.admission_id,
            scope=session.scope,
            intent=self.manager._records.index[("agent_activities", (agent_id,))].values["intent"],
            availability=session.availability,
        )

    async def clear_model_unavailability(self, agent_id):
        """Host remediation clears a resource block, never usage or provider time."""
        if self.current.get() is not None or self.manager._active_tool_agent.get() is not None:
            raise PermissionError("Only the Host may clear model unavailability.")
        async with self.lock:
            self.check_open()
            agent = self.require_agent(agent_id)
            alias = self.manager.resolve_runtime_model_alias(agent.llm_client)
            live = self.models.live.get(agent_id)
            if live is not None and not live.done():
                raise ModelUnavailable(
                    "The previous local provider request is still live.", recoverable=True
                )
            row = self.manager._records.index.get(("model_availability", (agent_id, alias)))
            if row is None or row.values["status"] == "available":
                return
            earliest = row.values["earliest_admission_at"]
            if earliest is not None and earliest > self.clock.wall_time():
                raise ModelUnavailable(
                    "Host remediation cannot bypass a provider recovery boundary.",
                    recoverable=True,
                    earliest=earliest,
                )
            repaired = capture(
                self.manager,
                "model_availability",
                agent_id=agent_id,
                model_alias=alias,
                status="available",
                reason="host_remediation",
                earliest_admission_at=None,
            )
            try:
                await self.manager._records.commit((repaired,))
            finally:
                if self.manager._records.index.get(repaired.identity) == repaired:
                    self.manager._emit_callback(
                        "on_system_event",
                        "model_availability_cleared",
                        {"agent_id": agent_id, "model_alias": alias},
                    )
                    session = self.sessions.get(agent_id)
                    if session is not None and session.intent == "continuing":
                        self.schedule_activation(agent_id)
                    else:
                        # A rejected expiry leaves the accepted sleep and its deadline intact.
                        if session is not None and self.sleep_deadline_reached(session):
                            self.arm_timer(session, 0)
                        for notice in self.pending_notices(agent_id):
                            self.schedule_notice(notice.values["notification_id"])

    async def wait(self, admission_id, *, intent=None):
        if intent not in {None, "continuing", "idle", "sleep"}:
            raise ValueError("Unknown activity checkpoint intent.")
        if admission_id not in self.admissions:
            raise KeyError("Unknown activity admission.")
        checkpoint = self.checkpoints.get(admission_id)
        if checkpoint is not None and (intent is None or checkpoint.intent == intent):
            return checkpoint
        session = self.admissions[admission_id]
        if session.failure is not None:
            raise session.failure
        if self.closing:
            raise RuntimeError("The activity runtime is closed.")
        future = asyncio.get_running_loop().create_future()
        waiter = future, intent
        self.waiters.setdefault(admission_id, []).append(waiter)
        try:
            return await future
        finally:
            self.waiters[admission_id].remove(waiter)
            if not self.waiters[admission_id]:
                self.waiters.pop(admission_id)

    async def interact(self, agent, prompt, *, scope=None):
        """Observe a personal answer without stopping its continuing activity."""
        self.manager._executions.check_model_wait()
        async with self.interaction_dependency(agent.agent_id):
            return await self._interact(agent, prompt, scope=scope)

    def defer_suppressed_interaction(self, mail_id, future):
        notice_id = f"NOTICE-{mail_id}"
        # The provider entry gate publishes its in-flight selection under the
        # same lock. A later preference cannot retract an already sent input.
        with self.manager._snapshot_lock:
            notice = self.manager._records.index.get(("agent_notifications", (notice_id,)))
            if notice is None or not self.suppressed(notice):
                return False
            owner = notice.values["agent_id"]
            session = self.sessions.get(owner)
            if session is not None and notice_id in session.presenting_instructions:
                return False
            if self.notice_presented(notice_id):
                return False
            if not future.done():
                uncertain = self.notice_presentation_uncertain(notice_id)
                future.set_result(InteractionResult(
                    agent_id=owner,
                    status=InteractionStatus.INCOMPLETE if uncertain else InteractionStatus.DEFERRED,
                    message_id=mail_id,
                    error_kind="presentation_unconfirmed" if uncertain else None,
                    reason=(
                        "A model request may have included the instruction. Notification suppression prevents another presentation."
                        if uncertain else
                        "Instruction delivered to the inbox. The Agent's notification preference deferred presentation."
                    ),
                ))
            return True

    def defer_suppressed_interactions(self, agent_id):
        session = self.sessions.get(agent_id)
        waiters = session.interaction_waiters if session is not None else self.unadmitted_interactions.get(agent_id, ())
        for mail_id, future in waiters:
            if not future.done():
                self.defer_suppressed_interaction(mail_id, future)

    async def _interact(self, agent, prompt, *, scope=None):
        if self.require_agent(agent.agent_id) is not agent or not isinstance(prompt, str):
            raise PermissionError(
                "Personal interaction requires this manager's Agent and a text prompt."
            )
        scope = self.validate_scope(agent.agent_id, scope if scope is not None else PersonalScope())
        future = asyncio.get_running_loop().create_future()
        waiters, waiter = None, None

        def accepted(receipt):
            nonlocal waiters, waiter
            if self.defer_suppressed_interaction(receipt.message_id, future):
                return
            notice_id = f"NOTICE-{receipt.message_id}"
            current = self.sessions.get(agent.agent_id)
            if current is not None:
                self.add_interaction_wake(current, notice_id)
            # Mail acceptance still holds the same lock used to build model
            # frames. Attach the observer before anyone can present this ID.
            if not future.done():
                waiters = (current.interaction_waiters if current is not None
                           else self.unadmitted_interactions.setdefault(agent.agent_id, []))
                waiter = receipt.message_id, future
                waiters.append(waiter)

            async def admit():
                try:
                    async with self.lock:
                        if future.done() and not future.cancelled() and future.exception() is None:
                            return
                        if self.defer_suppressed_interaction(receipt.message_id, future):
                            return
                        admission = await self._activate_locked(
                            agent.agent_id, scope=scope, instruction_notice_id=notice_id,
                        )
                        session = self.admissions[admission.admission_id]
                        if session.failure is not None and not future.done():
                            future.set_exception(session.failure)
                except asyncio.CancelledError:
                    future.cancel()
                    raise
                except Exception as error:
                    if not future.done():
                        future.set_exception(error)
                    self.manager._emit_callback(
                        "on_system_event",
                        "activity_admission_deferred",
                        {"agent_id": agent.agent_id, "error_type": type(error).__name__},
                    )

            # Only local admission is detached from the observer, never its
            # model wait. Preserve the requested scope rather than letting a
            # generic arrival race admit the person in personal scope.
            task = asyncio.create_task(
                admit(), context=contextvars.Context(), name=f"att-interact-{agent.agent_id}"
            )
            self.dispatch_tasks.add(task)
            task.add_done_callback(self.dispatch_tasks.discard)

        try:
            await self.deliver_mail(
                agent.agent_id,
                message_type="personal_instruction",
                payload={"text": prompt},
                schedule=False,
                _on_commit=accepted,
            )
            return await future
        finally:
            future.cancel()
            if not future.cancelled():
                future.exception()
            if waiter is not None:
                waiters.remove(waiter)
                if not waiters and self.unadmitted_interactions.get(agent.agent_id) is waiters:
                    self.unadmitted_interactions.pop(agent.agent_id)

    def enqueue(self, session):
        if self.closing or session.queued or session.running or not session.active:
            return
        session.queued = True
        self.ready.put_nowait(session)
        if self.scheduler is None or self.scheduler.done():
            self.scheduler = asyncio.create_task(
                self.schedule(), context=contextvars.Context(), name="att-personal-scheduler"
            )

    async def schedule(self):
        while not self.closing:
            while (
                len(self.workers) - len(self.suspended_workers)
                >= self.manager.config.activity.max_concurrent_activities
            ):
                self.capacity.clear()
                await self.capacity.wait()
            session = await self.ready.get()
            session.queued = False
            self.ready.task_done()
            if isinstance(session, WorkerResume):
                self.resume_worker(session)
                continue
            if not session.active or self.sessions.get(session.agent_id) is not session:
                continue
            session.running = True
            task = asyncio.create_task(
                self.run(session),
                context=contextvars.Context(),
                name=f"att-person-{session.agent_id}",
            )
            self.workers.add(task)
            session.worker = task
            task.add_done_callback(self.worker_finished)

    def worker_finished(self, task):
        self.workers.discard(task)
        resume = self.suspended_workers.pop(task, None)
        if resume is not None:
            resume.future.cancel()
        self.capacity.set()
        if not task.cancelled():
            error = task.exception()
            if error is not None:
                from ai_team_team.core.exceptions import RuntimeAdmissionClosedError

                if isinstance(error, RuntimeAdmissionClosedError):
                    self.manager._emit_callback("on_system_event", "activity_admission_closed",
                        {"error_type": type(error).__name__})
                    return
                self.manager.logger.error(
                    "Personal activity worker failed (%s).", type(error).__name__
                )
                from ai_team_team.core.exceptions import (
                    StatePersistenceError,
                    StateRestoreError,
                    DatabaseOwnershipError,
                )

                if isinstance(
                    error, (StatePersistenceError, StateRestoreError, DatabaseOwnershipError)
                ):
                    self.fatal_errors.append(error)

    def assert_restore_ready(self):
        if self.models.indexing_requests:
            raise StateRestoreError("Cannot restore while a memory indexing request or its local settlement is active.")
        if (
            self.countdown_handoffs
            or self.lock.locked()
            or self.workers
            or self.dispatch_tasks
            or self.models.tasks
            or self.tool_tasks
            or any(session.active for session in self.sessions.values())
        ):
            raise StateRestoreError(
                "Cannot restore while personal activity or its external waits are live."
            )

    async def close(self):
        self.closing = True
        if self.scheduler:
            self.scheduler.cancel()
        for task in tuple(self.timers.values()) + tuple(self.suppression_timers.values()) + tuple(self.dispatch_tasks):
            task.cancel()
        if self.countdown_sampler is not None:
            self.countdown_sampler.cancel()
        self.models.close()
        for task in tuple(self.workers):
            task.cancel()
        if self.workers:
            # Runners do not retain unbounded provider waits, but their accepted
            # local transactions must finish without an arbitrary flush timeout.
            await asyncio.gather(*tuple(self.workers), return_exceptions=True)
        async with self.lock:
            uncertain = [
                capture(
                    self.manager,
                    "executions",
                    execution_id=row.values["execution_id"],
                    outcome_unconfirmed=1,
                    attention="required",
                )
                for row in self.manager._records.snapshot()
                if row.table_name == "executions"
                and row.values["status"] in {"queued", "running"}
                and row.values["agent_id"] in self.sessions
                and row.values["runtime_generation"]
                == self.sessions[row.values["agent_id"]].generation
            ]
            if uncertain:
                await self.manager._records.commit(uncertain, allow_closing=True)
            await self.sample_cooldowns()
            await self.sample_suppression()
        for session in self.sessions.values():
            session.transient_delivery = ()
            session.new_transient_observations.clear()
            session.invocation_observations.clear()
            if session.intent == "sleep":
                await self.sample_sleep(session)
            for _mail_id, future in tuple(session.interaction_waiters):
                if not future.done():
                    future.set_exception(RuntimeError("ATTManager closed before a personal response."))
        for waiters in self.unadmitted_interactions.values():
            for _mail_id, future in waiters:
                if not future.done():
                    future.set_exception(RuntimeError("ATTManager closed before a personal response."))
        for values in self.waiters.values():
            for future, _intent in values:
                if not future.done():
                    future.set_exception(
                        RuntimeError("ATTManager closed before the requested checkpoint.")
                    )
        await asyncio.gather(
            *(
                task
                for task in (self.scheduler, self.countdown_sampler, *self.timers.values(), *self.suppression_timers.values(), *self.dispatch_tasks)
                if task is not None
            ),
            return_exceptions=True,
        )
        if self.fatal_errors:
            raise self.fatal_errors[0]
