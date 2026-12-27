"""Asynchronous single-writer coordination and delta coalescing."""

import asyncio
import threading
import uuid
from collections import Counter
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack
from functools import partial
from pathlib import Path
from typing import Any, Dict, Optional, cast

from ai_team_team.core.exceptions import DatabaseOwnershipError, StatePersistenceError, StateRestoreError

from .exports import CheckpointExporter, ExportDrain
from .lease import WriterLease
from .store import DatabaseStore
from .records import merge_records
from .receipts import CommitReceipt, settle_commit


class PersistenceCoordinator:
    """Runs one write and coalesces all later deltas into one pending write."""

    def __init__(self, db_path: Optional[str] = None):
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="att-state-writer")
        self._stores: Dict[str, DatabaseStore] = {}
        self._leases: Dict[str, WriterLease] = {}
        self._store_calls: Counter[str] = Counter()
        self._releasing_paths: set[str] = set()
        self._active_task: Optional[Future[Any]] = None
        self._active_path: Optional[str] = None
        self._active_completion: Optional[Future[Any]] = None
        self._pending_path: Optional[str] = None
        self._pending_snapshot: Optional[Dict[str, Any]] = None
        self._pending_completion: Optional[Future[Any]] = None
        self._error: Optional[BaseException] = None
        self._lock = threading.RLock()
        self._closed = False
        self._prepared_paths = set()
        self._acceptance_clocks = {}
        self._exports = CheckpointExporter(self._merge_snapshots)
        if db_path:
            try:
                self.claim(db_path)
            except Exception:
                self._executor.shutdown(wait=False)
                raise

    def claim(self, db_path: str) -> bool:
        """Acquire an exclusive lease and report whether this call acquired it."""
        resolved = str(Path(db_path).resolve())
        with self._lock:
            if self._closed:
                raise RuntimeError("Persistence coordinator is closed.")
            if resolved in self._releasing_paths:
                raise DatabaseOwnershipError("This checkpoint's writer lease is being released.")
            if resolved not in self._leases:
                if self._exports.idle_future(resolved) is not None:
                    raise DatabaseOwnershipError("This checkpoint has an active export writer.")
                lease = WriterLease(resolved)
                try:
                    DatabaseStore._preflight_schema(resolved)
                except BaseException:
                    lease.close()
                    raise
                self._leases[resolved] = lease
                return True
            return False

    def _using_store(self, path):
        return path in (self._active_path, self._pending_path) or path in self._store_calls

    async def release_checkpoint(self, db_path: str) -> None:
        """Fence new submissions and dispose a checkpoint after accepted work."""
        path = str(Path(db_path).resolve())
        with self._lock:
            if path not in self._leases:
                return
            if path in self._releasing_paths:
                raise DatabaseOwnershipError("This checkpoint's writer lease is being released.")
            self._releasing_paths.add(path)
            writes = tuple(completion for destination, completion in (
                (self._active_path, self._active_completion),
                (self._pending_path, self._pending_completion),
            ) if destination == path and completion is not None)

        def dispose():
            try:
                try:
                    store = self._stores.get(path)
                    if store is not None:
                        store.close()
                finally:
                    self._leases[path].close()
            finally:
                with self._lock:
                    self._leases.pop(path)
                    self._stores.pop(path, None)
                    self._prepared_paths.discard(path)
                    self._releasing_paths.remove(path)

        async def drain_and_dispose():
            if writes:
                # The pending delta is submitted by the active write's
                # completion. Store calls are already queued on this executor.
                await asyncio.gather(*(asyncio.wrap_future(write) for write in writes), return_exceptions=True)
            await asyncio.wrap_future(self._executor.submit(dispose))

        await settle_commit(asyncio.create_task(drain_and_dispose()))

    async def _store_call(self, db_path, function, *args, wait_pending=True):
        if wait_pending:
            await self.flush()
        path = str(Path(db_path).resolve())
        with self._lock:
            self.claim(path)
            future = self._executor.submit(self._call_on_writer, path, function, args)
            self._store_calls[path] += 1
        # Connection preparation and reads can outlive cancellation of an
        # observer. Keep their lease pinned until the worker has left the store.
        return await settle_commit(asyncio.wrap_future(future))

    def _call_on_writer(self, path, function, args):
        try:
            return function(path, *args)
        finally:
            with self._lock:
                self._store_calls[path] -= 1
                if not self._store_calls[path]:
                    del self._store_calls[path]

    async def prepare_runtime(self, db_path):
        """Reconcile crash-left publication before any external mutation is admitted."""
        await self.wait_for_export(db_path)
        await self._store_call(db_path, self._prepare)

    def _prepare(self, db_path):
        resolved = str(Path(db_path).resolve())
        if resolved not in self._prepared_paths:
            from .store.reconciliation import reconcile_publication
            reconcile_publication(self._store(resolved))
            self._prepared_paths.add(resolved)

    @staticmethod
    def _with_receipt(snapshot):
        snapshot = dict(snapshot)
        if "_operations" not in snapshot and "_capture_error" not in snapshot:
            snapshot["_operations"] = (CommitReceipt(
                uuid.uuid4().hex, max(1, snapshot.get("state_version", 1)), "durable",
                tuple(record.receipt_key for record in snapshot.get("records", ())),
            ),)
        return snapshot

    def submit_export(self, db_path: str, snapshot: Dict[str, Any]) -> Future[Any] | ExportDrain:
        """Queue an export without occupying the authoritative writer's slots."""
        path = str(Path(db_path).resolve())
        with self._lock:
            if self._closed:
                raise RuntimeError("Persistence coordinator is closed.")
            if self._using_store(path) or path in self._releasing_paths:
                raise DatabaseOwnershipError("The export target is still in use by the state writer.")
            lease = self._leases.get(path)
            store = self._stores.get(path)
            exported = self._with_receipt({**snapshot, "_checkpoint_export": True})
            completion = self._exports.submit(path, exported, lease=lease, store=store)
            if isinstance(completion, ExportDrain):
                return completion
            self._leases.pop(path, None)
            self._stores.pop(path, None)
            self._prepared_paths.discard(path)
            return completion

    async def wait_for_export(self, db_path: str) -> None:
        idle = self._exports.idle_future(str(Path(db_path).resolve()))
        if idle is not None:
            await asyncio.shield(asyncio.wrap_future(idle))

    def submit(self, db_path: str, snapshot: Dict[str, Any], *, acceptance_clock=None) -> Future[Any]:
        snapshot = self._with_receipt(snapshot)
        with self._lock:
            if self._closed:
                raise RuntimeError("Persistence coordinator is closed.")
            self.claim(db_path)
            bindings = tuple(snapshot.get("_acceptance_times", ()))
            owners = {binding.operation_id for binding in bindings}
            if len(owners) != len(bindings) or owners.intersection(self._acceptance_clocks):
                raise ValueError("A timed operation already owns its acceptance clock.")
            if snapshot.get("_acceptance_times"):
                if acceptance_clock is None:
                    raise ValueError("Timed publication requires its registered runtime clock.")
                from .acceptance_time import AcceptanceClockSource
                source = AcceptanceClockSource(asyncio.get_running_loop(), acceptance_clock)
                for binding in snapshot["_acceptance_times"]:
                    self._acceptance_clocks[binding.operation_id] = source
            resolved = str(Path(db_path).resolve())
            try:
                if self._active_task is None:
                    completion: Future[Any] = Future()
                    self._start_locked(resolved, snapshot, completion)
                    return completion
                if self._pending_snapshot is None:
                    self._pending_path = resolved
                    self._pending_snapshot = snapshot
                    self._pending_completion = Future()
                else:
                    if self._pending_path != resolved:
                        raise RuntimeError("Cannot queue deltas for different databases before flush.")
                    self._pending_snapshot = self._merge_snapshots(self._pending_snapshot, snapshot)
                return cast(Future[Any], self._pending_completion)
            except BaseException:
                for owner in owners:
                    self._acceptance_clocks.pop(owner, None)
                raise

    async def read(self, db_path: str, *, reconcile: bool = True) -> Dict[str, Any]:
        await self.wait_for_export(db_path)
        return await self._store_call(db_path, self._read, reconcile)

    async def read_for_relocation(self, db_path: str, workspace_root: str) -> Dict[str, Any]:
        """Recover the checkpoint and any publication in its explicit destination."""
        return await self._store_call(db_path, self._read_relocated, workspace_root)

    def _read_relocated(self, db_path, workspace_root):
        from .store.reconciliation import reconcile_publication

        store = self._store(db_path)
        reconcile_publication(store, workspace_root=workspace_root)
        return store.read(reconcile=False)

    async def record_agent_deletion_intent(self, db_path, publication_id, agent_id, root):
        from .store.reconciliation import record_agent_deletion_intent

        await self._store_call(db_path, lambda path: record_agent_deletion_intent(
            self._store(path), publication_id, agent_id, root,
        ), wait_pending=False)

    async def clear_agent_deletion_intent(self, db_path, publication_id):
        from .store.reconciliation import clear_agent_deletion_intent

        await self._store_call(db_path, lambda path: clear_agent_deletion_intent(
            self._store(path), publication_id,
        ), wait_pending=False)

    async def record_restore_publication_intent(self, db_path, publication_id, root):
        from .store.reconciliation import record_restore_publication_intent

        await self._store_call(db_path, lambda path: record_restore_publication_intent(
            self._store(path), publication_id, root,
        ), wait_pending=False)

    async def clear_restore_publication_intent(self, db_path, publication_id):
        from .store.reconciliation import clear_restore_publication_intent

        await self._store_call(db_path, lambda path: clear_restore_publication_intent(
            self._store(path), publication_id,
        ), wait_pending=False)

    async def receipt(self, db_path: str, operation_id: str, *, wait_pending: bool = True):
        """Look up an accepted operation after its caller lost the response."""
        def read(path):
            from .store.records import read_receipt
            with self._store(path).session_factory() as session:
                return read_receipt(session, operation_id)
        return await self._store_call(db_path, read, wait_pending=wait_pending)

    async def validate_restore_journal(self, db_path: str, events) -> None:
        """Read after accepted writes without poisoning the writer on rejection."""
        await self._store_call(db_path, self._validate_restore_journal, tuple(events))

    def _validate_restore_journal(self, db_path: str, events) -> None:
        resolved = str(Path(db_path).resolve())
        if DatabaseStore._preflight_schema(resolved):
            return  # An absent or empty target has no committed Journal.
        self._store(resolved).validate_restore_journal(events)

    async def capture_recovery_images(self, db_path, delta):
        """Read exact pre-publication values on the existing single writer."""
        from .store.recovery_images import capture_images
        return await self._store_call(db_path, lambda path: capture_images(self._store(path), delta))

    async def search_memory_card_ids(
        self, db_path: str, agent_id: str, query: str, limit: int
    ) -> list[str]:
        """Flushes accepted deltas and executes an owner-scoped FTS query."""
        return await self._store_call(db_path, self._search_memory_card_ids, agent_id, query, limit)

    async def flush(self) -> None:
        while True:
            with self._lock:
                futures = tuple(
                    future
                    for future in (
                        self._active_completion,
                        self._pending_completion,
                    )
                    if future is not None
                )
            if not futures:
                break
            await asyncio.gather(
                *(asyncio.shield(asyncio.wrap_future(future)) for future in futures),
                return_exceptions=True,
            )
        with self._lock:
            error = self._error
        if error is not None:
            raise error

    async def close(self) -> None:
        if self._closed:
            return
        flush_error: Optional[Exception] = None
        try:
            await self.flush()
        except Exception as exc:
            flush_error = exc
        self._closed = True
        loop = asyncio.get_running_loop()

        def close_all() -> None:
            # Already accepted reads/preparation may still create or use a
            # store. Finish those workers before disposing every engine.
            self._executor.shutdown(wait=True)
            with ExitStack() as resources:
                for lease in self._leases.values():
                    resources.callback(lease.close)
                for store in self._stores.values():
                    resources.callback(store.close)

        try:
            await self._exports.close()
        finally:
            await loop.run_in_executor(None, close_all)
        if flush_error is not None:
            raise flush_error

    def _store(self, db_path: str) -> DatabaseStore:
        resolved = str(Path(db_path).resolve())
        with self._lock:
            store = self._stores.get(resolved)
            if store is None:
                store = DatabaseStore(resolved)
                self._stores[resolved] = store
            return store

    def _write(self, db_path: str, snapshot: Dict[str, Any]):
        try:
            capture_error = snapshot.get("_capture_error")
            if capture_error is not None:
                raise capture_error
            if not snapshot.get("_publication_operation"):
                self._prepare(db_path)
            if snapshot.get("_acceptance_times"):
                return self._store(db_path).write(snapshot, acceptance_reader=self._acceptance_time)
            return self._store(db_path).write(snapshot)
        finally:
            with self._lock:
                for binding in snapshot.get("_acceptance_times", ()):
                    self._acceptance_clocks.pop(binding.operation_id, None)

    def _acceptance_time(self, operation_id):
        with self._lock:
            source = self._acceptance_clocks[operation_id]
        return source.read()

    def _read(self, db_path: str, reconcile: bool = True) -> Dict[str, Any]:
        # A reader must never initialize or repair an empty source checkpoint.
        # Writable initialization remains exclusively on the write path.
        if DatabaseStore._preflight_schema(str(Path(db_path).resolve())):
            raise StateRestoreError("An empty database is not a restorable ATT checkpoint; it was not modified.")
        return self._store(db_path).read(reconcile=reconcile)

    def _search_memory_card_ids(
        self, db_path: str, agent_id: str, query: str, limit: int
    ) -> list[str]:
        return self._store(db_path).search_memory_card_ids(agent_id, query, limit)

    def _start_locked(
        self,
        db_path: str,
        snapshot: Dict[str, Any],
        completion: Future[Any],
    ) -> None:
        task = self._executor.submit(self._write, db_path, snapshot)
        self._active_path = db_path
        self._active_completion = completion
        self._active_task = task
        # A restore observes each publication write and handles compensation.
        # Its failure belongs to that restore, while background writes need a
        # sticky error for the next save, flush, or close to observe.
        task.add_done_callback(partial(self._finish_active, report_on_flush=not snapshot.get("_publication_operation")))

    def _finish_active(self, task: Future[Any], *, report_on_flush: bool) -> None:
        exception = task.exception()
        with self._lock:
            completion = self._active_completion
            if exception is None:
                if completion is not None and not completion.done():
                    completion.set_result(task.result())
            else:
                if report_on_flush and self._error is None:
                    self._error = exception
                if completion is not None and not completion.done():
                    completion.set_exception(exception)

            self._active_task = None
            self._active_path = None
            self._active_completion = None
            if self._pending_snapshot is not None:
                path = cast(str, self._pending_path)
                snapshot = self._pending_snapshot
                pending_completion = cast(Future[Any], self._pending_completion)
                self._pending_path = None
                self._pending_snapshot = None
                self._pending_completion = None
                self._start_locked(path, snapshot, pending_completion)

    @staticmethod
    def _merge_agent_inboxes(earlier, later):
        """Pending inbox snapshots can contain different accepted arrivals."""
        merged = dict(earlier)
        for owner, inbox in later.items():
            if owner not in merged:
                merged[owner] = inbox
                continue
            messages = {message["message_id"]: message for message in merged[owner]["messages"]}
            for message in inbox["messages"]:
                message_id = message["message_id"]
                previous = messages.get(message_id)
                if previous is None:
                    messages[message_id] = message
                    continue
                if any(previous.get(key) != message.get(key) for key in ("agent_id", "message_type", "payload", "created_at")):
                    raise StatePersistenceError("A personal mail identity cannot be rewritten.")
                if previous.get("read_at") is None and message.get("read_at") is not None:
                    messages[message_id] = message
            merged[owner] = {**inbox, "messages": tuple(messages.values())}
        return merged

    @staticmethod
    def _merge_snapshots(earlier: Dict[str, Any], later: Dict[str, Any]) -> Dict[str, Any]:
        """Coalesce immutable deltas in state-version order, not arrival order."""
        if earlier.get("_publication_operation") or later.get("_publication_operation"):
            raise RuntimeError("A publication decision cannot coalesce with another authority operation.")
        acceptance_times = tuple(earlier.get("_acceptance_times", ())) + tuple(later.get("_acceptance_times", ()))
        if later.get("_capture_error") is not None:
            return {**later, "_acceptance_times": acceptance_times}
        if earlier.get("_capture_error") is not None:
            return {**earlier, "_acceptance_times": acceptance_times}
        if earlier.get("state_version", 1) > later.get("state_version", 1):
            earlier, later = later, earlier
        library_metadata = dict(earlier.get("_library_metadata", {}))
        for lib_id, metadata in later.get("_library_metadata", {}).items():
            if lib_id in library_metadata and library_metadata[lib_id] != metadata:
                raise StatePersistenceError("Conflicting library metadata acknowledgements cannot share a write.")
            library_metadata[lib_id] = metadata
        read_compensations = tuple(earlier.get("_read_compensations", ())) + tuple(later.get("_read_compensations", ()))
        if later.get("full"):
            merged = dict(later)
            if library_metadata:
                merged["_library_metadata"] = library_metadata
            merged["_acceptance_times"] = acceptance_times
            merged["records"] = merge_records(earlier.get("records", ()), later.get("records", ()), read_compensations=read_compensations)
            merged["_read_compensations"] = read_compensations
            merged["_operations"] = tuple(earlier.get("_operations", ())) + tuple(later.get("_operations", ()))
            for key in ("deleted_agents", "deleted_teams", "deleted_libraries", "deleted_memory_references"):
                merged[key] = tuple(set(earlier.get(key, ())) | set(later.get(key, ())))
            return merged
        merged = dict(earlier)
        if library_metadata:
            merged["_library_metadata"] = library_metadata
        merged["_acceptance_times"] = acceptance_times
        merged["full"] = bool(earlier.get("full"))
        merged["state_version"] = max(later.get("state_version", 1), earlier.get("state_version", 1))
        merged["records"] = merge_records(earlier.get("records", ()), later.get("records", ()), read_compensations=read_compensations)
        merged["_read_compensations"] = read_compensations
        merged["_operations"] = tuple(earlier.get("_operations", ())) + tuple(later.get("_operations", ()))
        merged["episodic_memory_enabled"] = later.get(
            "episodic_memory_enabled",
            earlier.get("episodic_memory_enabled", False),
        )
        if later.get("configs") is not None:
            merged["configs"] = later["configs"]
        for key, identity in (
            ("agents", "agent_id"),
            ("teams", "team_id"),
            ("libraries", "lib_id"),
            ("communication_requests", "request_id"),
            ("communication_agreements", "agreement_id"),
            ("peer_messages", "message_id"),
            ("formation_requests", "request_id"),
            ("formation_revisions", "revision_id"),
            ("formation_decisions", "decision_id"),
            ("formation_drafts", "draft_id"),
            ("governance_cases", "case_id"),
            ("migration_requests", "request_id"),
            ("agent_inbox_dependencies", "message_id"),
            ("memory_events", "event_id"),
            ("memory_segments", "segment_id"),
            ("memory_cards", "memory_id"),
            ("memory_references", "reference_id"),
        ):
            records = {record[identity]: record for record in earlier.get(key, [])}
            for record in later.get(key, []):
                previous = records.get(record[identity])
                previous_version = previous.get("state_version", earlier.get("state_version", 1)) if previous else 0
                if previous is None or record.get("state_version", later.get("state_version", 1)) >= previous_version:
                    records[record[identity]] = record
            merged[key] = list(records.values())

        for dependency_key, authoritative_key, identity in (
            ("agent_dependencies", "agents", "agent_id"),
            ("team_dependencies", "teams", "team_id"),
            ("library_dependencies", "libraries", "lib_id"),
        ):
            dependencies = {record[identity]: record for record in earlier.get(dependency_key, [])}
            dependencies.update(
                {record[identity]: record for record in later.get(dependency_key, [])}
            )
            authoritative_ids = {record[identity] for record in merged.get(authoritative_key, [])}
            merged[dependency_key] = [
                record
                for record_id, record in dependencies.items()
                if record_id not in authoritative_ids
            ]

        # Approval deltas always contain the complete Approval and ballot set
        # for each affected request. Replace that request as a unit so a retry
        # with no valid ballots can clear an earlier ballot set while writes
        # are being coalesced.
        replaced_approval_requests = {
            record["request_id"] for record in later.get("communication_approvals", [])
        }
        for key in (
            "communication_approvals",
            "communication_ballots",
        ):
            approval_records = [
                record
                for record in earlier.get(key, [])
                if record["request_id"] not in replaced_approval_requests
            ]
            approval_records.extend(later.get(key, []))
            merged[key] = approval_records

        replaced_formation_requests = set(
            later.get("formation_invitation_request_ids", ())
        )
        replaced_formation_requests.update(
            record["request_id"] for record in later.get("formation_invitations", [])
        )
        formation_invitations = [
            record
            for record in earlier.get("formation_invitations", [])
            if record["request_id"] not in replaced_formation_requests
        ]
        formation_invitations.extend(later.get("formation_invitations", []))
        merged["formation_invitations"] = formation_invitations
        merged["formation_invitation_request_ids"] = tuple(
            set(earlier.get("formation_invitation_request_ids", ()))
            | replaced_formation_requests
        )

        for key in ("inboxes", "proposals", "permissions", "links"):
            records = dict(earlier.get(key, {}))
            records.update(later.get(key, {}))
            merged[key] = records
        merged["agent_inboxes"] = PersistenceCoordinator._merge_agent_inboxes(
            earlier.get("agent_inboxes", {}), later.get("agent_inboxes", {}),
        )

        file_changes = {
            lib_id: dict(changes) for lib_id, changes in earlier.get("file_changes", {}).items()
        }
        for lib_id, changes in later.get("file_changes", {}).items():
            file_changes.setdefault(lib_id, {}).update(changes)
        merged["file_changes"] = file_changes
        merged["deleted_agents"] = list(
            set(earlier.get("deleted_agents", ())) | set(later.get("deleted_agents", ()))
        )
        merged["deleted_teams"] = list(
            set(earlier.get("deleted_teams", ())) | set(later.get("deleted_teams", ()))
        )
        merged["deleted_libraries"] = list(
            set(earlier.get("deleted_libraries", ())) | set(later.get("deleted_libraries", ()))
        )
        merged["deleted_memory_references"] = list(
            set(earlier.get("deleted_memory_references", ()))
            | set(later.get("deleted_memory_references", ()))
        )
        deleted_agents = set(merged["deleted_agents"])
        deleted_teams = set(merged["deleted_teams"])
        deleted_libraries = set(merged["deleted_libraries"])
        merged["teams"] = [
            record for record in merged.get("teams", [])
            if record["team_id"] not in deleted_teams
        ]
        merged["agents"] = [
            record
            for record in merged.get("agents", [])
            if record["agent_id"] not in deleted_agents
        ]
        merged["libraries"] = [
            record
            for record in merged.get("libraries", [])
            if record["lib_id"] not in deleted_libraries
        ]
        merged["agent_dependencies"] = [
            record
            for record in merged.get("agent_dependencies", [])
            if record["agent_id"] not in deleted_agents
        ]
        merged["team_dependencies"] = [
            record
            for record in merged.get("team_dependencies", [])
            if record["team_id"] not in deleted_teams
        ]
        merged["agent_inboxes"] = {
            agent_id: inbox
            for agent_id, inbox in merged.get("agent_inboxes", {}).items()
            if agent_id not in deleted_agents
        }
        merged["agent_inbox_dependencies"] = [record for record in merged.get("agent_inbox_dependencies", ())
            if record["agent_id"] not in deleted_agents]
        for key in ("inboxes", "proposals"):
            merged[key] = {
                team_id: value
                for team_id, value in merged.get(key, {}).items()
                if team_id not in deleted_teams
            }
        for key in (
            "memory_segments",
            "memory_cards",
            "memory_references",
        ):
            merged[key] = [
                record
                for record in merged.get(key, [])
                if record["agent_id"] not in deleted_agents
            ]
        merged["library_dependencies"] = [
            record
            for record in merged.get("library_dependencies", [])
            if record["lib_id"] not in deleted_libraries
        ]
        deleted_references = set(merged["deleted_memory_references"])
        merged["memory_references"] = [
            record
            for record in merged.get("memory_references", [])
            if record["reference_id"] not in deleted_references
        ]
        for key in ("permissions", "links", "file_changes"):
            merged[key] = {
                lib_id: value
                for lib_id, value in merged.get(key, {}).items()
                if lib_id not in deleted_libraries
            }
        return merged
