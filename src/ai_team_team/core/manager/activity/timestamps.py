"""Causal wall times for ordinary invocation evidence."""

from ..timing import causal_wall_time
from .values import capture


def model_request_time(request, settled_at=None):
    return max(value for value in (request.values["created_at"], request.values["dispatched_at"], settled_at)
               if value is not None)


def open_invocation_request_times(index, *, owner=None, pending_settlements=None):
    """Reconstruct request bounds for invocations closed outside their worker."""
    open_ids = {row.values["invocation_id"] for row in index.values()
                if row.table_name == "activity_invocations" and row.values["boundary_at"] is None
                and (owner is None or row.values["agent_id"] == owner)}
    if not open_ids:
        return {}
    times, invocations = {}, {}
    for row in index.values():
        if row.table_name != "model_requests" or (owner is not None and row.values["agent_id"] != owner):
            continue
        frame_id = row.values["frame_id"]
        invocation_id = (index[("notification_frames", (frame_id,))].values["invocation_id"]
                         if frame_id is not None else row.values["auxiliary_invocation_id"])
        if invocation_id in open_ids:
            invocations[row.values["model_request_id"]] = invocation_id
            timestamp = model_request_time(row)
            times[invocation_id] = max(times.get(invocation_id, timestamp), timestamp)
    for row in index.values():
        if row.table_name != "model_token_claims":
            continue
        request_id = row.values["model_request_id"]
        invocation_id = invocations.get(request_id)
        if invocation_id is None:
            continue
        settled_at = row.values["settled_at"]
        if settled_at is None and pending_settlements is not None:
            settled_at = pending_settlements.get(request_id)
        if settled_at is not None:
            times[invocation_id] = max(times[invocation_id], settled_at)
    return times


def invocation_boundary_record(manager, invocation, request_at, *, interrupted):
    return capture(manager, "activity_invocations", invocation_id=invocation.values["invocation_id"],
                   boundary_at=causal_wall_time(manager._activity.clock, invocation.values["started_at"], request_at),
                   interrupted=int(interrupted))
