"""Resolve crash-left publication before reading or mutating managed state."""

import json
import time
from pathlib import Path

from sqlalchemy import select, text

from ai_team_team.core.exceptions import StateRestoreError
from ai_team_team.database.models import ACTIVITY_TABLES, ManagerConfigModel
from ai_team_team.database.persistence.publication import PublicationJournal
from ai_team_team.database.persistence.lease import WriterLease


def reconcile_publication(store, *, allow_foreign_journal=False):
    with store.session_factory() as session:
        from .records import validate_database
        validate_database(session)
        config = session.get(ManagerConfigModel, "att_config")
        if config is None:
            return
        root = Path(json.loads(config.config_value)["workspace_root"]).resolve() / ".att_doc_libs"
        if root.is_symlink():
            raise StateRestoreError("A publication cannot use a symbolic managed root.")
        if not (root / ".att-publication.json").exists():
            return
        if allow_foreign_journal:
            journal = PublicationJournal.open(root)
            if journal is None or _foreign_journal(store, journal):
                return
        with WriterLease(str(root / ".att-publication")) as lease:
            _reconcile_journal(store, session, root, lease, allow_foreign_journal=allow_foreign_journal)


def _foreign_journal(store, journal):
    return journal.database_path is not None and Path(journal.database_path).resolve() != Path(store.db_path)


def _reconcile_journal(store, session, root, lease, *, allow_foreign_journal=False):
    journal = PublicationJournal.open(root, lease=lease)
    if journal is None:
        return
    if _foreign_journal(store, journal):
        if allow_foreign_journal:
            return
        raise StateRestoreError("The managed root has a publication belonging to another state database.")
    table = ACTIVITY_TABLES["publication_manifests"]
    predicate = table.c.publication_id == journal.publication_id
    row = session.execute(select(table).where(predicate)).mappings().one_or_none()
    if row is not None and row["staged_files"] != journal.entries:
        raise StateRestoreError("Publication journal contradicts its durable manifest.")
    if row is None or row["status"] != "published" or journal.status == "rollback":
        # Pysqlite's legacy read transactions do not start a real SQLite
        # transaction; a deferred-FK pragma set before the implicit first DML
        # would be reset by that BEGIN. Start the inverse explicitly.
        if not session.connection().connection.driver_connection.in_transaction:
            session.execute(text("BEGIN IMMEDIATE"))
        session.execute(text("PRAGMA defer_foreign_keys = ON"))
        from .publication_rollback import discard_provisional_records
        discard_provisional_records(session, journal.publication_id)
        if row is not None and row["status"] != "rolled_back":
            previous_time = row["resolved_at"] if row["resolved_at"] is not None else row["prepared_at"]
            session.execute(table.update().where(predicate).values(
                status="rolled_back", state_version=row["state_version"] + 1,
                resolved_at=max(time.time(), row["prepared_at"], previous_time),
            ))
        from .records import validate_database
        validate_database(session)
        journal.mark_rollback()
        journal.rollback()
        # Provisional additions must be removed even when a previous attempt
        # already recorded rollback but crashed before journal cleanup.
        session.commit()
    else:
        for entry in journal.entries:
            if entry["staged"] and not Path(entry["final"]).is_dir():
                raise StateRestoreError("A committed publication is missing its final directory.")
    journal.finish()
