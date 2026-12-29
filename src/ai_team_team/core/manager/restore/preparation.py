"""Operation-specific recovery settles in detached state before publication."""

import asyncio

from ..activity.values import capture


def changed_rows(before, after, key):
    original = {key(row): row for row in before}
    return [row for row in after if original.get(key(row)) != row]


async def prepare_domain_recovery(manager, staged, state, annotations, events, *, restoration_start, restoration_wall):
    staged._activity.clock = manager._activity.clock
    await staged._activity.after_restore(restoration_start=restoration_start, restoration_wall=restoration_wall)
    staged._migration.cooldown_deadlines = {
        row.values["team_id"]: restoration_start + row.values["remaining_seconds"]
        for row in staged._records.snapshot()
        if row.table_name == "team_position_cooldowns" and row.values["accounting_mode"] == "remaining"
    }
    # These services settle their own protocols; recovery does not supply votes,
    # reissue invitations, choose models, or execute an interrupted tool.
    await staged._failover.interrupt_pending()
    staged._migration.settle_restored_cases()
    await staged.supervisor.interrupt_restored_assessments()
    reset, requests = [], {}
    for row in staged._records.snapshot():
        if row.table_name == "audit_execution_evidence" and row.values["status"] in {"queued", "running"}:
            reset.append(capture(staged, row.table_name, execution_id=row.values["execution_id"],
                outcome_unconfirmed=1, attention="required"))
        if row.table_name in {"audit_model_requests", "memory_index_requests"} and row.values["outcome"] == "pending":
            request_id = row.values["request_id"]
            unsent = row.values["dispatch_state"] == "unsent"
            reset.append(capture(staged, row.table_name, request_id=request_id,
                dispatch_state="confirmed_unsent" if unsent else "unknown_sent",
                outcome="cancelled" if unsent else "uncertain"))
            claim_field = "audit_request_id" if row.table_name == "audit_model_requests" else "index_request_id"
            requests[claim_field, request_id] = row
    for row in staged._records.snapshot():
        if row.table_name == "model_token_claims" and row.values["settlement"] == "reserved":
            request = next((request for (field, request_id), request in requests.items()
                            if row.values[field] == request_id), None)
            if request is not None:
                unsent = request.values["dispatch_state"] == "unsent"
                reset.append(capture(staged, "model_token_claims", claim_id=row.values["claim_id"],
                    settlement="confirmed_unsent" if unsent else "unknown_sent",
                    settled_at=staged.token_budget.settlement_time(request)))
    if reset:
        await staged._records.commit(reset)
    return await asyncio.to_thread(capture_recovery_delta, staged, state)


def capture_recovery_delta(staged, state):
    """The detached manager has no mutators while large JSON values are copied."""
    original = {row.identity: row for row in state.get("records", ())}
    delta = {"records": tuple(row for row in staged._records.snapshot()
                              if row.table_name != "publication_manifests" and original.get(row.identity) != row)}
    snapshot = staged._memory.snapshot()
    for section, key in (("memory_events", "event_id"), ("memory_segments", "segment_id")):
        delta[section] = changed_rows(state.get(section, ()), snapshot[section], lambda row: row[key])
    delta["governance_cases"] = changed_rows(state.get("governance_cases", ()), staged._governance.snapshot(), lambda row: row["case_id"])
    delta["communication_requests"] = changed_rows(state.get("communication_requests", ()),
        [item.model_dump(mode="json") for item in staged.broker.communication_requests.values()], lambda row: row["request_id"])
    approvals = [item.model_dump(mode="json") for item in staged.broker.communication_approvals.values()]
    changed = changed_rows(state.get("communication_approvals", ()), approvals,
        lambda row: (row["request_id"], row["principal"]["kind"], row["principal"]["principal_id"]))
    changed_ids = {row["request_id"] for row in changed}
    delta["communication_approvals"] = [row for row in approvals if row["request_id"] in changed_ids]
    return delta
