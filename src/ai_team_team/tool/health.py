"""Technical incident handling, never automatic repair or business supervision."""

from pydantic import PositiveInt

from ai_team_team.database.persistence.records import thaw

from .builtin import BuiltinTool
from .context import _resolve_actual_agent


def build_health_tools(manager):
    def actor():
        owner = _resolve_actual_agent(None, manager)
        if owner is None:
            raise PermissionError("Health tools require the current active person.")
        return owner

    async def list_health_incidents(pending_only: bool = True) -> list[dict]:
        rows = manager.supervisor.observable_incidents(actor(), manager._active_team.get(), pending_only=pending_only)
        return [{key: thaw(value) for key, value in row.values.items() if key != "evidence"} for row in rows]

    async def inspect_health_incident(incident_id: str) -> dict:
        return manager.inspect_health_incident(incident_id, actor=actor())

    async def claim_health_incident(incident_id: str) -> dict:
        return await manager.claim_health_incident(incident_id, actor=actor())

    async def acknowledge_health_incident(incident_id: str, occurrence_count: PositiveInt, claim_token: str) -> dict:
        return await manager.acknowledge_health_incident(
            incident_id, occurrence_count, actor=actor(), claim_token=claim_token
        )

    return {
        function.__name__: BuiltinTool(function.__name__, description, function)
        for function, description in (
            (list_health_incidents, "List permitted technical incident references; reading is not acknowledgement."),
            (inspect_health_incident, "Inspect permitted technical evidence, without intervention authority."),
            (claim_health_incident, "Explicitly begin handling the current incident generation."),
            (acknowledge_health_incident, "Acknowledge the exact handled generation using its claim token; newer evidence stays pending."),
        )
    }
