"""Relationship boundaries freeze references without rewriting a person's state."""

from contextlib import AsyncExitStack, asynccontextmanager

from ai_team_team.database.persistence.records import DomainRecord, thaw
from ..activity.values import capture
from .membership_staging import MembershipChange


class MembershipMixin:
    @asynccontextmanager
    async def membership_transaction(self, team, *, actor=None, authority_check=None):
        """Adapt existing consent/administration workflows to receipt publication."""
        from .base import identity
        actor = actor or self.manager._active_tool_agent.get() or self.manager.root_ai
        async with team.state_lock:
            if authority_check is not None:
                authority_check()
            operation_id = identity("MEMBERSHIP")
            change = MembershipChange(self.manager, team)
            try:
                yield change
                if change.members == team.members and team.proposals == change.proposals and not change.mail_specs:
                    return
                dirty = self.manager._new_dirty_state()
                dirty["proposals"].add(team.team_id)
                dirty["agents"].update(change.registrations)
                dirty["libraries"].update(item.library_id for item in change.registrations.values())
                await change.prepare()
                await self.replace_members(team, change.members, actor=actor, locked=True,
                    dirty=dirty, operation_id=operation_id, registrations=change.registrations,
                    proposals=change.proposals, mail_specs=change.mail_specs, authority_check=authority_check)
            finally:
                await change.release()

    def freeze_departures(self, captured, retained):
        events = {row.values["event_id"]: row for row in (*retained.values(), *captured) if row.table_name == "chat_events"}
        closed = {row.values["interval_id"]: events[row.values["leave_event_id"]].values["sequence"]
                  for row in captured if row.table_name == "membership_intervals" and row.values["leave_event_id"] is not None}
        frozen = []
        for view in retained.values():
            if view.table_name == "chat_personal_views" and view.values["view_kind"] == "live" and view.values["interval_id"] in closed:
                frozen.append(capture(self.manager, "chat_personal_views", view_id=view.values["view_id"],
                    view_kind="frozen", departure_cutoff=closed[view.values["interval_id"]]))
        return frozen

    async def replace_members(self, team, members, *, actor=None, locked=False, dirty=None, operation_id=None,
                              mail_specs=(), registrations=None, proposals=None, authority_check=None):
        """Internal accepted-consent adapter; callers retain their domain authority checks."""
        if locked:
            return await self._replace_members_locked(team, members, actor=actor, dirty=dirty, operation_id=operation_id, mail_specs=mail_specs,
                registrations=registrations, proposals=proposals, authority_check=authority_check)
        async with team.state_lock:
            return await self._replace_members_locked(team, members, actor=actor, dirty=dirty, operation_id=operation_id, mail_specs=mail_specs,
                registrations=registrations, proposals=proposals, authority_check=authority_check)

    async def _replace_members_locked(self, team, members, *, actor=None, dirty=None, operation_id=None,
                                      mail_specs=(), registrations=None, proposals=None, authority_check=None):
        manager = self.manager
        registrations = registrations or {}
        staged_agents = {owner: item.agent for owner, item in registrations.items()}
        agents = {**manager._agents_by_id, **staged_agents}
        actor = self.actor(actor)
        if (manager.teams.get(team.team_id) is not team or team.team_kind != "ordinary"
                or getattr(team, "_lifecycle_state", "active") != "active" or getattr(team, "_publication_pending", False)):
            raise PermissionError("Membership changes require a live ordinary AgentTeam.")
        identifiers = tuple(member.agent_id for member in members)
        desired_members = set(identifiers)
        if not set(registrations).issubset(desired_members):
            raise ValueError("A staged Agent registration must be part of the accepted membership.")
        if len(identifiers) != len(desired_members):
            raise ValueError("Duplicate membership identities are not allowed.")
        for member in members:
            if agents.get(member.agent_id) is not member or member.lifecycle_state != "active":
                raise PermissionError("Membership requires this manager's registered person.")
        current_members = {member.agent_id for member in team.members}
        joining = desired_members - current_members
        departing = current_members - desired_members
        async with AsyncExitStack() as gates:
            for identifier in sorted(joining):
                await gates.enter_async_context(agents[identifier].lifecycle_lock)
            if departing:
                await gates.enter_async_context(manager.supervisor.incident_lock)
            await gates.enter_async_context(manager._activity.lock)
            manager._activity.check_open()
            actor = self.actor(actor)
            if authority_check is not None:
                authority_check()
            for identifier in identifiers:
                if identifier not in registrations:
                    manager._activity.require_agent(identifier)
            stream = self.stream_for_team(team)
            cursor = thaw(stream.values)
            opened = {row.values["agent_id"]: row for row in self.rows("membership_intervals")
                      if row.values["team_id"] == team.team_id and row.values["leave_event_id"] is None}
            records = manager.supervisor.claim_release_records(departing, handler_team_id=team.team_id) if departing else []
            changed_members = set(opened) ^ desired_members
            for owner in sorted(changed_members):
                from .base import identity
                is_join = owner in desired_members
                event = capture(manager, "chat_events", event_id=identity("CE"), stream_id=cursor["stream_id"],
                    sequence=cursor["next_position"], event_kind="join" if is_join else "leave", actor_agent_id=owner,
                    created_at=self.clock.wall_time())
                records.append(event)
                cursor["next_position"] += 1
                if is_join:
                    records.append(capture(manager, "membership_intervals", interval_id=identity("MI"), team_id=team.team_id,
                        agent_id=owner, stream_id=cursor["stream_id"], join_event_id=event.values["event_id"]))
                else:
                    records.append(capture(manager, "membership_intervals", interval_id=opened[owner].values["interval_id"],
                        leave_event_id=event.values["event_id"]))
            if cursor["next_position"] != stream.values["next_position"]:
                cursor["state_version"] = stream.version + 1
                records.append(DomainRecord.capture("chat_streams", cursor))
            records.extend(self.freeze_departures(records, manager._records.index))
            dirty = dirty or manager._new_dirty_state()
            dirty["teams"].add(team.team_id)
            dirty["_relationships_supplied"] = True
            from .base import identity
            operation_id = operation_id or identity("MEMBERSHIP")
            from ..activity.lifecycle_notices import membership_notices
            protected, protected_ids, event_ids = membership_notices(manager, changed_members,
                team_ids=(team.team_id,), source_id=operation_id, reason="membership_changed")
            dirty["memory_events"].update(event_ids)
            mail_ids, notice_ids = [], ()
            try:
                joining_mail = manager._membership.vote_mail_specs(
                    team.team_id, team.proposals if proposals is None else proposals,
                    (agents[owner] for owner in sorted(joining)),
                ) if joining else ()
                for owner, kind, payload in (*mail_specs, *joining_mail):
                    registration = registrations.get(owner)
                    recipient = registration.agent if registration else manager._agents_by_id[owner]
                    mail_id = manager._inbox.notify(owner, kind, payload, staged=True, registration=registration)
                    mail_ids.append((recipient, mail_id))
                    dirty["agent_inboxes"].add(owner)
                arrivals, notice_ids = manager._activity.mail_records(
                    dirty["agent_inboxes"], staged_agents=staged_agents, initial_records=protected,
                )
                notice_ids = (*protected_ids, *notice_ids)
                return await manager._records.commit((*records, *arrivals), dirty=dirty, notifications=notice_ids,
                    operation_id=operation_id, team_memberships={team.team_id: identifiers},
                    agent_registrations=registrations, team_proposals={team.team_id: proposals} if proposals is not None else None,
                    authority_check=authority_check)
            finally:
                if operation_id not in manager._records.receipts:
                    for event_id in event_ids:
                        manager._memory.discard_unpersisted_event(event_id)
                    for agent, mail_id in mail_ids:
                        with agent.inbox_lock:
                            agent.agent_inbox[:] = [mail for mail in agent.agent_inbox if mail["message_id"] != mail_id]
                manager._inbox.finish_staged(mail_id for _, mail_id in mail_ids)
                for notice_id in notice_ids:
                    if ("agent_notifications", (notice_id,)) in manager._records.index:
                        manager._activity.schedule_notice(notice_id)
