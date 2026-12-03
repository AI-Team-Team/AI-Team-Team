"""AgentTeam membership administration and voting tools."""

from typing import Any, Dict, Optional

from ..core.exceptions import ToolArgumentError, ToolBusinessError, ToolPermissionError
from ..core.membership import MembershipVoteVisibility
from .context import _resolve_actual_agent, _resolve_actual_team
from .contract import Tool
from .models import MembershipProposalArguments


def build_membership_tools(att_manager: Any, caller_node: Any) -> Dict[str, Tool]:
    def parent_authority(team_id):
        if not att_manager:
            raise ToolBusinessError("ATTManager is not available in tools context.")
        child = att_manager.teams.get(team_id)
        if child is None:
            raise ToolBusinessError(f"Team {team_id!r} was not found.")
        parent = _resolve_actual_team(caller_node, att_manager)
        actor = _resolve_actual_agent(caller_node, att_manager)
        if parent is None:
            raise ToolPermissionError("The active AgentTeam could not be resolved.")
        position_revision = child._position_revision

        def validate():
            try:
                att_manager._topology.require_available(parent)
                att_manager._topology.require_available(child)
            except ValueError as error:
                raise ToolPermissionError(str(error)) from error
            if child.parent_team is not parent:
                raise ToolPermissionError(f"AgentTeam {parent.team_id!r} is not the parent of child {team_id!r}.")
            if child._position_revision != position_revision:
                raise ToolPermissionError("The child's position changed before membership acceptance.")
            if (att_manager._active_tool_agent.get() is not None and att_manager._active_team.get() is not parent
                    or actor is not None and (att_manager._agents_by_id.get(actor.agent_id) is not actor
                        or actor.lifecycle_state != "active" or actor not in parent.members)):
                raise ToolPermissionError("Parent administration requires a current active parent-team member.")

        validate()
        return child, actor, validate

    async def add_team_member(team_id: str, role_name: str, model_name: str, role_description: str, system_instructions: str) -> str:
        """Administratively adds a new member to a child team."""
        child, actor, validate = parent_authority(team_id)

        from ..core import Agent
        client = None
        if model_name and model_name != "default":
            if model_name in att_manager.llm_clients:
                client = att_manager.llm_clients[model_name]
            elif model_name in att_manager.model_configs and att_manager.generator_handler:
                from ..core import HandlerClientAdapter
                client = HandlerClientAdapter(model_name, att_manager.generator_handler)
                client._supports_native = (
                    att_manager.model_configs.get(model_name, {}).get(
                        "supports_native_tool_calling"
                    )
                    is True
                )
            else:
                available = list(att_manager.model_configs.keys()) + list(att_manager.llm_clients.keys())
                raise ToolArgumentError(
                    f"Model {model_name!r} is not registered. Available models: {available}."
                )
        else:
            from ..core import ManagerDefaultClientAdapter
            client = ManagerDefaultClientAdapter(att_manager)
            
        async with att_manager._messaging.membership_transaction(child, actor=actor, authority_check=validate) as change:
            new_agent = Agent(
                name=att_manager.unique_agent_name(
                    f"Dynamic_{role_name}", child
                ),
                role=role_name,
                llm_client=client,
                role_description=role_description,
                system_instructions=system_instructions
            )
            if any(member.name == new_agent.name for member in child.members):
                raise ToolBusinessError(f"Member {new_agent.name!r} already exists.")
            change.register_agent(new_agent)
            change.members.append(new_agent)
        return f"Successfully added new member '{new_agent.name}' (Role: {role_name}) to team '{team_id}'."

    async def remove_team_member(team_id: str, agent_name: str) -> str:
        """Administratively removes a member from a child team."""
        child, actor, validate_parent = parent_authority(team_id)

        def validate():
            validate_parent()
            min_size = att_manager.config.min_subagent_team_size
            if len(child.members) <= min_size:
                raise ToolBusinessError(
                    f"AgentTeam {team_id!r} must maintain at least {min_size} members."
                )

        async with att_manager._messaging.membership_transaction(child, actor=actor, authority_check=validate) as change:
            target_agent = None
            for m in child.members:
                if m.name == agent_name:
                    target_agent = m
                    break
            if not target_agent:
                raise ToolBusinessError(
                    f"Member {agent_name!r} was not found in AgentTeam {team_id!r}."
                )

            change.members.remove(target_agent)
        return f"Successfully removed member '{agent_name}' from team '{team_id}'."

    def vote_context():
        if att_manager is None or not att_manager.config.enable_membership_voting:
            raise ToolPermissionError("Membership voting is disabled.")
        actor = _resolve_actual_agent(caller_node, att_manager)
        team = (
            att_manager._active_team.get()
            if att_manager._active_tool_agent.get() is not None
            else _resolve_actual_team(caller_node, att_manager)
        )
        if team is None:
            raise ToolPermissionError("Only an active team member in the current AgentTeam scope can access membership votes.")
        return team, actor

    async def initiate_membership_vote(
        action: str,
        target: str,
        rationale: str,
        initiator_type: str = "individual",
        proposed_details: Optional[Dict[str, Any]] = None,
        show_votes_during: bool = True,
        show_votes_after: bool = True,
    ) -> str:
        team, actor = vote_context()
        return await att_manager._membership.initiate_vote(
            team, actor, action=action, target=target, rationale=rationale,
            initiator_type=initiator_type, proposed_details=proposed_details,
            visibility=MembershipVoteVisibility(show_votes_during=show_votes_during, show_votes_after=show_votes_after),
        )

    async def cast_vote(proposal_id: str, vote: str, public: bool = True, rationale: str = "") -> str:
        team, actor = vote_context()
        return await att_manager._membership.cast_vote(team, actor, proposal_id, vote, public, rationale)

    async def retract_membership_vote(proposal_id: str) -> str:
        team, actor = vote_context()
        return await att_manager._membership.retract_vote(team, actor, proposal_id)

    async def list_membership_votes(active_only: bool = True) -> dict:
        """Lists membership proposals and both visibility settings in the current AgentTeam."""
        team, actor = vote_context()
        return await att_manager._membership.list_votes(team, actor, active_only=active_only)

    async def inspect_membership_vote(proposal_id: str) -> dict:
        """Inspects a current-team proposal, your own ballot, and any voting details currently open to members."""
        team, actor = vote_context()
        return await att_manager._membership.inspect_vote(team, actor, proposal_id)

    async def set_membership_vote_visibility(
        proposal_id: str,
        show_votes_during: Optional[bool] = None,
        show_votes_after: Optional[bool] = None,
    ) -> dict:
        """Changes either visibility setting on your own active proposal. Omitted settings keep their values."""
        team, actor = vote_context()
        return await att_manager._membership.set_visibility(
            team, actor, proposal_id, show_votes_during=show_votes_during, show_votes_after=show_votes_after,
        )

    tools = {
        "add_team_member": Tool(
            "add_team_member",
            "Administratively adds a new member to a child team. Arguments: team_id (str), role_name (str), model_name (str), role_description (str), system_instructions (str)",
            add_team_member,
        ),
        "remove_team_member": Tool(
            "remove_team_member",
            "Administratively removes a member from a child team. Arguments: team_id (str), agent_name (str)",
            remove_team_member,
        ),
        "initiate_membership_vote": Tool(
            "initiate_membership_vote",
            "Proposes a membership change and sends ordinary system mail to eligible voters. "
            "Choose independent visibility settings for voting in progress and after closure.",
            initiate_membership_vote,
            schema=MembershipProposalArguments,
            prompt_schema_mode="full",
            examples=[
                {
                    "action": "add",
                    "target": "Security Reviewer",
                    "rationale": "The team needs an independent security review.",
                    "proposed_details": {
                        "model": "default",
                        "role_description": "Review security boundaries.",
                    },
                }
            ],
        ),
        "cast_vote": Tool(
            "cast_vote",
            "Casts Agree, Disagree, or Abstain on an active proposal. A public ballot can show your identity, choice, "
            "and rationale when query access is open. A private ballot is individually visible only to you.",
            cast_vote,
        ),
        "retract_membership_vote": Tool(
            "retract_membership_vote",
            "Withdraws an active individual proposal you initiated or a proposal initiated by your current AgentTeam.",
            retract_membership_vote,
        ),
        "list_membership_votes": Tool(list_membership_votes),
        "inspect_membership_vote": Tool(inspect_membership_vote),
        "set_membership_vote_visibility": Tool(set_membership_vote_visibility),
    }
    return tools

