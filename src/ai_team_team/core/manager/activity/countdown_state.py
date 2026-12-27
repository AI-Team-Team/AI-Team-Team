"""Persisted countdown values and the boundary between live time and downtime."""


def sampled_remaining(row):
    values = row.values
    paused = values["paused_remaining_seconds"]
    if paused is not None:
        return paused
    remaining = values["remaining_seconds"]
    return remaining if remaining is not None else max(0.0, values["deadline"] - values["sampled_at"])


def restored_remaining(row, policy, restoration_wall):
    remaining = sampled_remaining(row)
    if row.values["paused_remaining_seconds"] is not None:
        return remaining
    include = {
        "sleep_plans": policy.sleep_downtime == "include",
        "notification_suppression": policy.suppression_downtime == "include",
        "tool_cooldowns": row.values.get("accounting_mode") == "wall_time",
    }[row.table_name]
    if include:
        remaining -= max(0.0, restoration_wall - row.values["sampled_at"])
    return max(0.0, remaining)


def sampled_fields(row, remaining, wall_time):
    if row.table_name == "tool_cooldowns" and row.values["accounting_mode"] == "wall_time":
        return {"sampled_at": wall_time, "deadline": wall_time + remaining}
    return {"sampled_at": wall_time, "remaining_seconds": remaining}


def sampled_cooldown_fields(row, remaining, wall_time):
    if remaining == 0 and sampled_remaining(row) == 0:
        return None
    return sampled_fields(row, remaining, wall_time)
