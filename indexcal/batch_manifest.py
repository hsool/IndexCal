from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
from math import isfinite
import re
from time import time
from typing import Any
import unicodedata

from flask import current_app, session
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from .auth import _WRITE_GRANT_KEY, require_write
from .basis import get_confirmed_basis
from .basis_rollout import expire_reserved_slot, sync_slot_work
from .db import db_session, write_session
from .models import (
    AnalysisRun,
    Batch,
    BatchItem,
    BatchManifest,
    BatchManifestSlot,
    BatchSlotAttempt,
    NotebookRevision,
)
from .notebook import append_batch_notebook, normalize_notebook_payload, validate_batch_memo

_MAX_SQLITE_ID = (1 << 63) - 1
_MANIFEST_FILENAME_RE = re.compile(
    r"\ALOG_(?P<serial>\d+)_(?P<channel>CH\d+)_"
    r"(?P<date>\d{8})_(?P<time>\d{6})\.csv\Z"
)
_LEASE_INTERRUPTED_ERROR = "processing was interrupted because its lease expired"


class ManifestConflict(ValueError):
    """The company/request key was already bound to a different definition."""


class ManifestRequestNotFound(ValueError):
    """An authorized lookup found no binding for the supplied request key."""


class SlotAttemptConflict(ValueError):
    """A slot retry did not match the slot's current attempt generation."""


@dataclass(frozen=True, slots=True)
class SlotReceipt:
    slot_id: int
    batch_item_id: int
    ordinal: int
    slot_key: str
    filename: str
    expected_size: int
    expected_sha256: str
    concentration: float
    concentration_unit: str
    current_attempt_id: int
    attempt_generation: int
    attempt_status: str
    attempt_request_key: str | None
    previous_attempt_id: int | None
    receive_expires_at: float
    lease_expires_at: float | None
    deadline_kind: str | None
    deadline_expires_at: float | None
    deadline_expired: bool
    fill_permitted: bool
    retry_permitted: bool


@dataclass(frozen=True, slots=True)
class ManifestReceipt:
    batch_id: int
    company_id: int
    request_key: str
    fingerprint: str
    basis_id: int
    analyte: str
    initial_memo: str
    initial_notebook: dict[str, Any] | None
    created: bool
    slots: tuple[SlotReceipt, ...]


@dataclass(frozen=True, slots=True)
class SlotAttemptReceipt:
    batch_id: int
    slot_id: int
    slot_key: str
    batch_item_id: int
    attempt_id: int
    previous_attempt_id: int | None
    generation: int
    status: str
    request_key: str | None
    receive_expires_at: float
    lease_expires_at: float | None
    deadline_kind: str | None
    deadline_expires_at: float | None
    deadline_expired: bool
    is_current: bool
    fill_permitted: bool
    retry_permitted: bool
    created: bool


@dataclass(frozen=True, slots=True)
class _PreparedSlot:
    ordinal: int
    slot_key: str
    filename: str
    expected_size: int
    expected_sha256: str
    concentration: float
    fingerprint_concentration: str
    concentration_unit: str


def _positive_id(value: object, label: str) -> int:
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not 1 <= value <= _MAX_SQLITE_ID
    ):
        raise ValueError(f"{label} must be a positive integer")
    return value


def _identifier(value: object, label: str, limit: int) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{label} must be text")
    normalized = unicodedata.normalize("NFC", value).strip()
    if not normalized:
        raise ValueError(f"{label} is required")
    if len(normalized) > limit:
        raise ValueError(f"{label} must be at most {limit} characters")
    if any(
        ord(character) < 32 or ord(character) == 127
        for character in normalized
    ):
        raise ValueError(f"{label} cannot contain control characters")
    return normalized


def normalize_slot_key(value: object) -> str:
    """Normalize the immutable slot key at every manifest boundary."""
    return _identifier(value, "slot_key", 128)


def normalize_manifest_filename(value: object) -> str:
    """Normalize and validate the instrument basename stored by a slot."""
    if not isinstance(value, str):
        raise ValueError("filename must be text")
    basename = value.replace("\\", "/").rsplit("/", 1)[-1]
    basename = _identifier(basename, "filename", 255)
    match = _MANIFEST_FILENAME_RE.fullmatch(basename)
    if match is None:
        raise ValueError(
            "invalid filename; expected "
            "LOG_<serial>_CH<channel>_YYYYMMDD_HHMMSS.csv"
        )
    try:
        datetime.strptime(
            f"{match.group('date')}{match.group('time')}",
            "%Y%m%d%H%M%S",
        )
    except ValueError as exc:
        raise ValueError("filename contains an invalid date or time") from exc
    return basename


def _expected_size(value: object) -> int:
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not 0 <= value <= _MAX_SQLITE_ID
    ):
        raise ValueError("slots[].size must be a non-negative integer")
    return value


def _expected_sha256(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("slots[].sha256 must be a SHA-256 hex digest")
    digest = value.strip().lower()
    if len(digest) != 64 or any(
        character not in "0123456789abcdef" for character in digest
    ):
        raise ValueError("slots[].sha256 must be a SHA-256 hex digest")
    return digest


def _concentration(value: object) -> tuple[float, str]:
    if isinstance(value, bool) or value is None:
        raise ValueError("slots[].concentration must be a finite non-negative number")
    if isinstance(value, str):
        candidate = value.strip()
        if not candidate:
            raise ValueError(
                "slots[].concentration must be a finite non-negative number"
            )
    elif isinstance(value, (int, float)):
        candidate = str(value)
    else:
        raise ValueError("slots[].concentration must be a finite non-negative number")
    try:
        decimal_value = Decimal(candidate)
    except InvalidOperation as exc:
        raise ValueError(
            "slots[].concentration must be a finite non-negative number"
        ) from exc
    if not decimal_value.is_finite() or decimal_value < 0:
        raise ValueError("slots[].concentration must be a finite non-negative number")
    try:
        converted = float(decimal_value)
    except (OverflowError, ValueError) as exc:
        raise ValueError(
            "slots[].concentration must be a finite non-negative number"
        ) from exc
    if not isfinite(converted):
        raise ValueError("slots[].concentration must be a finite non-negative number")
    if converted == 0.0:
        if decimal_value != 0:
            raise ValueError("slots[].concentration is below the supported range")
        converted = 0.0
    return converted, converted.hex()


def _prepare_slots(value: object) -> tuple[_PreparedSlot, ...]:
    if not isinstance(value, list) or not value:
        raise ValueError("slots must be a non-empty array")

    expected_keys = {
        "slot_key",
        "filename",
        "size",
        "sha256",
        "concentration",
        "unit",
    }
    prepared: list[_PreparedSlot] = []
    slot_keys: set[str] = set()
    units: set[str] = set()
    for ordinal, raw_slot in enumerate(value):
        if not isinstance(raw_slot, dict) or set(raw_slot) != expected_keys:
            raise ValueError(
                "each slot requires exactly slot_key, filename, size, sha256, "
                "concentration, and unit"
            )
        slot_key = normalize_slot_key(raw_slot["slot_key"])
        if slot_key in slot_keys:
            raise ValueError("slots[].slot_key must be unique within a manifest")
        slot_keys.add(slot_key)
        unit = _identifier(raw_slot["unit"], "slots[].unit", 120)
        units.add(unit)
        concentration, fingerprint_concentration = _concentration(
            raw_slot["concentration"]
        )
        prepared.append(
            _PreparedSlot(
                ordinal=ordinal,
                slot_key=slot_key,
                filename=normalize_manifest_filename(raw_slot["filename"]),
                expected_size=_expected_size(raw_slot["size"]),
                expected_sha256=_expected_sha256(raw_slot["sha256"]),
                concentration=concentration,
                fingerprint_concentration=fingerprint_concentration,
                concentration_unit=unit,
            )
        )
    if len(units) != 1:
        raise ValueError("all manifest slots must use the same concentration unit")
    return tuple(prepared)


def _validate_new_manifest_limits(slots: tuple[_PreparedSlot, ...]) -> None:
    maximum_slots = int(current_app.config.get("MAX_BATCH_ITEMS", 500))
    max_file_bytes = int(
        current_app.config.get("MAX_FILE_BYTES", 2 * 1024 * 1024)
    )
    max_chunk_bytes = int(
        current_app.config.get("MAX_BATCH_BYTES", 20 * 1024 * 1024)
    )
    if maximum_slots <= 0:
        raise RuntimeError("MAX_BATCH_ITEMS must be a positive integer")
    if max_file_bytes <= 0:
        raise RuntimeError("MAX_FILE_BYTES must be a positive integer")
    if max_chunk_bytes <= 0:
        raise RuntimeError("MAX_BATCH_BYTES must be a positive integer")
    if len(slots) > maximum_slots:
        raise ValueError(f"slots may contain at most {maximum_slots} entries")
    individual_limit = min(max_file_bytes, max_chunk_bytes)
    if any(slot.expected_size > individual_limit for slot in slots):
        raise ValueError(
            f"slots[].size may not exceed {individual_limit} bytes"
        )


def _fingerprint(
    analyte: str,
    memo: str,
    slots: tuple[_PreparedSlot, ...],
    notebook: dict[str, Any] | None,
) -> str:
    definition: dict[str, Any] = {
        "analyte": analyte,
        "initial_memo": memo,
        "initial_notebook": notebook,
        "slots": [
            {
                "ordinal": slot.ordinal,
                "slot_key": slot.slot_key,
                "filename": slot.filename,
                "size": slot.expected_size,
                "sha256": slot.expected_sha256,
                "concentration": slot.fingerprint_concentration,
                "unit": slot.concentration_unit,
            }
            for slot in slots
        ],
    }
    encoded = json.dumps(
        definition,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return sha256(encoded).hexdigest()


def _grant_snapshot() -> tuple[int, float]:
    grant = session.get(_WRITE_GRANT_KEY)
    if not isinstance(grant, dict):
        raise RuntimeError("authorized write grant disappeared")
    credential_epoch = grant.get("credential_epoch")
    grant_expires_at = grant.get("expires_at")
    if (
        isinstance(credential_epoch, bool)
        or not isinstance(credential_epoch, int)
        or credential_epoch < 1
        or isinstance(grant_expires_at, bool)
        or not isinstance(grant_expires_at, (int, float))
        or not isfinite(grant_expires_at)
        or grant_expires_at <= 0
    ):
        raise RuntimeError("authorized write grant is invalid")
    return credential_epoch, float(grant_expires_at)


def _receive_deadline() -> float:
    value = current_app.config.get("MANIFEST_SLOT_RECEIVE_SECONDS", 300)
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not isfinite(value)
        or not 1 <= value <= 24 * 60 * 60
    ):
        raise RuntimeError(
            "MANIFEST_SLOT_RECEIVE_SECONDS must be between 1 and 86400"
        )
    return time() + float(value)


def _recover_expired_attempt(
    db: Session,
    slot: BatchManifestSlot,
    attempt: BatchSlotAttempt,
    *,
    recovered_at: float,
) -> bool:
    """Interrupt an expired current reservation or processing lease."""
    if slot.current_attempt_id != attempt.id:
        return False
    if (
        attempt.status == "reserved"
        and attempt.receive_expires_at <= recovered_at
    ):
        expire_reserved_slot(
            db,
            slot_id=slot.id,
            attempt_id=attempt.id,
            now=recovered_at,
        )
        return True
    elif (
        attempt.status in {"pending", "running"}
        and attempt.lease_expires_at is not None
        and attempt.lease_expires_at <= recovered_at
    ):
        error = _LEASE_INTERRUPTED_ERROR
    else:
        return False

    attempt.status = "interrupted"
    attempt.error = error
    attempt.lease_owner = None
    attempt.lease_token = None
    attempt.lease_expires_at = None
    if attempt.run_id is not None:
        run = db.get(AnalysisRun, attempt.run_id)
        if (
            run is None
            or run.source_id != attempt.source_id
            or run.status not in {"pending", "running"}
        ):
            raise RuntimeError("manifest slot attempt analysis run is invalid")
        run.status = "interrupted"
        run.result = None
        run.error = error

    item = db.get(BatchItem, slot.batch_item_id)
    if item is None or item.batch_id != slot.batch_id:
        raise RuntimeError("manifest slot batch item is invalid")
    if (
        item.source_id != attempt.source_id
        or item.run_id != attempt.run_id
    ):
        raise RuntimeError("manifest slot attempt projection is invalid")
    item.status = "interrupted"
    item.error = error
    sync_slot_work(db, slot_id=slot.id)
    return True


def _attempt_state(
    attempt: BatchSlotAttempt, *, current: bool, checked_at: float
) -> dict[str, object]:
    if attempt.status == "reserved":
        deadline_kind = "receive"
        deadline_expires_at = attempt.receive_expires_at
    elif attempt.status in {"pending", "running"}:
        deadline_kind = "lease"
        deadline_expires_at = attempt.lease_expires_at
    else:
        deadline_kind = None
        deadline_expires_at = None
    deadline_expired = (
        deadline_expires_at is not None
        and deadline_expires_at <= checked_at
    )
    return {
        "lease_expires_at": attempt.lease_expires_at,
        "deadline_kind": deadline_kind,
        "deadline_expires_at": deadline_expires_at,
        "deadline_expired": deadline_expired,
        "is_current": current,
        "fill_permitted": (
            current
            and attempt.status == "reserved"
            and not deadline_expired
        ),
        "retry_permitted": (
            current
            and (
                attempt.status in {"failed", "interrupted"}
                or (
                    attempt.status in {"reserved", "pending", "running"}
                    and deadline_expired
                )
            )
        ),
    }


def _slot_receipt(db: Session, slot: BatchManifestSlot) -> SlotReceipt:
    if slot.current_attempt_id is None:
        raise RuntimeError("manifest slot has no current attempt")
    attempt = db.get(BatchSlotAttempt, slot.current_attempt_id)
    if attempt is None or attempt.slot_id != slot.id:
        raise RuntimeError("manifest slot current attempt is invalid")
    state = _attempt_state(attempt, current=True, checked_at=time())
    return SlotReceipt(
        slot_id=slot.id,
        batch_item_id=slot.batch_item_id,
        ordinal=slot.ordinal,
        slot_key=slot.slot_key,
        filename=slot.filename,
        expected_size=slot.expected_size,
        expected_sha256=slot.expected_sha256,
        concentration=slot.concentration,
        concentration_unit=slot.concentration_unit,
        current_attempt_id=attempt.id,
        attempt_generation=attempt.generation,
        attempt_status=attempt.status,
        attempt_request_key=attempt.request_key,
        previous_attempt_id=attempt.previous_attempt_id,
        receive_expires_at=attempt.receive_expires_at,
        lease_expires_at=state["lease_expires_at"],
        deadline_kind=state["deadline_kind"],
        deadline_expires_at=state["deadline_expires_at"],
        deadline_expired=state["deadline_expired"],
        fill_permitted=state["fill_permitted"],
        retry_permitted=state["retry_permitted"],
    )


def _attempt_receipt(
    slot: BatchManifestSlot,
    attempt: BatchSlotAttempt,
    *,
    created: bool,
) -> SlotAttemptReceipt:
    state = _attempt_state(
        attempt,
        current=slot.current_attempt_id == attempt.id,
        checked_at=time(),
    )
    return SlotAttemptReceipt(
        batch_id=slot.batch_id,
        slot_id=slot.id,
        slot_key=slot.slot_key,
        batch_item_id=slot.batch_item_id,
        attempt_id=attempt.id,
        previous_attempt_id=attempt.previous_attempt_id,
        generation=attempt.generation,
        status=attempt.status,
        request_key=attempt.request_key,
        receive_expires_at=attempt.receive_expires_at,
        lease_expires_at=state["lease_expires_at"],
        deadline_kind=state["deadline_kind"],
        deadline_expires_at=state["deadline_expires_at"],
        deadline_expired=state["deadline_expired"],
        is_current=state["is_current"],
        fill_permitted=state["fill_permitted"],
        retry_permitted=state["retry_permitted"],
        created=created,
    )


def _require_available_batch(db: Session, manifest: BatchManifest) -> Batch:
    batch = db.get(Batch, manifest.batch_id)
    if (
        batch is None
        or batch.company_id != manifest.company_id
        or batch.visibility == "deleted"
    ):
        raise ValueError("batch manifest not found")
    return batch


def _manifest_receipt(
    db: Session, manifest: BatchManifest, *, created: bool
) -> ManifestReceipt:
    _require_available_batch(db, manifest)
    slots = db.scalars(
        select(BatchManifestSlot)
        .where(BatchManifestSlot.batch_id == manifest.batch_id)
        .order_by(BatchManifestSlot.ordinal)
    ).all()
    if not slots:
        raise RuntimeError("batch manifest has no slots")
    stored_slots = tuple(
        _PreparedSlot(
            ordinal=slot.ordinal,
            slot_key=slot.slot_key,
            filename=slot.filename,
            expected_size=slot.expected_size,
            expected_sha256=slot.expected_sha256,
            concentration=slot.concentration,
            fingerprint_concentration=slot.concentration.hex(),
            concentration_unit=slot.concentration_unit,
        )
        for slot in slots
    )
    initial_revision = None
    if (
        _fingerprint(
            manifest.analyte,
            manifest.initial_memo,
            stored_slots,
            None,
        )
        != manifest.fingerprint
    ):
        initial_revision = db.scalar(
            select(NotebookRevision)
            .where(NotebookRevision.batch_id == manifest.batch_id)
            .order_by(NotebookRevision.id)
            .limit(1)
        )
        if initial_revision is None:
            raise RuntimeError("manifest initial notebook is missing")
    return ManifestReceipt(
        batch_id=manifest.batch_id,
        company_id=manifest.company_id,
        request_key=manifest.request_key,
        fingerprint=manifest.fingerprint,
        basis_id=manifest.basis_id,
        analyte=manifest.analyte,
        initial_memo=manifest.initial_memo,
        initial_notebook=(
            {
                "analyte": initial_revision.analyte,
                "profile_id": initial_revision.profile_id,
                "record": initial_revision.record,
            }
            if initial_revision is not None
            else None
        ),
        created=created,
        slots=tuple(_slot_receipt(db, slot) for slot in slots),
    )


def accept_batch_manifest(
    company_id: int,
    request_key: str,
    *,
    analyte: str,
    memo: str,
    slots: list[dict[str, object]],
    notebook: object = None,
) -> ManifestReceipt:
    """Atomically accept an idempotent manifest and reserve its ordered slots."""
    parsed_company_id = _positive_id(company_id, "company_id")
    normalized_request_key = _identifier(request_key, "request_key", 128)
    normalized_analyte = _identifier(analyte, "analyte", 120)
    validated_memo = validate_batch_memo(memo)
    prepared_slots = _prepare_slots(slots)
    initial_notebook = None
    if notebook is not None:
        notebook_analyte, profile_id, record = normalize_notebook_payload(notebook)
        if _identifier(notebook_analyte, "analyte", 120) != normalized_analyte:
            raise ValueError("notebook analyte must match the batch analyte")
        initial_notebook = {"analyte": normalized_analyte, "profile_id": profile_id, "record": record}
    fingerprint = _fingerprint(normalized_analyte, validated_memo, prepared_slots, initial_notebook)

    with write_session() as db:
        require_write(db, parsed_company_id)
        existing = db.scalar(
            select(BatchManifest).where(
                BatchManifest.company_id == parsed_company_id,
                BatchManifest.request_key == normalized_request_key,
            )
        )
        if existing is not None:
            _require_available_batch(db, existing)
            if existing.fingerprint != fingerprint:
                raise ManifestConflict(
                    "request_key is already bound to a different batch manifest"
                )
            return _manifest_receipt(db, existing, created=False)

        _validate_new_manifest_limits(prepared_slots)
        basis_id = get_confirmed_basis(db, parsed_company_id).basis_id
        credential_epoch, grant_expires_at = _grant_snapshot()
        batch = Batch(company_id=parsed_company_id, memo=validated_memo)
        db.add(batch)
        db.flush()
        if initial_notebook is not None:
            append_batch_notebook(db, batch, initial_notebook)
        manifest = BatchManifest(
            batch_id=batch.id,
            company_id=parsed_company_id,
            request_key=normalized_request_key,
            fingerprint=fingerprint,
            basis_id=basis_id,
            analyte=normalized_analyte,
            initial_memo=validated_memo,
        )
        db.add(manifest)
        db.flush()

        for prepared in prepared_slots:
            item = BatchItem(
                batch_id=batch.id,
                filename=prepared.filename,
                source_id=None,
                run_id=None,
                status="reserved",
                error=None,
            )
            db.add(item)
            db.flush()
            slot = BatchManifestSlot(
                batch_id=batch.id,
                batch_item_id=item.id,
                ordinal=prepared.ordinal,
                slot_key=prepared.slot_key,
                filename=prepared.filename,
                expected_size=prepared.expected_size,
                expected_sha256=prepared.expected_sha256,
                concentration=prepared.concentration,
                concentration_unit=prepared.concentration_unit,
                current_attempt_id=None,
            )
            db.add(slot)
            db.flush()
            attempt = BatchSlotAttempt(
                slot_id=slot.id,
                previous_attempt_id=None,
                generation=1,
                request_key=None,
                status="reserved",
                credential_epoch=credential_epoch,
                grant_expires_at=grant_expires_at,
                receive_expires_at=_receive_deadline(),
                lease_owner=None,
                lease_token=None,
                lease_expires_at=None,
                source_id=None,
                run_id=None,
                error=None,
            )
            db.add(attempt)
            db.flush()
            slot.current_attempt_id = attempt.id
            db.flush()
            sync_slot_work(db, slot_id=slot.id)
        db.flush()
        return _manifest_receipt(db, manifest, created=True)


def get_batch_manifest(
    company_id: int,
    *,
    batch_id: int | None = None,
    request_key: str | None = None,
) -> ManifestReceipt:
    """Return one authorized company manifest by batch ID or request key."""
    parsed_company_id = _positive_id(company_id, "company_id")
    if (batch_id is None) == (request_key is None):
        raise ValueError("provide exactly one of batch_id or request_key")
    parsed_batch_id = (
        _positive_id(batch_id, "batch_id") if batch_id is not None else None
    )
    normalized_request_key = (
        _identifier(request_key, "request_key", 128)
        if request_key is not None
        else None
    )
    with db_session() as db:
        require_write(db, parsed_company_id)
        statement = select(BatchManifest).where(
            BatchManifest.company_id == parsed_company_id
        )
        if parsed_batch_id is not None:
            statement = statement.where(BatchManifest.batch_id == parsed_batch_id)
        else:
            statement = statement.where(
                BatchManifest.request_key == normalized_request_key
            )
        manifest = db.scalar(statement)
        if manifest is None:
            if normalized_request_key is not None:
                raise ManifestRequestNotFound("batch manifest not found")
            raise ValueError("batch manifest not found")
        return _manifest_receipt(db, manifest, created=False)


def get_batch_slot_attempt(
    company_id: int,
    batch_id: int,
    slot_key: str,
    *,
    request_key: str,
) -> SlotAttemptReceipt:
    """Return one authorized retry reservation by its idempotency key."""
    parsed_company_id = _positive_id(company_id, "company_id")
    parsed_batch_id = _positive_id(batch_id, "batch_id")
    normalized_slot_key = normalize_slot_key(slot_key)
    normalized_request_key = _identifier(request_key, "request_key", 128)
    with db_session() as db:
        require_write(db, parsed_company_id)
        manifest = db.scalar(
            select(BatchManifest).where(
                BatchManifest.batch_id == parsed_batch_id,
                BatchManifest.company_id == parsed_company_id,
            )
        )
        if manifest is None:
            raise ValueError("batch manifest not found")
        _require_available_batch(db, manifest)
        slot = db.scalar(
            select(BatchManifestSlot).where(
                BatchManifestSlot.batch_id == parsed_batch_id,
                BatchManifestSlot.slot_key == normalized_slot_key,
            )
        )
        if slot is None:
            raise ValueError("batch manifest slot not found")
        attempt = db.scalar(
            select(BatchSlotAttempt).where(
                BatchSlotAttempt.slot_id == slot.id,
                BatchSlotAttempt.request_key == normalized_request_key,
            )
        )
        if attempt is None:
            raise ManifestRequestNotFound("batch slot retry request not found")
        return _attempt_receipt(slot, attempt, created=False)


def retry_batch_slot(
    company_id: int,
    batch_id: int,
    slot_key: str,
    *,
    request_key: str,
    expected_attempt_id: int,
) -> SlotAttemptReceipt:
    """Reserve a retry with an idempotent key and current-attempt CAS guard."""
    parsed_company_id = _positive_id(company_id, "company_id")
    parsed_batch_id = _positive_id(batch_id, "batch_id")
    normalized_slot_key = normalize_slot_key(slot_key)
    normalized_request_key = _identifier(request_key, "request_key", 128)
    parsed_expected_attempt_id = _positive_id(
        expected_attempt_id, "expected_attempt_id"
    )

    with write_session() as db:
        require_write(db, parsed_company_id)
        manifest = db.scalar(
            select(BatchManifest).where(
                BatchManifest.batch_id == parsed_batch_id,
                BatchManifest.company_id == parsed_company_id,
            )
        )
        if manifest is None:
            raise ValueError("batch manifest not found")
        _require_available_batch(db, manifest)
        slot = db.scalar(
            select(BatchManifestSlot).where(
                BatchManifestSlot.batch_id == parsed_batch_id,
                BatchManifestSlot.slot_key == normalized_slot_key,
            )
        )
        if slot is None:
            raise ValueError("batch manifest slot not found")

        previous_reservation = db.scalar(
            select(BatchSlotAttempt).where(
                BatchSlotAttempt.slot_id == slot.id,
                BatchSlotAttempt.request_key == normalized_request_key,
            )
        )
        if previous_reservation is not None:
            if (
                previous_reservation.previous_attempt_id
                == parsed_expected_attempt_id
            ):
                _recover_expired_attempt(
                    db,
                    slot,
                    previous_reservation,
                    recovered_at=time(),
                )
                return _attempt_receipt(
                    slot, previous_reservation, created=False
                )
            raise SlotAttemptConflict(
                "request_key is already bound to a different slot attempt"
            )

        if slot.current_attempt_id != parsed_expected_attempt_id:
            raise SlotAttemptConflict("slot current attempt changed")
        current_attempt = db.get(BatchSlotAttempt, parsed_expected_attempt_id)
        if current_attempt is None or current_attempt.slot_id != slot.id:
            raise RuntimeError("manifest slot current attempt is invalid")
        _recover_expired_attempt(
            db,
            slot,
            current_attempt,
            recovered_at=time(),
        )
        if current_attempt.status not in {"failed", "interrupted"}:
            raise ValueError("only failed or interrupted slots can be retried")

        credential_epoch, grant_expires_at = _grant_snapshot()
        attempt = BatchSlotAttempt(
            slot_id=slot.id,
            previous_attempt_id=current_attempt.id,
            generation=current_attempt.generation + 1,
            request_key=normalized_request_key,
            status="reserved",
            credential_epoch=credential_epoch,
            grant_expires_at=grant_expires_at,
            receive_expires_at=_receive_deadline(),
            lease_owner=None,
            lease_token=None,
            lease_expires_at=None,
            source_id=None,
            run_id=None,
            error=None,
        )
        db.add(attempt)
        db.flush()
        changed = db.execute(
            update(BatchManifestSlot)
            .where(
                BatchManifestSlot.id == slot.id,
                BatchManifestSlot.current_attempt_id == parsed_expected_attempt_id,
            )
            .values(current_attempt_id=attempt.id)
        )
        if changed.rowcount != 1:
            raise SlotAttemptConflict("slot current attempt changed")
        slot.current_attempt_id = attempt.id
        item = db.get(BatchItem, slot.batch_item_id)
        if item is None or item.batch_id != parsed_batch_id:
            raise RuntimeError("manifest slot batch item is invalid")
        item.filename = slot.filename
        item.source_id = None
        item.run_id = None
        item.status = "reserved"
        item.error = None
        sync_slot_work(db, slot_id=slot.id)
        return _attempt_receipt(slot, attempt, created=True)
