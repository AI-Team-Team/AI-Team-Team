"""Generation leases for managed resources; never held over external awaits."""

import threading
import contextvars
from dataclasses import dataclass
from typing import Any
from pathlib import Path
from contextlib import contextmanager

from ..exceptions import RuntimeAdmissionClosedError, StateRestoreError, ToolPermissionError


WRITE_METHODS = {"write_file", "write_file_atomic", "delete_file", "move_file", "replace_all_files"}


@dataclass
class ExecutionAuthority:
    """A revocable local capability, shared by inherited executor contexts."""

    generation: int
    parent: "ExecutionAuthority | None" = None
    active: bool = True


@dataclass
class AcceptedResourceOperation:
    library: Any
    active: bool = True


class ResourceGate:
    """Reject stale objects and refuse publication while managed IO is active."""

    def __init__(self, manager):
        self.manager = manager
        self.generation = 1
        self._lock = threading.RLock()
        self._active = 0
        self._blocked = False
        self._closed = False
        self._authority = contextvars.ContextVar(f"att_execution_authority_{id(self)}", default=None)
        self._operations = contextvars.ContextVar(f"att_resource_operations_{id(self)}", default=())
        self.archiving_teams = set()
        self._archive_reader = contextvars.ContextVar(f"att_archive_reader_{id(self)}", default=None)

    @contextmanager
    def archive_team_libraries(self, team_id):
        with self._lock:
            self._check_mutation()
            self.archiving_teams.add(team_id)
        try:
            yield
        finally:
            with self._lock:
                self.archiving_teams.remove(team_id)

    @contextmanager
    def archive_reader(self, actor):
        token = self._archive_reader.set(actor)
        try:
            yield
        finally:
            self._archive_reader.reset(token)

    def check_authority(self):
        """Reject newly initiated operations from an ended or cancelled executor."""
        with self._lock:
            authority = self._authority.get()
            while authority is not None:
                if not authority.active or authority.generation != self.generation:
                    raise PermissionError("The captured tool execution authority is no longer active.")
                authority = authority.parent

    def require_host(self) -> None:
        """Require a Host call outside Agent activity and executor authority."""
        self.check_authority()
        manager = self.manager
        if (manager._active_tool_agent.get() is not None or manager._activity.current.get() is not None
                or manager._executions.current.get() is not None or self._authority.get() is not None):
            raise ToolPermissionError("This operation requires Host authority.")

    @contextmanager
    def execution(self):
        with self._lock:
            self.check_authority()
            authority = ExecutionAuthority(self.generation, self._authority.get())
        token = self._authority.set(authority)
        try:
            yield authority
        finally:
            self.revoke(authority)
            self._authority.reset(token)

    def revoke(self, authority):
        with self._lock:
            authority.active = False

    @contextmanager
    def settlement(self):
        """Trusted runtime evidence may settle work that was already accepted."""
        token = self._authority.set(None)
        try:
            yield
        finally:
            self._authority.reset(token)

    def bind(self, library):
        library._resource_gate = self
        library._resource_generation = self.generation

    def library_link_paths(self, lib_id):
        with self._lock:
            return tuple(self.manager.library_links.get(lib_id, ()))

    def library_file_paths(self, lib_id):
        with self.manager._snapshot_lock:
            return tuple(self.manager._library_files.get(lib_id, ()))

    def record_library_changes(self, lib_id, changes, link_changes):
        self.manager._library_service.record_library_changes(lib_id, changes, link_changes)

    def _validate(self, library, *, accepted=False):
        if not accepted:
            self.check_authority()
        if self._closed or self._blocked or self.manager._restore_in_progress:
            raise RuntimeError("Managed resources are closed or being published.")
        if library._resource_generation != self.generation:
            raise RuntimeError("The managed resource belongs to an obsolete runtime generation.")
        if self.manager.libraries.get(library.lib_id) is not library:
            raise RuntimeError("The document library is no longer registered.")
        registry = self.manager._agent_registry
        deletion = registry.deletion
        if library.library_kind == "agent_private" and registry.is_deleting(library.owner_agent_id):
            raise RuntimeAdmissionClosedError("The private library has an active deletion.")
        root = Path(library.root_dir).parent
        owns_deletion = deletion is not None and deletion.journal is not None and (
            deletion.journal.owns_intent and deletion.journal.root == root
        )
        if not owns_deletion and (root / ".att-publication.json").exists():
            journal = getattr(self.manager, "_publication_journal", None)
            decision = self.manager._records.index.get(("publication_manifests", (journal.publication_id,))) if journal else None
            if decision is None or decision.values["status"] != "published" or decision.values["target_generation"] != self.generation:
                raise RuntimeError("An unresolved publication must be recovered before managed resource access.")
        actor = self.manager._active_tool_agent.get()
        if actor is not None and not accepted and registry.lifecycle_in_progress(actor.agent_id):
            raise PermissionError("New resource operations are fenced during this owner's lifecycle transition.")
        if actor is not None and (self.manager._agents_by_id.get(actor.agent_id) is not actor or actor.lifecycle_state != "active"):
            raise PermissionError("The captured resource owner is no longer active.")

    def authorize(self, library, method, paths, *, physical=False):
        with self._lock:
            service = getattr(self.manager, "_executions", None)
            job = service.resource_job.get() if service is not None else None
            if job is not None:
                service.validate_bindings(job, library=library if physical else None, method=method, paths=paths)
            self._authorize(library, method, paths)

    def _authorize(self, library, method, paths):
        write = method in WRITE_METHODS
        if write and (library.lifecycle_state == "archived" or library.owner_team_id in self.archiving_teams):
            raise PermissionError("The DocLib is archived or is being archived.")
        actor = self.manager._active_tool_agent.get()
        if actor is None:
            return  # The host process remains the trusted administrator.
        if not write and self._archive_reader.get() is actor:
            self.manager._library_service.require_archive_library(actor, library.lib_id)
            return
        if library.library_kind == "agent_private":
            if library.owner_agent_id != actor.agent_id:
                raise PermissionError("A private library requires its live owner.")
            return
        team = self.manager._active_team.get()
        if team is None or self.manager.teams.get(team.team_id) is not team or actor not in team.members:
            raise PermissionError("Managed team resources require the captured current membership.")
        permission = "WRITE" if write else "READ"
        for path in paths:
            if not self.manager.check_library_access(team.team_id, library.lib_id, path, permission):
                raise PermissionError("The current document-library ACL no longer permits this operation.")

    @contextmanager
    def operation(self, library):
        with self._lock:
            self._validate(library)
            self._active += 1
        # Only this already-entered physical operation may finish after a local
        # executor cancellation; inherited contexts cannot start another one.
        accepted = AcceptedResourceOperation(library)
        token = self._operations.set((*self._operations.get(), accepted))
        try:
            yield
        finally:
            with self._lock:
                accepted.active = False
                self._active -= 1
            self._operations.reset(token)

    @contextmanager
    def mutation(self):
        """Order short permission/membership changes with final file commits."""
        with self._lock:
            self._check_mutation()
            yield

    def _check_mutation(self):
        self.check_authority()
        if self._closed or self._blocked or self.manager._restore_in_progress:
            raise RuntimeError("Managed resources are closed or being published.")

    @contextmanager
    def topology_mutation(self):
        """Authorize publication with resource-before-topology lock ordering.

        A contended topology lock must not retain the resource lock: executor
        cancellation and shutdown need that lock to revoke waiting writers.
        Retry the pair after waiting without authority, then validate again.
        Internal callers holding topology must already own the resource lock.
        """
        topology = self.manager._topology_lock
        while True:
            self._lock.acquire()
            try:
                self._check_mutation()
                acquired = topology.acquire(blocking=False)
            except BaseException:
                self._lock.release()
                raise
            if acquired:
                break
            self._lock.release()
            # The timeout also lets revoked synchronous executors leave without
            # waiting indefinitely for an unrelated topology reader.
            if topology.acquire(timeout=0.05):
                topology.release()
        try:
            yield
        finally:
            topology.release()
            self._lock.release()

    @contextmanager
    def commit(self, library, method, paths):
        """Validate again at the short destructive filesystem boundary."""
        with self._lock:
            accepted = any(item.library is library and item.active for item in self._operations.get())
            self._validate(library, accepted=accepted)
            self.authorize(library, method, paths, physical=True)
            yield

    def begin_publication(self):
        with self._lock:
            if self._closed or self._blocked or self._active:
                raise StateRestoreError("Cannot publish state while managed resource operations are active.")
            self._blocked = True

    def install_generation(self, generation):
        with self._lock:
            self.generation = generation
            for library in self.manager.libraries.values():
                self.bind(library)

    def finish_publication(self):
        with self._lock:
            self._blocked = False

    def fence(self):
        with self._lock:
            self._closed = True
            self.generation += 1

    @property
    def blocked(self):
        return self._blocked
