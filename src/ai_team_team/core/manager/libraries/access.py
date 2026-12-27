"""Library operations for LibraryAccessMixin."""

import asyncio
import posixpath
from contextlib import ExitStack, contextmanager
from typing import Optional, Tuple

from ai_team_team.doc_library import DocumentLibrary
from ai_team_team.library_paths import PathSpellingError


class LibraryAccessMixin:
    def is_publicly_discoverable(self, library: DocumentLibrary) -> bool:
        if library.library_kind != "team" or not library.is_public_visible:
            return False
        owner = self.manager.teams.get(library.owner_team_id)
        return (owner is not None and owner.team_kind == "ordinary"
                and getattr(owner, "_lifecycle_state", "active") == "active" and library.lifecycle_state == "active"
                and not getattr(owner, "_publication_pending", False))

    def public_libraries(self) -> tuple[DocumentLibrary, ...]:
        """Read the same published directory for display and captured provenance."""
        with self.manager._snapshot_lock:
            return tuple(library for library in self.manager.libraries.values() if self.is_publicly_discoverable(library))

    def check_library_access(
        self, team_id: str, lib_id: str, path: str, required_permission: str
    ) -> bool:
        """
        Checks if a team has the required permission ('READ' or 'WRITE') for a path in a DocLib.
        Owner of the library always has 'WRITE' (which includes 'READ') for all paths.
        """
        lib = self.manager.libraries.get(lib_id)
        team = self.manager.teams.get(team_id)
        if (lib is None or lib.library_kind != "team" or team is None
                or getattr(team, "_lifecycle_state", "active") != "active"
                or getattr(team, "_publication_pending", False)
                or required_permission not in {"READ", "WRITE"}):
            return False
        try:
            clean_path = self.manager.normalize_library_path(path)
        except PermissionError:
            return False
        if required_permission == "WRITE" and (lib.lifecycle_state == "archived"
                or lib.owner_team_id in self.manager._resources.archiving_teams):
            return False
        if lib.owner_team_id == team_id:
            return True

        permissions = self.manager.library_permissions.get(lib_id, {})
        while True:
            grant = permissions.get(clean_path, {}).get(team_id)
            if grant == "WRITE" or grant == required_permission:
                return True
            if clean_path == "/":
                return False
            clean_path = posixpath.dirname(clean_path)

    def _require_library_permission(self, team_id: str, lib_id: str, path: str, permission: str) -> DocumentLibrary:
        actor = self.manager._active_tool_agent.get()
        if actor is not None:
            team = self.manager.teams.get(team_id)
            if team is None or self.manager._active_team.get() is not team or actor not in team.members:
                raise PermissionError("Library operations require the captured current AgentTeam membership.")
        library = self.manager.libraries.get(lib_id)
        if library is None:
            raise FileNotFoundError(f"Document library '{lib_id}' not found.")
        if not self.check_library_access(team_id, lib_id, path, permission):
            raise PermissionError(f"Permission denied for {permission} on '{lib_id}:{path}'.")
        return library

    @staticmethod
    def normalize_library_path(path: str) -> str:
        """Returns one canonical virtual ACL path or raises on traversal."""
        if not isinstance(path, str) or not path.strip():
            raise PermissionError("Access denied: Empty library paths are not allowed.")
        normalized = DocumentLibrary._normalize_path(path, allow_root=True)
        return "/" if not normalized else f"/{normalized}"

    @staticmethod
    def _normalize_library_file_path(path: str) -> str:
        return DocumentLibrary._normalize_path(path, allow_root=False)

    @staticmethod
    @contextmanager
    def _lock_file_paths(*locations):
        paths_by_library = {}
        for library, path in locations:
            paths_by_library.setdefault(library, []).append((path, False))
        with ExitStack() as locks:
            for library in sorted(paths_by_library, key=lambda item: item.lib_id):
                locks.enter_context(library._hold_paths(paths_by_library[library]))
            yield

    @staticmethod
    def _link_target_available(library: DocumentLibrary, path: str) -> bool:
        try:
            return library.is_file(path)
        except (FileNotFoundError, NotADirectoryError, PathSpellingError):
            return False

    def _resolve_library_chain(
        self,
        team_id: str,
        lib_id: str,
        path: str,
        required_permission: str,
        *,
        initial_visited: Optional[set[Tuple[str, str]]] = None,
    ) -> tuple[tuple[DocumentLibrary, str], ...]:
        """Capture and authorize each hop against the same link and ACL view."""
        return self._follow_library_chain(
            lib_id, path, lambda identity, clean: self._require_library_permission(
                team_id, identity, clean, required_permission), initial_visited=initial_visited,
        )

    def _follow_library_chain(self, lib_id, path, require_access, *, initial_visited=None):
        current_lib_id = lib_id
        current_path = self.manager._normalize_library_file_path(path)
        visited = set(initial_visited or set())
        chain = []
        with self.manager._resources._lock:
            while True:
                node = (current_lib_id, current_path)
                if node in visited:
                    raise ValueError("Managed DocLib link cycle detected.")
                visited.add(node)
                library = require_access(current_lib_id, current_path)
                chain.append((library, current_path))
                target = self.manager.library_links.get(current_lib_id, {}).get(current_path)
                if target is None:
                    return tuple(chain)
                current_lib_id = target["target_lib_id"]
                current_path = self.manager._normalize_library_file_path(target["target_path"])

    async def create_library_link(
        self,
        team_id: str,
        source_lib_id: str,
        source_path: str,
        target_lib_id: str,
        target_path: str,
    ) -> None:
        """Creates one ACL-aware cross-library file link."""
        if source_lib_id == target_lib_id:
            raise ValueError("Managed links must target another DocLib.")
        source_path = self.manager._normalize_library_file_path(source_path)
        target_path = self.manager._normalize_library_file_path(target_path)
        for lib_id in (source_lib_id, target_lib_id):
            library = self.manager.libraries.get(lib_id)
            if library is not None and library.library_kind != "team":
                raise PermissionError("Private DocLibs cannot participate in links.")
        source_library = self._require_library_permission(team_id, source_lib_id, source_path, "WRITE")
        new_link = {(source_lib_id, source_path)}
        chain = self._resolve_library_chain(team_id, target_lib_id, target_path, "READ", initial_visited=new_link)
        target_library, resolved_target = chain[-1]

        def publish_link():
            with self._lock_file_paths((source_library, source_path), (target_library, resolved_target)):
                with self.manager._resources.mutation(), self.manager._resources.operation(source_library):
                    self.manager._resources.authorize(source_library, "write_file", (source_path,))
                    self._require_library_permission(team_id, source_lib_id, source_path, "WRITE")
                    if self._resolve_library_chain(
                        team_id, target_lib_id, target_path, "READ", initial_visited=new_link
                    ) != chain:
                        raise ValueError("The managed-link target changed before publication.")
                    if source_library.path_exists(source_path):
                        raise FileExistsError("The link path became occupied before publication.")
                    if not self._link_target_available(target_library, resolved_target):
                        raise FileNotFoundError("Managed links may target existing ordinary files only.")
                    self.record_library_changes(source_lib_id, {}, {
                        source_path: {"target_lib_id": target_lib_id, "target_path": target_path},
                    })

        await asyncio.to_thread(publish_link)
