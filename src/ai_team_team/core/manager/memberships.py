"""Membership proposals, ballot visibility, and accepted relationship effects."""

from ..adapters import HandlerClientAdapter, ManagerDefaultClientAdapter
from ..agent import Agent
from ..exceptions import ToolArgumentError, ToolBusinessError, ToolPermissionError
from ..membership import MEMBERSHIP_VOTE_CHOICES, MEMBERSHIP_VOTE_MAIL, MembershipVoteVisibility, membership_majority
from .messaging.base import identity


class MembershipService:
    def __init__(self, manager):
        self.manager = manager

    def require_voter(self, team, actor):
        manager = self.manager
        manager._activity.check_open()
        if not manager.config.enable_membership_voting:
            raise ToolPermissionError("Membership voting is disabled.")
        try:
            actor = manager._messaging.actor(actor)
            if manager._messaging.team(team.team_id, actor) is not team:
                raise PermissionError("The selected AgentTeam is obsolete.")
        except PermissionError as error:
            raise ToolPermissionError(
                "Only an active team member in the current AgentTeam scope can access membership votes."
            ) from error
        return actor

    @staticmethod
    def proposal_for(proposals, proposal_id, *, active_only=False):
        proposal = proposals.get(proposal_id)
        if proposal is None:
            raise ToolBusinessError(f"Proposal {proposal_id!r} was not found in the current AgentTeam.")
        if active_only and proposal["status"] != "active":
            raise ToolBusinessError(f"Proposal {proposal_id!r} is already closed with status {proposal['status']!r}.")
        return proposal

    @staticmethod
    def current_votes(team, proposal):
        votes = proposal["votes"]
        return {member.agent_id: votes[member.agent_id] for member in team.members if member.agent_id in votes}

    @staticmethod
    def summary(proposal_id, proposal):
        visibility = MembershipVoteVisibility.model_validate(proposal["proposed_details"].get("ballot_visibility", {}))
        return {
            "proposal_id": proposal_id,
            "action": proposal["action"],
            "target": proposal["target"],
            "status": proposal["status"],
            "initiator_type": proposal["initiator_type"],
            "initiator_name": proposal["initiator_name"],
            **visibility.model_dump(),
        }

    async def list_votes(self, team, actor, *, active_only):
        async with team.state_lock:
            self.require_voter(team, actor)
            return {"proposals": [
                self.summary(proposal_id, proposal)
                for proposal_id, proposal in team.proposals.items()
                if not active_only or proposal["status"] == "active"
            ]}

    async def inspect_vote(self, team, actor, proposal_id):
        async with team.state_lock:
            actor = self.require_voter(team, actor)
            proposal = self.proposal_for(team.proposals, proposal_id)
            details = proposal["proposed_details"]
            votes = proposal["votes"]
            result = self.summary(proposal_id, proposal)
            result["team_id"] = team.team_id
            result["rationale"] = proposal["rationale"]
            result["proposed_details"] = {
                key: details[key] for key in ("model", "role_description", "system_instructions") if key in details
            }
            own = votes.get(actor.agent_id)
            result["own_ballot"] = self.ballot_view(own) if own is not None else None
            active = proposal["status"] == "active"
            result["votes_visible"] = result["show_votes_during" if active else "show_votes_after"]
            if not result["votes_visible"]:
                return result
            if active:
                counted = self.current_votes(team, proposal)
                result["participation"] = {"voted": len(counted), "eligible": len(team.members)}
            else:
                counted = {owner: votes[owner] for owner in details.get("final_tally_voter_ids", votes)}
                tally = dict.fromkeys(MEMBERSHIP_VOTE_CHOICES, 0)
                for ballot in counted.values():
                    tally[ballot["vote"]] += 1
                result["tally"] = tally
            result["public_ballots"] = [
                {"voter_agent_id": owner, "voter_name": self.manager._agents_by_id[owner].name, **self.ballot_view(ballot)}
                for owner, ballot in sorted(counted.items()) if ballot["public"] is True
            ]
            return result

    @staticmethod
    def ballot_view(ballot):
        return {"vote": ballot["vote"], "public": ballot["public"], "rationale": ballot.get("rationale", "")}

    def vote_mail_specs(self, team_id, proposals, members):
        """Address one notice per proposal and member who has yet to vote."""
        if not self.manager.config.enable_membership_voting:
            return
        pending = {proposal_id: proposal for proposal_id, proposal in proposals.items()
                   if proposal["status"] == "active" and "ballot_visibility" in proposal["proposed_details"]}
        if not pending:
            return
        for member in members:
            with member.inbox_lock:
                delivered = {mail["payload"]["proposal_id"] for mail in member.agent_inbox
                             if mail["message_type"] == MEMBERSHIP_VOTE_MAIL
                             and mail["payload"]["team_id"] == team_id}
            for proposal_id, proposal in pending.items():
                if proposal_id not in delivered and member.agent_id not in proposal["votes"]:
                    yield member.agent_id, MEMBERSHIP_VOTE_MAIL, {"team_id": team_id, "proposal_id": proposal_id}

    async def initiate_vote(
        self, team, actor, *, action, target, rationale, initiator_type, proposed_details, visibility,
    ):
        if action not in {"add", "remove"}:
            raise ToolArgumentError("action must be 'add' or 'remove'.")
        if initiator_type not in {"individual", "AT"}:
            raise ToolArgumentError("initiator_type must be 'individual' or 'AT'.")
        if action == "add" and proposed_details:
            alias = proposed_details.get("model")
            if (alias and alias != "default" and alias not in self.manager.llm_clients
                    and alias not in self.manager.model_configs):
                available = sorted(set(self.manager.llm_clients) | set(self.manager.model_configs))
                raise ToolArgumentError(f"Model {alias!r} is not registered. Available models: {available}.")

        proposal_id = identity("VP")
        async with self.manager._messaging.membership_transaction(team, actor=actor) as change:
            actor = self.require_voter(team, actor)
            votes = {}
            if initiator_type == "individual":
                votes[actor.agent_id] = {"vote": "Agree", "public": True, "rationale": "Initiated proposal."}
            proposal = {
                "proposal_id": proposal_id,
                "action": action,
                "target": target,
                "rationale": rationale,
                "initiator_type": initiator_type,
                "initiator_name": actor.name if initiator_type == "individual" else "AT",
                "initiator_agent_id": actor.agent_id,
                "votes": votes,
                "status": "active",
                "proposed_details": {**(proposed_details or {}), "ballot_visibility": visibility.model_dump()},
            }
            change.proposals[proposal_id] = proposal
            change.mail_specs.extend(
                self.vote_mail_specs(team.team_id, {proposal_id: proposal}, change.members)
            )
        return f"Vote proposal '{proposal_id}' successfully initiated. Eligible members can inspect it and decide whether to cast_vote."

    async def set_visibility(self, team, actor, proposal_id, *, show_votes_during, show_votes_after):
        async with self.manager._messaging.membership_transaction(team, actor=actor) as change:
            actor = self.require_voter(team, actor)
            proposal = self.proposal_for(change.proposals, proposal_id, active_only=True)
            if proposal.get("initiator_agent_id") != actor.agent_id:
                raise ToolPermissionError("Only the initiating Agent can change ballot visibility.")
            details = proposal["proposed_details"]
            options = MembershipVoteVisibility.model_validate(details.get("ballot_visibility", {})).model_dump()
            if show_votes_during is not None:
                options["show_votes_during"] = show_votes_during
            if show_votes_after is not None:
                options["show_votes_after"] = show_votes_after
            details["ballot_visibility"] = options
            return self.summary(proposal_id, proposal)

    async def cast_vote(self, team, actor, proposal_id, vote, public, rationale):
        async with self.manager._messaging.membership_transaction(team, actor=actor) as change:
            actor = self.require_voter(team, actor)
            proposal = self.proposal_for(change.proposals, proposal_id, active_only=True)
            if vote not in MEMBERSHIP_VOTE_CHOICES:
                raise ToolArgumentError("vote must be 'Agree', 'Disagree', or 'Abstain'.")
            votes = proposal["votes"]
            ballot = {"vote": vote, "public": public, "rationale": rationale}
            existing = votes.get(actor.agent_id)
            if existing is None:
                votes[actor.agent_id] = ballot
            counted = self.current_votes(team, proposal)
            complete = len(counted) == len(team.members)
            # After a departure, an identical explicit submission can resolve a
            # now-complete proposal without adding or rewriting any ballot.
            if existing is not None and (self.ballot_view(existing) != ballot or not complete):
                raise ToolBusinessError(f"Member {actor.name!r} has already voted.")
            if not complete:
                return f"Successfully cast vote on proposal '{proposal_id}'."

            proposal["proposed_details"]["final_tally_voter_ids"] = sorted(counted)
            agrees = sum(ballot["vote"] == "Agree" for ballot in counted.values())
            if not membership_majority(agrees, len(counted)):
                proposal["status"] = "rejected"
                return f"Proposal '{proposal_id}' rejected."
            proposal["status"] = "approved"
            effect = self.execute_approved(change, team, proposal)
            return f"Proposal '{proposal_id}' {proposal['status']}. {effect}"

    async def retract_vote(self, team, actor, proposal_id):
        async with self.manager._messaging.membership_transaction(team, actor=actor) as change:
            actor = self.require_voter(team, actor)
            proposal = self.proposal_for(change.proposals, proposal_id, active_only=True)
            if proposal["initiator_type"] == "individual" and proposal["initiator_agent_id"] != actor.agent_id:
                raise ToolPermissionError(f"Only the initiator {proposal['initiator_name']!r} can retract this proposal.")
            proposal["status"] = "retracted"
            proposal["proposed_details"]["final_tally_voter_ids"] = sorted(self.current_votes(team, proposal))
        return f"Successfully retracted proposal '{proposal_id}'."

    def execute_approved(self, change, team, proposal):
        """Stage effects now; no discussion boundary or person's owned-field edit."""
        if proposal.get("status") != "approved":
            raise ValueError("Only an approved proposal can publish membership effects.")
        details = proposal.setdefault("proposed_details", {})
        if details.get("executed") is True:
            return "The approved proposal was already executed."
        details["executed"] = True
        action, target = proposal["action"], proposal["target"]
        if action == "add":
            alias = details.get("model") or "default"
            if alias == "default":
                client = ManagerDefaultClientAdapter(self.manager)
            elif alias in self.manager.llm_clients:
                client = self.manager.llm_clients[alias]
            elif alias in self.manager.model_configs and self.manager.generator_handler:
                client = HandlerClientAdapter(alias, self.manager.generator_handler)
                client._supports_native = self.manager.model_configs[alias].get("supports_native_tool_calling") is True
            else:
                proposal["status"] = "rejected"
                return "The proposed model alias is not available."
            person = Agent(self.manager.unique_agent_name(f"Dynamic_{target}", team), target, client,
                role_description=details.get("role_description", ""),
                system_instructions=details.get("system_instructions", ""))
            change.register_agent(person)
            change.members.append(person)
            return f"Added new member '{person.name}' to the team."
        if action != "remove":
            proposal["status"] = "rejected"
            return "Unknown membership action."
        person = next((member for member in change.members if member.name == target), None)
        if person is None or len(change.members) <= self.manager.config.min_subagent_team_size:
            proposal["status"] = "rejected"
            return "The member is unavailable or removal would violate minimum team size."
        change.members.remove(person)
        return f"Removed member '{person.name}' from the team."

    async def apply_approved_proposals(self, team):
        """Host recovery adapter for explicitly stored, unexecuted approved effects."""
        if self.manager._active_tool_agent.get() is not None:
            raise PermissionError("Tools apply their own ballot effects in the same transaction.")
        async with self.manager._messaging.membership_transaction(team) as change:
            for proposal in change.proposals.values():
                if proposal.get("status") == "approved" and not proposal.get("proposed_details", {}).get("executed"):
                    self.execute_approved(change, team, proposal)
