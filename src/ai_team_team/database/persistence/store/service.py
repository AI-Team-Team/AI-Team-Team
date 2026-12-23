"""Reusable SQLAlchemy store for one ATT state database."""

import os
import sqlite3
import uuid
import re
import tempfile
import shutil
from functools import cache
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine, event
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.schema import CreateIndex, CreateTable
from sqlalchemy.dialects.sqlite import dialect

from ai_team_team.core.exceptions import StateRestoreError
from ai_team_team.database.models import Base
from ai_team_team.database.persistence.constants import STATE_SCHEMA_VERSION

from .materialization import StoreMaterializationMixin
from .reader import StoreReadMixin
from .writer import StoreWriteMixin


_DDL_WHITESPACE = re.compile(r"\s+")


def _normalize_ddl(sql: str) -> str:
    return _DDL_WHITESPACE.sub(" ", sql.strip())


@cache
def _expected_sqlite_layout():
    """Compile ATT's table and index definitions independently of any database."""
    sqlite_dialect = dialect()
    return tuple(
        (
            table.name,
            frozenset(table.columns.keys()),
            _normalize_ddl(str(CreateTable(table).compile(dialect=sqlite_dialect))),
            tuple(
                (index.name, _normalize_ddl(str(CreateIndex(index).compile(dialect=sqlite_dialect))))
                for index in table.indexes
            ),
        )
        for table in Base.metadata.tables.values()
    )


class DatabaseStore(
    StoreWriteMixin,
    StoreMaterializationMixin,
    StoreReadMixin,
):
    """Owns one reusable SQLAlchemy engine for a state database."""

    def __init__(self, db_path: str):
        self.db_path = str(Path(db_path).resolve())
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        fresh = self._preflight_schema(self.db_path)
        self.engine = create_engine(
            f"sqlite:///{self.db_path}",
            connect_args={"check_same_thread": False, "timeout": 5.0},
            hide_parameters=True,
        )
        event.listen(self.engine, "connect", self._configure_connection)
        try:
            if fresh:
                self._initialize_schema()
        except BaseException:
            self.engine.dispose()
            raise
        self.session_factory = sessionmaker(
            autocommit=False,
            autoflush=False,
            expire_on_commit=False,
            bind=self.engine,
        )
        from .validation.database import DatabaseValidationCache
        self._validation = DatabaseValidationCache(self.engine, self.db_path)

    def _initialize_schema(self):
        with self.engine.connect() as connection:
            # Explicit BEGIN also makes SQLite DDL rollback as one layout.
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            try:
                if self._inspect_schema(connection.connection.driver_connection, allow_empty=True):
                    Base.metadata.create_all(connection)
                    connection.execute(text("INSERT INTO manager_config (config_key, config_value) VALUES ('schema_version', :version)"), {"version": STATE_SCHEMA_VERSION})
                    connection.execute(text("INSERT INTO manager_config (config_key, config_value) VALUES ('checkpoint_id', :identity)"), {"identity": uuid.uuid4().hex})
                connection.commit()
            except BaseException:
                connection.rollback()
                raise

    def _configure_connection(self, dbapi_connection: Any, _: Any) -> None:
        # A replacement pool connection may open after the initial preflight.
        self._preflight_schema(self.db_path)
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA foreign_keys = ON")
            cursor.execute("PRAGMA busy_timeout = 5000")
            cursor.execute("PRAGMA journal_mode = WAL")
        finally:
            cursor.close()

    @staticmethod
    def _preflight_schema(db_path: str) -> bool:
        """Rejects unsupported databases before SQLAlchemy can modify them."""
        if not os.path.exists(db_path) or os.path.getsize(db_path) == 0:
            return True
        temporary = None
        wal_path, shm_path = f"{db_path}-wal", f"{db_path}-shm"
        inspected_path = db_path
        try:
            if os.path.exists(wal_path) and not os.path.exists(shm_path):
                # Rebuild a crash-left WAL index only in a detached copy.
                temporary = tempfile.TemporaryDirectory(prefix="att-schema-preflight-")
                inspected_path = str(Path(temporary.name) / "checkpoint.sqlite")
                shutil.copyfile(db_path, inspected_path)
                shutil.copyfile(wal_path, f"{inspected_path}-wal")
            immutable = "" if os.path.exists(wal_path) else "&immutable=1"
            uri = f"{Path(inspected_path).as_uri()}?mode=ro{immutable}"
            connection = sqlite3.connect(uri, uri=True)
        except BaseException:
            if temporary is not None:
                temporary.cleanup()
            raise
        try:
            # Keep the version and physical layout in the same read snapshot.
            connection.execute("BEGIN")
            return DatabaseStore._inspect_schema(connection, allow_empty=True)
        finally:
            connection.close()
            if temporary is not None:
                temporary.cleanup()

    @staticmethod
    def _inspect_schema(connection: sqlite3.Connection, *, allow_empty: bool = False) -> bool:
        """Check the main database in the caller's transaction and report an empty layout."""
        tables, indexes = {}, {}
        for kind, name, sql in connection.execute(
            "SELECT type, name, sql FROM main.sqlite_master WHERE type IN ('table', 'index')"
        ):
            (tables if kind == "table" else indexes)[name] = sql
        if allow_empty and not (tables.keys() - {"sqlite_sequence"}):
            return True
        if "manager_config" not in tables:
            raise StateRestoreError("Existing SQLite database has no ATT schema version; it was not modified.")

        row = connection.execute(
            "SELECT config_value FROM main.manager_config WHERE config_key='schema_version'"
        ).fetchone()
        version = row[0] if row else None
        if version != STATE_SCHEMA_VERSION:
            raise StateRestoreError(
                f"Unsupported state schema version {version!r}; expected "
                f"{STATE_SCHEMA_VERSION!r}. The database was not modified."
            )
        for name, columns, declared, required_indexes in _expected_sqlite_layout():
            if name not in tables:
                raise StateRestoreError(f"The supported checkpoint is missing table {name!r}; it was not modified.")
            actual = {row[1] for row in connection.execute(f'PRAGMA main.table_info("{name}")')}
            if actual != columns:
                raise StateRestoreError(f"The supported checkpoint has an invalid {name!r} layout; it was not modified.")
            stored = tables[name]
            if stored is None or _normalize_ddl(stored) != declared:
                raise StateRestoreError(f"The supported checkpoint has invalid constraints for {name!r}; it was not modified.")
            for index_name, definition in required_indexes:
                stored_index = indexes.get(index_name)
                if stored_index is None or _normalize_ddl(stored_index) != definition:
                    raise StateRestoreError(f"The supported checkpoint is missing or has modified index {index_name!r}; it was not modified.")
        return False

    def _require_transaction_schema(self, session) -> None:
        self._inspect_schema(session.connection().connection.driver_connection)

    def _begin_write(self, session) -> None:
        self._validation.check_file_identity()
        session.execute(text("BEGIN IMMEDIATE"))
        self._require_transaction_schema(session)

    def close(self) -> None:
        self._validation.finish()
        self.engine.dispose()
