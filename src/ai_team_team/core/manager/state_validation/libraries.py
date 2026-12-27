"""DocLib ownership and file validation for restored state."""

from typing import Any, Dict, Set, Tuple

from ai_team_team.library_paths import file_namespace, valid_library_component

from ...exceptions import StateRestoreError
from .payload import StateValidationPayload


def validate_libraries(
    manager: Any,
    payload: StateValidationPayload,
    agent_id_set: Set[str],
    team_id_set: Set[str],
) -> Tuple[Set[str], Dict[str, str], Dict[str, Dict[str, str]]]:
    """Validate DocLib entities and return lookup structures for ACL checks."""
    library_ids = [row.get("lib_id") for row in payload.libraries]
    if None in library_ids or len(library_ids) != len(set(library_ids)):
        raise StateRestoreError("DocLib identifiers are missing or duplicated.")
    for lib_id in library_ids:
        _validate_library_id(lib_id)
    try:
        file_namespace(library_ids)
    except ValueError as exc:
        raise StateRestoreError(f"Invalid DocLib directory namespace: {exc}") from exc
    library_id_set = set(library_ids)
    library_kind_by_id: Dict[str, str] = {}
    library_row_by_id = {row["lib_id"]: row for row in payload.libraries}
    private_owner_counts = {agent_id: 0 for agent_id in agent_id_set}
    files_by_library: Dict[str, Dict[str, str]] = {}

    for row in payload.libraries:
        lib_id = row["lib_id"]
        kind = row.get("library_kind")
        library_kind_by_id[lib_id] = kind
        if kind == "team":
            _validate_team_library(row, team_id_set)
        elif kind == "agent_private":
            owner_id = _validate_private_library(row, payload, agent_id_set)
            private_owner_counts[owner_id] += 1
        else:
            raise StateRestoreError(f"DocLib {lib_id!r} has invalid kind {kind!r}.")
        files_by_library[lib_id] = _validate_library_files(manager, row)

    _validate_built_in_libraries(team_id_set, library_row_by_id)
    invalid_private_counts = {
        agent_id: count for agent_id, count in private_owner_counts.items() if count != 1
    }
    if invalid_private_counts:
        details = ", ".join(
            f"{agent_id}={count}" for agent_id, count in sorted(invalid_private_counts.items())
        )
        raise StateRestoreError("Every agent must own exactly one private DocLib: " + details)
    return library_id_set, library_kind_by_id, files_by_library


def _validate_library_id(lib_id: object) -> None:
    if not isinstance(lib_id, str) or lib_id.startswith(".") or not valid_library_component(lib_id):
        raise StateRestoreError(f"Invalid DocLib identifier {lib_id!r}.")


def _validate_team_library(row: dict, team_id_set: Set[str]) -> None:
    lib_id = row["lib_id"]
    if row.get("owner_team_id") not in team_id_set or row.get("owner_agent_id") is not None:
        raise StateRestoreError(f"Team DocLib {lib_id!r} has invalid ownership.")
    if row.get("lifecycle_state") not in {"active", "archived"}:
        raise StateRestoreError(f"Invalid team DocLib {lib_id!r} lifecycle.")


def validate_archive_namespaces(state, files_by_library):
    archived = {row["lib_id"] for row in state["libraries"] if row["lifecycle_state"] == "archived"
                and row["library_kind"] == "team"}
    for lib_id in archived:
        if any(permission != "READ" for grants in state.get("permissions", {}).get(lib_id, {}).values()
               for permission in grants.values()):
            raise StateRestoreError("An archived team DocLib must have read-only ACLs.")
    for event in state.get("records", ()):
        archive = event.values["doclib_archive"] if event.table_name == "chat_events" else None
        if archive is None:
            continue
        for lib_id, directories in archive["directories"].items():
            try:
                file_namespace((*files_by_library[lib_id], *state.get("links", {}).get(lib_id, {})),
                               directories=directories)
            except ValueError as exc:
                raise StateRestoreError(f"Invalid DocLib archive namespace for {lib_id!r}.") from exc


def _validate_private_library(
    row: dict,
    payload: StateValidationPayload,
    agent_id_set: Set[str],
) -> str:
    lib_id = row["lib_id"]
    owner_agent_id = row.get("owner_agent_id")
    if owner_agent_id not in agent_id_set or row.get("owner_team_id") is not None:
        raise StateRestoreError(f"Private DocLib {lib_id!r} has invalid ownership.")
    if lib_id != f"PDL-{owner_agent_id}":
        raise StateRestoreError(f"Private DocLib {lib_id!r} has a non-canonical ID.")
    if row.get("is_public_visible"):
        raise StateRestoreError(f"Private DocLib {lib_id!r} cannot be public.")
    owner_state = next(
        agent_row.get("lifecycle_state")
        for agent_row in payload.agents
        if agent_row.get("agent_id") == owner_agent_id
    )
    if (owner_state == "dead" and row.get("lifecycle_state") not in {"retained", "archived"}) or (owner_state != "dead" and row.get("lifecycle_state") != owner_state):
        raise StateRestoreError(f"Private DocLib {lib_id!r} lifecycle does not match its owner.")
    return owner_agent_id


def _validate_library_files(manager: Any, row: dict) -> Dict[str, str]:
    lib_id = row["lib_id"]
    normalized_files: Dict[str, str] = {}
    for path, content in row.get("files", {}).items():
        try:
            clean = manager._normalize_library_file_path(path)
        except PermissionError as exc:
            raise StateRestoreError(f"DocLib {lib_id!r} contains an invalid file path.") from exc
        if clean != path:
            raise StateRestoreError(f"DocLib {lib_id!r} contains a non-canonical file path {path!r}.")
        if not isinstance(content, str):
            raise StateRestoreError(f"DocLib file {lib_id}:{clean} has non-text content.")
        normalized_files[clean] = content
    try:
        file_namespace(normalized_files)
    except ValueError as exc:
        raise StateRestoreError(f"Invalid DocLib {lib_id!r} namespace: {exc}") from exc
    return normalized_files


def _validate_built_in_libraries(team_id_set: Set[str], library_row_by_id: Dict[str, dict]) -> None:
    for team_id in team_id_set:
        built_in_id = f"DL-{team_id}"
        built_in = library_row_by_id.get(built_in_id)
        if built_in is None:
            raise StateRestoreError(f"Team {team_id!r} is missing its built-in DocLib.")
        if (
            built_in.get("library_kind") != "team"
            or built_in.get("owner_team_id") != team_id
            or built_in.get("owner_agent_id") is not None
        ):
            raise StateRestoreError(f"Team {team_id!r} has an invalid built-in DocLib owner.")
