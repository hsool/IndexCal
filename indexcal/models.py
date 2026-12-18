from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import (
    Boolean,
    JSON,
    CheckConstraint,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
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
        Index(
            "ux_batches_company_id_id",
            "company_id",
            "id",
            unique=True,
        ),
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


class BatchReflection(Base):
    __tablename__ = "batch_reflections"
    __table_args__ = (
        CheckConstraint("version >= 1", name="ck_batch_reflections_version"),
    )

    batch_id: Mapped[int] = mapped_column(
        ForeignKey("batches.id"), primary_key=True
    )
    text: Mapped[str] = mapped_column(Text, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False, default=utc_now)
    updated_at: Mapped[str] = mapped_column(String(40), nullable=False, default=utc_now)


class BatchItem(Base):
    __tablename__ = "batch_items"
    __table_args__ = (
        Index(
            "ux_batch_items_batch_id_id",
            "batch_id",
            "id",
            unique=True,
        ),
    )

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


class BatchManifest(Base):
    __tablename__ = "batch_manifests"
    __table_args__ = (
        UniqueConstraint(
            "company_id",
            "request_key",
            name="uq_batch_manifests_company_request",
        ),
        ForeignKeyConstraint(
            ["company_id", "basis_id"],
            ["basis_revisions.company_id", "basis_revisions.id"],
            name="fk_batch_manifests_company_basis",
        ),
        ForeignKeyConstraint(
            ["company_id", "batch_id"],
            ["batches.company_id", "batches.id"],
            name="fk_batch_manifests_company_batch",
        ),
        CheckConstraint(
            "length(fingerprint) = 64",
            name="ck_batch_manifests_fingerprint",
        ),
    )

    batch_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    company_id: Mapped[int] = mapped_column(
        ForeignKey("companies.id"), nullable=False, index=True
    )
    request_key: Mapped[str] = mapped_column(String(128), nullable=False)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    basis_id: Mapped[int] = mapped_column(Integer, nullable=False)
    analyte: Mapped[str] = mapped_column(String(120), nullable=False)
    initial_memo: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[str] = mapped_column(String(40), nullable=False, default=utc_now)


class BatchManifestSlot(Base):
    __tablename__ = "batch_manifest_slots"
    __table_args__ = (
        UniqueConstraint(
            "batch_id",
            "ordinal",
            name="uq_batch_manifest_slots_ordinal",
        ),
        UniqueConstraint(
            "batch_id",
            "slot_key",
            name="uq_batch_manifest_slots_key",
        ),
        ForeignKeyConstraint(
            ["batch_id", "batch_item_id"],
            ["batch_items.batch_id", "batch_items.id"],
            name="fk_batch_manifest_slots_batch_item",
        ),
        ForeignKeyConstraint(
            ["id", "current_attempt_id"],
            ["batch_slot_attempts.slot_id", "batch_slot_attempts.id"],
            name="fk_batch_manifest_slots_current_attempt",
        ),
        CheckConstraint(
            "typeof(ordinal) = 'integer' AND ordinal >= 0",
            name="ck_batch_manifest_slots_ordinal",
        ),
        CheckConstraint(
            "typeof(expected_size) = 'integer' AND expected_size >= 0",
            name="ck_batch_manifest_slots_expected_size",
        ),
        CheckConstraint(
            "length(expected_sha256) = 64",
            name="ck_batch_manifest_slots_expected_sha256",
        ),
        CheckConstraint(
            "concentration >= 0",
            name="ck_batch_manifest_slots_concentration",
        ),
    )

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement="ignore_fk"
    )
    batch_id: Mapped[int] = mapped_column(
        ForeignKey("batch_manifests.batch_id"), nullable=False, index=True
    )
    batch_item_id: Mapped[int] = mapped_column(Integer, nullable=False, unique=True)
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    slot_key: Mapped[str] = mapped_column(String(128), nullable=False)
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    expected_size: Mapped[int] = mapped_column(Integer, nullable=False)
    expected_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    concentration: Mapped[float] = mapped_column(Float, nullable=False)
    concentration_unit: Mapped[str] = mapped_column(String(120), nullable=False)
    current_attempt_id: Mapped[int | None] = mapped_column(
        Integer, nullable=True, index=True
    )


class BatchSlotAttempt(Base):
    __tablename__ = "batch_slot_attempts"
    __table_args__ = (
        Index(
            "uq_batch_slot_attempts_source_owner",
            "source_id",
            unique=True,
            sqlite_where=text("source_id IS NOT NULL"),
        ),
        Index(
            "uq_batch_slot_attempts_run_owner",
            "run_id",
            unique=True,
            sqlite_where=text("run_id IS NOT NULL"),
        ),
        UniqueConstraint(
            "slot_id",
            "id",
            name="uq_batch_slot_attempts_slot_id",
        ),
        UniqueConstraint(
            "slot_id",
            "generation",
            name="uq_batch_slot_attempts_generation",
        ),
        UniqueConstraint(
            "slot_id",
            "request_key",
            name="uq_batch_slot_attempts_request",
        ),
        ForeignKeyConstraint(
            ["slot_id", "previous_attempt_id"],
            ["batch_slot_attempts.slot_id", "batch_slot_attempts.id"],
            name="fk_batch_slot_attempts_previous",
        ),
        CheckConstraint(
            "typeof(generation) = 'integer' AND generation >= 1",
            name="ck_batch_slot_attempts_generation",
        ),
        CheckConstraint(
            "(generation = 1 AND previous_attempt_id IS NULL "
            "AND request_key IS NULL) OR "
            "(generation > 1 AND previous_attempt_id IS NOT NULL "
            "AND request_key IS NOT NULL)",
            name="ck_batch_slot_attempts_retry_identity",
        ),
        CheckConstraint(
            "status IN "
            "('reserved', 'pending', 'running', 'succeeded', 'failed', 'interrupted')",
            name="ck_batch_slot_attempts_status",
        ),
        CheckConstraint(
            "typeof(credential_epoch) = 'integer' AND credential_epoch >= 1",
            name="ck_batch_slot_attempts_credential_epoch",
        ),
        CheckConstraint(
            "grant_expires_at > 0 AND grant_expires_at < 1.0e308",
            name="ck_batch_slot_attempts_grant_expires_at",
        ),
        CheckConstraint(
            "receive_expires_at > 0 AND receive_expires_at < 1.0e308",
            name="ck_batch_slot_attempts_receive_expires_at",
        ),
        CheckConstraint(
            "(lease_owner IS NULL AND lease_token IS NULL "
            "AND lease_expires_at IS NULL) OR "
            "(lease_owner IS NOT NULL AND lease_token IS NOT NULL "
            "AND lease_expires_at IS NOT NULL "
            "AND lease_expires_at > 0 AND lease_expires_at < 1.0e308)",
            name="ck_batch_slot_attempts_lease",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    slot_id: Mapped[int] = mapped_column(
        ForeignKey("batch_manifest_slots.id"), nullable=False, index=True
    )
    previous_attempt_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    generation: Mapped[int] = mapped_column(Integer, nullable=False)
    request_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    credential_epoch: Mapped[int] = mapped_column(Integer, nullable=False)
    grant_expires_at: Mapped[float] = mapped_column(Float, nullable=False)
    receive_expires_at: Mapped[float] = mapped_column(Float, nullable=False)
    lease_owner: Mapped[str | None] = mapped_column(String(128), nullable=True)
    lease_token: Mapped[str | None] = mapped_column(String(128), nullable=True)
    lease_expires_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    source_id: Mapped[int | None] = mapped_column(
        ForeignKey("source_logs.id"), nullable=True, index=True
    )
    run_id: Mapped[int | None] = mapped_column(
        ForeignKey("analysis_runs.id"), nullable=True, index=True
    )
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False, default=utc_now)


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


class BasisRevision(Base):
    __tablename__ = "basis_revisions"
    __table_args__ = (
        UniqueConstraint(
            "company_id", "revision", name="uq_basis_revisions_company_revision"
        ),
        UniqueConstraint(
            "company_id", "id", name="uq_basis_revisions_company_id"
        ),
        CheckConstraint(
            "typeof(revision) = 'integer' AND revision >= 1",
            name="ck_basis_revisions_revision",
        ),
        CheckConstraint(
            "gamma >= 0 AND gamma <= 1", name="ck_basis_revisions_gamma"
        ),
        CheckConstraint(
            "soft_lambda >= 0 AND soft_lambda <= 10",
            name="ck_basis_revisions_soft_lambda",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    company_id: Mapped[int] = mapped_column(
        ForeignKey("companies.id"), nullable=False, index=True
    )
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    calibrations: Mapped[Any] = mapped_column(JSON(none_as_null=True), nullable=False)
    gamma: Mapped[float] = mapped_column(Float, nullable=False)
    soft_lambda: Mapped[float] = mapped_column(Float, nullable=False)
    method_version: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False, default=utc_now)


class CompanyBasisState(Base):
    __tablename__ = "company_basis_states"
    __table_args__ = (
        ForeignKeyConstraint(
            ["company_id", "confirmed_basis_id"],
            ["basis_revisions.company_id", "basis_revisions.id"],
            name="fk_company_basis_states_confirmed_basis",
        ),
        ForeignKeyConstraint(
            ["company_id", "candidate_basis_id"],
            ["basis_revisions.company_id", "basis_revisions.id"],
            name="fk_company_basis_states_candidate_basis",
        ),
        CheckConstraint(
            "candidate_basis_id IS NULL OR candidate_basis_id != confirmed_basis_id",
            name="ck_company_basis_states_distinct_pointers",
        ),
        CheckConstraint(
            "comparison_ready IN (0, 1)", name="ck_company_basis_states_ready"
        ),
    )

    company_id: Mapped[int] = mapped_column(
        ForeignKey("companies.id"), primary_key=True
    )
    confirmed_basis_id: Mapped[int] = mapped_column(Integer, nullable=False)
    candidate_basis_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    comparison_ready: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    created_at: Mapped[str] = mapped_column(String(40), nullable=False, default=utc_now)


class BasisRollout(Base):
    __tablename__ = "basis_rollouts"
    __table_args__ = (
        ForeignKeyConstraint(
            ["company_id", "target_basis_id"],
            ["basis_revisions.company_id", "basis_revisions.id"],
            name="fk_basis_rollouts_target_basis",
        ),
        ForeignKeyConstraint(
            ["company_id", "previous_basis_id"],
            ["basis_revisions.company_id", "basis_revisions.id"],
            name="fk_basis_rollouts_previous_basis",
        ),
        Index(
            "uq_basis_rollouts_active_company",
            "company_id",
            unique=True,
            sqlite_where=text("status != 'cutover'"),
        ),
        CheckConstraint(
            "kind IN ('initial', 'candidate')",
            name="ck_basis_rollouts_kind",
        ),
        CheckConstraint(
            "status IN ('enumerating', 'active', 'cutover')",
            name="ck_basis_rollouts_status",
        ),
        CheckConstraint(
            "slot_scan_max >= 0 AND run_scan_max >= 0 "
            "AND legacy_scan_max >= 0",
            name="ck_basis_rollouts_scan_max",
        ),
        CheckConstraint(
            "slot_cursor >= 0 AND slot_cursor <= slot_scan_max "
            "AND run_cursor >= 0 AND run_cursor <= run_scan_max "
            "AND legacy_cursor >= 0 AND legacy_cursor <= legacy_scan_max",
            name="ck_basis_rollouts_cursor",
        ),
        CheckConstraint(
            "(kind = 'initial' AND target_basis_id = previous_basis_id) OR "
            "(kind = 'candidate' AND target_basis_id != previous_basis_id)",
            name="ck_basis_rollouts_pointer_relation",
        ),
    )

    target_basis_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    company_id: Mapped[int] = mapped_column(
        ForeignKey("companies.id"), nullable=False, index=True
    )
    previous_basis_id: Mapped[int] = mapped_column(Integer, nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    actor: Mapped[str] = mapped_column(String(120), nullable=False)
    slot_scan_max: Mapped[int] = mapped_column(Integer, nullable=False)
    run_scan_max: Mapped[int] = mapped_column(Integer, nullable=False)
    legacy_scan_max: Mapped[int] = mapped_column(Integer, nullable=False)
    slot_cursor: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    run_cursor: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    legacy_cursor: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    created_at: Mapped[str] = mapped_column(String(40), nullable=False, default=utc_now)
    cutover_at: Mapped[str | None] = mapped_column(String(40), nullable=True)


class BasisWorkItem(Base):
    __tablename__ = "basis_work_items"
    __table_args__ = (
        ForeignKeyConstraint(
            ["company_id", "batch_id"],
            ["batches.company_id", "batches.id"],
            name="fk_basis_work_items_company_batch",
        ),
        ForeignKeyConstraint(
            ["company_id", "basis_id"],
            ["basis_revisions.company_id", "basis_revisions.id"],
            name="fk_basis_work_items_basis",
        ),
        ForeignKeyConstraint(
            ["slot_id", "attempt_id"],
            ["batch_slot_attempts.slot_id", "batch_slot_attempts.id"],
            name="fk_basis_work_items_slot_attempt",
        ),
        UniqueConstraint(
            "basis_id",
            "evidence_kind",
            "evidence_id",
            "representative_generation",
            name="uq_basis_work_items_evidence",
        ),
        Index(
            "ix_basis_work_items_claim",
            "status",
            "next_eligible_at",
            "lease_expires_at",
            "id",
        ),
        CheckConstraint(
            "evidence_kind IN ('slot', 'run', 'legacy_failure')",
            name="ck_basis_work_items_evidence_kind",
        ),
        CheckConstraint(
            "status IN "
            "('waiting', 'pending', 'leased', 'succeeded', 'terminal', 'superseded')",
            name="ck_basis_work_items_status",
        ),
        CheckConstraint(
            "typeof(representative_generation) = 'integer' "
            "AND representative_generation >= 0",
            name="ck_basis_work_items_generation",
        ),
        CheckConstraint(
            "(evidence_kind = 'slot' AND slot_id IS NOT NULL "
            "AND attempt_id IS NOT NULL AND batch_id IS NOT NULL "
            "AND batch_item_id IS NOT NULL "
            "AND representative_generation >= 1) OR "
            "(evidence_kind = 'run' AND slot_id IS NULL "
            "AND attempt_id IS NULL AND batch_item_id IS NULL "
            "AND source_id IS NOT NULL AND run_id IS NOT NULL "
            "AND representative_generation = 0) OR "
            "(evidence_kind = 'legacy_failure' AND slot_id IS NULL "
            "AND attempt_id IS NULL AND batch_id IS NOT NULL "
            "AND batch_item_id IS NOT NULL AND run_id IS NULL "
            "AND representative_generation = 0)",
            name="ck_basis_work_items_evidence_refs",
        ),
        CheckConstraint(
            "(status = 'leased' AND lease_owner IS NOT NULL "
            "AND lease_token IS NOT NULL AND lease_expires_at IS NOT NULL "
            "AND lease_expires_at > 0 AND lease_expires_at < 1.0e308) OR "
            "(status != 'leased' AND lease_owner IS NULL "
            "AND lease_token IS NULL AND lease_expires_at IS NULL)",
            name="ck_basis_work_items_lease",
        ),
        CheckConstraint(
            "typeof(lease_generation) = 'integer' AND lease_generation >= 0",
            name="ck_basis_work_items_lease_generation",
        ),
        CheckConstraint(
            "next_eligible_at >= 0 AND next_eligible_at < 1.0e308",
            name="ck_basis_work_items_next_eligible",
        ),
        CheckConstraint(
            "typeof(failure_count) = 'integer' AND failure_count >= 0",
            name="ck_basis_work_items_failure_count",
        ),
        CheckConstraint(
            "(status IN ('terminal', 'superseded') "
            "AND failure_category IS NOT NULL) OR "
            "(status NOT IN ('terminal', 'superseded'))",
            name="ck_basis_work_items_terminal_failure",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    company_id: Mapped[int] = mapped_column(
        ForeignKey("companies.id"), nullable=False, index=True
    )
    basis_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    evidence_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    evidence_id: Mapped[int] = mapped_column(Integer, nullable=False)
    representative_generation: Mapped[int] = mapped_column(Integer, nullable=False)
    batch_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    slot_id: Mapped[int | None] = mapped_column(
        ForeignKey("batch_manifest_slots.id"), nullable=True, index=True
    )
    attempt_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    batch_item_id: Mapped[int | None] = mapped_column(
        ForeignKey("batch_items.id"), nullable=True, index=True
    )
    source_id: Mapped[int | None] = mapped_column(
        ForeignKey("source_logs.id"), nullable=True, index=True
    )
    run_id: Mapped[int | None] = mapped_column(
        ForeignKey("analysis_runs.id"), nullable=True, index=True
    )
    analyte: Mapped[str | None] = mapped_column(String(120), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    failure_category: Mapped[str | None] = mapped_column(String(64), nullable=True)
    failure_detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    failure_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    lease_owner: Mapped[str | None] = mapped_column(String(128), nullable=True)
    lease_token: Mapped[str | None] = mapped_column(String(128), nullable=True)
    lease_expires_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    lease_generation: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    next_eligible_at: Mapped[float] = mapped_column(
        Float, nullable=False, default=0.0, server_default="0"
    )
    created_at: Mapped[str] = mapped_column(String(40), nullable=False, default=utc_now)
    updated_at: Mapped[str] = mapped_column(String(40), nullable=False, default=utc_now)


class BasisWorkResult(Base):
    __tablename__ = "basis_work_results"
    __table_args__ = (
        CheckConstraint(
            "length(result_key) = 64",
            name="ck_basis_work_results_key",
        ),
    )

    work_item_id: Mapped[int] = mapped_column(
        ForeignKey("basis_work_items.id"), primary_key=True
    )
    result_key: Mapped[str] = mapped_column(
        String(64), nullable=False, unique=True
    )
    input_version: Mapped[str] = mapped_column(String(128), nullable=False)
    payload: Mapped[Any] = mapped_column(JSON(none_as_null=True), nullable=False)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False, default=utc_now)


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
