from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Mapping, Sequence
from datetime import datetime
from math import isfinite
from types import SimpleNamespace
from typing import Any

from flask import current_app
from sqlalchemy import and_, exists, func, select, type_coerce
from sqlalchemy.orm import Session

from .auth import can_write, require_write
from .comparison import (
    COMPARISON_CONTRACT_VERSION,
    select_comparison_share_targets,
)
from .db import write_session
from .models import (
    AnalysisRun,
    Batch,
    BatchItem,
    BatchManifest,
    BatchManifestSlot,
    BatchSlotAttempt,
    BatchReview,
    BasisRevision,
    Company,
    ExperimentalIndex,
    NotebookRevision,
    SharedCopy,
    SharedEvent,
    SourceLog,
    utc_now,
)
from .notebook import serialize_revision

_UNSETTLED_STATUSES = {"reserved", "pending", "running"}
_MAX_REASON_LENGTH = 4000
_MAX_ANALYTE_LENGTH = 120
_SHARED_SNAPSHOT_VERSION = 2
SHARED_FROZEN_VALUE_NOTICE = (
    "공동 사본은 기존 전체 배치 검토에서 승인된 당시 실행값"
    "(실효 α·γ·λ와 계산법 판본 포함)을 동결하며, "
    "이후 현재 비교값으로 바뀌지 않습니다."
)


class SharedRegistrationConflict(ValueError):
    def __init__(self, preview: dict[str, Any]):
        super().__init__(
            "선택한 공동 자료를 등록할 수 없습니다. "
            "배치별 사유를 확인하세요."
        )
        self.preview = preview


def shared_visible_predicate():
    """Return the fail-closed visibility predicate for shared-copy reads."""
    visible_parent = exists(
        select(Batch.id).where(
            Batch.id == SharedCopy.batch_id,
            Batch.company_id == SharedCopy.company_id,
            Batch.visibility == "public",
        )
    )
    return SharedCopy.active.is_(True) & visible_parent


def _positive_id(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{label} must be a positive integer")
    if value <= 0 or value > (1 << 63) - 1:
        raise ValueError(f"{label} must be a positive integer")
    return value


def _object(value: object, allowed: set[str], label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be an object")
    if set(value) - allowed:
        raise ValueError(f"{label} contains unsupported fields")
    return value


def _reason(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("reason must be text")
    result = value.strip()
    if not result:
        raise ValueError("reason is required")
    if len(result) > _MAX_REASON_LENGTH:
        raise ValueError(f"reason must be at most {_MAX_REASON_LENGTH} characters")
    if any(
        (ord(character) < 32 and character not in "\t\n\r")
        or ord(character) in {0xFFFE, 0xFFFF}
        or 0xD800 <= ord(character) <= 0xDFFF
        for character in result
    ):
        raise ValueError("reason contains unsupported characters")
    return result


def _active_work(db: Session, batch_id: int) -> bool:
    item_id = db.scalar(
        select(BatchItem.id)
        .where(
            BatchItem.batch_id == batch_id,
            BatchItem.status.in_(_UNSETTLED_STATUSES),
        )
        .limit(1)
    )
    if item_id is not None:
        return True
    run_id = db.scalar(
        select(AnalysisRun.id)
        .join(SourceLog, SourceLog.id == AnalysisRun.source_id)
        .where(
            SourceLog.batch_id == batch_id,
            AnalysisRun.status.in_(_UNSETTLED_STATUSES),
        )
        .limit(1)
    )
    return run_id is not None


def _latest_notebook(db: Session, batch_id: int) -> NotebookRevision | None:
    return db.scalar(
        select(NotebookRevision)
        .where(NotebookRevision.batch_id == batch_id)
        .order_by(NotebookRevision.id.desc())
        .limit(1)
    )


def _batch_items(db: Session, batch_id: int) -> list[BatchItem]:
    return list(
        db.scalars(
            select(BatchItem)
            .where(BatchItem.batch_id == batch_id)
            .order_by(BatchItem.id)
        ).all()
    )


def _source_metadata(db: Session, source_id: int | None) -> Any | None:
    if source_id is None:
        return None
    row = db.execute(
        select(
            SourceLog.id,
            SourceLog.company_id,
            SourceLog.batch_id,
            SourceLog.filename,
            SourceLog.sha256,
            SourceLog.serial,
            SourceLog.channel,
            SourceLog.observed_start,
            SourceLog.concentration,
        ).where(SourceLog.id == source_id)
    ).mappings().one_or_none()
    return SimpleNamespace(**row) if row is not None else None


def _slot_attempt_identities(
    db: Session,
    batch: Batch,
    items: list[BatchItem],
) -> dict[int, dict[str, int]]:
    rows = db.execute(
        select(
            BatchManifestSlot.id.label("slot_id"),
            BatchManifestSlot.batch_item_id,
            BatchManifestSlot.current_attempt_id,
            BatchSlotAttempt.generation.label("attempt_generation"),
        )
        .outerjoin(
            BatchSlotAttempt,
            and_(
                BatchSlotAttempt.id
                == BatchManifestSlot.current_attempt_id,
                BatchSlotAttempt.slot_id == BatchManifestSlot.id,
            ),
        )
        .where(BatchManifestSlot.batch_id == batch.id)
        .order_by(BatchManifestSlot.id)
    ).mappings()
    identities: dict[int, dict[str, int]] = {}
    for row in rows:
        attempt_id = row["current_attempt_id"]
        generation = row["attempt_generation"]
        if attempt_id is None or generation is None:
            raise ValueError("batch slot attempt provenance is invalid")
        identities[row["batch_item_id"]] = {
            "slot_id": row["slot_id"],
            "attempt_id": attempt_id,
            "attempt_generation": generation,
        }

    manifest = db.get(BatchManifest, batch.id)
    item_ids = {item.id for item in items}
    if manifest is not None and (
        manifest.company_id != batch.company_id
        or set(identities) != item_ids
    ):
        raise ValueError("batch slot attempt provenance is invalid")
    if manifest is None and identities:
        raise ValueError("batch slot attempt provenance is invalid")
    return identities


def _manifest_item(
    db: Session,
    batch: Batch,
    item: BatchItem,
    excluded: dict[int, str],
    slot_attempt: Mapping[str, int] | None,
) -> dict[str, Any]:
    source = _source_metadata(db, item.source_id)
    run = db.get(AnalysisRun, item.run_id) if item.run_id is not None else None
    if source is not None and (
        source.company_id != batch.company_id or source.batch_id != batch.id
    ):
        raise ValueError("batch item provenance is invalid")
    if run is not None and (
        run.company_id != batch.company_id
        or source is None
        or run.source_id != source.id
    ):
        raise ValueError("batch item provenance is invalid")

    successful = item.status == "succeeded"
    if successful and (
        source is None
        or run is None
        or run.status != "succeeded"
        or run.result is None
    ):
        raise ValueError("batch item provenance is invalid")

    if successful:
        reason = excluded.get(item.id)
        approved = reason is None
    else:
        approved = False
        reason = item.error or (run.error if run is not None else None) or "analysis failed"

    manifest_item = {
        "item_id": item.id,
        "source_id": item.source_id,
        "run_id": item.run_id,
        "filename": item.filename,
        "status": item.status,
        "source_filename": source.filename if source is not None else None,
        "source_sha256": source.sha256 if source is not None else None,
        "source_concentration": source.concentration if source is not None else None,
        "run_status": run.status if run is not None else None,
        "run_concentration": run.concentration if run is not None else None,
        "approved": approved,
        "reason": reason,
    }
    if slot_attempt is not None:
        manifest_item.update(slot_attempt)
    if approved:
        manifest_item["shared_snapshot"] = _approved_result_snapshot(
            db, batch, item, source, run
        )
    return manifest_item


def _manifest_items(
    db: Session,
    batch: Batch,
    items: list[BatchItem],
    excluded: dict[int, str],
) -> list[dict[str, Any]]:
    slot_attempts = _slot_attempt_identities(db, batch, items)
    return [
        _manifest_item(
            db,
            batch,
            item,
            excluded,
            slot_attempts.get(item.id),
        )
        for item in items
    ]


def _manifest(
    db: Session,
    batch: Batch,
    excluded: dict[int, str],
    *,
    settled_validated: bool = False,
) -> dict[str, Any]:
    notebook = _latest_notebook(db, batch.id)
    if notebook is None or notebook.analyte is None or not notebook.analyte.strip():
        raise ValueError("batch notebook must be categorized before review")
    if not settled_validated and _active_work(db, batch.id):
        raise ValueError("batch cannot be reviewed while work is pending or running")

    items = _batch_items(db, batch.id)
    item_ids = {item.id for item in items}
    if set(excluded) - item_ids:
        raise ValueError("excluded item does not belong to the batch")
    manifest_items = _manifest_items(db, batch, items, excluded)
    if not any(item["approved"] for item in manifest_items):
        raise ValueError("review requires at least one successful approved item")
    return {
        "batch_id": batch.id,
        "notebook_revision_id": notebook.id,
        "notebook": serialize_revision(notebook),
        "items": manifest_items,
    }


def _parse_exclusions(payload_value: object) -> tuple[dict[int, str], str]:
    payload = _object(payload_value, {"excluded", "review_token"}, "review")
    token = payload.get("review_token")
    if set(payload) != {"excluded", "review_token"} or not isinstance(payload["excluded"], list) or not isinstance(token, str) or len(token) != 64:
        raise ValueError("review requires an excluded list and current review token")
    maximum = int(current_app.config.get("MAX_BATCH_ITEMS", 500))
    if len(payload["excluded"]) > maximum:
        raise ValueError("too many excluded items")
    excluded: dict[int, str] = {}
    for value in payload["excluded"]:
        entry = _object(value, {"item_id", "reason"}, "excluded item")
        if set(entry) != {"item_id", "reason"}:
            raise ValueError("excluded item requires item_id and reason")
        item_id = _positive_id(entry["item_id"], "item_id")
        if item_id in excluded:
            raise ValueError("excluded item IDs must be unique")
        excluded[item_id] = _reason(entry["reason"])
    return excluded, token


def _review_exclusions(manifest: dict[str, Any]) -> dict[int, str]:
    items = manifest.get("items")
    if not isinstance(items, list):
        raise ValueError("review manifest is invalid")
    excluded: dict[int, str] = {}
    for value in items:
        if not isinstance(value, dict):
            raise ValueError("review manifest is invalid")
        if value.get("status") == "succeeded" and value.get("approved") is False:
            excluded[_positive_id(value.get("item_id"), "item_id")] = _reason(
                value.get("reason")
            )
    return excluded


def review_is_current(
    db: Session,
    batch: Batch,
    review: BatchReview,
    *,
    batch_settled: bool | None = None,
) -> bool:
    if review.batch_id != batch.id:
        return False
    if batch_settled is None:
        batch_settled = not _active_work(db, batch.id)
    if not batch_settled:
        return False
    try:
        expected = _manifest(
            db,
            batch,
            _review_exclusions(review.manifest),
            settled_validated=True,
        )
    except (TypeError, ValueError):
        return False
    return expected == review.manifest


def _review_items(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            key: value.get(key)
            for key in (
                "item_id",
                "source_id",
                "run_id",
                "filename",
                "status",
                "approved",
                "reason",
            )
        }
        for value in manifest.get("items", [])
        if isinstance(value, dict)
    ]


def _review_token(db: Session, batch: Batch) -> str:
    notebook = _latest_notebook(db, batch.id)
    items = _batch_items(db, batch.id)
    data = {
        "batch_id": batch.id,
        "visibility": batch.visibility,
        "notebook_revision_id": notebook.id if notebook else None,
        "review_id": db.scalar(select(func.max(BatchReview.id)).where(BatchReview.batch_id == batch.id)),
        "items": _manifest_items(db, batch, items, {}),
    }
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def _active_shared_copies(db: Session, batch_id: int) -> list[dict[str, Any]]:
    return [
        dict(row)
        for row in db.execute(
            select(
                SharedCopy.id,
                SharedCopy.source_id,
                SharedCopy.run_id,
                func.json_extract(
                    SharedCopy.snapshot, "$.filename"
                ).label("filename"),
            )
            .where(
                SharedCopy.batch_id == batch_id,
                SharedCopy.active.is_(True),
            )
            .order_by(SharedCopy.id)
        ).mappings()
    ]


def review_state(
    db: Session,
    batch: Batch,
    *,
    include_review_token: bool = True,
) -> dict[str, Any]:
    review = db.scalar(
        select(BatchReview)
        .where(BatchReview.batch_id == batch.id)
        .order_by(BatchReview.id.desc())
        .limit(1)
    )
    active_copies = _active_shared_copies(db, batch.id)
    busy = _active_work(db, batch.id)
    shared_state = {
        "active_copy_ids": [row["id"] for row in active_copies],
        "active_copies": active_copies,
        "visibility": batch.visibility,
        "review_token": _review_token(db, batch) if include_review_token else None,
        "busy": busy,
    }
    if review is not None and isinstance(review.manifest, dict):
        current = review_is_current(
            db,
            batch,
            review,
            batch_settled=not busy,
        )
        if current:
            notebook = review.manifest.get("notebook")
            analyte = notebook.get("analyte") if isinstance(notebook, dict) else None
            items = _review_items(review.manifest)
        else:
            notebook = _latest_notebook(db, batch.id)
            analyte = notebook.analyte if notebook is not None else None
            try:
                exclusions = _review_exclusions(review.manifest)
            except (TypeError, ValueError):
                exclusions = {}
            items = _review_items(
                {
                    "items": _manifest_items(
                        db,
                        batch,
                        _batch_items(db, batch.id),
                        exclusions,
                    )
                }
            )
        return {
            "review_id": review.id,
            "analyte": analyte,
            "current": current,
            "items": items,
            **shared_state,
        }

    notebook = _latest_notebook(db, batch.id)
    previews: list[dict[str, Any]] = []
    for item in _batch_items(db, batch.id):
        reason = None if item.status == "succeeded" else item.error or "analysis failed"
        previews.append(
            {
                "item_id": item.id,
                "source_id": item.source_id,
                "run_id": item.run_id,
                "filename": item.filename,
                "status": item.status,
                "approved": False,
                "reason": reason,
            }
        )
    return {
        "review_id": None,
        "analyte": notebook.analyte if notebook is not None else None,
        "current": False,
        "items": previews,
        **shared_state,
    }


_SELECTION_MAPPING_MESSAGES = {
    "selection_result_not_ready": (
        "선택한 비교 자료의 현재 확정 계산이 준비되지 않았습니다."
    ),
    "selection_not_shareable": (
        "선택 자료를 배치 항목·원본·실행에 정확히 연결할 수 없습니다."
    ),
    "selection_provenance_changed": (
        "선택 자료의 배치 항목·원본·실행 연결이 변경되었습니다."
    ),
}


def _registration_reason(code: str, message: str) -> dict[str, str]:
    return {"code": code, "message": message}


def _append_registration_reason(
    reasons: list[dict[str, str]],
    code: str,
    message: str,
) -> None:
    if not any(reason["code"] == code for reason in reasons):
        reasons.append(_registration_reason(code, message))


def _unavailable_review_state(
    db: Session,
    batch: Batch,
) -> dict[str, Any]:
    notebook = _latest_notebook(db, batch.id)
    active_copies = _active_shared_copies(db, batch.id)
    return {
        "review_id": None,
        "analyte": notebook.analyte if notebook is not None else None,
        "current": False,
        "items": [
            {
                "item_id": item.id,
                "source_id": item.source_id,
                "run_id": item.run_id,
                "filename": item.filename,
                "status": item.status,
                "approved": False,
                "reason": item.error,
            }
            for item in _batch_items(db, batch.id)
        ],
        "active_copy_ids": [copy_row["id"] for copy_row in active_copies],
        "active_copies": active_copies,
        "visibility": batch.visibility,
        "review_token": None,
        "busy": _active_work(db, batch.id),
    }


def _comparison_registration_preview(
    db: Session,
    *,
    company_id: int,
    targets: list[dict[str, Any]],
) -> dict[str, Any]:
    grouped: dict[int, list[dict[str, Any]]] = {}
    for target in targets:
        grouped.setdefault(target["batch_id"], []).append(target)

    batches: list[dict[str, Any]] = []
    for batch_id, batch_targets in grouped.items():
        batch = db.get(Batch, batch_id)
        if batch is None or batch.company_id != company_id:
            raise RuntimeError("comparison sharing batch scope is invalid")

        reasons: list[dict[str, str]] = []
        try:
            state = review_state(db, batch, include_review_token=False)
        except (TypeError, ValueError):
            state = _unavailable_review_state(db, batch)
            _append_registration_reason(
                reasons,
                "review_provenance_unavailable",
                "배치 전체 검토의 원본 또는 실행 출처를 확인할 수 없습니다.",
            )

        if batch.visibility != "public":
            _append_registration_reason(
                reasons,
                "batch_not_public",
                "공개 배치만 공동 자료로 등록할 수 있습니다.",
            )
        if state["busy"]:
            _append_registration_reason(
                reasons,
                "batch_busy",
                "분석 또는 재시도가 진행 중입니다. "
                "완료 후 전체 배치를 다시 검토하세요.",
            )
        analyte = state["analyte"]
        if not isinstance(analyte, str) or not analyte.strip():
            _append_registration_reason(
                reasons,
                "notebook_classification_required",
                "배치 노트의 분석 대상을 먼저 분류하세요. "
                "다른 대상을 대신 사용하거나 노트를 자동 생성하지 않습니다.",
            )
        if state["review_id"] is None or not state["current"]:
            _append_registration_reason(
                reasons,
                "current_review_required",
                "현재 배치 전체에 대한 최신 검토와 승인이 필요합니다.",
            )

        targets_by_item: dict[int, dict[str, Any]] = {}
        for target in batch_targets:
            mapping_error = target["mapping_error"]
            if mapping_error is not None:
                _append_registration_reason(
                    reasons,
                    mapping_error,
                    _SELECTION_MAPPING_MESSAGES[mapping_error],
                )
            item_id = target["item_id"]
            if item_id is None:
                continue
            if item_id in targets_by_item:
                _append_registration_reason(
                    reasons,
                    "duplicate_item_selection",
                    "여러 비교 선택이 같은 배치 항목을 가리킵니다.",
                )
                continue
            targets_by_item[item_id] = target

        active_by_source = {
            active_copy["source_id"]: active_copy["id"]
            for active_copy in state["active_copies"]
        }
        items: list[dict[str, Any]] = []
        reviewed_item_ids: set[int] = set()
        for reviewed in state["items"]:
            item_id = reviewed.get("item_id")
            if isinstance(item_id, int):
                reviewed_item_ids.add(item_id)
            target = targets_by_item.get(item_id)
            selected = target is not None
            item_mapping_error = target["mapping_error"] if selected else None
            if selected and item_mapping_error is None and (
                reviewed.get("source_id") != target["source_id"]
                or reviewed.get("run_id") != target["run_id"]
            ):
                item_mapping_error = "selection_provenance_changed"
                _append_registration_reason(
                    reasons,
                    item_mapping_error,
                    _SELECTION_MAPPING_MESSAGES[item_mapping_error],
                )
            review_approved = (
                state["current"] and reviewed.get("approved") is True
            )
            if not selected:
                approval_state = "not_selected"
            elif review_approved:
                approval_state = "approved"
            elif (
                reviewed.get("status") == "succeeded"
                and reviewed.get("approved") is False
                and reviewed.get("reason")
            ):
                approval_state = "review_excluded"
            else:
                approval_state = "not_approved"

            item_reason = None
            active_copy_id = (
                active_by_source.get(target["source_id"])
                if selected
                else active_by_source.get(reviewed.get("source_id"))
            )
            if selected and item_mapping_error is not None:
                item_reason = _registration_reason(
                    item_mapping_error,
                    _SELECTION_MAPPING_MESSAGES[item_mapping_error],
                )
            elif selected and active_copy_id is not None:
                item_reason = _registration_reason(
                    "already_registered",
                    f"활성 공동 사본 #{active_copy_id}이(가) 이미 있습니다.",
                )
            elif selected and approval_state == "review_excluded":
                item_reason = _registration_reason(
                    "review_excluded",
                    "선택 항목이 전체 배치 검토에서 제외되었습니다.",
                )
            elif selected and approval_state != "approved":
                item_reason = _registration_reason(
                    "not_approved",
                    "선택 항목이 최신 전체 배치 검토에서 승인되지 않았습니다.",
                )
            if item_reason is not None:
                _append_registration_reason(
                    reasons,
                    item_reason["code"],
                    item_reason["message"],
                )

            items.append(
                {
                    "item_id": item_id,
                    "source_id": reviewed.get("source_id"),
                    "run_id": reviewed.get("run_id"),
                    "filename": reviewed.get("filename"),
                    "status": reviewed.get("status"),
                    "selected": selected,
                    "approval_state": approval_state,
                    "review_approved": review_approved,
                    "review_reason": reviewed.get("reason"),
                    "active_copy_id": active_copy_id,
                    "registration_allowed": (
                        selected
                        and approval_state == "approved"
                        and item_reason is None
                    ),
                    "reason": item_reason,
                }
            )

        if set(targets_by_item) - reviewed_item_ids:
            _append_registration_reason(
                reasons,
                "selection_not_in_review",
                "선택 항목을 현재 전체 배치 검토에서 찾을 수 없습니다.",
            )

        registration_allowed = not reasons
        if not registration_allowed:
            for item in items:
                if item["selected"]:
                    item["registration_allowed"] = False
        batches.append(
            {
                "batch_id": batch.id,
                "visibility": batch.visibility,
                "review_id": state["review_id"],
                "review_current": state["current"],
                "analyte": analyte,
                "busy": state["busy"],
                "selected_count": len(batch_targets),
                "registration_allowed": registration_allowed,
                "reason": reasons[0] if reasons else None,
                "reasons": reasons,
                "active_copies": state["active_copies"],
                "items": items,
            }
        )

    return {
        "contract_version": COMPARISON_CONTRACT_VERSION,
        "registration_allowed": bool(batches)
        and all(batch["registration_allowed"] for batch in batches),
        "frozen_value_notice": SHARED_FROZEN_VALUE_NOTICE,
        "batches": batches,
    }


def preview_comparison_shared_copies(
    db: Session,
    *,
    company_id: int,
    selections: Sequence[object],
) -> dict[str, Any]:
    company_id = _positive_id(company_id, "company_id")
    if db.get(Company, company_id) is None:
        raise ValueError("company is unavailable")
    if not can_write(db, company_id):
        raise PermissionError("write permission required")
    targets = select_comparison_share_targets(
        db,
        company_id=company_id,
        include_hidden=True,
        selections=selections,
    )
    return _comparison_registration_preview(
        db,
        company_id=company_id,
        targets=targets,
    )


def create_review(batch_id: int, payload_value: object) -> int:
    batch_id = _positive_id(batch_id, "batch_id")
    excluded, token = _parse_exclusions(payload_value)
    with write_session() as db:
        batch = db.get(Batch, batch_id)
        if batch is None or batch.visibility == "deleted":
            raise ValueError("batch is unavailable")
        require_write(db, batch.company_id)
        if token != _review_token(db, batch):
            raise ValueError("batch contents changed; refresh and review again")
        manifest = _manifest(db, batch, excluded)
        review = BatchReview(
            batch_id=batch.id,
            notebook_revision_id=manifest["notebook_revision_id"],
            manifest=manifest,
        )
        db.add(review)
        db.flush()
        return review.id


def _parse_share(payload_value: object) -> tuple[int, list[int]]:
    payload = _object(payload_value, {"review_id", "item_ids"}, "share")
    if set(payload) != {"review_id", "item_ids"}:
        raise ValueError("share requires review_id and item_ids")
    review_id = _positive_id(payload["review_id"], "review_id")
    values = payload["item_ids"]
    if not isinstance(values, list) or not values:
        raise ValueError("item_ids must be a non-empty list")
    maximum = int(current_app.config.get("MAX_BATCH_ITEMS", 500))
    if len(values) > maximum:
        raise ValueError("too many item IDs")
    item_ids = [_positive_id(value, "item_id") for value in values]
    if len(set(item_ids)) != len(item_ids):
        raise ValueError("item IDs must be unique")
    return review_id, item_ids


def _experimental_snapshot(record: ExperimentalIndex | None) -> dict[str, Any]:
    if record is None:
        return {}
    return {
        column.name: copy.deepcopy(getattr(record, column.name))
        for column in ExperimentalIndex.__table__.columns
    }


def _measurement_snapshot(value: object) -> dict[str, str | None]:
    if not isinstance(value, str) or not value.strip():
        return {
            "measurement_time": None,
            "measurement_timezone": None,
            "measurement_time_status": "time_unknown",
        }
    measurement_time = value.strip()
    try:
        parsed = datetime.fromisoformat(measurement_time)
    except ValueError:
        parsed = None
    if (
        parsed is None
        or parsed.utcoffset() is None
        or measurement_time.endswith("-00:00")
    ):
        return {
            "measurement_time": measurement_time,
            "measurement_timezone": None,
            "measurement_time_status": "timezone_unknown",
        }
    offset = parsed.utcoffset()
    if offset is None:
        raise RuntimeError("measurement timezone classification is inconsistent")
    total_seconds = int(offset.total_seconds())
    sign = "+" if total_seconds >= 0 else "-"
    absolute_seconds = abs(total_seconds)
    hours, remainder = divmod(absolute_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    timezone_value = f"{sign}{hours:02d}:{minutes:02d}"
    if seconds:
        timezone_value += f":{seconds:02d}"
    return {
        "measurement_time": measurement_time,
        "measurement_timezone": timezone_value,
        "measurement_time_status": "known",
    }


def _approved_measurement(
    db: Session,
    batch: Batch,
    item: BatchItem,
    source: SourceLog,
    run: AnalysisRun,
) -> tuple[float | None, str | None, BasisRevision | None]:
    manifest = db.get(BatchManifest, batch.id)
    slot = db.scalar(
        select(BatchManifestSlot).where(
            BatchManifestSlot.batch_id == batch.id,
            BatchManifestSlot.batch_item_id == item.id,
        )
    )
    if manifest is not None:
        if (
            manifest.company_id != batch.company_id
            or slot is None
            or slot.current_attempt_id is None
        ):
            raise ValueError("approved item measurement provenance is unavailable")
        attempt = db.get(BatchSlotAttempt, slot.current_attempt_id)
        if (
            attempt is None
            or attempt.slot_id != slot.id
            or attempt.status != "succeeded"
            or attempt.source_id != source.id
            or attempt.run_id != run.id
            or slot.filename != source.filename
            or item.filename != source.filename
            or source.concentration != slot.concentration
            or run.concentration != slot.concentration
        ):
            raise ValueError("approved item measurement provenance is invalid")
        basis = db.get(BasisRevision, manifest.basis_id)
        if basis is None or basis.company_id != batch.company_id:
            raise ValueError("approved item calculation provenance is unavailable")
        return slot.concentration, slot.concentration_unit, basis
    if slot is not None:
        raise ValueError("approved item measurement provenance is invalid")
    # Before manifest-backed batches, the concentration contract was fixed to pg/mL.
    return run.concentration, "pg/mL", None


def _approved_result_snapshot(
    db: Session,
    batch: Batch,
    item: BatchItem,
    source: SourceLog,
    run: AnalysisRun,
) -> dict[str, Any]:
    concentration, unit, basis = _approved_measurement(
        db, batch, item, source, run
    )
    if basis is not None:
        experimental = db.get(
            ExperimentalIndex, (run.id, basis.method_version)
        )
    else:
        experimental_rows = list(
            db.scalars(
                select(ExperimentalIndex).where(ExperimentalIndex.run_id == run.id)
            ).all()
        )
        experimental = experimental_rows[0] if len(experimental_rows) == 1 else None
    if basis is not None and experimental is None:
        raise ValueError("approved result calculation provenance is unavailable")
    if basis is not None and experimental is not None and (
        experimental.method_version != basis.method_version
        or experimental.gamma != basis.gamma
        or experimental.soft_lambda != basis.soft_lambda
    ):
        raise ValueError("approved result calculation provenance is invalid")
    return {
        "shared_snapshot_version": _SHARED_SNAPSHOT_VERSION,
        "filename": source.filename,
        "serial": source.serial,
        "channel": source.channel,
        "concentration": concentration,
        "unit": unit,
        "result": copy.deepcopy(run.result),
        "repairs": copy.deepcopy(run.repairs),
        "alpha": run.alpha,
        "alpha_mode": run.alpha_mode,
        "revision_id": run.revision_id,
        "version": run.version,
        "experimental": _experimental_snapshot(experimental),
        "gamma": experimental.gamma if experimental is not None else None,
        "soft_lambda": experimental.soft_lambda if experimental is not None else None,
        "method_version": experimental.method_version if experimental is not None else None,
        "basis_id": basis.id if basis is not None else None,
        **_measurement_snapshot(source.observed_start),
    }


def _validated_review_selection(
    db: Session,
    batch: Batch,
    review_id: int,
    item_ids: list[int],
    *,
    review_state_validated: bool = False,
) -> tuple[BatchReview, list[dict[str, Any]]]:
    if not review_state_validated:
        if batch.visibility != "public":
            raise ValueError("batch is unavailable for sharing")
        if _active_work(db, batch.id):
            raise ValueError(
                "batch cannot be shared while work is pending or running"
            )
    review = db.get(BatchReview, review_id)
    if review is None or review.batch_id != batch.id:
        raise ValueError("review is unavailable")
    if not isinstance(review.manifest, dict):
        raise ValueError("review is stale")
    if not review_state_validated:
        latest_review_id = db.scalar(
            select(BatchReview.id)
            .where(BatchReview.batch_id == batch.id)
            .order_by(BatchReview.id.desc())
            .limit(1)
        )
        if latest_review_id != review.id or not review_is_current(
            db,
            batch,
            review,
            batch_settled=True,
        ):
            raise ValueError("review is stale")

    manifest_items = {
        item.get("item_id"): item
        for item in review.manifest.get("items", [])
        if isinstance(item, dict)
    }
    selected: list[dict[str, Any]] = []
    for item_id in item_ids:
        item = manifest_items.get(item_id)
        if item is None or item.get("approved") is not True:
            raise ValueError("only approved review items may be shared")
        selected.append(item)

    source_ids = [item["source_id"] for item in selected]
    if any(source_id is None for source_id in source_ids):
        raise ValueError("approved item provenance is invalid")
    if len(set(source_ids)) != len(source_ids):
        raise ValueError("approved items must reference unique sources")
    if not review_state_validated:
        existing = db.scalar(
            select(SharedCopy.id)
            .where(
                SharedCopy.company_id == batch.company_id,
                SharedCopy.source_id.in_(source_ids),
                SharedCopy.active.is_(True),
            )
            .limit(1)
        )
        if existing is not None:
            raise ValueError("an active shared copy already exists")
    return review, selected


def _add_shared_copies(
    db: Session,
    batch: Batch,
    review: BatchReview,
    selected: list[dict[str, Any]],
) -> list[tuple[dict[str, Any], SharedCopy]]:
    company = db.get(Company, batch.company_id)
    notebook = db.get(NotebookRevision, review.notebook_revision_id)
    frozen_notebook = review.manifest.get("notebook")
    if company is None or notebook is None or not isinstance(frozen_notebook, dict):
        raise ValueError("review provenance is unavailable")
    registered_at = utc_now()
    copies: list[tuple[dict[str, Any], SharedCopy]] = []
    for frozen in selected:
        source = db.get(SourceLog, frozen["source_id"])
        run = db.get(AnalysisRun, frozen["run_id"])
        approved_snapshot = frozen.get("shared_snapshot")
        if (
            source is None
            or run is None
            or not isinstance(approved_snapshot, dict)
        ):
            raise ValueError("approved item provenance is unavailable")
        raw_bytes = bytes(source.raw_bytes)
        if hashlib.sha256(raw_bytes).hexdigest() != source.sha256:
            raise ValueError("source data integrity check failed")
        notebook_snapshot = copy.deepcopy(frozen_notebook)
        notebook_record = notebook_snapshot.get("record")
        if isinstance(notebook_record, dict):
            notebook_record.pop("notes", None)
        snapshot = {
            "company_name": company.name,
            "batch_id": batch.id,
            "source_id": source.id,
            "run_id": run.id,
            **copy.deepcopy(approved_snapshot),
            "notebook": notebook_snapshot,
            "batch_memo": batch.memo,
            "registered_at": registered_at,
        }
        shared_copy = SharedCopy(
            company_id=batch.company_id,
            batch_id=batch.id,
            source_id=source.id,
            run_id=run.id,
            review_id=review.id,
            analyte=notebook.analyte,
            raw_bytes=raw_bytes,
            sha256=source.sha256,
            snapshot=snapshot,
            active=True,
            created_at=registered_at,
        )
        db.add(shared_copy)
        copies.append((frozen, shared_copy))
    db.flush()
    for _frozen, shared_copy in copies:
        db.add(
            SharedEvent(
                copy_id=shared_copy.id,
                action="registered",
                actor=company.name,
                reason=None,
            )
        )
    return copies


def register_shared_copies(batch_id: int, payload_value: object) -> list[int]:
    batch_id = _positive_id(batch_id, "batch_id")
    review_id, item_ids = _parse_share(payload_value)
    with write_session() as db:
        batch = db.get(Batch, batch_id)
        if batch is None or batch.visibility != "public":
            raise ValueError("batch is unavailable for sharing")
        require_write(db, batch.company_id)
        review, selected = _validated_review_selection(
            db, batch, review_id, item_ids
        )
        copies = _add_shared_copies(db, batch, review, selected)
        return [shared_copy.id for _frozen, shared_copy in copies]


def _block_registration_preview(
    preview: dict[str, Any],
    batch_id: int,
    code: str,
    message: str,
) -> dict[str, Any]:
    blocked = copy.deepcopy(preview)
    for batch in blocked["batches"]:
        if batch["batch_id"] != batch_id:
            continue
        _append_registration_reason(batch["reasons"], code, message)
        batch["reason"] = batch["reasons"][0]
        batch["registration_allowed"] = False
        for item in batch["items"]:
            if item["selected"]:
                item["registration_allowed"] = False
        break
    blocked["registration_allowed"] = False
    return blocked


def register_comparison_shared_copies(
    *,
    company_id: int,
    selections: Sequence[object],
) -> dict[str, Any]:
    company_id = _positive_id(company_id, "company_id")
    with write_session() as db:
        if db.get(Company, company_id) is None:
            raise ValueError("company is unavailable")
        if not can_write(db, company_id):
            raise PermissionError("write permission required")
        targets = select_comparison_share_targets(
            db,
            company_id=company_id,
            include_hidden=True,
            selections=selections,
        )
        preview = _comparison_registration_preview(
            db,
            company_id=company_id,
            targets=targets,
        )
        if not preview["registration_allowed"]:
            raise SharedRegistrationConflict(preview)

        registered: list[dict[str, int]] = []
        for batch_state in preview["batches"]:
            batch = db.get(Batch, batch_state["batch_id"])
            if batch is None or batch.company_id != company_id:
                raise RuntimeError("comparison sharing batch scope is invalid")
            item_ids = [
                item["item_id"]
                for item in batch_state["items"]
                if item["selected"]
            ]
            try:
                review, selected = _validated_review_selection(
                    db,
                    batch,
                    batch_state["review_id"],
                    item_ids,
                    review_state_validated=True,
                )
                copies = _add_shared_copies(db, batch, review, selected)
            except ValueError as exc:
                blocked = _block_registration_preview(
                    preview,
                    batch.id,
                    "registration_provenance_unavailable",
                    "최종 등록 시 배치의 검토·원본·실행 출처를 "
                    "다시 확인할 수 없습니다.",
                )
                raise SharedRegistrationConflict(blocked) from exc
            for frozen, shared_copy in copies:
                registered.append(
                    {
                        "copy_id": shared_copy.id,
                        "batch_id": batch.id,
                        "item_id": frozen["item_id"],
                        "source_id": shared_copy.source_id,
                        "run_id": shared_copy.run_id,
                    }
                )
        return {
            "copy_ids": [copy_row["copy_id"] for copy_row in registered],
            "copies": registered,
            "frozen_value_notice": SHARED_FROZEN_VALUE_NOTICE,
        }


def withdraw_shared_copy(copy_id: int, payload_value: object) -> None:
    copy_id = _positive_id(copy_id, "copy_id")
    payload = _object(payload_value, {"reason"}, "withdrawal")
    if set(payload) != {"reason"}:
        raise ValueError("withdrawal requires reason")
    reason = _reason(payload["reason"])
    with write_session() as db:
        shared_copy = db.get(SharedCopy, copy_id)
        if shared_copy is None:
            raise ValueError("shared copy is unavailable")
        require_write(db, shared_copy.company_id)
        if not shared_copy.active:
            raise ValueError("shared copy is unavailable")
        company = db.get(Company, shared_copy.company_id)
        if company is None:
            raise ValueError("shared copy is unavailable")
        shared_copy.active = False
        db.add(
            SharedEvent(
                copy_id=shared_copy.id,
                action="withdrawn",
                actor=company.name,
                reason=reason,
            )
        )


def _analyte_filter(value: object) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ValueError("analyte must be text")
    result = value.strip()
    if not result or len(result) > _MAX_ANALYTE_LENGTH:
        raise ValueError("analyte is invalid")
    if any(ord(character) < 32 or ord(character) == 127 for character in result):
        raise ValueError("analyte is invalid")
    return result


def _concentration_filter(value: object) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError("concentration must be a finite number")
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("concentration must be a finite number") from exc
    if not isfinite(result):
        raise ValueError("concentration must be a finite number")
    return result


def _unit_filter(value: object) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ValueError("unit must be text")
    result = value.strip()
    if not result or len(result) > 120:
        raise ValueError("unit is invalid")
    if any(ord(character) < 32 or ord(character) == 127 for character in result):
        raise ValueError("unit is invalid")
    return result


def _company_filter(value: object) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError("company_id must be a positive integer")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("company_id must be a positive integer") from exc
    if str(parsed) != str(value).strip():
        raise ValueError("company_id must be a positive integer")
    return _positive_id(parsed, "company_id")


def _snapshot_value(record: dict[str, Any], key: str) -> Any:
    snapshot = record.get("snapshot")
    return snapshot.get(key) if isinstance(snapshot, dict) else None


def list_shared_records(
    db: Session,
    analyte_value: object,
    concentration_value: object = None,
    unit_value: object = None,
    company_id_value: object = None,
) -> dict[str, Any]:
    analyte = _analyte_filter(analyte_value)
    concentration = _concentration_filter(concentration_value)
    unit = _unit_filter(unit_value)
    company_id = _company_filter(company_id_value)
    if unit is not None and concentration is None:
        raise ValueError("unit requires concentration")
    visible = shared_visible_predicate()
    analytes = list(
        db.scalars(
            select(SharedCopy.analyte)
            .where(visible)
            .distinct()
            .order_by(SharedCopy.analyte)
        ).all()
    )
    summary_snapshot = type_coerce(
        func.json_remove(SharedCopy.snapshot, "$.result.curves"),
        SharedCopy.snapshot.type,
    ).label("snapshot")
    statement = select(
        SharedCopy.id,
        SharedCopy.company_id,
        SharedCopy.batch_id,
        SharedCopy.source_id,
        SharedCopy.run_id,
        SharedCopy.analyte,
        SharedCopy.sha256,
        summary_snapshot,
        SharedCopy.created_at,
    ).where(visible)
    if analyte is not None:
        statement = statement.where(SharedCopy.analyte == analyte)
    analyte_records = [dict(row) for row in db.execute(statement.order_by(SharedCopy.id)).mappings()]
    concentration_options: dict[tuple[float | None, str | None], dict[str, Any]] = {}
    for record in analyte_records:
        value = _snapshot_value(record, "concentration")
        numeric = (
            float(value)
            if not isinstance(value, bool)
            and isinstance(value, (int, float))
            and isfinite(float(value))
            else None
        )
        measurement_unit = _snapshot_value(record, "unit")
        if not isinstance(measurement_unit, str) or not measurement_unit:
            measurement_unit = None
        concentration_options.setdefault(
            (numeric, measurement_unit),
            {"value": numeric, "unit": measurement_unit},
        )

    concentration_records = []
    for record in analyte_records:
        value = _snapshot_value(record, "concentration")
        if concentration is not None and (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not isfinite(float(value))
            or float(value) != concentration
        ):
            continue
        if unit is not None and _snapshot_value(record, "unit") != unit:
            continue
        concentration_records.append(record)

    laboratories: dict[int, str | None] = {}
    for record in concentration_records:
        name = _snapshot_value(record, "company_name")
        laboratories.setdefault(
            record["company_id"],
            name if isinstance(name, str) and name else None,
        )

    rows = [
        record for record in concentration_records
        if company_id is None or record["company_id"] == company_id
    ]
    return {
        "analytes": analytes,
        "concentrations": sorted(
            concentration_options.values(),
            key=lambda option: (
                option["value"] is None,
                option["value"] if option["value"] is not None else 0.0,
                option["unit"] or "",
            ),
        ),
        "laboratories": [
            {"company_id": selected_id, "name": laboratories[selected_id]}
            for selected_id in sorted(
                laboratories,
                key=lambda selected_id: (
                    laboratories[selected_id] or "",
                    selected_id,
                ),
            )
        ],
        "filters": {
            "analyte": analyte,
            "concentration": concentration,
            "unit": unit,
            "company_id": company_id,
        },
        "rows": rows,
    }


def get_shared_snapshot(db: Session, copy_id: int) -> dict[str, Any] | None:
    copy_id = _positive_id(copy_id, "copy_id")
    snapshot = db.scalar(
        select(SharedCopy.snapshot).where(
            SharedCopy.id == copy_id,
            shared_visible_predicate(),
        )
    )
    return copy.deepcopy(snapshot) if isinstance(snapshot, dict) else None


def get_shared_download(db: Session, copy_id: int) -> tuple[bytes, str] | None:
    copy_id = _positive_id(copy_id, "copy_id")
    row = db.execute(
        select(SharedCopy.raw_bytes, SharedCopy.snapshot).where(
            SharedCopy.id == copy_id,
            shared_visible_predicate(),
        )
    ).first()
    if row is None:
        return None
    filename = row.snapshot.get("filename") if isinstance(row.snapshot, dict) else None
    if not isinstance(filename, str) or not filename:
        filename = f"shared-copy-{copy_id}.csv"
    return bytes(row.raw_bytes), filename
