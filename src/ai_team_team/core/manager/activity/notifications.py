"""Durable addressed arrivals and request-specific presentation evidence."""

import asyncio
import contextvars

from ai_team_team.core.activity.contracts import AgentTeamScope, SourceDeliveryReceipt
from ai_team_team.core.membership import MEMBERSHIP_VOTE_MAIL, MEMBERSHIP_VOTE_MAIL_INSTRUCTIONS

from ..formations.notifications import FORMATION_OUTCOME_MAIL, TEAM_INITIAL_INSTRUCTION, initial_instruction_mail_id
from ..timing import causal_wall_time
from .timestamps import model_request_time
from .values import Session, capture, identifier


_ADDRESSED_INFORMATION = "New addressed information (presentation is not reading, voting, or consent):"


def _archive_notice_lines(event):
    payload = event.payload
    archived_team = payload.get("archived_team_id")
    if (event.event_type, payload.get("reason")) not in (
            ("permission_changed", "library_archived"), ("membership_changed", "team_dissolved"),
    ) or not isinstance(archived_team, str):
        return []
    lines = [f"AgentTeam {archived_team} dissolved and its DocLibs are now read-only archives."]
    if payload.get("personal_archive_available") is True:
        lines.append("Use list_personal_file_archives to see your archive entries.")
    access = payload.get("external_library_access")
    if isinstance(access, dict):
        grants = []
        for team_id, library_ids in sorted(access.items()):
            if isinstance(library_ids, list) and library_ids and all(isinstance(identity, str) for identity in library_ids):
                grants.append(f"AgentTeam {team_id} retained its read grants for archived DocLibs {', '.join(library_ids)}.")
        if grants:
            lines.extend(grants)
            lines.append("Use the receiving AgentTeam's scope to exercise its current read grants.")
    return lines


class NotificationMixin:
    async def reconcile_mail(self, agent_id):
        """Complete a synchronous creation's addressed-source outbox before inference."""
        records, notice_ids = self.mail_records({agent_id})
        if records:
            dirty = self.manager._new_dirty_state()
            dirty["agent_inboxes"].add(agent_id)
            await self.manager._records.commit(records, dirty=dirty, notifications=notice_ids)

    async def deliver_system_event(self, event, *, schedule=True):
        """Trusted framework ingress; ordinary mail cannot choose this profile."""
        classifications = {
            "membership_changed": "membership",
            "permission_changed": "permission",
            "health_incident": "health",
            "recovery_interruption": "recovery",
        }
        classification = classifications.get(event.event_type)
        if classification is None or self.manager._memory.events.get(event.event_id) is not event:
            raise PermissionError("A protected notice requires a registered trusted system event.")
        self.require_agent(event.agent_id)
        async with self.lock:
            self.check_open()
            self.require_agent(event.agent_id)
            notice_id = f"NOTICE-{event.event_id}"
            if ("agent_notifications", (notice_id,)) not in self.manager._records.index:
                dirty = self.manager._new_dirty_state()
                dirty["memory_events"].add(event.event_id)
                try:
                    await self.manager._records.commit(
                        self.system_notice_records(event, classification),
                        dirty=dirty,
                        notifications=(notice_id,),
                    )
                finally:
                    if schedule and ("agent_notifications", (notice_id,)) in self.manager._records.index:
                        self.schedule_notice(notice_id)
            elif schedule:
                self.schedule_notice(notice_id)
            return notice_id

    def system_notice_records(self, event, classification):
        owner = event.agent_id
        marker = self.manager._records.index.get(("agent_activities", (owner,)))
        generation = marker.values["arrival_generation"] + 1 if marker else 1
        session = self.sessions.get(owner) or Session(
            owner, identifier("ADMISSION"), self.generation, active=False, intent="idle"
        )
        notice = capture(
            self.manager,
            "agent_notifications",
            notification_id=f"NOTICE-{event.event_id}",
            agent_id=owner,
            source_kind="system_event",
            system_event_id=event.event_id,
            classification=classification,
            deduplication_key=f"system:{event.event_id}",
            arrival_generation=generation,
            created_at=self.clock.wall_time(),
        )
        return notice, self.marker(session, arrival_generation=generation)

    def pending_notices(self, agent_id):
        records = self.manager._records.snapshot()
        presented = {
            row.values["notification_id"]
            for row in records
            if row.table_name == "notification_claims" and row.values["status"] == "presented"
        }
        return sorted(
            (
                row
                for row in records
                if row.table_name == "agent_notifications"
                and row.values["agent_id"] == agent_id
                and self.notice_pending(row, presented=presented)
            ),
            key=lambda row: (
                row.values["classification"] == "ordinary",
                row.values["arrival_generation"],
                row.values["notification_id"],
            ),
        )

    def _notice_mail(self, notice):
        mail_id = notice.values["mail_id"]
        if mail_id is None:
            return None
        owner = self.manager._agents_by_id.get(notice.values["agent_id"])
        if owner is None:
            return None
        with owner.inbox_lock:
            return next((mail for mail in owner.agent_inbox if mail["message_id"] == mail_id), None)

    @staticmethod
    def _initial_instruction_team(mail):
        if mail is not None and mail["message_type"] == TEAM_INITIAL_INSTRUCTION:
            team_id = mail["payload"].get("team_id")
            if (isinstance(team_id, str) and team_id.strip()
                    and mail["message_id"] == initial_instruction_mail_id(team_id, mail["agent_id"])):
                return team_id
        return None

    def notice_pending(self, notice, *, presented=None):
        mail = self._notice_mail(notice)
        if mail is not None and mail["message_type"] == "governance_choice_request":
            case_id = mail["payload"].get("case_id")
            if not self.manager._governance.is_outstanding(notice.values["agent_id"], case_id):
                return False
        notice_id = notice.values["notification_id"]
        if notice_id in self.covered_notice_ids():
            return False
        if self.summary_event(notice) is not None and not self.summary_counts(notice):
            return False
        already_presented = self.notice_presented(notice_id) if presented is None else notice_id in presented
        return not already_presented and self.manager._messaging.can_present(notice) and not self.suppressed(notice)

    def notice_presented(self, notice_id):
        return any(
            row.table_name == "notification_claims" and row.values["status"] == "presented"
            and row.values["notification_id"] == notice_id
            for row in self.manager._records.snapshot()
        )

    def notice_presentation_uncertain(self, notice_id):
        return any(
            row.table_name == "notification_claims" and row.values["status"] == "uncertain"
            and row.values["notification_id"] == notice_id
            for row in self.manager._records.snapshot()
        )

    def notice_can_wake(self, notice):
        return self.notice_pending(notice) and self._pending_notice_can_wake(notice)

    def _pending_notice_can_wake(self, notice):
        if notice.values["system_event_id"]:
            event = self.manager._memory.events.get(notice.values["system_event_id"])
            if event is not None and event.event_type == "health_incident" and event.payload.get("delivery_mode") == "queue":
                return False
        agent_id = notice.values["agent_id"]
        team_id = self._initial_instruction_team(self._notice_mail(notice))
        if team_id is not None:
            try:
                self.validate_scope(agent_id, AgentTeamScope(team_id=team_id))
            except PermissionError:
                return False
        session = self.sessions.get(agent_id)
        return session is None or session.intent != "sleep" or self.matches_sleep(session, notice)

    def suppressed(self, notice):
        return self.suppressed_except(notice)

    def notice_source(self, notice):
        mail = self._notice_mail(notice)
        if (team_id := self._initial_instruction_team(mail)) is not None:
            return "agent_team", team_id
        if mail is not None and mail["message_type"] == "peer_message_arrived":
            message = self.manager.broker.peer_messages.get(mail["payload"].get("message_id"))
            if message is not None and mail["message_id"] == f"PEER-{message.message_id}-{notice.values['agent_id']}":
                return "agent_team", message.sender_team_id
        if notice.values["chat_message_id"]:
            message = self.manager._records.index[
                ("chat_messages", (notice.values["chat_message_id"],))
            ]
            stream = self.manager._records.index[("chat_streams", (message.values["stream_id"],))]
            return (
                ("agent_team", stream.values["team_id"])
                if stream.values["team_id"]
                else ("agent", message.values["author_agent_id"])
            )
        if notice.values["execution_id"]:
            return "execution", notice.values["execution_id"]
        return "agent", None

    def mail_records(self, agent_ids, *, staged_agents=None, initial_records=(), formation_outcomes=False):
        """Add ordinary mail to a candidate, retaining one arrival marker per owner."""
        records = {row.identity: row for row in initial_records}
        identifiers = []
        staged_agents = staged_agents or {}
        manager = self.manager
        known = {
            row.values["mail_id"]
            for row in manager._records.snapshot()
            if row.table_name == "agent_notifications"
        }
        known.update(row.values["mail_id"] for row in records.values() if row.table_name == "agent_notifications")
        for agent_id in sorted(agent_ids):
            messages = None
            agent = manager._agents_by_id.get(agent_id)
            if agent_id in staged_agents:
                agent = staged_agents[agent_id]
                if (agent is None or agent.agent_id != agent_id or agent.lifecycle_state != "active"
                        or manager.supervisor.is_supervisory_agent(agent_id)):
                    raise PermissionError("Staged mail requires its exact active ordinary identity.")
            elif formation_outcomes and agent is not None and (
                agent.lifecycle_state != "active" or manager._topology.is_agent_pending(agent_id)
            ):
                # Capture only this operation's staged outcome mail. A
                # retirement or death receipt cannot interleave under the
                # activity lock that owns this candidate.
                messages = [
                    mail for mail in manager._inbox.messages(agent, unread_only=False, include_staged=True)
                    if not manager._inbox.is_published(mail.message_id)
                ]
                if any(mail.message_type not in FORMATION_OUTCOME_MAIL for mail in messages):
                    raise PermissionError("Only formation outcome mail may be committed to an unavailable Agent.")
                if agent.lifecycle_state == "dead":
                    withdrawn = {mail.message_id for mail in messages}
                    with agent.inbox_lock:
                        agent.agent_inbox[:] = [mail for mail in agent.agent_inbox if mail["message_id"] not in withdrawn]
                    manager._inbox.finish_staged(withdrawn)
                    continue
            else:
                agent = self.require_agent(agent_id)
            marker_key = ("agent_activities", (agent_id,))
            previous = records.get(marker_key) or manager._records.index.get(marker_key)
            generation = previous.values["arrival_generation"] if previous else 0
            if messages is None:
                messages = manager._inbox.messages(agent, unread_only=False, include_staged=True)
            for mail in messages:
                if mail.message_id in known:
                    continue
                generation += 1
                notice_id = f"NOTICE-{mail.message_id}"
                notice = capture(
                    manager,
                    "agent_notifications",
                    notification_id=notice_id,
                    agent_id=agent_id,
                    source_kind="personal_mail",
                    mail_id=mail.message_id,
                    classification="ordinary",
                    deduplication_key=f"mail:{mail.message_id}",
                    arrival_generation=generation,
                    created_at=self.clock.wall_time(),
                )
                records[notice.identity] = notice
                known.add(mail.message_id)
                identifiers.append(notice_id)
            if generation != (previous.values["arrival_generation"] if previous else 0):
                session = self.sessions.get(agent_id) or Session(
                    agent_id, identifier("ADMISSION"), self.generation, active=False, intent="idle"
                )
                records[marker_key] = self.marker(session, arrival_generation=generation)
        return list(records.values()), tuple(identifiers)

    async def commit_inbox_delta(self, dirty, *, operation_id=None, authority_check=None):
        """Internal domain producers commit mail and notice in the same receipt."""
        async with self.lock:
            staged_agents = {owner: self.manager._agents_by_id.get(owner) for team_id in dirty["teams"]
                if (team := self.manager.teams.get(team_id)) is not None
                and getattr(team, "_publication_pending", False)
                for owner in getattr(team, "_provisional_agent_ids", ())}
            records, notice_ids = self.mail_records(dirty["agent_inboxes"], staged_agents=staged_agents,
                formation_outcomes=self.manager._formations.current_candidate() is not None)
            team_ids = {
                team_id
                for team_id in dirty["teams"]
                if team_id in self.manager.teams
                and self.manager.teams[team_id].team_kind == "ordinary"
            }
            if team_ids:
                records = [
                    *self.manager._records.capture_memberships(team_ids, publish=False),
                    *records,
                ]
                dirty["_relationships_supplied"] = True
            pending_teams = tuple(self.manager.teams[team_id] for team_id in team_ids
                if getattr(self.manager.teams[team_id], "_publication_pending", False))
            dirty["_creation_teams"] = {team.team_id for team in pending_teams}

            def validate_authority():
                for team in pending_teams:
                    if self.manager.teams.get(team.team_id) is not team:
                        raise ValueError("The provisional AgentTeam changed before creation acceptance.")
                    team._creation_publication.validate()
                if authority_check is not None:
                    authority_check()

            try:
                await self.manager._records.commit(records, dirty=dirty, notifications=notice_ids, operation_id=operation_id,
                    authority_check=validate_authority if pending_teams or authority_check is not None else None)
            finally:
                for notice_id in notice_ids:
                    if ("agent_notifications", (notice_id,)) in self.manager._records.index:
                        self.schedule_notice(notice_id)

    def schedule_notice(self, notice_id):
        notice = self.manager._records.index[("agent_notifications", (notice_id,))]
        agent_id = notice.values["agent_id"]
        owner = self.manager._agents_by_id.get(agent_id)
        if owner is None or owner.lifecycle_state != "active":
            return
        if self.closing or self.manager._restore_in_progress:
            return
        if self.manager._topology.is_agent_pending(agent_id):
            return
        if not self.notice_can_wake(notice):
            return
        self.schedule_activation(agent_id, notification_only=True)

    def schedule_activation(self, agent_id, *, notification_only=False):
        if self.closing or self.manager._closing:
            return
        if agent_id in self.activating:
            # A recovery request must not be lost behind a conditional arrival.
            self.activating[agent_id] |= not notification_only
            return
        self.activating[agent_id] = not notification_only

        async def admit():
            try:
                async with self.lock:
                    # A scheduled notice can be presented by an existing
                    # invocation before this task obtains the admission lock.
                    # Recheck all current arrivals so a newer one is not lost.
                    scope = None
                    if not self.activating[agent_id]:
                        eligible = [
                            notice for notice in self.pending_notices(agent_id) if self._pending_notice_can_wake(notice)
                        ]
                        if not eligible:
                            return
                        current = self.sessions.get(agent_id)
                        wake = current.interaction_wake if current is not None else None
                        if wake is not None and all(
                            notice.values["notification_id"] in wake.notice_ids for notice in eligible
                        ):
                            return
                        for notice in eligible:
                            team_id = self._initial_instruction_team(self._notice_mail(notice))
                            if team_id is not None:
                                scope = AgentTeamScope(team_id=team_id)
                                break
                    previous = self.sessions.get(agent_id)
                    if scope is None and previous is not None and previous.intent in {"continuing", "sleep"}:
                        scope = self.continuation_scope(previous)
                    await self._activate_locked(agent_id, scope=scope)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                self.manager._emit_callback(
                    "on_system_event",
                    "activity_admission_deferred",
                    {"agent_id": agent_id, "error_type": type(error).__name__},
                )
            finally:
                self.activating.pop(agent_id, None)

        task = asyncio.create_task(
            admit(), context=contextvars.Context(), name=f"att-admit-{agent_id}"
        )
        self.dispatch_tasks.add(task)
        task.add_done_callback(self.dispatch_tasks.discard)

    async def deliver_mail(self, agent_id, *, message_type, payload, schedule=True, _on_commit=None, _message_id=None, _classification=None):
        from ai_team_team.core.formation import AgentInboxMessage
        from ai_team_team.database.persistence.records import freeze, thaw

        self.require_agent(agent_id)
        if message_type == MEMBERSHIP_VOTE_MAIL:
            raise ValueError("Membership voting mail is generated by an accepted membership proposal.")
        if (_message_id is not None or _classification is not None) and self.manager._active_tool_agent.get() is not None:
            raise PermissionError("Only trusted framework ingress may choose protected mail identities.")
        if self.manager.supervisor.is_supervisory_agent(agent_id):
            raise PermissionError("Ordinary personal mail cannot select an audit identity.")
        # Validate the entire wire value before touching the recipient's inbox.
        safe_payload = thaw(freeze(payload))
        AgentInboxMessage(
            message_id=identifier("MAIL"),
            agent_id=agent_id,
            message_type=message_type,
            payload=safe_payload,
            created_at=self.clock.wall_time(),
        )
        async with self.lock:
            self.check_open()
            # Lifecycle transitions can finish while this ingress waits. Keep
            # the accepted owner reference for rollback even if it is removed.
            agent = self.require_agent(agent_id)
            operation_id = identifier("MAIL-COMMIT")
            mail_id = None
            prior_mail_ids = {mail["message_id"] for mail in agent.agent_inbox}
            notice_ids = ()
            try:
                mail_id = self.manager._inbox.notify(agent_id, message_type, safe_payload, message_id=_message_id, staged=True)
                dirty = self.manager._new_dirty_state()
                dirty["agent_inboxes"].add(agent_id)
                records, notice_ids = self.mail_records({agent_id})
                if _classification is not None:
                    records = [capture(self.manager, row.table_name, **{**dict(row.values), "classification": _classification})
                        if row.table_name == "agent_notifications" and row.values["mail_id"] == mail_id else row for row in records]
                receipt = await self.manager._records.commit(
                    records, dirty=dirty, notifications=notice_ids, operation_id=operation_id
                )
            except BaseException:
                if operation_id not in self.manager._records.receipts and mail_id is not None and mail_id not in prior_mail_ids:
                    with agent.inbox_lock:
                        agent.agent_inbox[:] = [
                            item for item in agent.agent_inbox if item["message_id"] != mail_id
                        ]
                raise
            finally:
                if mail_id is not None:
                    self.manager._inbox.finish_staged((mail_id,))
                accepted = self.manager._records.receipts.get(operation_id)
                if accepted is not None and _on_commit is not None:
                    # Internal local dispatch, not an observer callback. A lost
                    # response cannot strand an accepted scoped instruction.
                    committed = accepted[0]
                    _on_commit(SourceDeliveryReceipt(
                        message_id=mail_id,
                        notification_ids=notice_ids,
                        durability=committed.durability,
                        state_version=committed.state_version,
                    ))
                for notice_id in notice_ids:
                    if (
                        schedule
                        and ("agent_notifications", (notice_id,)) in self.manager._records.index
                    ):
                        self.schedule_notice(notice_id)
            return SourceDeliveryReceipt(
                message_id=mail_id,
                notification_ids=notice_ids,
                durability=receipt.durability,
                state_version=receipt.state_version,
            )

    async def prepare_frame(self, session):
        if session.audit_profile is not None:
            return await self.prepare_audit_frame(session)
        async with self.lock:
            await self.reconcile_mail(session.agent_id)
            session.frame_instructions.clear()
            session.presenting_instructions = frozenset()
            if session.interaction_waiters:
                self.defer_suppressed_interactions(session.agent_id)
            self.bound_window(session)
            agent = self.require_agent(session.agent_id)
            if (
                agent.messages
                and agent.messages[-1].get("role") == "assistant"
                and not agent.messages[-1].get("tool_calls")
            ):
                self.append(
                    session,
                    {
                        "role": "user",
                        "content": "Continue your own admitted activity. Deliberately choose idle or finite sleep when appropriate.",
                    },
                )
            notices = self.pending_notices(session.agent_id)[
                : self.manager.config.activity.notification_frame_limit
            ]
            session.frame_id = identifier("FRAME")
            session.frame_notices = tuple(notices)
            session.context_version += 1
            references = [
                {
                    "notification_id": item.values["notification_id"],
                    "source_kind": item.values["source_kind"],
                    "source_id": item.values["mail_id"]
                    or item.values["chat_message_id"]
                    or item.values["execution_id"]
                    or item.values["system_event_id"],
                }
                for item in notices
            ]
            if references:
                lines = [_ADDRESSED_INFORMATION]
                for item in references:
                    reference = f"- {item['source_kind']}: {item['source_id']} (notification {item['notification_id']})."
                    if item["source_kind"] == "personal_mail":
                        mail = next(
                            (
                                mail
                                for mail in self.manager._inbox.list(
                                    session.agent_id, unread_only=False
                                )
                                if mail.message_id == item["source_id"]
                            ),
                            None,
                        )
                        if mail is not None and mail.message_type == "personal_instruction":
                            # Keep the actual instruction out of the saved window
                            # until provider entry checks the live preference.
                            session.frame_instructions[item["notification_id"]] = f"{reference}\n{mail.payload.get('text', '')}"
                            continue
                        lines.append(reference)
                        if mail is not None and mail.message_type == "governance_choice_request":
                            lines.append(
                                f"You received a governance voting email `{mail.message_id}`. You may use open_agent_mail to inspect it and independently decide whether to use submit_governance_choice. Reading is not voting."
                            )
                        elif mail is not None and mail.message_type == MEMBERSHIP_VOTE_MAIL:
                            lines.append(
                                f"You received a system email `{mail.message_id}` about a membership vote. "
                                f"Use open_agent_mail to inspect its proposal reference. {MEMBERSHIP_VOTE_MAIL_INSTRUCTIONS}"
                            )
                        else:
                            lines.append(
                                "Use open_agent_mail to inspect this mail; opening is not a reply or a public choice."
                            )
                        continue
                    lines.append(reference)
                    if item["source_kind"] == "execution":
                        execution = self.manager._records.index[("executions", (item["source_id"],))]
                        lines.append(f"Execution {item['source_id']}: last confirmed {execution.values['status']}; "
                            f"outcome unconfirmed: {bool(execution.values['outcome_unconfirmed'])}. "
                            "Use task inspection and result tools deliberately; presentation is not acknowledgement.")
                    elif item["source_kind"] == "system_event":
                        event = self.manager._memory.events.get(item["source_id"])
                        if event is None:
                            continue
                        if event.event_type == "notification_summary":
                            notice = self.manager._records.index[("agent_notifications", (item["notification_id"],))]
                            for group in self.summary_counts(notice):
                                lines.append(f"{group['source_kind']} {group['source_id'] or ''}: {group['count']} unread items; summary only.")
                        elif event.event_type == "health_incident":
                            lines.append(f"Technical health incident {event.payload['incident_id']} requires explicit handling. "
                                "Use inspect_health_incident, then claim and acknowledge the exact generation if authorized. "
                                "Reading, ordinary output, and activity termination never acknowledge it.")
                            handler = event.payload.get("handler")
                            if handler is not None and handler["kind"] == "agent_team":
                                lines.append(f"The designated handling AgentTeam is {handler['principal_id']}. "
                                    "Select that current-member team scope before exercising its incident authority; personal mail itself grants no team authority.")
                        else:
                            lines.extend(_archive_notice_lines(event))
                if len(lines) > 1:
                    self.append(session, {"role": "user", "content": "\n".join(lines)})
            summaries, chat_references = self.manager._messaging.frame_summaries(agent, include_references=True)
            if summaries:
                # Context presentation does not mark sources read. Recompute
                # from authorized values for every actual model request.
                self.append(session, {"role": "user", "content": summaries})
            record = capture(
                self.manager,
                "notification_frames",
                frame_id=session.frame_id,
                invocation_id=session.invocation_id,
                agent_id=session.agent_id,
                context_version=session.context_version,
                arrival_cutoff=max(
                    (item.values["arrival_generation"] for item in notices), default=0
                ),
                summary_references=[*references, *chat_references],
            )
            await self.checkpoint(session, extra=(record,))

    @staticmethod
    def instruction_message(instructions):
        if instructions:
            return {"role": "user", "content": "\n".join((_ADDRESSED_INFORMATION, *instructions.values()))}
        return None

    def eligible_frame_instructions(self, session, candidates=None):
        index = self.manager._records.index
        return {
            notice_id: text for notice_id, text in session.frame_instructions.items()
            if (candidates is None or notice_id in candidates)
            and self.notice_pending(index[("agent_notifications", (notice_id,))])
        }

    def presented_claim_records(self, session):
        if session.audit_profile is not None or not session.frame_notices:
            return ()
        request = self.manager._records.index[("model_requests", (session.last_request_id,))]
        return self.claim_records(session, request, "presented")

    def claim_records(self, session, request, status, *, instructions=None, instructions_only=False):
        if not session.frame_notices:
            return ()
        index = self.manager._records.index
        request_id = request.values["model_request_id"]
        claim = index.get(("model_token_claims", (session.invocation_requests.get(request_id),)))
        settled_at = claim.values["settled_at"] if claim is not None else None
        observed_at = causal_wall_time(self.clock, model_request_time(request, settled_at))
        selected = session.presenting_instructions if instructions is None else instructions
        records = []
        for row in session.frame_notices:
            notice_id = row.values["notification_id"]
            if notice_id not in selected and (instructions_only or notice_id in session.frame_instructions):
                continue
            previous = index.get(("notification_claims", (notice_id, request_id)))
            timestamp = max(observed_at, row.values["created_at"])
            if previous is not None:
                timestamp = max(timestamp, previous.values["observed_at"])
            records.append(capture(
                self.manager,
                "notification_claims",
                notification_id=notice_id,
                model_request_id=request_id,
                frame_id=session.frame_id,
                status=status,
                observed_at=timestamp,
            ))
        return tuple(records)
