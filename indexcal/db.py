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

from .basis import create_initial_basis
from .basis_rollout import seed_initial_rollout
from .models import (
    Base,
    Batch,
    BatchManifest,
    BatchManifestSlot,
    BatchReflection,
    BatchReview,
    BatchSettingPin,
    BatchSlotAttempt,
    BasisRevision,
    BasisRollout,
    BasisWorkItem,
    BasisWorkResult,
    ComparisonRecord,
    Company,
    CompanyBasisState,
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

SCHEMA_VERSION = 12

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

_SCHEMA_V9_MODELS = (BasisRevision, CompanyBasisState)

_SCHEMA_V10_MODELS = (BatchManifest, BatchManifestSlot, BatchSlotAttempt)

_SCHEMA_V11_MODELS = (BasisRollout, BasisWorkItem, BasisWorkResult)

_SCHEMA_V12_MODELS = (BatchReflection,)

schema_version = Table(
    "indexcal_schema_version",
    Base.metadata,
    Column("singleton", Integer, primary_key=True),
    Column("version", Integer, nullable=False),
    Column("applied_at", String(40), nullable=False),
    CheckConstraint("singleton = 1", name="ck_indexcal_schema_version_singleton"),
)


def init_db(app: Flask, *, upgrade: bool = False) -> Engine:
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
                    if upgrade:
                        raise RuntimeError(
                            "Cannot upgrade an uninitialized IndexCal database"
                        )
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
                        *(model.__tablename__ for model in _SCHEMA_V9_MODELS),
                        *(model.__tablename__ for model in _SCHEMA_V10_MODELS),
                        *(model.__tablename__ for model in _SCHEMA_V11_MODELS),
                        *(model.__tablename__ for model in _SCHEMA_V12_MODELS),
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
                    missing_v9_tables = {
                        model.__tablename__
                        for model in _SCHEMA_V9_MODELS
                        if model.__tablename__ in missing
                    }
                    if missing_v9_tables and version not in (
                        1,
                        2,
                        3,
                        4,
                        5,
                        6,
                        7,
                        8,
                    ):
                        missing_names = ", ".join(sorted(missing_v9_tables))
                        raise RuntimeError(
                            "IndexCal database schema is incomplete; missing: "
                            f"{missing_names}"
                        )
                    missing_v10_tables = {
                        model.__tablename__
                        for model in _SCHEMA_V10_MODELS
                        if model.__tablename__ in missing
                    }
                    if missing_v10_tables and version not in (
                        1,
                        2,
                        3,
                        4,
                        5,
                        6,
                        7,
                        8,
                        9,
                    ):
                        missing_names = ", ".join(sorted(missing_v10_tables))
                        raise RuntimeError(
                            "IndexCal database schema is incomplete; missing: "
                            f"{missing_names}"
                        )
                    missing_v11_tables = {
                        model.__tablename__
                        for model in _SCHEMA_V11_MODELS
                        if model.__tablename__ in missing
                    }
                    if missing_v11_tables and version not in (
                        1,
                        2,
                        3,
                        4,
                        5,
                        6,
                        7,
                        8,
                        9,
                        10,
                    ):
                        missing_names = ", ".join(sorted(missing_v11_tables))
                        raise RuntimeError(
                            "IndexCal database schema is incomplete; missing: "
                            f"{missing_names}"
                        )
                    missing_v12_tables = {
                        model.__tablename__
                        for model in _SCHEMA_V12_MODELS
                        if model.__tablename__ in missing
                    }
                    if missing_v12_tables and version not in (
                        1,
                        2,
                        3,
                        4,
                        5,
                        6,
                        7,
                        8,
                        9,
                        10,
                        11,
                    ):
                        missing_names = ", ".join(sorted(missing_v12_tables))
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
                    if version == 8:
                        for model in _SCHEMA_V9_MODELS:
                            if model.__tablename__ in missing:
                                model.__table__.create(connection)
                        migration_db = Session(
                            bind=connection, expire_on_commit=False
                        )
                        try:
                            company_ids = migration_db.scalars(
                                select(Company.id).order_by(Company.id)
                            ).all()
                            for company_id in company_ids:
                                create_initial_basis(
                                    migration_db,
                                    company_id=company_id,
                                    comparison_ready=False,
                                )
                            migration_db.flush()
                        finally:
                            migration_db.close()
                        connection.execute(
                            schema_version.update()
                            .where(schema_version.c.singleton == 1)
                            .values(version=9, applied_at=utc_now())
                        )
                        version = 9
                    if version == 9:
                        connection.exec_driver_sql(
                            "CREATE UNIQUE INDEX IF NOT EXISTS "
                            "ux_batches_company_id_id "
                            "ON batches (company_id, id)"
                        )
                        connection.exec_driver_sql(
                            "CREATE UNIQUE INDEX IF NOT EXISTS "
                            "ux_batch_items_batch_id_id "
                            "ON batch_items (batch_id, id)"
                        )
                        for model in _SCHEMA_V10_MODELS:
                            if model.__tablename__ in missing:
                                model.__table__.create(connection)
                        connection.execute(
                            schema_version.update()
                            .where(schema_version.c.singleton == 1)
                            .values(version=10, applied_at=utc_now())
                        )
                        version = 10
                    if version == 10:
                        for model in _SCHEMA_V11_MODELS:
                            if model.__tablename__ in missing:
                                model.__table__.create(connection)
                        connection.exec_driver_sql(
                            """
                            UPDATE batch_items
                            SET status = 'interrupted',
                                error = COALESCE(
                                    error,
                                    'legacy analysis was interrupted by schema upgrade'
                                )
                            WHERE run_id IN (
                                SELECT analysis_runs.id
                                FROM analysis_runs
                                WHERE analysis_runs.status IN ('pending', 'running')
                                  AND NOT EXISTS (
                                      SELECT 1
                                      FROM batch_slot_attempts
                                      WHERE batch_slot_attempts.run_id =
                                            analysis_runs.id
                                  )
                            )
                            """
                        )
                        connection.exec_driver_sql(
                            """
                            UPDATE analysis_runs
                            SET status = 'interrupted',
                                error = COALESCE(
                                    error,
                                    'legacy analysis was interrupted by schema upgrade'
                                )
                            WHERE status IN ('pending', 'running')
                              AND NOT EXISTS (
                                  SELECT 1
                                  FROM batch_slot_attempts
                                  WHERE batch_slot_attempts.run_id =
                                        analysis_runs.id
                              )
                            """
                        )
                        connection.exec_driver_sql(
                            """
                            UPDATE batch_items
                            SET status = 'interrupted',
                                error = COALESCE(
                                    error,
                                    'legacy upload was interrupted by schema upgrade'
                                )
                            WHERE run_id IS NULL
                              AND status NOT IN ('failed', 'interrupted')
                              AND NOT EXISTS (
                                  SELECT 1
                                  FROM batch_manifest_slots
                                  WHERE batch_manifest_slots.batch_item_id =
                                        batch_items.id
                              )
                            """
                        )
                        connection.exec_driver_sql(
                            """
                            UPDATE company_basis_states
                            SET comparison_ready = 0
                            WHERE candidate_basis_id IS NULL
                              AND (
                                  EXISTS (
                                      SELECT 1
                                      FROM analysis_runs
                                      WHERE analysis_runs.company_id =
                                            company_basis_states.company_id
                                  )
                                  OR EXISTS (
                                      SELECT 1
                                      FROM batch_items
                                      JOIN batches
                                        ON batches.id = batch_items.batch_id
                                      WHERE batches.company_id =
                                            company_basis_states.company_id
                                  )
                              )
                            """
                        )
                        migration_db = Session(
                            bind=connection, expire_on_commit=False
                        )
                        try:
                            company_ids = migration_db.scalars(
                                select(CompanyBasisState.company_id)
                                .where(CompanyBasisState.comparison_ready == 0)
                                .order_by(CompanyBasisState.company_id)
                            ).all()
                            for company_id in company_ids:
                                seed_initial_rollout(
                                    migration_db,
                                    company_id=company_id,
                                )
                            migration_db.flush()
                        finally:
                            migration_db.close()
                        connection.execute(
                            schema_version.update()
                            .where(schema_version.c.singleton == 1)
                            .values(version=11, applied_at=utc_now())
                        )
                        version = 11
                    if version == 11:
                        for model in _SCHEMA_V12_MODELS:
                            if model.__tablename__ in missing:
                                model.__table__.create(connection)
                        connection.execute(
                            schema_version.update()
                            .where(schema_version.c.singleton == 1)
                            .values(version=12, applied_at=utc_now())
                        )
                        version = 12
                    if version != SCHEMA_VERSION:
                        raise RuntimeError(
                            "Unsupported IndexCal database schema version "
                            f"{version!r}; expected {SCHEMA_VERSION}"
                        )
                    if upgrade:
                        from .recalculation import (
                            interrupt_pending_recalculations,
                        )

                        migration_db = Session(
                            bind=connection, expire_on_commit=False
                        )
                        try:
                            interrupt_pending_recalculations(
                                migration_db,
                                "recalculation was interrupted by schema upgrade",
                            )
                            migration_db.flush()
                        finally:
                            migration_db.close()
                    connection.exec_driver_sql(
                        "CREATE UNIQUE INDEX IF NOT EXISTS "
                        "uq_batch_slot_attempts_source_owner "
                        "ON batch_slot_attempts (source_id) "
                        "WHERE source_id IS NOT NULL"
                    )
                    connection.exec_driver_sql(
                        "CREATE UNIQUE INDEX IF NOT EXISTS "
                        "uq_batch_slot_attempts_run_owner "
                        "ON batch_slot_attempts (run_id) "
                        "WHERE run_id IS NOT NULL"
                    )
                    attempt_columns = {
                        column["name"]: column
                        for column in inspect(connection).get_columns(
                            BatchSlotAttempt.__tablename__
                        )
                    }
                    receive_deadline = attempt_columns.get(
                        "receive_expires_at"
                    )
                    if (
                        receive_deadline is None
                        or receive_deadline.get("nullable") is not False
                    ):
                        raise RuntimeError(
                            "IndexCal v10 batch slot attempts require a "
                            "non-null receive_expires_at deadline"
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
