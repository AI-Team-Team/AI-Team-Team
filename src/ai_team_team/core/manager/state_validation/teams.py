"""Team, proposal, and topology validation for restored state."""

import json
from typing import Dict, Optional, Set

from pydantic import ValidationError

from ...exceptions import StateRestoreError
from ...membership import MEMBERSHIP_VOTE_CHOICES, MembershipVoteVisibility, membership_majority
from .payload import StateValidationPayload


def validate_teams(
    payload: StateValidationPayload,
    agent_id_set: Set[str],
    active_agent_ids: Set[str],
) -> Set[str]:
    """Validate teams and return the complete team identifier set."""
    team_ids = [row.get("team_id") for row in payload.teams]
    if None in team_ids or len(team_ids) != len(set(team_ids)):
        raise StateRestoreError("Team identifiers are missing or duplicated.")
    team_id_set = set(team_ids)

    for row in payload.agents:
        messages = row.get("messages", [])
        if not isinstance(messages, list):
            raise StateRestoreError(f"Agent {row.get('agent_id')!r} has invalid message history.")
        for message in messages:
            if not isinstance(message, dict):
                raise StateRestoreError(f"Agent {row.get('agent_id')!r} has a malformed message.")
            message_team_id = message.get("team_id")
            if message_team_id is not None and message_team_id not in team_id_set:
                raise StateRestoreError(
                    f"Agent {row.get('agent_id')!r} message references "
                    f"missing team {message_team_id!r}."
                )

    parent_map: Dict[str, Optional[str]] = {}
    for row in payload.teams:
        team_id = row["team_id"]
        inbox = row.get("inbox")
        if not isinstance(inbox, list) or any(not isinstance(message, dict) for message in inbox):
            raise StateRestoreError(f"Team {team_id!r} has an invalid inbox.")
        if type(row.get("position_revision")) is not int or row["position_revision"] < 1:
            raise StateRestoreError("An organizational position requires a positive strict revision.")
        if row.get("lifecycle_state", "active") not in {"active", "dissolved"}:
            raise StateRestoreError("Invalid AgentTeam lifecycle state.")
        if row.get("lifecycle_state") == "dissolved" and row.get("members"):
            raise StateRestoreError("A dissolved AgentTeam cannot retain current memberships.")
        team_kind = row.get("team_kind")
        if team_kind != "ordinary":
            raise StateRestoreError(
                f"Team {team_id!r} has invalid persisted kind {team_kind!r}; "
                "audit-scoped supervisory teams cannot be restored."
            )
        try:
            json.loads(row.get("status_map") or "{}")
        except Exception as exc:
            raise StateRestoreError(f"Team {team_id!r} contains invalid JSON metadata.") from exc
        missing_members = sorted(set(row.get("members", [])) - active_agent_ids)
        if missing_members:
            raise StateRestoreError(
                f"Team {team_id!r} references missing members: " + ", ".join(missing_members)
            )
        if len(row.get("members", [])) != len(set(row.get("members", []))):
            raise StateRestoreError(f"Team {team_id!r} contains duplicate members.")
        parent_id = row.get("parent_team_id")
        if parent_id is not None and parent_id not in team_id_set:
            raise StateRestoreError(f"Team {team_id!r} references missing parent {parent_id!r}.")
        parent_map[team_id] = parent_id
        parent_agent_id = row.get("parent_agent_id")
        if parent_agent_id is not None and (parent_agent_id not in agent_id_set or parent_id is not None
                or row.get("lifecycle_state", "active") == "active" and parent_agent_id not in active_agent_ids):
            raise StateRestoreError("A current Agent parent must be active and exclusive.")
        if row.get("lifecycle_state", "active") == "active" and parent_id is not None and any(parent["team_id"] == parent_id and parent.get("lifecycle_state", "active") != "active" for parent in payload.teams):
            raise StateRestoreError("A current AgentTeam parent cannot be dissolved.")
        _validate_team_creator(row, agent_id_set, team_id_set)
        for proposal in row.get("proposals", []):
            _validate_proposal(proposal, team_id, agent_id_set)

    _validate_acyclic_topology(team_id_set, parent_map)
    return team_id_set


def _validate_team_creator(row: dict, active_agent_ids: Set[str], team_id_set: Set[str]) -> None:
    team_id = row["team_id"]
    creator_type = row.get("creator_type")
    creator_id = row.get("creator_id")
    if creator_type == "agent":
        valid_creator = creator_id in active_agent_ids
    elif creator_type == "team":
        valid_creator = creator_id in team_id_set and creator_id != team_id
    else:
        valid_creator = False
    if not valid_creator:
        raise StateRestoreError(
            f"Team {team_id!r} has invalid creator reference {creator_type!r}:{creator_id!r}."
        )


def _validate_proposal(proposal: dict, team_id: str, agent_id_set: Set[str]) -> None:
    proposal_id = proposal.get("proposal_id")
    if proposal.get("action") not in {"add", "remove"}:
        raise StateRestoreError(
            f"Proposal {proposal_id!r} has invalid action {proposal.get('action')!r}."
        )
    if proposal.get("status") not in {
        "active",
        "approved",
        "rejected",
        "retracted",
    }:
        raise StateRestoreError(
            f"Proposal {proposal_id!r} has invalid status {proposal.get('status')!r}."
        )
    details = proposal.get("proposed_details", {})
    if not isinstance(details, dict):
        raise StateRestoreError(f"Proposal {proposal_id!r} has invalid details.")
    initiator_type = proposal.get("initiator_type")
    initiator_id = proposal.get("initiator_agent_id")
    initiator_name = proposal.get("initiator_name")
    if initiator_type not in {"individual", "AT"}:
        raise StateRestoreError(
            f"Proposal {proposal_id!r} has invalid initiator type {initiator_type!r}."
        )
    requires_author = initiator_type == "individual" or "ballot_visibility" in details
    if (requires_author or initiator_id is not None) and initiator_id not in agent_id_set:
        raise StateRestoreError(
            f"Proposal {proposal_id!r} references missing initiator agent {initiator_id!r}."
        )
    if initiator_type == "AT" and initiator_name not in {"AT", team_id}:
        raise StateRestoreError(
            f"Proposal {proposal_id!r} references invalid team initiator {initiator_name!r}."
        )
    votes = proposal.get("votes", {})
    if not isinstance(votes, dict):
        raise StateRestoreError(f"Proposal {proposal_id!r} has invalid votes.")
    if "ballot_visibility" in details:
        try:
            visibility = MembershipVoteVisibility.model_validate(details["ballot_visibility"])
        except ValidationError as error:
            raise StateRestoreError(f"Proposal {proposal_id!r} has invalid ballot visibility.") from error
        if visibility.model_fields_set != MembershipVoteVisibility.model_fields.keys():
            raise StateRestoreError(f"Proposal {proposal_id!r} has incomplete ballot visibility.")
        if proposal["status"] != "active" and "final_tally_voter_ids" not in details:
            raise StateRestoreError(f"Proposal {proposal_id!r} is missing its final tally references.")
    unknown_voters = sorted(set(votes) - agent_id_set)
    if unknown_voters:
        raise StateRestoreError(
            f"Proposal {proposal_id!r} references missing voter IDs: " + ", ".join(unknown_voters)
        )
    for voter_id, ballot in votes.items():
        if (
            not isinstance(ballot, dict)
            or ballot.get("vote") not in MEMBERSHIP_VOTE_CHOICES
            or not isinstance(ballot.get("public"), bool)
            or not isinstance(ballot.get("rationale", ""), str)
        ):
            raise StateRestoreError(
                f"Proposal {proposal_id!r} has an invalid ballot for voter {voter_id!r}."
            )
    if "final_tally_voter_ids" in details:
        counted = details["final_tally_voter_ids"]
        status = proposal["status"]
        if (status == "active" or not isinstance(counted, list)
                or any(type(owner) is not str or owner not in votes for owner in counted)
                or len(counted) != len(set(counted)) or (status in {"approved", "rejected"} and not counted)):
            raise StateRestoreError(f"Proposal {proposal_id!r} has invalid final tally references.")
        if status == "approved":
            agrees = sum(votes[owner]["vote"] == "Agree" for owner in counted)
            if not membership_majority(agrees, len(counted)):
                raise StateRestoreError(f"Proposal {proposal_id!r} has an approved status without the required final tally majority.")


def _validate_acyclic_topology(team_id_set: Set[str], parent_map: Dict[str, Optional[str]]) -> None:
    for team_id in team_id_set:
        seen = set()
        current: Optional[str] = team_id
        while current is not None:
            if current in seen:
                raise StateRestoreError(f"Team topology contains a cycle at {current!r}.")
            seen.add(current)
            current = parent_map[current]
