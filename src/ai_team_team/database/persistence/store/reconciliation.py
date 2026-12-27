"""Resolve crash-left publication before reading or mutating managed state."""

import json
import time
import uuid
from pathlib import Path

from sqlalchemy import select, text

from ai_team_team.core.exceptions import StateRestoreError
from ai_team_team.database.models import ACTIVITY_TABLES, AgentModel, LibraryModel, ManagerConfigModel
from ai_team_team.database.persistence.constants import AGENT_DELETION_INTENT_KEY, RESTORE_PUBLICATION_INTENT_KEY
from ai_team_team.database.persistence.publication import PublicationJournal
from ai_team_team.database.persistence.lease import WriterLease


def record_agent_deletion_intent(store, publication_id, agent_id, root):
    """Make the namespace recoverable before the journal or any rename exists."""
    with store.session_factory.begin() as session:
        store._begin_write(session)
        if session.get(ManagerConfigModel, AGENT_DELETION_INTENT_KEY) is not None:
            raise StateRestoreError("An earlier private library deletion requires recovery.")
        session.add(ManagerConfigModel(config_key=AGENT_DELETION_INTENT_KEY, config_value=json.dumps({
            "publication_id": publication_id, "agent_id": agent_id, "root": str(root),
        })))


def clear_agent_deletion_intent(store, publication_id):
    with store.session_factory.begin() as session:
        store._begin_write(session)
        row = session.get(ManagerConfigModel, AGENT_DELETION_INTENT_KEY)
        if row is None or _deletion_intent(row)[0] != publication_id:
            raise StateRestoreError("Private library deletion lost its checkpoint intent.")
        session.delete(row)


def _deletion_intent(row):
    try:
        data = json.loads(row.config_value)
        publication_id, agent_id = data["publication_id"], data["agent_id"]
        root = Path(data["root"])
        if (set(data) != {"publication_id", "agent_id", "root"} or uuid.UUID(publication_id).hex != publication_id
                or str(uuid.UUID(agent_id)) != agent_id or not root.is_absolute()
                or root.name != ".att_doc_libs" or root != root.resolve()):
            raise ValueError("Invalid deletion identity or namespace.")
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        raise StateRestoreError("Invalid checkpoint intent for a private library deletion.") from error
    return publication_id, agent_id, root


def record_restore_publication_intent(store, publication_id, root):
    """Locate a relocation before it creates staging files or a namespace journal."""
    with store.session_factory.begin() as session:
        store._begin_write(session)
        if session.get(ManagerConfigModel, RESTORE_PUBLICATION_INTENT_KEY) is not None:
            raise StateRestoreError("An earlier relocation requires recovery.")
        session.add(ManagerConfigModel(config_key=RESTORE_PUBLICATION_INTENT_KEY, config_value=json.dumps({
            "publication_id": publication_id, "root": str(root),
        })))


def clear_restore_publication_intent(store, publication_id):
    with store.session_factory.begin() as session:
        store._begin_write(session)
        row = session.get(ManagerConfigModel, RESTORE_PUBLICATION_INTENT_KEY)
        if row is None or _restore_intent(row)[0] != publication_id:
            raise StateRestoreError("Relocation lost its checkpoint intent.")
        session.delete(row)


def _restore_intent(row):
    try:
        data = json.loads(row.config_value)
        publication_id = data["publication_id"]
        root = Path(data["root"])
        if (set(data) != {"publication_id", "root"} or uuid.UUID(publication_id).hex != publication_id
                or not root.is_absolute() or root.name != ".att_doc_libs" or root != root.resolve()):
            raise ValueError("Invalid relocation identity or namespace.")
    except (KeyError, TypeError, ValueError, AttributeError, OSError, RuntimeError) as error:
        raise StateRestoreError("Invalid checkpoint intent for relocation.") from error
    return publication_id, root


def reconcile_publication(store, *, allow_foreign_journal=False, workspace_root=None):
    with store.session_factory() as session:
        from .records import validate_database
        validate_database(session)
        deletion = session.get(ManagerConfigModel, AGENT_DELETION_INTENT_KEY)
        if deletion is not None:
            _reconcile_recorded_deletion(store, session, deletion)
        restore = session.get(ManagerConfigModel, RESTORE_PUBLICATION_INTENT_KEY)
        if restore is not None:
            _reconcile_recorded_restore(store, session, restore)
        config = session.get(ManagerConfigModel, "att_config")
        if config is None:
            return
        original = Path(json.loads(config.config_value)["workspace_root"]).resolve() / ".att_doc_libs"
        destination = Path(workspace_root).resolve() / ".att_doc_libs" if workspace_root is not None else original
        if original != destination:
            _reconcile_root(store, session, original, allow_foreign_journal=True)
        _reconcile_root(store, session, destination, allow_foreign_journal=allow_foreign_journal)


def _reconcile_root(store, session, root, *, allow_foreign_journal):
    if root.is_symlink():
        raise StateRestoreError("A publication cannot use a symbolic managed root.")
    if not (root / ".att-publication.json").exists():
        return
    if allow_foreign_journal:
        journal = PublicationJournal.open(root)
        if journal is None or _foreign_journal(store, journal):
            return
    with WriterLease(str(root / ".att-publication")) as lease:
        journal = PublicationJournal.open(root, lease=lease)
        if journal is not None:
            if not _foreign_journal(store, journal):
                _reconcile_journal(store, session, journal)
            elif not allow_foreign_journal:
                raise StateRestoreError("The managed root has a publication belonging to another state database.")
    # Read-only reconciliation also enters a SQLite transaction. Finish it
    # before considering a second, explicitly selected managed workspace.
    session.rollback()


def _foreign_journal(store, journal):
    return journal.database_path is not None and Path(journal.database_path).resolve() != Path(store.db_path)


def _deletion_receipt(session, publication_id, owner):
    from .records import read_receipt

    receipt = read_receipt(session, publication_id)
    if receipt is not None and (receipt.dependencies != (f"deleted_agent:{owner}",)
            or session.get(AgentModel, owner) is not None or session.get(LibraryModel, f"PDL-{owner}") is not None):
        raise StateRestoreError("Private library deletion contradicts its accepted operation.")
    return receipt


def _reconcile_recorded_deletion(store, session, deletion):
    publication_id, agent_id, root = _deletion_intent(deletion)
    with WriterLease(str(root / ".att-publication")) as lease:
        store._begin_write(session)
        session.refresh(deletion)
        if _deletion_intent(deletion) != (publication_id, agent_id, root):
            raise StateRestoreError("The private library deletion intent changed during recovery.")
        journal = PublicationJournal.open(root, lease=lease)
        if journal is not None and journal.publication_id == publication_id:
            if journal.deleted_agent_id != agent_id or _foreign_journal(store, journal):
                raise StateRestoreError("The private library deletion journal disagrees with its checkpoint intent.")
            _reconcile_agent_deletion(session, journal)
        else:
            _deletion_receipt(session, publication_id, agent_id)
        # A stop before journal creation or after cleanup leaves only this locator.
        session.delete(deletion)
        session.commit()


def _reconcile_agent_deletion(session, journal):
    entry = journal.entries[0]
    receipt = _deletion_receipt(session, journal.publication_id, journal.deleted_agent_id)
    if receipt is None:
        journal.rollback()
    elif journal.status == "rollback":
        raise StateRestoreError("Private library deletion contradicts its accepted operation.")
    elif Path(entry["final"]).exists():
        if not entry["existed"]:
            raise StateRestoreError("A directory appeared after private library deletion was prepared.")
        journal.publish({})
    journal.finish()


def _reconcile_recorded_restore(store, session, intent):
    publication_id, root = _restore_intent(intent)
    if not root.is_dir():
        raise StateRestoreError("The relocation namespace is missing.")
    table = ACTIVITY_TABLES["publication_manifests"]
    with WriterLease(str(root / ".att-publication")) as lease:
        journal = PublicationJournal.open(root, lease=lease)
        relocation = PublicationJournal(root, publication_id)
        if journal is not None and journal.publication_id == publication_id:
            if (journal.deleted_agent_id is not None or journal.database_path is None or _foreign_journal(store, journal)
                    or any(entry["staged"] is not None and Path(entry["staged"]).parent !=
                           relocation.restore_staging_root / ".att_doc_libs" for entry in journal.entries)):
                raise StateRestoreError("The relocation journal disagrees with its checkpoint intent.")
            _reconcile_journal(store, session, journal)
        else:
            status = session.execute(select(table.c.status).where(table.c.publication_id == publication_id)).scalar_one_or_none()
            if status == "prepared" or (journal is not None and not _foreign_journal(store, journal)):
                raise StateRestoreError("The relocation is missing its expected publication journal.")
        relocation.discard_restore_staging()
        session.delete(intent)
        session.commit()


def _reconcile_journal(store, session, journal):
    store._begin_write(session)
    if journal.deleted_agent_id is not None:
        _reconcile_agent_deletion(session, journal)
        return
    table = ACTIVITY_TABLES["publication_manifests"]
    predicate = table.c.publication_id == journal.publication_id
    row = session.execute(select(table).where(predicate)).mappings().one_or_none()
    if row is not None and row["staged_files"] != journal.entries:
        raise StateRestoreError("Publication journal contradicts its durable manifest.")
    if row is None or row["status"] != "published" or journal.status == "rollback":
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
