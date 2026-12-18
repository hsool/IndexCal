from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlencode

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .exports import COMPARISON_COLUMNS
from .models import (
    AnalysisRun,
    BasisRevision,
    BasisWorkItem,
    BasisWorkResult,
    Batch,
    BatchItem,
    BatchManifestSlot,
    BatchSlotAttempt,
    Company,
    CompanyBasisState,
    NotebookRevision,
    SourceLog,
)

COMPARISON_CONTRACT_VERSION = 3
MAX_COMPARISON_SELECTION = 2_000
_MAX_SQLITE_INTEGER = (1 << 63) - 1
UNASSIGNED_ANALYTE_FILTER = "__unassigned__"
COMPARISON_REFRESH_MESSAGE = (
    "선택한 비교 자료가 변경되었습니다. 전체 자료를 새로고침한 뒤 다시 선택하세요."
)
_SELECTION_FIELDS = (
    "contract_version",
    "company_id",
    "batch_id",
    "batch_visibility",
    "basis_id",
    "evidence_kind",
    "evidence_id",
    "representative_generation",
    "attempt_id",
    "result_state",
    "result_key",
    "input_version",
    "projection_key",
)


class ComparisonSelectionChanged(ValueError):
    """A selected comparison row is no longer the exact visible snapshot row."""



def _positive_id(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= _MAX_SQLITE_INTEGER:
        return None
    return value


def _current_evidence(db: Session, work: BasisWorkItem) -> tuple[Any, Any] | None:
    if work.evidence_kind == "slot":
        slot = db.get(BatchManifestSlot, work.slot_id)
        if slot is None or work.evidence_id != slot.id:
            raise RuntimeError("comparison slot evidence is invalid")
        if slot.current_attempt_id != work.attempt_id:
            return None
        attempt = db.get(BatchSlotAttempt, slot.current_attempt_id)
        if (
            attempt is None
            or attempt.slot_id != slot.id
            or attempt.generation != work.representative_generation
            or attempt.source_id != work.source_id
            or attempt.run_id != work.run_id
        ):
            raise RuntimeError("comparison attempt evidence is invalid")
        return slot, attempt
    if work.evidence_kind == "run":
        if (
            work.run_id is None
            or work.evidence_id != work.run_id
            or work.representative_generation != 0
        ):
            return None
        return None, None
    if work.evidence_kind == "legacy_failure":
        if (
            work.batch_item_id is None
            or work.evidence_id != work.batch_item_id
            or work.representative_generation != 0
        ):
            return None
        return None, None
    return None


def _result_state(work: BasisWorkItem, result: BasisWorkResult | None) -> str:
    if work.status == "succeeded":
        if result is None:
            raise RuntimeError("successful comparison work has no immutable result")
        return "ready"
    if result is not None:
        raise RuntimeError("unfinished comparison work has an immutable result")
    if work.status == "terminal":
        return "unavailable"
    return "not_ready"


def _source_projection(db: Session, source_id: int | None) -> Any | None:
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
            SourceLog.observed_end,
            SourceLog.concentration,
        ).where(SourceLog.id == source_id)
    ).mappings().one_or_none()
    return SimpleNamespace(**row) if row is not None else None


def _run_projection(db: Session, run_id: int | None) -> Any | None:
    if run_id is None:
        return None
    row = db.execute(
        select(
            AnalysisRun.id,
            AnalysisRun.source_id,
            AnalysisRun.company_id,
            AnalysisRun.concentration,
            func.coalesce(
                func.json_array_length(AnalysisRun.repairs), 0
            ).label("repair_count"),
        ).where(AnalysisRun.id == run_id)
    ).mappings().one_or_none()
    return SimpleNamespace(**row) if row is not None else None


def _source_and_run(
    db: Session, work: BasisWorkItem
) -> tuple[Any | None, Any | None]:
    # Comparison must not materialize the source BLOB or historical result JSON.
    source = _source_projection(db, work.source_id)
    run = _run_projection(db, work.run_id)
    if work.source_id is not None and source is None:
        raise RuntimeError("comparison source evidence is missing")
    if work.run_id is not None and run is None:
        raise RuntimeError("comparison run evidence is missing")
    if source is not None and (
        source.company_id != work.company_id or source.batch_id != work.batch_id
    ):
        raise RuntimeError("comparison source is outside its immutable evidence scope")
    if run is not None and (
        run.company_id != work.company_id
        or source is None
        or run.source_id != source.id
    ):
        raise RuntimeError("comparison run is outside its immutable evidence scope")
    return source, run


def _batch_item(db: Session, work: BasisWorkItem) -> BatchItem | None:
    if work.batch_item_id is not None:
        item = db.get(BatchItem, work.batch_item_id)
        if item is None or item.batch_id != work.batch_id:
            raise RuntimeError("comparison item is outside its immutable evidence scope")
        return item
    if work.evidence_kind != "run" or work.run_id is None:
        return None
    return db.scalar(
        select(BatchItem).where(
            BatchItem.batch_id == work.batch_id,
            BatchItem.run_id == work.run_id,
        )
    )


def _latest_notebook_revisions(
    db: Session, company_id: int
) -> dict[int, tuple[int, str | None]]:
    latest_ids = (
        select(
            NotebookRevision.batch_id.label("batch_id"),
            func.max(NotebookRevision.id).label("revision_id"),
        )
        .join(Batch, Batch.id == NotebookRevision.batch_id)
        .where(Batch.company_id == company_id)
        .group_by(NotebookRevision.batch_id)
        .subquery()
    )
    rows = db.execute(
        select(
            NotebookRevision.batch_id,
            NotebookRevision.id,
            NotebookRevision.analyte,
        ).join(
            latest_ids,
            latest_ids.c.revision_id == NotebookRevision.id,
        )
    ).all()
    return {
        batch_id: (revision_id, analyte)
        for batch_id, revision_id, analyte in rows
    }


def _selection_contract(
    work: BasisWorkItem,
    batch: Batch,
    result_state: str,
    result: BasisWorkResult | None,
    projection_key: str,
) -> dict[str, Any]:
    return {
        "contract_version": COMPARISON_CONTRACT_VERSION,
        "company_id": work.company_id,
        "batch_id": batch.id,
        "batch_visibility": batch.visibility,
        "basis_id": work.basis_id,
        "evidence_kind": work.evidence_kind,
        "evidence_id": work.evidence_id,
        "representative_generation": work.representative_generation,
        "attempt_id": work.attempt_id,
        "result_state": result_state,
        "result_key": result.result_key if result is not None else None,
        "input_version": result.input_version if result is not None else None,
        "projection_key": projection_key,
    }


def _projection_key(row: Mapping[str, Any]) -> str:
    try:
        canonical = json.dumps(
            {key: row.get(key) for key in COMPARISON_COLUMNS},
            allow_nan=False,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise RuntimeError("comparison export projection is invalid") from exc
    return hashlib.sha256(canonical).hexdigest()


def _payload_parts(result: BasisWorkResult | None) -> tuple[dict[str, Any], dict[str, Any]]:
    if result is None:
        return {}, {}
    if not isinstance(result.payload, dict):
        raise RuntimeError("comparison result payload is invalid")
    calculated = result.payload.get("result")
    experimental = result.payload.get("experimental")
    return (
        copy.deepcopy(calculated) if isinstance(calculated, dict) else {},
        copy.deepcopy(experimental) if isinstance(experimental, dict) else {},
    )


def _comparison_row(
    db: Session,
    *,
    company: Company,
    basis: BasisRevision,
    work: BasisWorkItem,
    batch: Batch,
    slot: BatchManifestSlot | None,
    result: BasisWorkResult | None,
    notebook_revision: tuple[int, str | None] | None,
) -> dict[str, Any]:
    source, run = _source_and_run(db, work)
    item = _batch_item(db, work)
    result_state = _result_state(work, result)
    calculated, experimental = _payload_parts(result)
    payload = result.payload if result is not None else {}
    concentration = slot.concentration if slot is not None else (
        run.concentration if run is not None else None
    )
    concentration_unit = slot.concentration_unit if slot is not None else (
        "pg/mL" if run is not None else None
    )
    filename = slot.filename if slot is not None else (
        source.filename if source is not None else item.filename if item is not None else None
    )
    warnings = calculated.get("warnings")
    if not isinstance(warnings, list):
        warnings = []
    analyte = (
        notebook_revision[1]
        if notebook_revision is not None
        else work.analyte
    )
    row: dict[str, Any] = {
        "comparison_contract_version": COMPARISON_CONTRACT_VERSION,
        "selection_key": f"{work.evidence_kind}:{work.evidence_id}",
        "company": company.name,
        "company_id": company.id,
        "batch_id": batch.id,
        "batch_memo": batch.memo,
        "batch_visibility": batch.visibility,
        "analyte": analyte,
        "calculation_analyte": work.analyte,
        "evidence_kind": work.evidence_kind,
        "evidence_id": work.evidence_id,
        "representative_generation": work.representative_generation,
        "slot_id": work.slot_id,
        "attempt_id": work.attempt_id,
        "item_id": item.id if item is not None else None,
        "source_id": source.id if source is not None else None,
        "run_id": run.id if run is not None else None,
        "filename": filename,
        "sha256": source.sha256 if source is not None else None,
        "serial": source.serial if source is not None else None,
        "channel": source.channel if source is not None else None,
        "observed_start": source.observed_start if source is not None else None,
        "observed_end": source.observed_end if source is not None else None,
        "measurement_time": source.observed_start if source is not None else None,
        "concentration": concentration,
        "concentration_unit": concentration_unit,
        "basis_id": basis.id,
        "basis_revision": basis.revision,
        "result_state": result_state,
        "result_key": result.result_key if result is not None else None,
        "input_version": result.input_version if result is not None else None,
        "unavailable_reason": work.failure_category if result_state != "ready" else None,
        "status": "succeeded" if result_state == "ready" else work.status,
        "error": work.failure_category if result_state != "ready" else None,
        "alpha": payload.get("alpha") if result is not None else None,
        "alpha_mode": payload.get("alpha_mode") if result is not None else None,
        "calibration_revision_id": (
            payload.get("calibration_revision_id") if result is not None else None
        ),
        "gamma": payload.get("gamma") if result is not None else None,
        "soft_lambda": payload.get("soft_lambda") if result is not None else None,
        "method_version": payload.get("method_version") if result is not None else None,
        "warnings": copy.deepcopy(warnings),
        "display_warnings": copy.deepcopy(warnings),
        "quality_flags": "; ".join(str(value) for value in warnings),
        "repair_count": run.repair_count if run is not None else 0,
        "raw_url": f"/logs/{source.id}/download" if source is not None else None,
        "historical_detail_url": (
            f"/runs/{run.id}?view=stored" if run is not None else None
        ),
        "derived_versions": [],
        "uncorrected_t50": None,
        "uncorrected_auc": None,
        "raw_warnings": [],
    }
    for key in (
        "index_original",
        "index_t50",
        "index_auc",
        "t50_test",
        "t50_ref",
        "raw_delta_t50",
        "net_delta_t50",
        "raw_delta_auc",
        "net_delta_auc",
        "k_diff_percent",
        "min_r2",
        "peak_test",
        "peak_ref",
    ):
        row[key] = copy.deepcopy(calculated.get(key))
    for well in ("test", "ref"):
        fit = calculated.get(f"fit_{well}")
        fit = fit if isinstance(fit, dict) else {}
        for key in ("Bottom", "AR", "RSF", "K", "NormRSF", "R2"):
            row[f"{well}_{key}"] = copy.deepcopy(fit.get(key))
    for key in (
        "index_k_adjusted",
        "index_soft_k",
        "soft_k_test",
        "soft_k_ref",
        "soft_min_r2",
    ):
        row[key] = copy.deepcopy(experimental.get(key))
    row["experimental_gamma"] = payload.get("gamma") if result is not None else None
    row["experimental_soft_lambda"] = (
        payload.get("soft_lambda") if result is not None else None
    )
    row["experimental_method_version"] = (
        payload.get("method_version") if result is not None else None
    )
    row["experimental_error"] = copy.deepcopy(experimental.get("error"))
    projection_key = _projection_key(row)
    selection = _selection_contract(
        work, batch, result_state, result, projection_key
    )
    row["selection"] = selection
    row["revision_token"] = projection_key
    row["detail_url"] = (
        f"/companies/{company.id}/comparison/detail?"
        + urlencode(
            {
                "selection": json.dumps(
                    selection,
                    ensure_ascii=False,
                    separators=(",", ":"),
                    sort_keys=True,
                )
            }
        )
        if result_state == "ready"
        else None
    )
    return row


def _period_matches(row: Mapping[str, Any], period_days: int | None) -> bool:
    if period_days is None:
        return True
    value = row.get("observed_start")
    if not isinstance(value, str) or not value:
        return False
    try:
        observed = datetime.fromisoformat(value)
    except ValueError:
        return False
    if observed.tzinfo is None:
        observed = observed.replace(tzinfo=timezone.utc)
    cutoff = datetime.now(timezone.utc).timestamp() - period_days * 86400
    return observed.timestamp() >= cutoff


def _filtered(
    rows: list[dict[str, Any]], filters: Mapping[str, Any] | None
) -> list[dict[str, Any]]:
    if not filters:
        return rows
    batch_id = filters.get("batch_id")
    serial = filters.get("serial")
    channel = filters.get("channel")
    period = filters.get("period")
    analyte = filters.get("analyte")
    period_days = int(period) if period not in (None, "", "all") else None
    return [
        row
        for row in rows
        if (batch_id in (None, "") or row["batch_id"] == int(batch_id))
        and (not serial or row["serial"] == serial)
        and (not channel or row["channel"] == channel)
        and (
            analyte in (None, "")
            or (
                analyte == UNASSIGNED_ANALYTE_FILTER
                and _is_unassigned_analyte(row.get("analyte"))
            )
            or (
                isinstance(analyte, str)
                and analyte.startswith("name:")
                and row.get("analyte") == analyte[5:]
            )
        )
        and _period_matches(row, period_days)
    ]


def _is_unassigned_analyte(value: object) -> bool:
    return not isinstance(value, str) or not value.strip()


def _sort_key(row: Mapping[str, Any]) -> tuple[Any, ...]:
    return (
        row.get("measurement_time") or "",
        row.get("batch_id") or 0,
        row.get("serial") or "",
        row.get("channel") or "",
        row.get("filename") or "",
        row.get("evidence_kind") or "",
        row.get("evidence_id") or 0,
    )


def build_comparison_workspace(
    db: Session,
    *,
    company_id: int,
    include_hidden: bool,
    filters: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build current confirmed comparison rows in the caller's read snapshot."""
    company = db.get(Company, company_id)
    state = db.get(CompanyBasisState, company_id)
    if company is None or state is None:
        raise LookupError("comparison company does not exist")
    basis = db.get(BasisRevision, state.confirmed_basis_id)
    if basis is None or basis.company_id != company_id:
        raise RuntimeError("confirmed comparison basis does not exist")
    workspace: dict[str, Any] = {
        "contract_version": COMPARISON_CONTRACT_VERSION,
        "company_id": company_id,
        "basis": {
            "id": basis.id,
            "revision": basis.revision,
            "gamma": basis.gamma,
            "soft_lambda": basis.soft_lambda,
            "method_version": basis.method_version,
        },
        "comparison_ready": state.comparison_ready == 1,
        "unavailable_reason": (
            None if state.comparison_ready == 1 else "initial_backfill"
        ),
        "selection_fields": list(_SELECTION_FIELDS),
        "selection_limit": MAX_COMPARISON_SELECTION,
        "filter_options": {
            "serials": [],
            "channels": [],
            "analytes": [],
            "has_unassigned_analyte": False,
        },
        "rows": [],
    }
    if state.comparison_ready != 1:
        return workspace

    works = db.scalars(
        select(BasisWorkItem)
        .where(
            BasisWorkItem.company_id == company_id,
            BasisWorkItem.basis_id == basis.id,
            BasisWorkItem.status != "superseded",
        )
        .order_by(BasisWorkItem.id)
    ).all()
    notebook_revisions = _latest_notebook_revisions(db, company_id)
    rows: list[dict[str, Any]] = []
    for work in works:
        # Batch-less legacy evidence has no comparison visibility boundary.
        if work.batch_id is None:
            continue
        current = _current_evidence(db, work)
        if current is None:
            continue
        slot, _attempt = current
        batch = db.get(Batch, work.batch_id)
        if batch is None or batch.company_id != company_id:
            raise RuntimeError("comparison batch is outside its company scope")
        if batch.visibility == "deleted" or (
            batch.visibility == "hidden" and not include_hidden
        ):
            continue
        result = db.get(BasisWorkResult, work.id)
        rows.append(
            _comparison_row(
                db,
                company=company,
                basis=basis,
                work=work,
                batch=batch,
                slot=slot,
                result=result,
                notebook_revision=notebook_revisions.get(batch.id),
            )
        )
    rows.sort(key=_sort_key, reverse=True)
    workspace["filter_options"] = {
        "serials": sorted(
            {row["serial"] for row in rows if row["serial"] is not None}
        ),
        "channels": sorted(
            {row["channel"] for row in rows if row["channel"] is not None}
        ),
        "analytes": sorted(
            {
                row["analyte"]
                for row in rows
                if not _is_unassigned_analyte(row["analyte"])
            }
        ),
        "has_unassigned_analyte": any(
            _is_unassigned_analyte(row["analyte"]) for row in rows
        ),
    }
    workspace["rows"] = _filtered(rows, filters)
    return workspace


def _normalized_selection(value: object) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    try:
        keys = set(value)
    except TypeError:
        return None
    if keys != set(_SELECTION_FIELDS):
        return None
    normalized = {field: value.get(field) for field in _SELECTION_FIELDS}
    if (
        isinstance(normalized["contract_version"], bool)
        or not isinstance(normalized["contract_version"], int)
        or normalized["contract_version"] != COMPARISON_CONTRACT_VERSION
    ):
        return None
    for field in (
        "company_id",
        "batch_id",
        "basis_id",
        "evidence_id",
        "representative_generation",
    ):
        number = normalized[field]
        if field == "representative_generation":
            if isinstance(number, bool) or not isinstance(number, int) or not 0 <= number <= _MAX_SQLITE_INTEGER:
                return None
        elif _positive_id(number) is None:
            return None
    if normalized["attempt_id"] is not None and _positive_id(normalized["attempt_id"]) is None:
        return None
    if (
        not isinstance(normalized["evidence_kind"], str)
        or normalized["evidence_kind"] not in {"slot", "run", "legacy_failure"}
    ):
        return None
    if (
        not isinstance(normalized["batch_visibility"], str)
        or normalized["batch_visibility"] not in {"public", "hidden"}
    ):
        return None
    if (
        not isinstance(normalized["result_state"], str)
        or normalized["result_state"] not in {"ready", "not_ready", "unavailable"}
    ):
        return None
    for field in ("result_key", "input_version", "projection_key"):
        if normalized[field] is not None and not isinstance(normalized[field], str):
            return None
    result_key = normalized["result_key"]
    projection_key = normalized["projection_key"]
    if (
        not isinstance(projection_key, str)
        or len(projection_key) != 64
        or any(character not in "0123456789abcdef" for character in projection_key)
        or (
            result_key is not None
            and (
                len(result_key) != 64
                or any(
                    character not in "0123456789abcdef"
                    for character in result_key
                )
            )
        )
    ):
        return None
    return normalized


def select_comparison_rows(
    db: Session,
    *,
    company_id: int,
    include_hidden: bool,
    selections: Sequence[object],
) -> list[dict[str, Any]]:
    """Verify an entire selection and return its exact current row projection."""
    if (
        isinstance(selections, (str, bytes))
        or not isinstance(selections, Sequence)
        or not 1 <= len(selections) <= MAX_COMPARISON_SELECTION
    ):
        raise ValueError("비교 내보내기 선택을 확인하세요.")
    requested: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()
    for value in selections:
        selection = _normalized_selection(value)
        if selection is None:
            raise ValueError("비교 내보내기 선택을 확인하세요.")
        identity = selection["evidence_kind"], selection["evidence_id"]
        if identity in seen:
            raise ValueError("비교 내보내기 선택을 확인하세요.")
        seen.add(identity)
        requested.append(selection)

    company = db.get(Company, company_id)
    state = db.get(CompanyBasisState, company_id)
    basis = (
        db.get(BasisRevision, state.confirmed_basis_id)
        if state is not None and state.comparison_ready == 1
        else None
    )
    if (
        company is None
        or state is None
        or basis is None
        or basis.company_id != company_id
    ):
        raise ComparisonSelectionChanged(COMPARISON_REFRESH_MESSAGE)

    resolved: list[
        tuple[
            dict[str, Any],
            BasisWorkItem,
            Batch,
            BatchManifestSlot | None,
            BasisWorkResult | None,
        ]
    ] = []
    for selection in requested:
        resolved_row = None
        if (
            selection["company_id"] == company_id
            and selection["basis_id"] == basis.id
        ):
            work = db.scalar(
                select(BasisWorkItem).where(
                    BasisWorkItem.company_id == company_id,
                    BasisWorkItem.basis_id == basis.id,
                    BasisWorkItem.evidence_kind == selection["evidence_kind"],
                    BasisWorkItem.evidence_id == selection["evidence_id"],
                    BasisWorkItem.representative_generation
                    == selection["representative_generation"],
                    BasisWorkItem.status != "superseded",
                )
            )
            if work is not None and work.batch_id is not None:
                current = _current_evidence(db, work)
                if current is not None:
                    batch = db.get(Batch, work.batch_id)
                    if batch is None or batch.company_id != company_id:
                        raise RuntimeError(
                            "comparison batch is outside its company scope"
                        )
                    visible = batch.visibility != "deleted" and (
                        batch.visibility != "hidden" or include_hidden
                    )
                    if visible:
                        slot, _attempt = current
                        resolved_row = (
                            selection,
                            work,
                            batch,
                            slot,
                            db.get(BasisWorkResult, work.id),
                        )
        if resolved_row is None:
            raise ComparisonSelectionChanged(COMPARISON_REFRESH_MESSAGE)
        resolved.append(resolved_row)

    notebook_revisions = _latest_notebook_revisions(db, company_id)
    selected_rows: list[dict[str, Any]] = []
    for selection, work, batch, slot, result in resolved:
        row = _comparison_row(
            db,
            company=company,
            basis=basis,
            work=work,
            batch=batch,
            slot=slot,
            result=result,
            notebook_revision=notebook_revisions.get(batch.id),
        )
        if row["selection"] != selection:
            raise ComparisonSelectionChanged(COMPARISON_REFRESH_MESSAGE)
        selected_rows.append(row)
    return selected_rows


def select_comparison_share_targets(
    db: Session,
    *,
    company_id: int,
    include_hidden: bool,
    selections: Sequence[object],
) -> list[dict[str, Any]]:
    """Resolve exact comparison selections without substituting provenance."""
    rows = select_comparison_rows(
        db,
        company_id=company_id,
        include_hidden=include_hidden,
        selections=selections,
    )
    targets: list[dict[str, Any]] = []
    for row in rows:
        item_id = _positive_id(row.get("item_id"))
        source_id = _positive_id(row.get("source_id"))
        run_id = _positive_id(row.get("run_id"))
        mapping_error = None
        if row["result_state"] != "ready":
            mapping_error = "selection_result_not_ready"
        elif item_id is None or source_id is None or run_id is None:
            mapping_error = "selection_not_shareable"
        else:
            item = db.get(BatchItem, item_id)
            if (
                item is None
                or item.batch_id != row["batch_id"]
                or item.source_id != source_id
                or item.run_id != run_id
            ):
                mapping_error = "selection_provenance_changed"
        targets.append(
            {
                "selection": copy.deepcopy(row["selection"]),
                "batch_id": row["batch_id"],
                "item_id": item_id,
                "source_id": source_id,
                "run_id": run_id,
                "filename": row["filename"],
                "mapping_error": mapping_error,
            }
        )
    return targets


def comparison_detail(
    db: Session,
    *,
    company_id: int,
    include_hidden: bool,
    selection: object,
) -> dict[str, Any]:
    """Return the current payload only after exact confirmed selection validation."""
    rows = select_comparison_rows(
        db,
        company_id=company_id,
        include_hidden=include_hidden,
        selections=[selection],
    )
    row = rows[0]
    if row["result_state"] != "ready":
        raise ComparisonSelectionChanged(COMPARISON_REFRESH_MESSAGE)
    normalized = row["selection"]
    work = db.scalar(
        select(BasisWorkItem).where(
            BasisWorkItem.company_id == company_id,
            BasisWorkItem.basis_id == normalized["basis_id"],
            BasisWorkItem.evidence_kind == normalized["evidence_kind"],
            BasisWorkItem.evidence_id == normalized["evidence_id"],
            BasisWorkItem.representative_generation
            == normalized["representative_generation"],
            BasisWorkItem.status == "succeeded",
        )
    )
    result = db.get(BasisWorkResult, work.id) if work is not None else None
    if result is None or result.result_key != normalized["result_key"]:
        raise ComparisonSelectionChanged(COMPARISON_REFRESH_MESSAGE)
    payload = result.payload
    if not isinstance(payload, dict):
        raise RuntimeError("comparison result payload is invalid")
    return {
        "detail_kind": "current_confirmed",
        "selection": copy.deepcopy(normalized),
        "basis": {
            "id": row["basis_id"],
            "revision": row["basis_revision"],
            "method_version": row["method_version"],
        },
        "filename": row["filename"],
        "analyte": row["analyte"],
        "calculation_analyte": row["calculation_analyte"],
        "revision_token": row["revision_token"],
        "concentration": row["concentration"],
        "concentration_unit": row["concentration_unit"],
        "result": copy.deepcopy(payload.get("result")),
        "experimental": copy.deepcopy(payload.get("experimental")),
        "calculation": {
            "alpha": payload.get("alpha"),
            "alpha_mode": payload.get("alpha_mode"),
            "calibration_revision_id": payload.get(
                "calibration_revision_id"
            ),
            "gamma": payload.get("gamma"),
            "soft_lambda": payload.get("soft_lambda"),
            "method_version": payload.get("method_version"),
            "result_key": result.result_key,
            "input_version": result.input_version,
        },
        "historical_detail_url": row["historical_detail_url"],
        "raw_url": row["raw_url"],
    }
