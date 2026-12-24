"""Exact DocLib paths and the portable namespace used to exclude collisions."""

import os
import re
import unicodedata
from collections.abc import Iterable
from pathlib import PurePosixPath, PureWindowsPath


_ASCII_CONTROL_CHARACTER = re.compile(r"[\x00-\x1f\x7f]")


class PathSpellingError(PermissionError):
    """A DocLib path conflicts with the spelling of an existing entry."""


def contains_ascii_control_characters(path: str) -> bool:
    return _ASCII_CONTROL_CHARACTER.search(path) is not None


def normalize_path(path: str, allow_root: bool) -> str:
    """Normalize separators while preserving the spelling used for authorization."""
    if not isinstance(path, str):
        raise PermissionError("Access denied: Invalid library path.")
    if contains_ascii_control_characters(path):
        raise PermissionError("Access denied: Control characters are not allowed in library paths.")
    candidate = path.replace("\\", "/")
    if not candidate.strip():
        raise PermissionError("Access denied: Empty library paths are not allowed.")
    if not candidate.strip("/"):
        if allow_root:
            return ""
        raise PermissionError("Access denied: Library root is not a file target.")
    parts = PurePosixPath(candidate.lstrip("/")).parts
    if not parts or ".." in parts:
        raise PermissionError("Access denied: Path traversal attempted.")
    if any(not part.strip() for part in parts):
        raise PermissionError("Access denied: Blank library path components are not allowed.")
    if os.name == "nt":
        for part in parts:
            if _reserved_windows_name(part):
                raise PermissionError("Access denied: Invalid Windows library path component.")
    return "/".join(parts)


def _reserved_windows_name(name: str) -> bool:
    # Use the platform's full check where available, including on newer Python.
    isreserved = getattr(os.path, "isreserved", None)
    if isreserved is not None:
        return isreserved(name)
    return (name.endswith((".", " ")) or any(ord(char) < 32 or char in '<>:"|?*' for char in name)
            or PureWindowsPath(name).is_reserved())


def collision_key(path: str) -> str:
    """Return a lock and collision key, never an ACL or stored file key."""
    return unicodedata.normalize("NFC", path).casefold()


def _path_entries(path: str):
    while path:
        yield path
        path, _, _ = path.rpartition("/")


def file_namespace(paths: Iterable[str]) -> dict[str, tuple[str, bool]]:
    """Index normalized file-like entries and their implicit directories."""
    entries: dict[str, tuple[str, bool]] = {}
    for leaf in paths:
        for path in _path_entries(leaf):
            add_namespace_entry(entries, path, directory=path != leaf)
    return entries


def add_namespace_entry(entries: dict[str, tuple[str, bool]], path: str, *, directory: bool) -> None:
    key = collision_key(path)
    previous = entries.get(key)
    if previous is not None and (not directory or previous != (path, True)):
        raise ValueError(f"Conflicting DocLib entries at {path!r} and {previous[0]!r}.")
    entries[key] = path, directory


def namespace_entry(entries: dict[str, tuple[str, bool]], path: str) -> tuple[str, bool] | None:
    """Find an exact entry and reject incompatible spelling or parent kinds."""
    leaf = None
    for prefix in _path_entries(path):
        entry = entries.get(collision_key(prefix))
        if entry is None:
            continue
        if entry[0] != prefix:
            raise PathSpellingError("Access denied: DocLib path spelling conflicts with an existing entry.")
        if prefix == path:
            leaf = entry
        elif not entry[1]:
            raise NotADirectoryError(prefix)
    return leaf


def checked_entry(parent: str | int, name: str, *, replacing: str | None = None) -> bool:
    """Check the actual directory spelling before accessing a native entry."""
    key = collision_key(name)
    matches = [entry for entry in os.listdir(parent) if collision_key(entry) == key]
    if any(entry != name and entry != replacing for entry in matches):
        raise PathSpellingError("Access denied: DocLib path spelling conflicts with an existing entry.")
    if name in matches:
        return True
    if replacing is not None and replacing in matches:
        return False
    try:
        if isinstance(parent, int):
            os.stat(name, dir_fd=parent, follow_symlinks=False)
        else:
            os.lstat(os.path.join(parent, name))
    except FileNotFoundError:
        return False
    # Native name equivalence can be broader than the portable collision key.
    raise PathSpellingError("Access denied: DocLib path does not match the native entry's spelling.")
