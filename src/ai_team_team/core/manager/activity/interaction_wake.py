"""Keep the Agent's prior intent until an interaction has a reason to wake it."""

import asyncio
from dataclasses import replace

from .values import InteractionWakeDeferred, capture


class InteractionWakeMixin:
    def add_interaction_wake(self, session, notice_id):
        with self.manager._snapshot_lock:
            wake = session.interaction_wake
            if wake is not None:
                session.interaction_wake = replace(wake, notice_ids=wake.notice_ids | {notice_id})

    def require_interaction_wake(self, session):
        with self.manager._snapshot_lock:
            wake = session.interaction_wake
            if wake is not None and not self.eligible_interaction_wakes(wake):
                raise InteractionWakeDeferred

    def eligible_interaction_wakes(self, wake):
        index = self.manager._records.index
        return tuple(notice_id for notice_id in sorted(wake.notice_ids)
                     if self.notice_pending(index[("agent_notifications", (notice_id,))]))

    async def retry_interaction_wake_locked(self, session):
        """A provider retry can wake a dormant Agent while its instruction is eligible."""
        wake = session.interaction_wake
        eligible = self.eligible_interaction_wakes(wake)
        if not eligible:
            session.interaction_wake = None
            session.scope, session.availability = wake.prior_scope, wake.prior_availability
            if session.sleep_deadline is not None:
                self.arm_timer(session, session.sleep_deadline - self.clock.monotonic())
            return
        admission = await self._activate_locked(
            session.agent_id, scope=self.continuation_scope(session), instruction_notice_id=eligible[0],
        )
        for notice_id in eligible[1:]:
            self.add_interaction_wake(self.admissions[admission.admission_id], notice_id)

    async def confirm_interaction_wake(self, session):
        if session.interaction_wake is not None:
            async with self.lock:
                await self.confirm_interaction_wake_locked(session)

    async def confirm_interaction_wake_locked(self, session):
        if session.interaction_wake is None:
            return
        marker = self.marker(session, intent="continuing", admission_id=session.admission_id)
        records = [marker]
        sleep = self.active_sleep_plan(session)
        if sleep is not None:
            records.append(capture(
                self.manager, "sleep_plans", sleep_id=sleep.values["sleep_id"],
                status="expired" if self.sleep_deadline_reached(session) else "cancelled",
            ))
        agent = self.require_agent(session.agent_id)
        alias = session.provider_binding[0] if session.provider_binding else self.manager.resolve_runtime_model_alias(agent.llm_client)
        unavailable = self.manager._records.index.get(("model_availability", (session.agent_id, alias)))
        if unavailable is not None and unavailable.values["status"] == "recoverable":
            records.append(capture(self.manager, "model_availability", agent_id=session.agent_id,
                model_alias=alias, status="available", reason="recovery_admitted", earliest_admission_at=None))
        try:
            await self.commit(session, records, allow_closing=False)
        finally:
            if self.manager._records.index.get(marker.identity) == marker:
                with self.manager._snapshot_lock:
                    session.interaction_wake = None
                    session.intent = "continuing"
                    session.sleep_id = session.sleep_deadline = None
                timer = self.timers.pop(session.agent_id, None)
                if timer is not None and timer is not asyncio.current_task():
                    timer.cancel()

    async def withdraw_interaction_wake(self, session):
        """End preparation when the only wake sources have become ineligible."""
        async with self.lock:
            try:
                self.require_interaction_wake(session)
            except InteractionWakeDeferred:
                wake = session.interaction_wake
            else:
                return False
            previous_availability = session.availability
            invocation = session.invocation_id
            session.active = False
            session.availability = wake.prior_availability
            ended = capture(
                self.manager, "activity_admissions", admission_id=session.admission_id, disposition="cancelled",
            )
            try:
                await self.checkpoint(session, end_invocation=True, extra=(ended,), next_scope=wake.prior_scope)
            finally:
                if session.last_checkpoint_invocation_id == invocation:
                    session.interaction_wake = None
                else:
                    session.active = True
                    session.availability = previous_availability
            return True
