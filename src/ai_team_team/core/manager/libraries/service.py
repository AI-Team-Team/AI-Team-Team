"""Composed manager-owned DocLib service."""

from typing import TYPE_CHECKING

from ...exceptions import ResourceNotFoundError, RuntimeAdmissionClosedError, ToolPermissionError
from .access import LibraryAccessMixin
from .archives import ArchivedFileMixin
from .factory import LibraryFactoryMixin
from .model_reads import ModelReadMixin
from .private_files import PrivateFileMixin
from .team_files import TeamFileMixin
from .permissions import LibraryPermissionMixin

if TYPE_CHECKING:
    from ..facade import ATTManager


class LibraryService(
    LibraryPermissionMixin,
    ArchivedFileMixin,
    LibraryAccessMixin,
    ModelReadMixin,
    TeamFileMixin,
    PrivateFileMixin,
    LibraryFactoryMixin,
):
    """Owns ACL-aware team and private DocLib runtime operations."""

    def __init__(self, manager: "ATTManager") -> None:
        import asyncio
        self.manager = manager
        self.permission_lock = asyncio.Lock()

    async def update_metadata(self, owner_team, lib_id, *, description=None, is_public=None):
        """Publish the owning team's metadata only after its exact commit settles."""
        manager = self.manager
        manager._activity.check_open()
        generation = manager._resources.generation
        actor = manager._active_tool_agent.get()

        async with manager._activity.lock:
            manager._activity.check_open()
            if generation != manager._resources.generation:
                raise RuntimeAdmissionClosedError("The metadata change belongs to a replaced runtime generation.")
            library = manager.libraries.get(lib_id)
            if library is None:
                raise ResourceNotFoundError(lib_id)

            def authorize():
                manager._topology.require_available(owner_team)
                if (manager.libraries.get(lib_id) is not library or library.library_kind != "team"
                        or library.owner_team_id != owner_team.team_id or library.lifecycle_state != "active"):
                    raise ToolPermissionError("Permission denied: only the live owning AgentTeam may change this library's metadata.")
                if actor is None:
                    manager._resources.require_host()
                elif (manager._active_team.get() is not owner_team or actor not in owner_team.members
                        or manager._activity.require_agent(actor.agent_id) is not actor):
                    raise ToolPermissionError("The metadata actor lost its current owning-team authority.")

            authorize()
            metadata = (
                library.description if description is None else description,
                library.is_public_visible if is_public is None else is_public,
            )
            if metadata == (library.description, library.is_public_visible):
                return
            dirty = manager._new_dirty_state()
            dirty["libraries"].add(lib_id)
            await manager._records.commit((), dirty=dirty, library_metadata={lib_id: metadata}, authority_check=authorize)
