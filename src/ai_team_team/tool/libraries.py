"""Team and private DocLib tools."""

from typing import Annotated, Any, Dict, Optional

from pydantic import Field

from ..gated_reader import FileReadResult

from ..core.exceptions import (
    AgentTeamUnavailableError,
    LibraryIdentityConflictError,
    ResourceNotFoundError,
    ToolArgumentError,
    ToolBusinessError,
    ToolError,
    ToolPermissionError,
)
from .context import _resolve_actual_team
from .builtin import BuiltinTool
from .contract import Tool
from .reading import classify_read_errors


PositiveInt = Annotated[int, Field(ge=1)]


def build_library_tools(att_manager: Any, caller_node: Any) -> Dict[str, Tool]:
    async def change_library_permission(owner, lib_id, path, target_team_id, permission):
        try:
            return await att_manager._library_service.change_permission(owner, lib_id, path, target_team_id, permission)
        except AgentTeamUnavailableError as error:
            raise ToolBusinessError(str(error), error_kind="team_unavailable") from error

    async def create_doc_library(name: str, description: str, is_public: bool = False) -> str:
        """Creates a new document library owned by the caller's team. Arguments: name (str), description (str), is_public (bool)"""
        if not att_manager:
            raise ToolBusinessError("ATTManager is not available in tools context.")
        
        caller_team = _resolve_actual_team(caller_node, att_manager)
        if not caller_team:
            raise ToolPermissionError("The active AgentTeam could not be resolved.")
            
        try:
            lib = await att_manager._library_service.create_team_library(caller_team, name, description, is_public)
        except LibraryIdentityConflictError as error:
            raise ToolBusinessError(str(error), error_kind="library_conflict") from error
        return f"Successfully created document library '{name}' with ID '{lib.lib_id}'."

    async def update_library_metadata(lib_id: str, description: Optional[str] = None, is_public: Optional[bool] = None) -> str:
        """Updates description or visibility of a library owned by the caller's team. Arguments: lib_id (str), description (str, optional), is_public (bool, optional)"""
        if not att_manager:
            raise ToolBusinessError("ATTManager is not available in tools context.")
        caller_team = _resolve_actual_team(caller_node, att_manager)
        if caller_team is None:
            raise ToolPermissionError("The active AgentTeam could not be resolved.")
        try:
            await att_manager._library_service.update_metadata(
                caller_team, lib_id, description=description, is_public=is_public,
            )
        except ResourceNotFoundError as error:
            raise ToolBusinessError(f"Document library {lib_id!r} was not found.") from error
        except AgentTeamUnavailableError as error:
            raise ToolBusinessError(str(error), error_kind="team_unavailable") from error
        return f"Successfully updated metadata for library '{lib_id}'."

    async def list_public_libraries() -> str:
        """Lists all document libraries registered as publicly visible. Arguments: none"""
        if not att_manager:
            raise ToolBusinessError("ATTManager is not available in tools context.")
        with att_manager._snapshot_lock:
            libs = [
                f"- ID: {lib.lib_id} | Name: {lib.name} | Owner: {lib.owner_team_id} | Description: {lib.description}"
                for lib in att_manager._library_service.public_libraries()
            ]
        if not libs:
            return "No public document libraries found."
        return "Public Document Libraries:\n" + "\n".join(libs)

    async def grant_library_permission(lib_id: str, path: str, target_team_id: str, permission: str) -> str:
        """Grants permission ('READ' or 'WRITE') to a target team for a path in a library owned by the caller's team. Arguments: lib_id (str), path (str), target_team_id (str), permission (str)"""
        if not att_manager:
            raise ToolBusinessError("ATTManager is not available in tools context.")
        lib = att_manager.libraries.get(lib_id)
        if lib is None:
            raise ToolBusinessError(f"Document library {lib_id!r} was not found.")
        if target_team_id not in att_manager.teams:
            raise ToolBusinessError(f"Target AgentTeam {target_team_id!r} was not found.")
        if permission not in {"READ", "WRITE"}:
            raise ToolArgumentError("permission must be 'READ' or 'WRITE'.")
            
        caller_team = _resolve_actual_team(caller_node, att_manager)
        if not caller_team or lib.owner_team_id != caller_team.team_id:
            raise ToolPermissionError(
                f"Permission denied: the active AgentTeam does not own library {lib_id!r}."
            )
            
        try:
            clean_path = att_manager.normalize_library_path(path)
        except PermissionError as exc:
            raise ToolPermissionError(str(exc)) from exc
        await change_library_permission(caller_team, lib_id, clean_path, target_team_id, permission)
        return f"Successfully granted '{permission}' permission for path '{clean_path}' in library '{lib_id}' to team '{target_team_id}'."

    async def revoke_library_permission(lib_id: str, path: str, target_team_id: str) -> str:
        """Revokes all permissions for a target team under a path in a library owned by the caller's team. Arguments: lib_id (str), path (str), target_team_id (str)"""
        if not att_manager:
            raise ToolBusinessError("ATTManager is not available in tools context.")
        lib = att_manager.libraries.get(lib_id)
        if lib is None:
            raise ToolBusinessError(f"Document library {lib_id!r} was not found.")
            
        caller_team = _resolve_actual_team(caller_node, att_manager)
        if not caller_team or lib.owner_team_id != caller_team.team_id:
            raise ToolPermissionError(
                f"Permission denied: the active AgentTeam does not own library {lib_id!r}."
            )
            
        try:
            clean_path = att_manager.normalize_library_path(path)
        except PermissionError as exc:
            raise ToolPermissionError(str(exc)) from exc
        removed = await change_library_permission(caller_team, lib_id, clean_path, target_team_id, None)
        if removed:
            return f"Successfully revoked permissions for path '{clean_path}' in library '{lib_id}' for team '{target_team_id}'."
        return f"No permissions found for path '{clean_path}' in library '{lib_id}' for team '{target_team_id}'."

    async def create_library_link(
        source_lib_id: str,
        source_path: str,
        target_lib_id: str,
        target_path: str,
    ) -> str:
        """Creates an ACL-aware cross-DocLib file link."""
        if not att_manager:
            raise ToolBusinessError("ATTManager is not available in tools context.")
        caller_team = _resolve_actual_team(caller_node, att_manager)
        if not caller_team:
            raise ToolPermissionError("The active AgentTeam could not be resolved.")
        try:
            await att_manager.create_library_link(
                caller_team.team_id,
                source_lib_id,
                source_path,
                target_lib_id,
                target_path,
            )
            return (
                f"Successfully linked '{source_lib_id}:{source_path}' to "
                f"'{target_lib_id}:{target_path}'."
            )
        except PermissionError as exc:
            raise ToolPermissionError(str(exc)) from exc
        except (OSError, ValueError) as exc:
            raise ToolBusinessError(
                f"Managed library link creation failed: {exc}"
            ) from exc

    async def write_library_file(lib_id: str, path: str, content: str) -> str:
        """Writes content to a file in a library. Requires 'WRITE' permission. Arguments: lib_id (str), path (str), content (str)"""
        if not att_manager:
            raise ToolBusinessError("ATTManager is not available in tools context.")
        if lib_id not in att_manager.libraries:
            raise ToolBusinessError(f"Document library {lib_id!r} was not found.")
            
        caller_team = _resolve_actual_team(caller_node, att_manager)
        if not caller_team:
            raise ToolPermissionError("The active AgentTeam could not be resolved.")
            
        if not att_manager.check_library_access(caller_team.team_id, lib_id, path, "WRITE"):
            raise ToolPermissionError(
                f"Permission denied: WRITE permission is required for path {path!r} in library {lib_id!r}."
            )
            
        try:
            await att_manager.write_library_file(
                caller_team.team_id, lib_id, path, content
            )
            return f"Successfully written file '{path}' in library '{lib_id}'."
        except PermissionError as exc:
            raise ToolPermissionError(str(exc)) from exc
        except (OSError, ValueError) as exc:
            raise ToolBusinessError(
                f"Writing path {path!r} in library {lib_id!r} failed: {exc}"
            ) from exc

    async def read_library_file(
        lib_id: str,
        path: str,
        start_line: PositiveInt = 1,
        end_line: Optional[PositiveInt] = None,
        start_character: PositiveInt = 1,
        character_count: Optional[PositiveInt] = None,
        expected_file_version: Optional[str] = None,
    ) -> FileReadResult:
        """Reads a token-bounded file range from a library with live READ permission."""
        if not att_manager:
            raise ToolBusinessError("ATTManager is not available in tools context.")
        if lib_id not in att_manager.libraries:
            raise ToolBusinessError(f"Document library {lib_id!r} was not found.")
            
        caller_team = _resolve_actual_team(caller_node, att_manager)
        if not caller_team:
            raise ToolPermissionError("The active AgentTeam could not be resolved.")
            
        if not att_manager.check_library_access(caller_team.team_id, lib_id, path, "READ"):
            raise ToolPermissionError(
                f"Permission denied: READ permission is required for path {path!r} in library {lib_id!r}."
            )
            
        try:
            with classify_read_errors():
                return await att_manager.read_library_file(
                    caller_team.team_id,
                    lib_id,
                    path,
                    start_line,
                    end_line,
                    start_character,
                    character_count,
                    expected_file_version,
                )
        except ToolError:
            raise
        except PermissionError as exc:
            raise ToolPermissionError(str(exc)) from exc
        except (OSError, ValueError) as exc:
            raise ToolBusinessError(
                f"Reading path {path!r} in library {lib_id!r} failed: {exc}"
            ) from exc

    async def delete_library_file(lib_id: str, path: str) -> str:
        """Deletes a file or directory in a library. Requires 'WRITE' permission. Arguments: lib_id (str), path (str)"""
        if not att_manager:
            raise ToolBusinessError("ATTManager is not available in tools context.")
        if lib_id not in att_manager.libraries:
            raise ToolBusinessError(f"Document library {lib_id!r} was not found.")
            
        caller_team = _resolve_actual_team(caller_node, att_manager)
        if not caller_team:
            raise ToolPermissionError("The active AgentTeam could not be resolved.")
            
        if not att_manager.check_library_access(caller_team.team_id, lib_id, path, "WRITE"):
            raise ToolPermissionError(
                f"Permission denied: WRITE permission is required for path {path!r} in library {lib_id!r}."
            )
            
        try:
            result = await att_manager.delete_library_path(
                caller_team.team_id, lib_id, path
            )
            return result
        except ToolError:
            raise
        except PermissionError as exc:
            raise ToolPermissionError(str(exc)) from exc
        except (OSError, ValueError) as exc:
            raise ToolBusinessError(
                f"Deleting path {path!r} in library {lib_id!r} failed: {exc}"
            ) from exc

    async def list_library_files(lib_id: str, path: str = "/") -> str:
        """Lists files and directories under a path in a library. Requires 'READ' permission. Arguments: lib_id (str), path (str, default '/')"""
        if not att_manager:
            raise ToolBusinessError("ATTManager is not available in tools context.")
        if lib_id not in att_manager.libraries:
            raise ToolBusinessError(f"Document library {lib_id!r} was not found.")
            
        caller_team = _resolve_actual_team(caller_node, att_manager)
        if not caller_team:
            raise ToolPermissionError("The active AgentTeam could not be resolved.")
            
        if not att_manager.check_library_access(caller_team.team_id, lib_id, path, "READ"):
            raise ToolPermissionError(
                f"Permission denied: READ permission is required for path {path!r} in library {lib_id!r}."
            )
            
        try:
            items = await att_manager.list_library_contents(
                caller_team.team_id, lib_id, path
            )
            if not items:
                return f"Library '{lib_id}' path '{path}' is empty or not a directory."
            return f"Contents of library '{lib_id}' path '{path}':\n" + "\n".join(items)
        except PermissionError as exc:
            raise ToolPermissionError(str(exc)) from exc
        except (OSError, ValueError) as exc:
            raise ToolBusinessError(
                f"Listing path {path!r} in library {lib_id!r} failed: {exc}"
            ) from exc

    async def list_private_files(path: str = "/") -> str:
        """Lists the current AI's private files. Arguments: path (str)."""
        if not att_manager:
            raise ToolBusinessError("ATTManager is not available in tools context.")
        try:
            items = await att_manager.list_private_files(path)
            return "Private workspace is empty." if not items else "\n".join(items)
        except PermissionError as exc:
            raise ToolPermissionError(str(exc)) from exc
        except (OSError, ValueError) as exc:
            raise ToolBusinessError("Private file listing failed.") from exc

    async def list_personal_file_archives() -> list:
        """Lists the acting Agent's read-only team DocLib archives."""
        return att_manager.list_personal_file_archives()

    async def list_archived_library_files(lib_id: str, path: str = "/") -> list:
        """Lists authorized entries in an Agent's team DocLib archive."""
        try:
            return await att_manager.list_archived_library_files(lib_id, path)
        except (OSError, ValueError) as exc:
            if isinstance(exc, PermissionError):
                raise
            raise ToolBusinessError("The archived directory is unavailable.") from exc

    async def read_archived_library_file(
        lib_id: str,
        path: str,
        start_line: PositiveInt = 1,
        end_line: Optional[PositiveInt] = None,
        start_character: PositiveInt = 1,
        character_count: Optional[PositiveInt] = None,
        expected_file_version: Optional[str] = None,
    ) -> FileReadResult:
        """Reads a token-bounded range from the Agent's team DocLib archives."""
        with classify_read_errors():
            return await att_manager.read_archived_library_file(
                lib_id, path, start_line, end_line, start_character, character_count, expected_file_version,
            )

    async def read_private_file(
        path: str,
        start_line: PositiveInt = 1,
        end_line: Optional[PositiveInt] = None,
        start_character: PositiveInt = 1,
        character_count: Optional[PositiveInt] = None,
        expected_file_version: Optional[str] = None,
    ) -> FileReadResult:
        """Reads one token-bounded private file range for the current AI."""
        if not att_manager:
            raise ToolBusinessError("ATTManager is not available in tools context.")
        try:
            with classify_read_errors():
                return await att_manager.read_private_file(
                    path,
                    start_line,
                    end_line,
                    start_character,
                    character_count,
                    expected_file_version,
                )
        except PermissionError as exc:
            raise ToolPermissionError(str(exc)) from exc
        except (OSError, ValueError) as exc:
            raise ToolBusinessError("Private file reading failed.") from exc

    async def write_private_file(path: str, content: str) -> str:
        """Writes one private file for the current AI."""
        if not att_manager:
            raise ToolBusinessError("ATTManager is not available in tools context.")
        try:
            await att_manager.write_private_file(path, content)
            return f"Successfully wrote private file '{path}'."
        except PermissionError as exc:
            raise ToolPermissionError(str(exc)) from exc
        except (OSError, ValueError) as exc:
            raise ToolBusinessError("Private file writing failed.") from exc

    async def delete_private_file(path: str) -> str:
        """Deletes one private file for the current AI."""
        if not att_manager:
            raise ToolBusinessError("ATTManager is not available in tools context.")
        try:
            return await att_manager.delete_private_file(path)
        except PermissionError as exc:
            raise ToolPermissionError(str(exc)) from exc
        except (OSError, ValueError) as exc:
            raise ToolBusinessError("Private file deletion failed.") from exc

    async def move_private_file(
        source_path: str,
        target_path: str,
        overwrite: bool = False,
    ) -> str:
        """Moves one private file for the current AI."""
        if not att_manager:
            raise ToolBusinessError("ATTManager is not available in tools context.")
        try:
            await att_manager.move_private_file(
                source_path, target_path, overwrite
            )
            return f"Successfully moved private file to '{target_path}'."
        except PermissionError as exc:
            raise ToolPermissionError(str(exc)) from exc
        except (OSError, ValueError) as exc:
            raise ToolBusinessError("Private file move failed.") from exc

    async def publish_private_file(
        source_path: str,
        target_path: str,
        overwrite: bool = False,
    ) -> str:
        """Copies one private file into the current team's built-in DocLib."""
        if not att_manager:
            raise ToolBusinessError("ATTManager is not available in tools context.")
        try:
            await att_manager.publish_private_file(
                source_path, target_path, overwrite
            )
            return f"Successfully published private file to '{target_path}'."
        except FileExistsError as exc:
            raise ToolBusinessError(
                f"The publication target already exists: {exc}. Rename the private source, move or rename the team file with WRITE permission on both paths, or retry with overwrite=true."
            ) from exc
        except PermissionError as exc:
            raise ToolPermissionError(str(exc)) from exc
        except (OSError, ValueError) as exc:
            raise ToolBusinessError("Private file publication failed.") from exc

    async def move_library_file(
        lib_id: str,
        source_path: str,
        target_path: str,
        overwrite: bool = False,
    ) -> str:
        """Moves one normal team-library file with source and target ACL checks."""
        if not att_manager:
            raise ToolBusinessError("ATTManager is not available in tools context.")
        caller_team = _resolve_actual_team(caller_node, att_manager)
        if not caller_team:
            raise ToolPermissionError("The active AgentTeam could not be resolved.")
        try:
            await att_manager.move_library_file(
                caller_team.team_id,
                lib_id,
                source_path,
                target_path,
                overwrite,
            )
            return f"Successfully moved library file to '{target_path}'."
        except PermissionError as exc:
            raise ToolPermissionError(str(exc)) from exc
        except (OSError, ValueError) as exc:
            raise ToolBusinessError(
                f"Library file move failed: {exc}"
            ) from exc

    return {
        "list_personal_file_archives": BuiltinTool(list_personal_file_archives),
        "list_archived_library_files": BuiltinTool(list_archived_library_files),
        "read_archived_library_file": BuiltinTool(read_archived_library_file),
        "create_doc_library": BuiltinTool(
            "create_doc_library",
            "Creates a new document library owned by the caller's team. Arguments: name (str), description (str), is_public (bool)",
            create_doc_library,
        ),
        "update_library_metadata": BuiltinTool(
            "update_library_metadata",
            "Updates description or visibility of a library owned by the caller's team. Arguments: lib_id (str), description (str, optional), is_public (bool, optional)",
            update_library_metadata,
        ),
        "list_public_libraries": BuiltinTool(
            "list_public_libraries",
            "Lists all document libraries registered as publicly visible. Arguments: none",
            list_public_libraries,
        ),
        "grant_library_permission": BuiltinTool(
            "grant_library_permission",
            "Grants permission ('READ' or 'WRITE') to a target team for a path in a library owned by the caller's team. Arguments: lib_id (str), path (str), target_team_id (str), permission (str)",
            grant_library_permission,
        ),
        "revoke_library_permission": BuiltinTool(
            "revoke_library_permission",
            "Revokes all permissions for a target team under a path in a library owned by the caller's team. Arguments: lib_id (str), path (str), target_team_id (str)",
            revoke_library_permission,
        ),
        "create_library_link": BuiltinTool(
            "create_library_link",
            "Creates an ACL-aware file link between registered DocLibs. The caller needs WRITE on the source path and READ on the target path. Arguments: source_lib_id (str), source_path (str), target_lib_id (str), target_path (str)",
            create_library_link,
        ),
        "write_library_file": BuiltinTool(
            "write_library_file",
            "Writes content to a file in a library. Requires 'WRITE' permission. Arguments: lib_id (str), path (str), content (str)",
            write_library_file,
        ),
        "read_library_file": BuiltinTool(
            "read_library_file",
            "Reads a token-bounded file range from a library with live READ permission. Line and character coordinates select source content; continue partial reads with next_line, next_character, and expected_file_version.",
            read_library_file,
        ),
        "delete_library_file": BuiltinTool(
            "delete_library_file",
            "Deletes a file or directory in a library. Requires 'WRITE' permission. Arguments: lib_id (str), path (str)",
            delete_library_file,
        ),
        "list_library_files": BuiltinTool(
            "list_library_files",
            "Lists files and directories under a path in a library. Requires 'READ' permission. Arguments: lib_id (str), path (str, default '/')",
            list_library_files,
        ),
        "list_private_files": BuiltinTool(
            "list_private_files",
            "Lists files in the current AI's private workspace. Arguments: path (str, default '/')",
            list_private_files,
        ),
        "read_private_file": BuiltinTool(
            "read_private_file",
            "Reads a token-bounded file range from the current AI's private workspace. Continue partial reads with next_line, next_character, and expected_file_version.",
            read_private_file,
        ),
        "write_private_file": BuiltinTool(
            "write_private_file",
            "Writes a file in the current AI's private workspace. Arguments: path (str), content (str)",
            write_private_file,
        ),
        "delete_private_file": BuiltinTool(
            "delete_private_file",
            "Deletes a file from the current AI's private workspace. Arguments: path (str)",
            delete_private_file,
        ),
        "move_private_file": BuiltinTool(
            "move_private_file",
            "Moves a file in the current AI's private workspace. Arguments: source_path (str), target_path (str), overwrite (bool)",
            move_private_file,
        ),
        "publish_private_file": BuiltinTool(
            "publish_private_file",
            "Copies a private file to the current team's built-in DocLib. Arguments: source_path (str), target_path (str), overwrite (bool)",
            publish_private_file,
        ),
        "move_library_file": BuiltinTool(
            "move_library_file",
            "Moves a normal team-library file after source and target WRITE checks. Arguments: lib_id (str), source_path (str), target_path (str), overwrite (bool)",
            move_library_file,
        ),
    }
