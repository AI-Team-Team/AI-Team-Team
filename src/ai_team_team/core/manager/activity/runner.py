"""Bounded personal invocations; neither backend decides business completion."""

import asyncio
import contextvars

from ai_team_team.core.exceptions import ModelProtocolError, StatePersistenceError, ToolArgumentError
from ai_team_team.core.response import InteractionResult, InteractionStatus, ToolResult, ToolResultStatus
from ai_team_team.core.strategies.provider_frames import _close_interrupted_tool_batch
from ai_team_team.core.strategies.shared import (
    _extract_final_answer,
    _privacy_safe_agent_output,
    _redact_private_tool_calls,
    _scrub_private_window_messages,
    _PRIVATE_TOOL_NAMES,
    _is_private_call,
)
from ai_team_team.core.text_action import has_text_action, parse_text_action, parse_tool_arguments

from .tools import ForegroundToolMixin
from .values import InteractionWakeDeferred, ModelUnavailable, ScopeUnavailable, capture, identifier, scope_fields


class RunnerMixin(ForegroundToolMixin):
    async def run(self, session):
        manager = self.manager
        agent = manager._agents_by_id.get(session.agent_id)
        tokens = []
        next_delivery = ()
        invocation_id = None
        try:
            self.check_generation(session)
            async with manager.agent_invocation(agent):
                # All window changes, including cancellation cleanup and failed
                # checkpoints, stay inside the same person's invocation guard.
                try:
                    self.check_generation(session)
                    invocation_id = session.invocation_id = identifier("INVOCATION")
                    session.transient_input_presented = False
                    tokens = [
                        (self.current, self.current.set(session)),
                        (manager._active_team, manager._active_team.set(self.team_for(session))),
                    ]
                    next_delivery = await self.run_invocation(session, agent) or ()
                except ScopeUnavailable:
                    await self.end_invocation(session)
                except BaseException as error:
                    _close_interrupted_tool_batch(self.team_for(session), agent, manager)
                    await self.interrupt(session, error)
                    if not isinstance(error, ModelUnavailable):
                        raise
                finally:
                    session.provider_binding = None
                    manager._memory._recalled_by_invocation.pop(invocation_id, None)
                    _scrub_private_window_messages(agent)
                    self.manager._executions.scrub_transient_results(session.agent_id, session.invocation_id)
        except BaseException as error:
            if session.active:
                await self.interrupt(session, error, window=False)
            from ai_team_team.core.exceptions import RuntimeAdmissionClosedError
            if not isinstance(error, (asyncio.CancelledError, RuntimeAdmissionClosedError)):
                manager._emit_callback(
                    "on_system_event",
                    "activity_failed",
                    {
                        "agent_id": session.agent_id,
                        "admission_id": session.admission_id,
                        "error_type": type(error).__name__,
                    },
                )
            raise
        finally:
            session.transient_delivery = next_delivery if session.active and not self.closing else ()
            session.presenting_instructions = frozenset()
            session.frame_instructions.clear()
            session.new_transient_observations.clear()
            session.invocation_observations.clear()
            for variable, token in reversed(tokens):
                variable.reset(token)
            session.running = False
            self.fail_observers(session)
            if session.active and not self.closing:
                self.enqueue(session)

    async def interrupt(self, session, error, *, window=True):
        if session.audit_profile is not None:
            return await self.interrupt_audit(session, error)
        owner = self.manager._agents_by_id.get(session.agent_id)
        if owner is not None and owner.lifecycle_state == "dead":
            session.failure, session.active, session.availability = error, False, "closing"
            self.response_observed(session)
            return
        from ai_team_team.database.persistence.receipts import settle_commit
        await settle_commit(asyncio.create_task(
            self.manager.supervisor.release_claims(session.agent_id),
            context=contextvars.Context(), name="att-release-incident-claims",
        ))
        admission = self.manager._records.index.get(
            ("activity_admissions", (session.admission_id,))
        )
        if admission is not None and admission.values["disposition"] == "completed":
            # The accepted boundary already published the stop.
            return
        session.failure = error
        session.active = False
        session.availability = "closing" if self.closing else "unavailable"
        records = (
            capture(
                self.manager,
                "activity_admissions",
                admission_id=session.admission_id,
                disposition="interrupted",
            ),
        )
        async with self.lock:
            if window:
                await self.checkpoint(session, end_invocation=True, interrupted=True, extra=records)
            else:
                await self.commit(session, (*records, self.marker(session)), allow_closing=True)
        if (
            isinstance(error, ModelUnavailable)
            and error.recoverable
            and error.earliest is not None
            and not self.closing
        ):
            self.arm_timer(session, max(0, error.earliest - self.clock.wall_time()), recovery=True)

    async def run_invocation(self, session, agent):
        manager = self.manager
        if session.audit_profile is None:
            async with self.lock:
                admission = manager._records.index[("activity_admissions", (session.admission_id,))]
                invocation = capture(
                    manager,
                    "activity_invocations",
                    invocation_id=session.invocation_id,
                    admission_id=session.admission_id,
                    agent_id=session.agent_id,
                    runtime_generation=session.generation,
                    **scope_fields(session.scope),
                    context_version=session.context_version,
                    started_at=max(self.clock.wall_time(), admission.values["accepted_at"]),
                    interrupted=0,
                )
                await self.commit(session, (invocation, self.marker(session)))
            manager._memory.record_event(
                "activity_invocation_started",
                agent=agent,
                team=self.team_for(session),
                invocation_id=session.invocation_id,
                inherit_context=False,
            )
        _close_interrupted_tool_batch(self.team_for(session), agent, manager)
        if not agent.messages:
            self.append(
                session,
                {
                    "role": "user",
                    "content": "Continue your own admitted activity. You may deliberately choose idle or finite sleep.",
                },
            )
        session.provider_binding = manager._runtime.provider_binding(agent.llm_client)
        model_alias, client = session.provider_binding
        native = manager.config.tool_calling_mode == "native" or (
            manager.config.tool_calling_mode == "auto"
            and manager.probe_native_tool_capability(
                client, agent=agent, team=self.team_for(session)
            )
        )
        batches = 0
        for _request_index in range(manager.config.activity.model_requests_per_invocation):
            session.new_transient_observations.clear()
            self.check_generation(session)
            tools = manager.get_available_tools(self.team_for(session), agent)
            if session.audit_profile is not None:
                tools = manager.supervisor.tools_for(session)
            tools.update(self.control_tools(session))
            from ai_team_team.tool.executions import build_execution_tools
            if session.audit_profile is None:
                tools.update(build_execution_tools(manager))
            await self.prepare_frame(session)
            try:
                response = await self.models.generate(
                    session,
                    prompt=agent.messages,
                    system_instruction=self.instructions(session, tools, native, model_alias=model_alias),
                    system_instruction_factory=lambda: self.instructions(session, tools, native, model_alias=model_alias),
                    tools=list(tools.values()) if native else None,
                    audit_profile=session.audit_profile,
                )
            except InteractionWakeDeferred:
                if await self.withdraw_interaction_wake(session):
                    return ()
                continue
            except ModelProtocolError:
                self.append(session, {"role": "user", "content":
                    "The last model response violated the tool-call protocol. No malformed call was executed. Correct the structure."},
                    capture_content=False)
                async with self.lock:
                    await self.checkpoint(session)
                continue
            scope_lost = False
            try:
                self.check_generation(session)
            except ScopeUnavailable:
                # A lawfully received answer remains this person's memory;
                # losing AT authority prevents effects, not factual retention.
                scope_lost = True
            text = response.text or ""
            if session.audit_profile is None:
                manager.supervisor.sample_semantic_evidence(session.agent_id, session.last_request_id)
            session.answer = ""
            if native:
                await self.native_response(session, response, tools, scope_lost=scope_lost)
                had_batch = bool(response.tool_calls)
            else:
                had_batch = await self.text_response(session, text, tools, scope_lost=scope_lost)
            if scope_lost:
                raise ScopeUnavailable()
            async with self.lock:
                await self.checkpoint(session)
            if had_batch:
                batches += 1
            if session.pending_intent is not None or session.pending_scope is not None:
                break
            if batches >= manager.config.activity.tool_batches_per_invocation:
                break
        budget_yield = session.pending_intent is None and session.pending_scope is None
        return await self.end_invocation(session, budget_yield=budget_yield)

    async def native_response(self, session, response, tools, *, scope_lost=False):
        agent = self.require_agent(session.agent_id)
        calls = response.tool_calls
        if any(
            not isinstance(call.call_id, str) or not call.call_id.strip() for call in calls
        ) or len({call.call_id for call in calls}) != len(calls):
            raise ValueError(
                "Native tool-call identities must be nonblank and unique within a batch."
            )
        await self.manager.supervisor.observe_model(session, valid=True)
        message = {
            "role": "assistant",
            "content": _privacy_safe_agent_output(
                agent, response.text or "", transient_input_presented=session.transient_input_presented
            ),
        }
        if calls:
            if any(_is_private_call(call.name, call.arguments) for call in calls):
                message["content"] = "[private tool payload redacted]"
            message["tool_calls"] = _redact_private_tool_calls(
                [call.to_dict() for call in calls], redact_arguments=session.transient_input_presented,
            )
        self.append(session, message, capture_content=not calls)
        async with self.lock:
            await self.checkpoint(
                session, extra=self.claim_records(session, session.last_request_id, "presented")
            )
        if not calls:
            session.answer = response.text or ""
            self.response_observed(session, answer_ready=True)
            return
        duplicated = {
            name
            for name in ("set_activity_intent", "set_operation_scope")
            if sum(call.name == name for call in calls) > 1
        }
        executions = []
        for call in calls:
            if scope_lost:
                executions.append(asyncio.sleep(0, result=ToolResult(call.call_id, call.name,
                    "The original AgentTeam scope ended; this call was not executed. Continue in a valid personal scope.",
                    status=ToolResultStatus.DENIED, error_kind="scope_ended")))
            elif (
                duplicated
                and call.name in {"set_activity_intent", "set_operation_scope"}
                or not isinstance(call.arguments, dict)
            ):
                executions.append(
                    asyncio.sleep(
                        0,
                        result=ToolResult(
                            call.call_id,
                            call.name,
                            "Duplicate controls or non-object arguments are invalid before control effects execute.",
                            status=ToolResultStatus.INVALID_ARGUMENTS,
                            error_kind="batch_control_conflict",
                        ),
                    )
                )
            else:
                executions.append(
                    self.execute_tool(
                        session, call.name, [], call.arguments, call_id=call.call_id, tools=tools
                    )
                )
        session.availability = "waiting_tool"
        results = await self.execute_batch(executions)
        for result in results:
            await self.manager.supervisor.observe_tool(session, result)
            self.append_observation(session, result, tools, True)
        session.availability = "ready"
        self.check_generation(session)

    async def text_response(self, session, text, tools, *, scope_lost=False):
        agent = self.require_agent(session.agent_id)
        has_action = has_text_action(text)
        action = failure = None
        content = _privacy_safe_agent_output(
            agent, text, transient_input_presented=session.transient_input_presented
        )
        if has_action:
            try:
                action = parse_text_action(text)
                args, kwargs = parse_tool_arguments(action.arguments)
            except ToolArgumentError as error:
                failure = error
                content = "[invalid tool action omitted]"
            else:
                if _is_private_call(action.name, kwargs, positional=args):
                    content = "[private tool payload redacted]"
        self.append(
            session,
            {
                "role": "assistant",
                "content": content,
            },
            capture_content=not has_action,
        )
        async with self.lock:
            await self.checkpoint(
                session, extra=self.claim_records(session, session.last_request_id, "presented")
            )
        if not has_action:
            await self.manager.supervisor.observe_model(session, valid=True)
            session.answer = _extract_final_answer(text) or text
            self.response_observed(session, answer_ready=True)
            return False
        if failure is None:
            session.availability = "waiting_tool"
            result = ToolResult(identifier("CALL"), action.name,
                "The original AgentTeam scope ended; this call was not executed. Continue in a valid personal scope.",
                status=ToolResultStatus.DENIED, error_kind="scope_ended") if scope_lost else (
                await self.execute_batch(
                    [
                        self.execute_tool(
                            session,
                            action.name,
                            args,
                            kwargs,
                            call_id=identifier("CALL"),
                            tools=tools,
                        )
                    ]
                )
            )[0]
        else:
            result = ToolResult(
                identifier("CALL"),
                action.name if action is not None else "<action>",
                str(failure),
                status=ToolResultStatus.INVALID_ARGUMENTS,
                error_kind="action_parse",
            )
        await self.manager.supervisor.observe_model(session, valid=action is not None,
            error_kind="action_structure" if action is None else None)
        await self.manager.supervisor.observe_tool(session, result)
        self.append_observation(session, result, tools, False)
        session.availability = "ready"
        self.check_generation(session)
        return True

    def response_observed(self, session, *, answer_ready=False, stopping=False):
        event = getattr(session, "response_event", None)
        if event is not None:
            event.set()
        for mail_id, future in tuple(getattr(session, "interaction_waiters", ())):
            if future.done():
                continue
            if session.failure is not None:
                future.set_exception(session.failure)
            elif (answer_ready or stopping) and self.notice_presented(f"NOTICE-{mail_id}"):
                invocation_id = session.last_checkpoint_invocation_id if stopping else session.invocation_id
                invocation = self.manager._records.index.get(("activity_invocations", (invocation_id,)))
                if invocation is None or invocation.values["agent_id"] != session.agent_id:
                    future.set_exception(StatePersistenceError("The observed interaction has no committed invocation for this Agent."))
                    continue
                future.set_result(InteractionResult(
                    agent_id=session.agent_id,
                    team_id=invocation.values["scope_team_id"],
                    invocation_id=invocation.values["invocation_id"],
                    status=InteractionStatus.COMPLETED,
                    message_id=mail_id,
                    answer=session.answer,
                ))

    async def end_invocation(self, session, *, budget_yield=False):
        if session.audit_profile is not None:
            return await self.finish_audit_invocation(session)
        async with self.lock:
            invocation_id = session.invocation_id
            original_scope = session.scope
            previous = (
                session.intent,
                session.active,
                session.sleep_id,
                session.sleep_deadline,
            )
            try:
                next_scope = self.continuation_scope(session, requested=session.pending_scope)
                records = []
                intent = session.pending_intent
                if intent is not None:
                    session.intent = intent.kind
                    session.active = False
                    records.append(
                        capture(
                            self.manager,
                            "activity_admissions",
                            admission_id=session.admission_id,
                            disposition="completed",
                        )
                    )
                    if intent.kind == "sleep":
                        records.extend(self.sleep_records(session, intent))
                self.manager._memory.record_event(
                    "activity_invocation_finished",
                    agent=self.require_agent(session.agent_id),
                    team=self.team_for(session),
                    invocation_id=session.invocation_id,
                    inherit_context=False,
                    payload={"intent": session.intent},
                )
                _scrub_private_window_messages(self.require_agent(session.agent_id))
                self.manager._executions.scrub_transient_results(session.agent_id, session.invocation_id)
                session.pending_segment_id = (
                    await self.manager._memory.finalize_activity_invocation(
                        self.require_agent(session.agent_id),
                        self.team_for(session),
                        session.invocation_id,
                    )
                )
                await self.checkpoint(session, end_invocation=True, extra=records, next_scope=next_scope)
            except BaseException:
                if session.invocation_id == invocation_id:
                    # No boundary receipt was published. Withdraw only the
                    # staged controls, not the person's factual observations.
                    (
                        session.intent,
                        session.active,
                        session.sleep_id,
                        session.sleep_deadline,
                    ) = previous
                    session.pending_intent = None
                    session.pending_sleep_bounds = None
                    session.pending_scope = None
                raise
            finally:
                if invocation_id is not None and session.last_checkpoint_invocation_id == invocation_id:
                    # Publish the accepted boundary before any later cleanup can yield.
                    self.finish_boundary(session)
        if session.intent in {"idle", "sleep"}:
            await self.manager.supervisor.release_claims(session.agent_id)
        if budget_yield and session.active and session.scope == original_scope:
            return tuple(session.new_transient_observations)
        return ()

    def finish_boundary(self, session):
        segment_id = getattr(session, "pending_segment_id", None)
        if segment_id is not None and not self.closing:
            self.manager._memory._schedule_segment(segment_id)
        session.pending_segment_id = None
        session.pending_intent = None
        session.pending_sleep_bounds = None
        if not self.closing:
            if session.intent == "sleep":
                self.arm_timer(session, max(0, session.sleep_deadline - self.clock.monotonic()))
                if any(self.notice_can_wake(notice) for notice in self.pending_notices(session.agent_id)):
                    self.schedule_activation(session.agent_id, notification_only=True)
            elif session.intent == "idle" and self.pending_notices(session.agent_id):
                self.schedule_activation(session.agent_id, notification_only=True)
        self.response_observed(session, stopping=session.intent in {"idle", "sleep"})
