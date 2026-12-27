"""Cross-owner executor exclusion uses canonical resources, not alias spellings."""

import asyncio
from contextlib import asynccontextmanager

from ai_team_team.core.exceptions import ToolBusinessError, ToolPermissionError
from ai_team_team.core.execution import ResourceClaim
from ai_team_team.library_paths import collision_key, normalize_path


def conflict(left, right):
    if left.namespace == "global" or right.namespace == "global":
        return left.access != "read" or right.access != "read"
    if (left.namespace, left.resource_id) != (right.namespace, right.resource_id):
        return False
    if left.access == right.access == "read":
        return False
    left_path, right_path = left.path, right.path
    if left.namespace == "library":
        left_path, right_path = collision_key(left_path), collision_key(right_path)
    return (left_path == right_path
            or left.subtree and (not left_path or right_path.startswith(left_path + "/"))
            or right.subtree and (not right_path or left_path.startswith(right_path + "/")))


class ResourceCoordinator:
    def __init__(self):
        self.active = {}
        self.waiting = {}
        self.changed = asyncio.Event()

    def try_claim(self, execution_id, claims):
        if execution_id in self.active:
            if self.active[execution_id] != claims:
                raise ValueError("An accepted resource reservation cannot change its claims.")
            return True
        if any(conflict(left, right) for left in claims for key, held in self.active.items()
               if key != execution_id for right in held):
            return False
        for key, pending in self.waiting.items():
            if key == execution_id:
                break
            if any(conflict(left, right) for left in claims for right in pending):
                return False
        self.active[execution_id] = claims
        return True

    def release(self, execution_id):
        self.active.pop(execution_id, None)
        self.changed.set()

    @asynccontextmanager
    async def hold(self, execution_id, claims):
        self.waiting[execution_id] = claims
        try:
            while True:
                self.changed.clear()
                if self.try_claim(execution_id, claims):
                    break
                await self.changed.wait()
            self.waiting.pop(execution_id, None)
            yield
        finally:
            # The service retains a reservation while a real synchronous
            # callable is still running after its coroutine was cancelled.
            self.waiting.pop(execution_id, None)
            self.changed.set()


def builtin_resources(manager, owner, scope, name, arguments):
    """Resolve both link authority and physical targets before dispatch."""
    claims, sources = [], []
    team_id = getattr(scope, "team_id", None)

    def add(library, path, access, subtree=False, *, archive=False):
        path = normalize_path(path, allow_root=True)
        claims.append(ResourceClaim(namespace="library", resource_id=library.lib_id,
                                    path=path, access=access, subtree=subtree))
        if access == "read":
            sources.append({"kind": "archive_library" if archive else "library", "lib_id": library.lib_id,
                            "path": path, "scope_team_id": team_id})

    def add_chain(lib_id, path, access):
        try:
            chain = manager._library_service._resolve_library_chain(team_id, lib_id, path, access)
        except (FileNotFoundError, ValueError) as exc:
            raise ToolBusinessError(str(exc)) from exc
        for library, resolved in chain:
            add(library, resolved, access.lower())

    def registered_library(lib_id):
        library = manager.libraries.get(lib_id)
        if library is None:
            raise ToolBusinessError(f"Document library '{lib_id}' not found.")
        return library

    if name in {"read_private_file", "write_private_file", "delete_private_file", "move_private_file", "list_private_files"}:
        library = manager.libraries[owner.private_doc_library_id]
        if name == "move_private_file":
            add(library, arguments["source_path"], "write")
            add(library, arguments["target_path"], "write")
        else:
            add(library, arguments.get("path", "/"),
                "read" if name in {"read_private_file", "list_private_files"} else "write",
                name in {"delete_private_file", "list_private_files"})
    elif name == "publish_private_file":
        library = manager.libraries[owner.private_doc_library_id]
        team = manager.teams.get(team_id)
        if team is None or owner not in team.members:
            raise PermissionError("Publication requires the captured current membership.")
        add(library, arguments["source_path"], "read")
        add(team.doc_library, arguments["target_path"], "write")
    elif name in {"read_library_file", "write_library_file"}:
        access = "READ" if name == "read_library_file" else "WRITE"
        add_chain(arguments["lib_id"], arguments["path"], access)
    elif name == "create_library_link":
        add(registered_library(arguments["source_lib_id"]), arguments["source_path"], "write")
        add_chain(arguments["target_lib_id"], arguments["target_path"], "READ")
    elif name in {"move_library_file", "delete_library_file", "list_library_files"}:
        library = registered_library(arguments["lib_id"])
        if name == "move_library_file":
            add(library, arguments["source_path"], "write")
            add(library, arguments["target_path"], "write")
        else:
            add(library, arguments.get("path", "/"), "read" if name.startswith("list") else "write", True)
            if name == "list_library_files":
                directory = normalize_path(arguments.get("path", "/"), allow_root=True)
                for source_path in manager._library_service.link_paths_under(library.lib_id, directory):
                    try:
                        add_chain(library.lib_id, source_path, "READ")
                    except (PermissionError, ToolBusinessError):
                        continue
    elif name == "list_personal_file_archives":
        for library in manager._library_service.archived_libraries(owner):
            add(library, "/", "read", archive=True)
    elif name in {"list_archived_library_files", "read_archived_library_file"}:
        library = manager._library_service._require_archive_grant(owner, arguments["lib_id"])
        path = arguments.get("path", "/")
        if name == "read_archived_library_file":
            for target, resolved in manager._library_service.archive_chain(owner, library.lib_id, path):
                add(target, resolved, "read", archive=True)
        else:
            add(library, path, "read", True, archive=True)
            directory = normalize_path(path, allow_root=True)
            for source in manager._library_service.link_paths_under(library.lib_id, directory):
                try:
                    chain = manager._library_service.archive_chain(owner, library.lib_id, source)
                except (PermissionError, FileNotFoundError, ValueError):
                    continue
                for target, resolved in chain:
                    add(target, resolved, "read", archive=True)
    elif name == "list_public_libraries":
        sources.extend({"kind": "public_library", "lib_id": library.lib_id}
            for library in manager._library_service.public_libraries())
    elif name == "read_background_task_result":
        execution_id = arguments["execution_id"]
        manager._executions.owned(execution_id, owner)
        sources.append({"kind": "execution_result", "execution_id": execution_id})
    elif name in {"list_health_incidents", "inspect_health_incident"}:
        team = manager.teams.get(team_id)
        if name == "inspect_health_incident":
            row = manager._records.index.get(("health_incidents", (arguments["incident_id"],)))
            if row is None or not manager.supervisor.incident_access_allowed(row, owner, team, observe=True):
                raise ToolPermissionError("The incident is outside this execution's authorized scope.")
            rows = (row,)
        else:
            rows = manager.supervisor.observable_incidents(owner, team, pending_only=arguments["pending_only"])
        sources.extend({"kind": "health_incident", "incident_id": row.values["incident_id"]} for row in rows)
    return tuple(claims), tuple(sources)
