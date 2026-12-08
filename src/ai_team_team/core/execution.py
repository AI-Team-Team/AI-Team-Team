"""Execution projections for owners and Host lifecycle inspection."""

from typing import Literal

from pydantic import Field, computed_field

from .activity.contracts.base import ContractRecord, Identifier
from .activity.contracts.execution import AttentionState, ExecutionState, HealthState
from .activity.contracts.scope import OperationScope


class ResourceClaim(ContractRecord):
    namespace: Identifier
    resource_id: Identifier
    path: str = ""
    access: Literal["read", "write"] = "write"
    subtree: bool = False


class TaskView(ContractRecord):
    execution_id: Identifier
    owner_agent_id: Identifier
    scope: OperationScope
    tool_name: Identifier
    description: str = ""
    labels: tuple[str, ...] = ()
    execution_state: ExecutionState
    health_state: HealthState
    attention_state: AttentionState
    visibility: Literal["foreground", "explicit_background", "detached"]
    outcome_unconfirmed: bool
    created_at: float
    started_at: float | None = None
    finished_at: float | None = None
    cancellation_requested: bool = False
    result_available: bool = False
    suspended: bool = False


class TaskPage(ContractRecord):
    items: tuple[TaskView, ...]
    total_count: int = Field(ge=0)
    next_cursor: str | None = None


class ExecutionHistoryEntry(ContractRecord):
    """Operational metadata for one execution owned by an inactive identity."""

    execution_id: Identifier
    owner_agent_id: Identifier
    execution_state: ExecutionState
    outcome_unconfirmed: bool
    created_at: float
    started_at: float | None = None
    finished_at: float | None = None
    stop_status: Literal["not_requested", "confirmed", "unconfirmed"]

    @computed_field
    @property
    def stop_requested(self) -> bool:
        return self.stop_status != "not_requested"

    @computed_field
    @property
    def stop_confirmed(self) -> bool:
        return self.stop_status == "confirmed"


class TaskControlResult(ContractRecord):
    execution_id: Identifier
    status: Literal["CANCELLED", "REQUESTED", "UNCONFIRMED", "ALREADY_TERMINAL", "ACKNOWLEDGED", "SUSPENDED"]
    durability: Literal["durable", "volatile"]
    state_version: int = Field(gt=0)
