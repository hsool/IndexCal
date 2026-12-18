from __future__ import annotations

import copy
from dataclasses import dataclass
import hashlib
import json
from math import isfinite
import secrets
from typing import Any

from sqlalchemy import and_, exists, func, or_, select, text
from sqlalchemy.orm import Session

from .basis import (
    current_calibration_snapshot,
    get_basis_revision,
    validate_basis_parameters,
)
from .calc.experimental import METHOD_VERSION
from .models import (
    AnalysisRun,
    BasisRevision,
    BasisRollout,
    BasisWorkItem,
    BasisWorkResult,
    Batch,
    BatchItem,
    BatchManifest,
    BatchManifestSlot,
    BatchSettingPin,
    BatchSlotAttempt,
    Company,
    CompanyBasisState,
    SourceLog,
    utc_now,
)

MAX_ENUMERATION_PAGE = 100
_MAX_SQLITE_ID = (1 << 63) - 1
_TERMINAL_UPLOAD_STATUSES = {"failed", "interrupted"}
_PERMANENT_CALC_FAILURES = {"calculation_failed", "invalid_input"}
_UPLOAD_EXPIRED_ERROR = "upload was not received before its deadline"
_FAILURE_CATEGORIES = {
    "analysis_failed",
    "calculation_failed",
    "infrastructure",
    "invalid_input",
    "legacy_failure",
    "source_only_failure",
    "source_missing",
    "superseded",
    "upload_expired",
    "upload_failed",
    "upload_interrupted",
}


class BasisRolloutConflict(ValueError):
    """The requested rollout transition conflicts with authoritative state."""


class BasisLeaseConflict(ValueError):
    """A work lease is absent, expired, or no longer current."""


class BasisRolloutNotReady(ValueError):
    """Exact current evidence is not ready for an atomic cutover."""


@dataclass(frozen=True, slots=True)
class WorkLease:
    work_item_id: int
    company_id: int
    basis_id: int
    evidence_kind: str
    evidence_id: int
    representative_generation: int
    batch_id: int | None
    slot_id: int | None
    attempt_id: int | None
    batch_item_id: int | None
    source_id: int | None
    run_id: int | None
    analyte: str | None
    owner: str
    token: str
    lease_generation: int
    expires_at: float
    expired_takeover: bool = False


@dataclass(frozen=True, slots=True)
class RolloutProgress:
    company_id: int
    target_basis_id: int
    kind: str
    status: str
    enumeration_complete: bool
    cursors: tuple[int, int, int]
    scan_maxima: tuple[int, int, int]
    counts: dict[str, int]
    failure_counts: dict[str, int]


@dataclass(frozen=True, slots=True)
class BasisProgressSnapshot:
    company_id: int
    confirmed_basis_id: int
    comparison_ready: bool
    kind: str | None
    target_basis_id: int | None
    phase: str
    discovered: int | None
    total: int | None
    completed: int | None
    remaining: int | None
    failed: int | None
    retrying: int | None
    failure_counts: dict[str, int]
    cutover_at: str | None


@dataclass(frozen=True, slots=True)
class RolloutEnumeration:
    company_id: int
    target_basis_id: int
    status: str
    enumeration_complete: bool
    processed: int
    cursors: tuple[int, int, int]
    scan_maxima: tuple[int, int, int]


@dataclass(frozen=True, slots=True)
class ComparisonOutcome:
    work_item_id: int
    company_id: int
    basis_id: int
    evidence_kind: str
    evidence_id: int
    representative_generation: int
    batch_id: int | None
    slot_id: int | None
    attempt_id: int | None
    batch_item_id: int | None
    source_id: int | None
    run_id: int | None
    analyte: str | None
    status: str
    failure_category: str | None
    result_key: str | None
    input_version: str | None
    payload: dict[str, Any] | None


@dataclass(frozen=True, slots=True)
class _RunInput:
    id: int
    company_id: int
    source_id: int
    source_batch_id: int | None
    status: str


def _positive_id(value: object, label: str) -> int:
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not 1 <= value <= _MAX_SQLITE_ID
    ):
        raise ValueError(f"{label} must be a positive integer")
    return value


def _bounded_text(value: object, label: str, maximum: int) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{label} must be text")
    value = value.strip()
    if not value or len(value) > maximum:
        raise ValueError(f"{label} must be 1 to {maximum} characters")
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise ValueError(f"{label} contains unsupported characters")
    return value


def _timestamp(value: object, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a positive timestamp")
    value = float(value)
    if not isfinite(value) or value <= 0:
        raise ValueError(f"{label} must be a finite positive timestamp")
    return value


def _duration(value: object) -> float:
    value = _timestamp(value, "lease_seconds")
    if value > 86_400:
        raise ValueError("lease_seconds must not exceed 86400")
    return value


def _expiry(now: float, duration: float) -> float:
    expires_at = now + duration
    if not isfinite(expires_at) or expires_at >= 1.0e308:
        raise ValueError("calculated lease expiry must be finite")
    return expires_at


def _max_id(db: Session, statement) -> int:
    value = db.scalar(statement)
    return int(value or 0)


def _scan_maxima(db: Session, company_id: int) -> tuple[int, int, int]:
    slot_max = _max_id(
        db,
        select(func.max(BatchManifestSlot.id))
        .join(BatchManifest, BatchManifest.batch_id == BatchManifestSlot.batch_id)
        .where(BatchManifest.company_id == company_id),
    )
    run_max = _max_id(
        db,
        select(func.max(AnalysisRun.id)).where(AnalysisRun.company_id == company_id),
    )
    legacy_max = _max_id(
        db,
        select(func.max(BatchItem.id))
        .join(Batch, Batch.id == BatchItem.batch_id)
        .where(Batch.company_id == company_id),
    )
    return slot_max, run_max, legacy_max


def _new_rollout(
    db: Session,
    *,
    company_id: int,
    target_basis_id: int,
    previous_basis_id: int,
    kind: str,
    actor: str,
) -> BasisRollout:
    active = db.scalar(
        select(BasisRollout.target_basis_id).where(
            BasisRollout.company_id == company_id,
            BasisRollout.status != "cutover",
        )
    )
    if active is not None:
        raise BasisRolloutConflict("company already has a rollout in progress")
    slot_max, run_max, legacy_max = _scan_maxima(db, company_id)
    rollout = BasisRollout(
        target_basis_id=target_basis_id,
        company_id=company_id,
        previous_basis_id=previous_basis_id,
        kind=kind,
        status="enumerating",
        actor=actor,
        slot_scan_max=slot_max,
        run_scan_max=run_max,
        legacy_scan_max=legacy_max,
        slot_cursor=0,
        run_cursor=0,
        legacy_cursor=0,
    )
    db.add(rollout)
    db.flush()
    return rollout


def seed_initial_rollout(db: Session, *, company_id: int) -> BasisRollout:
    """Create the one initial-backfill job for a migrated, unready company."""
    company_id = _positive_id(company_id, "company_id")
    state = db.get(CompanyBasisState, company_id)
    if state is None or db.get(Company, company_id) is None:
        raise BasisRolloutConflict("company basis state is missing")
    existing = db.get(BasisRollout, state.confirmed_basis_id)
    if existing is not None:
        if existing.kind != "initial" or existing.company_id != company_id:
            raise BasisRolloutConflict("initial rollout identity conflicts")
        return existing
    if state.comparison_ready != 0 or state.candidate_basis_id is not None:
        raise BasisRolloutConflict("company does not require initial backfill")
    return _new_rollout(
        db,
        company_id=company_id,
        target_basis_id=state.confirmed_basis_id,
        previous_basis_id=state.confirmed_basis_id,
        kind="initial",
        actor="schema-migration",
    )


def begin_candidate_rollout(
    db: Session,
    *,
    company_id: int,
    actor: str,
    gamma: float | None = None,
    soft_lambda: float | None = None,
    method_version: str = METHOD_VERSION,
) -> BasisRollout:
    """Approve one immutable candidate and its whole-history job atomically.

    A calibration approval must insert its CalibrationRevision before calling this
    function in the same write transaction. The current effective calibration set
    is captured here; no existing AnalysisRun or legacy recalculation job is changed.
    """
    company_id = _positive_id(company_id, "company_id")
    actor = _bounded_text(actor, "actor", 120)
    state = db.get(CompanyBasisState, company_id)
    if state is None or db.get(Company, company_id) is None:
        raise BasisRolloutConflict("company basis state is missing")
    if state.comparison_ready != 1:
        raise BasisRolloutConflict("initial comparison backfill is still in progress")
    if state.candidate_basis_id is not None:
        raise BasisRolloutConflict("company already has a candidate basis")
    confirmed = get_basis_revision(
        db,
        company_id=company_id,
        basis_id=state.confirmed_basis_id,
        comparison_ready=True,
    )
    resolved_gamma = confirmed.gamma if gamma is None else gamma
    resolved_lambda = confirmed.soft_lambda if soft_lambda is None else soft_lambda
    calibrations = current_calibration_snapshot(db, company_id)
    validate_basis_parameters(
        calibrations=calibrations,
        gamma=resolved_gamma,
        soft_lambda=resolved_lambda,
        method_version=method_version,
    )
    revision = _max_id(
        db,
        select(func.max(BasisRevision.revision)).where(
            BasisRevision.company_id == company_id
        ),
    ) + 1
    candidate = BasisRevision(
        company_id=company_id,
        revision=revision,
        calibrations=calibrations,
        gamma=float(resolved_gamma),
        soft_lambda=float(resolved_lambda),
        method_version=method_version,
    )
    db.add(candidate)
    db.flush()
    state.candidate_basis_id = candidate.id
    rollout = _new_rollout(
        db,
        company_id=company_id,
        target_basis_id=candidate.id,
        previous_basis_id=confirmed.basis_id,
        kind="candidate",
        actor=actor,
    )
    return rollout


def _target_basis_ids(db: Session, company_id: int) -> tuple[int, ...]:
    state = db.get(CompanyBasisState, company_id)
    if state is None:
        raise BasisRolloutConflict("company basis state is missing")
    basis_ids = [state.confirmed_basis_id]
    if state.candidate_basis_id is not None:
        basis_ids.append(state.candidate_basis_id)
    return tuple(basis_ids)


def _slot_context(
    db: Session, slot_id: int
) -> tuple[BatchManifestSlot, BatchManifest, BatchSlotAttempt, BatchItem]:
    slot = db.get(BatchManifestSlot, slot_id)
    if slot is None or slot.current_attempt_id is None:
        raise BasisRolloutConflict("slot has no current attempt")
    manifest = db.get(BatchManifest, slot.batch_id)
    attempt = db.get(BatchSlotAttempt, slot.current_attempt_id)
    item = db.get(BatchItem, slot.batch_item_id)
    if (
        manifest is None
        or attempt is None
        or attempt.slot_id != slot.id
        or item is None
        or item.batch_id != slot.batch_id
    ):
        raise BasisRolloutConflict("slot projection is inconsistent")
    _validate_attempt_deadlines(attempt)
    return slot, manifest, attempt, item


def _validate_attempt_deadlines(attempt: BatchSlotAttempt) -> None:
    for label, value in (
        ("grant_expires_at", attempt.grant_expires_at),
        ("receive_expires_at", attempt.receive_expires_at),
    ):
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not isfinite(value)
            or value <= 0
            or value >= 1.0e308
        ):
            raise BasisRolloutConflict(f"slot attempt has invalid {label}")
    if attempt.lease_expires_at is not None and (
        isinstance(attempt.lease_expires_at, bool)
        or not isinstance(attempt.lease_expires_at, (int, float))
        or not isfinite(attempt.lease_expires_at)
        or attempt.lease_expires_at <= 0
        or attempt.lease_expires_at >= 1.0e308
    ):
        raise BasisRolloutConflict("slot attempt has invalid lease_expires_at")


def _source_run_input(
    db: Session,
    *,
    company_id: int,
    source_id: int | None,
    run_id: int | None,
    batch_id: int | None = None,
) -> _RunInput | None:
    """Read only relationship columns; never load raw bytes or stored results."""
    if source_id is None or run_id is None:
        return None
    row = db.execute(
        select(
            AnalysisRun.id,
            AnalysisRun.company_id,
            AnalysisRun.source_id,
            SourceLog.batch_id,
            AnalysisRun.status,
        )
        .join(SourceLog, SourceLog.id == AnalysisRun.source_id)
        .where(
            AnalysisRun.id == run_id,
            AnalysisRun.source_id == source_id,
            AnalysisRun.company_id == company_id,
            SourceLog.id == source_id,
            SourceLog.company_id == company_id,
        )
    ).one_or_none()
    if row is None or (batch_id is not None and row.batch_id != batch_id):
        return None
    return _RunInput(
        id=row.id,
        company_id=row.company_id,
        source_id=row.source_id,
        source_batch_id=row.batch_id,
        status=row.status,
    )


def _validate_attempt_input_owner(
    db: Session, attempt: BatchSlotAttempt
) -> None:
    owner_filters = []
    if attempt.source_id is not None:
        owner_filters.append(BatchSlotAttempt.source_id == attempt.source_id)
    if attempt.run_id is not None:
        owner_filters.append(BatchSlotAttempt.run_id == attempt.run_id)
    if not owner_filters:
        return
    other_attempt_id = db.scalar(
        select(BatchSlotAttempt.id)
        .where(
            BatchSlotAttempt.id != attempt.id,
            or_(*owner_filters),
        )
        .limit(1)
    )
    if other_attempt_id is not None:
        raise BasisRolloutConflict(
            "slot source or run is already owned by another attempt"
        )


def _supersede_slot_generations(
    db: Session,
    *,
    basis_id: int,
    slot_id: int,
    generation: int,
) -> None:
    rows = db.scalars(
        select(BasisWorkItem).where(
            BasisWorkItem.basis_id == basis_id,
            BasisWorkItem.evidence_kind == "slot",
            BasisWorkItem.evidence_id == slot_id,
            BasisWorkItem.representative_generation != generation,
            BasisWorkItem.status != "superseded",
        )
    ).all()
    for row in rows:
        row.status = "superseded"
        row.failure_category = "superseded"
        row.failure_detail = None
        row.lease_owner = None
        row.lease_token = None
        row.lease_expires_at = None
        row.updated_at = utc_now()


def _slot_desired_state(attempt: BatchSlotAttempt) -> tuple[str, str | None]:
    if attempt.status == "succeeded":
        if attempt.source_id is None or attempt.run_id is None:
            return "terminal", "source_missing"
        return "pending", None
    if attempt.status == "failed":
        if attempt.source_id is not None and attempt.run_id is not None:
            return "terminal", "analysis_failed"
        return "terminal", "upload_failed"
    if attempt.status == "interrupted":
        if attempt.error == _UPLOAD_EXPIRED_ERROR:
            return "terminal", "upload_expired"
        return "terminal", "upload_interrupted"
    return "waiting", None


def _sync_slot_for_basis(
    db: Session,
    *,
    basis_id: int,
    slot: BatchManifestSlot,
    manifest: BatchManifest,
    attempt: BatchSlotAttempt,
    item: BatchItem,
) -> BasisWorkItem:
    _supersede_slot_generations(
        db,
        basis_id=basis_id,
        slot_id=slot.id,
        generation=attempt.generation,
    )
    work = db.scalar(
        select(BasisWorkItem).where(
            BasisWorkItem.basis_id == basis_id,
            BasisWorkItem.evidence_kind == "slot",
            BasisWorkItem.evidence_id == slot.id,
            BasisWorkItem.representative_generation == attempt.generation,
        )
    )
    if item.source_id != attempt.source_id or item.run_id != attempt.run_id:
        raise BasisRolloutConflict("slot item and attempt input differ")
    _validate_attempt_input_owner(db, attempt)
    exact_input = _source_run_input(
        db,
        company_id=manifest.company_id,
        source_id=attempt.source_id,
        run_id=attempt.run_id,
        batch_id=slot.batch_id,
    )
    if attempt.source_id is not None or attempt.run_id is not None:
        if exact_input is None:
            raise BasisRolloutConflict(
                "slot source and run do not belong to its company and batch"
            )
        if exact_input.status != attempt.status:
            raise BasisRolloutConflict("slot attempt and analysis run status differ")
    desired_status, failure_category = _slot_desired_state(attempt)
    if desired_status == "pending" and exact_input is None:
        desired_status, failure_category = "terminal", "source_missing"
    if work is None:
        work = BasisWorkItem(
            company_id=manifest.company_id,
            basis_id=basis_id,
            evidence_kind="slot",
            evidence_id=slot.id,
            representative_generation=attempt.generation,
            batch_id=slot.batch_id,
            slot_id=slot.id,
            attempt_id=attempt.id,
            batch_item_id=item.id,
            source_id=attempt.source_id,
            run_id=attempt.run_id,
            analyte=manifest.analyte,
            status=desired_status,
            failure_category=failure_category,
            failure_detail=None,
            failure_count=0,
            lease_generation=0,
            next_eligible_at=0.0,
        )
        db.add(work)
        db.flush()
        return work
    if (
        work.company_id != manifest.company_id
        or work.batch_id != slot.batch_id
        or work.attempt_id != attempt.id
        or work.batch_item_id != item.id
        or work.analyte != manifest.analyte
    ):
        raise BasisRolloutConflict("slot work identity changed")
    refs_changed = work.source_id != attempt.source_id or work.run_id != attempt.run_id
    if refs_changed and work.status != "waiting":
        raise BasisRolloutConflict("non-waiting slot input changed")
    work.source_id = attempt.source_id
    work.run_id = attempt.run_id
    preserve_calculation_state = (
        desired_status == "pending"
        and (
            (
                work.status == "terminal"
                and work.failure_category in _PERMANENT_CALC_FAILURES
            )
            or (
                work.status == "pending"
                and work.failure_category == "infrastructure"
            )
        )
    )
    if work.status not in {"succeeded", "leased"} and not preserve_calculation_state:
        work.status = desired_status
        work.failure_category = failure_category
        work.failure_detail = None
        if desired_status == "pending":
            work.next_eligible_at = 0.0
    work.updated_at = utc_now()
    return work


def sync_slot_work(
    db: Session, *, slot_id: int
) -> tuple[BasisWorkItem, ...]:
    """Register reservation, fill, replacement, or termination in its write."""
    slot_id = _positive_id(slot_id, "slot_id")
    slot, manifest, attempt, item = _slot_context(db, slot_id)
    return tuple(
        _sync_slot_for_basis(
            db,
            basis_id=basis_id,
            slot=slot,
            manifest=manifest,
            attempt=attempt,
            item=item,
        )
        for basis_id in _target_basis_ids(db, manifest.company_id)
    )


def expire_reserved_slot(
    db: Session, *, slot_id: int, attempt_id: int, now: float
) -> tuple[BasisWorkItem, ...]:
    """Conditionally interrupt one actually expired current upload reservation."""
    slot_id = _positive_id(slot_id, "slot_id")
    attempt_id = _positive_id(attempt_id, "attempt_id")
    now = _timestamp(now, "now")
    slot, _manifest, attempt, item = _slot_context(db, slot_id)
    if slot.current_attempt_id != attempt_id or attempt.id != attempt_id:
        raise BasisRolloutConflict("slot attempt is no longer current")
    if attempt.status != "reserved":
        raise BasisRolloutConflict("slot attempt is not awaiting upload")
    if attempt.receive_expires_at > now:
        raise BasisRolloutConflict("slot receive deadline has not expired")
    attempt.status = "interrupted"
    attempt.error = _UPLOAD_EXPIRED_ERROR
    attempt.lease_owner = None
    attempt.lease_token = None
    attempt.lease_expires_at = None
    item.status = "interrupted"
    item.error = attempt.error
    return sync_slot_work(db, slot_id=slot.id)


def _batch_analyte(db: Session, batch_id: int | None) -> str | None:
    if batch_id is None:
        return None
    values = db.scalars(
        select(BatchSettingPin.analyte).where(
            BatchSettingPin.batch_id == batch_id
        )
    ).all()
    if len(values) > 1:
        raise BasisRolloutConflict("source batch has conflicting targets")
    return values[0] if values else None


def _matches_frozen_batch_analyte(
    db: Session, work: BasisWorkItem
) -> bool:
    """Keep pre-pin migrated evidence on its original target."""
    if work.batch_id is None:
        return work.analyte is None
    pin = db.get(BatchSettingPin, work.batch_id)
    if pin is None:
        return work.analyte is None
    if work.analyte == pin.analyte:
        return True
    return bool(
        work.analyte is None
        and pin.analyte is not None
        and isinstance(work.created_at, str)
        and isinstance(pin.created_at, str)
        and work.created_at < pin.created_at
    )


def _run_desired_state(
    run: _RunInput, analyte: str | None
) -> tuple[str, str | None]:
    if run.status == "succeeded":
        return "pending", None
    if run.status == "failed":
        return "terminal", "analysis_failed"
    if run.status == "interrupted":
        return "terminal", "upload_interrupted"
    return "waiting", None


def _sync_run_for_basis(
    db: Session,
    *,
    basis_id: int,
    run: _RunInput,
    analyte: str | None,
) -> BasisWorkItem:
    work = db.scalar(
        select(BasisWorkItem).where(
            BasisWorkItem.basis_id == basis_id,
            BasisWorkItem.evidence_kind == "run",
            BasisWorkItem.evidence_id == run.id,
            BasisWorkItem.representative_generation == 0,
        )
    )
    desired_status, failure_category = _run_desired_state(run, analyte)
    if work is None:
        work = BasisWorkItem(
            company_id=run.company_id,
            basis_id=basis_id,
            evidence_kind="run",
            evidence_id=run.id,
            representative_generation=0,
            batch_id=run.source_batch_id,
            slot_id=None,
            attempt_id=None,
            batch_item_id=None,
            source_id=run.source_id,
            run_id=run.id,
            analyte=analyte,
            status=desired_status,
            failure_category=failure_category,
            failure_detail=None,
            failure_count=0,
            lease_generation=0,
            next_eligible_at=0.0,
        )
        db.add(work)
        db.flush()
        return work
    if (
        work.company_id != run.company_id
        or work.batch_id != run.source_batch_id
        or work.source_id != run.source_id
        or not _matches_frozen_batch_analyte(db, work)
    ):
        raise BasisRolloutConflict("run work identity changed")
    preserve_calculation_state = (
        desired_status == "pending"
        and (
            (
                work.status == "terminal"
                and work.failure_category in _PERMANENT_CALC_FAILURES
            )
            or (
                work.status == "pending"
                and work.failure_category == "infrastructure"
            )
        )
    )
    if work.status not in {"succeeded", "leased"} and not preserve_calculation_state:
        work.status = desired_status
        work.failure_category = failure_category
        work.failure_detail = None
        if desired_status == "pending":
            work.next_eligible_at = 0.0
    work.updated_at = utc_now()
    return work


def sync_run_work(
    db: Session, *, run_id: int, analyte: str | None = None
) -> tuple[BasisWorkItem, ...]:
    """Register a slotless run state in the producer's current write."""
    run_id = _positive_id(run_id, "run_id")
    row = db.execute(
        select(
            AnalysisRun.id,
            AnalysisRun.company_id,
            AnalysisRun.source_id,
            SourceLog.batch_id,
            AnalysisRun.status,
        )
        .join(SourceLog, SourceLog.id == AnalysisRun.source_id)
        .where(
            AnalysisRun.id == run_id,
            AnalysisRun.company_id == SourceLog.company_id,
        )
    ).one_or_none()
    if row is None:
        raise BasisRolloutConflict("analysis run was not found")
    run = _RunInput(
        id=row.id,
        company_id=row.company_id,
        source_id=row.source_id,
        source_batch_id=row.batch_id,
        status=row.status,
    )
    linked_slot = db.scalar(
        select(BatchSlotAttempt.id).where(BatchSlotAttempt.run_id == run.id).limit(1)
    )
    if linked_slot is not None:
        raise BasisRolloutConflict("analysis run belongs to a manifest slot")
    invalid_item = db.scalar(
        select(BatchItem.id)
        .where(
            BatchItem.run_id == run.id,
            or_(
                BatchItem.source_id.is_distinct_from(run.source_id),
                BatchItem.batch_id.is_distinct_from(run.source_batch_id),
            ),
        )
        .limit(1)
    )
    if invalid_item is not None:
        raise BasisRolloutConflict("analysis run and batch item inputs differ")
    authoritative_analyte = _batch_analyte(db, run.source_batch_id)
    if analyte is not None:
        analyte = _bounded_text(analyte, "analyte", 120)
        if analyte != authoritative_analyte:
            raise BasisRolloutConflict("analysis target differs from stored batch target")
    else:
        analyte = authoritative_analyte
    return tuple(
        _sync_run_for_basis(db, basis_id=basis_id, run=run, analyte=analyte)
        for basis_id in _target_basis_ids(db, run.company_id)
    )


def _sync_legacy_for_basis(
    db: Session,
    *,
    basis_id: int,
    company_id: int,
    item: BatchItem,
    analyte: str | None,
) -> BasisWorkItem:
    if item.run_id is not None or item.status not in _TERMINAL_UPLOAD_STATUSES:
        raise BasisRolloutConflict("legacy item is not terminal without a run")
    failure_category = (
        "source_only_failure" if item.source_id is not None else "legacy_failure"
    )
    if item.source_id is not None:
        source_owner = db.execute(
            select(SourceLog.company_id, SourceLog.batch_id).where(
                SourceLog.id == item.source_id
            )
        ).one_or_none()
        if (
            source_owner is None
            or source_owner.company_id != company_id
            or source_owner.batch_id != item.batch_id
        ):
            raise BasisRolloutConflict(
                "legacy source does not belong to its company and batch"
            )
    work = db.scalar(
        select(BasisWorkItem).where(
            BasisWorkItem.basis_id == basis_id,
            BasisWorkItem.evidence_kind == "legacy_failure",
            BasisWorkItem.evidence_id == item.id,
            BasisWorkItem.representative_generation == 0,
        )
    )
    if work is None:
        work = BasisWorkItem(
            company_id=company_id,
            basis_id=basis_id,
            evidence_kind="legacy_failure",
            evidence_id=item.id,
            representative_generation=0,
            batch_id=item.batch_id,
            slot_id=None,
            attempt_id=None,
            batch_item_id=item.id,
            source_id=item.source_id,
            run_id=None,
            analyte=analyte,
            status="terminal",
            failure_category=failure_category,
            failure_detail=None,
            failure_count=0,
            lease_generation=0,
            next_eligible_at=0.0,
        )
        db.add(work)
        db.flush()
        return work
    if (
        work.company_id != company_id
        or work.batch_id != item.batch_id
        or work.batch_item_id != item.id
        or work.source_id != item.source_id
        or work.analyte != analyte
    ):
        raise BasisRolloutConflict("legacy failure identity changed")
    work.status = "terminal"
    work.failure_category = failure_category
    work.failure_detail = None
    work.lease_owner = None
    work.lease_token = None
    work.lease_expires_at = None
    work.updated_at = utc_now()
    return work


def sync_legacy_failure(
    db: Session, *, batch_item_id: int
) -> tuple[BasisWorkItem, ...]:
    """Register a terminal historical item with no analysis run."""
    batch_item_id = _positive_id(batch_item_id, "batch_item_id")
    item = db.get(BatchItem, batch_item_id)
    batch = db.get(Batch, item.batch_id) if item is not None else None
    if item is None or batch is None:
        raise BasisRolloutConflict("legacy batch item was not found")
    if item.run_id is not None:
        raise BasisRolloutConflict("legacy failure has an analysis run")
    if item.status not in _TERMINAL_UPLOAD_STATUSES:
        raise BasisRolloutConflict("legacy failure is not terminal")
    linked_slot = db.scalar(
        select(BatchManifestSlot.id)
        .where(BatchManifestSlot.batch_item_id == item.id)
        .limit(1)
    )
    if linked_slot is not None:
        raise BasisRolloutConflict("batch item belongs to a manifest slot")
    pin = db.get(BatchSettingPin, item.batch_id)
    analyte = pin.analyte if pin is not None else None
    return tuple(
        _sync_legacy_for_basis(
            db,
            basis_id=basis_id,
            company_id=batch.company_id,
            item=item,
            analyte=analyte,
        )
        for basis_id in _target_basis_ids(db, batch.company_id)
    )


def replace_legacy_failure(
    db: Session,
    *,
    batch_item_id: int,
    previous_source_id: int | None,
    previous_run_id: int | None,
) -> tuple[BasisWorkItem, ...]:
    """Replace or retire legacy evidence after an authorized item retry."""
    batch_item_id = _positive_id(batch_item_id, "batch_item_id")
    if previous_source_id is not None:
        previous_source_id = _positive_id(previous_source_id, "previous_source_id")
    if previous_run_id is not None:
        previous_run_id = _positive_id(previous_run_id, "previous_run_id")
        if previous_source_id is None:
            raise BasisRolloutConflict("previous run has no source")

    item = db.get(BatchItem, batch_item_id)
    batch = db.get(Batch, item.batch_id) if item is not None else None
    if item is None or batch is None:
        raise BasisRolloutConflict("legacy batch item was not found")
    linked_slot = db.scalar(
        select(BatchManifestSlot.id)
        .where(BatchManifestSlot.batch_item_id == item.id)
        .limit(1)
    )
    if linked_slot is not None:
        raise BasisRolloutConflict("batch item belongs to a manifest slot")

    if previous_source_id is not None:
        previous_source = db.execute(
            select(SourceLog.company_id, SourceLog.batch_id).where(
                SourceLog.id == previous_source_id
            )
        ).one_or_none()
        if (
            previous_source is None
            or previous_source.company_id != batch.company_id
            or previous_source.batch_id != item.batch_id
        ):
            raise BasisRolloutConflict(
                "previous source does not belong to its company and batch"
            )
    if previous_run_id is not None and _source_run_input(
        db,
        company_id=batch.company_id,
        source_id=previous_source_id,
        run_id=previous_run_id,
        batch_id=item.batch_id,
    ) is None:
        raise BasisRolloutConflict("previous run input changed")

    if item.run_id is None:
        if item.status not in _TERMINAL_UPLOAD_STATUSES:
            raise BasisRolloutConflict("replacement legacy failure is not terminal")
        if item.source_id is not None:
            source = db.execute(
                select(SourceLog.company_id, SourceLog.batch_id).where(
                    SourceLog.id == item.source_id
                )
            ).one_or_none()
            if (
                source is None
                or source.company_id != batch.company_id
                or source.batch_id != item.batch_id
            ):
                raise BasisRolloutConflict(
                    "legacy source does not belong to its company and batch"
                )
    else:
        current_run = _source_run_input(
            db,
            company_id=batch.company_id,
            source_id=item.source_id,
            run_id=item.run_id,
            batch_id=item.batch_id,
        )
        if current_run is None or current_run.status != item.status:
            raise BasisRolloutConflict("replacement run input changed")

    pin = db.get(BatchSettingPin, item.batch_id)
    analyte = pin.analyte if pin is not None else None
    replaced: list[BasisWorkItem] = []
    for basis_id in _target_basis_ids(db, batch.company_id):
        work = db.scalar(
            select(BasisWorkItem).where(
                BasisWorkItem.basis_id == basis_id,
                BasisWorkItem.evidence_kind == "legacy_failure",
                BasisWorkItem.evidence_id == item.id,
                BasisWorkItem.representative_generation == 0,
            )
        )
        if work is None:
            if item.run_id is None:
                work = _sync_legacy_for_basis(
                    db,
                    basis_id=basis_id,
                    company_id=batch.company_id,
                    item=item,
                    analyte=analyte,
                )
                replaced.append(work)
            continue
        if (
            work.company_id != batch.company_id
            or work.batch_id != item.batch_id
            or work.batch_item_id != item.id
            or work.slot_id is not None
            or work.attempt_id is not None
            or work.run_id is not None
            or not _matches_frozen_batch_analyte(db, work)
        ):
            raise BasisRolloutConflict("legacy failure identity changed")
        if db.get(BasisWorkResult, work.id) is not None:
            raise BasisRolloutConflict("legacy failure has an immutable result")

        if previous_run_id is None:
            previous_category = (
                "source_only_failure"
                if previous_source_id is not None
                else "legacy_failure"
            )
            if (
                work.status != "terminal"
                or work.failure_category != previous_category
                or work.source_id != previous_source_id
            ):
                raise BasisRolloutConflict("replaced legacy failure is not current")
        elif (
            work.status != "superseded"
            or work.failure_category != "superseded"
        ):
            raise BasisRolloutConflict("retired legacy failure became current")

        if item.run_id is not None:
            if previous_run_id is None:
                _supersede(work)
            replaced.append(work)
            continue

        work.source_id = item.source_id
        work.status = "terminal"
        work.failure_category = (
            "source_only_failure"
            if item.source_id is not None
            else "legacy_failure"
        )
        work.failure_detail = None
        work.lease_owner = None
        work.lease_token = None
        work.lease_expires_at = None
        work.updated_at = utc_now()
        replaced.append(work)
    return tuple(replaced)


def _enumerate_slots(db: Session, rollout: BasisRollout, limit: int) -> int:
    rows = db.scalars(
        select(BatchManifestSlot)
        .join(BatchManifest, BatchManifest.batch_id == BatchManifestSlot.batch_id)
        .where(
            BatchManifest.company_id == rollout.company_id,
            BatchManifestSlot.id > rollout.slot_cursor,
            BatchManifestSlot.id <= rollout.slot_scan_max,
        )
        .order_by(BatchManifestSlot.id)
        .limit(limit)
    ).all()
    for slot in rows:
        slot, manifest, attempt, item = _slot_context(db, slot.id)
        _sync_slot_for_basis(
            db,
            basis_id=rollout.target_basis_id,
            slot=slot,
            manifest=manifest,
            attempt=attempt,
            item=item,
        )
        rollout.slot_cursor = slot.id
    if len(rows) < limit:
        rollout.slot_cursor = rollout.slot_scan_max
    return len(rows)


def _enumerate_runs(db: Session, rollout: BasisRollout, limit: int) -> int:
    slot_run = exists(
        select(BatchSlotAttempt.id).where(BatchSlotAttempt.run_id == AnalysisRun.id)
    )
    rows = db.execute(
        select(
            AnalysisRun.id,
            AnalysisRun.company_id,
            AnalysisRun.source_id,
            SourceLog.company_id.label("source_company_id"),
            SourceLog.batch_id,
            AnalysisRun.status,
        )
        .outerjoin(SourceLog, SourceLog.id == AnalysisRun.source_id)
        .where(
            AnalysisRun.company_id == rollout.company_id,
            AnalysisRun.id > rollout.run_cursor,
            AnalysisRun.id <= rollout.run_scan_max,
            ~slot_run,
        )
        .order_by(AnalysisRun.id)
        .limit(limit)
    ).all()
    for row in rows:
        if row.source_company_id != rollout.company_id:
            raise BasisRolloutConflict("analysis run source belongs to another company")
        run = _RunInput(
            id=row.id,
            company_id=row.company_id,
            source_id=row.source_id,
            source_batch_id=row.batch_id,
            status=row.status,
        )
        _sync_run_for_basis(
            db,
            basis_id=rollout.target_basis_id,
            run=run,
            analyte=_batch_analyte(db, run.source_batch_id),
        )
        rollout.run_cursor = run.id
    if len(rows) < limit:
        rollout.run_cursor = rollout.run_scan_max
    return len(rows)


def _enumerate_legacy(db: Session, rollout: BasisRollout, limit: int) -> int:
    slotted = exists(
        select(BatchManifestSlot.id).where(
            BatchManifestSlot.batch_item_id == BatchItem.id
        )
    )
    rows = db.scalars(
        select(BatchItem)
        .join(Batch, Batch.id == BatchItem.batch_id)
        .where(
            Batch.company_id == rollout.company_id,
            BatchItem.id > rollout.legacy_cursor,
            BatchItem.id <= rollout.legacy_scan_max,
            BatchItem.run_id.is_(None),
            BatchItem.status.in_(_TERMINAL_UPLOAD_STATUSES),
            ~slotted,
        )
        .order_by(BatchItem.id)
        .limit(limit)
    ).all()
    for item in rows:
        pin = db.get(BatchSettingPin, item.batch_id)
        _sync_legacy_for_basis(
            db,
            basis_id=rollout.target_basis_id,
            company_id=rollout.company_id,
            item=item,
            analyte=pin.analyte if pin is not None else None,
        )
        rollout.legacy_cursor = item.id
    if len(rows) < limit:
        rollout.legacy_cursor = rollout.legacy_scan_max
    return len(rows)


def enumerate_rollout_page(
    db: Session,
    *,
    company_id: int,
    target_basis_id: int,
    limit: int = MAX_ENUMERATION_PAGE,
) -> RolloutEnumeration:
    """Keyset-enumerate at most 100 stable historical evidence keys."""
    company_id = _positive_id(company_id, "company_id")
    target_basis_id = _positive_id(target_basis_id, "target_basis_id")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
        raise ValueError("limit must be an integer from 1 to 100")
    rollout = db.get(BasisRollout, target_basis_id)
    if rollout is None or rollout.company_id != company_id:
        raise BasisRolloutConflict("basis rollout was not found")
    if rollout.status == "cutover":
        return RolloutEnumeration(
            company_id=company_id,
            target_basis_id=target_basis_id,
            status=rollout.status,
            enumeration_complete=True,
            processed=0,
            cursors=(
                rollout.slot_cursor,
                rollout.run_cursor,
                rollout.legacy_cursor,
            ),
            scan_maxima=(
                rollout.slot_scan_max,
                rollout.run_scan_max,
                rollout.legacy_scan_max,
            ),
        )
    remaining = limit
    if rollout.slot_cursor < rollout.slot_scan_max:
        remaining -= _enumerate_slots(db, rollout, remaining)
    if remaining and rollout.slot_cursor == rollout.slot_scan_max:
        if rollout.run_cursor < rollout.run_scan_max:
            remaining -= _enumerate_runs(db, rollout, remaining)
    if (
        remaining
        and rollout.slot_cursor == rollout.slot_scan_max
        and rollout.run_cursor == rollout.run_scan_max
        and rollout.legacy_cursor < rollout.legacy_scan_max
    ):
        remaining -= _enumerate_legacy(db, rollout, remaining)
    if (
        rollout.slot_cursor == rollout.slot_scan_max
        and rollout.run_cursor == rollout.run_scan_max
        and rollout.legacy_cursor == rollout.legacy_scan_max
    ):
        rollout.status = "active"
    db.flush()
    return RolloutEnumeration(
        company_id=company_id,
        target_basis_id=target_basis_id,
        status=rollout.status,
        enumeration_complete=rollout.status != "enumerating",
        processed=limit - remaining,
        cursors=(rollout.slot_cursor, rollout.run_cursor, rollout.legacy_cursor),
        scan_maxima=(
            rollout.slot_scan_max,
            rollout.run_scan_max,
            rollout.legacy_scan_max,
        ),
    )


def get_rollout_progress(
    db: Session, *, company_id: int, target_basis_id: int | None = None
) -> RolloutProgress:
    company_id = _positive_id(company_id, "company_id")
    if target_basis_id is None:
        rollout = db.scalar(
            select(BasisRollout)
            .where(
                BasisRollout.company_id == company_id,
                BasisRollout.status != "cutover",
            )
            .order_by(BasisRollout.target_basis_id.desc())
            .limit(1)
        )
    else:
        target_basis_id = _positive_id(target_basis_id, "target_basis_id")
        rollout = db.get(BasisRollout, target_basis_id)
        if rollout is not None and rollout.company_id != company_id:
            rollout = None
    if rollout is None:
        raise BasisRolloutConflict("basis rollout was not found")
    counts = {
        status: count
        for status, count in db.execute(
            select(BasisWorkItem.status, func.count(BasisWorkItem.id))
            .where(BasisWorkItem.basis_id == rollout.target_basis_id)
            .group_by(BasisWorkItem.status)
        )
    }
    failure_counts = {
        category: count
        for category, count in db.execute(
            select(BasisWorkItem.failure_category, func.count(BasisWorkItem.id))
            .where(
                BasisWorkItem.basis_id == rollout.target_basis_id,
                BasisWorkItem.failure_category.is_not(None),
            )
            .group_by(BasisWorkItem.failure_category)
        )
        if category is not None
    }
    return RolloutProgress(
        company_id=company_id,
        target_basis_id=rollout.target_basis_id,
        kind=rollout.kind,
        status=rollout.status,
        enumeration_complete=rollout.status != "enumerating",
        cursors=(rollout.slot_cursor, rollout.run_cursor, rollout.legacy_cursor),
        scan_maxima=(
            rollout.slot_scan_max,
            rollout.run_scan_max,
            rollout.legacy_scan_max,
        ),
        counts=counts,
        failure_counts=failure_counts,
    )


def _current_visible_work_scope(
    *, company_id: int, basis_id: int, include_hidden: bool
) -> tuple[Any, ...]:
    slot_input_is_owned = exists(
        select(AnalysisRun.id)
        .join(SourceLog, SourceLog.id == AnalysisRun.source_id)
        .where(
            AnalysisRun.id == BatchSlotAttempt.run_id,
            AnalysisRun.source_id == BatchSlotAttempt.source_id,
            AnalysisRun.company_id == company_id,
            AnalysisRun.status == BatchSlotAttempt.status,
            SourceLog.id == BatchSlotAttempt.source_id,
            SourceLog.company_id == company_id,
            SourceLog.batch_id == BatchManifestSlot.batch_id,
        )
        .correlate(BatchManifestSlot, BatchSlotAttempt)
    )
    slot_is_current = exists(
        select(BatchManifestSlot.id)
        .join(
            BatchManifest,
            BatchManifest.batch_id == BatchManifestSlot.batch_id,
        )
        .join(
            BatchSlotAttempt,
            and_(
                BatchSlotAttempt.id == BatchManifestSlot.current_attempt_id,
                BatchSlotAttempt.slot_id == BatchManifestSlot.id,
            ),
        )
        .join(
            BatchItem,
            and_(
                BatchItem.id == BatchManifestSlot.batch_item_id,
                BatchItem.batch_id == BatchManifestSlot.batch_id,
            ),
        )
        .where(
            BatchManifestSlot.id == BasisWorkItem.evidence_id,
            BasisWorkItem.slot_id == BatchManifestSlot.id,
            BasisWorkItem.batch_id == BatchManifestSlot.batch_id,
            BasisWorkItem.batch_item_id == BatchManifestSlot.batch_item_id,
            BasisWorkItem.attempt_id == BatchSlotAttempt.id,
            BasisWorkItem.representative_generation
            == BatchSlotAttempt.generation,
            BasisWorkItem.source_id.is_not_distinct_from(
                BatchSlotAttempt.source_id
            ),
            BasisWorkItem.run_id.is_not_distinct_from(
                BatchSlotAttempt.run_id
            ),
            BatchItem.source_id.is_not_distinct_from(
                BatchSlotAttempt.source_id
            ),
            BatchItem.run_id.is_not_distinct_from(BatchSlotAttempt.run_id),
            BatchItem.status == BatchSlotAttempt.status,
            BatchManifest.company_id == company_id,
            BasisWorkItem.analyte.is_not_distinct_from(
                BatchManifest.analyte
            ),
            or_(
                and_(
                    BatchSlotAttempt.source_id.is_(None),
                    BatchSlotAttempt.run_id.is_(None),
                ),
                slot_input_is_owned,
            ),
        )
    )
    run_belongs_to_slot = exists(
        select(BatchSlotAttempt.id).where(
            BatchSlotAttempt.run_id == AnalysisRun.id
        )
    )
    run_is_current = exists(
        select(AnalysisRun.id)
        .join(SourceLog, SourceLog.id == AnalysisRun.source_id)
        .where(
            AnalysisRun.id == BasisWorkItem.evidence_id,
            BasisWorkItem.run_id == AnalysisRun.id,
            BasisWorkItem.source_id == AnalysisRun.source_id,
            AnalysisRun.company_id == company_id,
            SourceLog.company_id == company_id,
            SourceLog.batch_id == BasisWorkItem.batch_id,
            ~run_belongs_to_slot,
        )
    )
    legacy_belongs_to_slot = exists(
        select(BatchManifestSlot.id).where(
            BatchManifestSlot.batch_item_id == BatchItem.id
        )
    )
    legacy_source_is_current = or_(
        BatchItem.source_id.is_(None),
        exists(
            select(SourceLog.id).where(
                SourceLog.id == BatchItem.source_id,
                SourceLog.company_id == company_id,
                SourceLog.batch_id == BatchItem.batch_id,
            )
            .correlate(BatchItem)
        ),
    )
    legacy_is_current = exists(
        select(BatchItem.id).where(
            BatchItem.id == BasisWorkItem.evidence_id,
            BasisWorkItem.batch_item_id == BatchItem.id,
            BasisWorkItem.batch_id == BatchItem.batch_id,
            BasisWorkItem.source_id.is_not_distinct_from(BatchItem.source_id),
            BatchItem.run_id.is_(None),
            BatchItem.status.in_(_TERMINAL_UPLOAD_STATUSES),
            ~legacy_belongs_to_slot,
            legacy_source_is_current,
        )
    )
    visibility = ("public", "hidden") if include_hidden else ("public",)
    return (
        BasisWorkItem.company_id == company_id,
        BasisWorkItem.basis_id == basis_id,
        BasisWorkItem.status != "superseded",
        BasisWorkItem.failure_category.is_distinct_from("superseded"),
        Batch.company_id == company_id,
        Batch.visibility.in_(visibility),
        or_(
            and_(
                BasisWorkItem.evidence_kind == "slot",
                slot_is_current,
            ),
            and_(
                BasisWorkItem.evidence_kind == "run",
                run_is_current,
            ),
            and_(
                BasisWorkItem.evidence_kind == "legacy_failure",
                legacy_is_current,
            ),
        ),
    )


def _visible_basis_work_breakdown(
    db: Session,
    *,
    company_id: int,
    basis_id: int,
    include_hidden: bool,
) -> tuple[tuple[str, str | None, int], ...]:
    company_id = _positive_id(company_id, "company_id")
    basis_id = _positive_id(basis_id, "basis_id")
    if not isinstance(include_hidden, bool):
        raise ValueError("include_hidden must be boolean")
    statement = (
        select(
            BasisWorkItem.status,
            BasisWorkItem.failure_category,
            func.count(BasisWorkItem.id),
        )
        .select_from(BasisWorkItem)
        .join(
            Batch,
            and_(
                Batch.id == BasisWorkItem.batch_id,
                Batch.company_id == BasisWorkItem.company_id,
            ),
        )
        .where(
            *_current_visible_work_scope(
                company_id=company_id,
                basis_id=basis_id,
                include_hidden=include_hidden,
            )
        )
        .group_by(BasisWorkItem.status, BasisWorkItem.failure_category)
    )
    return tuple(
        (status, category, count)
        for status, category, count in db.execute(statement)
    )


def get_basis_progress_snapshot(
    db: Session, *, company_id: int, include_hidden: bool
) -> BasisProgressSnapshot:
    """Read one company's authorized progress without loading source or results."""
    company_id = _positive_id(company_id, "company_id")
    if not isinstance(include_hidden, bool):
        raise ValueError("include_hidden must be boolean")
    state = db.execute(
        select(
            CompanyBasisState.confirmed_basis_id,
            CompanyBasisState.candidate_basis_id,
            CompanyBasisState.comparison_ready,
        ).where(CompanyBasisState.company_id == company_id)
    ).one_or_none()
    if state is None:
        raise RuntimeError("company basis state is missing")
    comparison_ready = state.comparison_ready == 1
    target_basis_id = (
        state.candidate_basis_id
        if state.candidate_basis_id is not None
        else state.confirmed_basis_id if not comparison_ready else None
    )
    if target_basis_id is None:
        cutover_at = db.scalar(
            select(BasisRollout.cutover_at).where(
                BasisRollout.company_id == company_id,
                BasisRollout.target_basis_id == state.confirmed_basis_id,
                BasisRollout.status == "cutover",
            )
        )
        return BasisProgressSnapshot(
            company_id=company_id,
            confirmed_basis_id=state.confirmed_basis_id,
            comparison_ready=comparison_ready,
            kind=None,
            target_basis_id=None,
            phase="idle",
            discovered=None,
            total=None,
            completed=None,
            remaining=None,
            failed=None,
            retrying=None,
            failure_counts={},
            cutover_at=cutover_at,
        )

    rollout = db.execute(
        select(BasisRollout.kind, BasisRollout.status).where(
            BasisRollout.company_id == company_id,
            BasisRollout.target_basis_id == target_basis_id,
            BasisRollout.status != "cutover",
        )
    ).one_or_none()
    expected_kind = (
        "candidate" if state.candidate_basis_id is not None else "initial"
    )
    if rollout is None or rollout.kind != expected_kind:
        raise RuntimeError("active basis rollout does not match pointer state")
    breakdown = _visible_basis_work_breakdown(
        db,
        company_id=company_id,
        basis_id=target_basis_id,
        include_hidden=include_hidden,
    )
    discovered = sum(count for _status, _category, count in breakdown)
    if rollout.status == "enumerating":
        return BasisProgressSnapshot(
            company_id=company_id,
            confirmed_basis_id=state.confirmed_basis_id,
            comparison_ready=comparison_ready,
            kind=rollout.kind,
            target_basis_id=target_basis_id,
            phase="enumerating",
            discovered=discovered,
            total=None,
            completed=None,
            remaining=None,
            failed=None,
            retrying=None,
            failure_counts={},
            cutover_at=None,
        )
    if rollout.status != "active":
        raise RuntimeError("active basis rollout has an unsupported status")

    counts: dict[str, int] = {}
    terminal_failures: dict[str, int] = {}
    retrying = 0
    for status, category, count in breakdown:
        counts[status] = counts.get(status, 0) + count
        if status == "terminal" and category is not None:
            terminal_failures[category] = (
                terminal_failures.get(category, 0) + count
            )
        if (
            status in {"waiting", "pending", "leased"}
            and category == "infrastructure"
        ):
            retrying += count
    completed = counts.get("succeeded", 0) + counts.get("terminal", 0)
    remaining = (
        counts.get("waiting", 0)
        + counts.get("pending", 0)
        + counts.get("leased", 0)
    )
    return BasisProgressSnapshot(
        company_id=company_id,
        confirmed_basis_id=state.confirmed_basis_id,
        comparison_ready=comparison_ready,
        kind=rollout.kind,
        target_basis_id=target_basis_id,
        phase="calculating" if remaining else "finalizing",
        discovered=None,
        total=completed + remaining,
        completed=completed,
        remaining=remaining,
        failed=counts.get("terminal", 0),
        retrying=retrying,
        failure_counts=terminal_failures,
        cutover_at=None,
    )


def _is_active_basis(db: Session, item: BasisWorkItem) -> bool:
    state = db.get(CompanyBasisState, item.company_id)
    return bool(
        state is not None
        and item.basis_id
        in {state.confirmed_basis_id, state.candidate_basis_id}
    )


def _is_exact_current_input(db: Session, item: BasisWorkItem) -> bool:
    if not _is_active_basis(db, item):
        return False
    if item.evidence_kind == "slot":
        slot = db.get(BatchManifestSlot, item.slot_id)
        attempt = db.get(BatchSlotAttempt, item.attempt_id)
        manifest = (
            db.get(BatchManifest, slot.batch_id) if slot is not None else None
        )
        batch_item = (
            db.get(BatchItem, slot.batch_item_id) if slot is not None else None
        )
        if attempt is not None:
            _validate_attempt_deadlines(attempt)
            _validate_attempt_input_owner(db, attempt)
        exact_run = _source_run_input(
            db,
            company_id=item.company_id,
            source_id=item.source_id,
            run_id=item.run_id,
            batch_id=item.batch_id,
        )
        return bool(
            slot is not None
            and attempt is not None
            and manifest is not None
            and batch_item is not None
            and manifest.company_id == item.company_id
            and slot.batch_id == item.batch_id
            and batch_item.batch_id == item.batch_id
            and batch_item.id == item.batch_item_id
            and slot.current_attempt_id == item.attempt_id
            and attempt.slot_id == slot.id
            and attempt.generation == item.representative_generation
            and attempt.status == "succeeded"
            and attempt.source_id == item.source_id
            and attempt.run_id == item.run_id
            and batch_item.source_id == item.source_id
            and batch_item.run_id == item.run_id
            and exact_run is not None
            and exact_run.status == "succeeded"
        )
    if item.evidence_kind == "run":
        run = _source_run_input(
            db,
            company_id=item.company_id,
            source_id=item.source_id,
            run_id=item.run_id,
        )
        return bool(
            run is not None
            and run.status == "succeeded"
            and run.source_batch_id == item.batch_id
            and _matches_frozen_batch_analyte(db, item)
        )
    return False


def _supersede(item: BasisWorkItem) -> None:
    item.status = "superseded"
    item.failure_category = "superseded"
    item.failure_detail = None
    item.lease_owner = None
    item.lease_token = None
    item.lease_expires_at = None
    item.updated_at = utc_now()


def _lease_value(
    item: BasisWorkItem, *, expired_takeover: bool = False
) -> WorkLease:
    if (
        item.lease_owner is None
        or item.lease_token is None
        or item.lease_expires_at is None
    ):
        raise RuntimeError("leased work has incomplete lease state")
    return WorkLease(
        work_item_id=item.id,
        company_id=item.company_id,
        basis_id=item.basis_id,
        evidence_kind=item.evidence_kind,
        evidence_id=item.evidence_id,
        representative_generation=item.representative_generation,
        batch_id=item.batch_id,
        slot_id=item.slot_id,
        attempt_id=item.attempt_id,
        batch_item_id=item.batch_item_id,
        source_id=item.source_id,
        run_id=item.run_id,
        analyte=item.analyte,
        owner=item.lease_owner,
        token=item.lease_token,
        lease_generation=item.lease_generation,
        expires_at=item.lease_expires_at,
        expired_takeover=expired_takeover,
    )


def claim_basis_work(
    db: Session,
    *,
    owner: str,
    now: float,
    lease_seconds: float,
    company_id: int | None = None,
) -> WorkLease | None:
    """Claim one current calculation input; calculation occurs after this write."""
    owner = _bounded_text(owner, "owner", 128)
    now = _timestamp(now, "now")
    lease_seconds = _duration(lease_seconds)
    if company_id is not None:
        company_id = _positive_id(company_id, "company_id")
    filters = [
        or_(
            (
                (BasisWorkItem.status == "pending")
                & (BasisWorkItem.next_eligible_at <= now)
            ),
            (
                (BasisWorkItem.status == "leased")
                & (BasisWorkItem.lease_expires_at <= now)
            ),
        )
    ]
    if company_id is not None:
        filters.append(BasisWorkItem.company_id == company_id)
    candidates = db.scalars(
        select(BasisWorkItem)
        .where(*filters)
        .order_by(BasisWorkItem.next_eligible_at, BasisWorkItem.id)
        .limit(100)
    ).all()
    for item in candidates:
        if not _is_exact_current_input(db, item):
            _supersede(item)
            continue
        expired_takeover = item.status == "leased"
        item.status = "leased"
        item.lease_owner = owner
        item.lease_token = secrets.token_urlsafe(32)
        item.lease_expires_at = _expiry(now, lease_seconds)
        item.lease_generation += 1
        item.updated_at = utc_now()
        db.flush()
        return _lease_value(item, expired_takeover=expired_takeover)
    return None


def _leased_item(
    db: Session,
    *,
    work_item_id: int,
    owner: str,
    token: str,
    lease_generation: int,
    now: float,
) -> BasisWorkItem:
    work_item_id = _positive_id(work_item_id, "work_item_id")
    owner = _bounded_text(owner, "owner", 128)
    token = _bounded_text(token, "token", 128)
    if (
        isinstance(lease_generation, bool)
        or not isinstance(lease_generation, int)
        or lease_generation < 1
    ):
        raise ValueError("lease_generation must be a positive integer")
    now = _timestamp(now, "now")
    item = db.get(BasisWorkItem, work_item_id)
    if (
        item is None
        or item.status != "leased"
        or item.lease_owner != owner
        or not secrets.compare_digest(item.lease_token or "", token)
        or item.lease_generation != lease_generation
        or item.lease_expires_at is None
        or not isfinite(item.lease_expires_at)
        or item.lease_expires_at <= now
    ):
        raise BasisLeaseConflict("basis work lease is stale or expired")
    if not _is_exact_current_input(db, item):
        _supersede(item)
        raise BasisLeaseConflict("basis work input is no longer current")
    return item


def renew_basis_work(
    db: Session,
    *,
    work_item_id: int,
    owner: str,
    token: str,
    lease_generation: int,
    now: float,
    lease_seconds: float,
) -> WorkLease:
    """Renew only the current, unexpired token and generation."""
    lease_seconds = _duration(lease_seconds)
    item = _leased_item(
        db,
        work_item_id=work_item_id,
        owner=owner,
        token=token,
        lease_generation=lease_generation,
        now=now,
    )
    item.lease_expires_at = _expiry(float(now), lease_seconds)
    item.updated_at = utc_now()
    db.flush()
    return _lease_value(item)


def _failure_category(value: object) -> str:
    if not isinstance(value, str) or value not in _FAILURE_CATEGORIES:
        raise ValueError("failure_category is not supported")
    return value


def _failure_detail(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("failure_detail must be text")
    value = value.strip()
    if not value:
        return None
    if len(value) > 240:
        raise ValueError("failure_detail must not exceed 240 characters")
    return value


def _result_key(item: BasisWorkItem, input_version: str, payload: dict[str, Any]) -> str:
    try:
        canonical = json.dumps(
            {
                "basis_id": item.basis_id,
                "evidence_kind": item.evidence_kind,
                "evidence_id": item.evidence_id,
                "representative_generation": item.representative_generation,
                "company_id": item.company_id,
                "batch_id": item.batch_id,
                "attempt_id": item.attempt_id,
                "source_id": item.source_id,
                "run_id": item.run_id,
                "analyte": item.analyte,
                "input_version": input_version,
                "payload": payload,
            },
            allow_nan=False,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ValueError("result payload must be finite JSON data") from exc
    return hashlib.sha256(canonical).hexdigest()


def finalize_basis_work(
    db: Session,
    *,
    work_item_id: int,
    owner: str,
    token: str,
    lease_generation: int,
    now: float,
    payload: dict[str, Any] | None = None,
    input_version: str | None = None,
    failure_category: str | None = None,
    failure_detail: str | None = None,
    retryable: bool = False,
    retry_after_seconds: float = 1.0,
) -> ComparisonOutcome | None:
    """Publish an exact result or categorized failure under lease CAS."""
    item = _leased_item(
        db,
        work_item_id=work_item_id,
        owner=owner,
        token=token,
        lease_generation=lease_generation,
        now=now,
    )
    if payload is not None:
        if failure_category is not None or retryable:
            raise ValueError("successful work cannot include failure state")
        if not isinstance(payload, dict):
            raise ValueError("payload must be an object")
        input_version = _bounded_text(input_version, "input_version", 128)
        result = BasisWorkResult(
            work_item_id=item.id,
            result_key=_result_key(item, input_version, payload),
            input_version=input_version,
            payload=copy.deepcopy(payload),
        )
        db.add(result)
        item.status = "succeeded"
        item.failure_category = None
        item.failure_detail = None
        item.next_eligible_at = 0.0
    else:
        category = _failure_category(failure_category)
        detail = _failure_detail(failure_detail)
        if category not in _PERMANENT_CALC_FAILURES | {"infrastructure"}:
            raise ValueError("failure_category is not a calculation outcome")
        if retryable and category != "infrastructure":
            raise ValueError("permanent calculation failures are not retryable")
        item.failure_count += 1
        item.failure_category = category
        item.failure_detail = detail
        if category == "infrastructure":
            delay = _duration(retry_after_seconds)
            item.status = "pending"
            item.next_eligible_at = _expiry(float(now), delay)
        else:
            item.status = "terminal"
            item.next_eligible_at = 0.0
    item.lease_owner = None
    item.lease_token = None
    item.lease_expires_at = None
    item.updated_at = utc_now()
    db.flush()
    if payload is None:
        return None
    return _outcome(db, item)


def _outcome(db: Session, item: BasisWorkItem) -> ComparisonOutcome:
    result = db.get(BasisWorkResult, item.id)
    if item.status == "succeeded" and result is None:
        raise RuntimeError("successful basis work has no immutable result")
    if item.status != "succeeded" and result is not None:
        raise RuntimeError("non-successful basis work has an immutable result")
    payload: dict[str, Any] | None = None
    if result is not None:
        if not isinstance(result.payload, dict):
            raise RuntimeError("basis result payload is invalid")
        payload = copy.deepcopy(result.payload)
    return ComparisonOutcome(
        work_item_id=item.id,
        company_id=item.company_id,
        basis_id=item.basis_id,
        evidence_kind=item.evidence_kind,
        evidence_id=item.evidence_id,
        representative_generation=item.representative_generation,
        batch_id=item.batch_id,
        slot_id=item.slot_id,
        attempt_id=item.attempt_id,
        batch_item_id=item.batch_item_id,
        source_id=item.source_id,
        run_id=item.run_id,
        analyte=item.analyte,
        status=item.status,
        failure_category=item.failure_category,
        result_key=result.result_key if result is not None else None,
        input_version=result.input_version if result is not None else None,
        payload=payload,
    )


def _current_item(
    db: Session,
    *,
    basis_id: int,
    evidence_kind: str,
    evidence_id: int,
) -> BasisWorkItem | None:
    generation = 0
    if evidence_kind == "slot":
        slot = db.get(BatchManifestSlot, evidence_id)
        if slot is None or slot.current_attempt_id is None:
            return None
        attempt = db.get(BatchSlotAttempt, slot.current_attempt_id)
        if attempt is None:
            return None
        generation = attempt.generation
    return db.scalar(
        select(BasisWorkItem).where(
            BasisWorkItem.basis_id == basis_id,
            BasisWorkItem.evidence_kind == evidence_kind,
            BasisWorkItem.evidence_id == evidence_id,
            BasisWorkItem.representative_generation == generation,
        )
    )


def get_confirmed_outcome(
    db: Session,
    *,
    company_id: int,
    evidence_kind: str,
    evidence_id: int,
) -> ComparisonOutcome | None:
    """Return the exact current representative under the confirmed basis."""
    company_id = _positive_id(company_id, "company_id")
    evidence_id = _positive_id(evidence_id, "evidence_id")
    if evidence_kind not in {"slot", "run", "legacy_failure"}:
        raise ValueError("evidence_kind is not supported")
    state = db.get(CompanyBasisState, company_id)
    if state is None or state.comparison_ready != 1:
        return None
    item = _current_item(
        db,
        basis_id=state.confirmed_basis_id,
        evidence_kind=evidence_kind,
        evidence_id=evidence_id,
    )
    if item is None or item.company_id != company_id or item.status == "superseded":
        return None
    if item.status == "succeeded" and db.get(BasisWorkResult, item.id) is None:
        raise RuntimeError("successful basis work has no immutable result")
    return _outcome(db, item)


def list_confirmed_outcomes(
    db: Session,
    *,
    company_id: int,
    after_work_item_id: int = 0,
    limit: int = 100,
) -> tuple[ComparisonOutcome, ...]:
    """Keyset-page exact confirmed representatives and their readiness."""
    company_id = _positive_id(company_id, "company_id")
    if (
        isinstance(after_work_item_id, bool)
        or not isinstance(after_work_item_id, int)
        or after_work_item_id < 0
    ):
        raise ValueError("after_work_item_id must be a non-negative integer")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
        raise ValueError("limit must be an integer from 1 to 100")
    state = db.get(CompanyBasisState, company_id)
    if state is None or state.comparison_ready != 1:
        return ()
    rows = db.scalars(
        select(BasisWorkItem)
        .where(
            BasisWorkItem.company_id == company_id,
            BasisWorkItem.basis_id == state.confirmed_basis_id,
            BasisWorkItem.id > after_work_item_id,
            BasisWorkItem.status != "superseded",
        )
        .order_by(BasisWorkItem.id)
        .limit(limit)
    ).all()
    outcomes: list[ComparisonOutcome] = []
    for item in rows:
        current = _current_item(
            db,
            basis_id=item.basis_id,
            evidence_kind=item.evidence_kind,
            evidence_id=item.evidence_id,
        )
        if current is not None and current.id == item.id:
            outcomes.append(_outcome(db, item))
    return tuple(outcomes)


_SLOT_CUTOVER_BLOCKER = text(
    """
    SELECT 1
    FROM batch_manifest_slots AS slot
    JOIN batch_manifests AS manifest
      ON manifest.batch_id = slot.batch_id
    JOIN batch_items AS batch_item
      ON batch_item.id = slot.batch_item_id
     AND batch_item.batch_id = slot.batch_id
    LEFT JOIN batch_slot_attempts AS attempt
      ON attempt.id = slot.current_attempt_id
     AND attempt.slot_id = slot.id
    LEFT JOIN basis_work_items AS work
      ON work.basis_id = :basis_id
     AND work.evidence_kind = 'slot'
     AND work.evidence_id = slot.id
     AND work.representative_generation = attempt.generation
    LEFT JOIN basis_work_results AS result
      ON result.work_item_id = work.id
    LEFT JOIN source_logs AS source
      ON source.id = attempt.source_id
    LEFT JOIN analysis_runs AS run
      ON run.id = attempt.run_id
    WHERE manifest.company_id = :company_id
      AND (
        attempt.id IS NULL
        OR attempt.grant_expires_at IS NULL
        OR attempt.grant_expires_at <= 0
        OR attempt.grant_expires_at >= 1.0e308
        OR attempt.receive_expires_at IS NULL
        OR attempt.receive_expires_at <= 0
        OR attempt.receive_expires_at >= 1.0e308
        OR work.id IS NULL
        OR work.company_id != :company_id
        OR work.batch_id != slot.batch_id
        OR work.slot_id != slot.id
        OR work.attempt_id != attempt.id
        OR work.batch_item_id != batch_item.id
        OR NOT (work.analyte IS manifest.analyte)
        OR NOT (work.source_id IS attempt.source_id)
        OR NOT (work.run_id IS attempt.run_id)
        OR batch_item.status != attempt.status
        OR NOT (batch_item.source_id IS attempt.source_id)
        OR NOT (batch_item.run_id IS attempt.run_id)
        OR (
          attempt.source_id IS NOT NULL
          AND EXISTS (
            SELECT 1
            FROM batch_slot_attempts AS other_attempt
            WHERE other_attempt.id != attempt.id
              AND other_attempt.source_id = attempt.source_id
          )
        )
        OR (
          attempt.run_id IS NOT NULL
          AND EXISTS (
            SELECT 1
            FROM batch_slot_attempts AS other_attempt
            WHERE other_attempt.id != attempt.id
              AND other_attempt.run_id = attempt.run_id
          )
        )
        OR (
          (attempt.source_id IS NOT NULL OR attempt.run_id IS NOT NULL)
          AND (
            source.id IS NULL
            OR source.company_id != :company_id
            OR NOT (source.batch_id IS slot.batch_id)
            OR run.id IS NULL
            OR run.company_id != :company_id
            OR run.source_id != source.id
            OR run.status != attempt.status
          )
        )
        OR CASE
          WHEN attempt.status = 'succeeded' THEN NOT (
            source.id IS NOT NULL
            AND run.id IS NOT NULL
            AND (
              (work.status = 'succeeded' AND result.work_item_id IS NOT NULL)
              OR (
                work.status = 'terminal'
                AND work.failure_category IN ('calculation_failed', 'invalid_input')
                AND result.work_item_id IS NULL
              )
            )
          )
          WHEN attempt.status = 'failed' THEN NOT (
            work.status = 'terminal'
            AND result.work_item_id IS NULL
            AND work.failure_category = CASE
              WHEN attempt.source_id IS NOT NULL AND attempt.run_id IS NOT NULL
              THEN 'analysis_failed'
              ELSE 'upload_failed'
            END
          )
          WHEN attempt.status = 'interrupted' THEN NOT (
            work.status = 'terminal'
            AND result.work_item_id IS NULL
            AND work.failure_category = CASE
              WHEN attempt.error =
                   'upload was not received before its deadline'
              THEN 'upload_expired'
              ELSE 'upload_interrupted'
            END
          )
          ELSE 1
        END
      )
    LIMIT 1
    """
)

_RUN_CUTOVER_BLOCKER = text(
    """
    SELECT 1
    FROM analysis_runs AS run
    LEFT JOIN source_logs AS source
      ON source.id = run.source_id
    LEFT JOIN basis_work_items AS work
      ON work.basis_id = :basis_id
     AND work.evidence_kind = 'run'
     AND work.evidence_id = run.id
     AND work.representative_generation = 0
    LEFT JOIN basis_work_results AS result
      ON result.work_item_id = work.id
    LEFT JOIN batch_setting_pins AS pin
      ON pin.batch_id = source.batch_id
    WHERE run.company_id = :company_id
      AND NOT EXISTS (
        SELECT 1
        FROM batch_slot_attempts AS slot_attempt
        WHERE slot_attempt.run_id = run.id
      )
      AND (
        source.id IS NULL
        OR source.company_id != :company_id
        OR work.id IS NULL
        OR work.company_id != :company_id
        OR NOT (work.batch_id IS source.batch_id)
        OR work.source_id != source.id
        OR work.run_id != run.id
        OR EXISTS (
          SELECT 1
          FROM batch_items AS linked_item
          WHERE linked_item.run_id = run.id
            AND (
              NOT (linked_item.source_id IS source.id)
              OR NOT (linked_item.batch_id IS source.batch_id)
            )
        )
        OR NOT (
          work.analyte IS pin.analyte
          OR (
            work.analyte IS NULL
            AND pin.analyte IS NOT NULL
            AND work.created_at < pin.created_at
          )
        )
        OR CASE
          WHEN run.status = 'succeeded' THEN NOT (
            (work.status = 'succeeded' AND result.work_item_id IS NOT NULL)
            OR (
              work.status = 'terminal'
              AND work.failure_category IN ('calculation_failed', 'invalid_input')
              AND result.work_item_id IS NULL
            )
          )
          WHEN run.status IN ('failed', 'interrupted') THEN NOT (
            work.status = 'terminal'
            AND work.failure_category IN ('analysis_failed', 'upload_interrupted')
            AND result.work_item_id IS NULL
          )
          ELSE 1
        END
      )
    LIMIT 1
    """
)

_LEGACY_CUTOVER_BLOCKER = text(
    """
    SELECT 1
    FROM batch_items AS batch_item
    JOIN batches AS batch
      ON batch.id = batch_item.batch_id
    LEFT JOIN source_logs AS source
      ON source.id = batch_item.source_id
    LEFT JOIN basis_work_items AS work
      ON work.basis_id = :basis_id
     AND work.evidence_kind = 'legacy_failure'
     AND work.evidence_id = batch_item.id
     AND work.representative_generation = 0
    LEFT JOIN basis_work_results AS result
      ON result.work_item_id = work.id
    LEFT JOIN batch_setting_pins AS pin
      ON pin.batch_id = batch.id
    WHERE batch.company_id = :company_id
      AND batch_item.run_id IS NULL
      AND NOT EXISTS (
        SELECT 1
        FROM batch_manifest_slots AS slot
        WHERE slot.batch_item_id = batch_item.id
      )
      AND (
        batch_item.status NOT IN ('failed', 'interrupted')
        OR work.id IS NULL
        OR work.company_id != :company_id
        OR work.batch_id != batch.id
        OR work.batch_item_id != batch_item.id
        OR NOT (
          work.analyte IS pin.analyte
          OR (
            work.analyte IS NULL
            AND pin.analyte IS NOT NULL
            AND work.created_at < pin.created_at
          )
        )
        OR NOT (work.source_id IS batch_item.source_id)
        OR work.run_id IS NOT NULL
        OR work.status != 'terminal'
        OR result.work_item_id IS NOT NULL
        OR work.failure_category != CASE
          WHEN batch_item.source_id IS NULL
          THEN 'legacy_failure'
          ELSE 'source_only_failure'
        END
        OR (
          batch_item.source_id IS NOT NULL
          AND (
            source.id IS NULL
            OR source.company_id != :company_id
            OR NOT (source.batch_id IS batch.id)
          )
        )
      )
    LIMIT 1
    """
)

_ORPHAN_WORK_BLOCKER = text(
    """
    SELECT 1
    FROM basis_work_items AS work
    WHERE work.basis_id = :basis_id
      AND work.company_id = :company_id
      AND work.status != 'superseded'
      AND (
        (work.evidence_kind = 'slot' AND NOT EXISTS (
          SELECT 1
          FROM batch_manifest_slots AS slot
          JOIN batch_slot_attempts AS attempt
            ON attempt.id = slot.current_attempt_id
           AND attempt.slot_id = slot.id
          WHERE slot.id = work.evidence_id
            AND attempt.id = work.attempt_id
            AND attempt.generation = work.representative_generation
        ))
        OR (work.evidence_kind = 'run' AND (
          NOT EXISTS (
            SELECT 1
            FROM analysis_runs AS run
            WHERE run.id = work.run_id
              AND run.id = work.evidence_id
              AND run.company_id = :company_id
          )
          OR EXISTS (
            SELECT 1
            FROM batch_slot_attempts AS attempt
            WHERE attempt.run_id = work.run_id
          )
        ))
        OR (work.evidence_kind = 'legacy_failure' AND NOT EXISTS (
          SELECT 1
          FROM batch_items AS batch_item
          JOIN batches AS batch ON batch.id = batch_item.batch_id
          WHERE batch_item.id = work.evidence_id
            AND batch_item.id = work.batch_item_id
            AND batch_item.run_id IS NULL
            AND batch.company_id = :company_id
        ))
      )
    LIMIT 1
    """
)


def _cutover_has_blocker(
    db: Session, *, company_id: int, target_basis_id: int
) -> bool:
    parameters = {"company_id": company_id, "basis_id": target_basis_id}
    return any(
        db.execute(statement, parameters).first() is not None
        for statement in (
            _SLOT_CUTOVER_BLOCKER,
            _RUN_CUTOVER_BLOCKER,
            _LEGACY_CUTOVER_BLOCKER,
            _ORPHAN_WORK_BLOCKER,
        )
    )


def cutover_basis(
    db: Session,
    *,
    company_id: int,
    target_basis_id: int,
    now: float,
) -> None:
    """Atomically publish a fully enumerated candidate or initial backfill."""
    company_id = _positive_id(company_id, "company_id")
    target_basis_id = _positive_id(target_basis_id, "target_basis_id")
    _timestamp(now, "now")
    rollout = db.get(BasisRollout, target_basis_id)
    state = db.get(CompanyBasisState, company_id)
    if rollout is None or rollout.company_id != company_id or state is None:
        raise BasisRolloutConflict("basis rollout was not found")
    if rollout.status == "cutover":
        raise BasisRolloutConflict("basis rollout is already cut over")
    if rollout.status != "active":
        raise BasisRolloutNotReady("basis history enumeration is incomplete")
    if rollout.kind == "initial":
        if (
            state.confirmed_basis_id != target_basis_id
            or state.candidate_basis_id is not None
            or state.comparison_ready != 0
        ):
            raise BasisRolloutConflict("initial rollout pointers changed")
    elif (
        state.confirmed_basis_id != rollout.previous_basis_id
        or state.candidate_basis_id != target_basis_id
        or state.comparison_ready != 1
    ):
        raise BasisRolloutConflict("candidate rollout pointers changed")

    # These Core SELECTs must see pending ORM updates on SQLAlchemy 2.0 too.
    db.flush()
    if _cutover_has_blocker(
        db,
        company_id=company_id,
        target_basis_id=target_basis_id,
    ):
        raise BasisRolloutNotReady("basis rollout has current evidence blockers")

    if rollout.kind == "candidate":
        state.confirmed_basis_id = target_basis_id
        state.candidate_basis_id = None
    state.comparison_ready = 1
    rollout.status = "cutover"
    rollout.cutover_at = utc_now()
    db.flush()
