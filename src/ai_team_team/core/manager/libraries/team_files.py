"""Team DocLib operations with live ACLs and managed file links."""

import asyncio
from typing import List, Optional

from ai_team_team.gated_reader import FileReadResult, FileVersionChangedError


class TeamFileMixin:
    async def read_library_file(
        self,
        team_id: str,
        lib_id: str,
        path: str,
        start_line: int = 1,
        end_line: Optional[int] = None,
        start_character: int = 1,
        character_count: Optional[int] = None,
        expected_file_version: Optional[str] = None,
    ) -> FileReadResult:
        agent = self._require_team_model_read_context(team_id)
        def resolve():
            if self._require_team_model_read_context(team_id) is not agent:
                raise PermissionError("The active AgentTeam invocation changed during file reading.")
            return self._resolve_library_chain(team_id, lib_id, path, "READ")

        return await self._read_resolved_file(agent, resolve, start_line, end_line, start_character,
                                              character_count, expected_file_version)

    async def _read_resolved_file(self, agent, resolve, start_line, end_line, start_character,
                                  character_count, expected_file_version):
        chain = resolve()
        library, resolved_path = chain[-1]

        def validate_chain():
            try:
                current = resolve()
            except FileNotFoundError as exc:
                raise FileVersionChangedError() from exc
            if current != chain:
                raise FileVersionChangedError()

        def source_reader(_source_path: str, **kwargs):
            validate_chain()
            if len(chain) > 1 and not self._link_target_available(library, resolved_path):
                if kwargs.get("expected_file_version") is not None:
                    raise FileVersionChangedError()
                raise FileNotFoundError("The managed link target is unavailable.")
            return library.read_file_slice(resolved_path, **kwargs)

        def validate_version(result: FileReadResult):
            with library._hold_paths(((resolved_path, False),)), self.manager._resources._lock:
                validate_chain()
                library._assert_file_version(resolved_path, result.file_version)

        async def validate_final(result: FileReadResult):
            await asyncio.to_thread(validate_version, result)

        return await self._read_model_file(
            agent,
            library,
            resolved_path,
            start_line=start_line,
            end_line=end_line,
            start_character=start_character,
            character_count=character_count,
            expected_file_version=expected_file_version,
            source_reader=source_reader,
            final_validator=validate_final,
        )

    async def write_library_file(
        self,
        team_id: str,
        lib_id: str,
        path: str,
        content: str,
    ) -> None:
        chain = self._resolve_library_chain(team_id, lib_id, path, "WRITE")
        library, resolved_path = chain[-1]

        def validate():
            if self._resolve_library_chain(team_id, lib_id, path, "WRITE") != chain:
                raise PermissionError("The managed link changed before the write.")
            if len(chain) > 1 and not self._link_target_available(library, resolved_path):
                raise FileNotFoundError("The managed link target is unavailable.")

        await asyncio.to_thread(library.write_file, resolved_path, content, _validate=validate)

    async def delete_library_path(self, team_id: str, lib_id: str, path: str) -> str:
        clean_path = self.manager._normalize_library_file_path(path)
        library = self._require_library_permission(team_id, lib_id, clean_path, "WRITE")

        def validate():
            self._require_library_permission(team_id, lib_id, clean_path, "WRITE")

        return await asyncio.to_thread(library.delete_file, clean_path, _validate=validate)

    async def list_library_contents(self, team_id: str, lib_id: str, path: str = "/") -> List[str]:
        return await asyncio.to_thread(self._list_visible_paths, lib_id, path,
            lambda identity, entry: self._require_library_permission(team_id, identity, entry, "READ"),
            listing_tool="list_library_files")

    def link_paths_under(self, lib_id, directory):
        prefix = f"{directory}/" if directory else ""
        with self.manager._resources._lock:
            return tuple(sorted(path for path in self.manager.library_links.get(lib_id, ()) if path.startswith(prefix)))

    def _list_visible_paths(self, lib_id, path, require_read, *, listing_tool):
        library = require_read(lib_id, path)
        directory = self.manager.normalize_library_path(path).lstrip("/")
        prefix = f"{directory}/" if directory else ""
        items = set(library.list_contents(path, include_virtual=False))
        observed = {(lib_id, directory)}
        gate = self.manager._resources
        for source_path in self.link_paths_under(lib_id, directory):
            child, separator, _ = source_path[len(prefix):].partition("/")
            directory_item = f"[DIR] /{prefix}{child}"
            if separator and directory_item in items:
                continue
            try:
                chain = self._follow_library_chain(lib_id, source_path, require_read)
                if len(chain) < 2:
                    continue
                target_library, target_path = chain[-1]
                with target_library._hold_paths(((target_path, False),)), gate._lock:
                    if self._follow_library_chain(lib_id, source_path, require_read) != chain:
                        continue
                    if separator:
                        items.add(directory_item)
                    elif self._link_target_available(target_library, target_path):
                        first_target, first_path = chain[1]
                        items.add(f"[LINK] /{source_path} -> {first_target.lib_id}:{first_path}")
                    else:
                        items.add(f"[LINK UNAVAILABLE] /{source_path}")
                    observed.update((target.lib_id, resolved) for target, resolved in chain)
            except (FileNotFoundError, PermissionError, ValueError):
                continue
        require_read(lib_id, path)
        self.manager._executions.record_library_listing_sources(listing_tool, observed)
        return sorted(items)

    async def move_library_file(
        self,
        team_id: str,
        lib_id: str,
        source_path: str,
        target_path: str,
        overwrite: bool = False,
    ) -> None:
        clean_source = self.manager._normalize_library_file_path(source_path)
        clean_target = self.manager._normalize_library_file_path(target_path)
        library = self._require_library_permission(team_id, lib_id, clean_source, "WRITE")
        self._require_library_permission(team_id, lib_id, clean_target, "WRITE")

        def validate():
            self._require_library_permission(team_id, lib_id, clean_source, "WRITE")
            self._require_library_permission(team_id, lib_id, clean_target, "WRITE")

        await asyncio.to_thread(library.move_file, clean_source, clean_target, overwrite, _validate=validate)
