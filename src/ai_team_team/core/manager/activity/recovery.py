"""Detached interruption settlement and post-publication personal admission."""

from .persisted_context import restored_activity_scope
from .timestamps import invocation_boundary_record, open_invocation_request_times
from .values import Session, capture


class ActivityRecoveryMixin:
    def capture_restore_state(self):
        """Retain the live references needed to reject a registry switch."""
        return {
            name: getattr(self, name)
            for name in (
                "sessions", "admissions", "checkpoints", "waiters", "unadmitted_interactions", "timers",
                "suppression_timers", "countdown_sampler", "cooldown_deadlines",
                "suppression_deadlines", "_restored_actions", "recovery_required",
                "_clock_frozen",
            )
        }

    def install_restored_state(self, staged, generation):
        """Install disposable indexes without settling anything in the old runtime."""
        self.sessions = staged.sessions
        for session in self.sessions.values():
            session.generation = generation
        self.admissions = {}
        self.checkpoints = {}
        self.waiters = {}
        self.unadmitted_interactions = {}
        self.timers = {}
        self.suppression_timers = {}
        self.countdown_sampler = None
        self.cooldown_deadlines = staged.cooldown_deadlines
        self.suppression_deadlines = staged.suppression_deadlines
        self._restored_actions = staged._restored_actions
        self.recovery_required = False

    def settle_replaced_state(self, previous):
        """Release old observers and timers after the new runtime is authoritative."""
        from ai_team_team.core.exceptions import StateRestoreError
        for session in previous["sessions"].values():
            for _mail_id, future in tuple(session.interaction_waiters):
                if not future.done():
                    future.set_exception(StateRestoreError("Restore replaced the observed activity generation."))
        for waiters in previous["unadmitted_interactions"].values():
            for _mail_id, future in waiters:
                if not future.done():
                    future.set_exception(StateRestoreError("Restore replaced the observed activity generation."))
        for waiters in previous["waiters"].values():
            for future, _intent in waiters:
                if not future.done():
                    future.set_exception(StateRestoreError("Restore replaced the observed activity generation."))
        for task in (*previous["timers"].values(), *previous["suppression_timers"].values()):
            task.cancel()
        if previous["countdown_sampler"] is not None:
            previous["countdown_sampler"].cancel()

    async def after_restore(self, *, restoration_start, restoration_wall=None):
        from ai_team_team.core.exceptions import StateRestoreError
        from .countdown_state import restored_remaining

        if restoration_wall is None:
            restoration_wall = self.clock.wall_time()
        policy = self.manager.config.activity

        self.recovery_required = True
        for waiters in self.unadmitted_interactions.values():
            for _mail_id, future in waiters:
                if not future.done():
                    future.set_exception(StateRestoreError("Restore replaced the observed activity generation."))
        self.unadmitted_interactions.clear()
        for session in self.sessions.values():
            for _mail_id, future in tuple(session.interaction_waiters):
                if not future.done():
                    future.set_exception(
                        StateRestoreError("Restore replaced the observed activity generation.")
                    )
        for waiters in self.waiters.values():
            for future, _intent in waiters:
                if not future.done():
                    future.set_exception(
                        StateRestoreError("Restore replaced the observed activity generation.")
                    )
        for task in self.timers.values():
            task.cancel()
        self.timers.clear()
        self.sessions.clear()
        self.admissions.clear()
        self.checkpoints.clear()
        self.cooldown_deadlines.clear()
        self._restored_actions = []
        self.restore_suppression_deadlines(restoration_start, restoration_wall)
        records = self.manager._records.snapshot()
        for row in records:
            if row.table_name == "tool_cooldowns" and self.countdown_running(row):
                self.cooldown_deadlines[(row.values["agent_id"], row.values["tool_name"])] = (
                    restoration_start + restored_remaining(row, policy, restoration_wall)
                )
        tracked = {
            row.values["agent_id"] for row in records if row.table_name in {"agent_activities", "model_requests", "activity_invocations", "activity_admissions"}
        }
        reset = []
        requests = {
            row.values["model_request_id"]: (row, self.manager.token_budget.settlement_time(row))
            for row in records
            if row.table_name == "model_requests"
            and row.values["agent_id"] in tracked
            and row.values["outcome"] == "pending"
        }
        invocation_times = open_invocation_request_times(self.manager._records.index,
            pending_settlements={request_id: settled_at for request_id, (_, settled_at) in requests.items()})
        for row in records:
            if row.table_name == "executions" and row.values["status"] in {"queued", "running"}:
                reset.append(capture(self.manager, "executions", execution_id=row.values["execution_id"],
                                     outcome_unconfirmed=1, attention="required"))
            if (
                row.table_name == "activity_admissions"
                and row.values["agent_id"] in tracked
                and row.values["disposition"] == "admitted"
            ):
                reset.append(
                    capture(
                        self.manager,
                        row.table_name,
                        admission_id=row.values["admission_id"],
                        disposition="interrupted",
                    )
                )
            if (
                row.table_name == "activity_invocations"
                and row.values["agent_id"] in tracked
                and row.values["boundary_at"] is None
            ):
                reset.append(invocation_boundary_record(self.manager, row,
                    invocation_times.get(row.values["invocation_id"]), interrupted=True))
            if row.table_name == "model_requests" and row.values["model_request_id"] in requests:
                unsent = row.values["dispatch_state"] == "unsent"
                reset.append(
                    capture(
                        self.manager,
                        row.table_name,
                        model_request_id=row.values["model_request_id"],
                        dispatch_state="confirmed_unsent" if unsent else "unknown_sent",
                        outcome="cancelled" if unsent else "uncertain",
                    )
                )
            if (
                row.table_name == "model_token_claims"
                and row.values["model_request_id"] in requests
                and row.values["settlement"] == "reserved"
            ):
                request, settled_at = requests[row.values["model_request_id"]]
                unsent = request.values["dispatch_state"] == "unsent"
                reset.append(
                    capture(
                        self.manager,
                        row.table_name,
                        claim_id=row.values["claim_id"],
                        settlement="confirmed_unsent" if unsent else "unknown_sent",
                        settled_at=settled_at,
                    )
                )
            if (
                row.table_name == "notification_claims"
                and row.values["model_request_id"] in requests
                and row.values["status"] != "presented"
            ):
                request, settled_at = requests[row.values["model_request_id"]]
                if request.values["dispatch_state"] == "unsent":
                    continue
                reset.append(
                    capture(
                        self.manager,
                        row.table_name,
                        notification_id=row.values["notification_id"],
                        model_request_id=row.values["model_request_id"],
                        status="uncertain",
                        observed_at=max(settled_at, row.values["observed_at"]),
                    )
                )
        if reset:
            # Settle required facts only in the detached manager. Publication
            # includes these changes and their exact rollback before-images.
            await self.manager._records.commit(reset, allow_closing=True)
            records = self.manager._records.snapshot()
        affected = set(
            getattr(getattr(self.manager, "_recovery_plan", None), "affected_agents", ())
        )
        for row in records:
            if row.table_name != "agent_activities":
                continue
            owner = row.values["agent_id"]
            agent = self.manager._agents_by_id.get(owner)
            if agent is None:
                continue
            scope = restored_activity_scope(agent.last_context, owner, records)
            session = Session(
                owner,
                row.values["admission_id"] or f"RESTORED-{owner}",
                self.generation,
                scope=scope,
                context_version=row.values["context_version"],
                active=False,
                intent=row.values["intent"],
                availability=row.values["availability"],
            )
            self.sessions[owner] = session
            sleep = next(
                (
                    item
                    for item in records
                    if item.table_name == "sleep_plans"
                    and item.values["agent_id"] == owner
                    and item.values["status"] == "active"
                ),
                None,
            )
            if sleep is not None:
                session.sleep_id = sleep.values["sleep_id"]
                if self.countdown_running(sleep):
                    session.sleep_deadline = restoration_start + restored_remaining(sleep, policy, restoration_wall)
            if agent.lifecycle_state == "active":
                self._restored_actions.append((session, owner in affected))
        self.recovery_required = False

    def resume_continuation(self, session):
        """Resource availability gates modeling without extending finite sleep."""
        owner = session.agent_id
        try:
            agent = self.require_agent(owner)
            alias = self.manager.resolve_runtime_model_alias(agent.llm_client)
            availability = self.manager._records.index.get(("model_availability", (owner, alias)))
            if availability is not None and availability.values["status"] == "remediation_required":
                return
            if availability is not None and availability.values["earliest_admission_at"] is not None:
                delay = max(0, availability.values["earliest_admission_at"] - self.clock.wall_time())
                self.arm_timer(session, delay, recovery=True)
            else:
                self.schedule_activation(owner)
        except Exception as error:
            self.manager._emit_callback("on_system_event", "activity_recovery_deferred",
                {"agent_id": owner, "error_type": type(error).__name__})

    def resume_after_restore(self):
        """Publish queue/timer handoffs only after every local index is coherent."""
        self.resume_suppression_timers()
        actions, self._restored_actions = self._restored_actions, []
        for session, affected in actions:
            owner = session.agent_id
            if session.intent == "sleep" and session.sleep_id is not None:
                self.arm_timer(session, max(0, session.sleep_deadline - self.clock.monotonic()))
            if affected or session.intent == "continuing":
                self.resume_continuation(session)
            for notice in self.pending_notices(owner):
                self.schedule_notice(notice.values["notification_id"])
