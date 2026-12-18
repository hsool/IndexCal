"""Supervised database worker for immutable basis recalculation rollouts."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import math
from pathlib import Path
import secrets
import socket
from threading import Event, Lock, Thread
from time import monotonic, sleep, time
from typing import Callable, Iterator
import os

from sqlalchemy import and_, event, or_, select
from sqlalchemy.engine import Engine, URL, create_engine
from sqlalchemy.orm import Session

from .basis import ConfirmedBasis, get_basis_revision
from .basis_rollout import (
    BasisLeaseConflict,
    BasisRolloutConflict,
    BasisRolloutNotReady,
    WorkLease,
    claim_basis_work,
    cutover_basis,
    enumerate_rollout_page,
    finalize_basis_work,
    renew_basis_work,
)
from .calc.experimental import METHOD_VERSION, compute_experimental_candidate
from .calc.indices import analyze
from .calc.logio import parse_log
from .db import SCHEMA_VERSION, schema_version
from .models import (
    AnalysisRun,
    BasisRollout,
    BasisWorkItem,
    Batch,
    BatchItem,
    BatchManifest,
    BatchManifestSlot,
    BatchSlotAttempt,
    SourceLog,
)
from .services import recover_expired_manifest_attempts_page


@dataclass(frozen=True, slots=True)
class WorkerCycleResult:
    """Bounded, deterministic outcome of one worker cycle."""

    enumerated: int
    rollout_pages: int
    claimed: bool
    work_outcome: str | None
    cutovers: int
    expired_attempts: int = 0
    expired_lease_takeovers: int = 0
    oldest_pending_seconds: float | None = None
    next_rollout_cursor: tuple[int, int] | None = None

    @property
    def made_progress(self) -> bool:
        return bool(
            self.expired_attempts
            or self.enumerated
            or self.claimed
            or self.cutovers
        )

    def as_dict(self) -> dict[str, object]:
        return {
            "enumerated": self.enumerated,
            "rollout_pages": self.rollout_pages,
            "claimed": self.claimed,
            "work_outcome": self.work_outcome,
            "cutovers": self.cutovers,
            "expired_attempts": self.expired_attempts,
            "expired_lease_takeovers": self.expired_lease_takeovers,
            "oldest_pending_seconds": self.oldest_pending_seconds,
        }


@dataclass(frozen=True, slots=True)
class _PreparedInput:
    filename: str
    raw: bytes
    source_sha256: str
    source_serial: str
    source_channel: str
    basis: ConfirmedBasis


class _InputFailure(ValueError):
    pass


class _CalculationFailure(ValueError):
    pass


def default_worker_owner() -> str:
    """Return a supervisor-friendly owner identity without using HTTP identity."""
    return f"{socket.gethostname()}:{os.getpid()}"


def create_worker_engine(
    database: str | Path, *, busy_timeout_ms: int = 5_000
) -> Engine:
    """Open an already-upgraded worker database without running migrations."""
    path = Path(database).expanduser().resolve()
    if not path.is_file():
        raise ValueError(f"Existing database not found: {path}")
    if (
        isinstance(busy_timeout_ms, bool)
        or not isinstance(busy_timeout_ms, int)
        or busy_timeout_ms <= 0
    ):
        raise ValueError("busy_timeout_ms must be a positive integer")
    engine = create_engine(
        URL.create("sqlite+pysqlite", database=str(path)),
        connect_args={"timeout": busy_timeout_ms / 1_000},
    )

    @event.listens_for(engine, "connect")
    def configure_sqlite(dbapi_connection, _connection_record) -> None:
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute(f"PRAGMA busy_timeout = {busy_timeout_ms}")
            cursor.execute("PRAGMA foreign_keys = ON")
            cursor.execute("PRAGMA journal_mode = WAL")
            if str(cursor.fetchone()[0]).lower() != "wal":
                raise RuntimeError("SQLite database could not enable WAL mode")
        finally:
            cursor.close()

    try:
        with engine.connect() as connection:
            version = connection.execute(
                select(schema_version.c.version).where(
                    schema_version.c.singleton == 1
                )
            ).scalar_one_or_none()
            if version != SCHEMA_VERSION:
                raise RuntimeError(
                    "Basis worker requires an explicitly upgraded schema "
                    f"version {SCHEMA_VERSION}; found {version!r}"
                )
    except BaseException:
        engine.dispose()
        raise
    return engine


@contextmanager
def _read_session(engine: Engine) -> Iterator[Session]:
    with Session(engine, expire_on_commit=False) as db:
        db.connection().exec_driver_sql("BEGIN")
        yield db


@contextmanager
def _write_session(engine: Engine) -> Iterator[Session]:
    db = Session(engine, expire_on_commit=False)
    try:
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        yield db
        db.commit()
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()


def _require_positive_number(value: object, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a positive finite number")
    result = float(value)
    if not math.isfinite(result) or result <= 0:
        raise ValueError(f"{label} must be a positive finite number")
    return result


def _require_positive_int(value: object, label: str, maximum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{label} must be a positive integer")
    if maximum is not None and value > maximum:
        raise ValueError(f"{label} must not exceed {maximum}")
    return value


def _active_rollouts(
    engine: Engine,
    *,
    company_id: int | None,
    limit: int,
    after: tuple[int, int] | None,
) -> tuple[tuple[int, int], ...]:
    with _read_session(engine) as db:
        filters = [BasisRollout.status != "cutover"]
        if company_id is not None:
            filters.append(BasisRollout.company_id == company_id)
        ordered = select(
            BasisRollout.company_id, BasisRollout.target_basis_id
        ).where(*filters).order_by(
            BasisRollout.company_id, BasisRollout.target_basis_id
        )
        if after is None or company_id is not None:
            rows = db.execute(ordered.limit(limit)).all()
        else:
            after_company_id, after_basis_id = after
            rows = db.execute(
                ordered.where(
                    or_(
                        BasisRollout.company_id > after_company_id,
                        and_(
                            BasisRollout.company_id == after_company_id,
                            BasisRollout.target_basis_id > after_basis_id,
                        ),
                    )
                ).limit(limit)
            ).all()
            remaining = limit - len(rows)
            if remaining:
                rows.extend(
                    db.execute(
                        ordered.where(
                            or_(
                                BasisRollout.company_id < after_company_id,
                                and_(
                                    BasisRollout.company_id == after_company_id,
                                    BasisRollout.target_basis_id <= after_basis_id,
                                ),
                            )
                        ).limit(remaining)
                    ).all()
                )
    return tuple((row.company_id, row.target_basis_id) for row in rows)


def _oldest_pending_timestamp(
    engine: Engine, *, company_id: int | None
) -> float | None:
    """Read the oldest pending transition without extending a writer lock."""
    with _read_session(engine) as db:
        filters = [BasisWorkItem.status == "pending"]
        if company_id is not None:
            filters.append(BasisWorkItem.company_id == company_id)
        pending_since = db.scalar(
            select(BasisWorkItem.updated_at)
            .where(*filters)
            .order_by(BasisWorkItem.updated_at, BasisWorkItem.id)
            .limit(1)
        )
    if pending_since is None:
        return None
    try:
        pending_at = datetime.fromisoformat(pending_since)
        if pending_at.tzinfo is None:
            raise ValueError("pending timestamp has no timezone")
        return pending_at.timestamp()
    except (OverflowError, TypeError, ValueError) as exc:
        raise RuntimeError("basis work has invalid pending timestamp") from exc


def _same_lease(item: BasisWorkItem, lease: WorkLease) -> bool:
    return bool(
        item.id == lease.work_item_id
        and item.status == "leased"
        and item.company_id == lease.company_id
        and item.basis_id == lease.basis_id
        and item.evidence_kind == lease.evidence_kind
        and item.evidence_id == lease.evidence_id
        and item.representative_generation == lease.representative_generation
        and item.batch_id == lease.batch_id
        and item.slot_id == lease.slot_id
        and item.attempt_id == lease.attempt_id
        and item.batch_item_id == lease.batch_item_id
        and item.source_id == lease.source_id
        and item.run_id == lease.run_id
        and item.lease_owner == lease.owner
        and item.lease_generation == lease.lease_generation
        and item.lease_token is not None
        and secrets.compare_digest(item.lease_token, lease.token)
    )


def _validate_slot_input(db: Session, lease: WorkLease, source: SourceLog) -> None:
    slot = db.get(BatchManifestSlot, lease.slot_id)
    attempt = db.get(BatchSlotAttempt, lease.attempt_id)
    item = db.get(BatchItem, lease.batch_item_id)
    manifest = db.get(BatchManifest, lease.batch_id)
    if (
        slot is None
        or attempt is None
        or item is None
        or manifest is None
        or manifest.company_id != lease.company_id
        or manifest.batch_id != lease.batch_id
        or slot.batch_id != lease.batch_id
        or slot.batch_item_id != lease.batch_item_id
        or slot.current_attempt_id != lease.attempt_id
        or item.batch_id != lease.batch_id
        or item.source_id != lease.source_id
        or item.run_id != lease.run_id
        or attempt.slot_id != lease.slot_id
        or attempt.generation != lease.representative_generation
        or attempt.status != "succeeded"
        or attempt.source_id != lease.source_id
        or attempt.run_id != lease.run_id
        or slot.filename != source.filename
        or item.filename != source.filename
        or (
            attempt.generation == 1
            and (
                slot.expected_size != len(source.raw_bytes)
                or source.sha256 != slot.expected_sha256
            )
        )
    ):
        raise _InputFailure("slot input no longer matches its representative attempt")


def _read_prepared_input(engine: Engine, lease: WorkLease) -> _PreparedInput:
    with _read_session(engine) as db:
        work = db.get(BasisWorkItem, lease.work_item_id)
        if work is None or not _same_lease(work, lease):
            raise BasisLeaseConflict("basis work lease changed before source read")
        basis = get_basis_revision(
            db, company_id=lease.company_id, basis_id=lease.basis_id
        )
        if basis.method_version != METHOD_VERSION:
            raise _InputFailure(
                "pinned basis method version is not supported by this worker"
            )
        source = db.get(SourceLog, lease.source_id)
        run = db.get(AnalysisRun, lease.run_id)
        if (
            source is None
            or run is None
            or source.company_id != lease.company_id
            or source.batch_id != lease.batch_id
            or run.company_id != lease.company_id
            or run.source_id != lease.source_id
            or run.status != "succeeded"
        ):
            raise _InputFailure("source or analysis identity is invalid")
        if lease.batch_id is not None:
            batch = db.get(Batch, lease.batch_id)
            if batch is None or batch.company_id != lease.company_id:
                raise _InputFailure("source batch does not belong to the work company")
        if lease.evidence_kind == "slot":
            _validate_slot_input(db, lease, source)
        elif lease.evidence_kind != "run":
            raise _InputFailure("leased evidence is not calculable")
        if not isinstance(source.raw_bytes, bytes):
            raise _InputFailure("stored source is not byte data")
        if (
            not isinstance(source.sha256, str)
            or len(source.sha256) != 64
            or any(character not in "0123456789abcdef" for character in source.sha256)
        ):
            raise _InputFailure("stored source hash is invalid")
        return _PreparedInput(
            filename=source.filename,
            raw=bytes(source.raw_bytes),
            source_sha256=source.sha256,
            source_serial=source.serial,
            source_channel=source.channel,
            basis=basis,
        )


def _calculate_payload(
    prepared: _PreparedInput, *, max_rows: int
) -> tuple[dict[str, object], str]:
    actual_hash = hashlib.sha256(prepared.raw).hexdigest()
    if not secrets.compare_digest(actual_hash, prepared.source_sha256):
        raise _InputFailure("stored source hash does not match its bytes")
    try:
        parsed = parse_log(prepared.filename, prepared.raw, max_rows=max_rows)
    except (TypeError, ValueError) as exc:
        raise _InputFailure(str(exc)) from exc
    if (
        parsed.serial != prepared.source_serial
        or parsed.channel != prepared.source_channel
    ):
        raise _InputFailure("parsed source identity does not match stored metadata")

    calibration = prepared.basis.calibration_for(
        prepared.source_serial, prepared.source_channel
    )
    alpha = calibration.alpha if calibration is not None else 1.0
    try:
        result = analyze(
            parsed, alpha=alpha, calibrated=calibration is not None
        )
    except (ArithmeticError, TypeError, ValueError) as exc:
        raise _CalculationFailure(str(exc)) from exc
    experimental = compute_experimental_candidate(
        result, prepared.basis.gamma, prepared.basis.soft_lambda
    )
    experimental["method_version"] = prepared.basis.method_version
    payload: dict[str, object] = {
        "result": result,
        "experimental": experimental,
        "alpha": alpha,
        "alpha_mode": calibration.mode if calibration is not None else "unregistered",
        "calibration_revision_id": (
            calibration.revision_id if calibration is not None else None
        ),
        "gamma": prepared.basis.gamma,
        "soft_lambda": prepared.basis.soft_lambda,
        "method_version": prepared.basis.method_version,
    }
    return payload, f"sha256:{prepared.source_sha256}"


def _safe_detail(exc: BaseException) -> str:
    detail = str(exc).strip() or type(exc).__name__
    return detail[:240]


class _LeaseHeartbeat:
    def __init__(
        self,
        engine: Engine,
        lease: WorkLease,
        *,
        lease_seconds: float,
        interval_seconds: float,
        clock: Callable[[], float],
    ) -> None:
        self._engine = engine
        self._lease = lease
        self._lease_seconds = lease_seconds
        self._interval_seconds = interval_seconds
        self._clock = clock
        self._stop = Event()
        self._lock = Lock()
        self._failure: BaseException | None = None
        self._thread = Thread(
            target=self._run,
            name="indexcal-basis-lease-heartbeat",
            daemon=True,
        )

    def start(self) -> None:
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.wait(self._interval_seconds):
            try:
                self.renew()
            except BaseException as exc:
                with self._lock:
                    self._failure = exc
                self._stop.set()
                return

    def renew(self) -> None:
        with self._lock:
            if self._failure is not None:
                raise BasisLeaseConflict("basis work heartbeat failed") from self._failure
            with _write_session(self._engine) as db:
                renew_basis_work(
                    db,
                    work_item_id=self._lease.work_item_id,
                    owner=self._lease.owner,
                    token=self._lease.token,
                    lease_generation=self._lease.lease_generation,
                    now=self._clock(),
                    lease_seconds=self._lease_seconds,
                )

    def stop(self) -> None:
        self._stop.set()
        self._thread.join()

    def check(self) -> None:
        with self._lock:
            failure = self._failure
        if failure is not None:
            raise BasisLeaseConflict("basis work heartbeat failed") from failure


def _finalize_failure(
    engine: Engine,
    lease: WorkLease,
    *,
    clock: Callable[[], float],
    category: str,
    detail: str,
    retryable: bool,
    retry_after_seconds: float,
) -> None:
    with _write_session(engine) as db:
        finalize_basis_work(
            db,
            work_item_id=lease.work_item_id,
            owner=lease.owner,
            token=lease.token,
            lease_generation=lease.lease_generation,
            now=clock(),
            failure_category=category,
            failure_detail=detail,
            retryable=retryable,
            retry_after_seconds=retry_after_seconds,
        )


def _process_lease(
    engine: Engine,
    lease: WorkLease,
    *,
    lease_seconds: float,
    heartbeat_seconds: float,
    retry_after_seconds: float,
    max_rows: int,
    clock: Callable[[], float],
) -> str:
    heartbeat = _LeaseHeartbeat(
        engine,
        lease,
        lease_seconds=lease_seconds,
        interval_seconds=heartbeat_seconds,
        clock=clock,
    )
    heartbeat.start()
    try:
        try:
            prepared = _read_prepared_input(engine, lease)
            heartbeat.renew()
            payload, input_version = _calculate_payload(
                prepared, max_rows=max_rows
            )
        except _InputFailure as exc:
            try:
                heartbeat.renew()
                _finalize_failure(
                    engine,
                    lease,
                    clock=clock,
                    category="invalid_input",
                    detail=_safe_detail(exc),
                    retryable=False,
                    retry_after_seconds=retry_after_seconds,
                )
            except BasisLeaseConflict:
                return "lost_lease"
            return "terminal"
        except _CalculationFailure as exc:
            try:
                heartbeat.renew()
                _finalize_failure(
                    engine,
                    lease,
                    clock=clock,
                    category="calculation_failed",
                    detail=_safe_detail(exc),
                    retryable=False,
                    retry_after_seconds=retry_after_seconds,
                )
            except BasisLeaseConflict:
                return "lost_lease"
            return "terminal"
        except BasisLeaseConflict:
            return "lost_lease"
        except Exception as exc:
            try:
                heartbeat.renew()
                _finalize_failure(
                    engine,
                    lease,
                    clock=clock,
                    category="infrastructure",
                    detail=_safe_detail(exc),
                    retryable=True,
                    retry_after_seconds=retry_after_seconds,
                )
            except BasisLeaseConflict:
                return "lost_lease"
            return "retry"

        try:
            heartbeat.renew()
            heartbeat.check()
            with _write_session(engine) as db:
                finalize_basis_work(
                    db,
                    work_item_id=lease.work_item_id,
                    owner=lease.owner,
                    token=lease.token,
                    lease_generation=lease.lease_generation,
                    now=clock(),
                    payload=payload,
                    input_version=input_version,
                )
        except BasisLeaseConflict:
            return "lost_lease"
        return "succeeded"
    finally:
        heartbeat.stop()


def run_basis_worker_cycle(
    engine: Engine,
    *,
    owner: str,
    company_id: int | None = None,
    now: float | None = None,
    lease_seconds: float = 60.0,
    heartbeat_seconds: float = 15.0,
    retry_after_seconds: float = 5.0,
    enumeration_limit: int = 100,
    recovery_limit: int = 100,
    max_rollouts: int = 16,
    max_rows: int = 20_000,
    rollout_after: tuple[int, int] | None = None,
    clock: Callable[[], float] | None = None,
) -> WorkerCycleResult:
    """Enumerate, lease, calculate, publish, and cut over one bounded cycle."""
    if not isinstance(owner, str) or not owner.strip() or len(owner.strip()) > 128:
        raise ValueError("owner must be 1 to 128 characters")
    owner = owner.strip()
    lease_seconds = _require_positive_number(lease_seconds, "lease_seconds")
    heartbeat_seconds = _require_positive_number(
        heartbeat_seconds, "heartbeat_seconds"
    )
    retry_after_seconds = _require_positive_number(
        retry_after_seconds, "retry_after_seconds"
    )
    if heartbeat_seconds >= lease_seconds:
        raise ValueError("heartbeat_seconds must be shorter than lease_seconds")
    enumeration_limit = _require_positive_int(
        enumeration_limit, "enumeration_limit", 100
    )
    recovery_limit = _require_positive_int(
        recovery_limit, "recovery_limit", 100
    )
    max_rollouts = _require_positive_int(max_rollouts, "max_rollouts", 1_000)
    max_rows = _require_positive_int(max_rows, "max_rows")
    if company_id is not None:
        company_id = _require_positive_int(company_id, "company_id")
    if rollout_after is not None:
        if (
            not isinstance(rollout_after, tuple)
            or len(rollout_after) != 2
        ):
            raise ValueError("rollout_after must be a company and basis id pair")
        rollout_after = (
            _require_positive_int(rollout_after[0], "rollout_after company_id"),
            _require_positive_int(rollout_after[1], "rollout_after basis_id"),
        )
    if now is not None:
        now = _require_positive_number(now, "now")
    if clock is None:
        clock = time if now is None else lambda: float(now)

    with _write_session(engine) as db:
        expired_attempts = recover_expired_manifest_attempts_page(
            db,
            recovered_at=clock(),
            company_id=company_id,
            limit=recovery_limit,
        )
    rollouts = _active_rollouts(
        engine,
        company_id=company_id,
        limit=max_rollouts,
        after=rollout_after,
    )
    enumerated = 0
    rollout_pages = 0
    for rollout_company_id, target_basis_id in rollouts:
        with _write_session(engine) as db:
            page = enumerate_rollout_page(
                db,
                company_id=rollout_company_id,
                target_basis_id=target_basis_id,
                limit=enumeration_limit,
            )
        enumerated += page.processed
        rollout_pages += 1

    oldest_pending_timestamp = _oldest_pending_timestamp(
        engine,
        company_id=company_id,
    )
    with _write_session(engine) as db:
        claim_now = clock()
        lease = claim_basis_work(
            db,
            owner=owner,
            now=claim_now,
            lease_seconds=lease_seconds,
            company_id=company_id,
        )
    oldest_pending_seconds = (
        None
        if oldest_pending_timestamp is None
        else round(max(0.0, claim_now - oldest_pending_timestamp), 3)
    )
    outcome = None
    if lease is not None:
        outcome = _process_lease(
            engine,
            lease,
            lease_seconds=lease_seconds,
            heartbeat_seconds=heartbeat_seconds,
            retry_after_seconds=retry_after_seconds,
            max_rows=max_rows,
            clock=clock,
        )

    cutovers = 0
    for rollout_company_id, target_basis_id in rollouts:
        try:
            with _write_session(engine) as db:
                cutover_basis(
                    db,
                    company_id=rollout_company_id,
                    target_basis_id=target_basis_id,
                    now=clock(),
                )
        except (BasisRolloutConflict, BasisRolloutNotReady):
            continue
        cutovers += 1

    return WorkerCycleResult(
        enumerated=enumerated,
        rollout_pages=rollout_pages,
        claimed=lease is not None,
        work_outcome=outcome,
        cutovers=cutovers,
        expired_attempts=expired_attempts,
        expired_lease_takeovers=int(
            lease is not None and lease.expired_takeover
        ),
        oldest_pending_seconds=oldest_pending_seconds,
        next_rollout_cursor=rollouts[-1] if rollouts else rollout_after,
    )


def run_basis_worker(
    database: str | Path,
    *,
    owner: str | None = None,
    company_id: int | None = None,
    once: bool = False,
    idle_seconds: float = 2.0,
    stop_event: Event | None = None,
    stop_requested: Callable[[], bool] | None = None,
    ready_callback: Callable[[], None] | None = None,
    reporter: Callable[[WorkerCycleResult], None] | None = None,
    **cycle_options: object,
) -> WorkerCycleResult:
    """Run the explicit supervisor entrypoint, sleeping whenever a cycle is idle."""
    idle_seconds = _require_positive_number(idle_seconds, "idle_seconds")
    owner = owner or default_worker_owner()
    if stop_requested is not None and stop_event is not None:
        raise ValueError("Use either stop_requested or stop_event, not both")
    idle_wait = None
    if stop_requested is None:
        stop_event = stop_event or Event()
        stop_requested = stop_event.is_set
        idle_wait = stop_event.wait
    last = WorkerCycleResult(0, 0, False, None, 0)
    if stop_requested():
        return last
    engine = create_worker_engine(database)
    rollout_cursor = cycle_options.pop("rollout_after", None)
    next_backlog_report = 0.0
    try:
        if not stop_requested() and ready_callback is not None:
            ready_callback()
        while not stop_requested():
            last = run_basis_worker_cycle(
                engine,
                owner=owner,
                company_id=company_id,
                rollout_after=rollout_cursor,
                **cycle_options,
            )
            rollout_cursor = last.next_rollout_cursor
            if reporter is not None:
                report_time = monotonic()
                if once or last.made_progress or (
                    last.oldest_pending_seconds is not None
                    and report_time >= next_backlog_report
                ):
                    reporter(last)
                    next_backlog_report = report_time + 60
            if once:
                break
            if not last.made_progress:
                if idle_wait is not None:
                    idle_wait(idle_seconds)
                else:
                    idle_deadline = monotonic() + idle_seconds
                    while not stop_requested():
                        remaining = idle_deadline - monotonic()
                        if remaining <= 0:
                            break
                        sleep(min(remaining, 0.1))
    finally:
        engine.dispose()
    return last


def print_cycle_result(result: WorkerCycleResult) -> None:
    print(json.dumps(result.as_dict(), sort_keys=True))
