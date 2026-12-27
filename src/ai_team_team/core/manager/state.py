"""Incremental state batching and authoritative persistence commits."""

import asyncio
import contextvars
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, Optional

from ai_team_team.database.persistence import PersistenceCoordinator
from ai_team_team.database.persistence.exports import ExportDrain
from ai_team_team.database.persistence.receipts import settle_commit
from ai_team_team.database.persistence.records import DomainRecord, thaw

from ..exceptions import ATTException, StatePersistenceError, StateRestoreError
from .activity.countdown_state import sampled_cooldown_fields, sampled_fields

if TYPE_CHECKING:
    from ..manager import ATTManager


class StateCoordinator:
    """Owns dirty-state batching and the single-writer persistence queue."""

    def __init__(self, manager: "ATTManager", db_path: Optional[str]) -> None:
        self.manager = manager
        self.persistence = PersistenceCoordinator(db_path)
        self.batch: contextvars.ContextVar[Optional[Dict[str, Any]]] = contextvars.ContextVar(
            f"att_persistence_batch_{id(manager)}", default=None
        )
        self._open_batches: dict[int, Dict[str, Any]] = {}

    @staticmethod
    def _new_dirty_state(full: bool = False, *, provisional: bool = False) -> Dict[str, Any]:
        return {
            "full": full,
            "_provisional": provisional,
            "configs": full,
            "agents": set(),
            "teams": set(),
            "inboxes": set(),
            "agent_inboxes": set(),
            "proposals": set(),
            "formation_requests": set(),
            "formation_invitations": set(),
            "formation_revisions": set(),
            "formation_decisions": set(),
            "formation_drafts": set(),
            "communication_requests": set(),
            "communication_approvals": set(),
            "communication_agreements": set(),
            "peer_messages": set(),
            "governance_cases": set(),
            "migration_requests": set(),
            "memory_events": set(),
            "memory_segments": set(),
            "memory_cards": set(),
            "memory_references": set(),
            "libraries": set(),
            "permissions": set(),
            "links": set(),
            "file_changes": {},
            "deleted_agents": set(),
            "deleted_teams": set(),
            "deleted_libraries": set(),
            "deleted_memory_references": set(),
        }

    @staticmethod
    def _merge_dirty_state(target: Dict[str, Any], source: Dict[str, Any]) -> None:
        target["full"] = target["full"] or source["full"]
        target["configs"] = target["configs"] or source["configs"]
        for key in (
            "agents",
            "teams",
            "inboxes",
            "agent_inboxes",
            "proposals",
            "formation_requests",
            "formation_invitations",
            "formation_revisions",
            "formation_decisions",
            "formation_drafts",
            "libraries",
            "permissions",
            "links",
            "communication_requests",
            "communication_approvals",
            "communication_agreements",
            "peer_messages",
            "governance_cases",
            "migration_requests",
            "memory_events",
            "memory_segments",
            "memory_cards",
            "memory_references",
        ):
            target[key].update(source[key])
        for lib_id, changes in source["file_changes"].items():
            target["file_changes"].setdefault(lib_id, {}).update(changes)
        target["deleted_agents"].update(source["deleted_agents"])
        target["deleted_teams"].update(source["deleted_teams"])
        target["deleted_libraries"].update(source["deleted_libraries"])
        target["deleted_memory_references"].update(
            source["deleted_memory_references"]
        )

    @asynccontextmanager
    async def suppress_auto_save(self):
        """Batches auto-save deltas across nested and concurrent child tasks."""
        manager = self.manager
        with manager._snapshot_lock:
            if manager._closing or manager._restore_in_progress:
                raise RuntimeError("ATTManager is closing or restoring and rejects new save batches.")
            batch = self._active_batch()
            token = None
            if batch is None:
                batch = manager._new_dirty_state()
                batch["_autosave_generation"] = manager._resources.generation
                self._open_batches[id(batch)] = batch
                token = self.batch.set(batch)
        try:
            yield
        finally:
            if token is not None:
                self.batch.reset(token)
                with manager._snapshot_lock:
                    if self._open_batches.pop(id(batch), None) is batch:
                        self._submit_batch(batch)

    def _active_batch(self):
        batch = self.batch.get()
        if batch is not None and "_autosave_generation" in batch:
            if (self._open_batches.get(id(batch)) is not batch
                    or batch["_autosave_generation"] != self.manager._resources.generation
                    or self.manager._restore_in_progress):
                return None
        return batch

    def assert_restore_ready(self):
        if any(self._dirty_state_has_changes(batch) for batch in self._open_batches.values()):
            raise StateRestoreError("Cannot restore with unsubmitted changes in an open auto-save batch.")

    def drain_auto_save_batches(self):
        """Settle accepted changes without waiting for their callers to exit."""
        with self.manager._snapshot_lock:
            dirty = self._new_dirty_state()
            for batch in self._open_batches.values():
                self._merge_dirty_state(dirty, batch)
            self._open_batches.clear()
            self._submit_batch(dirty)

    def _submit_batch(self, dirty):
        if not self.manager.db_path or not self._dirty_state_has_changes(dirty):
            return
        # A batch marks paths dirty at mutation time. A later write to the
        # same path can already be queued by the time this batch is submitted.
        for lib_id, changes in dirty["file_changes"].items():
            files = self.manager._library_files.get(lib_id, {})
            for path in changes:
                changes[path] = files.get(path)
        self.manager._submit_dirty_state(dirty)

    @staticmethod
    def _dirty_state_has_changes(dirty: Dict[str, Any]) -> bool:
        return bool(
            dirty["full"]
            or dirty["configs"]
            or dirty["communication_requests"]
            or dirty["communication_approvals"]
            or dirty["communication_agreements"]
            or dirty["peer_messages"]
            or dirty["governance_cases"]
            or dirty["migration_requests"]
            or dirty["memory_events"]
            or dirty["memory_segments"]
            or dirty["memory_cards"]
            or dirty["memory_references"]
            or dirty["agents"]
            or dirty["teams"]
            or dirty["inboxes"]
            or dirty["agent_inboxes"]
            or dirty["proposals"]
            or dirty["formation_requests"]
            or dirty["formation_invitations"]
            or dirty["formation_revisions"]
            or dirty["formation_decisions"]
            or dirty["formation_drafts"]
            or dirty["libraries"]
            or dirty["permissions"]
            or dirty["links"]
            or dirty["file_changes"]
            or dirty["deleted_agents"]
            or dirty["deleted_teams"]
            or dirty["deleted_libraries"]
            or dirty["deleted_memory_references"]
        )

    def _auto_save(
        self,
        *,
        configs: bool = False,
        agents: Optional[set[str]] = None,
        teams: Optional[set[str]] = None,
        inboxes: Optional[set[str]] = None,
        agent_inboxes: Optional[set[str]] = None,
        proposals: Optional[set[str]] = None,
        formation_requests: Optional[set[str]] = None,
        formation_invitations: Optional[set[str]] = None,
        formation_revisions: Optional[set[str]] = None,
        formation_decisions: Optional[set[str]] = None,
        formation_drafts: Optional[set[str]] = None,
        communication_requests: Optional[set[str]] = None,
        communication_approvals: Optional[set[str]] = None,
        communication_agreements: Optional[set[str]] = None,
        peer_messages: Optional[set[str]] = None,
        governance_cases: Optional[set[str]] = None,
        migration_requests: Optional[set[str]] = None,
        memory_events: Optional[set[str]] = None,
        memory_segments: Optional[set[str]] = None,
        memory_cards: Optional[set[str]] = None,
        memory_references: Optional[set[str]] = None,
        libraries: Optional[set[str]] = None,
        permissions: Optional[set[str]] = None,
        links: Optional[set[str]] = None,
        file_changes: Optional[Dict[str, Dict[str, Optional[str]]]] = None,
        full: bool = False,
        deleted_agents: Optional[set[str]] = None,
        deleted_teams: Optional[set[str]] = None,
        deleted_libraries: Optional[set[str]] = None,
        deleted_memory_references: Optional[set[str]] = None,
    ) -> None:
        """Records an immutable incremental state delta for the single writer."""
        dirty = self.manager._new_dirty_state(full=full)
        dirty["configs"] = configs or full
        dirty["agents"].update(agents or set())
        dirty["teams"].update(teams or set())
        dirty["inboxes"].update(inboxes or set())
        dirty["agent_inboxes"].update(agent_inboxes or set())
        dirty["proposals"].update(proposals or set())
        dirty["formation_requests"].update(formation_requests or set())
        dirty["formation_invitations"].update(formation_invitations or set())
        dirty["formation_revisions"].update(formation_revisions or set())
        dirty["formation_decisions"].update(formation_decisions or set())
        dirty["formation_drafts"].update(formation_drafts or set())
        dirty["communication_requests"].update(communication_requests or set())
        dirty["communication_approvals"].update(communication_approvals or set())
        dirty["communication_agreements"].update(communication_agreements or set())
        dirty["peer_messages"].update(peer_messages or set())
        dirty["governance_cases"].update(governance_cases or set())
        dirty["migration_requests"].update(migration_requests or set())
        dirty["memory_events"].update(memory_events or set())
        dirty["memory_segments"].update(memory_segments or set())
        dirty["memory_cards"].update(memory_cards or set())
        dirty["memory_references"].update(memory_references or set())
        dirty["libraries"].update(libraries or set())
        dirty["permissions"].update(permissions or set())
        dirty["links"].update(links or set())
        dirty["deleted_agents"].update(deleted_agents or set())
        dirty["deleted_teams"].update(deleted_teams or set())
        dirty["deleted_libraries"].update(deleted_libraries or set())
        dirty["deleted_memory_references"].update(
            deleted_memory_references or set()
        )
        for lib_id, changes in (file_changes or {}).items():
            dirty["file_changes"].setdefault(lib_id, {}).update(changes)

        if not self.manager._dirty_state_has_changes(dirty):
            return
        with self.manager._snapshot_lock:
            batch = self._active_batch()
            if self.manager.db_path:
                self.manager._state_version += 1
            elif batch is None or not batch.get("_provisional", False):
                self._capture_volatile_relationships(dirty["teams"], full=dirty["full"])
            if batch is not None:
                self.manager._merge_dirty_state(batch, dirty)
            elif self.manager.db_path:
                self.manager._submit_dirty_state(dirty)

    def _capture_volatile_relationships(self, team_ids: set[str], *, full: bool = False) -> None:
        """Keep relationship history without making it depend on disk writes.

        Accepted mutations are captured even inside ordinary save suppression,
        so a leave followed by a rejoin cannot collapse into an unchanged pair.
        Provisional transactions defer capture until their authoritative commit;
        temporary audit teams never enter ordinary relationship history.
        """
        manager = self.manager
        with manager._snapshot_lock:
            identifiers = set(manager.teams) if full else team_ids
            identifiers = {identifier for identifier in identifiers
                           if identifier in manager.teams and manager.teams[identifier].team_kind == "ordinary"
                           and not getattr(manager.teams[identifier], "_publication_pending", False)}
            if identifiers:
                manager._state_version += 1
                manager._records.capture_memberships(identifiers)

    async def _commit_dirty_state(self, dirty: Dict[str, Any], *, operation_id=None, authority_check=None) -> None:
        """Commits one authoritative domain delta and propagates write errors."""
        self.manager._resources.check_authority()
        dirty = self.manager._formations.commit_dirty(dirty)
        if self.manager._formations.current_candidate() is not None and operation_id is None:
            import uuid
            operation_id = f"FORMATION-{uuid.uuid4().hex}"
        if not self.manager._dirty_state_has_changes(dirty):
            return
        staged_creation = any(
            getattr(self.manager.teams.get(team_id), "_publication_pending", False)
            for team_id in dirty["teams"]
        )
        if dirty["agent_inboxes"] or staged_creation:
            await self.manager._activity.commit_inbox_delta(dirty, operation_id=operation_id, authority_check=authority_check)
            return
        if operation_id is not None or authority_check is not None:
            await self.manager._records.commit((), dirty=dirty, operation_id=operation_id, authority_check=authority_check)
            return
        if not self.manager.db_path:
            self._capture_volatile_relationships(dirty["teams"], full=dirty["full"])
            return
        with self.manager._snapshot_lock:
            self.manager._state_version += 1
            snapshot = self.manager._capture_state_snapshot(dirty)
            future = self.manager._persistence.submit(self.manager.db_path, snapshot)
        try:
            await settle_commit(asyncio.wrap_future(future))
        except ATTException:
            raise
        except Exception as exc:
            raise StatePersistenceError(
                "The authoritative state delta could not be committed."
            ) from exc

    def _submit_dirty_state(self, dirty: Dict[str, Any]) -> None:
        with self.manager._snapshot_lock:
            deletion = self.manager._agent_registry.deletion
            if deletion is not None:
                dirty = deletion.defer_autosave(dirty)
                if not self._dirty_state_has_changes(dirty):
                    return
            try:
                self.manager._state_version += 1
                snapshot = self.manager._capture_state_snapshot(dirty)
                snapshot["_operations"] = ()
            except Exception as exc:
                snapshot = {"_capture_error": exc}
            self.manager._persistence.submit(self.manager.db_path, snapshot)

    async def save_state(self, path: Optional[str] = None, full: bool = True) -> None:
        """Persists state asynchronously and waits for the write to commit."""
        self._check_save_admission()
        manager = self.manager
        generation = manager._resources.generation
        primary_path = manager.db_path
        target_path = path or primary_path
        if not target_path:
            return
        target_path = str(Path(target_path).resolve())
        exporting = primary_path is None or target_path != str(Path(primary_path).resolve())
        if not exporting:
            with manager._activity.countdown_handoff():
                await manager._activity.sample_countdowns()
                await manager._migration.sample_cooldowns()
            await manager.flush_state()
        dirty = manager._new_dirty_state(full=full)
        if not full:
            dirty["configs"] = True
        while True:
            async with manager._runtime_gate:
                # Preparatory awaits can outlive the original admission.
                self._check_save_admission(generation)
                with manager._snapshot_lock:
                    manager._state_version += 1
                    snapshot = manager._capture_state_snapshot(dirty)
                    if exporting:
                        self._sample_export_countdowns(snapshot)
                        future = self.persistence.submit_export(target_path, snapshot)
                    else:
                        future = self.persistence.submit(target_path, snapshot)
            if not isinstance(future, ExportDrain):
                break
            # No export was accepted. Let the owner release the lease, then
            # repeat admission and capture the current consistent projection.
            del snapshot
            await asyncio.shield(asyncio.wrap_future(future.idle))
        await settle_commit(asyncio.wrap_future(future))

    def _sample_export_countdowns(self, snapshot):
        """Capture current remainders for the copy without sampling the primary writer."""
        activity = self.manager._activity
        now = activity.clock.monotonic()
        wall_time = activity.clock.wall_time()
        sleep_deadlines = {
            session.sleep_id: session.sleep_deadline for session in activity.sessions.values()
            if session.intent == "sleep" and session.sleep_id is not None and session.sleep_deadline is not None
        }
        rows = []
        for row in snapshot.get("records", ()):
            values = row.values
            remaining = None
            fields = None
            if row.table_name == "sleep_plans" and values["sleep_id"] in sleep_deadlines:
                remaining = max(0.0, sleep_deadlines[values["sleep_id"]] - now)
            elif row.table_name == "tool_cooldowns" and activity.countdown_running(row):
                fields = sampled_cooldown_fields(row, activity.cooldown_remaining(row), wall_time)
            elif (row.table_name == "notification_suppression" and values["status"] == "active"
                    and not values["permanent"] and activity.countdown_running(row)):
                remaining = activity.suppression_remaining(row)
            elif row.table_name == "team_position_cooldowns" and values["accounting_mode"] == "remaining":
                remaining = self.manager._migration.remaining_cooldown(values["team_id"])
            if remaining is not None:
                fields = sampled_fields(row, remaining, wall_time)
            if fields is not None:
                row = DomainRecord.capture(row.table_name, {**thaw(values), **fields})
            rows.append(row)
        snapshot["records"] = tuple(rows)

    def _check_save_admission(self, generation: int | None = None) -> None:
        self.manager._resources.check_authority()
        if self.manager._closing:
            raise RuntimeError("ATTManager is closing and cannot accept saves.")
        if self.manager._restore_in_progress:
            raise RuntimeError("ATTManager is restoring state and cannot accept saves.")
        if generation is not None and generation != self.manager._resources.generation:
            raise RuntimeError("The save belongs to a replaced runtime generation.")

    async def flush_state(self) -> None:
        """Waits until every queued state delta has committed."""
        await self.manager._persistence.flush()
