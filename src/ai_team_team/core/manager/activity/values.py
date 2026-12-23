"""Live activity coordination values; none are serialized as Python objects."""

import asyncio
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from ai_team_team.core.activity.contracts import CountdownBounds, PersonalScope
from ai_team_team.core.exceptions import LLMGenerationError
from ai_team_team.database.models import ACTIVITY_TABLES
from ai_team_team.database.persistence.records import DomainRecord, thaw


def identifier(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex}"


class SystemClock:
    monotonic = staticmethod(time.monotonic)
    wall_time = staticmethod(time.time)
    sleep = staticmethod(asyncio.sleep)


class ModelUnavailable(LLMGenerationError):
    """Resource evidence, never a voluntary idle choice or a personal answer."""

    def __init__(self, reason: str, *, recoverable: bool = False, earliest: float | None = None, resource_attempt_id: str | None = None):
        super().__init__(reason)
        self.recoverable = recoverable
        self.earliest = earliest
        self.resource_attempt_id = resource_attempt_id


class ScopeUnavailable(Exception):
    """End a complete invocation before admitting personal scope without AT authority."""


class InteractionWakeDeferred(Exception):
    """This pending interaction supplies no eligible reason to wake the Agent."""


class InstructionFrameChanged(Exception):
    """A prepared model request needs a new reservation before provider entry."""

    def __init__(self, notice_ids):
        super().__init__("Instruction presentation changed before provider entry.")
        self.notice_ids = frozenset(notice_ids)


@dataclass(frozen=True)
class InteractionWake:
    notice_ids: frozenset[str]
    prior_scope: Any
    prior_availability: str


@dataclass(frozen=True)
class PendingObservation:
    execution_id: str
    content: str = field(repr=False)
    recall: tuple[str, str] | None = None


@dataclass
class Session:
    agent_id: str
    admission_id: str
    generation: int
    scope: Any = field(default_factory=PersonalScope)
    context_version: int = 0
    active: bool = True
    queued: bool = False
    running: bool = False
    intent: str = "continuing"
    availability: str = "ready"
    invocation_id: str | None = None
    last_checkpoint_invocation_id: str | None = None
    frame_id: str | None = None
    frame_notices: tuple = ()
    frame_instructions: dict[str, str] = field(default_factory=dict, repr=False)
    presenting_instructions: frozenset[str] = field(default_factory=frozenset)
    interaction_wake: InteractionWake | None = None
    last_request_id: str | None = None
    invocation_requests: dict[str, str] = field(default_factory=dict)
    pending_intent: Any = None
    pending_sleep_bounds: CountdownBounds | None = None
    pending_scope: Any = None
    answer: str = ""
    failure: BaseException | None = None
    sleep_id: str | None = None
    sleep_deadline: float | None = None
    recovery_deadline: float | None = None
    pending_event_ids: set = field(default_factory=set)
    interaction_waiters: list = field(default_factory=list)
    prepared_chat_reads: dict = field(default_factory=dict)
    pending_chat_read_acknowledgements: list = field(default_factory=list)
    audit_profile: dict | None = None
    audit_finished: Any = None
    provider_owner_id: str | None = None
    provider_binding: tuple[str, Any] | None = None
    new_transient_observations: list[PendingObservation] = field(default_factory=list, repr=False)
    invocation_observations: dict[str, PendingObservation] = field(default_factory=dict, repr=False)
    transient_delivery: tuple[PendingObservation, ...] = field(default=(), repr=False)
    transient_input_presented: bool = False


def capture(manager, table: str, **values) -> DomainRecord:
    schema = ACTIVITY_TABLES[table]
    key = tuple(values[column.name] for column in schema.primary_key)
    previous = manager._records.index.get((table, key))
    data = thaw(previous.values) if previous else {}
    data.update(values)
    for column in schema.columns:
        if column.nullable:
            data.setdefault(column.name, None)
    data["created_version" if schema.info["append"] else "state_version"] = (
        previous.version
        if previous and schema.info["append"]
        else previous.version + 1
        if previous
        else 1
    )
    return DomainRecord.capture(table, data)


def scope_fields(scope) -> dict:
    return {"scope_kind": scope.kind, "scope_team_id": getattr(scope, "team_id", None)}
