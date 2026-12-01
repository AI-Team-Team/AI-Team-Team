"""Reversible publication of a fully staged runtime projection."""

from contextlib import ExitStack

from ...adapters import ManagerDefaultClientAdapter


def preserve(undo, owner, *names):
    """Restore exact references even if an installer fails after a partial update."""
    undo.callback(vars(owner).update, {name: getattr(owner, name) for name in names})


def replace(undo, owner, **values):
    preserve(undo, owner, *values)
    vars(owner).update(values)


def install_runtime(manager, staged, generation, state_version):
    """Swap prepared values synchronously and return post-acceptance cleanup."""
    activity = manager._activity
    registry = manager._agent_registry
    records = manager._records
    memory = manager._memory
    failover = manager._failover
    resources = manager._resources
    with (
        resources._lock, manager._topology_lock, manager._snapshot_lock, records._index_lock,
        memory._lock, manager._governance.state_lock, ExitStack() as undo,
    ):
        previous_agents = manager._agents_by_id
        previous_activity = activity.capture_restore_state()
        previous_resource_tasks = failover.tasks
        undo.callback(vars(activity).update, previous_activity)
        replace(
            undo, manager, config=staged.config, root_ai=staged.root_ai,
            teams=staged.teams, libraries=staged.libraries,
            library_permissions=staged.library_permissions, library_links=staged.library_links,
            _library_files=staged._library_files, model_configs=staged.model_configs,
            presets=staged.presets, model_token_usage=staged.model_token_usage,
            _recovery_plan=staged._recovery_plan,
            _state_version=max(manager._state_version, state_version),
        )
        preserve(undo, records, "index", "receipts")
        records.restore(staged._records.snapshot())
        records.receipts = {}
        replace(undo, manager._messaging,
                revision_times=manager._messaging.retained_revision_times(records.index))
        preserve(undo, registry, "active_by_name", "by_id", "_name_snapshot")
        preserve(undo, manager, "agents", "_agents_by_id")
        registry.replace_indexes(staged.agents, staged._agents_by_id)
        for agent in staged._agents_by_id.values():
            replace(undo, agent, _manager=manager)
            client = agent.llm_client
            if type(client) is ManagerDefaultClientAdapter and client.manager is staged:
                replace(undo, client, manager=manager)
        undo.callback(manager._topology.replace_parent_map, dict(manager._team_parent_map))
        manager._topology.replace_parent_map(staged._team_parent_map)
        replace(undo, manager.broker, _published_state=staged.broker._published_state)
        replace(undo, manager._formations, _published=staged._formations._published)
        replace(undo, manager._governance, _published_cases=staged._governance._published_cases)
        replace(undo, manager._migration, _published_requests=staged._migration._published_requests,
                cooldown_deadlines=staged._migration.cooldown_deadlines)
        replace(undo, memory, **{name: getattr(staged._memory, name) for name in (
            "events", "provisional_events", "segments", "cards", "references",
            "_card_id_by_invocation", "_recalled_by_invocation", "_sequence", "_fts_sync_active",
        )})
        preserve(undo, manager._executions, "jobs", "cursors")
        manager._executions.reset_after_restore()
        replace(undo, failover, tasks={}, _pending_bindings={})
        generation = max(resources.generation + 1, generation)
        activity.install_restored_state(staged._activity, generation)
        replace(undo, manager.supervisor, results=staged.supervisor.results)
        source_path = getattr(manager, "_restore_source_path", None)
        if source_path is not None:
            replace(undo, manager, db_path=source_path, persistence_mode="durable")
        preserve(undo, resources, "generation")
        for library in staged.libraries.values():
            preserve(undo, library, "_resource_gate", "_resource_generation")
        resources.install_generation(generation)
        undo.pop_all()

    def settle_previous():
        for agent in previous_agents.values():
            if agent._manager is manager:
                agent._manager = None
        for task in previous_resource_tasks.values():
            task.cancel()
        activity.settle_replaced_state(previous_activity)

    return settle_previous
