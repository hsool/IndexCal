from __future__ import annotations

import copy
import math
from typing import Any

from flask import abort
from sqlalchemy import select
from sqlalchemy.orm import Session
from werkzeug.exceptions import Forbidden

from .auth import require_operator, require_write
from .db import db_session, write_session
from .models import Company, DerivedResult, RecalculationJob, SettingRevision
from .services import PRODUCER_VERSION
from .validation import (
    current_settings,
    evaluate_member,
    load_members,
    member_identity,
)

_MAX_ITEMS = 100
_MAX_SQLITE_ID = (1 << 63) - 1
_RETRYABLE_STATUSES = {"failed", "interrupted", "pending"}
_ITEM_STATUSES = {"pending", "running", "succeeded", "failed", "interrupted"}


def _positive_id(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= _MAX_SQLITE_ID:
        raise ValueError(f"{label} must be a positive integer")
    return value


def _scope(company_id: int | None, analyte: object) -> tuple[int | None, str]:
    if company_id is not None:
        company_id = _positive_id(company_id, "company_id")
    if not isinstance(analyte, str):
        raise ValueError("analyte must be text")
    analyte = analyte.strip()
    if not analyte or len(analyte) > 120:
        raise ValueError("analyte must be 1 to 120 characters")
    if any(ord(character) < 32 or ord(character) == 127 for character in analyte):
        raise ValueError("analyte contains unsupported characters")
    return company_id, analyte


def _request(value: object) -> tuple[int, list[int]]:
    if not isinstance(value, dict):
        raise ValueError("recalculation request must be an object")
    if set(value) != {"setting_id", "member_ids"}:
        raise ValueError("recalculation request requires setting_id and member_ids")
    setting_id = _positive_id(value["setting_id"], "setting_id")
    raw_ids = value["member_ids"]
    if not isinstance(raw_ids, list) or not raw_ids:
        raise ValueError("member_ids must be a non-empty list")
    if len(raw_ids) > _MAX_ITEMS:
        raise ValueError(f"member_ids must contain at most {_MAX_ITEMS} items")
    member_ids = [_positive_id(member_id, "member_id") for member_id in raw_ids]
    if len(set(member_ids)) != len(member_ids):
        raise ValueError("member_ids must not contain duplicates")
    return setting_id, member_ids


def _authorize(db: Session, company_id: int | None) -> str:
    if company_id is None:
        require_operator(db)
        return "operator"
    require_write(db, company_id)
    company = db.get(Company, company_id)
    if company is None:
        abort(404)
    return f"company:{company_id}"


def _current_setting(
    db: Session, company_id: int | None, analyte: str, setting_id: int
) -> SettingRevision | None:
    setting = db.get(SettingRevision, setting_id)
    if (
        setting is None
        or setting.company_id != company_id
        or setting.analyte != analyte
    ):
        return None
    current = current_settings(db, company_id, analyte).get(setting.metric)
    if current is None or current.id != setting.id:
        return None
    return setting


def _job_in_scope(
    db: Session,
    job: RecalculationJob | None,
    company_id: int | None,
    analyte: str,
) -> SettingRevision | None:
    if job is None:
        return None
    setting = db.get(SettingRevision, job.setting_id)
    if (
        setting is None
        or setting.company_id != company_id
        or setting.analyte != analyte
    ):
        return None
    return setting


def _valid_items(value: object) -> list[dict[str, Any]] | None:
    if not isinstance(value, list) or not 1 <= len(value) <= _MAX_ITEMS:
        return None
    items: list[dict[str, Any]] = []
    member_ids: set[int] = set()
    required = {"member_id", "identity", "status", "error", "derived_id"}
    for raw in value:
        if not isinstance(raw, dict) or set(raw) != required:
            return None
        member_id = raw.get("member_id")
        status = raw.get("status")
        identity = raw.get("identity")
        error = raw.get("error")
        derived_id = raw.get("derived_id")
        if (
            isinstance(member_id, bool)
            or not isinstance(member_id, int)
            or not 1 <= member_id <= _MAX_SQLITE_ID
            or member_id in member_ids
            or not isinstance(identity, dict)
            or status not in _ITEM_STATUSES
            or (error is not None and not isinstance(error, str))
            or (
                derived_id is not None
                and (
                    isinstance(derived_id, bool)
                    or not isinstance(derived_id, int)
                    or not 1 <= derived_id <= _MAX_SQLITE_ID
                )
            )
            or (status == "succeeded" and derived_id is None)
            or (status != "succeeded" and derived_id is not None)
        ):
            return None
        member_ids.add(member_id)
        items.append(dict(raw))
    return items


def _job_status(items: list[dict[str, Any]]) -> str:
    statuses = {item["status"] for item in items}
    if statuses == {"succeeded"}:
        return "succeeded"
    if "running" in statuses:
        return "running"
    if "pending" in statuses:
        return "pending"
    if "interrupted" in statuses:
        return "interrupted"
    return "failed"


def _set_item(
    job: RecalculationJob,
    member_id: int,
    *,
    status: str,
    error: str | None,
    derived_id: int | None,
) -> None:
    items = _valid_items(job.items)
    if items is None:
        raise ValueError("recalculation job items are invalid")
    found = False
    for index, item in enumerate(items):
        if item["member_id"] == member_id:
            items[index] = {
                **item,
                "status": status,
                "error": error,
                "derived_id": derived_id,
            }
            found = True
            break
    if not found:
        raise ValueError("recalculation member was not found")
    job.items = items
    job.status = _job_status(items)


def _interrupt_pending(job: RecalculationJob, message: str) -> None:
    items = _valid_items(job.items)
    if items is None:
        job.status = "interrupted"
        return
    for index, item in enumerate(items):
        if item["status"] in {"pending", "running"}:
            items[index] = {
                **item,
                "status": "interrupted",
                "error": message,
                "derived_id": None,
            }
    job.items = items
    job.status = _job_status(items)


def _member_key(member: dict[str, Any]) -> tuple[str, int]:
    run_id = member.get("run_id")
    copy_id = member.get("copy_id")
    if run_id is not None and copy_id is None:
        return "run_id", _positive_id(run_id, "run_id")
    if copy_id is not None and run_id is not None:
        # Shared snapshots retain their source run ID; the shared-copy ID is the
        # unique member key for a shared-scope derived result.
        return "copy_id", _positive_id(copy_id, "copy_id")
    if copy_id is not None:
        return "copy_id", _positive_id(copy_id, "copy_id")
    raise ValueError("member identity does not identify a stored member")


def _existing_derived(
    db: Session, setting_id: int, member: dict[str, Any]
) -> DerivedResult | None:
    key, value = _member_key(member)
    return db.scalar(
        select(DerivedResult).where(
            DerivedResult.setting_id == setting_id,
            getattr(DerivedResult, key) == value,
        )
    )


def store_derived(
    db: Session,
    setting_id: int,
    run_id: int | None = None,
    copy_id: int | None = None,
    result: dict[str, Any] | None = None,
) -> DerivedResult:
    """Store one successful derived value, reusing an existing success unchanged."""
    setting_id = _positive_id(setting_id, "setting_id")
    if (run_id is None) == (copy_id is None):
        raise ValueError("exactly one of run_id and copy_id is required")
    if run_id is not None:
        run_id = _positive_id(run_id, "run_id")
    if copy_id is not None:
        copy_id = _positive_id(copy_id, "copy_id")
    if db.get(SettingRevision, setting_id) is None:
        raise ValueError("setting was not found")
    if not isinstance(result, dict) or set(result) != {"value", "error", "details"}:
        raise ValueError("result must contain value, error, and details")
    if result["error"] is not None:
        raise ValueError("only successful results can be stored")
    value = result["value"]
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError("successful result value must be a finite number")
    if not isinstance(result["details"], dict):
        raise ValueError("result details must be an object")

    filters = [DerivedResult.setting_id == setting_id]
    filters.append(
        DerivedResult.run_id == run_id
        if run_id is not None
        else DerivedResult.copy_id == copy_id
    )
    existing = db.scalar(select(DerivedResult).where(*filters))
    if existing is not None and existing.error is None:
        return existing
    if existing is not None:
        # Failed calculations are retry state, not immutable derived results.
        db.delete(existing)
        db.flush()

    derived = DerivedResult(
        setting_id=setting_id,
        run_id=run_id,
        copy_id=copy_id,
        value=float(value),
        error=None,
        details=copy.deepcopy(result["details"]),
    )
    db.add(derived)
    db.flush()
    return derived


def _failure_text(error: object) -> str:
    text = str(error).strip()
    return (text or "calculation failed")[:4000]


def _prepare_item(
    company_id: int | None,
    analyte: str,
    job_id: int,
    member_id: int,
) -> tuple[dict[str, Any], str, Any] | None:
    with write_session() as db:
        _authorize(db, company_id)
        job = db.get(RecalculationJob, job_id)
        setting = _job_in_scope(db, job, company_id, analyte)
        if setting is None or job is None:
            raise ValueError("recalculation job was not found")
        current = _current_setting(db, company_id, analyte, setting.id)
        if current is None:
            _interrupt_pending(job, "setting is no longer current")
            return None
        items = _valid_items(job.items)
        if items is None:
            raise ValueError("recalculation job items are invalid")
        item = next((value for value in items if value["member_id"] == member_id), None)
        if item is None or item["status"] != "pending":
            return None
        try:
            member = load_members(db, company_id, analyte, [member_id])[0]
        except ValueError:
            _set_item(
                job,
                member_id,
                status="interrupted",
                error="member is no longer visible",
                derived_id=None,
            )
            return None
        if member_identity(member) != item["identity"]:
            _set_item(
                job,
                member_id,
                status="interrupted",
                error="member identity has changed",
                derived_id=None,
            )
            return None
        existing = _existing_derived(db, setting.id, member)
        if existing is not None and existing.error is None:
            _set_item(
                job,
                member_id,
                status="succeeded",
                error=None,
                derived_id=existing.id,
            )
            return None
        _set_item(job, member_id, status="running", error=None, derived_id=None)
        return member, setting.metric, copy.deepcopy(setting.value)


def _publish_item(
    company_id: int | None,
    analyte: str,
    job_id: int,
    member_id: int,
    result: dict[str, Any],
) -> None:
    with write_session() as db:
        _authorize(db, company_id)
        job = db.get(RecalculationJob, job_id)
        setting = _job_in_scope(db, job, company_id, analyte)
        if setting is None or job is None:
            raise ValueError("recalculation job was not found")
        items = _valid_items(job.items)
        if items is None:
            raise ValueError("recalculation job items are invalid")
        item = next((value for value in items if value["member_id"] == member_id), None)
        if item is None or item["status"] != "running":
            return
        if _current_setting(db, company_id, analyte, setting.id) is None:
            _set_item(
                job,
                member_id,
                status="interrupted",
                error="setting is no longer current",
                derived_id=None,
            )
            return
        try:
            member = load_members(db, company_id, analyte, [member_id])[0]
        except ValueError:
            _set_item(
                job,
                member_id,
                status="interrupted",
                error="member is no longer visible",
                derived_id=None,
            )
            return
        if member_identity(member) != item["identity"]:
            _set_item(
                job,
                member_id,
                status="interrupted",
                error="member identity has changed",
                derived_id=None,
            )
            return
        if result.get("error") is not None:
            _set_item(
                job,
                member_id,
                status="failed",
                error=_failure_text(result.get("error")),
                derived_id=None,
            )
            return
        try:
            key, value = _member_key(member)
            if set(result) != {'value', 'error', 'details'} or not isinstance(result['details'], dict):
                raise ValueError('calculation returned an invalid result')
            result = {**result, 'details': {
                **result['details'],
                'setting_id': setting.id,
                'setting_metric': setting.metric,
                'setting_value': copy.deepcopy(setting.value),
                'actual_value': result['value'],
                'provenance': copy.deepcopy(item['identity']),
                'producer_version': PRODUCER_VERSION,
            }}
            derived = store_derived(
                db,
                setting.id,
                run_id=value if key == "run_id" else None,
                copy_id=value if key == "copy_id" else None,
                result=result,
            )
        except (TypeError, ValueError, OverflowError) as exc:
            _set_item(
                job,
                member_id,
                status="failed",
                error=_failure_text(exc),
                derived_id=None,
            )
            return
        _set_item(
            job,
            member_id,
            status="succeeded",
            error=None,
            derived_id=derived.id,
        )


def _process_job(
    company_id: int | None,
    analyte: str,
    job_id: int,
    member_ids: list[int],
) -> None:
    try:
        for member_id in member_ids:
            prepared = _prepare_item(company_id, analyte, job_id, member_id)
            if prepared is None:
                continue
            member, metric, setting_value = prepared
            try:
                result = evaluate_member(member, metric, setting_value)
                if not isinstance(result, dict):
                    raise ValueError("calculation returned an invalid result")
            except Exception as exc:
                result = {"value": None, "error": _failure_text(exc), "details": {}}
            _publish_item(company_id, analyte, job_id, member_id, result)
    except Forbidden:
        # Internal lifecycle bookkeeping must survive expired/revoked grants;
        # no derived calculation is written on this path.
        with write_session() as db:
            job = db.get(RecalculationJob, job_id)
            if _job_in_scope(db, job, company_id, analyte) is not None:
                _interrupt_pending(job, "authorization changed during recalculation")
        raise


def start_recalculation(
    company_id: int | None, analyte: str, payload: object
) -> dict[str, Any]:
    company_id, analyte = _scope(company_id, analyte)
    setting_id, member_ids = _request(payload)
    with write_session() as db:
        actor = _authorize(db, company_id)
        setting = _current_setting(db, company_id, analyte, setting_id)
        if setting is None:
            raise ValueError("setting is not current for this scope")
        members = load_members(db, company_id, analyte, member_ids)
        items = [
            {
                "member_id": member_id,
                "identity": member_identity(member),
                "status": "pending",
                "error": None,
                "derived_id": None,
            }
            for member_id, member in zip(member_ids, members, strict=True)
        ]
        job = RecalculationJob(
            setting_id=setting.id,
            actor=actor,
            items=items,
            status="pending",
        )
        db.add(job)
        db.flush()
        job_id = job.id
    _process_job(company_id, analyte, job_id, member_ids)
    with db_session() as db:
        result = get_recalculation(db, company_id, analyte, job_id)
    if result is None:
        raise ValueError("recalculation job is no longer visible")
    return result


def retry_recalculation(
    company_id: int | None, analyte: str, job_id: int
) -> dict[str, Any]:
    company_id, analyte = _scope(company_id, analyte)
    job_id = _positive_id(job_id, "job_id")
    with write_session() as db:
        _authorize(db, company_id)
        job = db.get(RecalculationJob, job_id)
        setting = _job_in_scope(db, job, company_id, analyte)
        if setting is None or job is None:
            raise ValueError("recalculation job was not found")
        if _current_setting(db, company_id, analyte, setting.id) is None:
            raise ValueError("job setting is no longer current")
        if job.status in {"pending", "running"}:
            raise ValueError("recalculation job is already in progress")
        items = _valid_items(job.items)
        if items is None:
            raise ValueError("recalculation job items are invalid")
        retry_ids: list[int] = []
        for index, item in enumerate(items):
            if item["status"] not in _RETRYABLE_STATUSES:
                continue
            try:
                member = load_members(db, company_id, analyte, [item["member_id"]])[0]
            except ValueError:
                items[index] = {
                    **item,
                    "status": "interrupted",
                    "error": "member is no longer visible",
                    "derived_id": None,
                }
                continue
            if member_identity(member) != item["identity"]:
                items[index] = {
                    **item,
                    "status": "interrupted",
                    "error": "member identity has changed",
                    "derived_id": None,
                }
                continue
            items[index] = {
                **item,
                "status": "pending",
                "error": None,
                "derived_id": None,
            }
            retry_ids.append(item["member_id"])
        job.items = items
        job.status = _job_status(items)
    _process_job(company_id, analyte, job_id, retry_ids)
    with db_session() as db:
        result = get_recalculation(db, company_id, analyte, job_id)
    if result is None:
        raise ValueError("recalculation job is no longer visible")
    return result


def _serialize_job(job: RecalculationJob, items: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "id": job.id,
        "setting_id": job.setting_id,
        "actor": job.actor,
        "status": job.status,
        "items": copy.deepcopy(items),
        "created_at": job.created_at,
    }


def get_recalculation(
    db: Session, company_id: int | None, analyte: str, job_id: int
) -> dict[str, Any] | None:
    try:
        company_id, analyte = _scope(company_id, analyte)
        job_id = _positive_id(job_id, "job_id")
    except ValueError:
        return None
    job = db.get(RecalculationJob, job_id)
    if _job_in_scope(db, job, company_id, analyte) is None or job is None:
        return None
    items = _valid_items(job.items)
    if items is None or job.status != _job_status(items):
        return None
    try:
        load_members(
            db,
            company_id,
            analyte,
            [item["member_id"] for item in items],
        )
    except ValueError:
        return None
    return _serialize_job(job, items)


def list_recalculations(
    db: Session, company_id: int | None, analyte: str
) -> list[dict[str, Any]]:
    try:
        company_id, analyte = _scope(company_id, analyte)
    except ValueError:
        return []
    scope_filter = (
        SettingRevision.company_id.is_(None)
        if company_id is None
        else SettingRevision.company_id == company_id
    )
    jobs = db.scalars(
        select(RecalculationJob)
        .join(SettingRevision, SettingRevision.id == RecalculationJob.setting_id)
        .where(scope_filter, SettingRevision.analyte == analyte)
        .order_by(RecalculationJob.id.desc())
    ).all()
    visible: list[dict[str, Any]] = []
    for job in jobs:
        serialized = get_recalculation(db, company_id, analyte, job.id)
        if serialized is not None:
            visible.append(serialized)
    return visible


def interrupt_pending_recalculations(db: Session, message: str) -> None:
    """Interrupt legacy recalculations within the caller's transaction."""
    jobs = db.scalars(
        select(RecalculationJob).where(
            RecalculationJob.status.in_(("pending", "running"))
        )
    ).all()
    for job in jobs:
        _interrupt_pending(job, message)


def recover_recalculations() -> None:
    """Mark work left in progress by a stopped process as interrupted."""
    with write_session() as db:
        interrupt_pending_recalculations(
            db, "recalculation was interrupted by restart"
        )
