from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from flask import Flask, current_app
from sqlalchemy import (
    CheckConstraint,
    Column,
    Integer,
    String,
    Table,
    create_engine,
    event,
    func,
    inspect,
    select,
)
from sqlalchemy.engine import Engine, URL
from sqlalchemy.orm import Session

from .models import (
    Base,
    Batch,
    BatchReview,
    BatchSettingPin,
    ComparisonRecord,
    DerivedResult,
    ExperimentalIndex,
    NotebookProfile,
    NotebookRevision,
    OperatorCredential,
    RecalculationJob,
    Scenario,
    SettingRevision,
    SharedCopy,
    SharedEvent,
    utc_now,
)

SCHEMA_VERSION = 8

_SCHEMA_V6_MODELS = (
    NotebookProfile,
    NotebookRevision,
    BatchReview,
    SharedCopy,
    SharedEvent,
    SettingRevision,
    ComparisonRecord,
    DerivedResult,
    RecalculationJob,
    OperatorCredential,
)

_SCHEMA_V7_MODELS = (BatchSettingPin,)

schema_version = Table(
    "indexcal_schema_version",
    Base.metadata,
    Column("singleton", Integer, primary_key=True),
    Column("version", Integer, nullable=False),
    Column("applied_at", String(40), nullable=False),
    CheckConstraint("singleton = 1", name="ck_indexcal_schema_version_singleton"),
)


def init_db(app: Flask) -> Engine:
    """Initialize and register the application's versioned SQLite database."""
    existing = app.extensions.get("indexcal_engine")
    if existing is not None:
        return existing

    data_dir = Path(app.config["DATA_DIR"])
    database_path = Path(
        app.config.get("DATABASE_PATH", data_dir / "indexcal.sqlite3")
    ).expanduser()
    if not database_path.is_absolute():
        database_path = database_path.resolve()
    database_path.parent.mkdir(parents=True, exist_ok=True)

    busy_timeout_ms = int(app.config.get("DATABASE_BUSY_TIMEOUT_MS", 5000))
    if busy_timeout_ms <= 0:
        raise ValueError("DATABASE_BUSY_TIMEOUT_MS must be positive")

    engine = create_engine(
        URL.create("sqlite+pysqlite", database=str(database_path)),
        connect_args={"timeout": busy_timeout_ms / 1000},
    )

    @event.listens_for(engine, "connect")
    def configure_sqlite(dbapi_connection, _connection_record) -> None:
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute(f"PRAGMA busy_timeout = {busy_timeout_ms}")
            cursor.execute("PRAGMA foreign_keys = ON")
            cursor.execute("PRAGMA journal_mode = WAL")
            journal_mode = cursor.fetchone()[0]
            if str(journal_mode).lower() != "wal":
                raise RuntimeError("SQLite database could not enable WAL mode")
        finally:
            cursor.close()

    try:
        with engine.connect() as connection:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            try:
                tables = set(inspect(connection).get_table_names())
                expected_tables = set(Base.metadata.tables)
                if not tables:
                    Base.metadata.create_all(connection)
                    connection.execute(
                        schema_version.insert().values(
                            singleton=1,
                            version=SCHEMA_VERSION,
                            applied_at=utc_now(),
                        )
                    )
                else:
                    missing = expected_tables - tables
                    migratable_tables = {
                        ExperimentalIndex.__tablename__,
                        Scenario.__tablename__,
                        *(model.__tablename__ for model in _SCHEMA_V6_MODELS),
                        *(model.__tablename__ for model in _SCHEMA_V7_MODELS),
                    }
                    unexpected_missing = missing - migratable_tables
                    if unexpected_missing:
                        missing_names = ", ".join(sorted(unexpected_missing))
                        raise RuntimeError(
                            f"IndexCal database schema is incomplete; missing: {missing_names}"
                        )
                    version = connection.execute(
                        select(schema_version.c.version).where(
                            schema_version.c.singleton == 1
                        )
                    ).scalar_one_or_none()
                    if (
                        Scenario.__tablename__ in missing
                        and version not in (1, 2, 3)
                    ):
                        raise RuntimeError(
                            "IndexCal database schema is incomplete; missing: "
                            f"{Scenario.__tablename__}"
                        )
                    if (
                        ExperimentalIndex.__tablename__ in missing
                        and version not in (1, 2, 3, 4)
                    ):
                        raise RuntimeError(
                            "IndexCal database schema is incomplete; missing: "
                            f"{ExperimentalIndex.__tablename__}"
                        )
                    missing_v6_tables = {
                        model.__tablename__
                        for model in _SCHEMA_V6_MODELS
                        if model.__tablename__ in missing
                    }
                    if missing_v6_tables and version not in (1, 2, 3, 4, 5):
                        missing_names = ", ".join(sorted(missing_v6_tables))
                        raise RuntimeError(
                            "IndexCal database schema is incomplete; missing: "
                            f"{missing_names}"
                        )
                    missing_v7_tables = {
                        model.__tablename__
                        for model in _SCHEMA_V7_MODELS
                        if model.__tablename__ in missing
                    }
                    if missing_v7_tables and version not in (1, 2, 3, 4, 5, 6):
                        missing_names = ", ".join(sorted(missing_v7_tables))
                        raise RuntimeError(
                            "IndexCal database schema is incomplete; missing: "
                            f"{missing_names}"
                        )
                    if version == 1:
                        connection.exec_driver_sql("ALTER TABLE batches ADD COLUMN memo TEXT NOT NULL DEFAULT ''")
                        connection.execute(schema_version.update().where(schema_version.c.singleton == 1).values(version=2, applied_at=utc_now()))
                        version = 2
                    if version == 2:
                        connection.exec_driver_sql(
                            "ALTER TABLE batches ADD COLUMN visibility "
                            "VARCHAR(16) NOT NULL DEFAULT 'public' "
                            "CONSTRAINT ck_batches_visibility "
                            "CHECK (visibility IN ('public', 'hidden', 'deleted'))"
                        )
                        connection.exec_driver_sql(
                            "ALTER TABLE source_logs ADD COLUMN batch_id "
                            "INTEGER REFERENCES batches (id)"
                        )
                        connection.exec_driver_sql(
                            """
                            UPDATE source_logs
                            SET batch_id = (
                                SELECT MIN(batch_items.batch_id)
                                FROM batch_items
                                WHERE batch_items.source_id = source_logs.id
                            )
                            WHERE (
                                SELECT COUNT(DISTINCT batch_items.batch_id)
                                FROM batch_items
                                WHERE batch_items.source_id = source_logs.id
                            ) = 1
                            AND source_logs.company_id = (
                                SELECT batches.company_id
                                FROM batch_items
                                JOIN batches ON batches.id = batch_items.batch_id
                                WHERE batch_items.source_id = source_logs.id
                                LIMIT 1
                            )
                            """
                        )
                        connection.exec_driver_sql(
                            "CREATE INDEX ix_source_logs_batch_id "
                            "ON source_logs (batch_id)"
                        )
                        connection.execute(
                            schema_version.update()
                            .where(schema_version.c.singleton == 1)
                            .values(version=3, applied_at=utc_now())
                        )
                        version = 3
                    if version == 3:
                        if Scenario.__tablename__ in missing:
                            Scenario.__table__.create(connection)
                        connection.execute(
                            schema_version.update()
                            .where(schema_version.c.singleton == 1)
                            .values(version=4, applied_at=utc_now())
                        )
                        version = 4
                    if version == 4:
                        if ExperimentalIndex.__tablename__ in missing:
                            ExperimentalIndex.__table__.create(connection)
                        connection.execute(
                            schema_version.update()
                            .where(schema_version.c.singleton == 1)
                            .values(version=5, applied_at=utc_now())
                        )
                        version = 5
                    if version == 5:
                        for model in _SCHEMA_V6_MODELS:
                            if model.__tablename__ in missing:
                                model.__table__.create(connection)
                        connection.execute(
                            schema_version.update()
                            .where(schema_version.c.singleton == 1)
                            .values(version=6, applied_at=utc_now())
                        )
                        version = 6
                    if version == 6:
                        for model in _SCHEMA_V7_MODELS:
                            if model.__tablename__ in missing:
                                model.__table__.create(connection)
                        connection.execute(
                            schema_version.update()
                            .where(schema_version.c.singleton == 1)
                            .values(version=7, applied_at=utc_now())
                        )
                        version = 7
                    if version == 7:
                        latest_revision_id = (
                            select(func.max(NotebookRevision.id))
                            .where(NotebookRevision.batch_id == Batch.id)
                            .correlate(Batch)
                            .scalar_subquery()
                        )
                        rows = connection.execute(
                            select(
                                Batch.id,
                                Batch.memo,
                                NotebookRevision.record,
                            ).outerjoin(
                                NotebookRevision,
                                NotebookRevision.id == latest_revision_id,
                            )
                        ).all()
                        for batch_id, batch_memo, record in rows:
                            revision_notes = (
                                record.get("notes", "")
                                if isinstance(record, dict)
                                else ""
                            )
                            if revision_notes is None:
                                revision_notes = ""
                            if not isinstance(revision_notes, str):
                                raise RuntimeError(
                                    "Latest notebook revision notes must be text"
                                )
                            if not revision_notes:
                                merged_memo = batch_memo
                            elif not batch_memo or revision_notes == batch_memo:
                                merged_memo = revision_notes
                            else:
                                merged_memo = f"{revision_notes}\n\n{batch_memo}"
                            if merged_memo != batch_memo:
                                connection.execute(
                                    Batch.__table__.update()
                                    .where(Batch.id == batch_id)
                                    .values(memo=merged_memo)
                                )
                        connection.execute(
                            schema_version.update()
                            .where(schema_version.c.singleton == 1)
                            .values(version=8, applied_at=utc_now())
                        )
                        version = 8
                    if version != SCHEMA_VERSION:
                        raise RuntimeError(
                            "Unsupported IndexCal database schema version "
                            f"{version!r}; expected {SCHEMA_VERSION}"
                        )
                connection.commit()
            except BaseException:
                connection.rollback()
                raise
    except BaseException:
        engine.dispose()
        raise

    app.extensions["indexcal_engine"] = engine
    return engine


def _engine() -> Engine:
    try:
        return current_app.extensions["indexcal_engine"]
    except KeyError as exc:
        raise RuntimeError("IndexCal database has not been initialized") from exc


@contextmanager
def db_session() -> Iterator[Session]:
    """Keep all read checks and queries in one SQLite snapshot."""
    with Session(_engine(), expire_on_commit=False) as db:
        # sqlite3 legacy transaction mode does not start a transaction for
        # SELECT. Explicit BEGIN ensures later queries observe the same state.
        db.connection().exec_driver_sql("BEGIN")
        yield db


@contextmanager
def write_session() -> Iterator[Session]:
    """Yield a serialized writer and atomically commit or roll back its work."""
    db = Session(_engine(), expire_on_commit=False)
    try:
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        yield db
        db.commit()
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()
