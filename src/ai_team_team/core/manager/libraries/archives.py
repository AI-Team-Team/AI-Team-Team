"""Personal views of frozen team documents, backed by accepted membership facts."""

import asyncio


class ArchivedFileMixin:
    def _archive_actor(self, actor):
        manager = self.manager
        explicit = manager._active_tool_agent.get()
        if explicit is not None:
            if actor is not None and actor is not explicit:
                raise PermissionError("The invocation cannot select another archive reader.")
            actor = explicit
        else:
            manager._resources.require_host()
        if actor is None or manager._activity.require_agent(actor.agent_id) is not actor:
            raise PermissionError("Archive access requires an active registered Agent.")
        return actor

    def archived_libraries(self, actor):
        manager = self.manager
        with manager._snapshot_lock:
            events = tuple(row.values["leave_event_id"] for row in manager._records.snapshot()
                           if row.table_name == "membership_intervals" and row.values["agent_id"] == actor.agent_id
                           and row.values["leave_event_id"] is not None)
            available = {}
            for event_id in events:
                event = manager._records.index[("chat_events", (event_id,))]
                archive = event.values["doclib_archive"]
                if archive is not None and archive["member_access"]:
                    for lib_id in archive["directories"]:
                        library = manager.libraries.get(lib_id)
                        if library is not None and library.lifecycle_state == "archived":
                            available[lib_id] = library
            return tuple(available[key] for key in sorted(available))

    def has_archive_access(self, actor, lib_id):
        return any(library.lib_id == lib_id for library in self.archived_libraries(actor))

    def require_archive_library(self, actor, lib_id):
        self._archive_actor(actor)
        return self._require_archive_grant(actor, lib_id)

    def _require_archive_grant(self, actor, lib_id):
        for library in self.archived_libraries(actor):
            if library.lib_id == lib_id:
                return library
        raise PermissionError("No personal archive grant permits this DocLib.")

    def archive_chain(self, actor, lib_id, path):
        return self._follow_library_chain(lib_id, path, lambda identity, _path: self._require_archive_grant(actor, identity))

    def list_personal_file_archives(self, *, actor=None):
        actor = self._archive_actor(actor)
        with self.manager._resources.mutation():
            return [{"team_id": library.owner_team_id, "lib_id": library.lib_id, "name": library.name}
                    for library in self.archived_libraries(actor)]

    async def list_archived_library_files(self, lib_id, path="/", *, actor=None):
        actor = self._archive_actor(actor)
        with self.manager._resources.archive_reader(actor):
            return await asyncio.to_thread(self._list_visible_paths, lib_id, path,
                lambda identity, _path: self.require_archive_library(actor, identity),
                listing_tool="list_archived_library_files")

    async def read_archived_library_file(self, lib_id, path, start_line=1, end_line=None, start_character=1,
                                         character_count=None, expected_file_version=None, *, actor=None):
        actor = self._archive_actor(actor)

        def resolve():
            self._archive_actor(actor)
            return self.archive_chain(actor, lib_id, path)

        with self.manager._resources.archive_reader(actor):
            return await self._read_resolved_file(actor, resolve, start_line, end_line, start_character,
                                                  character_count, expected_file_version)
