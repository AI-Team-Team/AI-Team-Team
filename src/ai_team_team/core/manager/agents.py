"""Stable Agent identity registration and lifecycle transitions."""

import os
from pathlib import Path
from typing import TYPE_CHECKING, Dict, Optional, Tuple

from ai_team_team.doc_library import DocumentLibrary
from ai_team_team.database.models import ACTIVITY_TABLES
from ai_team_team.database.persistence.publication import PublicationJournal

from ..agent import Agent
from ..exceptions import StateRestoreError

if TYPE_CHECKING:
    from ..manager import ATTManager


class AgentRegistry:
    """Owns active/all Agent indexes and private-workspace lifecycle."""

    def __init__(self, manager: "ATTManager") -> None:
        self.manager = manager
        self.active_by_name: Dict[str, Agent] = {}
        self.by_id: Dict[str, Agent] = {}
        self.pending = {}
        self.lifecycle_pending = set()
        self.death_tasks = {}
        self.deletion = None
        self.unresolved_deletions: dict[str, str] = {}
        self._name_snapshot = frozenset()

    def is_deleting(self, agent_id: str) -> bool:
        deletion = self.deletion
        return agent_id in self.unresolved_deletions or (deletion is not None and deletion.agent.agent_id == agent_id)

    def lifecycle_in_progress(self, agent_id: str) -> bool:
        return agent_id in self.lifecycle_pending or self.is_deleting(agent_id)

    def finish_deletion_recovery(self, db_path: Optional[str]) -> None:
        if db_path is None or not self.unresolved_deletions:
            return
        source = str(Path(db_path).resolve())
        with self.manager._topology_lock:
            self.unresolved_deletions = {owner: path for owner, path in self.unresolved_deletions.items() if path != source}

    def require_registration_identity(self, agent_id: str) -> None:
        if self.lifecycle_in_progress(agent_id):
            raise ValueError("The Agent identity has an unsettled lifecycle transition.")
        root = Path(self.manager.config.workspace_root).resolve() / ".att_doc_libs"
        journal = PublicationJournal.open(root)
        if journal is not None and journal.deleted_agent_id == agent_id:
            raise ValueError("The Agent identity has an unrecovered private library deletion.")

    def assert_restore_ready(self) -> None:
        """A lifecycle owns its identity while waiting, committing, and settling."""
        with self.manager._topology_lock:
            if self.pending:
                raise StateRestoreError("Cannot restore state while Agent registrations are awaiting membership commit.")
            if (self.lifecycle_pending or any(not task.done() for task in self.death_tasks.values())
                    or any(getattr(agent, "_lifecycle_lock", None) is not None and agent._lifecycle_lock.locked()
                           for agent in self.by_id.values())):
                raise StateRestoreError("Cannot restore state while an Agent lifecycle transition is active.")

    def name_reserved(self, name: str) -> bool:
        """An advisory staging read must not wait for the publication lock."""
        return name in self._name_snapshot

    def refresh_names(self):
        """Caller owns the registry publication lock; readers capture one value."""
        self._name_snapshot = frozenset(agent.name for agent in self.by_id.values()) | frozenset(
            item.agent.name for item in self.pending.values()
        )

    def reserve(self, agent: Agent):
        """Reserve a new identity without making it callable or discoverable."""
        from .registrations import AgentRegistration

        manager = self.manager
        with manager._resources.topology_mutation():
            if manager._closing:
                raise RuntimeError("ATTManager is closing and rejects new Agents.")
            if not isinstance(agent, Agent) or agent.lifecycle_state != "active" or getattr(agent, "_manager", None) is not None:
                raise ValueError("A membership reservation requires a new active Agent.")
            self.require_registration_identity(agent.agent_id)
            if agent.agent_id in self.by_id or agent.agent_id in self.pending or self.name_reserved(agent.name):
                raise ValueError("The Agent identity or name is already reserved.")
            expected = f"PDL-{agent.agent_id}"
            if agent.private_doc_library_id not in {None, expected} or expected in manager.libraries:
                raise ValueError("Private DocLib ownership is inconsistent.")
            manager.resolve_model_alias(agent.llm_client)
            _ = agent.lifecycle_lock
            reservation = AgentRegistration(self, agent, os.path.join(
                os.path.realpath(os.path.abspath(manager.config.workspace_root)), ".att_doc_libs"
            ), manager._resources.generation)
            self.pending[agent.agent_id] = reservation
            self.refresh_names()
            return reservation

    def replace_indexes(
        self,
        active_by_name: Dict[str, Agent],
        by_id: Dict[str, Agent],
    ) -> None:
        """Atomically rebinds every public and internal Agent index alias."""
        with self.manager._topology_lock:
            self.active_by_name = active_by_name
            self.by_id = by_id
            self.manager.agents = active_by_name
            self.manager._agents_by_id = by_id
            self.refresh_names()

    def register(self, agent: Agent, *, auto_save: bool = True) -> Agent:
        manager = self.manager
        # Directory captures and topology commits share this publication lock.
        # Authority is rechecked at the commit boundary, not before waiting.
        # It is reentrant when staged team creation registers several Agents.
        with manager._resources.topology_mutation():
            if not isinstance(agent, Agent):
                raise TypeError("agent must be an Agent instance.")
            self.require_registration_identity(agent.agent_id)
            if agent.agent_id in self.pending or any(item.agent.name == agent.name for item in self.pending.values()):
                raise ValueError("The Agent identity or name is reserved by a pending membership operation.")
            if agent.lifecycle_state != "active":
                raise ValueError(
                    "Only a new active Agent can be registered; inactive "
                    "identities require reactivate_agent()."
                )
            existing_by_id = self.by_id.get(agent.agent_id)
            if existing_by_id is not None and existing_by_id is not agent:
                raise ValueError(f"Agent ID {agent.agent_id!r} is already registered.")
            existing_by_name = self.active_by_name.get(agent.name)
            if existing_by_name is not None and existing_by_name is not agent:
                raise ValueError(f"Agent name {agent.name!r} is already registered.")
            for known in self.by_id.values():
                if known is not agent and known.name == agent.name:
                    raise ValueError(f"Agent name {agent.name!r} is already reserved.")

            agent.lifecycle_state = "active"
            lib_id = agent.private_doc_library_id or f"PDL-{agent.agent_id}"
            expected = f"PDL-{agent.agent_id}"
            if lib_id != expected:
                raise ValueError(f"Private DocLib ID must be {expected!r} for this agent.")
            library = manager.libraries.get(lib_id)
            if library is None:
                library = manager._new_document_library(
                    lib_id=lib_id,
                    name=f"{agent.name} Private Library",
                    owner_agent_id=agent.agent_id,
                    library_kind="agent_private",
                    lifecycle_state="active",
                    description=(f"Persistent private workspace for agent {agent.name}."),
                    is_public_visible=False,
                )
                manager.libraries[lib_id] = library
            elif library.library_kind != "agent_private" or library.owner_agent_id != agent.agent_id:
                raise ValueError("Private DocLib ownership is inconsistent.")
            agent._private_doc_library_id = lib_id
            agent._manager = manager
            # Allocate runtime coordination before publishing this identity,
            # never as a side effect of joining an unrelated AgentTeam.
            _ = agent.lifecycle_lock
            self.by_id[agent.agent_id] = agent
            self.active_by_name[agent.name] = agent
            self.refresh_names()
        if auto_save:
            manager._auto_save(agents={agent.agent_id}, libraries={lib_id})
            manager._memory.record_event(
                "agent_registered",
                agent=agent,
                payload={"lifecycle_state": "active"},
                inherit_context=False,
            )
        return agent

    def get_private_library_id(self, agent_id: str) -> str:
        agent = self.by_id.get(agent_id)
        if agent is None or agent.private_doc_library_id is None:
            raise KeyError(f"Unknown agent ID {agent_id!r}.")
        return agent.private_doc_library_id

    def require_private_context(self) -> Tuple[Agent, DocumentLibrary]:
        manager = self.manager
        manager._resources.check_authority()
        agent = manager._active_tool_agent.get()
        if agent is None:
            raise PermissionError("Private DocLib access requires an active agent invocation.")
        registered = self.by_id.get(agent.agent_id)
        if (
            registered is not agent
            or agent.lifecycle_state != "active"
            or self.active_by_name.get(agent.name) is not agent
            or manager._topology.is_agent_pending(agent.agent_id)
        ):
            raise PermissionError("The active agent identity is not active.")
        lib_id = agent.private_doc_library_id
        library = manager.libraries.get(lib_id or "")
        if (
            library is None
            or library.library_kind != "agent_private"
            or library.owner_agent_id != agent.agent_id
        ):
            raise PermissionError("Private DocLib ownership is unavailable.")
        return agent, library

    async def retire(
        self,
        agent_id: str,
        policy: Optional[str] = None,
        confirm_delete: bool = False,
    ) -> None:
        agent = self.by_id.get(agent_id)
        if agent is None:
            raise KeyError(f"Unknown agent ID {agent_id!r}.")
        manager = self.manager
        async with (
            agent.lifecycle_lock,
            manager._topology.transition_lock,
            manager.supervisor.incident_lock,
            manager._activity.lock,
        ):
            if self.by_id.get(agent_id) is not agent:
                raise ValueError("The Agent registration changed before retirement.")
            with manager._topology.reserve_agent_parent(agent):
                await self.retire_locked(agent_id, policy=policy, confirm_delete=confirm_delete)

    async def retire_locked(
        self,
        agent_id: str,
        policy: Optional[str] = None,
        confirm_delete: bool = False,
    ) -> None:
        """Publish retirement under the lifecycle, topology, incident, and activity locks."""
        manager = self.manager
        manager._resources.check_authority()
        selected = policy or manager.config.agent_private_data_policy
        if selected not in {"retain", "archive", "delete"}:
            raise ValueError("policy must be retain, archive, or delete.")
        agent = self.by_id.get(agent_id)
        if agent is None:
            raise KeyError(f"Unknown agent ID {agent_id!r}.")
        if self.is_deleting(agent_id):
            raise ValueError("The Agent identity has an unsettled deletion.")
        if agent.lifecycle_state != "active":
            raise ValueError("Agent is already inactive.")
        if agent is manager.root_ai:
            raise ValueError("The root agent cannot be retired.")
        if selected == "delete" and not confirm_delete:
            raise ValueError("Permanent deletion requires confirm_delete=True.")
        if selected == "delete":
            await manager.flush_state()
            manager._resources.check_authority()

        memberships = [team.team_id for team in manager.teams.values() if agent in team.members]
        if memberships:
            raise ValueError("Agent still belongs to teams: " + ", ".join(sorted(memberships)))
        if agent.lock.locked():
            raise ValueError("Agent has an active model invocation.")
        session = manager._activity.sessions.get(agent_id)
        if session is not None and session.active:
            raise ValueError("Agent has admitted personal activity.")
        if any(row.table_name == "executions" and row.values["agent_id"] == agent_id
               and row.values["status"] in {"queued", "running"} for row in manager._records.snapshot()):
            raise ValueError("Agent owns live or unconfirmed executions; resolve them before retirement.")
        lib_id = self.get_private_library_id(agent_id)
        library = manager.libraries[lib_id]
        if selected in {"retain", "archive"}:
            state = "retained" if selected == "retain" else "archived"
            lifecycle_event = None
            try:
                lifecycle_event = manager._memory.record_event(
                    "agent_lifecycle_changed",
                    agent=agent,
                    payload={"lifecycle_state": state},
                    persist=False,
                    inherit_context=False,
                    staged=True,
                    created_at=manager._activity.clock.wall_time(),
                )
                parent_loss, parent_changes = manager._topology.parent_loss_records(agent, lifecycle_event.event_id)
                countdowns, deadlines = manager._activity.retirement_countdowns(agent_id)
                released_claims = manager.supervisor.claim_release_records({agent_id})
                dirty = manager._new_dirty_state()
                dirty["agents"].add(agent_id)
                dirty["libraries"].add(lib_id)
                dirty["memory_events"].add(lifecycle_event.event_id)
                dirty["teams"].update(parent_changes)
                await manager._records.commit((*parent_loss, *countdowns, *released_claims), dirty=dirty,
                    operation_id=f"RETIRE-{lifecycle_event.event_id}", team_parents=parent_changes,
                    agent_lifecycles={agent_id: state}, countdown_pause_deadlines=deadlines)
            except BaseException:
                if lifecycle_event is not None and f"RETIRE-{lifecycle_event.event_id}" in manager._records.receipts:
                    raise
                if lifecycle_event is not None:
                    manager._memory.discard_unpersisted_event(
                        lifecycle_event.event_id
                    )
                raise
            finally:
                if lifecycle_event is not None and f"RETIRE-{lifecycle_event.event_id}" in manager._records.receipts:
                    manager._activity.suspend_inactive_timers(agent_id)
            manager._emit_callback(
                "on_system_event",
                "agent_lifecycle_changed",
                {
                    "agent_id": agent_id,
                    "state": state,
                    "library_id": lib_id,
                },
            )
            return

        from .agent_lifecycle.deletion import delete_agent

        await delete_agent(self, agent, library)

    def require_deletable_references(self, agent_id):
        manager = self.manager
        agent = self.by_id[agent_id]
        memberships = [team.team_id for team in manager.teams.values() if agent in team.members]
        if memberships:
            raise ValueError("Agent still belongs to teams: " + ", ".join(sorted(memberships)))
        creator_teams = [team.team_id for team in manager.teams.values() if team.creator is agent]
        if creator_teams:
            raise ValueError("Agent still creates teams: " + ", ".join(sorted(creator_teams)))

        principal_key = f"agent:{agent_id}"

        def mentions_agent(parent):
            return parent is not None and parent["kind"] == "agent" and parent["principal_id"] == agent_id

        if any(team.organizational_parent is not None and team.organizational_parent.key == principal_key
               for team in manager.teams.values()):
            raise ValueError("Retain or archive an organizational parent before permanently deleting its historical identity.")
        history_refs = [
            row.receipt_key
            for row in manager._records.snapshot()
            if any(constraint.referred_table.name == "agents"
                   and any(row.values[element.parent.name] == agent_id for element in constraint.elements)
                   for constraint in ACTIVITY_TABLES[row.table_name].foreign_key_constraints)
        ]
        if history_refs:
            raise ValueError("Agent still has durable history references: " + ", ".join(sorted(history_refs)))
        governance_refs = [
            f"{team.team_id}:{proposal_id}"
            for team in manager.teams.values()
            for proposal_id, proposal in team.proposals.items()
            if proposal.get("initiator_agent_id") == agent_id
            or agent_id in proposal.get("votes", {})
        ]
        governance_refs.extend(
            f"governance-case:{item.case_id}"
            for item in manager._governance.cases.values()
            if agent_id in item.voter_agent_ids
        )
        governance_refs.extend(
            f"communication-request:{request.request_id}"
            for request in manager.broker.communication_requests.values()
            if request.initiated_by_agent_id == agent_id
            or any(principal.key == principal_key for principal in request.approval_principals)
            or any(mentions_agent(edge["parent"]) for edge in request.route_evidence.get("edges", ()))
        )
        governance_refs.extend(
            f"team-formation:{request.request_id}"
            for request in manager._formations.requests.values()
            if agent_id in {request.initiator_agent_id, request.parent_agent_id}
            or agent_id in request.invitee_agent_ids
        )
        governance_refs.extend(
            f"team-formation-revision:{revision.revision_id}"
            for revision in manager._formations.revisions.values()
            if agent_id in {revision.revised_by_agent_id, revision.proposal_snapshot.get("parent_agent_id")}
            or agent_id in revision.proposal_snapshot.get("invitee_agent_ids", [])
        )
        governance_refs.extend(
            f"team-formation-decision:{decision.decision_id}"
            for decision in manager._formations.decisions.values()
            if decision.agent_id == agent_id
        )
        governance_refs.extend(
            f"team-formation-draft:{draft.draft_id}"
            for draft in manager._formations.drafts.values()
            if agent_id in {draft.initiator_agent_id, draft.parent_agent_id}
            or agent_id in draft.participant_agent_ids
            or (
                draft.candidate is not None
                and agent_id in draft.candidate.existing_member_ids
            )
        )
        governance_refs.extend(
            f"communication-ballot:{request_id}"
            for request_id, ballots in manager.broker.ballots.items()
            if any(ballot.voter_agent_id == agent_id for ballot in ballots)
        )
        governance_refs.extend(
            f"peer-message:{message.message_id}"
            for message in manager.broker.peer_messages.values()
            if message.initiated_by_agent_id == agent_id
        )
        governance_refs.extend(
            f"migration-request:{request.request_id}"
            for request in manager._migration.requests.values()
            if agent_id in {request.original_parent_agent_id, request.target_parent_agent_id}
            or any(principal.key == principal_key for principal in request.principals)
            or any(mentions_agent(parent) for parent in request.path_evidence.get("edges", {}).values())
        )
        if governance_refs:
            raise ValueError(
                "Agent still has governance records: " + ", ".join(sorted(governance_refs))
            )

    async def reactivate(self, agent_id: str, model_alias: str) -> Agent:
        agent = self.by_id.get(agent_id)
        if agent is None:
            raise KeyError(f"Unknown agent ID {agent_id!r}.")
        async with agent.lifecycle_lock, self.manager._activity.lock:
            return await self.reactivate_locked(agent_id, model_alias)

    async def reactivate_locked(self, agent_id: str, model_alias: str) -> Agent:
        manager = self.manager
        manager._resources.check_authority()
        agent = self.by_id.get(agent_id)
        if agent is None:
            raise KeyError(f"Unknown agent ID {agent_id!r}.")
        if agent.lifecycle_state == "active":
            raise ValueError("Agent is already active.")
        if agent.lifecycle_state not in {"retained", "archived"}:
            raise ValueError("Only retained or archived Agents can be reactivated; death is terminal.")
        if self.active_by_name.get(agent.name) not in {None, agent}:
            raise ValueError(f"Agent name {agent.name!r} is already active.")
        client = manager._runtime.client_for_alias(model_alias)
        if client is None:
            if model_alias == "default":
                raise ValueError("The default model alias has no runtime binding.")
            raise ValueError(f"Model alias {model_alias!r} has no runtime binding.")
        lib_id = self.get_private_library_id(agent_id)
        library = manager.libraries[lib_id]
        lifecycle_event = None
        try:
            lifecycle_event = manager._memory.record_event(
                "agent_lifecycle_changed",
                agent=agent,
                payload={"lifecycle_state": "active"},
                persist=False,
                inherit_context=False,
                staged=True,
                created_at=manager._activity.clock.wall_time(),
            )
            dirty = manager._new_dirty_state()
            dirty["agents"].add(agent_id)
            dirty["libraries"].add(lib_id)
            dirty["memory_events"].add(lifecycle_event.event_id)
            countdowns, durations = manager._activity.reactivation_countdowns(agent_id)

            def resume_countdowns(_wall_time, monotonic):
                manager._activity.anchor_reactivated_countdowns(agent_id, durations, monotonic)

            await manager._records.commit(countdowns, dirty=dirty,
                operation_id=f"REACTIVATE-{lifecycle_event.event_id}", agent_lifecycles={agent_id: "active"},
                agent_models={agent_id: (model_alias, client)}, countdown_resume_durations=durations,
                bind_acceptance_time=resume_countdowns if durations else None)
        except BaseException:
            if lifecycle_event is not None and f"REACTIVATE-{lifecycle_event.event_id}" in manager._records.receipts:
                raise
            if lifecycle_event is not None:
                manager._memory.discard_unpersisted_event(
                    lifecycle_event.event_id
                )
            raise
        finally:
            if lifecycle_event is not None and f"REACTIVATE-{lifecycle_event.event_id}" in manager._records.receipts:
                manager._activity.resume_owner_activity(agent_id)
                manager._memory.resume_pending()
                manager._topology.schedule_notices()
        manager._emit_callback(
            "on_system_event",
            "agent_lifecycle_changed",
            {
                "agent_id": agent_id,
                "state": "active",
                "library_id": lib_id,
            },
        )
        return agent
