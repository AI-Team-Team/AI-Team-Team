import os
import shutil
import stat
import tempfile
import logging
import threading
from contextlib import contextmanager, nullcontext
from functools import wraps
from typing import Optional, List, Callable, Dict
from .gated_reader import (
    FileSourceSlice,
    FileVersionChangedError,
    file_version_from_stat,
    read_text_stream_selection,
)
from .library_paths import (
    PathSpellingError,
    add_namespace_entry,
    checked_entry,
    collision_key,
    file_namespace,
    namespace_entry,
    normalize_path,
    valid_library_component,
)
from .resource_locks import PathLocks

logger = logging.getLogger("ATT.DocLib")


@contextmanager
def _check_read_path_version(expected_file_version: str | None):
    """Translate changes to a cursor's physical entry while preserving ACL failures."""
    try:
        yield
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError, PathSpellingError) as exc:
        if expected_file_version is not None:
            raise FileVersionChangedError() from exc
        raise


def _preserve_file(target: str, backup: str) -> None:
    """Keep the old file available without interrupting its existing name."""
    try:
        os.link(target, backup)
    except OSError:
        # Some filesystems do not support hard links.
        try:
            shutil.copy2(target, backup)
        except BaseException:
            if os.path.lexists(backup):
                os.unlink(backup)
            raise


@contextmanager
def _publish_path(
    target: str,
    *,
    source: str | None = None,
    backup: str | None = None,
    keep_target: bool = False,
):
    """Install a path change reversibly until the caller accepts its delta."""
    if backup is not None:
        if keep_target:
            _preserve_file(target, backup)
        else:
            os.replace(target, backup)
    installed_source = None
    try:
        if source is not None:
            os.replace(source, target)
            installed_source = source
        yield
    except BaseException:
        if installed_source is not None:
            os.replace(target, installed_source)
        if backup is not None:
            if keep_target and installed_source is None:
                os.unlink(backup)
            else:
                os.replace(backup, target)
        raise


def managed_operation(function):
    """Acquire a generation lease before any managed filesystem access."""
    @wraps(function)
    def guarded(self, *args, **kwargs):
        gate = self._resource_gate
        paths = [args[0] if args else kwargs.get("path", "/")]
        if function.__name__ == "move_file":
            paths = [args[0] if args else kwargs["source_path"], args[1] if len(args) > 1 else kwargs["target_path"]]
        elif function.__name__ == "replace_all_files":
            paths = ["/"]
        tree = function.__name__ in {"delete_file", "list_contents", "replace_all_files"}
        with gate.operation(self) if gate else nullcontext(), self._hold_paths((path, tree) for path in paths):
            if gate:
                gate.authorize(self, function.__name__, paths, physical=True)
            return function(self, *args, **kwargs)
    return guarded


class DocumentLibrary:
    """
    Manages a persistent folder of text/code documents for an Agent Team.
    Supports secure file creation, raw host reads, listing, and deletion.
    """
    def __init__(
        self,
        lib_id: str,
        name: str,
        owner_team_id: Optional[str],
        description: str = "",
        is_public_visible: bool = False,
        root_dir: Optional[str] = None,
        on_change: Optional[
            Callable[[str, str, Optional[str]], None]
        ] = None,
        storage_dir: Optional[str] = None,
        *,
        owner_agent_id: Optional[str] = None,
        library_kind: str = "team",
        lifecycle_state: str = "active",
    ):
        if not isinstance(lib_id, str) or lib_id.startswith(".") or not valid_library_component(lib_id):
            raise ValueError("A DocLib identifier must be a portable directory name.")
        self.lib_id = lib_id
        self.name = name
        if library_kind not in {"team", "agent_private"}:
            raise ValueError("Invalid document library kind.")
        if library_kind == "team":
            if not owner_team_id or owner_agent_id is not None:
                raise ValueError("Team libraries require exactly one team owner.")
        elif not owner_agent_id or owner_team_id is not None:
            raise ValueError(
                "Private agent libraries require exactly one agent owner."
            )
        if lifecycle_state not in {"active", "retained", "archived"}:
            raise ValueError("Invalid document library lifecycle state.")
        if library_kind == "agent_private" and is_public_visible:
            raise ValueError("Private agent libraries cannot be public.")
        self.owner_team_id = owner_team_id
        self.owner_agent_id = owner_agent_id
        self.library_kind = library_kind
        self.lifecycle_state = lifecycle_state
        self.description = description
        self.is_public_visible = is_public_visible
        self._on_change = on_change
        self._suppress_notifications = False
        self._lock = threading.RLock()
        self._path_locks = PathLocks()
        self._resource_gate = None
        self._resource_generation = 0
        
        # Locate the files under a managed directory
        if storage_dir is not None:
            target_root = os.path.abspath(storage_dir)
        else:
            workspace = os.path.realpath(
                os.path.abspath(root_dir if root_dir is not None else ".")
            )
            base_dir = os.path.join(workspace, ".att_doc_libs")
            if os.path.lexists(base_dir) and os.path.islink(base_dir):
                raise PermissionError(
                    "Access denied: Managed DocLib roots cannot be symlinks."
                )
            target_root = os.path.join(base_dir, lib_id)
        if os.path.lexists(target_root) and os.path.islink(target_root):
            raise PermissionError(
                "Access denied: A DocLib root cannot be a symlink."
            )
        self.root_dir = os.path.abspath(target_root)
        os.makedirs(self.root_dir, exist_ok=True)

    _normalize_path = staticmethod(normalize_path)

    def _hold_paths(self, paths):
        return self._path_locks.hold(
            (collision_key(normalize_path(path, allow_root=True)), subtree) for path, subtree in paths
        )

    def _commit(self, method, paths):
        gate = self._resource_gate
        return gate.commit(self, method, paths) if gate else self._lock

    @contextmanager
    def _publication_backup(self, *, needed: bool = True):
        if not needed:
            yield None
            return
        directory = tempfile.mkdtemp(prefix=".att-doclib-backup-", dir=os.path.dirname(self.root_dir))
        backup = os.path.join(directory, "original")
        try:
            yield backup
        except BaseException:
            # Retain the original if the filesystem did not complete rollback.
            if not os.path.lexists(backup):
                shutil.rmtree(directory, ignore_errors=True)
            raise
        else:
            shutil.rmtree(directory, ignore_errors=True)

    def _link_paths(self):
        gate = self._resource_gate
        return gate.library_link_paths(self.lib_id) if gate else ()

    def _require_physical_file_path(self, path: str) -> None:
        entry = namespace_entry(file_namespace(self._link_paths()), path)
        if entry is not None:
            if entry[1]:
                raise IsADirectoryError(path)
            raise FileExistsError("The path is occupied by a managed link.")

    @managed_operation
    def write_file(self, path: str, content: str, *, _validate: Optional[Callable[[], None]] = None) -> None:
        """Writes content to a file path within the library. Creates directories if necessary."""
        self.write_file_atomic(path, content, overwrite=True, _validate=_validate)
        logger.info(f"Written file '{path}' in library '{self.lib_id}'.")

    def _write_staged_file(self, path: str, content: str) -> str:
        """Writes validated staging content without runtime logs or callbacks."""
        with self._lock:
            self._ensure_writable()
            normalized_path = self._normalize_path(path, allow_root=False)
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            fd = self._open_file_descriptor(
                normalized_path, flags, create_parents=True
            )
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(content)
            self._check_new_entry(os.path.join(self.root_dir, *normalized_path.split("/")))
            return normalized_path

    def read_file(
        self,
        path: str,
        start_line: int = 1,
        end_line: Optional[int] = None,
        start_character: int = 1,
        character_count: Optional[int] = None,
    ) -> str:
        """Reads an unbounded selected range for trusted host-side callers."""
        return self.read_file_slice(
            path,
            start_line=start_line,
            end_line=end_line,
            start_character=start_character,
            character_count=character_count,
        ).content

    @managed_operation
    def read_file_slice(
        self,
        path: str,
        *,
        start_line: int = 1,
        end_line: Optional[int] = None,
        start_character: int = 1,
        character_count: Optional[int] = None,
        maximum_characters: Optional[int] = None,
        expected_file_version: Optional[str] = None,
    ) -> FileSourceSlice:
        """Reads a secure normalized source prefix for model-facing gating."""
        with _check_read_path_version(expected_file_version):
            normalized_path = self._normalize_path(path, allow_root=False)
            fd = self._open_file_descriptor(
                normalized_path, os.O_RDONLY, create_parents=False
            )
            with os.fdopen(
                fd,
                "r",
                encoding="utf-8",
                errors="strict",
                newline=None,
            ) as stream:
                return read_text_stream_selection(
                    stream,
                    start_line=start_line,
                    end_line=end_line,
                    start_character=start_character,
                    character_count=character_count,
                    maximum_characters=maximum_characters,
                    expected_file_version=expected_file_version,
                )

    @managed_operation
    def _assert_file_version(self, path: str, expected_file_version: str) -> None:
        """Verifies that a physical file path still names the expected version."""

        with _check_read_path_version(expected_file_version):
            normalized_path = self._normalize_path(path, allow_root=False)
            fd = self._open_file_descriptor(
                normalized_path, os.O_RDONLY, create_parents=False
            )
            try:
                if file_version_from_stat(os.fstat(fd)) != expected_file_version:
                    raise FileVersionChangedError()
            finally:
                os.close(fd)

    @managed_operation
    def delete_file(self, path: str, *, _validate: Optional[Callable[[], None]] = None) -> str:
        """Deletes a local file, directory, or link entry without following links."""
        gate = self._resource_gate
        self._ensure_writable()
        clean = normalize_path(path, allow_root=False)
        safe_path = self._resolve_path(clean, allow_root=False)
        deleted_paths = []
        if os.path.isdir(safe_path):
            deleted_paths = [
                os.path.relpath(os.path.join(root, filename), self.root_dir).replace(os.sep, "/")
                for root, _, files in os.walk(safe_path) for filename in files
            ]
        with self._publication_backup() as backup, self._commit("delete_file", (clean,)):
            self._ensure_writable()
            if _validate is not None:
                _validate()
            safe_path = self._resolve_path(clean, allow_root=False)
            links = self._link_paths()
            entry = namespace_entry(file_namespace(links), clean)
            exists = os.path.lexists(safe_path)
            if entry is not None and not entry[1]:
                if exists:
                    raise FileExistsError("A managed link conflicts with a physical entry.")
                self._record_changes({}, link_changes={clean: None})
                return f"Successfully deleted managed link '{path}' in library '{self.lib_id}'."
            if os.path.isdir(safe_path) or entry is not None:
                if exists and not os.path.isdir(safe_path):
                    raise NotADirectoryError(path)
                prefix = clean + "/"
                removed_links = dict.fromkeys(link for link in links if link.startswith(prefix))
                if gate:
                    deleted_paths.extend(
                        name for name in gate.library_file_paths(self.lib_id) if name.startswith(prefix)
                    )
                with _publish_path(safe_path, backup=backup if exists else None):
                    self._record_changes(dict.fromkeys(deleted_paths), link_changes=removed_links)
                return f"Successfully deleted directory '{path}' in library '{self.lib_id}'."
            if not exists:
                raise FileNotFoundError(f"Path '{path}' does not exist in library '{self.lib_id}'.")
            with _publish_path(safe_path, backup=backup):
                self._record_changes({clean: None})
            return f"Successfully deleted file '{path}' in library '{self.lib_id}'."

    @managed_operation
    def list_contents(self, path: str = "/", *, include_virtual: bool = True) -> List[str]:
        """Lists files and directories, including directories implied by logical links."""
        clean = normalize_path(path, allow_root=True)
        safe_dir = self._resolve_path(path)
        gate = self._resource_gate
        host_view = gate is None or gate.manager._active_tool_agent.get() is None
        links = self._link_paths() if include_virtual and host_view else ()
        namespace = file_namespace(links)
        entry = namespace_entry(namespace, clean)
        if entry is not None and not entry[1]:
            raise NotADirectoryError("Managed links are file links only.")
        if os.path.exists(safe_dir) and not os.path.isdir(safe_dir):
            if entry is not None:
                raise NotADirectoryError(path)
            return [f"[FILE] /{clean}"]
        children = {key: item for key, item in namespace.items() if item[0].rpartition("/")[0] == clean}
        if os.path.isdir(safe_dir):
            prefix = clean + "/" if clean else ""
            with os.scandir(safe_dir) as entries:
                for child in entries:
                    if not valid_library_component(child.name) or child.is_symlink():
                        continue
                    add_namespace_entry(children, prefix + child.name, directory=child.is_dir(follow_symlinks=False))
        return sorted(f"[{'DIR' if directory else 'FILE'}] /{name}"
                      for name, directory in children.values() if directory or name not in links)

    @managed_operation
    def replace_all_files(self, files: Dict[str, str]) -> None:
        """Stages all content and atomically publishes the completed directory."""
        self._ensure_writable()
        self._replace_all_files_unlocked(files, guarded=True)

    def _restore_all_files(self, files: Dict[str, str], *, directories=()) -> None:
        """Restores staged files without weakening runtime archive policy."""
        with self._lock:
            self._replace_all_files_unlocked(files, directories=directories)

    def _replace_all_files_unlocked(self, files: Dict[str, str], *, guarded: bool = False, directories=()) -> None:
        """Prepare the complete replacement before publishing its directory."""
        entries = [(normalize_path(path, allow_root=False), content) for path, content in files.items()]
        directories = tuple(normalize_path(path, allow_root=False) for path in directories)
        file_namespace((path for path, _ in entries), directories=directories)
        parent = os.path.dirname(self.root_dir)
        os.makedirs(parent, exist_ok=True)
        staging = tempfile.mkdtemp(prefix=f".{self.lib_id}-stage-", dir=parent)
        try:
            staged = DocumentLibrary(
                lib_id=self.lib_id,
                name=self.name,
                owner_team_id=self.owner_team_id,
                owner_agent_id=self.owner_agent_id,
                library_kind=self.library_kind,
                lifecycle_state="active",
                description=self.description,
                is_public_visible=self.is_public_visible,
                storage_dir=staging,
            )
            staged._suppress_notifications = True
            for path in sorted(directories):
                os.makedirs(staged._resolve_path(path), exist_ok=True)
            for path, content in entries:
                staged.write_file(path, content)
            gate = self._resource_gate if guarded else None
            with self._publication_backup() as backup, (
                gate.commit(self, "replace_all_files", ("/",)) if gate else nullcontext()
            ):
                if guarded:
                    self._ensure_writable()
                    file_namespace((*[path for path, _ in entries], *self._link_paths()))
                exists = os.path.lexists(self.root_dir)
                if exists:
                    self._reject_native_link(self.root_dir)
                with _publish_path(self.root_dir, source=staging, backup=backup if exists else None):
                    if gate:
                        changes = dict.fromkeys(gate.library_file_paths(self.lib_id))
                        changes.update(entries)
                        self._record_changes(changes)
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    def _resolve_path(self, path: str, allow_root: bool = True, *, replacing: str | None = None) -> str:
        """Check every existing component before returning a native path."""
        clean = normalize_path(path, allow_root=allow_root)
        parts = clean.split("/") if clean else []
        current = self.root_dir
        self._reject_native_link(self.root_dir)
        for index, part in enumerate(parts):
            if not checked_entry(current, part, replacing=replacing if index == len(parts) - 1 else None):
                break
            current = os.path.join(current, part)
            self._reject_native_link(current)
        return os.path.join(self.root_dir, *parts)

    @staticmethod
    def _reject_native_link(path: str, *, dir_fd: int | None = None) -> None:
        metadata = os.stat(path, dir_fd=dir_fd, follow_symlinks=False) if dir_fd is not None else os.lstat(path)
        if (stat.S_ISLNK(metadata.st_mode) or getattr(metadata, "st_file_attributes", 0)
                & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
            raise PermissionError("Access denied: Native filesystem symlinks are not allowed.")

    def _open_parent_directory(self, path: str, *, create: bool, created: list[str] | None = None) -> int:
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | nofollow
        self._reject_native_link(self.root_dir)
        current_fd = os.open(self.root_dir, flags)
        try:
            parents = path.split("/")[:-1]
            for index, part in enumerate(parents):
                if not checked_entry(current_fd, part):
                    if not create:
                        raise FileNotFoundError(part)
                    os.mkdir(part, mode=0o700, dir_fd=current_fd)
                    try:
                        if not checked_entry(current_fd, part):
                            raise FileNotFoundError("The filesystem did not publish the requested DocLib spelling.")
                    except OSError:
                        os.rmdir(part, dir_fd=current_fd)
                        raise
                    if created is not None:
                        created.append(os.path.join(self.root_dir, *parents[:index + 1]))
                self._reject_native_link(part, dir_fd=current_fd)
                next_fd = os.open(part, flags, dir_fd=current_fd)
                os.close(current_fd)
                current_fd = next_fd
        except BaseException:
            os.close(current_fd)
            raise
        return current_fd

    def _open_file_descriptor(
        self,
        clean_path: str,
        flags: int,
        *,
        create_parents: bool,
    ) -> int:
        self._require_physical_file_path(clean_path)
        if not self._supports_secure_dir_fd():
            return self._open_file_descriptor_portable(
                clean_path, flags, create_parents=create_parents
            )
        fd = self._open_parent_directory(clean_path, create=create_parents)
        name = clean_path.rpartition("/")[2]
        try:
            if checked_entry(fd, name):
                self._reject_native_link(name, dir_fd=fd)
            elif not flags & os.O_CREAT:
                raise FileNotFoundError(clean_path)
            return os.open(name, flags | getattr(os, "O_NOFOLLOW", 0), 0o600, dir_fd=fd)
        finally:
            os.close(fd)

    @staticmethod
    def _supports_secure_dir_fd() -> bool:
        """Returns whether this runtime supports descriptor-relative traversal."""
        supported = getattr(os, "supports_dir_fd", set())
        return (os.open in supported and os.mkdir in supported and os.stat in supported
                and os.listdir in os.supports_fd)

    def _open_file_descriptor_portable(
        self,
        clean_path: str,
        flags: int,
        *,
        create_parents: bool,
    ) -> int:
        """Uses checked absolute paths on platforms without ``dir_fd``."""
        if create_parents:
            self._ensure_parent_directories_portable(clean_path)
        target = self._resolve_path(clean_path, allow_root=False)
        return os.open(target, flags, 0o600)

    @managed_operation
    def path_exists(self, path: str) -> bool:
        clean = normalize_path(path, allow_root=False)
        safe_path = self._resolve_path(clean, allow_root=False)
        return namespace_entry(file_namespace(self._link_paths()), clean) is not None or os.path.lexists(safe_path)

    @managed_operation
    def is_file(self, path: str) -> bool:
        clean = normalize_path(path, allow_root=False)
        safe_path = self._resolve_path(clean, allow_root=False)
        return namespace_entry(file_namespace(self._link_paths()), clean) is None and os.path.isfile(safe_path)

    def _record_changes(self, changes: Dict[str, Optional[str]], *, link_changes=None) -> None:
        if self._suppress_notifications:
            return
        if self._resource_gate is not None:
            self._resource_gate.record_library_changes(self.lib_id, changes, link_changes)
        if self._on_change is not None:
            for path, content in changes.items():
                self._on_change(self.lib_id, path, content)

    def _ensure_writable(self) -> None:
        if self.lifecycle_state == "archived":
            raise PermissionError("Archived document libraries are read-only.")

    @managed_operation
    def read_text(self, path: str) -> str:
        """Reads complete text for trusted manager-side copy operations."""
        with nullcontext():
            normalized = self._normalize_path(path, allow_root=False)
            fd = self._open_file_descriptor(
                normalized, os.O_RDONLY, create_parents=False
            )
            with os.fdopen(fd, "r", encoding="utf-8", errors="strict") as stream:
                return stream.read()

    @managed_operation
    def move_file(
        self, source_path: str, target_path: str, overwrite: bool = False, *,
        _validate: Optional[Callable[[], None]] = None,
    ) -> None:
        """Atomically moves one physical file within this library."""
        self._ensure_writable()
        source = normalize_path(source_path, allow_root=False)
        target = normalize_path(target_path, allow_root=False)
        self._require_physical_file_path(source)
        source_abs = self._resolve_path(source, allow_root=False)
        if not os.path.isfile(source_abs):
            raise FileNotFoundError(f"Source file {source_path!r} does not exist.")
        if source == target:
            return
        same_directory = source.rpartition("/")[0] == target.rpartition("/")[0]
        case_only = same_directory and collision_key(source) == collision_key(target)
        replacing = source.rpartition("/")[2] if case_only else None
        content = self.read_text(source)
        with self._commit("move_file", (source, target)):
            self._ensure_writable()
            if _validate is not None:
                _validate()
            self._require_physical_file_path(source)
            self._require_physical_file_path(target)
            source_abs = self._resolve_path(source, allow_root=False)
            target_abs = self._resolve_path(target, allow_root=False, replacing=replacing)
            target_exists = not case_only and os.path.lexists(target_abs)
            if target_exists:
                if os.path.isdir(target_abs):
                    raise IsADirectoryError(target_path)
                if not overwrite:
                    raise FileExistsError(target_path)
            with (
                self._publication_parents(target),
                self._publication_backup(needed=target_exists) as backup,
                _publish_path(target_abs, source=source_abs, backup=backup, keep_target=True),
            ):
                if not target_exists:
                    self._check_new_entry(target_abs)
                self._record_changes({source: None, target: content})

    @managed_operation
    def write_file_atomic(
        self, path: str, content: str, overwrite: bool = False, *,
        _validate: Optional[Callable[[], None]] = None,
    ) -> None:
        """Publishes a complete staged file through an atomic replace."""
        self._ensure_writable()
        normalized = normalize_path(path, allow_root=False)
        fd, staging = tempfile.mkstemp(prefix=".att-copy-", dir=os.path.dirname(self.root_dir))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            with self._commit("write_file_atomic", (normalized,)):
                self._ensure_writable()
                if _validate is not None:
                    _validate()
                self._require_physical_file_path(normalized)
                target = self._resolve_path(normalized, allow_root=False)
                exists = os.path.lexists(target)
                if exists and not overwrite:
                    raise FileExistsError(path)
                if os.path.isdir(target):
                    raise IsADirectoryError(path)
                with (
                    self._publication_parents(normalized),
                    self._publication_backup(needed=exists) as backup,
                    _publish_path(target, source=staging, backup=backup, keep_target=True),
                ):
                    if not exists:
                        self._check_new_entry(target)
                    self._record_changes({normalized: content})
        finally:
            if os.path.exists(staging):
                os.remove(staging)

    @staticmethod
    def _check_new_entry(path: str) -> None:
        parent, name = os.path.split(path)
        if not checked_entry(parent, name):
            raise FileNotFoundError("The filesystem did not publish the requested DocLib spelling.")

    @contextmanager
    def _publication_parents(self, clean_path: str):
        """Discard only the parent directories created by a rejected publication."""
        created: list[str] = []
        try:
            if self._supports_secure_dir_fd():
                os.close(self._open_parent_directory(clean_path, create=True, created=created))
            else:
                self._ensure_parent_directories_portable(clean_path, created=created)
            yield
        except BaseException:
            for directory in reversed(created):
                os.rmdir(directory)
            raise

    def _ensure_parent_directories_portable(self, clean_path: str, *, created: list[str] | None = None) -> None:
        """Creates checked parent directories without descriptor-relative APIs."""
        current = self.root_dir
        self._reject_native_link(current)
        for part in clean_path.split("/")[:-1]:
            exists = checked_entry(current, part)
            current = os.path.join(current, part)
            if not exists:
                os.mkdir(current, mode=0o700)
                try:
                    self._check_new_entry(current)
                except OSError:
                    os.rmdir(current)
                    raise
                if created is not None:
                    created.append(current)
            self._reject_native_link(current)
            if not os.path.isdir(current):
                raise NotADirectoryError(current)
