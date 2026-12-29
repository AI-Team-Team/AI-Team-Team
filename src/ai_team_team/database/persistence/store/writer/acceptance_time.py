"""Finalize timed domain actions after SQL preparation, before commit receipts."""

from dataclasses import replace

from sqlalchemy import and_, select

from ai_team_team.core.exceptions import StatePersistenceError
from ai_team_team.database.models import ACTIVITY_TABLES, AgentModel, GovernanceCaseModel, MigrationRequestModel
from ai_team_team.database.persistence.acceptance_time import AcceptedTimedWrite, PreparedResourceApplication
from ai_team_team.database.persistence.records import thaw
from ..records import read_receipt


class AcceptanceTimeWriteMixin:
    @staticmethod
    def _bind_acceptance_times(session, snapshot, reader):
        bindings = snapshot.get("_acceptance_times", ())
        operations = tuple(snapshot.get("_operations", ()))
        if not bindings:
            return operations, (), ()
        if reader is None:
            raise StatePersistenceError("A timed domain commit has no registered clock source.")
        captured = {row.identity: row for row in snapshot.get("records", ())}
        timestamps = []
        projections = []
        for binding in bindings:
            if read_receipt(session, binding.operation_id) is not None:
                raise StatePersistenceError("An accepted transition cannot acquire a new acceptance time.")
            operation = next((item for item in operations if item.operation_id == binding.operation_id), None)
            if operation is None or any(captured.get(row.identity) != row for row in binding.template.records):
                raise StatePersistenceError("Acceptance-time binding lost its exact operation or record values.")
            reading = reader(binding.operation_id).at_or_after(binding.minimum_wall_time)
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
                projections.append((table, thaw(row.values)))
            if isinstance(binding.template, PreparedResourceApplication):
                decision = records[0]
                if decision.values["status"] == "applied":
                    agent = session.get(AgentModel, decision.values["agent_id"])
                    if agent is None or agent.lifecycle_state != "active":
                        raise StatePersistenceError("A timed model choice requires an active Agent projection.")
                    agent.model_alias = decision.values["selected_alias"]
                    agent.state_version = max(agent.state_version, operation.state_version)
                    projections.append((AgentModel.__table__, {"agent_id": agent.agent_id,
                        "lifecycle_state": "active", "model_alias": agent.model_alias, "state_version": agent.state_version}))
            elif binding.migration_request_id is not None:
                migration = session.get(MigrationRequestModel, binding.migration_request_id)
                if migration is None or migration.state_version < operation.state_version:
                    raise StatePersistenceError("Acceptance-time binding requires this transaction's migration projection.")
                migration.data = {**migration.data, "resolved_at": reading.wall_time}
                projections.append((MigrationRequestModel.__table__, {"request_id": migration.request_id,
                    "state_version": migration.state_version, "data": migration.data}))
                for case_id in binding.expired_migration_case_ids:
                    case = session.get(GovernanceCaseModel, case_id)
                    if (case is None or case.state_version < operation.state_version
                            or case.data["business_kind"] != "migration" or case.data["business_id"] != migration.request_id
                            or case.data["status"] != "EXPIRED"):
                        raise StatePersistenceError("A timed migration must bind its own expired governance cases.")
                    case.data = {**case.data, "resolved_at": reading.wall_time}
                    projections.append((GovernanceCaseModel.__table__, {"case_id": case_id,
                        "state_version": case.state_version, "data": case.data}))
            elif binding.retired_agent_id is not None or binding.reactivated_agent_id is not None:
                owner = binding.retired_agent_id or binding.reactivated_agent_id
                states = {"retained", "archived"} if binding.retired_agent_id else {"active"}
                expected = next((row for row in snapshot.get("agents", ())
                                 if row["agent_id"] == owner), None)
                agent = session.get(AgentModel, owner)
                if (agent is None or expected is None or expected["lifecycle_state"] not in states
                        or agent.lifecycle_state != expected["lifecycle_state"] or agent.state_version < operation.state_version):
                    raise StatePersistenceError("A timed countdown requires this transaction's Agent lifecycle projection.")
                projections.append((AgentModel.__table__, {"agent_id": agent.agent_id,
                    "lifecycle_state": expected["lifecycle_state"], "state_version": agent.state_version}))
            else:
                raise StatePersistenceError("The timed operation has no owner projection.")
            session.flush()
            operations = tuple(replace(item, record_digest=digest) if item is operation else item for item in operations)
            timestamps.append((binding.operation_id, reading))
        return operations, tuple(timestamps), tuple(projections)

    @staticmethod
    def _verify_timed_projections(session, projections):
        """Compare the final SQL values with the facts certified by the receipt."""
        for table, expected in projections:
            predicate = and_(*(column == expected[column.name] for column in table.primary_key))
            statement = select(*(table.c[name] for name in expected)).where(predicate)
            stored = session.execute(statement).mappings().one_or_none()
            if stored is None or dict(stored) != expected:
                raise StatePersistenceError(f"Final {table.name} values do not match the timed acceptance.")

    @staticmethod
    def _accepted_write(receipts, timestamps):
        return AcceptedTimedWrite(tuple(receipts), timestamps) if timestamps else receipts
