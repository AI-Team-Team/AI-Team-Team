"""State restore workflow for RestoreTransactionMixin."""

import asyncio
import json
import os
import shutil
import tempfile
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ai_team_team.database.persistence.publication import PublicationJournal

from ...agent import Agent
from ...config import ATTConfig
from ...exceptions import StateRestoreError
from .manifest import prepare_manifest, resolve_manifest
from .runtime import install_runtime


class RestoreTransactionMixin:
    def assert_restore_ready(self):
        """Reject live handoffs before any checkpoint reconciliation or staging."""
        manager = self.manager
        if manager._topology.transition_pending:
            raise StateRestoreError("Cannot restore state while a topology transition is awaiting commit.")
        manager._agent_registry.assert_restore_ready()
        if manager._messaging.read_deliveries:
            raise StateRestoreError("Cannot restore state while a chat read delivery or its receipt cleanup is pending.")
        if manager.supervisor.active_tasks or manager.supervisor.finalizers:
            raise StateRestoreError("Cannot restore state while health-assessment admission or finalization is active.")
        manager._activity.assert_restore_ready()
        manager._executions.assert_restore_ready()
        manager._failover.assert_restore_ready()

        if (
            manager._starting_invocations
            or manager._active_invocations
            or manager._agent_wait_edge_counts
        ):
            raise StateRestoreError(
                "Cannot restore state while agent invocations or synchronous "
                "dependency reservations are active."
            )
        if any(agent._lock is not None and agent._lock.locked() for agent in manager._agents_by_id.values()):
            raise StateRestoreError("Cannot restore state while an agent invocation is active.")
        if manager._active_formation_operations or any(
            lock.locked() for lock in manager._formations._request_locks.values()
        ):
            raise StateRestoreError(
                "Cannot restore state while a team formation operation is active."
            )
        if any(not task.done() for task in manager._formations.tasks):
            raise StateRestoreError("Cannot restore state while detached team-formation work is active.")
        if manager.token_budget.has_active_reservations():
            raise StateRestoreError(
                "Cannot restore state while model token reservations are active."
            )
        if (
            any(not task.done() for task in manager._governance.tasks.values())
            or any(not task.done() for task in manager.broker._approval_tasks.values())
            or manager._governance.lock.locked()
            or manager._migration.lock.locked()
            or manager._inbox._read_lock.locked()
            or manager.broker._transaction_lock.locked()
            or manager.broker._state_lock.locked()
        ):
            raise StateRestoreError("Cannot restore state while a personal governance operation is active.")

    async def _apply_state_snapshot(self, state: Dict[str, Any], *, workspace_root: str | None = None) -> None:
        """Stages, validates, and atomically publishes a restored state."""
        manager = self.manager
        from ..facade import ATTManager

        self.assert_restore_ready()
        try:
            target_config = await asyncio.to_thread(manager._validate_state_snapshot, state)
            if workspace_root is not None:
                target_config.workspace_root = workspace_root
            if target_config.episodic_memory.enabled:
                manager._memory._require_fts5()
            destination = getattr(manager, "_restore_source_path", None) or manager.db_path
            if destination:
                # Recovery events extend the checkpoint's Journal. Never reset
                # their allocator behind facts already committed to this target.
                await manager._persistence.validate_restore_journal(
                    destination, state.get("memory_events", ())
                )
        except StateRestoreError:
            raise
        except Exception as exc:
            raise StateRestoreError(f"Invalid persisted state: {exc}") from exc
        workspace = os.path.realpath(os.path.abspath(target_config.workspace_root))
        managed_root = os.path.join(workspace, ".att_doc_libs")
        if os.path.lexists(managed_root) and os.path.islink(managed_root):
            raise StateRestoreError("The managed DocLib root cannot be a symbolic link.")
        os.makedirs(managed_root, exist_ok=True)
        saved_workspace = Path(json.loads(state["configs"]["att_config"])["workspace_root"]).resolve()
        relocation = None
        if destination and Path(workspace) != saved_workspace:
            relocation = PublicationJournal(managed_root, uuid.uuid4().hex)
            relocation.database_path = str(Path(destination).resolve())
            staging_workspace = str(relocation.restore_staging_root)
        else:
            staging_workspace = tempfile.mkdtemp(prefix=".att-restore-", dir=managed_root)
        relocation_recorded = False
        namespace_settled = False
        previous_journal = getattr(manager, "_publication_journal", None)
        staged = None
        published: List[Tuple[str, Optional[str]]] = []
        staged_closed = False
        publication_gate = False
        committed = False
        manifest = None
        try:
            if relocation is not None:
                await asyncio.to_thread(relocation.reserve_namespace)
                if os.path.lexists(staging_workspace):
                    raise StateRestoreError("Relocation staging is already occupied.")
                await manager._persistence.record_restore_publication_intent(
                    destination, relocation.publication_id, relocation.root,
                )
                relocation_recorded = True
                await asyncio.to_thread(os.mkdir, staging_workspace, 0o700)
            staged_state = await asyncio.to_thread(
                lambda: json.loads(json.dumps({key: value for key, value in state.items() if key != "records"}))
            )
            staged_state["records"] = state.get("records", ())
            staged_config_data = json.loads(staged_state["configs"]["att_config"])
            staged_config_data["workspace_root"] = staging_workspace
            staged_state["configs"]["att_config"] = json.dumps(staged_config_data)
            staged = ATTManager(
                Agent(
                    "__restore_staging_root__",
                    "Restore staging root",
                    llm_client=manager.root_ai.llm_client,
                ),
                ATTConfig(workspace_root=staging_workspace),
                persistence_mode="volatile",
                _restore_mode=True,
            )
            staged.llm_clients = dict(manager.llm_clients)
            staged.generator_handler = manager.generator_handler
            await staged._apply_state_snapshot_unvalidated(staged_state)
            await staged._persistence.close()
            staged_closed = True
            staged.config = target_config
            staged.library_links = manager._normalized_library_links(state.get("links", {}))

            from ai_team_team.tool import get_default_tools

            for team in staged.teams.values():
                team.manager = manager
                team.invalidate_depth_cache(recursive=False)
                if team.team_kind == "ordinary":
                    team.tools = get_default_tools(manager.tools_context, team)
                    team.tools.update(manager.global_tools)
                else:
                    team.tools = {}
            for team in staged.teams.values():
                _ = team.depth

            manager._agent_registry.assert_restore_ready()
            if not manager._resources.blocked:
                manager._resources.begin_publication()
            publication_gate = True
            manifest = await prepare_manifest(manager, staged, managed_root, state, relocation)
            published = await asyncio.to_thread(manager._publish_staged_libraries,
                staged.libraries,
                managed_root,
            )
            # An interrupted process can recover the accepted files from the
            # durable decision. A live installation failure compensates it.
            manifest = await resolve_manifest(manager, manifest, "published")
            staged._records._merge((manifest,))
            settle_previous = install_runtime(
                manager, staged, manifest.values["target_generation"],
                int(state["configs"].get("state_version", "1")),
            )
            committed = True
            settle_previous()
            await asyncio.to_thread(manager._discard_library_backups, published, journal=manager._publication_journal)
            namespace_settled = True
        except BaseException as exc:
            if committed:
                manager._emit_callback("on_system_event", "publication_cleanup_pending", {"publication_id": manifest.values["publication_id"]})
                return
            journal = getattr(manager, "_publication_journal", None)
            if journal is not None and journal is not previous_journal:
                try:
                    if journal.owns_intent:
                        await asyncio.to_thread(journal.mark_rollback)
                        await asyncio.to_thread(journal.rollback)
                        if manifest is not None:
                            await resolve_manifest(manager, manifest, "rolled_back")
                        await asyncio.to_thread(journal.finish)
                    journal.release()
                    manager._publication_journal = previous_journal
                except BaseException as rollback_error:
                    manager._resources._closed = True
                    raise StateRestoreError("Publication rollback failed; managed resources remain fenced.") from rollback_error
            namespace_settled = True
            if isinstance(exc, (StateRestoreError, asyncio.CancelledError)):
                raise
            raise StateRestoreError(f"State restoration failed before commit: {exc}") from exc
        finally:
            journal = getattr(manager, "_publication_journal", None)
            if journal is not None and journal is not previous_journal:
                journal.release()
            elif relocation is not None:
                relocation.release()
            manager._publication_annotations = (), ()
            manager._publication_recovery_delta = {}
            if publication_gate:
                manager._resources.finish_publication()
            if committed:
                manager._emit_callback("on_system_event", "recovery_records_published", {
                    "publication_id": manifest.values["publication_id"],
                    "notification_ids": list(manager._recovery_plan.notification_ids),
                })
            if staged is not None and not staged_closed:
                await asyncio.shield(staged._persistence.close())
            if relocation_recorded and namespace_settled:
                try:
                    await asyncio.to_thread(relocation.discard_restore_staging)
                    await manager._persistence.clear_restore_publication_intent(destination, relocation.publication_id)
                except Exception as error:
                    manager._emit_callback("on_system_event", "publication_cleanup_pending", {
                        "publication_id": relocation.publication_id, "error_type": type(error).__name__,
                    })
            elif relocation is None:
                await asyncio.to_thread(shutil.rmtree, staging_workspace, ignore_errors=True)
