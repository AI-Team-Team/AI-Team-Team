"""Worker-prepared records bound to the time of atomic acceptance."""

import hashlib
import json
import math
import re
import uuid
from dataclasses import dataclass

from .records import DomainRecord, FrozenObject, thaw


@dataclass(frozen=True)
class AcceptanceTimeBinding:
    operation_id: str
    template: "PreparedAcceptanceTime | PreparedResourceApplication"
    migration_request_id: str | None = None
    retired_agent_id: str | None = None
    reactivated_agent_id: str | None = None
    minimum_wall_time: float | None = None
    expired_migration_case_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class AcceptanceClockReading:
    wall_time: float
    monotonic: float

    def __post_init__(self):
        if not math.isfinite(self.wall_time) or not math.isfinite(self.monotonic):
            raise ValueError("An accepted transition requires a finite clock reading.")

    def at_or_after(self, minimum_wall_time: float | None) -> "AcceptanceClockReading":
        if minimum_wall_time is None or self.wall_time >= minimum_wall_time:
            return self
        return AcceptanceClockReading(minimum_wall_time, self.monotonic)


@dataclass(frozen=True)
class AcceptedTimedWrite:
    """Exact receipts and the time readings used inside their transaction."""

    receipts: tuple
    timestamps: tuple

    def __iter__(self):
        return iter(self.receipts)

    def __contains__(self, receipt):
        return receipt in self.receipts


class AcceptanceClockSource:
    """Coordinator-owned clock handoff; SQL workers never inspect the manager."""

    def __init__(self, loop, clock):
        self.loop = loop
        self.reader = clock.wall_time
        self.monotonic = clock.monotonic

    def read(self):
        from concurrent.futures import Future
        from contextvars import Context

        result = Future()

        def sample():
            try:
                reading = AcceptanceClockReading(float(self.reader()), float(self.monotonic()))
            except BaseException as error:
                result.set_exception(error)
            else:
                result.set_result(reading)

        self.loop.call_soon_threadsafe(sample, context=Context())
        return result.result()


@dataclass(frozen=True)
class _CountdownRemainder:
    deadline: float
    captured_remaining: float

    def sample(self, reading):
        return min(self.captured_remaining, max(0.0, self.deadline - reading.monotonic))


@dataclass(frozen=True)
class PreparedAcceptanceTime:
    """Only numeric time anchors change after expensive preparation completes."""

    records: tuple
    fields: tuple
    parts: tuple
    offsets: tuple

    @classmethod
    def prepare(cls, records):
        """Serialize static values on a worker, including large recipient lists."""
        allowed = {
            "parent_acceptances": {"created_at": 0.0},
            "team_topology_events": {"created_at": 0.0},
            "team_position_cooldowns": {"sampled_at": 0.0, "deadline": 600.0},
        }
        if len(records) == 1 and records[0].table_name == "resource_decisions":
            allowed = {"resource_decisions": {"resolved_at": 0.0}}
        adjustments = {}
        timed_tables = set()
        for row in records:
            table = row.table_name
            # Claim releases share the receipt with the position change and retain their captured evidence and times.
            if (table == "health_incidents" and row.values["status"] == "pending"
                    or table == "health_incident_events" and row.values["event_kind"] == "released"):
                continue
            if table not in allowed:
                raise ValueError("This record domain does not support acceptance-time binding.")
            if table in timed_tables:
                raise ValueError("Acceptance-time binding requires one position transition.")
            timed_tables.add(table)
            adjustments[row.identity] = allowed[table]
        if len(adjustments) != len(records) and "team_topology_events" not in timed_tables:
            raise ValueError("Incident releases in a timed commit require a position transition.")
        return cls._prepare(records, adjustments)

    @classmethod
    def prepare_countdown_pause(cls, records, owner, deadlines):
        """Prepare the owner's finite countdown values in the retirement receipt."""
        adjustments = {}
        for row in records:
            if row.identity not in deadlines:
                continue
            deadline = deadlines[row.identity]
            if (row.table_name not in {"sleep_plans", "notification_suppression", "tool_cooldowns"}
                    or row.values["agent_id"] != owner or row.values.get("status", "active") != "active"
                    or row.values["paused_remaining_seconds"] is None or not math.isfinite(deadline)):
                raise ValueError("Only a retiring Agent's active finite countdown may be frozen.")
            remaining = _CountdownRemainder(deadline, row.values["paused_remaining_seconds"])
            adjustments[row.identity] = {
                "paused_remaining_seconds": remaining,
                "sampled_at": 0.0,
            }
            if row.values["remaining_seconds"] is not None:
                adjustments[row.identity]["remaining_seconds"] = remaining
        if adjustments.keys() != deadlines.keys():
            raise ValueError("A retirement countdown has no prepared record.")
        return cls._prepare(records, adjustments)

    @classmethod
    def prepare_countdown_resume(cls, records, owner, durations):
        adjustments = {}
        for row in records:
            if row.identity not in durations:
                continue
            if (row.table_name not in {"sleep_plans", "notification_suppression", "tool_cooldowns"}
                    or row.values["agent_id"] != owner or row.values["paused_remaining_seconds"] is not None
                    or row.values.get("status", "active") != "active"):
                raise ValueError("Only the reactivating Agent's countdowns may resume.")
            adjustments[row.identity] = {"sampled_at": 0.0}
            if row.table_name == "tool_cooldowns" and row.values["accounting_mode"] == "wall_time":
                adjustments[row.identity]["deadline"] = durations[row.identity]
        if adjustments.keys() != durations.keys():
            raise ValueError("A resumed countdown has no prepared record.")
        return cls._prepare(records, adjustments)

    @classmethod
    def _prepare(cls, records, adjustments):
        prefix = f"ATT_ACCEPTANCE_TIME_{uuid.uuid4().hex}_"
        values, fields, offsets = [], [], []
        bodies = [(row, thaw(row.values)) for row in sorted(records, key=lambda row: row.identity)]
        for row, body in bodies:
            row_fields = {}
            for name, offset in adjustments.get(row.identity, {}).items():
                if body[name] is not None:
                    row_fields[name] = offset
                    body[name] = f"{prefix}{len(offsets)}"
                    offsets.append(offset)
            if row_fields:
                fields.append((row.identity, tuple(row_fields.items())))
            values.append((row.table_name, body))
        serialized = json.dumps(values, sort_keys=True, separators=(",", ":"),
            ensure_ascii=False, allow_nan=False).encode()
        # Object keys are sorted during JSON serialization, so placeholder
        # occurrence order may differ from the field-definition order.
        pattern = re.compile(rb'"' + prefix.encode() + rb'(\d+)"')
        matches = tuple(pattern.finditer(serialized))
        parts, start = [], 0
        for match in matches:
            parts.append(serialized[start:match.start()])
            start = match.end()
        parts.append(serialized[start:])
        return cls(tuple(records), tuple(fields), tuple(parts),
            tuple(offsets[int(match.group(1))] for match in matches))

    def bind(self, reading):
        """Bind at final admission without another await or JSON deep copy."""
        def sample(offset):
            if isinstance(offset, _CountdownRemainder):
                return offset.sample(reading)
            return reading.wall_time + offset

        fields = {key: {name: sample(offset) for name, offset in values} for key, values in self.fields}
        records = []
        for row in self.records:
            updated = fields.get(row.identity)
            records.append(row if updated is None else DomainRecord(row.table_name, FrozenObject(tuple(
                (name, updated.get(name, value)) for name, value in row.values.items()))))
        digest = hashlib.sha256()
        for part, offset in zip(self.parts, self.offsets):
            digest.update(part)
            digest.update(json.dumps(sample(offset), allow_nan=False).encode())
        digest.update(self.parts[-1])
        return tuple(records), digest.hexdigest()


@dataclass(frozen=True)
class PreparedResourceApplication:
    """One approved model choice can settle as applied or expired at acceptance."""

    applied: PreparedAcceptanceTime
    expired: PreparedAcceptanceTime
    monotonic_deadline: float

    @classmethod
    def prepare(cls, records, monotonic_deadline):
        if (len(records) != 1 or records[0].table_name != "resource_decisions"
                or records[0].values["status"] != "applied" or not math.isfinite(monotonic_deadline)):
            raise ValueError("Timed resource application requires one approved model choice and a finite deadline.")
        row = records[0]
        expired = DomainRecord.capture(row.table_name, {**row.values, "status": "expired", "selected_alias": None})
        return cls(PreparedAcceptanceTime.prepare(records), PreparedAcceptanceTime.prepare((expired,)), monotonic_deadline)

    @property
    def records(self):
        return self.applied.records

    def bind(self, reading):
        row = self.records[0]
        timestamp = max(reading.wall_time, row.values["resolved_at"])
        template = (self.expired if timestamp >= row.values["deadline"] or reading.monotonic >= self.monotonic_deadline
                    else self.applied)
        return template.bind(AcceptanceClockReading(timestamp, reading.monotonic))
