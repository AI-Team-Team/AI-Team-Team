"""Receipt-owned removal of an unreferenced Agent and its private workspace."""

import asyncio
import os
import shutil
import uuid
from pathlib import Path

from ai_team_team.core.exceptions import RuntimeAdmissionClosedError, StatePersistenceError
from ai_team_team.database.persistence.publication import PublicationJournal
from ai_team_team.database.persistence.receipts import CommitReceipt, settle_commit


class AgentDeletion:
    def __init__(self, registry, agent, library):
        self.registry = registry
        self.agent = agent
        self.library = library
        self.deferred = None
        self.journal = None
        self.requires_recovery = False

    def defer_autosave(self, dirty):
        """Older auto-save batches cannot republish the identity behind its tombstone."""
        manager = self.registry.manager
        if self.deferred is None:
            self.deferred = manager._new_dirty_state()
        if dirty["full"]:
            manager._merge_dirty_state(self.deferred, dirty)
            return manager._new_dirty_state()
        dirty = dict(dirty)
        owner, library_id = self.agent.agent_id, self.library.lib_id
        for field, identity in (
            ("agents", owner), ("agent_inboxes", owner), ("libraries", library_id),
            ("permissions", library_id), ("links", library_id),
        ):
            if identity in dirty[field]:
                self.deferred[field].add(identity)
                dirty[field] = dirty[field] - {identity}
        if library_id in dirty["file_changes"]:
            self.deferred["file_changes"].setdefault(library_id, {}).update(dirty["file_changes"][library_id])
            dirty["file_changes"] = {key: value for key, value in dirty["file_changes"].items() if key != library_id}
        return dirty

    def publish(self, event_id):
        manager, agent, library = self.registry.manager, self.agent, self.library
        with manager._resources._lock, manager._topology_lock, manager._snapshot_lock, manager._memory._lock:
            self.registry.active_by_name.pop(agent.name)
            self.registry.by_id.pop(agent.agent_id)
            self.registry.refresh_names()
            for records in (manager.libraries, manager._library_files, manager.library_links, manager.library_permissions):
                records.pop(library.lib_id, None)
            manager._memory.remove_agent_derived_state(agent.agent_id)
            manager._memory.publish_events((event_id,))
            library.lifecycle_state = "archived"
            agent.lifecycle_state = "deleted"
            agent.llm_client = None
            agent._private_doc_library_id = None
            agent.messages.clear()
            agent.message_history.clear()
            agent._history_seen_ids.clear()
            agent._manager = None

    async def settle(self):
        manager, owner, library = self.registry.manager, self.agent.agent_id, self.library
        identifier = uuid.uuid4().hex
        directory = Path(library.root_dir)
        db_path = manager.db_path
        journal = None
        if db_path:
            root = directory.parent
            if root.name != ".att_doc_libs" or root != root.resolve() or directory != root / library.lib_id:
                raise StatePersistenceError("The agent library is outside the checkpoint's managed workspace.")
            journal = PublicationJournal(root, identifier, deleted_agent_id=owner)
            journal.database_path = str(Path(db_path).resolve())
            self.journal = journal
        backup = directory.with_name(f".{library.lib_id}-delete-{identifier}")
        event = manager._memory.record_event(
            "agent_lifecycle_changed", agent=self.agent, payload={"lifecycle_state": "deleted"},
            persist=False, inherit_context=False, staged=True, created_at=manager._activity.clock.wall_time(),
        )
        committed = False
        decision_known = True
        intent_recorded = False
        try:
            write_error = None
            if journal is not None:
                await asyncio.to_thread(journal.reserve_namespace)
                await manager._persistence.record_agent_deletion_intent(db_path, identifier, owner, journal.root)
                intent_recorded = True
                await asyncio.to_thread(journal.prepare, {}, {library.lib_id: library})
                dirty = manager._new_dirty_state()
                dirty["configs"] = True
                dirty["deleted_agents"].add(owner)
                dirty["deleted_libraries"].add(library.lib_id)
                dirty["memory_events"].add(event.event_id)
                with manager._snapshot_lock:
                    manager._state_version += 1
                    snapshot = manager._capture_state_snapshot(dirty)
                    receipt = CommitReceipt(identifier, manager._state_version, "durable", (f"deleted_agent:{owner}",))
                    snapshot["_operations"] = (receipt,)
                    future = asyncio.wrap_future(manager._persistence.submit(db_path, snapshot))
                decision_known = False
                try:
                    acknowledged = await future
                except Exception as error:
                    write_error, acknowledged = error, ()
                if receipt not in acknowledged:
                    stored = await manager._persistence.receipt(db_path, identifier, wait_pending=False)
                    if stored is None:
                        decision_known = True
                        raise write_error or StatePersistenceError("The writer did not acknowledge the Agent deletion.")
                    if stored != receipt:
                        raise StatePersistenceError("The stored receipt disagrees with the Agent deletion.")
            elif directory.exists():
                await asyncio.to_thread(os.replace, directory, backup)
            committed = True
            self.publish(event.event_id)
            if journal is not None:
                await asyncio.to_thread(journal.publish, {})
                await asyncio.to_thread(journal.finish)
                await manager._persistence.clear_agent_deletion_intent(db_path, identifier)
                intent_recorded = False
            elif backup.exists():
                await asyncio.to_thread(shutil.rmtree, backup)
            if write_error is not None:
                raise write_error
        except BaseException:
            if not committed:
                manager._memory.discard_unpersisted_event(event.event_id)
                if journal is not None and journal.owns_intent and decision_known:
                    await asyncio.to_thread(journal.rollback)
                    await asyncio.to_thread(journal.finish)
                elif journal is None and backup.exists():
                    await asyncio.to_thread(os.replace, backup, directory)
                if intent_recorded and decision_known:
                    await manager._persistence.clear_agent_deletion_intent(db_path, identifier)
                    intent_recorded = False
            raise
        finally:
            if journal is not None:
                self.requires_recovery = intent_recorded or journal.owns_intent
                await asyncio.to_thread(journal.release)
        manager._emit_callback("on_system_event", "agent_lifecycle_changed",
                               {"agent_id": owner, "state": "deleted", "library_id": library.lib_id})


async def delete_agent(registry, agent, library):
    manager = registry.manager
    async with manager._runtime_gate:
        if manager._closing or manager._restore_in_progress:
            raise RuntimeAdmissionClosedError("Runtime admission is closed.")
        if manager.db_path:
            await manager._persistence.prepare_runtime(manager.db_path)
        deletion = AgentDeletion(registry, agent, library)
        with manager._resources.topology_mutation(), manager._snapshot_lock:
            if registry.lifecycle_in_progress(agent.agent_id):
                raise ValueError("The Agent identity has an unsettled lifecycle transition.")
            registry.require_deletable_references(agent.agent_id)
            registry.deletion = deletion
        try:
            await settle_commit(asyncio.create_task(deletion.settle()))
        finally:
            with manager._resources._lock, manager._topology_lock, manager._snapshot_lock:
                if deletion.requires_recovery:
                    registry.unresolved_deletions[agent.agent_id] = deletion.journal.database_path
                registry.deletion = None
                if (deletion.deferred is not None and not deletion.requires_recovery
                        and (agent.lifecycle_state != "deleted" or deletion.deferred["full"])):
                    manager._state._submit_batch(deletion.deferred)
