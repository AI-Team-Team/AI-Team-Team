"""Shared execution evidence for coordinated foreground and independent workers."""

import asyncio

from ai_team_team.core.strategies.shared import _is_private_call
from ai_team_team.database.persistence.records import thaw
from ..activity.values import capture, identifier, scope_fields
from ..timing import causal_wall_time
from .dispatch import digest


class EvidenceMixin:
    def execution_wall_time(self, execution, job, *predecessors):
        values = execution.values
        evidence_at = ()
        if job is not None:
            health = job.latest_health_observation
            evidence_at = (job.latest_attempt_at, health.values["observed_at"] if health is not None else None)
        elif values["started_at"] is not None:
            # Restored executions retain their evidence without a live job.
            fields = {"execution_attempts": "started_at", "execution_observations": "observed_at"}
            moments = (row.values[fields[row.table_name]] for row in self.manager._records.snapshot()
                       if row.table_name in fields and row.values["execution_id"] == values["execution_id"])
            evidence_at = (max((moment for moment in moments if moment is not None), default=None),)
        return causal_wall_time(self.clock, values["created_at"], values["started_at"], values["finished_at"],
                                *evidence_at, *predecessors)

    async def admission_records(self, context, tool, args, kwargs, *, execution_id, call_id,
                                visibility="foreground", description="", labels=(), sources=(), redact_input=False):
        bound = tool._signature.bind(*thaw(args), **thaw(kwargs))
        private = _is_private_call(tool.name, dict(bound.arguments))
        transient = private or redact_input
        if transient:
            # The source identity is required to validate transitive result ownership on restore.
            source = next((item for item in sources if item["kind"] == "execution_result"), None)
            arguments = {"args": [], "kwargs": {"execution_id": source["execution_id"]}} if source is not None else {}
        else:
            arguments = {"args": thaw(args), "kwargs": thaw(kwargs)}
        inputs = {"arguments": arguments, "transient": transient}
        input_digest = await asyncio.to_thread(digest, inputs)
        invocation = self.manager._records.index.get(("activity_invocations", (context.invocation_id,)))
        created_at = causal_wall_time(self.clock, invocation.values["started_at"] if invocation is not None else None)
        return (
            capture(self.manager, "executions", execution_id=execution_id, agent_id=context.agent_id,
                invocation_id=context.invocation_id, **scope_fields(context.scope), tool_name=tool.name,
                effects=tool.execution_contract.effects, runtime_generation=context.generation,
                visibility=visibility, status="queued", attention="none", outcome_unconfirmed=0,
                created_at=created_at, call_id=call_id,
                contract_snapshot={**tool.execution_contract.model_dump(mode="json"), "executor": tool.executor,
                                   "result_storage": tool.result_storage},
                metadata={"description": "" if redact_input else description, "labels": [] if redact_input else list(labels),
                          "origin": "model" if context.invocation_id else "host"},
                source_references=sources),
            capture(self.manager, "execution_payloads", payload_id=f"INPUT-{execution_id}", agent_id=context.agent_id,
                execution_id=execution_id, content_kind="input", content=inputs, digest=input_digest),
        )

    async def prepare_result(self, result, *, transient):
        body = None if transient else result.content
        if not transient and result._chat_read_acknowledgement is not None:
            # Only the personal checkpoint can publish this observation and
            # its read acknowledgement together. Keep generic evidence safe.
            body = "Personal chat content is delivered through its read checkpoint."
        content = {"status": result.status.value, "content": body,
                   "error_kind": result.error_kind, "attempts": result.attempts, "transient": transient}
        if result._directory_source_indices is not None and not result.failed:
            content["directory_source_indices"] = result._directory_source_indices
        return content, await asyncio.to_thread(digest, content)

    def result_payload(self, execution_id, owner, prepared):
        content, content_digest = prepared
        return capture(self.manager, "execution_payloads", payload_id=f"RESULT-{execution_id}",
                       agent_id=owner, execution_id=execution_id, content_kind="result", content=content, digest=content_digest)
