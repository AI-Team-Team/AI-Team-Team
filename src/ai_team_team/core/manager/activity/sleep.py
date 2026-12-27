"""Finite monotonic wake safeguards independent of changing team authority."""

import asyncio
import contextvars

from ai_team_team.core.exceptions import ToolArgumentError, ToolPermissionError

from .values import ModelUnavailable, capture, identifier
from .countdown_state import sampled_cooldown_fields, sampled_fields, sampled_remaining


_SLEEP_SOURCE_FIELDS = {
    "agent": "source_agent_id",
    "agent_team": "source_team_id",
    "execution": "execution_id",
}


class SleepMixin:
    def active_sleep_plan(self, session):
        if session is None or session.sleep_id is None:
            return None
        row = self.manager._records.index.get(("sleep_plans", (session.sleep_id,)))
        if row is not None and row.values["status"] == "active" and row.values["agent_id"] == session.agent_id:
            return row
        return None

    def sleep_deadline_reached(self, session):
        return (session.intent == "sleep" and session.sleep_deadline is not None
                and session.sleep_deadline <= self.clock.monotonic())

    async def expire_blocked_sleep_locked(self, session):
        """Settle an elapsed sleep deadline while the wake owns the activity lock."""
        if not self.sleep_deadline_reached(session):
            return
        sleep = self.active_sleep_plan(session)
        if sleep is None:
            return
        expired = capture(self.manager, "sleep_plans", sleep_id=sleep.values["sleep_id"], status="expired")
        marker = self.marker(session, intent="continuing", availability="unavailable")
        try:
            await self.commit(session, (expired, marker))
        finally:
            if self.manager._records.index.get(expired.identity) == expired:
                session.intent, session.availability = "continuing", "unavailable"
                session.sleep_id = session.sleep_deadline = None

    def invalid_sleep_conditions(self, *, team_memberships=None, team_lifecycles=None, agent_lifecycles=None):
        if not (team_memberships or team_lifecycles or agent_lifecycles):
            return ()
        result = []
        for row in self.manager._records.snapshot():
            if row.table_name != "sleep_conditions" or row.values["invalidated"]:
                continue
            values = row.values
            owner = self.manager._records.index[("sleep_plans", (values["sleep_id"],))].values["agent_id"]
            invalid = False
            if values["source_kind"] == "agent_team":
                team_id = values["source_team_id"]
                if team_id in (team_memberships or {}):
                    invalid = owner not in team_memberships[team_id]
                invalid |= (team_lifecycles or {}).get(team_id) == "dissolved"
            elif values["source_kind"] == "agent":
                invalid = values["source_agent_id"] in (agent_lifecycles or {}) and agent_lifecycles[values["source_agent_id"]] != "active"
            if invalid:
                result.append(capture(self.manager, "sleep_conditions", condition_id=values["condition_id"], invalidated=1))
        return result

    def validate_sleep_condition(self, owner, condition):
        if condition.kind == "execution":
            row = self.manager._records.index.get(("executions", (condition.execution_id,)))
            if row is None or row.values["agent_id"] != owner:
                raise ToolPermissionError("A sleep condition must identify an owned execution.")
            return
        source_id = condition.source_id
        if condition.source_kind == "agent":
            registry = self.manager._agents_by_id
            if source_id not in registry:
                raise ToolArgumentError("A sleep condition refers to a missing source.")
            try:
                if self.manager.supervisor.is_supervisory_agent(source_id):
                    raise PermissionError
                self.require_agent(source_id)
            except PermissionError as error:
                raise ToolPermissionError("A sleep condition requires an active ordinary Agent source.") from error
        else:
            if source_id not in self.manager.teams:
                raise ToolArgumentError("A sleep condition refers to a missing source.")
            try:
                self.validate_scope(owner, {"kind": "agent_team", "team_id": source_id})
            except PermissionError as error:
                raise ToolPermissionError("A sleep condition requires a current AgentTeam membership.") from error

    def sleep_records(self, session, intent):
        session.sleep_id = identifier("SLEEP")
        duration = intent.countdown.total_seconds
        bounds = session.pending_sleep_bounds
        session.sleep_deadline = self.clock.monotonic() + duration
        records = [
            capture(
                self.manager,
                "sleep_plans",
                sleep_id=session.sleep_id,
                agent_id=session.agent_id,
                latest_wake_seconds=duration,
                remaining_seconds=duration,
                sampled_at=self.clock.wall_time(),
                minimum_seconds=bounds.minimum_minutes * 60,
                maximum_seconds=bounds.maximum_minutes * 60,
                status="active",
            )
        ]
        for condition in intent.early_conditions:
            try:
                self.validate_sleep_condition(session.agent_id, condition)
            except (ToolArgumentError, ToolPermissionError):
                # A source may disappear while a sibling tool settles. Keep
                # the admitted finite sleep without this early condition.
                continue
            kind, source_id = (
                (condition.source_kind, condition.source_id) if condition.kind == "message"
                else ("execution", condition.execution_id)
            )
            records.append(
                capture(
                    self.manager,
                    "sleep_conditions",
                    condition_id=identifier("CONDITION"),
                    sleep_id=session.sleep_id,
                    source_kind=kind,
                    admitted_generation=session.generation,
                    invalidated=0,
                    **{_SLEEP_SOURCE_FIELDS[kind]: source_id},
                )
            )
        return records

    def matches_sleep(self, session, notice):
        if notice.values["classification"] != "ordinary":
            return True
        source_kind, source_id = self.notice_source(notice)
        field = _SLEEP_SOURCE_FIELDS.get(source_kind)
        if field is None or not source_id:
            return False
        return any(
            row.table_name == "sleep_conditions"
            and row.values["sleep_id"] == session.sleep_id
            and not row.values["invalidated"]
            and row.values["source_kind"] == source_kind
            and row.values[field] == source_id
            for row in self.manager._records.snapshot()
        )

    def arm_provider_retry(self, session, error, *, respect_sleep_deadline=True):
        if error.recoverable and error.earliest is not None and not self.closing:
            self.arm_timer(session, max(0, error.earliest - self.clock.wall_time()),
                recovery=True, respect_sleep_deadline=respect_sleep_deadline)

    async def wake_locked(self, session):
        """Recheck this timer and resolve its scope atomically with admission."""
        owner = session.agent_id
        if self.closing or self.sessions.get(owner) is not session or session.generation != self.generation:
            return
        self.require_agent(owner)
        if session.active and session.interaction_wake is not None:
            await self.confirm_interaction_wake_locked(session)
            return
        if session.interaction_wake is not None and not self.sleep_deadline_reached(session):
            try:
                await self.retry_interaction_wake_locked(session)
            except ModelUnavailable as error:
                self.arm_provider_retry(session, error)
                raise
            return
        live = self.models.live.get(owner)
        if live is not None and not live.done():
            def provider_stopped(_done):
                if (self.sessions.get(owner) is session and self.countdown_owner_active(owner)
                        and (session.intent == "continuing" or self.sleep_deadline_reached(session))):
                    self.schedule_activation(owner)

            # Preserve the recovery opportunity even if the expiry write is rejected.
            live.add_done_callback(provider_stopped)
            await self.expire_blocked_sleep_locked(session)
            return
        try:
            await self._activate_locked(owner, scope=self.continuation_scope(session))
        except ModelUnavailable as error:
            try:
                await self.expire_blocked_sleep_locked(session)
            except Exception:
                # The elapsed deadline stays due. Retry at the provider's recovery boundary.
                self.arm_provider_retry(session, error, respect_sleep_deadline=False)
                raise
            self.arm_provider_retry(session, error)
            raise

    def arm_timer(self, session, delay, *, recovery=False, respect_sleep_deadline=True):
        if self.closing or self.sessions.get(session.agent_id) is not session or session.generation != self.generation:
            return
        deadline = self.clock.monotonic() + max(0, delay)
        if respect_sleep_deadline and session.intent == "sleep" and session.sleep_deadline is not None:
            # A provider recovery boundary cannot replace the latest voluntary
            # wake. At that boundary sleep ends even if modeling remains blocked.
            deadline = min(deadline, session.sleep_deadline)
        previous = self.timers.pop(session.agent_id, None)
        if previous is not None and previous is not asyncio.current_task():
            previous.cancel()

        async def wake():
            try:
                await self.clock.sleep(max(0, deadline - self.clock.monotonic()))
                await self.restore_finished.wait()
                with self.countdown_handoff():
                    owner = session.agent_id
                    if self.closing or self.sessions.get(owner) is not session or not self.countdown_owner_active(owner):
                        return
                    # A pending lifecycle transition owns the next timer handoff.
                    self.require_agent(owner)
                    async with self.lock:
                        await self.wake_locked(session)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                self.manager._emit_callback(
                    "on_system_event",
                    "activity_timer_deferred",
                    {
                        "agent_id": session.agent_id,
                        "error_type": type(error).__name__,
                        "recovery": recovery,
                    },
                )
            finally:
                if self.timers.get(session.agent_id) is asyncio.current_task():
                    self.timers.pop(session.agent_id, None)

        task = asyncio.create_task(
            wake(), context=contextvars.Context(), name=f"att-wake-{session.agent_id}"
        )
        self.timers[session.agent_id] = task
        self.ensure_countdown_sampler()

    def retirement_countdowns(self, owner):
        """Capture the live deadlines for an atomic retirement snapshot."""
        session = self.sessions.get(owner)
        now = self.clock.monotonic()
        records, deadlines = [], {}
        policy = self.manager.config.activity
        for row in self.manager._records.snapshot():
            values = row.values
            if values.get("agent_id") != owner:
                continue
            if (row.table_name == "sleep_plans" and values["status"] == "active"
                    and policy.sleep_during_retirement == "pause"):
                identity = {"sleep_id": values["sleep_id"]}
                deadline = session.sleep_deadline if session is not None and session.sleep_id == values["sleep_id"] else None
            elif (row.table_name == "notification_suppression" and values["status"] == "active"
                    and not values["permanent"] and policy.suppression_during_retirement == "pause"):
                identity = {"preference_id": values["preference_id"]}
                deadline = self.suppression_deadlines.get(values["preference_id"])
            elif row.table_name == "tool_cooldowns" and policy.cooldown_during_retirement == "pause":
                identity = {"agent_id": owner, "tool_name": values["tool_name"]}
                deadline = now + self.cooldown_remaining(row)
            else:
                continue
            if deadline is None:
                deadline = now + sampled_remaining(row)
            records.append(capture(self.manager, row.table_name, **identity,
                                   paused_remaining_seconds=max(0.0, deadline - now)))
            deadlines[row.identity] = deadline
        return records, deadlines

    def reactivation_countdowns(self, owner):
        records, durations = [], {}
        now = self.clock.wall_time()
        for row in self.manager._records.snapshot():
            remaining = row.values.get("paused_remaining_seconds")
            if row.values.get("agent_id") != owner or remaining is None:
                continue
            key = {column: value for column, value in zip(
                {"sleep_plans": ("sleep_id",), "notification_suppression": ("preference_id",),
                 "tool_cooldowns": ("agent_id", "tool_name")}[row.table_name], row.identity[1])}
            records.append(capture(self.manager, row.table_name, **key,
                **sampled_fields(row, remaining, now), paused_remaining_seconds=None))
            durations[row.identity] = remaining
        return records, durations

    def anchor_reactivated_countdowns(self, owner, durations, monotonic):
        for (table, key), duration in durations.items():
            deadline = monotonic + duration
            if table == "sleep_plans":
                session = self.sessions.get(owner)
                if session is not None and session.sleep_id == key[0]:
                    session.sleep_deadline = deadline
            elif table == "notification_suppression":
                self.suppression_deadlines[key[0]] = deadline
            else:
                self.cooldown_deadlines[key] = deadline

    async def sample_sleep(self, session):
        sleep = self.active_sleep_plan(session)
        if sleep is not None and self.countdown_running(sleep) and session.sleep_deadline is not None:
            record = capture(
                self.manager,
                "sleep_plans",
                sleep_id=sleep.values["sleep_id"],
                remaining_seconds=max(0, session.sleep_deadline - self.clock.monotonic()),
                sampled_at=self.clock.wall_time(),
            )
            await self.commit(session, (record,))

    async def sample_countdowns(self):
        async with self.lock:
            for session in self.sessions.values():
                if session.intent == "sleep":
                    await self.sample_sleep(session)
            await self.sample_cooldowns()
            await self.sample_suppression()

    def cooldown_remaining(self, row):
        values = row.values
        if values["paused_remaining_seconds"] is not None:
            return values["paused_remaining_seconds"]
        key = values["agent_id"], values["tool_name"]
        deadline = self.cooldown_deadlines.setdefault(
            key, self.clock.monotonic() + sampled_remaining(row)
        )
        return max(0, deadline - self.clock.monotonic())

    async def sample_cooldowns(self):
        records = []
        wall_time = self.clock.wall_time()
        for row in self.manager._records.snapshot():
            if row.table_name != "tool_cooldowns" or not self.countdown_running(row):
                continue
            fields = sampled_cooldown_fields(row, self.cooldown_remaining(row), wall_time)
            if fields is not None:
                records.append(capture(self.manager, "tool_cooldowns", agent_id=row.values["agent_id"],
                                       tool_name=row.values["tool_name"], **fields))
        if records:
            await self.manager._records.commit(records, allow_closing=self.closing)
