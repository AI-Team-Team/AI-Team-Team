"""Public ATTManager delegation methods for StateAPI."""

import asyncio
import contextvars
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, Optional

from ...agent import Agent
from ...config import ATTConfig
from ...exceptions import StateRestoreError
from ..state import StateCoordinator
from ai_team_team.database.persistence.receipts import settle_commit

if TYPE_CHECKING:
    from .manager import ATTManager


class StateAPI:
    async def __aenter__(self) -> "ATTManager":
        self._callbacks.ensure_worker()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()

    @staticmethod
    def _new_dirty_state(full: bool = False, *, provisional: bool = False) -> Dict[str, Any]:
        return StateCoordinator._new_dirty_state(full, provisional=provisional)

    @staticmethod
    def _merge_dirty_state(target: Dict[str, Any], source: Dict[str, Any]) -> None:
        StateCoordinator._merge_dirty_state(target, source)

    @asynccontextmanager
    async def suppress_auto_save(self):
        """Batches auto-save deltas across nested and concurrent tasks."""
        async with self._state.suppress_auto_save():
            yield

    @staticmethod
    def _dirty_state_has_changes(dirty: Dict[str, Any]) -> bool:
        return StateCoordinator._dirty_state_has_changes(dirty)

    def _auto_save(self, *args: Any, **kwargs: Any) -> Any:
        return self._state._auto_save(*args, **kwargs)

    async def _commit_dirty_state(self, dirty: Dict[str, Any], *, operation_id=None, authority_check=None) -> None:
        await self._state._commit_dirty_state(dirty, operation_id=operation_id, authority_check=authority_check)

    def _submit_dirty_state(self, dirty: Dict[str, Any]) -> None:
        self._state._submit_dirty_state(dirty)

    async def save_state(self, path: Optional[str] = None, full: bool = True) -> None:
        """Persists state asynchronously and waits for commit."""
        await self._state.save_state(path, full)

    async def flush_state(self) -> None:
        """Waits until every queued state delta has committed."""
        await self._state.flush_state()

    async def close(self) -> None:
        """Closes runtime work, callbacks, and persistence resources."""
        if self._executions.current.get() is not None:
            from ...exceptions import ToolPermissionError
            raise ToolPermissionError("Execution workers cannot close their owner's manager lifecycle.")
        if self._closed:
            return
        if self._close_task is None:
            self._close_task = asyncio.create_task(
                self._lifecycle.close(), context=contextvars.Context(), name="att-close",
            )
        await settle_commit(self._close_task)

    async def load_state(self, path: str, *, workspace_root: str | None = None) -> None:
        """Restores a versioned state snapshot without blocking the event loop."""
        if workspace_root is not None:
            workspace_root = os.path.abspath(ATTConfig(workspace_root=workspace_root).workspace_root)
        async with self._runtime_gate:
            if self._closing:
                raise RuntimeError("ATTManager is closing and cannot restore state.")
            if self._restore_in_progress:
                raise StateRestoreError("Another state restoration is already in progress.")
            self._restore.assert_restore_ready()
            restoration_start = self._activity.clock.monotonic()
            restoration_wall = self._activity.clock.wall_time()
            with self._resources._lock, self._snapshot_lock:
                self._state.assert_restore_ready()
                self._resources.begin_publication()
                self._restore_in_progress = True
            self._restore_source_path = path
            previous_primary = self.db_path
            self._restoration_start = restoration_start
            self._restoration_wall = restoration_wall
            self._activity.restore_finished.clear()
            new_source = None
            try:
                await self._persistence.wait_for_export(path)
                if not os.path.exists(path):
                    raise FileNotFoundError(f"State database file '{path}' not found.")
                if self._persistence.claim(path):
                    new_source = path
                await self._memory.suspend_for_restore()
                # Reject corrupt references and missing host bindings before
                # crash reconciliation is allowed to rename any directories.
                state = await self._persistence.read(path, reconcile=False)
                await asyncio.to_thread(self._validate_state_snapshot, state)
                state = (await self._persistence.read(path) if workspace_root is None else
                         await self._persistence.read_for_relocation(path, workspace_root))
                # The accepted finalizer owns publication AND local recovery.
                # Its observer never holds the gate needed by recovery commits.
                publication = asyncio.create_task(
                    self._complete_state_restore(state, new_source, previous_primary, workspace_root),
                    context=contextvars.Context(),
                    name="att-restore-finalizer",
                )
                self._restore_finalizer = publication
                self._publication_tasks.add(publication)
                publication.add_done_callback(self._publication_tasks.discard)
            except BaseException:
                await self._finish_restore_protection(new_source)
                raise
        await settle_commit(publication)

    async def _finish_restore_protection(self, new_source, previous_primary=None) -> None:
        try:
            primary = Path(self.db_path).resolve() if self.db_path is not None else None
            for role, checkpoint in (("candidate", new_source), ("former_primary", previous_primary)):
                if checkpoint is not None and Path(checkpoint).resolve() != primary:
                    try:
                        await self._persistence.release_checkpoint(checkpoint)
                    except Exception as error:
                        # The publication and the store disposal have separate outcomes.
                        self.logger.warning("Checkpoint release for %s failed (%s).", role, type(error).__name__)
                        self._emit_callback("on_system_event", "checkpoint_release_failed", {
                            "checkpoint_role": role, "error_type": type(error).__name__,
                        })
        finally:
            self._restore_source_path = None
            self.__dict__.pop("_restoration_start", None)
            self.__dict__.pop("_restoration_wall", None)
            if self._resources.blocked:
                self._resources.finish_publication()
            self._restore_in_progress = False
            self._activity.restore_finished.set()
            self._restore_finalizer = None
            if self._memory._restore_suspended and not self._activity.recovery_required:
                self._resume_restored_service("episodic_memory", self._memory.resume_after_restore)

    def _resume_restored_service(self, service, resume, *args):
        try:
            resume(*args)
        except Exception as error:
            self._emit_callback("on_system_event", "recovery_resume_deferred", {
                "service": service, "error_type": type(error).__name__,
            })

    async def _complete_state_restore(self, state, new_source, previous_primary, workspace_root) -> None:
        """Settle accepted local work before exposing the restored generation."""
        recovered = False
        try:
            async with self._runtime_gate:
                await self._apply_state_snapshot(state, workspace_root=workspace_root)
                self._agent_registry.finish_deletion_recovery(self._restore_source_path)
            recovered = True
        finally:
            await self._finish_restore_protection(new_source, previous_primary)
        if recovered and not self._closing:
            # These are synchronous queue handoffs, never external execution.
            for service, resume in (
                ("activity", self._activity.resume_after_restore),
                ("communications", self.broker.resume_pending_requests),
                ("governance", self._governance.resume),
                ("migration", self._migration.resume),
                ("topology_notices", self._topology.schedule_notices),
                ("supervision_detection", self.supervisor.resume_detection),
                ("incident_delivery", self.supervisor.resume_incident_delivery),
            ):
                self._resume_restored_service(service, resume)
            for team in self.teams.values():
                if team.team_kind == "ordinary" and getattr(team, "_lifecycle_state", "active") == "active":
                    self._resume_restored_service("formation", self._formations.schedule_initial_arrivals, team)

    @asynccontextmanager
    async def agent_invocation(self, agent: Agent, *, allow_runtime: bool = False):
        """Coordinates one invocation against restore and retirement."""
        async with self._lifecycle.agent_invocation(agent, allow_runtime=allow_runtime):
            yield

    def _emit_callback(self, name: str, *args: Any) -> None:
        """Queues an observational callback without blocking core execution."""
        self._callbacks.emit(name, *args)

    def _ensure_callback_dispatcher(self, loop: Optional[asyncio.AbstractEventLoop] = None) -> None:
        self._callbacks.ensure_worker(loop)

    async def _dispatch_callbacks(self) -> None:
        await self._callbacks._dispatch()

    async def flush_callbacks(self) -> None:
        """Waits for queued observational callbacks."""
        await self._callbacks.flush()

    def _capture_state_snapshot(self, dirty: Dict[str, Any]) -> Dict[str, Any]:
        return self._snapshots._capture_state_snapshot(dirty)

    async def _apply_state_snapshot_unvalidated(self, state: Dict[str, Any]) -> None:
        await self._restore._apply_state_snapshot_unvalidated(state)

    async def _apply_state_snapshot(self, state: Dict[str, Any], *, workspace_root: str | None = None) -> None:
        await self._restore._apply_state_snapshot(state, workspace_root=workspace_root)

    def _validate_state_snapshot(self, state: Dict[str, Any]) -> ATTConfig:
        return self._state_validator._validate_state_snapshot(state)

    def _validate_communication_state(self, *args: Any, **kwargs: Any) -> Any:
        return self._communication_validator._validate_communication_state(*args, **kwargs)

    def _normalized_library_links(
        self, state: Dict[str, Any]
    ) -> Dict[str, Dict[str, Dict[str, str]]]:
        return self._state_validator._normalized_library_links(state)

    def _publish_staged_libraries(self, *args: Any, **kwargs: Any) -> Any:
        return self._restore._publish_staged_libraries(*args, **kwargs)

    def _publish_new_staged_libraries(self, *args: Any, **kwargs: Any) -> Any:
        return self._restore._publish_new_staged_libraries(*args, **kwargs)

    def _rollback_published_libraries(self, *args: Any, **kwargs: Any) -> Any:
        return self._restore._rollback_published_libraries(*args, **kwargs)

    def _discard_library_backups(self, *args: Any, **kwargs: Any) -> Any:
        return self._restore._discard_library_backups(*args, **kwargs)
