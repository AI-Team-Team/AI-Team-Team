"""Receipt-bound archive finalization, without granting AI dissolution authority."""

import asyncio
import os

from ai_team_team.library_paths import file_namespace, valid_library_component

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
            with manager._topology.reserve_transition(team), manager._resources.archive_team_libraries(team_id):
                return await self._close_reserved_conversation(team)

    async def _close_reserved_conversation(self, team):
        manager = self.manager
        team_id = team.team_id
        with manager._snapshot_lock:
            libraries = tuple(library for library in manager.libraries.values() if library.owner_team_id == team_id)
            paths = {library.lib_id: (*manager._library_files[library.lib_id],
                                      *manager.library_links.get(library.lib_id, ())) for library in libraries}
        directories = await asyncio.to_thread(self._archive_directories, libraries, paths)
        stream = self.stream_for_team(team)
        event, cursor = self.event(stream, "dissolve", None)
        member_access = manager.config.expose_dissolved_team_archives_to_members
        event = capture(manager, "chat_events", **{**dict(event.values), "doclib_archive": {
            "member_access": member_access,
            "directories": directories,
        }})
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
        metadata = {library.lib_id: (library.description, False) for library in libraries}
        dirty["libraries"].update(metadata)
        dirty["permissions"].update(metadata)
        dirty["links"].update(metadata)
        permission_changes = {}
        external = {}
        with manager._snapshot_lock:
            for lib_id in metadata:
                # Include file mutations held by an open auto-save batch.
                # Archive acceptance owns those paths regardless of that observer.
                changes = {path: None for batch in manager._state._open_batches.values()
                           for path in batch["file_changes"].get(lib_id, ())}
                dirty["file_changes"][lib_id] = {**changes, **manager._library_files[lib_id]}
                permission_changes[lib_id] = {}
                for path, grants in manager.library_permissions.get(lib_id, {}).items():
                    permission_changes[lib_id][path] = {target: "READ" for target in grants}
                    for target in grants:
                        if target != team_id:
                            external.setdefault(target, set()).add(lib_id)

        from ..activity.lifecycle_notices import membership_notices
        recipients = {}
        for target, library_ids in external.items():
            recipient = manager.teams.get(target)
            if recipient is None or getattr(recipient, "_lifecycle_state", "active") != "active":
                continue
            for member in recipient.members:
                recipients.setdefault(member.agent_id, {})[target] = sorted(library_ids)
        notices, ids, events = [], [], []
        for owner in sorted(departing | set(recipients)):
            external_access = recipients.get(owner, {})
            member = owner in departing
            additions, notice_ids, event_ids = membership_notices(manager, (owner,),
                team_ids=(*external_access, *((team_id,) if member else ())),
                source_id=event.values["event_id"], reason="team_dissolved" if member else "library_archived",
                event_type="membership_changed" if member else "permission_changed",
                classification="membership" if member else "permission",
                metadata={"archived_team_id": team_id, "external_library_access": external_access,
                          "personal_archive_available": member and member_access})
            notices.extend(additions)
            ids.extend(notice_ids)
            events.extend(event_ids)
        dirty["memory_events"].update(events)
        operation = identity("DISSOLUTION")
        try:
            receipt = await manager._records.commit((*records, *notices), dirty=dirty, operation_id=operation,
                team_memberships={team_id: ()}, team_lifecycles={team_id: "dissolved"}, team_parents=parent_changes,
                library_metadata=metadata, library_lifecycles=dict.fromkeys(metadata, "archived"),
                permission_changes=permission_changes,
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

    @staticmethod
    def _archive_directories(libraries, published_paths):
        directories = {}
        for library in libraries:
            paths = []
            root = library.root_dir
            library._reject_native_link(root)
            for folder, children, _ in os.walk(root):
                real = []
                for name in children:
                    if not valid_library_component(name):
                        continue
                    try:
                        library._reject_native_link(os.path.join(folder, name))
                    except PermissionError:
                        continue
                    real.append(name)
                    paths.append(os.path.relpath(os.path.join(folder, name), root).replace(os.sep, "/"))
                children[:] = real
            file_namespace(published_paths[library.lib_id], directories=paths)
            directories[library.lib_id] = sorted(paths)
        return directories
