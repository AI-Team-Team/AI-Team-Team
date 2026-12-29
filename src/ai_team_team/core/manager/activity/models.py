"""Bounded provider requests with durable dispatch, claims, and factual usage."""

import asyncio
import contextvars
import json
import math
import random
from contextlib import asynccontextmanager
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from threading import Event

from ai_team_team.core.adapters import HandlerClientAdapter
from ai_team_team.core.exceptions import ModelProtocolError, TokenLimitExceededError
from ai_team_team.core.response import LLMResponse, ToolCall
from ai_team_team.core.utils import (
    _actual_usage,
    _configured_output_limit,
    _count_request_input_tokens,
    _is_retryable_llm_error,
    _output_limit_parameter,
    _provider_field,
    _usage_field,
    _invoke_provider,
)
from ai_team_team.database.persistence.records import freeze, thaw
from ai_team_team.database.persistence.receipts import settle_commit

from ..timing import causal_wall_time
from .values import InstructionFrameChanged, InteractionWakeDeferred, ModelUnavailable, capture, identifier


@dataclass(repr=False)
class _ProviderOutcome:
    """Factual provider evidence survives cancellation of its local waiter."""

    response: LLMResponse | str | None = None
    error: BaseException | None = None


class ModelRequestService:
    def __init__(self, activity):
        self.activity = activity
        self.manager = activity.manager
        self.live = {}
        self.owners = {}
        self.tasks = set()
        self.indexing_requests = 0
        self.jitter = random.uniform
        self.admitted_requests = 0
        self.admitted_owners = set()
        self.capacity = asyncio.Event()

    async def acquire_slot(self, agent_id):
        while (agent_id in self.admitted_owners
               or self.admitted_requests >= self.manager.config.activity.max_concurrent_model_requests):
            self.capacity.clear()
            await self.capacity.wait()
        self.admitted_requests += 1
        self.admitted_owners.add(agent_id)

    def release_slot(self, agent_id):
        self.admitted_requests -= 1
        self.admitted_owners.remove(agent_id)
        self.capacity.set()

    async def wait_deadline(self, deadline):
        await self.activity.clock.sleep(max(0, deadline - self.activity.clock.monotonic()))

    def retry_boundary(self, error):
        """Typed provider metadata only; never classify error message strings."""
        value = getattr(error, "retry_after", None)
        if value is None:
            headers = getattr(getattr(error, "response", None), "headers", {})
            value = (
                headers.get("Retry-After", headers.get("retry-after"))
                if hasattr(headers, "get")
                else None
            )
        if isinstance(value, bool) or value is None:
            return None
        try:
            delay = float(value)
            if math.isfinite(delay) and delay >= 0:
                return self.activity.clock.wall_time() + delay
        except (TypeError, ValueError, OverflowError):
            try:
                return max(
                    self.activity.clock.wall_time(), parsedate_to_datetime(value).timestamp()
                )
            except (TypeError, ValueError, OverflowError, AttributeError):
                pass
        return None

    @asynccontextmanager
    async def provider_slot(self, session, timeout):
        agent_id = session.agent_id
        acquire = asyncio.create_task(self.acquire_slot(agent_id))
        timer = asyncio.create_task(self.wait_deadline(self.activity.clock.monotonic() + timeout))
        try:
            done, _pending = await asyncio.wait(
                (acquire, timer), return_when=asyncio.FIRST_COMPLETED
            )
            if acquire not in done:
                raise TimeoutError(
                    "The model sequence budget expired waiting for provider capacity."
                )
            acquire.result()
            yield
        finally:
            acquire.cancel()
            timer.cancel()

            async def release():
                await asyncio.gather(acquire, timer, return_exceptions=True)
                if acquire.cancelled() or acquire.exception() is not None:
                    return
                live = self.live.get(agent_id)
                if live is not None and not live.done():
                    live.add_done_callback(lambda _done: self.release_slot(agent_id))
                else:
                    self.release_slot(agent_id)

            await settle_commit(asyncio.create_task(release()))

    async def _call(self, client, kwargs, prepare_dispatch):
        generate = getattr(client, "generate", client)
        if isinstance(client, HandlerClientAdapter) and getattr(generate, "__func__", None) is HandlerClientAdapter.generate:
            return await generate(**kwargs, _prepare_dispatch=prepare_dispatch)
        return await _invoke_provider(generate, kwargs, prepare_dispatch=prepare_dispatch)

    async def bounded_call(self, session, client, kwargs, timeout, prepare_dispatch, provider_outcome):
        deadline = self.activity.clock.monotonic() + timeout
        previous = self.live.get(session.agent_id)
        if previous is not None and not previous.done():
            error = ModelUnavailable(
                "A previous local provider request has not stopped.", recoverable=True
            )
            error.request_sent = False
            raise error
        provider_context = contextvars.Context()
        # A trusted adapter can inspect factual scope, but receives no tool
        # actor, personal admission, or inherited governance authority.
        provider_context.run(self.manager._active_team.set, self.activity.team_for(session))
        request_context = contextvars.copy_context()
        stopped = Event()

        def prepare(prompt):
            return request_context.run(prepare_dispatch, prompt, deadline, stopped)

        async def invoke():
            try:
                provider_outcome.response = await self._call(client, kwargs, prepare)
            except BaseException as error:
                provider_outcome.error = error
                raise
            return provider_outcome.response

        task = asyncio.create_task(
            invoke(),
            context=provider_context,
            name=f"att-provider-{session.agent_id}",
        )
        self.live[session.agent_id] = task
        self.owners[task] = session.provider_owner_id or session.agent_id
        self.tasks.add(task)

        def finished(done):
            self.tasks.discard(done)
            self.owners.pop(done, None)
            if self.live.get(session.agent_id) is done:
                self.live.pop(session.agent_id, None)
            if not done.cancelled():
                done.exception()

        task.add_done_callback(finished)
        timer = asyncio.create_task(self.wait_deadline(deadline), context=contextvars.Context())
        try:
            done, _ = await asyncio.wait((task, timer), return_when=asyncio.FIRST_COMPLETED)
            if task in done:
                result = task.result()
                if self.activity.clock.monotonic() < deadline:
                    return result
                raise TimeoutError("The model response arrived after its admitted deadline.")
            stopped.set()
            task.cancel()
            await asyncio.sleep(0)
            raise TimeoutError("The model request exceeded its admitted local wait budget.")
        except asyncio.CancelledError:
            stopped.set()
            if not task.done() and not task.cancelling():
                task.cancel()
            raise
        finally:
            timer.cancel()
            await asyncio.gather(timer, return_exceptions=True)

    async def settle_request(self, claim_id, *, settlement, outcome, actual_usage=None):
        """Keep the local ledger update alive until its receipt or write error."""
        task = asyncio.create_task(self.manager.token_budget.settle_claim(
            claim_id, settlement=settlement, outcome=outcome, actual_usage=actual_usage, allow_closing=True,
        ), name=f"att-model-settlement-{claim_id}")
        await settle_commit(task)

    def estimated_output_usage(self, response, alias):
        if isinstance(response, str):
            return self.manager.count_tokens(response, alias)
        if not isinstance(response, LLMResponse) or not isinstance(response.tool_calls, list):
            return None
        if response.text is not None and not isinstance(response.text, str):
            return None
        output = response.text or ""
        if response.tool_calls:
            try:
                output += json.dumps([call.to_dict() for call in response.tool_calls], ensure_ascii=False, allow_nan=False)
            except (AttributeError, TypeError, ValueError):
                return None
        return self.manager.count_tokens(output, alias)

    async def availability(
        self, session, alias, sequence_id, error, *, earliest=None, recoverable=False
    ):
        policy = self.manager.config.activity.llm
        live = self.live.get(session.agent_id)
        record = capture(
            self.manager,
            "model_availability",
            agent_id=session.agent_id,
            model_alias=alias,
            sequence_id=sequence_id,
            status="recoverable" if recoverable else "remediation_required",
            reason=type(error).__name__,
            request_budget=min(
                policy.sequence_timeout_seconds,
                policy.model_timeouts.get(alias, policy.request_timeout_seconds),
            ),
            sequence_budget=policy.sequence_timeout_seconds,
            earliest_admission_at=earliest,
            last_confirmed={
                "error_type": type(error).__name__,
                "local_request_pending": live is not None and not live.done(),
            },
        )
        await self.activity.commit(session, (record,))
        self.manager._emit_callback(
            "on_system_event",
            "model_unavailable",
            {
                "agent_id": session.agent_id,
                "model_alias": alias,
                "sequence_id": sequence_id,
                "error_type": type(error).__name__,
                "recoverable": recoverable,
                "earliest_admission_at": earliest,
            },
        )

    async def generate(
        self,
        session,
        *,
        prompt,
        system_instruction,
        tools=None,
        temperature=0.3,
        require_json=False,
        maintenance_segment=None,
        audit_profile=None,
        auxiliary=False,
        system_instruction_factory=None,
    ):
        manager, activity = self.manager, self.activity
        policy = manager.config.activity.llm
        binding = session.provider_binding
        if binding is None:
            raise RuntimeError("Model requests require a captured provider binding.")
        alias, client = binding
        ordinary = not auxiliary and maintenance_segment is None and audit_profile is None
        tracks_availability = ordinary or audit_profile is not None
        invocation_requests = session.invocation_requests if ordinary or auxiliary else None
        invocation = manager._records.index.get(("activity_invocations", (session.invocation_id,)))
        invocation_started_at = invocation.values["started_at"] if invocation is not None else None
        auxiliary_invocation = session.invocation_id if auxiliary else None
        auxiliary_version = session.context_version
        auxiliary_execution = None
        if auxiliary:
            if auxiliary_invocation is None:
                raise RuntimeError("Auxiliary model requests require an open invocation.")
            execution_id = manager._active_tool_invocation_id.get()
            execution = manager._records.index.get(("executions", (execution_id,)))
            if (execution is not None and execution.values["agent_id"] == session.agent_id
                    and execution.values["invocation_id"] == auxiliary_invocation):
                auxiliary_execution = execution_id
        sequence_id = identifier("SEQUENCE")
        start = activity.clock.monotonic()
        deadline = start + policy.sequence_timeout_seconds
        if audit_profile is not None:
            deadline = min(
                deadline, start + max(0, activity.audit_time_remaining(audit_profile))
            )
        earliest = None
        failure = None
        captured_observations = ()
        other_transient = False
        if ordinary:
            prompt, captured_observations, other_transient = activity.capture_transient_input(session, prompt)
        immutable_prompt = freeze(prompt)
        prompt_copy = await asyncio.to_thread(thaw, immutable_prompt)
        if system_instruction_factory is not None:
            system_instruction = system_instruction_factory()
        output_budget = _configured_output_limit(manager, alias)
        retries = policy.max_retries if maintenance_segment is None else 0
        attempt = 1
        rebuild_frame = False
        candidates = None
        input_tokens = None
        while attempt <= retries + 1:
            if rebuild_frame:
                if ordinary:
                    await activity.prepare_frame(session)
                    if system_instruction_factory is not None:
                        system_instruction = system_instruction_factory()
                    retry_prompt, captured_observations, other_transient = activity.capture_transient_input(
                        session, activity.require_agent(session.agent_id).messages,
                    )
                    prompt_copy = await asyncio.to_thread(thaw, freeze(retry_prompt))
                else:
                    prompt_copy = await asyncio.to_thread(thaw, immutable_prompt)
                candidates = None
                rebuild_frame = False
            if ordinary:
                activity.require_interaction_wake(session)
            instructions = activity.eligible_frame_instructions(session, candidates) if ordinary else {}
            candidates = frozenset(instructions)
            instruction_message = activity.instruction_message(instructions)
            eligible = ()
            if ordinary or input_tokens is None:
                estimated_prompt, eligible = activity.transient_prompt(
                    session, prompt_copy, captured_observations,
                )
                if instruction_message is not None:
                    estimated_prompt = [*estimated_prompt, instruction_message]
                input_tokens = await asyncio.to_thread(
                    _count_request_input_tokens,
                    manager,
                    alias,
                    estimated_prompt,
                    system_instruction,
                    tools,
                )
            remaining = deadline - activity.clock.monotonic()
            if remaining <= 0:
                break
            timeout = min(
                policy.model_timeouts.get(alias, policy.request_timeout_seconds), remaining
            )
            request_id = identifier("REQUEST")
            if audit_profile is not None:
                request = capture(
                    manager,
                    "audit_model_requests",
                    request_id=request_id,
                    audit_id=audit_profile["audit_id"],
                    scoped_agent_id=session.agent_id,
                    invocation_id=session.invocation_id,
                    frame_id=identifier("AUDIT-FRAME"),
                    input_version=0,
                    model_alias=alias,
                    attempt_index=attempt,
                    dispatch_state="unsent",
                    outcome="pending",
                    created_at=activity.clock.wall_time(),
                    request_budget=timeout,
                    sequence_budget=remaining,
                )
            elif maintenance_segment is None:
                request = capture(
                    manager,
                    "model_requests",
                    model_request_id=request_id,
                    frame_id=session.frame_id if ordinary else None,
                    auxiliary_invocation_id=auxiliary_invocation,
                    auxiliary_execution_id=auxiliary_execution,
                    agent_id=session.agent_id,
                    model_alias=alias,
                    attempt_index=attempt,
                    input_version=auxiliary_version if auxiliary else session.context_version,
                    dispatch_state="unsent",
                    outcome="pending",
                    created_at=causal_wall_time(activity.clock, invocation_started_at),
                    request_budget=timeout,
                    sequence_budget=remaining,
                )
            else:
                from ai_team_team.core.memory.sanitization import content_digest

                request = capture(
                    manager,
                    "memory_index_requests",
                    request_id=request_id,
                    segment_id=maintenance_segment.segment_id,
                    beneficiary_agent_id=maintenance_segment.agent_id,
                    source_version=1,
                    model_alias=alias,
                    attempt_index=maintenance_segment.attempts + 1,
                    input_digest=content_digest(str(prompt)),
                    dispatch_state="unsent",
                    outcome="pending",
                    created_at=activity.clock.wall_time(),
                )
            claim_id = None
            sent = False
            response = None
            provider_outcome = _ProviderOutcome()
            projected_handoff = ()
            transient_presented = False
            eligible_ids = frozenset(item.execution_id for item in eligible)

            def check_instruction_frame():
                if ordinary:
                    activity.require_interaction_wake(session)
                    remaining_instructions = activity.eligible_frame_instructions(session, candidates)
                    if remaining_instructions.keys() != candidates:
                        raise InstructionFrameChanged(remaining_instructions)

            def prepare_dispatch(provider_prompt, provider_deadline, stopped):
                nonlocal sent, projected_handoff, transient_presented
                # Direct clients and built-in handlers reach this point inside
                # the provider task or its synchronous worker, without another queue hop.
                with manager._resources._lock, manager._snapshot_lock:
                    if stopped.is_set():
                        raise TimeoutError("The model request expired before provider dispatch.")
                    self.check_request(session, maintenance_segment, audit_profile,
                                       auxiliary_invocation=auxiliary_invocation)
                    check_instruction_frame()
                    projected, presented = activity.transient_prompt(
                        session, provider_prompt, captured_observations, eligible=eligible_ids,
                    )
                    if instruction_message is not None:
                        projected = [*projected, dict(instruction_message)]
                    if stopped.is_set() or activity.clock.monotonic() >= provider_deadline:
                        raise TimeoutError("The model request expired before provider dispatch.")
                    if ordinary:
                        session.presenting_instructions = candidates
                        presented_ids = {item.execution_id for item in presented}
                        projected_handoff = tuple(item for item in session.transient_delivery if item.execution_id in presented_ids)
                        session.transient_delivery = ()
                        transient_presented = other_transient or bool(presented)
                    sent = True
                return projected

            try:
                self.check_request(session, maintenance_segment, audit_profile, auxiliary_invocation=auxiliary_invocation)
                check_instruction_frame()
                claim_id = await manager.token_budget.reserve_request(
                    request,
                    input_tokens,
                    output_budget,
                    related_records=activity.claim_records(session, request, "reserved", instructions=candidates)
                    if ordinary else (),
                    authority_check=check_instruction_frame if ordinary else None,
                )
                if invocation_requests is not None:
                    invocation_requests[request_id] = claim_id
                if tracks_availability:
                    session.last_request_id = request_id
                parameter = _output_limit_parameter(client)
                if alias in manager.config.model_token_limits and parameter is None:
                    raise ValueError("A quota-limited client must accept an output-token limit.")
                kwargs = {
                    "prompt": prompt_copy,
                    "system_instruction": system_instruction,
                    "temperature": temperature,
                    "require_json": require_json,
                }
                if tools:
                    kwargs["tools"] = list(tools)
                if parameter:
                    kwargs[parameter] = output_budget
                async with self.provider_slot(
                    session, max(0, deadline - activity.clock.monotonic())
                ):
                    self.check_request(session, maintenance_segment, audit_profile, auxiliary_invocation=auxiliary_invocation)
                    check_instruction_frame()
                    remaining_now = deadline - activity.clock.monotonic()
                    if remaining_now <= 0:
                        raise TimeoutError("The sequence budget expired before provider dispatch.")
                    timeout = min(timeout, remaining_now)
                    dispatched = capture(
                        manager,
                        request.table_name,
                        **{
                            **{
                                key: value
                                for key, value in request.values.items()
                                if key != "state_version"
                            },
                            "dispatch_state": "sent",
                            "dispatched_at": max(
                                activity.clock.wall_time(), request.values["created_at"]
                            ),
                        },
                    )
                    await activity.commit(
                        session,
                        (
                            dispatched,
                            *(
                                activity.claim_records(session, dispatched, "dispatched", instructions=candidates)
                                if ordinary
                                else ()
                            ),
                        ),
                    )
                    self.check_request(session, maintenance_segment, audit_profile, auxiliary_invocation=auxiliary_invocation)
                    remaining_now = deadline - activity.clock.monotonic()
                    if remaining_now <= 0:
                        error = TimeoutError(
                            "The sequence budget expired before provider dispatch."
                        )
                        error.request_sent = False
                        raise error
                    timeout = min(timeout, remaining_now)
                    if tracks_availability:
                        session.availability = "waiting_model"
                    response = await self.bounded_call(session, client, kwargs, timeout, prepare_dispatch, provider_outcome)
                    self.check_request(session, maintenance_segment, audit_profile,
                                       received=True, auxiliary_invocation=auxiliary_invocation)
                if isinstance(response, str):
                    response = LLMResponse(text=response)
                if not isinstance(response, LLMResponse):
                    raise TypeError("A model client must return text or LLMResponse.")
                if (response.text is not None and not isinstance(response.text, str)
                        or not isinstance(response.tool_calls, list)
                        or any(not isinstance(call, ToolCall) or not isinstance(call.name, str) or not call.name
                            or not isinstance(call.arguments, dict) or any(type(key) is not str for key in call.arguments)
                            for call in response.tool_calls)):
                    raise ModelProtocolError("The response violates the native text/tool envelope.", usage=response.usage)
                call_ids = [call.call_id for call in response.tool_calls]
                if any(
                    not isinstance(identity, str) or not identity.strip() for identity in call_ids
                ) or len(set(call_ids)) != len(call_ids):
                    raise ModelProtocolError(
                        "Native tool-call identities must be nonblank and unique within a batch.", usage=response.usage,
                    )
                output_tokens = self.estimated_output_usage(response, alias)
                if output_tokens is None:
                    raise ModelProtocolError("The model output does not have a serializable tool envelope.")
                actual = _actual_usage(response, input_tokens, output_tokens)
                await self.settle_request(
                    claim_id,
                    settlement="known_usage",
                    actual_usage=actual,
                    outcome="completed",
                )
                if ordinary:
                    await activity.confirm_interaction_wake(session)
                if tracks_availability:
                    session.last_request_id = request_id
                    session.availability = "ready"
                if instruction_message is not None:
                    activity.append(session, instruction_message)
                if transient_presented:
                    session.transient_input_presented = True
                    manager._memory.accept_recall_delivery(
                        session.invocation_id, {item.recall[0] for item in projected_handoff if item.recall is not None}
                    )
                return response
            except BaseException as error:
                errors = (error, provider_outcome.error)
                provider_confirmed_unsent = any(getattr(item, "request_sent", None) is False for item in errors)
                confirmed_unsent = not sent or provider_confirmed_unsent
                observed = getattr(error, "observed_response", response)
                if observed is None:
                    observed = getattr(provider_outcome.error, "observed_response", provider_outcome.response)
                response_received = observed is not None or any(getattr(item, "response_received", False) is True for item in errors)
                instruction_response = bool(ordinary and session.presenting_instructions
                                            and not confirmed_unsent and response_received)
                if transient_presented:
                    if provider_confirmed_unsent and response is None:
                        session.transient_delivery = projected_handoff
                    else:
                        session.transient_input_presented = True
                # Cancellation may have arrived after a claim committed but before
                # reserve_request returned its identity to this observer.
                if claim_id is None:
                    claim_id = next(
                        (
                            row.values["claim_id"]
                            for row in manager._records.snapshot()
                            if row.table_name == "model_token_claims"
                            and request_id
                            in (
                                row.values["model_request_id"],
                                row.values["index_request_id"],
                                row.values["audit_request_id"],
                            )
                        ),
                        None,
                    )
                if claim_id is not None:
                    if invocation_requests is not None:
                        invocation_requests[request_id] = claim_id
                    claim = manager._records.index[("model_token_claims", (claim_id,))]
                    if claim.values["settlement"] == "reserved":
                        usage_source = next(
                            (item for item in errors if _provider_field(item, "usage") is not None), observed,
                        )
                        output_tokens = self.estimated_output_usage(observed, alias) if not confirmed_unsent else None
                        known = instruction_response or output_tokens is not None or _usage_field(
                            _provider_field(usage_source, "usage"),
                            "total_tokens", "total_token_count", "prompt_tokens", "input_tokens",
                            "completion_tokens", "output_tokens",
                        ) is not None
                        settlement = (
                            "confirmed_unsent"
                            if confirmed_unsent
                            else "known_usage"
                            if known
                            else "unknown_sent"
                        )
                        await self.settle_request(
                            claim_id,
                            settlement=settlement,
                            actual_usage=_actual_usage(
                                usage_source, input_tokens, output_budget if output_tokens is None else output_tokens
                            )
                            if known and not confirmed_unsent
                            else None,
                            outcome="cancelled"
                            if isinstance(error, (asyncio.CancelledError, InstructionFrameChanged, InteractionWakeDeferred))
                            else "failed",
                        )
                if isinstance(error, asyncio.CancelledError):
                    raise
                from .values import ScopeUnavailable
                if isinstance(error, ScopeUnavailable):
                    raise
                from ai_team_team.core.exceptions import (
                    StatePersistenceError,
                    StateRestoreError,
                    DatabaseOwnershipError,
                    AgentInvocationDependencyError,
                    RuntimeAdmissionClosedError,
                )

                if isinstance(
                    error,
                    (
                        StatePersistenceError,
                        StateRestoreError,
                        DatabaseOwnershipError,
                        AgentInvocationDependencyError,
                        RuntimeAdmissionClosedError,
                    ),
                ):
                    raise
                if isinstance(error, InteractionWakeDeferred):
                    raise
                if isinstance(error, InstructionFrameChanged):
                    candidates = error.notice_ids
                    continue
                if ordinary and not confirmed_unsent:
                    await activity.confirm_interaction_wake(session)
                if instruction_response:
                    activity.append(session, instruction_message)
                    async with activity.lock:
                        await activity.checkpoint(session, extra=activity.claim_records(
                            session, manager._records.index[request.identity], "presented", instructions_only=True,
                        ))
                if ordinary and session.presenting_instructions:
                    session.presenting_instructions = frozenset()
                    activity.defer_suppressed_interactions(session.agent_id)
                if ordinary and confirmed_unsent:
                    activity.require_interaction_wake(session)
                    # Waiting on the ledger can make an otherwise valid
                    # estimate stale before its quota is actually checked.
                    if isinstance(error, TokenLimitExceededError):
                        remaining_instructions = activity.eligible_frame_instructions(session, candidates)
                        if remaining_instructions.keys() != candidates:
                            candidates = frozenset(remaining_instructions)
                            continue
                failure = error
                if isinstance(error, ModelProtocolError) and maintenance_segment is None:
                    if ordinary:
                        await manager.supervisor.observe_model(session, valid=False, error_kind="native_call_identity")
                    raise
                recoverable = (
                    _is_retryable_llm_error(error)
                    or isinstance(error, ModelUnavailable)
                    and error.recoverable
                )
                earliest = self.retry_boundary(error)
                if (
                    earliest is not None
                    and maintenance_segment is None
                    and ("model_requests", (request_id,)) in manager._records.index
                ):
                    await activity.commit(
                        session,
                        (
                            capture(
                                manager,
                                "model_requests",
                                model_request_id=request_id,
                                earliest_retry_at=earliest,
                            ),
                        ),
                    )
                local_pending = (
                    session.agent_id in self.live and not self.live[session.agent_id].done()
                )
                if not recoverable or local_pending or attempt > retries:
                    break
                delay = self.jitter(
                    0,
                    min(
                        policy.backoff_cap_seconds, policy.backoff_base_seconds * 2 ** (attempt - 1)
                    ),
                )
                if earliest is not None:
                    delay = max(delay, earliest - activity.clock.wall_time())
                if delay >= deadline - activity.clock.monotonic():
                    break
                if delay:
                    await activity.clock.sleep(delay)
                attempt += 1
                rebuild_frame = True
        if ordinary:
            activity.require_interaction_wake(session)
        failure = failure or TimeoutError("The model retry sequence exhausted its time budget.")
        recoverable = (
            _is_retryable_llm_error(failure)
            or isinstance(failure, ModelUnavailable)
            and failure.recoverable
        )
        boundary = (
            max(activity.clock.wall_time() + policy.recovery_delay_seconds, earliest or 0)
            if recoverable
            else None
        )
        resource_attempt_id = None
        if isinstance(failure, TokenLimitExceededError) and ordinary:
            owner = activity.require_agent(session.agent_id)
            remedy = await manager._failover.request(owner, activity.team_for(session), failure, failed_binding=binding)
            resource_attempt_id = remedy.attempt_id
            if remedy.status == "APPLIED" or manager._failover.can_resume_with_rebound_provider(owner, binding):
                recoverable, boundary = True, activity.clock.wall_time()
        if ordinary:
            await self.availability(
                session, alias, sequence_id, failure, earliest=boundary, recoverable=recoverable
            )
        raise ModelUnavailable(
            f"Model {alias!r} is unavailable ({type(failure).__name__}).",
            recoverable=recoverable,
            earliest=boundary,
            resource_attempt_id=resource_attempt_id,
        ) from failure

    def check_request(self, session, segment, audit_profile=None, *, received=False, auxiliary_invocation=None):
        if audit_profile is not None:
            team = self.manager.teams.get(audit_profile["temporary_team_id"])
            if (
                self.activity.closing
                or self.manager._closing
                or session.generation != self.activity.generation
                or team is None
                or team.team_kind != "supervisory"
                or not any(agent.agent_id == session.agent_id for agent in team.members)
            ):
                raise asyncio.CancelledError("The scoped audit request is no longer eligible.")
            if self.activity.audit_time_remaining(audit_profile) <= 0:
                raise TimeoutError("The audit request deadline has elapsed.")
            return
        if segment is None:
            self.activity.check_generation(session, validate_scope=not received)
            if auxiliary_invocation is not None and session.invocation_id != auxiliary_invocation:
                raise asyncio.CancelledError("The auxiliary request's invocation has ended.")
            return
        if (
            self.activity.closing
            or self.manager._closing
            or session.generation != self.activity.generation
            or self.manager._memory.segments.get(segment.segment_id) is not segment
            or not self.manager.config.episodic_memory.enabled
        ):
            raise asyncio.CancelledError("The indexing maintenance request is no longer eligible.")
        self.activity.require_agent(segment.agent_id)

    async def index(self, agent, segment, prompt, system_instruction):
        from .values import Session

        session = Session(
            f"index:{segment.segment_id}", f"index:{segment.segment_id}", self.activity.generation
        )
        session.provider_owner_id = agent.agent_id
        session.provider_binding = self.manager._runtime.provider_binding(agent.llm_client)
        self.indexing_requests += 1
        try:
            response = await self.generate(
                session,
                prompt=prompt,
                system_instruction=system_instruction,
                temperature=0.1,
                require_json=True,
                maintenance_segment=segment,
            )
            return response.text or ""
        finally:
            self.indexing_requests -= 1

    def close(self):
        for task in tuple(self.tasks):
            task.cancel()

    def cancel_owner(self, agent_id):
        for task, owner in tuple(self.owners.items()):
            if owner == agent_id:
                task.cancel()
