"""Receipt-bound archive finalization, without granting AI dissolution authority."""

from ..activity.values import capture
from .base import identity


class ArchiveMixin:
    async def close_team_conversation(self, team_id):
        """Host dissolves one AT while preserving children as independent organizations."""
        manager = self.manager
        if manager._active_tool_agent.get() is not None or manager._activity.current.get() is not None:
            raise PermissionError("Only the Host may finalize a dissolved conversation.")
        team = manager.teams.get(team_id)
        if team is None or team.team_kind != "ordinary":
            raise ValueError("An ordinary AgentTeam is required.")
        async with (
            team.state_lock,
            manager._topology.transition_lock,
            manager.supervisor.incident_lock,
            manager._activity.lock,
        ):
            manager._activity.check_open()
            if manager.teams.get(team_id) is not team:
                raise ValueError("The AgentTeam changed while archive finalization was waiting.")
            if getattr(team, "_lifecycle_state", "active") == "dissolved":
                return None
            with manager._topology.reserve_transition(team):
                return await self._close_reserved_conversation(team)

    async def _close_reserved_conversation(self, team):
        manager = self.manager
        team_id = team.team_id
        stream = self.stream_for_team(team)
        event, cursor = self.event(stream, "dissolve", None)
        records = [event, cursor]
        parent_loss, parent_changes = manager._topology.parent_loss_records(team, event.values["event_id"])
        records.extend(parent_loss)
        departing = {member.agent_id for member in team.members}
        records.extend(manager.supervisor.claim_release_records(departing, handler_team_id=team_id))
        records.extend(capture(manager, "membership_intervals", interval_id=row.values["interval_id"],
                               leave_event_id=event.values["event_id"])
                       for row in self.rows("membership_intervals") if row.values["team_id"] == team_id
                       and row.values["leave_event_id"] is None)
        records.extend(self.freeze_departures(records, manager._records.index))
        dirty = manager._new_dirty_state()
        dirty["teams"].add(team_id)
        dirty["teams"].update(parent_changes)
        dirty["_relationships_supplied"] = True
        from ..activity.lifecycle_notices import membership_notices
        notices, ids, events = membership_notices(manager, departing,
            team_ids=(team_id,), source_id=event.values["event_id"], reason="team_dissolved")
        dirty["memory_events"].update(events)
        operation = identity("DISSOLUTION")
        try:
            receipt = await manager._records.commit((*records, *notices), dirty=dirty, operation_id=operation,
                team_memberships={team_id: ()}, team_lifecycles={team_id: "dissolved"}, team_parents=parent_changes,
                notifications=ids)
        finally:
            if operation in manager._records.receipts:
                for notice in ids:
                    manager._activity.schedule_notice(notice)
            else:
                for event_id in events:
                    manager._memory.discard_unpersisted_event(event_id)
        manager._emit_callback("on_system_event", "team_conversation_closed", {"team_id": team_id})
        return receipt
