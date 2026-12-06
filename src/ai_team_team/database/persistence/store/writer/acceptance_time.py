"""Finalize timed domain actions after SQL preparation, before commit receipts."""

from dataclasses import replace

from sqlalchemy import and_, select

from ai_team_team.core.exceptions import StatePersistenceError
from ai_team_team.database.models import ACTIVITY_TABLES, AgentModel, MigrationRequestModel
from ai_team_team.database.persistence.acceptance_time import AcceptedTimedWrite, PreparedResourceApplication
from ai_team_team.database.persistence.records import thaw
from ..records import read_receipt


class AcceptanceTimeWriteMixin:
    @staticmethod
    def _bind_acceptance_times(session, snapshot, reader):
        bindings = snapshot.get("_acceptance_times", ())
        operations = tuple(snapshot.get("_operations", ()))
        if not bindings:
            return operations, ()
        if reader is None:
            raise StatePersistenceError("A timed domain commit has no registered clock source.")
        captured = {row.identity: row for row in snapshot.get("records", ())}
        timestamps = []
        for binding in bindings:
            if read_receipt(session, binding.operation_id) is not None:
                raise StatePersistenceError("An accepted transition cannot acquire a new acceptance time.")
            operation = next((item for item in operations if item.operation_id == binding.operation_id), None)
            if operation is None or any(captured.get(row.identity) != row for row in binding.template.records):
                raise StatePersistenceError("Acceptance-time binding lost its exact operation or record values.")
            reading = reader(binding.operation_id)
            records, digest = binding.template.bind(reading)
            for row in records:
                table = ACTIVITY_TABLES[row.table_name]
                predicate = and_(*(column == row.values[column.name] for column in table.primary_key))
                current = session.execute(select(table).where(predicate)).mappings().one()
                original = captured[row.identity]
                if dict(current) != thaw(original.values):
                    raise StatePersistenceError("A prepared transition changed before its time could bind.")
                changes = {name: value for name, value in row.values.items() if value != original.values[name]}
                if changes:
                    session.execute(table.update().where(predicate).values(**changes))
            if isinstance(binding.template, PreparedResourceApplication):
                decision = records[0]
                if decision.values["status"] == "applied":
                    agent = session.get(AgentModel, decision.values["agent_id"])
                    if agent is None or agent.lifecycle_state != "active":
                        raise StatePersistenceError("A timed model choice requires an active Agent projection.")
                    agent.model_alias = decision.values["selected_alias"]
                    agent.state_version = max(agent.state_version, operation.state_version)
            else:
                migration = session.get(MigrationRequestModel, binding.migration_request_id)
                if migration is None or migration.state_version < operation.state_version:
                    raise StatePersistenceError("Acceptance-time binding requires this transaction's migration projection.")
                migration.data = {**migration.data, "resolved_at": reading.wall_time}
            session.flush()
            operations = tuple(replace(item, record_digest=digest) if item is operation else item for item in operations)
            timestamps.append((binding.operation_id, reading))
        return operations, tuple(timestamps)

    @staticmethod
    def _accepted_write(receipts, timestamps):
        return AcceptedTimedWrite(tuple(receipts), timestamps) if timestamps else receipts
