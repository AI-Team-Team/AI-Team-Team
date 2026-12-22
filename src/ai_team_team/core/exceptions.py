class ATTException(Exception):
    """Base exception for ATT framework errors."""
    pass


class RuntimeAdmissionClosedError(RuntimeError):
    """A local operation was not admitted before shutdown or restore fenced it."""


class TeamCreationLimitError(ValueError):
    """A valid formation cannot satisfy the Host's live creation limits."""


class AgentTeamUnavailableError(ValueError):
    """A team is unavailable for an operation that requires an active participant."""


class LibraryIdentityConflictError(FileExistsError):
    """The reserved identity for a new document library is occupied."""


class LLMGenerationError(ATTException):
    """Raised when LLM generation fails after all retry attempts."""
    pass


class ModelProtocolError(LLMGenerationError):
    """A structurally invalid model response, not provider availability or tool input."""

    def __init__(self, message: str, *, response_received: bool = False, usage: object | None = None) -> None:
        super().__init__(message)
        self.response_received = response_received
        self.usage = usage

class TokenLimitExceededError(ATTException):
    """Raised when a model exceeds its allocated session token budget."""
    pass

class StateRestoreError(ATTException):
    """Raised when persisted state cannot be restored safely."""
    pass


class StatePersistenceError(ATTException):
    """Raised when an authoritative state delta cannot be committed."""


class DatabaseOwnershipError(ATTException):
    """Raised when another manager owns a state database writer lease."""


class AmbiguousTeamContextError(ATTException):
    """Raised when a shared agent has no invocation-scoped team context."""


class ResourceNotFoundError(KeyError):
    """An explicit lookup found no managed resource with the requested identity."""


class TransientLLMError(ATTException):
    """Provider-neutral base error for explicitly retryable LLM failures."""


class LLMRateLimitError(TransientLLMError):
    """Raised for retryable provider rate limiting."""


class LLMServiceError(TransientLLMError):
    """Raised for retryable provider service failures."""


class AgentInvocationDependencyError(ATTException):
    """Raised when nested work would wait for an Agent invocation it depends on."""


class ToolError(Exception):
    """Base class for classified tool execution failures."""

    def __init__(self, message: str, *, error_kind: str | None = None) -> None:
        self.error_kind = error_kind
        super().__init__(message)


class ToolArgumentError(ToolError):
    """Raised when tool arguments cannot be parsed or validated."""


class ToolPermissionError(ToolError):
    """Raised when the active caller is not authorized to use a tool."""


class ToolBusinessError(ToolError):
    """Raised when a valid tool request cannot be fulfilled."""


class RetryableToolError(ToolError):
    """Raised for explicitly transient tool failures."""
