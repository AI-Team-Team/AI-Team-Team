"""Formation notifications delivered through the shared personal inbox service."""


TEAM_INITIAL_INSTRUCTION = "team_initial_instruction"

FORMATION_OUTCOME_MAIL = frozenset({
    "team_formation_created",
    "team_formation_invitation_removed",
    "team_formation_abandoned",
    "team_formation_attitude_changed",
    "team_formation_late_join_denied",
    "team_formation_auto_create_failed",
})


def initial_instruction_mail_id(team_id: str, agent_id: str) -> str:
    return f"INITIAL-{team_id}-{agent_id}"


class FormationNotificationMixin:
    def _notify_agent(self, agent_id, message_type, payload):
        return self.manager._inbox.notify(agent_id, message_type, payload)

    def list_agent_inbox(self, agent_id, *, unread_only=True):
        return self.manager._inbox.list(agent_id, unread_only=unread_only)

    async def mark_agent_inbox_read(self, agent_id, message_ids=None):
        return await self.manager._inbox.mark_read(agent_id, message_ids)

    def render_agent_inbox(self, agent_id, *, limit=20):
        return self.manager._inbox.render(agent_id, limit=limit)
