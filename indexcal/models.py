from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import (
    Boolean,
    JSON,
    CheckConstraint,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utc_now() -> str:
    """Return a timezone-explicit UTC timestamp suitable for persisted records."""
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


class Base(DeclarativeBase):
    pass


class Company(Base):
    __tablename__ = "companies"
    __table_args__ = (
        CheckConstraint("credential_epoch >= 1", name="ck_companies_credential_epoch"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False, unique=True)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    credential_epoch: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False, default=utc_now)


class Profile(Base):
    __tablename__ = "profiles"
    __table_args__ = (
        UniqueConstraint("company_id", "name", name="uq_profiles_company_name"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    company_id: Mapped[int] = mapped_column(
        ForeignKey("companies.id"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)


class SourceLog(Base):
    __tablename__ = "source_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    company_id: Mapped[int] = mapped_column(
        ForeignKey("companies.id"), nullable=False, index=True
    )
    batch_id: Mapped[int | None] = mapped_column(
        ForeignKey("batches.id"), nullable=True, index=True
    )
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    serial: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
    channel: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
    raw_bytes: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    observed_start: Mapped[str | None] = mapped_column(String(40), nullable=True)
    observed_end: Mapped[str | None] = mapped_column(String(40), nullable=True)
    concentration: Mapped[float | None] = mapped_column(Float, nullable=True)
    profile_id: Mapped[int | None] = mapped_column(
        ForeignKey("profiles.id"), nullable=True, index=True
    )
    created_at: Mapped[str] = mapped_column(String(40), nullable=False, default=utc_now)


class Batch(Base):
    __tablename__ = "batches"
    __table_args__ = (
        CheckConstraint(
            "visibility IN ('public', 'hidden', 'deleted')",
            name="ck_batches_visibility",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    company_id: Mapped[int] = mapped_column(
        ForeignKey("companies.id"), nullable=False, index=True
    )
    created_at: Mapped[str] = mapped_column(String(40), nullable=False, default=utc_now)
    memo: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    visibility: Mapped[str] = mapped_column(
        String(16), nullable=False, default="public", server_default="public"
    )


class BatchItem(Base):
    __tablename__ = "batch_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    batch_id: Mapped[int] = mapped_column(
        ForeignKey("batches.id"), nullable=False, index=True
    )
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    source_id: Mapped[int | None] = mapped_column(
        ForeignKey("source_logs.id"), nullable=True, index=True
    )
    run_id: Mapped[int | None] = mapped_column(
        ForeignKey("analysis_runs.id"), nullable=True, index=True
    )
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


class CalibrationRevision(Base):
    __tablename__ = "calibration_revisions"
    __table_args__ = (
        UniqueConstraint(
            "company_id",
            "serial",
            "channel",
            "revision",
            name="uq_calibration_revisions_identity",
        ),
        CheckConstraint("revision >= 1", name="ck_calibration_revisions_revision"),
        CheckConstraint("alpha > 0", name="ck_calibration_revisions_alpha"),
        CheckConstraint("n >= 0", name="ck_calibration_revisions_n"),
        CheckConstraint("sd IS NULL OR sd >= 0", name="ck_calibration_revisions_sd"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    company_id: Mapped[int] = mapped_column(
        ForeignKey("companies.id"), nullable=False, index=True
    )
    serial: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
    channel: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    alpha: Mapped[float] = mapped_column(Float, nullable=False)
    mode: Mapped[str] = mapped_column(String(32), nullable=False)
    n: Mapped[int] = mapped_column(Integer, nullable=False)
    sd: Mapped[float | None] = mapped_column(Float, nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    producer_version: Mapped[str] = mapped_column(String(64), nullable=False)
    profile_id: Mapped[int | None] = mapped_column(
        ForeignKey("profiles.id"), nullable=True, index=True
    )
    created_at: Mapped[str] = mapped_column(String(40), nullable=False, default=utc_now)


class CalibrationMember(Base):
    __tablename__ = "calibration_members"
    __table_args__ = (
        UniqueConstraint(
            "revision_id", "source_id", name="uq_calibration_members_revision_source"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    revision_id: Mapped[int] = mapped_column(
        ForeignKey("calibration_revisions.id"), nullable=False, index=True
    )
    source_id: Mapped[int] = mapped_column(
        ForeignKey("source_logs.id"), nullable=False, index=True
    )
    result: Mapped[Any] = mapped_column(JSON(none_as_null=True), nullable=False)


class AnalysisRun(Base):
    __tablename__ = "analysis_runs"
    __table_args__ = (CheckConstraint("alpha > 0", name="ck_analysis_runs_alpha"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source_id: Mapped[int] = mapped_column(
        ForeignKey("source_logs.id"), nullable=False, index=True
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("companies.id"), nullable=False, index=True
    )
    parent_id: Mapped[int | None] = mapped_column(
        ForeignKey("analysis_runs.id"), nullable=True, index=True
    )
    profile_id: Mapped[int | None] = mapped_column(
        ForeignKey("profiles.id"), nullable=True, index=True
    )
    profile_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    alpha: Mapped[float] = mapped_column(Float, nullable=False)
    alpha_mode: Mapped[str] = mapped_column(String(32), nullable=False)
    revision_id: Mapped[int | None] = mapped_column(
        ForeignKey("calibration_revisions.id"), nullable=True, index=True
    )
    concentration: Mapped[float | None] = mapped_column(Float, nullable=True)
    version: Mapped[str] = mapped_column(String(64), nullable=False)
    repairs: Mapped[Any] = mapped_column(
        JSON(none_as_null=True), nullable=False, default=list
    )
    result: Mapped[Any | None] = mapped_column(
        JSON(none_as_null=True), nullable=True
    )
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False, default=utc_now)


class ExperimentalIndex(Base):
    __tablename__ = "experimental_indices"

    run_id: Mapped[int] = mapped_column(
        ForeignKey("analysis_runs.id"), primary_key=True
    )
    method_version: Mapped[str] = mapped_column(String(64), primary_key=True)
    gamma: Mapped[float] = mapped_column(Float, nullable=False)
    soft_lambda: Mapped[float] = mapped_column(Float, nullable=False)
    index_k_adjusted: Mapped[float | None] = mapped_column(Float, nullable=True)
    index_soft_k: Mapped[float | None] = mapped_column(Float, nullable=True)
    soft_k_test: Mapped[float | None] = mapped_column(Float, nullable=True)
    soft_k_ref: Mapped[float | None] = mapped_column(Float, nullable=True)
    soft_min_r2: Mapped[float | None] = mapped_column(Float, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False, default=utc_now)


class Scenario(Base):
    __tablename__ = "calibration_scenarios"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    company_id: Mapped[int] = mapped_column(
        ForeignKey("companies.id"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    mode: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False, default=utc_now)
    results: Mapped[Any] = mapped_column(JSON(none_as_null=True), nullable=False)


class NotebookProfile(Base):
    __tablename__ = "notebook_profiles"
    __table_args__ = (
        UniqueConstraint(
            "company_id",
            "analyte",
            "name",
            "revision",
            name="uq_notebook_profiles_identity",
        ),
        CheckConstraint("revision >= 1", name="ck_notebook_profiles_revision"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    company_id: Mapped[int] = mapped_column(
        ForeignKey("companies.id"), nullable=False, index=True
    )
    analyte: Mapped[str] = mapped_column(String(120), nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    record: Mapped[Any] = mapped_column(JSON(none_as_null=True), nullable=False)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False, default=utc_now)


class NotebookRevision(Base):
    __tablename__ = "notebook_revisions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    batch_id: Mapped[int] = mapped_column(
        ForeignKey("batches.id"), nullable=False, index=True
    )
    analyte: Mapped[str | None] = mapped_column(Text, nullable=True)
    profile_id: Mapped[int | None] = mapped_column(
        ForeignKey("notebook_profiles.id"), nullable=True, index=True
    )
    record: Mapped[Any] = mapped_column(JSON(none_as_null=True), nullable=False)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False, default=utc_now)


class BatchReview(Base):
    __tablename__ = "batch_reviews"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    batch_id: Mapped[int] = mapped_column(
        ForeignKey("batches.id"), nullable=False, index=True
    )
    notebook_revision_id: Mapped[int] = mapped_column(
        ForeignKey("notebook_revisions.id"), nullable=False, index=True
    )
    manifest: Mapped[Any] = mapped_column(JSON(none_as_null=True), nullable=False)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False, default=utc_now)


class SharedCopy(Base):
    __tablename__ = "shared_copies"
    __table_args__ = (
        Index(
            "uq_shared_copies_active_company_source",
            "company_id",
            "source_id",
            unique=True,
            sqlite_where=text("active = 1"),
        ),
        CheckConstraint("active IN (0, 1)", name="ck_shared_copies_active"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    company_id: Mapped[int] = mapped_column(
        ForeignKey("companies.id"), nullable=False, index=True
    )
    batch_id: Mapped[int] = mapped_column(
        ForeignKey("batches.id"), nullable=False, index=True
    )
    source_id: Mapped[int] = mapped_column(
        ForeignKey("source_logs.id"), nullable=False, index=True
    )
    run_id: Mapped[int] = mapped_column(
        ForeignKey("analysis_runs.id"), nullable=False, index=True
    )
    review_id: Mapped[int] = mapped_column(
        ForeignKey("batch_reviews.id"), nullable=False, index=True
    )
    analyte: Mapped[str] = mapped_column(String(120), nullable=False)
    raw_bytes: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    snapshot: Mapped[Any] = mapped_column(JSON(none_as_null=True), nullable=False)
    active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="1"
    )
    created_at: Mapped[str] = mapped_column(String(40), nullable=False, default=utc_now)


class SharedEvent(Base):
    __tablename__ = "shared_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    copy_id: Mapped[int] = mapped_column(
        ForeignKey("shared_copies.id"), nullable=False, index=True
    )
    action: Mapped[str] = mapped_column(String(32), nullable=False)
    actor: Mapped[str] = mapped_column(String(120), nullable=False)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False, default=utc_now)


class SettingRevision(Base):
    __tablename__ = "setting_revisions"
    __table_args__ = (
        Index(
            "uq_setting_revisions_shared_scope",
            "analyte",
            "metric",
            "version",
            unique=True,
            sqlite_where=text("company_id IS NULL"),
        ),
        Index(
            "uq_setting_revisions_private_scope",
            "company_id",
            "analyte",
            "metric",
            "version",
            unique=True,
            sqlite_where=text("company_id IS NOT NULL"),
        ),
        CheckConstraint("version >= 1", name="ck_setting_revisions_version"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    company_id: Mapped[int | None] = mapped_column(
        ForeignKey("companies.id"), nullable=True, index=True
    )
    analyte: Mapped[str] = mapped_column(String(120), nullable=False)
    metric: Mapped[str] = mapped_column(String(120), nullable=False)
    value: Mapped[Any] = mapped_column(JSON(none_as_null=True), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False, default=utc_now)
    actor: Mapped[str] = mapped_column(String(120), nullable=False)


class BatchSettingPin(Base):
    __tablename__ = "batch_setting_pins"

    batch_id: Mapped[int] = mapped_column(
        ForeignKey("batches.id"), primary_key=True
    )
    analyte: Mapped[str | None] = mapped_column(String(120), nullable=True)
    setting_ids: Mapped[Any] = mapped_column(
        JSON(none_as_null=True), nullable=False
    )
    created_at: Mapped[str] = mapped_column(String(40), nullable=False, default=utc_now)


class ComparisonRecord(Base):
    __tablename__ = "comparison_records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    company_id: Mapped[int | None] = mapped_column(
        ForeignKey("companies.id"), nullable=True, index=True
    )
    analyte: Mapped[str] = mapped_column(String(120), nullable=False)
    actor: Mapped[str] = mapped_column(String(120), nullable=False)
    payload: Mapped[Any] = mapped_column(JSON(none_as_null=True), nullable=False)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False, default=utc_now)


class DerivedResult(Base):
    __tablename__ = "derived_results"
    __table_args__ = (
        CheckConstraint(
            "(run_id IS NOT NULL AND copy_id IS NULL) OR "
            "(run_id IS NULL AND copy_id IS NOT NULL)",
            name="ck_derived_results_exactly_one_member",
        ),
        UniqueConstraint(
            "setting_id", "run_id", name="uq_derived_results_setting_run"
        ),
        UniqueConstraint(
            "setting_id", "copy_id", name="uq_derived_results_setting_copy"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    setting_id: Mapped[int] = mapped_column(
        ForeignKey("setting_revisions.id"), nullable=False, index=True
    )
    run_id: Mapped[int | None] = mapped_column(
        ForeignKey("analysis_runs.id"), nullable=True, index=True
    )
    copy_id: Mapped[int | None] = mapped_column(
        ForeignKey("shared_copies.id"), nullable=True, index=True
    )
    value: Mapped[float | None] = mapped_column(Float, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    details: Mapped[Any] = mapped_column(JSON(none_as_null=True), nullable=False)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False, default=utc_now)


class RecalculationJob(Base):
    __tablename__ = "recalculation_jobs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    setting_id: Mapped[int] = mapped_column(
        ForeignKey("setting_revisions.id"), nullable=False, index=True
    )
    actor: Mapped[str] = mapped_column(String(120), nullable=False)
    items: Mapped[Any] = mapped_column(JSON(none_as_null=True), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False, default=utc_now)


class OperatorCredential(Base):
    __tablename__ = "operator_credentials"
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_operator_credentials_singleton"),
        CheckConstraint(
            "credential_epoch >= 1",
            name="ck_operator_credentials_credential_epoch",
        ),
    )

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=False, default=1, server_default="1"
    )
    password_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)
    credential_epoch: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
