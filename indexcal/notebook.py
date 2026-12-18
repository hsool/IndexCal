from __future__ import annotations

import hashlib
import hmac
import math
from typing import Any

from flask import current_app
from sqlalchemy import func, select
from sqlalchemy.orm import Session, aliased

from .auth import can_write, require_write
from .db import write_session
from .models import Batch, NotebookProfile, NotebookRevision

BATCH_MEMO_LIMIT = 8002
_MAX_IDENTIFIER_LENGTH = 120
_MAX_TEXT_LENGTH = 4000
_MAX_UNIT_LENGTH = 120
_MAX_NUMBER = 1_000_000_000_000.0
_MAX_MIX_COUNT = 1_000_000_000
_ALLOWED_WELLS = {"tip", *(str(number) for number in range(1, 9))}
_RECORD_KEYS = {
    "sample",
    "sample_type",
    "sample_id",
    "sample_lot",
    "detector",
    "detector_concentration",
    "detector_unit",
    "notes",
    "program",
    "wells",
    "steps",
}
_WELL_KEYS = {
    "well",
    "content",
    "volume",
    "unit",
    "notes",
    "mix_speed",
    "mix_count",
}
_STEP_KEYS = {"well", "notes"}


class NotebookEditConflict(ValueError):
    """Raised when an editor submits stale notebook or memo baselines."""


def _object(value: object, allowed: set[str], label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be an object")
    unknown = set(value) - allowed
    if unknown:
        raise ValueError(f"{label} contains unsupported fields")
    return value


def _identifier(value: object, label: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{label} must be text")
    result = value.strip()
    if not result:
        raise ValueError(f"{label} is required")
    if len(result) > _MAX_IDENTIFIER_LENGTH:
        raise ValueError(
            f"{label} must be at most {_MAX_IDENTIFIER_LENGTH} characters"
        )
    if any(ord(character) < 32 or ord(character) == 127 for character in result):
        raise ValueError(f"{label} cannot contain control characters")
    return _text(result, label, _MAX_IDENTIFIER_LENGTH)


def _text(value: object, label: str, limit: int = _MAX_TEXT_LENGTH) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{label} must be text")
    if len(value) > limit:
        raise ValueError(f"{label} must be at most {limit} characters")
    if any(
        (ord(character) < 32 and character not in "\t\n\r")
        or ord(character) in {0xFFFE, 0xFFFF}
        or 0xD800 <= ord(character) <= 0xDFFF
        for character in value
    ):
        raise ValueError(f"{label} contains unsupported characters")
    return value


def validate_batch_memo(value: object, current: str = "") -> str:
    """Validate a mutable batch memo without normalizing its stored text."""
    limit = max(BATCH_MEMO_LIMIT, len(current))
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError(f"배치 메모는 {limit}자 이하여야 합니다.")
    if any(
        (ord(character) < 0x20 and character not in "\t\n\r")
        or ord(character) in {0xFFFE, 0xFFFF}
        or 0xD800 <= ord(character) <= 0xDFFF
        for character in value
    ):
        raise ValueError("배치 메모에 허용되지 않는 문자가 포함되어 있습니다.")
    return value


def sample_label(record: object) -> str:
    """Return the plain-text display label for an archival sample record."""
    if not isinstance(record, dict):
        return "기록 없음"
    parts: list[str] = []
    for key, label in (
        ("sample_type", "종류"),
        ("sample_id", "ID"),
        ("sample_lot", "로트"),
    ):
        value = record.get(key)
        if isinstance(value, str) and value:
            parts.append(f"{label}: {value}")
    if parts:
        return " · ".join(parts)
    legacy = record.get("sample")
    return legacy if isinstance(legacy, str) and legacy else "기록 없음"


def _number(
    value: object,
    label: str,
    *,
    maximum: float = _MAX_NUMBER,
) -> int | float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a finite non-negative number or null")
    if (
        (isinstance(value, float) and not math.isfinite(value))
        or not 0 <= value <= maximum
    ):
        raise ValueError(f"{label} is outside the allowed range")
    return value


def _mix_count(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("wells[].mix_count must be a non-negative integer or null")
    if not 0 <= value <= _MAX_MIX_COUNT:
        raise ValueError("wells[].mix_count is outside the allowed range")
    return value


def _well_id(value: object, label: str) -> str:
    if not isinstance(value, str) or value not in _ALLOWED_WELLS:
        raise ValueError(f"{label} must be tip or a number from 1 through 8")
    return value


def validate_notebook_record(value: object) -> dict[str, Any]:
    """Validate and normalize archival, user-entered notebook metadata."""
    record = _object(value, _RECORD_KEYS, "record")
    if record.get("notes", "") != "":
        raise ValueError("record.notes is retired; use the batch memo")
    wells_value = record.get("wells", [])
    steps_value = record.get("steps", [])
    if not isinstance(wells_value, list):
        raise ValueError("record.wells must be an array")
    if len(wells_value) > len(_ALLOWED_WELLS):
        raise ValueError("record.wells may contain at most nine entries")
    if not isinstance(steps_value, list):
        raise ValueError("record.steps must be an array")
    if len(steps_value) > 1000:
        raise ValueError("record.steps may contain at most 1000 entries")

    wells: list[dict[str, Any]] = []
    seen_wells: set[str] = set()
    for entry_value in wells_value:
        entry = _object(entry_value, _WELL_KEYS, "record.wells[]")
        well = _well_id(entry.get("well"), "record.wells[].well")
        if well in seen_wells:
            raise ValueError("record.wells must contain unique well identifiers")
        seen_wells.add(well)
        wells.append(
            {
                "well": well,
                "content": _text(
                    entry.get("content", ""), "record.wells[].content"
                ),
                "volume": _number(
                    entry.get("volume"), "record.wells[].volume"
                ),
                "unit": _text(
                    entry.get("unit", ""),
                    "record.wells[].unit",
                    _MAX_UNIT_LENGTH,
                ),
                "notes": _text(
                    entry.get("notes", ""), "record.wells[].notes"
                ),
                "mix_speed": _number(
                    entry.get("mix_speed"),
                    "record.wells[].mix_speed",
                    maximum=100.0,
                ),
                "mix_count": _mix_count(entry.get("mix_count")),
            }
        )

    steps: list[dict[str, str]] = []
    for entry_value in steps_value:
        entry = _object(entry_value, _STEP_KEYS, "record.steps[]")
        steps.append(
            {
                "well": _well_id(entry.get("well"), "record.steps[].well"),
                "notes": _text(
                    entry.get("notes", ""), "record.steps[].notes"
                ),
            }
        )

    return {
        "sample": _text(record.get("sample", ""), "record.sample"),
        "sample_type": _text(
            record.get("sample_type", ""), "record.sample_type"
        ),
        "sample_id": _text(record.get("sample_id", ""), "record.sample_id"),
        "sample_lot": _text(
            record.get("sample_lot", ""), "record.sample_lot"
        ),
        "detector": _text(record.get("detector", ""), "record.detector"),
        "detector_concentration": _number(
            record.get("detector_concentration"),
            "record.detector_concentration",
        ),
        "detector_unit": _text(
            record.get("detector_unit", ""),
            "record.detector_unit",
            _MAX_UNIT_LENGTH,
        ),
        "notes": "",
        "program": _text(record.get("program", ""), "record.program"),
        "wells": wells,
        "steps": steps,
    }


def _positive_id(value: object, label: str) -> int:
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not 1 <= value <= (1 << 63) - 1
    ):
        raise ValueError(f"{label} must be a positive integer")
    return value


def _optional_profile_id(value: object) -> int | None:
    if value is None:
        return None
    return _positive_id(value, "profile_id")


def _optional_notebook_version(value: object) -> int | None:
    if value is None:
        return None
    return _positive_id(value, "notebook_version")


def _memo_version(batch: Batch) -> str:
    secret = current_app.secret_key
    if isinstance(secret, str):
        key = secret.encode("utf-8")
    elif isinstance(secret, bytes):
        key = secret
    else:
        raise RuntimeError("SECRET_KEY must be configured")
    identity = f"{batch.id}\0".encode("ascii")
    digest = hmac.new(
        key, identity + batch.memo.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return f"m1:{digest}"


def _submitted_memo_version(value: object) -> str:
    if (
        not isinstance(value, str)
        or len(value) != 67
        or not value.startswith("m1:")
        or any(character not in "0123456789abcdef" for character in value[3:])
    ):
        raise ValueError("memo_version is invalid")
    return value


def normalize_notebook_payload(value: object) -> tuple[str, int | None, dict[str, Any]]:
    payload = _object(value, {"analyte", "profile_id", "record"}, "notebook")
    missing = {"analyte", "profile_id", "record"} - set(payload)
    if missing:
        raise ValueError("notebook requires analyte, profile_id, and record")
    return (
        _identifier(payload["analyte"], "analyte"),
        _optional_profile_id(payload["profile_id"]),
        validate_notebook_record(payload["record"]),
    )


def _profile_for_notebook(
    db: Session,
    company_id: int,
    analyte: str,
    profile_id: int | None,
) -> NotebookProfile | None:
    if profile_id is None:
        return None
    profile = db.get(NotebookProfile, profile_id)
    if (
        profile is None
        or profile.company_id != company_id
        or profile.analyte != analyte
    ):
        raise ValueError("profile does not belong to this company and analyte")
    return profile


def append_batch_notebook(
    db: Session,
    batch: Batch,
    payload: object,
) -> NotebookRevision:
    """Append a validated notebook snapshot inside an existing write transaction."""
    require_write(db, batch.company_id)
    if batch.visibility == "deleted":
        raise ValueError("batch not found")
    analyte, profile_id, record = normalize_notebook_payload(payload)
    _profile_for_notebook(db, batch.company_id, analyte, profile_id)
    revision = NotebookRevision(
        batch_id=batch.id,
        analyte=analyte,
        profile_id=profile_id,
        record=record,
    )
    db.add(revision)
    db.flush()
    return revision


def serialize_revision(revision: NotebookRevision | None) -> dict[str, Any]:
    if revision is None:
        return {"id": None, "analyte": None, "profile_id": None, "record": {}}
    return {
        "id": revision.id,
        "analyte": revision.analyte,
        "profile_id": revision.profile_id,
        "record": revision.record,
    }


def _latest_batch_revision(
    db: Session, batch_id: int
) -> NotebookRevision | None:
    return db.scalar(
        select(NotebookRevision)
        .where(NotebookRevision.batch_id == batch_id)
        .order_by(NotebookRevision.id.desc())
        .limit(1)
    )


def _serialize_batch_notebook(
    batch: Batch, revision: NotebookRevision | None
) -> dict[str, Any]:
    notebook_version = revision.id if revision is not None else None
    return {
        **serialize_revision(revision),
        "notebook_version": notebook_version,
        "memo": batch.memo,
        "memo_version": _memo_version(batch),
        "memo_limit": max(BATCH_MEMO_LIMIT, len(batch.memo)),
    }


def _record_without_legacy_notes(record: dict[str, Any]) -> dict[str, Any]:
    return {**record, "notes": ""}


def get_batch_notebook(db: Session, batch_id: int) -> dict[str, Any]:
    batch_id = _positive_id(batch_id, "batch_id")
    batch = db.get(Batch, batch_id)
    if batch is None or batch.visibility == "deleted":
        raise ValueError("batch not found")
    return _serialize_batch_notebook(
        batch, _latest_batch_revision(db, batch_id)
    )


def save_batch_notebook(batch_id: int, payload: object) -> dict[str, Any]:
    batch_id = _positive_id(batch_id, "batch_id")
    with write_session() as db:
        batch = db.get(Batch, batch_id)
        if batch is None or batch.visibility == "deleted":
            raise ValueError("batch not found")
        require_write(db, batch.company_id)
        combined = _object(
            payload,
            {
                "analyte",
                "profile_id",
                "record",
                "memo",
                "notebook_version",
                "memo_version",
            },
            "notebook",
        )
        if {"notebook_version", "memo_version"} - set(combined):
            raise ValueError(
                "notebook requires notebook_version and memo_version"
            )
        notebook_keys = {"analyte", "profile_id", "record"}
        supplied_notebook_keys = notebook_keys & set(combined)
        if supplied_notebook_keys and supplied_notebook_keys != notebook_keys:
            raise ValueError("notebook requires analyte, profile_id, and record")
        if not supplied_notebook_keys and "memo" not in combined:
            raise ValueError("notebook requires notebook fields or memo")
        expected_notebook_version = _optional_notebook_version(
            combined["notebook_version"]
        )
        expected_memo_version = _submitted_memo_version(
            combined["memo_version"]
        )
        revision = _latest_batch_revision(db, batch.id)
        current_notebook_version = revision.id if revision is not None else None
        if (
            expected_notebook_version != current_notebook_version
            or not hmac.compare_digest(
                expected_memo_version, _memo_version(batch)
            )
        ):
            raise NotebookEditConflict(
                "다른 편집에서 연구노트 또는 배치 메모가 먼저 변경되었습니다."
            )
        if "memo" in combined:
            batch.memo = validate_batch_memo(combined["memo"], batch.memo)
        if supplied_notebook_keys:
            revision = append_batch_notebook(
                db,
                batch,
                {key: combined[key] for key in notebook_keys},
            )
        return _serialize_batch_notebook(batch, revision)


def get_company_notebook(
    db: Session,
    company_id: int,
    analyte_value: object,
) -> dict[str, Any]:
    analyte = _identifier(analyte_value, "analyte")
    profiles = db.scalars(
        select(NotebookProfile)
        .where(
            NotebookProfile.company_id == company_id,
            NotebookProfile.analyte == analyte,
        )
        .order_by(
            NotebookProfile.name,
            NotebookProfile.revision.desc(),
            NotebookProfile.id.desc(),
        )
    ).all()
    latest_profiles: dict[str, NotebookProfile] = {}
    for profile in profiles:
        latest_profiles.setdefault(profile.name, profile)

    visible_states = ("public", "hidden") if can_write(db, company_id) else ("public",)
    prior = aliased(NotebookRevision)
    current_revision_id = (
        select(func.max(prior.id))
        .where(prior.batch_id == NotebookRevision.batch_id)
        .correlate(NotebookRevision)
        .scalar_subquery()
    )
    recent = db.scalar(
        select(NotebookRevision)
        .join(Batch, Batch.id == NotebookRevision.batch_id)
        .where(
            Batch.company_id == company_id,
            Batch.visibility.in_(visible_states),
            NotebookRevision.id == current_revision_id,
            NotebookRevision.analyte == analyte,
        )
        .order_by(NotebookRevision.id.desc())
        .limit(1)
    )
    return {
        "profiles": [
            {
                "id": profile.id,
                "name": profile.name,
                "revision": profile.revision,
                "record": _record_without_legacy_notes(profile.record),
            }
            for profile in latest_profiles.values()
        ],
        "recent": _record_without_legacy_notes(recent.record) if recent is not None else None,
    }


def save_notebook_profile(company_id: int, payload_value: object) -> dict[str, Any]:
    company_id = _positive_id(company_id, "company_id")
    payload = _object(
        payload_value, {"analyte", "name", "record"}, "profile"
    )
    if {"analyte", "name", "record"} - set(payload):
        raise ValueError("profile requires analyte, name, and record")
    analyte = _identifier(payload["analyte"], "analyte")
    name = _identifier(payload["name"], "profile name")
    record = validate_notebook_record(payload["record"])

    with write_session() as db:
        require_write(db, company_id)
        latest_revision = db.scalar(
            select(NotebookProfile.revision)
            .where(
                NotebookProfile.company_id == company_id,
                NotebookProfile.analyte == analyte,
                NotebookProfile.name == name,
            )
            .order_by(NotebookProfile.revision.desc())
            .limit(1)
        )
        profile = NotebookProfile(
            company_id=company_id,
            analyte=analyte,
            name=name,
            revision=(latest_revision or 0) + 1,
            record=record,
        )
        db.add(profile)
        db.flush()
        return {
            "id": profile.id,
            "name": profile.name,
            "revision": profile.revision,
            "record": profile.record,
        }


def classify_notebook_batches(
    company_id: int, payload_value: object
) -> list[dict[str, Any]]:
    company_id = _positive_id(company_id, "company_id")
    payload = _object(payload_value, {"batch_ids", "analyte"}, "classification")
    if {"batch_ids", "analyte"} - set(payload):
        raise ValueError("classification requires batch_ids and analyte")
    analyte = _identifier(payload["analyte"], "analyte")
    batch_ids_value = payload["batch_ids"]
    if not isinstance(batch_ids_value, list) or not batch_ids_value:
        raise ValueError("batch_ids must be a non-empty array")
    max_batches = int(current_app.config.get("MAX_BATCH_ITEMS", 500))
    if len(batch_ids_value) > max_batches:
        raise ValueError(f"batch_ids may contain at most {max_batches} entries")
    batch_ids = [_positive_id(value, "batch_ids[]") for value in batch_ids_value]
    if len(set(batch_ids)) != len(batch_ids):
        raise ValueError("batch_ids must be unique")

    with write_session() as db:
        require_write(db, company_id)
        batches: list[Batch] = []
        previous_revisions: list[NotebookRevision | None] = []
        for batch_id in batch_ids:
            batch = db.get(Batch, batch_id)
            if (
                batch is None
                or batch.company_id != company_id
                or batch.visibility == "deleted"
            ):
                raise ValueError("batch does not belong to the company")
            batches.append(batch)
            previous_revisions.append(
                db.scalar(
                    select(NotebookRevision)
                    .where(NotebookRevision.batch_id == batch_id)
                    .order_by(NotebookRevision.id.desc())
                    .limit(1)
                )
            )

        results: list[dict[str, Any]] = []
        for batch, previous in zip(batches, previous_revisions, strict=True):
            profile_id = previous.profile_id if previous is not None else None
            if profile_id is not None:
                profile = db.get(NotebookProfile, profile_id)
                if (
                    profile is None
                    or profile.company_id != company_id
                    or profile.analyte != analyte
                ):
                    profile_id = None
            revision = NotebookRevision(
                batch_id=batch.id,
                analyte=analyte,
                profile_id=profile_id,
                record=(
                    _record_without_legacy_notes(previous.record)
                    if previous is not None
                    else validate_notebook_record({})
                ),
            )
            db.add(revision)
            db.flush()
            results.append(serialize_revision(revision))
        return results
