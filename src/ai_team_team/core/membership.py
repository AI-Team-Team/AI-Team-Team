"""Shared values for optional membership ballots and their ordinary mail."""

from pydantic import BaseModel, ConfigDict, Field


MEMBERSHIP_VOTE_CHOICES = ("Agree", "Disagree", "Abstain")
MEMBERSHIP_VOTE_MAIL = "membership_vote_request"
MEMBERSHIP_VOTE_MAIL_INSTRUCTIONS = (
    "You may use set_operation_scope to select the proposal's AgentTeam, then use inspect_membership_vote "
    "and decide whether to cast_vote. Opening or marking the email read does not vote."
)


def membership_majority(agree_count: int, total: int) -> bool:
    """Require a nonempty tally with at least two thirds in agreement."""
    return total > 0 and 3 * agree_count >= 2 * total


class MembershipVoteVisibility(BaseModel):
    """Independent query settings for an active and a closed proposal."""

    model_config = ConfigDict(strict=True, extra="forbid")

    show_votes_during: bool = Field(default=True, description="Show public ballots and participation while the proposal is active.")
    show_votes_after: bool = Field(default=True, description="Show public ballots and aggregate totals after the proposal closes.")
