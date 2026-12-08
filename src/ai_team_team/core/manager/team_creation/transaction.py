"""AgentTeam creation workflow for TeamCreationTransactionMixin."""

import os
import shutil
import tempfile
from typing import Any, Dict, List, Optional, Tuple, Union


from ...agent import Agent
from ...exceptions import ToolPermissionError
from ...team import AgentTeam
from ...formation import TeamFormationRequest
from ..activity.values import identifier
from .publication import TeamCreationPublication


class TeamCreationTransactionMixin:
    def create_supervisory_team(self) -> AgentTeam:
        """Provision one audit-scoped AgentTeam through the normal staged transaction."""
        roles = [
            ("Auditor_Integrity_01", "Integrity_Auditor"),
            ("Auditor_Continuity_02", "Continuity_Auditor"),
            ("Auditor_Deadlock_03", "Deadlock_Auditor"),
        ]
        for index in range(len(roles), self.manager.config.min_subagent_team_size):
            roles.append((f"Auditor_Review_{index + 1:02d}", "Review_Auditor"))
        return self.create_immediate(
            creator=self.manager.root_ai,
            roles_and_presets=roles,
            preset_name="supervisor_audit",
            team_purpose="Assess one explicitly permitted Agent, AgentTeam, or ATT health evidence set.",
            system_instructions=(
                "You are a temporary restricted health-assessment AgentTeam. "
                "Use only admitted evidence and your predefined audit tools. "
                "Do not judge business quality, progress, or completion, and do not repair governance or permissions."
            ),
            team_kind="supervisory",
            parent_override=None,
            parent_override_provided=True,
        )

    def create_agent_team(
        self,
        creator: Any,
        member_count: int = 3,
        roles_and_presets: Optional[List[Tuple[str, str]]] = None,
        preset_name: str = "custom",
        system_instructions: str = "",
        team_purpose: str = "Unspecified team purpose",
        roles_and_models: Optional[Dict[str, str]] = None,
        member_configs: Optional[Dict[str, Dict[str, Any]]] = None,
        existing_members: Optional[List[Agent]] = None,
        existing_member_ids: Optional[List[str]] = None,
        is_public_visible: bool = False,
        initial_docs: Optional[Dict[str, str]] = None,
        initiating_agent: Optional[Agent] = None,
        initiator_joins: bool = False,
        unanimous_acceptance_action: str = "require_confirmation",
        late_join_policy: str = "disabled",
        task: Optional[str] = None,
        parent: Any = None,
        *,
        _defer_proposal_effects: bool = False,
    ) -> Union[AgentTeam, TeamFormationRequest]:
        """Creates an all-new team or opens consent for any existing identity."""
        if existing_members or existing_member_ids or initiator_joins:
            return self.manager._formations.propose_team_formation(
                creator=creator,
                member_count=member_count,
                roles_and_presets=roles_and_presets,
                preset_name=preset_name,
                system_instructions=system_instructions,
                team_purpose=team_purpose,
                roles_and_models=roles_and_models,
                member_configs=member_configs,
                existing_members=existing_members,
                existing_member_ids=existing_member_ids,
                is_public_visible=is_public_visible,
                initial_docs=initial_docs,
                initiating_agent=initiating_agent,
                initiator_joins=initiator_joins,
                unanimous_acceptance_action=unanimous_acceptance_action,
                late_join_policy=late_join_policy,
                task=task,
                parent=parent,
                _emit_event=not _defer_proposal_effects,
                _schedule_auto_create=not _defer_proposal_effects,
            )
        return self.create_immediate(
            creator=creator,
            member_count=member_count,
            roles_and_presets=roles_and_presets,
            preset_name=preset_name,
            system_instructions=system_instructions,
            team_purpose=team_purpose,
            roles_and_models=roles_and_models,
            member_configs=member_configs,
            is_public_visible=is_public_visible,
            initial_docs=initial_docs,
            parent=parent,
            task=task,
        )

    async def create_committed(self, creator, **options) -> AgentTeam | TeamFormationRequest:
        """Create through the same provisional publication used by accepted formations."""
        manager = self.manager
        formations = manager._formations
        actor = manager._active_tool_agent.get()
        team_scope = manager._active_team.get() if actor is not None else None

        def validate_invocation():
            if actor is None:
                return
            formations._require_active_agent(actor)
            if (not manager.config.enable_dynamic_delegation or creator is not (team_scope or actor)
                    or options.get("initiating_agent") not in (None, actor)):
                raise ToolPermissionError("Team creation requires the current Agent and enabled delegation.")
            if team_scope is not None:
                manager._topology.require_available(team_scope)
                if actor not in team_scope.members:
                    raise ToolPermissionError("Team creation requires current creator-team membership.")

        async with manager._formation_operation(), formations.stage() as candidate:
            validate_invocation()
            result = self.create_agent_team(creator, **options, _defer_proposal_effects=True)
            publication = result._creation_publication if isinstance(result, AgentTeam) else None
            operation_id = identifier("TEAM-CREATION")

            def validate_authority():
                validate_invocation()
                if isinstance(result, TeamFormationRequest):
                    formations._require_proposal_authority(result)
                    self._resolve_existing_team_members(None, result.invitee_agent_ids)
                    self.validate_creation_models(result.roles_and_models, result.member_configs)

            try:
                await manager._commit_dirty_state(candidate.dirty, operation_id=operation_id,
                    authority_check=validate_authority)
            finally:
                if operation_id in manager._records.receipts:
                    if isinstance(result, AgentTeam):
                        self.finish_creation(result)
                    else:
                        formations.announce_proposal(result)
                elif publication is not None:
                    publication.rollback()
                    for event_id in candidate.dirty["memory_events"]:
                        manager._memory.discard_unpersisted_event(event_id)
        return result

    def bootstrap_agent_team(self, creator: Any, **kwargs: Any) -> AgentTeam:
        """Trusted host-only topology bootstrap that bypasses interactive consent explicitly."""
        reserved = {
            "authorized_existing",
            "parent_override",
            "parent_override_provided",
            "required_creator_member_agent_id",
            "record_registration_events",
        }.intersection(kwargs)
        if reserved:
            raise TypeError(
                "Trusted bootstrap does not accept internal transaction controls: "
                + ", ".join(sorted(reserved))
            )
        team = self.create_immediate(
            creator=creator,
            authorized_existing=True,
            **kwargs,
        )
        manager = self.manager
        creator_kind = "agent_team" if isinstance(creator, AgentTeam) else "agent"
        creator_id = creator.team_id if isinstance(creator, AgentTeam) else creator.agent_id
        event = manager._memory.record_event(
            "trusted_team_bootstrap",
            agent=None,
            team=team,
            payload={
                "team_id": team.team_id,
                "member_count": len(team.members),
                "creator_kind": creator_kind,
                "creator_id": creator_id,
            },
            persist=False,
            inherit_context=False,
        )
        manager._auto_save(memory_events={event.event_id})
        manager._emit_callback(
            "on_system_event",
            "trusted_team_bootstrap",
            {
                "team_id": team.team_id,
                "member_count": len(team.members),
                "creator_kind": creator_kind,
                "creator_id": creator_id,
            },
        )
        return team

    def create_immediate(
        self,
        creator: Any,
        member_count: int = 3,
        roles_and_presets: Optional[List[Tuple[str, str]]] = None,
        preset_name: str = "custom",
        system_instructions: str = "",
        team_purpose: str = "Unspecified team purpose",
        roles_and_models: Optional[Dict[str, str]] = None,
        member_configs: Optional[Dict[str, Dict[str, Any]]] = None,
        existing_members: Optional[List[Agent]] = None,
        existing_member_ids: Optional[List[str]] = None,
        is_public_visible: bool = False,
        initial_docs: Optional[Dict[str, str]] = None,
        *,
        authorized_existing: bool = False,
        parent_override: Optional[AgentTeam] = None,
        parent_override_provided: bool = False,
        required_creator_member_agent_id: Optional[str] = None,
        record_registration_events: bool = True,
        team_kind: str = "ordinary",
        parent: Any = None,
        task: Optional[str] = None,
    ) -> AgentTeam:
        """Stages off-registry objects and atomically publishes one AgentTeam."""
        manager = self.manager
        if task is not None and not isinstance(task, str):
            raise TypeError("Initial work must be explicit text.")
        if parent_override_provided:
            if parent is not None:
                raise ValueError("Specify one explicit parent only.")
            parent = parent_override
        parent_override = manager._topology.resolve_parent(parent)
        if team_kind == "ordinary":
            self.validate_creation_depth(parent_override)
        parent_override_provided = True
        manager._resources.check_authority()
        if manager._restore_in_progress:
            raise RuntimeError("ATTManager is restoring state and rejects new teams.")
        if (existing_members or existing_member_ids) and not authorized_existing:
            raise PermissionError(
                "Existing Agents require a formation invitation or the explicit trusted bootstrap API."
            )
        if manager._closing:
            raise RuntimeError("ATTManager is closing and rejects new teams.")
        if team_kind not in {"ordinary", "supervisory"}:
            raise ValueError("team_kind must be ordinary or supervisory.")
        if team_kind == "supervisory" and (
            creator is not manager.root_ai
            or not parent_override_provided
            or parent_override is not None
            or existing_members
            or existing_member_ids
            or is_public_visible
        ):
            raise ValueError("A supervisory team must be a private, root-created system leaf.")
        manager._validate_team_creation_inputs(
            creator=creator,
            member_count=member_count,
            roles_and_presets=roles_and_presets,
            roles_and_models=roles_and_models,
            member_configs=member_configs,
            existing_members=existing_members,
            existing_member_ids=existing_member_ids,
            initial_docs=initial_docs,
            preset_name=preset_name,
            system_instructions=system_instructions,
            team_purpose=team_purpose,
            is_public_visible=is_public_visible,
        )
        managed_root = os.path.join(
            os.path.realpath(os.path.abspath(manager.config.workspace_root)),
            ".att_doc_libs",
        )
        if os.path.lexists(managed_root) and os.path.islink(managed_root):
            raise PermissionError("The managed DocLib root cannot be a symlink.")
        os.makedirs(managed_root, exist_ok=True)
        staging_root = tempfile.mkdtemp(prefix=".att-team-stage-", dir=managed_root)
        published: List[Tuple[str, Optional[str]]] = []
        publication = None
        stage: Optional[Dict[str, Any]] = None
        registration_event_ids: set[str] = set()
        try:
            stage = manager._create_agent_team(
                creator=creator,
                member_count=member_count,
                roles_and_presets=roles_and_presets,
                preset_name=preset_name,
                system_instructions=system_instructions,
                team_purpose=team_purpose,
                roles_and_models=roles_and_models,
                member_configs=member_configs,
                existing_members=existing_members,
                existing_member_ids=existing_member_ids,
                is_public_visible=is_public_visible,
                initial_docs=initial_docs,
                parent_override=parent_override,
                parent_override_provided=parent_override_provided,
                required_creator_member_agent_id=required_creator_member_agent_id,
                staging_root=staging_root,
                team_kind=team_kind,
            )
            stage["model_aliases"] = frozenset((roles_and_models or {}).values()) | {
                values["model"] for values in (member_configs or {}).values() if values.get("model") is not None
            }
            with manager._resources.topology_mutation(), manager._snapshot_lock:
                manager._validate_team_creation_commit(stage)
                publication = TeamCreationPublication(manager, stage)
                try:
                    published = manager._publish_new_staged_libraries(stage["libraries"], managed_root)
                    manager.libraries.update(stage["libraries"])
                    for library in stage["libraries"].values():
                        manager._resources.bind(library)
                    manager._library_files.update(stage["library_files"])
                    for agent in stage["new_agents"]:
                        manager.register_agent(agent, auto_save=False)
                    team = stage["team"]
                    batch = manager._persistence_batch.get()
                    team._publication_pending = bool(batch and batch.get("_provisional"))
                    team._creation_publication = publication if team._publication_pending else None
                    team._provisional_agent_ids = frozenset(agent.agent_id for agent in stage["new_agents"])
                    manager.teams[team.team_id] = team
                    if task:
                        manager._formations.prepare_initial_instructions(team, task)
                    parent = stage["parent"]
                    if isinstance(parent, AgentTeam):
                        manager._team_parent_map[team.team_id] = parent.team_id
                        parent.add_child_team(team)
                    if team_kind == "ordinary":
                        if not team._publication_pending:
                            manager._records.capture_memberships({team.team_id})
                        if record_registration_events:
                            for agent in stage["new_agents"]:
                                event = manager._memory.record_event(
                                    "agent_registered", agent=agent, payload={"lifecycle_state": "active"},
                                    persist=False, inherit_context=False, staged=team._publication_pending,
                                )
                                registration_event_ids.add(event.event_id)
                        manager._auto_save(
                            configs=True,
                            agents={agent.agent_id for agent in stage["new_agents"]},
                            teams={team.team_id} | ({team.parent_team.team_id} if team.parent_team else set()),
                            libraries=set(stage["libraries"]),
                            file_changes={lib_id: files for lib_id, files in stage["library_files"].items() if files},
                            memory_events=registration_event_ids,
                            agent_inboxes={member.agent_id for member in team.members} if task else set(),
                        )
                except BaseException:
                    # Keep rollback in the same publication critical section;
                    # directory readers must never see uncommitted Agents.
                    for event_id in registration_event_ids:
                        manager._memory.discard_unpersisted_event(event_id)
                    if published:
                        manager._rollback_published_libraries(published)
                        published = []
                    publication.rollback()
                    publication = None
                    raise
            manager._discard_library_backups(published)
        except Exception:
            if published:
                manager._rollback_published_libraries(published)
            if publication is not None:
                publication.rollback()
            raise
        finally:
            shutil.rmtree(staging_root, ignore_errors=True)

        if not team._publication_pending:
            self.finish_creation(team)
            if task and team.team_kind == "ordinary":
                manager._formations.schedule_initial_arrivals(team)
        return team

    def finish_creation(self, team):
        self.manager.logger.info("Successfully spawned AgentTeam %s with %s members.", team.team_id, len(team.members))
