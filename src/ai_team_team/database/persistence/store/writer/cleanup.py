"""Full-snapshot cleanup and explicit entity deletion."""

from typing import Any, Dict

from sqlalchemy import delete, text

from ai_team_team.database.models import (
    AgentMessageModel,
    ACTIVITY_TABLES,
    AgentInboxModel,
    AgentMemoryCardModel,
    AgentMemorySegmentModel,
    AgentModel,
    CommunicationAgreementModel,
    CommunicationApprovalModel,
    CommunicationRequestModel,
    DocLibFileModel,
    DocLibLinkModel,
    LibraryModel,
    LibraryPermissionModel,
    ManagerConfigModel,
    GovernanceBallotModel,
    GovernanceCaseModel,
    GovernanceElectorateModel,
    MigrationRequestModel,
    MemoryCardSourceEventModel,
    MemoryCardTagModel,
    PeerMessageModel,
    RetainedMemoryReferenceModel,
    TeamInboxModel,
    TeamFormationInvitationModel,
    TeamFormationInvitationDecisionModel,
    TeamFormationDraftModel,
    TeamFormationRequestModel,
    TeamFormationRevisionModel,
    TeamModel,
    TeamProposalModel,
    team_members,
)
from ai_team_team.database.persistence.constants import AGENT_DELETION_INTENT_KEY


class CleanupWriteMixin:
    @staticmethod
    def _clear_all(session: Any) -> None:
        for model in (
            GovernanceBallotModel,
            GovernanceElectorateModel,
            GovernanceCaseModel,
            MigrationRequestModel,
            RetainedMemoryReferenceModel,
            MemoryCardTagModel,
            MemoryCardSourceEventModel,
            AgentMemoryCardModel,
            AgentMemorySegmentModel,
            AgentMessageModel,
            AgentInboxModel,
            TeamInboxModel,
            TeamProposalModel,
            TeamFormationInvitationModel,
            TeamFormationInvitationDecisionModel,
            TeamFormationRevisionModel,
            TeamFormationDraftModel,
            TeamFormationRequestModel,
            PeerMessageModel,
            CommunicationAgreementModel,
            CommunicationApprovalModel,
            CommunicationRequestModel,
            LibraryPermissionModel,
            DocLibFileModel,
            DocLibLinkModel,
        ):
            session.query(model).delete(synchronize_session=False)
        session.execute(delete(team_members))
        session.query(LibraryModel).delete(synchronize_session=False)
        session.query(TeamModel).delete(synchronize_session=False)
        session.query(AgentModel).delete(synchronize_session=False)
        session.query(ManagerConfigModel).filter(ManagerConfigModel.config_key.notin_(
            ("checkpoint_id", "publication_generation", AGENT_DELETION_INTENT_KEY),
        )).delete(synchronize_session=False)

    @staticmethod
    def _write_deletions(session: Any, snapshot: Dict[str, Any]) -> None:
        for reference_id in snapshot.get("deleted_memory_references", ()):
            session.query(RetainedMemoryReferenceModel).filter_by(
                reference_id=reference_id
            ).delete(synchronize_session=False)
        for lib_id in snapshot.get("deleted_libraries", ()):
            session.query(DocLibLinkModel).filter(
                (DocLibLinkModel.source_lib_id == lib_id)
                | (DocLibLinkModel.target_lib_id == lib_id)
            ).delete(synchronize_session=False)
            session.query(LibraryPermissionModel).filter_by(lib_id=lib_id).delete(
                synchronize_session=False
            )
            session.query(DocLibFileModel).filter_by(lib_id=lib_id).delete(
                synchronize_session=False
            )
            session.query(LibraryModel).filter_by(lib_id=lib_id).delete(synchronize_session=False)
        for team_id in snapshot.get("deleted_teams", ()):
            session.query(TeamInboxModel).filter_by(team_id=team_id).delete(
                synchronize_session=False
            )
            session.query(TeamProposalModel).filter_by(team_id=team_id).delete(
                synchronize_session=False
            )
            session.execute(delete(team_members).where(team_members.c.team_id == team_id))
            session.query(TeamModel).filter_by(team_id=team_id).delete(
                synchronize_session=False
            )
        for agent_id in snapshot.get("deleted_agents", ()):
            fts_exists = session.execute(
                text(
                    "SELECT 1 FROM sqlite_master WHERE type='table' "
                    "AND name='agent_memory_cards_fts'"
                )
            ).first()
            if fts_exists:
                session.execute(
                    text("DELETE FROM agent_memory_cards_fts WHERE agent_id = :agent_id"),
                    {"agent_id": agent_id},
                )
            session.execute(delete(team_members).where(team_members.c.agent_id == agent_id))
            # Explicitly remove derived personal catalogs before deleting an
            # unreferenced identity; restrictive activity/history FKs remain.
            session.query(AgentMemorySegmentModel).filter_by(agent_id=agent_id).delete(synchronize_session=False)
            session.query(AgentMessageModel).filter_by(agent_id=agent_id).delete(
                synchronize_session=False
            )
            session.query(AgentModel).filter_by(agent_id=agent_id).delete(synchronize_session=False)
