"""Builds immutable persistence snapshots from versioned runtime state."""

import time
from typing import TYPE_CHECKING, Any, Dict, List

from ai_team_team.database.persistence import STATE_SCHEMA_VERSION
from ai_team_team.database.persistence.records import freeze

from ..agent import Agent
from ..exceptions import StatePersistenceError
from ..memory.sanitization import sanitize_working_context_message
from ..team import AgentTeam
from .snapshot_dependencies import (
    capture_memory_records,
    capture_execution_dependencies,
    collect_memory_identity_dependencies,
)

if TYPE_CHECKING:
    from .facade import ATTManager


class SnapshotBuilder:
    """Builds immutable persistence snapshots from versioned runtime state."""

    def __init__(self, manager: "ATTManager") -> None:
        self.manager = manager

    @staticmethod
    def _peek_agent_history(agent: Agent) -> List[Dict[str, Any]]:
        """Returns the effective history without mutating Agent-owned compatibility state."""
        history = list(agent.message_history)
        seen_ids = set(agent._history_seen_ids)
        history.extend(message for message in agent.messages if id(message) not in seen_ids)
        return history

    def _capture_state_snapshot(self, dirty: Dict[str, Any]) -> Dict[str, Any]:
        manager = self.manager
        full = dirty["full"]
        formation_state = dirty.get("_formation_state", manager._formations._published)
        agent_lookup = {**manager._agents_by_id, **dirty.get("_staged_agents", {})}
        library_lookup = {**manager.libraries, **dirty.get("_staged_libraries", {})}
        now = time.time()
        temporary_teams = {
            team_id: team
            for team_id, team in manager.teams.items()
            if team.team_kind == "supervisory" or (getattr(team, "_publication_pending", False)
                and team_id not in dirty.get("_creation_teams", ()))
        }
        temporary_team_ids = set(temporary_teams)
        temporary_agent_ids = {
            agent.agent_id
            for team in temporary_teams.values()
            for agent in team.members
            if team.team_kind == "supervisory" or agent.agent_id in team._provisional_agent_ids
        }
        temporary_library_ids = {
            f"DL-{team_id}" for team_id in temporary_team_ids
        } | {f"PDL-{agent_id}" for agent_id in temporary_agent_ids}
        memory_records = capture_memory_records(manager, dirty)
        case_ids = (
            set(manager._governance.cases)
            if full
            else set(dirty["governance_cases"])
        )
        # Historical positions keep their exact acceptance proof even on an
        # independent first partial export. Existing identity dependencies are
        # insert-only and never overwrite another person's current state.
        case_ids.update(row.values["case_id"] for row in manager._records.snapshot()
            if row.table_name == "parent_acceptances" and row.values["case_id"] is not None)
        governance_cases = [
            manager._governance.cases[identifier].model_dump(mode="json")
            for identifier in sorted(case_ids)
            if identifier in manager._governance.cases
        ]
        governance_mail_dependencies = []
        if not full:
            for case in governance_cases:
                for owner in case["voter_agent_ids"]:
                    person = agent_lookup.get(owner)
                    if person is None:
                        raise StatePersistenceError("A captured governance case is missing its addressed voter.")
                    with person.inbox_lock:
                        messages = [dict(mail) for mail in person.agent_inbox
                            if mail["message_type"] == "governance_choice_request" and mail["payload"].get("case_id") == case["case_id"]]
                    if len(messages) != 1:
                        raise StatePersistenceError("A captured governance case is missing its unique addressed mail.")
                    governance_mail_dependencies.extend(messages)
        from ai_team_team.database.persistence.records import dependency_closure
        governance_dependencies = dependency_closure(
            [manager._records.index[("membership_intervals", (interval_id,))]
             for item in governance_cases for interval_id in item["electorate_bindings"].values()],
            manager._records.index,
        )
        governance_dependencies += dependency_closure(
            [row for row in manager._records.snapshot() if row.table_name == "resource_decisions"
                and any(item["business_kind"] == "failover" and item["business_id"] == row.values["attempt_id"]
                        for item in governance_cases)], manager._records.index,
        )
        migration_ids = (
            set(manager._migration.requests)
            if full
            else set(dirty["migration_requests"])
        )
        migration_ids.update(
            item["business_id"]
            for item in governance_cases
            if item["business_kind"] == "migration"
        )
        migration_requests = [
            manager._migration.requests[identifier].model_dump(mode="json")
            for identifier in sorted(migration_ids)
            if identifier in manager._migration.requests
        ]
        governance_agents = {
            agent_id
            for item in governance_cases
            for agent_id in item["voter_agent_ids"]
        }
        governance_agents.update(dirty.get("record_dependency_agents", ()))
        governance_teams = {
            item["principal"]["principal_id"]
            for item in governance_cases
            if item["principal"]["kind"] == "agent_team"
        }
        governance_teams.update(dirty.get("record_dependency_teams", ()))
        for item in migration_requests:
            governance_agents.update(identifier for identifier in (item.get("target_parent_agent_id"), item.get("original_parent_agent_id")) if identifier)
            governance_teams.update(
                identifier
                for identifier in (
                    item["team_id"],
                    item["target_parent_id"],
                    item["original_parent_id"],
                )
                if identifier is not None
            )
        dependency_request_ids = (
            set(dirty["communication_requests"])
            | set(dirty["communication_approvals"])
            | {
                item["business_id"]
                for item in governance_cases
                if item["business_kind"] == "communication"
            }
        )
        for identifier in dependency_request_ids:
            request = manager.broker.communication_requests.get(identifier)
            if request is not None:
                governance_teams.update((request.sender_team_id, request.recipient_team_id))
                governance_teams.update(
                    principal.principal_id
                    for principal in request.approval_principals
                    if principal.kind == "agent_team"
                )
                governance_agents.update(
                    principal.principal_id
                    for principal in request.approval_principals
                    if principal.kind == "agent"
                )
                if request.initiated_by_agent_id is not None:
                    governance_agents.add(request.initiated_by_agent_id)
                for edge in request.route_evidence.get("edges", ()):
                    governance_teams.add(edge["team_id"])
                    parent = edge["parent"]
                    if parent is not None:
                        (governance_teams if parent["kind"] == "agent_team" else governance_agents).add(parent["principal_id"])
        governance_teams.update(dirty["inboxes"])
        # A file-only first delta still needs its library's concrete owner.
        # These are insert-only prerequisites, never authoritative Agent edits.
        for lib_id in dirty["libraries"] | set(dirty["file_changes"]) | set(dirty.get("record_dependency_libraries", ())):
            library = library_lookup.get(lib_id)
            if library is None:
                continue
            if library.owner_agent_id is not None:
                governance_agents.add(library.owner_agent_id)
            if library.owner_team_id is not None:
                governance_teams.add(library.owner_team_id)
            if lib_id in dirty.get("record_dependency_libraries", ()):
                for permissions in manager.library_permissions.get(lib_id, {}).values():
                    governance_teams.update(permissions)
        governance_agents.add(manager.root_ai.agent_id)
        authoritative_agents = {identifier if identifier in agent_lookup else manager.agents[identifier].agent_id
                                for identifier in dirty["agents"] if identifier in agent_lookup or identifier in manager.agents} - temporary_agent_ids
        execution_dependencies = ()
        while True:
            memory_agent_ids, memory_team_ids = collect_memory_identity_dependencies(
                manager, memory_records, extra_agents=governance_agents | authoritative_agents,
                extra_teams=governance_teams, agent_lookup=agent_lookup)
            if full:
                break
            execution_dependencies, owners, scopes, sources = capture_execution_dependencies(manager, memory_agent_ids, memory_records)
            for lib_id in sources:
                library = library_lookup.get(lib_id)
                if library is None:
                    raise StatePersistenceError(f"Cannot persist execution: missing source DocLib {lib_id!r}.")
                if library.owner_agent_id is not None:
                    owners.add(library.owner_agent_id)
                if library.owner_team_id is not None:
                    scopes.add(library.owner_team_id)
                for permissions in manager.library_permissions.get(lib_id, {}).values():
                    scopes.update(permissions)
            dirty.setdefault("record_dependency_libraries", set()).update(sources)
            if owners.issubset(memory_agent_ids) and scopes.issubset(memory_team_ids):
                break
            governance_agents.update(owners)
            governance_teams.update(scopes)
        configs = None
        if full or dirty["configs"] or dependency_request_ids or migration_requests or dirty["libraries"] or dirty["file_changes"]:
            configs = {
                "schema_version": STATE_SCHEMA_VERSION,
                "persistence_mode": "durable",
                "publication_generation": manager._resources.generation,
                "att_config": manager.config.to_dict(),
                "root_ai_id": manager.root_ai.agent_id,
                "model_configs": {
                    alias: dict(config) for alias, config in manager.model_configs.items()
                },
                "presets": {
                    name: {
                        **preset,
                        "roles": tuple(tuple(role) for role in preset.get("roles", ())),
                    }
                    for name, preset in manager.presets.items()
                },
                "model_token_usage": dict(manager.model_token_usage),
            }

        relevant_teams = (
            (team for team in manager.teams.values() if team.team_id not in temporary_team_ids)
            if full
            else (
                manager.teams[team_id]
                for team_id in dirty["teams"]
                if team_id in manager.teams and team_id not in temporary_team_ids
            )
        )
        for relevant_team in relevant_teams:
            for member in relevant_team.members:
                agent_lookup.setdefault(member.agent_id, member)
            if isinstance(relevant_team.creator, Agent):
                agent_lookup.setdefault(
                    relevant_team.creator.agent_id,
                    relevant_team.creator,
                )
        agent_ids = set(agent_lookup) - temporary_agent_ids if full else set()
        if not full:
            for identifier in dirty["agents"]:
                if identifier in agent_lookup:
                    agent_ids.add(identifier)
                elif identifier in manager.agents:
                    agent_ids.add(manager.agents[identifier].agent_id)
        agent_dependency_ids: set[str] = set()
        if not full:
            agent_dependency_ids.update(memory_agent_ids)
            agent_dependency_ids.update(dirty["agent_inboxes"])
            for team_id in dirty["teams"]:
                team = manager.teams.get(team_id)
                if team is not None and team_id not in temporary_team_ids:
                    agent_dependency_ids.update(member.agent_id for member in team.members)
                    if isinstance(team.creator, Agent):
                        agent_dependency_ids.add(team.creator.agent_id)
            for request_id in (
                dirty["formation_requests"]
                | dirty["formation_invitations"]
                | dirty["formation_revisions"]
                | dirty["formation_decisions"]
            ):
                request = formation_state["requests"].get(request_id)
                if request is None:
                    continue
                agent_dependency_ids.add(request.initiator_agent_id)
                agent_dependency_ids.update(request.invitee_agent_ids)
                if request.creator_kind == "agent":
                    agent_dependency_ids.add(request.creator_id)
                if request.parent_agent_id is not None:
                    agent_dependency_ids.add(request.parent_agent_id)
                if request.parent_team_id is not None:
                    memory_team_ids.add(request.parent_team_id)
            for draft_id in dirty["formation_drafts"]:
                draft = formation_state["drafts"].get(draft_id)
                if draft is not None:
                    agent_dependency_ids.add(draft.initiator_agent_id)
                    if draft.parent_agent_id is not None:
                        agent_dependency_ids.add(draft.parent_agent_id)
                    if draft.parent_team_id is not None:
                        memory_team_ids.add(draft.parent_team_id)
        agent_ids.difference_update(temporary_agent_ids)
        agent_dependency_ids.difference_update(agent_ids | temporary_agent_ids)
        serialized_agents: Dict[str, Dict[str, Any]] = {}
        unresolved_agents: List[str] = []
        for agent_id in sorted(agent_ids | agent_dependency_ids):
            agent = agent_lookup.get(agent_id)
            if agent is None:
                continue
            dependency_error = None
            try:
                if agent.lifecycle_state == "active":
                    model_alias = manager.resolve_model_alias(agent.llm_client)
                else:
                    model_alias = agent._model_alias
                    if model_alias is None and agent.llm_client is not None:
                        model_alias = manager.resolve_model_alias(agent.llm_client)
            except ValueError as exc:
                model_alias = None
                dependency_error = str(exc)
            if agent.lifecycle_state == "active" and model_alias is None:
                if agent_id in agent_ids:
                    unresolved_agents.append(agent.name)
                    continue
                dependency_error = dependency_error or "The active Agent has no model alias."
            activity = getattr(manager, "_activity", None)
            active_person = activity.sessions.get(agent_id) if activity is not None else None
            window = activity.window_for_snapshot(agent) if active_person is not None else agent.messages
            working_context = [
                sanitize_working_context_message(message)
                for message in window
            ]
            serialized_agent = {
                "agent_id": agent.agent_id,
                "state_version": max(1, manager._state_version),
                "name": agent.name,
                "role": agent.role,
                "role_description": getattr(agent, "role_description", ""),
                "system_instructions": getattr(agent, "system_instructions", ""),
                "model_alias": dirty.get("agent_models", {}).get(agent_id, model_alias),
                "lifecycle_state": agent.lifecycle_state,
                "presentation_preferences": getattr(agent, "presentation_preferences", {}),
                "last_context": (dict(agent.last_context) if agent.last_context else None),
                "messages": tuple(dict(message) for message in working_context),
                "message_timestamp": now,
            }
            if dependency_error is not None:
                serialized_agent["_dependency_error"] = dependency_error
            serialized_agents[agent_id] = serialized_agent
        if unresolved_agents:
            raise ValueError(
                "Cannot persist agents whose LLM clients have no stable, "
                "unique registered alias: " + ", ".join(unresolved_agents)
            )
        agents = [serialized_agents[agent_id] for agent_id in sorted(agent_ids)]
        agent_dependencies = [
            serialized_agents[agent_id]
            for agent_id in sorted(agent_dependency_ids)
            if agent_id in serialized_agents
        ]

        team_ids = (
            set(manager.teams) if full else set(dirty["teams"])
        ) - temporary_team_ids
        team_dependency_ids = memory_team_ids - team_ids if not full else set()
        serialized_teams = {}
        for team_id in sorted(team_ids | team_dependency_ids):
            team = manager.teams.get(team_id)
            if team is None:
                continue
            creator_type = None
            creator_id = None
            if isinstance(team.creator, Agent):
                creator_type = "agent"
                creator_id = team.creator.agent_id
            elif isinstance(team.creator, AgentTeam):
                creator_type = "team"
                creator_id = team.creator.team_id
            purpose, progress = dirty.get("team_metadata", {}).get(team_id, (team.team_purpose, team.team_progress))
            serialized_teams[team_id] = {
                "team_id": team.team_id,
                "state_version": max(1, manager._state_version),
                "parent_agent_id": dirty.get("team_parents", {}).get(team_id, {}).get("parent_agent_id", getattr(team, "_parent_agent_id", None)),
                "position_revision": team._position_revision + (1 if team_id in dirty.get("team_parents", {}) else 0),
                "lifecycle_state": dirty.get("team_lifecycles", {}).get(team.team_id, getattr(team, "_lifecycle_state", "active")),
                "team_kind": team.team_kind,
                "preset_name": team.preset_name,
                "team_purpose": purpose,
                "team_progress": progress,
                "depth": team.depth,
                "chapter_num": team.chapter_num,
                "parent_team_id": dirty.get("team_parents", {}).get(team_id, {}).get("parent_team_id", team.parent_team.team_id if team.parent_team else None),
                "creator_type": creator_type,
                "creator_id": creator_id,
                "status_map": team.status_snapshot(),
                "system_instructions": getattr(team, "system_instructions", ""),
                "members": list(dirty.get("team_memberships", {}).get(team_id, [member.agent_id for member in team.members])),
                "message_timestamp": now,
            }
        teams = [
            serialized_teams[team_id]
            for team_id in sorted(team_ids)
            if team_id in serialized_teams
        ]
        team_dependencies = [
            serialized_teams[team_id] for team_id in sorted(team_dependency_ids)
        ]
        relationship_records = (() if dirty.get("_relationships_supplied") else
                                manager._records.capture_memberships(team_ids | team_dependency_ids))

        inbox_ids = (
            set(manager.teams) if full else set(dirty["inboxes"])
        ) - temporary_team_ids
        inboxes = {}
        for team_id in sorted(inbox_ids):
            team = manager.teams.get(team_id)
            if team is None:
                continue
            with team.inbox_lock:
                messages = tuple(dict(message) for message in dirty.get("team_inboxes", {}).get(team_id, team.message_inbox))
            inboxes[team_id] = {
                "messages": messages,
                "message_timestamp": now,
            }
        agent_inbox_ids = (
            set(agent_lookup) if full else set(dirty["agent_inboxes"])
        ) - temporary_agent_ids
        agent_inboxes = {}
        for agent_id in sorted(agent_inbox_ids):
            agent = agent_lookup.get(agent_id)
            if agent is None:
                continue
            read_times = dirty.get("_agent_inbox_reads", {}).get(agent_id)
            messages = manager._inbox.capture_messages(agent, read_times)
            agent_inboxes[agent_id] = {"messages": messages}
        proposal_ids = (
            set(manager.teams) if full else set(dirty["proposals"])
        ) - temporary_team_ids
        # A batch captured while an accepted replacement is settling must not
        # queue the old proposal snapshot behind its newer authoritative delta.
        proposal_ids.difference_update(manager._records.publishing_proposals - set(dirty.get("team_proposals", {})))
        proposals = {
            team_id: [
                {
                    "proposal_id": proposal_id,
                    **{
                        key: dict(value) if isinstance(value, dict) else value
                        for key, value in proposal.items()
                    },
                }
                for proposal_id, proposal in dirty.get("team_proposals", {}).get(team_id, manager.teams[team_id].proposals).items()
            ]
            for team_id in sorted(proposal_ids)
            if team_id in manager.teams
        }

        library_ids = (
            set(library_lookup) if full else set(dirty["libraries"])
        ) - temporary_library_ids
        library_metadata = dirty.get("library_metadata", {})
        library_lifecycles = dirty.get("library_lifecycles", {})
        # A concurrent file or registration delta may observe metadata before
        # publication. It can insert the library, but only the accepted metadata
        # delta or a full checkpoint can replace an existing team's description
        # and visibility.
        library_insert_ids = {
            lib_id for lib_id in library_ids
            if not full and lib_id in library_lookup and library_lookup[lib_id].library_kind == "team"
            and lib_id not in library_metadata
        }
        library_ids.difference_update(library_insert_ids)
        library_dependency_ids = {
            agent_lookup[agent_id].private_doc_library_id
            for agent_id in agent_dependency_ids
            if agent_id in agent_lookup and agent_lookup[agent_id].private_doc_library_id
        }
        if not full:
            library_dependency_ids.update(f"PDL-{agent_id}" for agent_id in memory_agent_ids)
            library_dependency_ids.update(f"DL-{team_id}" for team_id in memory_team_ids)
            library_dependency_ids.update(dirty.get("record_dependency_libraries", ()))
        required_memory_libraries = {
            f"PDL-{agent_id}" for agent_id in memory_agent_ids
        } | {f"DL-{team_id}" for team_id in memory_team_ids}
        missing_memory_libraries = required_memory_libraries - set(library_lookup)
        if missing_memory_libraries:
            raise StatePersistenceError(
                "Cannot persist episodic memory: missing DocLib dependencies: "
                + ", ".join(sorted(missing_memory_libraries))
            )
        library_dependency_ids.difference_update(library_ids | temporary_library_ids)
        serialized_libraries: Dict[str, Dict[str, Any]] = {}
        for lib_id in sorted(library_ids | library_dependency_ids | library_insert_ids):
            library = library_lookup.get(lib_id)
            if library is None:
                continue
            description, is_public = library_metadata.get(lib_id, (library.description, library.is_public_visible))
            serialized_libraries[lib_id] = {
                "lib_id": library.lib_id,
                "name": library.name,
                "owner_team_id": library.owner_team_id,
                "owner_agent_id": library.owner_agent_id,
                "library_kind": library.library_kind,
                "lifecycle_state": library_lifecycles.get(lib_id, library.lifecycle_state),
                "description": description,
                "is_public_visible": is_public,
            }
        libraries = [
            serialized_libraries[lib_id]
            for lib_id in sorted(library_ids)
            if lib_id in serialized_libraries
        ]
        library_dependencies = [
            {
                **serialized_libraries[lib_id],
                "files": dict(manager._library_files.get(lib_id, {})),
                "permissions": {path: dict(grants) for path, grants in manager.library_permissions.get(lib_id, {}).items()},
            }
            for lib_id in sorted(library_dependency_ids)
            if lib_id in serialized_libraries
        ]
        library_dependencies.extend(
            serialized_libraries[lib_id] for lib_id in sorted(library_insert_ids - library_dependency_ids)
        )

        permission_ids = (
            set(manager.libraries) if full else set(dirty["permissions"])
        ) - temporary_library_ids
        permissions = {
            lib_id: {
                path: dict(team_map)
                for path, team_map in manager.library_permissions.get(lib_id, {}).items()
            }
            for lib_id in permission_ids
        }
        link_ids = (
            set(manager.libraries) if full else set(dirty["links"])
        ) - temporary_library_ids
        links = {
            lib_id: {
                path: dict(target) for path, target in manager.library_links.get(lib_id, {}).items()
            }
            for lib_id in link_ids
        }

        file_changes = {
            lib_id: dict(changes)
            for lib_id, changes in dirty["file_changes"].items()
            if lib_id not in temporary_library_ids
        }
        if full:
            for lib_id in library_ids:
                file_changes[lib_id] = dict(manager._library_files.get(lib_id, {}))

        request_ids = (
            set(manager.broker.communication_requests)
            if full
            else set(dirty["communication_requests"])
        )
        request_ids.update(item["business_id"] for item in governance_cases if item["business_kind"] == "communication")
        approval_request_ids = (
            set(manager.broker.communication_requests)
            if full
            else set(dirty["communication_approvals"])
        )
        approval_request_ids.update(item["business_id"] for item in governance_cases if item["business_kind"] == "communication")
        agreement_ids = (
            set(manager.broker.agreements) if full else set(dirty["communication_agreements"])
        )
        peer_message_ids = (
            set(manager.broker.peer_messages) if full else set(dirty["peer_messages"])
        )
        communication_requests = [
            manager.broker.communication_requests[request_id].model_dump(mode="json")
            for request_id in sorted(request_ids)
            if request_id in manager.broker.communication_requests
        ]
        communication_approvals = [
            approval.model_dump(mode="json")
            for request_id in sorted(approval_request_ids)
            for approval in manager.broker.approvals_for_request(request_id)
        ]
        communication_ballots = [
            ballot.model_dump(mode="json")
            for request_id in sorted(approval_request_ids)
            for ballot in manager.broker.ballots.get(request_id, [])
        ]
        communication_agreements = [
            manager.broker.agreements[agreement_id].model_dump(mode="json")
            for agreement_id in sorted(agreement_ids)
            if agreement_id in manager.broker.agreements
        ]
        peer_messages = [
            manager.broker.peer_messages[message_id].model_dump(mode="json")
            for message_id in sorted(peer_message_ids)
            if message_id in manager.broker.peer_messages
        ]

        formation_request_ids = (
            set(formation_state["requests"])
            if full
            else set(dirty["formation_requests"])
        )
        formation_invitation_request_ids = (
            set(formation_state["requests"])
            if full
            else set(dirty["formation_invitations"])
        )
        formation_requests = [
            formation_state["requests"][request_id].model_dump(mode="json")
            for request_id in sorted(formation_request_ids)
            if request_id in formation_state["requests"]
        ]
        formation_invitations = []
        for request_id in sorted(formation_invitation_request_ids):
            if request_id not in formation_state["requests"]:
                continue
            formation_invitations.extend(
                invitation.model_dump(mode="json")
                for invitation in formation_state["invitations"].values()
                if invitation.request_id == request_id
            )
        formation_revisions = [
            revision.model_dump(mode="json")
            for revision in formation_state["revisions"].values()
            if full or revision.request_id in dirty["formation_revisions"]
        ]
        formation_decisions = [
            decision.model_dump(mode="json")
            for decision in formation_state["decisions"].values()
            if full or decision.request_id in dirty["formation_decisions"]
        ]
        formation_draft_ids = (
            set(formation_state["drafts"])
            if full
            else set(dirty["formation_drafts"])
        )
        formation_drafts = [
            formation_state["drafts"][draft_id].model_dump(mode="json")
            for draft_id in sorted(formation_draft_ids)
            if draft_id in formation_state["drafts"]
        ]

        snapshot = {
            "records": tuple({row.identity: row for row in (*manager._records.snapshot(), *relationship_records)}.values()) if full else tuple({row.identity: row for row in (*relationship_records, *execution_dependencies, *governance_dependencies)}.values()),
            "state_version": manager._state_version,
            "full": full,
            "episodic_memory_enabled": manager.config.episodic_memory.enabled,
            "configs": configs,
            "agents": agents,
            "agent_dependencies": agent_dependencies,
            "teams": teams,
            "team_dependencies": team_dependencies,
            "inboxes": inboxes,
            "agent_inboxes": agent_inboxes,
            "agent_inbox_dependencies": governance_mail_dependencies,
            "proposals": proposals,
            "formation_requests": formation_requests,
            "formation_invitations": formation_invitations,
            "formation_invitation_request_ids": tuple(
                sorted(formation_invitation_request_ids)
            ),
            "formation_revisions": formation_revisions,
            "formation_decisions": formation_decisions,
            "formation_drafts": formation_drafts,
            "communication_requests": communication_requests,
            "communication_approvals": communication_approvals,
            "communication_ballots": communication_ballots,
            "communication_agreements": communication_agreements,
            "peer_messages": peer_messages,
            "governance_cases": governance_cases,
            "migration_requests": migration_requests,
            **memory_records,
            "libraries": libraries,
            "library_dependencies": library_dependencies,
            "permissions": permissions,
            "links": links,
            "file_changes": file_changes,
            "deleted_agents": tuple(dirty["deleted_agents"]),
            "deleted_teams": tuple(dirty["deleted_teams"]),
            "deleted_libraries": tuple(dirty["deleted_libraries"]),
            "deleted_memory_references": tuple(
                dirty["deleted_memory_references"]
            ),
        }
        # Nested containers become immutable values; string/file bodies remain
        # lightweight references, and JSON encoding stays on the writer worker.
        return {key: value if key == "records" else freeze(value) for key, value in snapshot.items()}
