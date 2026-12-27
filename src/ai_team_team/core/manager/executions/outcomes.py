"""Outcomes, protected results, attention, and addressed notices commit together."""

import asyncio
import contextvars

from ai_team_team.core.response import ToolResult, ToolResultStatus
from ai_team_team.database.persistence.receipts import settle_commit
from ..activity.values import capture, identifier


class OutcomeMixin:
    async def finish_result(self, job, result):
        """Once returned, a factual outcome is owned by a local commit finalizer."""
        if job.outcome_task is None:
            job.result = result
            job.outcome_task = asyncio.create_task(self.accept_result(job, result),
                context=contextvars.Context(), name=f"att-execution-outcome-{job.execution_id}")
            self.track_finalizer(job, job.outcome_task)
            job.outcome_ready.set()
        return await settle_commit(job.outcome_task)

    async def accept_result(self, job, result):
        """Apply the same final authority check to normal and late outcomes."""
        result._execution_id = job.execution_id
        result._directory_source_indices = job.directory_source_indices
        try:
            accepted = await self.complete(job, result)
        except PermissionError:
            result = ToolResult(job.call_id, job.tool.name,
                "Source permission changed before the result was accepted.",
                status=ToolResultStatus.DENIED, error_kind="permission_denied")
            result._execution_id = job.execution_id
            # Only this framework-generated constant is source independent.
            # Arbitrary failure bodies are subject to the same ACL as success.
            accepted = await self.complete(job, result, safe_denial=True)
        if not accepted:
            previous = self.manager._records.index[("executions", (job.execution_id,))]
            cancelled = previous.values["status"] == "cancelled"
            result = ToolResult(job.call_id, job.tool.name,
                "The execution was confirmed cancelled." if cancelled else "This outcome was not accepted by the execution runtime.",
                status=ToolResultStatus.BUSINESS_ERROR if cancelled else ToolResultStatus.DENIED,
                error_kind="execution_cancelled" if cancelled else "outcome_not_accepted")
            result._execution_id = job.execution_id
        job.result = result
        return result

    def notice_records(self, execution, event_key, *, created_at):
        """Build ordinary notices for executions with background visibility."""
        if execution.values["visibility"] == "foreground":
            return (), ()
        execution_id = execution.values["execution_id"]
        owner = execution.values["agent_id"]
        marker = self.manager._records.index.get(("agent_activities", (owner,)))
        arrival = marker.values["arrival_generation"] + 1 if marker else 1
        notice_id = f"EXECUTION-NOTICE-{execution_id}-{event_key}"
        if ("agent_notifications", (notice_id,)) in self.manager._records.index:
            return (), ()
        from ..activity.values import Session
        session = self.manager._activity.sessions.get(owner) or Session(
            owner, identifier("ADMISSION"), self.manager._resources.generation, active=False, intent="idle")
        notice = capture(self.manager, "agent_notifications", notification_id=notice_id,
            agent_id=owner, source_kind="execution", execution_id=execution_id, classification="ordinary",
            deduplication_key=f"execution:{execution_id}:{event_key}", arrival_generation=arrival,
            created_at=created_at)
        agent = self.manager._agents_by_id.get(owner)
        if agent is not None and agent.lifecycle_state != "active" and marker is not None:
            return (notice, capture(self.manager, "agent_activities", agent_id=owner, arrival_generation=arrival)), (notice_id,)
        return (notice, self.manager._activity.marker(session, arrival_generation=arrival)), (notice_id,)

    async def commit_outcome(self, records, *, notifications=(), dirty=None, authority_check=None):
        operation_id = identifier("EXECUTION-FACT")
        try:
            with self.manager._resources.settlement():
                return await self.manager._records.commit(records, operation_id=operation_id,
                    notifications=notifications, dirty=dirty, allow_closing=True, authority_check=authority_check)
        finally:
            if operation_id in self.manager._records.receipts and not self.closing:
                for notice in notifications:
                    self.manager._activity.schedule_notice(notice)

    def artifact_dirty(self, job):
        dirty = self.manager._new_dirty_state()
        with self.manager._snapshot_lock:
            for claim in job.claims:
                if claim.namespace != "library" or claim.access != "write":
                    continue
                dirty["libraries"].add(claim.resource_id)
                files = self.manager._library_files.get(claim.resource_id, {})
                selected = {path: text for path, text in files.items()
                    if path == claim.path or claim.subtree and (not claim.path or path.startswith(claim.path + "/"))}
                if claim.path:
                    selected.setdefault(claim.path, None)
                dirty["file_changes"].setdefault(claim.resource_id, {}).update(selected)
        return dirty

    async def complete(self, job, result, *, safe_denial=False):
        identity = ("executions", (job.execution_id,))
        while True:
            current = self.manager._records.index[identity]
            if self.sealed or current.values["status"] in {"completed", "failed", "cancelled"}:
                return False
            background = current.values["visibility"] != "foreground"
            transient = not background and job.tool.result_storage == "transient"
            prepared = await self.prepare_result(result, transient=transient)
            async with self.manager._activity.lock:
                previous = self.manager._records.index[identity]
                if self.sealed or previous.values["status"] in {"completed", "failed", "cancelled"}:
                    return False
                background_now = previous.values["visibility"] != "foreground"
                if transient and background_now:
                    # Accepted detachment can happen while preparing the
                    # payload. Prepare its protected form outside the lock.
                    continue
                await self.commit_result(job, result, previous, prepared, background_now, safe_denial)
                result._transient = transient
                break
        self.manager._emit_callback("on_system_event", "execution_outcome_committed", {
            "execution_id": job.execution_id, "agent_id": job.context.agent_id,
            "tool_name": job.tool.name, "status": "failed" if result.failed else "completed"})
        return True

    async def commit_result(self, job, result, previous, prepared, background, safe_denial):
        health = "error" if result.status in {ToolResultStatus.INTERNAL_ERROR, ToolResultStatus.TRANSIENT_ERROR} else "healthy"
        if previous.values["started_at"] is None:
            health = "unknown"
        observation = job.latest_health_observation
        observation_index = observation.values["observation_index"] + 1 if observation is not None else 1
        finished_at = self.execution_wall_time(previous, job)
        records = [
            capture(self.manager, "executions", execution_id=job.execution_id,
                status="failed" if result.failed else "completed", outcome_unconfirmed=0,
                attention="required" if background or result.failed else "none",
                finished_at=finished_at),
            self.result_payload(job.execution_id, job.context.agent_id, prepared),
            capture(self.manager, "execution_observations", observation_id=identifier("EXECUTION-OBSERVATION"),
                execution_id=job.execution_id, health=health, evidence_kind="terminal_result",
                evidence={"status": result.status.value, "attempts": result.attempts},
                observed_at=finished_at, uncertain=0, observation_index=observation_index),
        ]
        cooldown = None
        cooldown_deadline = None
        if result.status in {ToolResultStatus.TRANSIENT_ERROR, ToolResultStatus.INTERNAL_ERROR} and result.error_kind != "auditor_failure":
            seconds = self.manager.config.activity.tool_cooldown_seconds
            include = self.manager.config.activity.cooldown_downtime == "include"
            sampled_at = self.clock.wall_time()
            cooldown = capture(self.manager, "tool_cooldowns", agent_id=job.context.agent_id,
                tool_name=job.tool.name, fault_id=job.execution_id, accounting_mode="wall_time" if include else "remaining",
                remaining_seconds=None if include else seconds, deadline=sampled_at + seconds if include else None,
                sampled_at=sampled_at, paused_remaining_seconds=None)
            records.append(cooldown)
            cooldown_deadline = self.clock.monotonic() + seconds
        notices, ids = self.notice_records(previous, "terminal", created_at=finished_at)
        try:
            def authorize_result():
                if not safe_denial:
                    owner = self.manager._agents_by_id.get(job.context.agent_id)
                    if owner is None or owner.lifecycle_state != "active" or not self.source_authorized(previous, owner, committing=True):
                        raise PermissionError("Source permission changed before the result was accepted.")
                    self.validate_bindings(job, settling=True)
            await self.commit_outcome((*records, *notices), notifications=ids, dirty=self.artifact_dirty(job),
                                      authority_check=authorize_result)
        finally:
            if cooldown is not None and self.manager._records.index.get(cooldown.identity) == cooldown:
                key = job.context.agent_id, job.tool.name
                self.manager._activity.cooldown_deadlines[key] = cooldown_deadline
                self.manager._activity.ensure_countdown_sampler()
