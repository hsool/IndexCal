from __future__ import annotations

import copy
import hashlib
import json
import math
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from .calc.experimental import (
    DEFAULT_GAMMA,
    DEFAULT_SOFT_LAMBDA,
    METHOD_VERSION,
    k_adjusted_index,
    soft_k_fit,
    wells_from_snapshot,
)
from .calc.indices import _index_from_delta
from .db import db_session, write_session
from .models import (
    ComparisonRecord,
    Company,
    ExperimentalIndex,
    NotebookRevision,
    SettingRevision,
    SharedCopy,
    utc_now,
)
from .notebook import _identifier, serialize_revision
from .scenarios import _load_selected_runs
from .services import PRODUCER_VERSION, shared_copies_for_ids

METRICS = {
    "index_original": "NormRSF",
    "index_k_adjusted": "K-adjusted RSF",
    "index_soft_k": "Soft-K RSF",
    "index_t50": "T50",
}

_MAX_ID = (1 << 63) - 1
_MAX_MEMBERS = 100
_MAX_CANDIDATES = 100
_MAX_CELLS = 100
_MAX_COMPARISONS = 50
_MAX_NAME_LENGTH = 120
_MEMBER_IDENTITY_FIELDS = (
    "id",
    "company_id",
    "company_name",
    "batch_id",
    "source_id",
    "run_id",
    "copy_id",
    "analyte",
    "filename",
    "serial",
    "channel",
    "concentration",
    "unit",
    "sha256",
    "version",
    "alpha",
    "alpha_mode",
    "revision_id",
    "registered_at",
    "notebook",
)


def _positive_id(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{label} must be a positive integer")
    if value <= 0 or value > _MAX_ID:
        raise ValueError(f"{label} must be a positive integer")
    return value


def _scope_id(company_id: object) -> int | None:
    if company_id is None:
        return None
    return _positive_id(company_id, "company_id")


def _member_ids(value: object) -> list[int]:
    if not isinstance(value, list) or not value:
        raise ValueError("member_ids must be a non-empty list")
    if len(value) > _MAX_MEMBERS:
        raise ValueError(f"member_ids may contain at most {_MAX_MEMBERS} values")
    ids = [_positive_id(item, "member_id") for item in value]
    if len(set(ids)) != len(ids):
        raise ValueError("member_ids must not contain duplicates")
    return ids


def _finite_number(value: object, label: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{label} must be a finite number")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{label} must be a finite number") from exc
    if not math.isfinite(number):
        raise ValueError(f"{label} must be a finite number")
    return number


def _bounded_number(
    value: object, label: str, minimum: float, maximum: float
) -> float:
    number = _finite_number(value, label)
    if not minimum <= number <= maximum:
        raise ValueError(f"{label} must be between {minimum:g} and {maximum:g}")
    return number


def _object(value: object, allowed: set[str], label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be an object")
    if set(value) - allowed:
        raise ValueError(f"{label} contains unsupported fields")
    return value


def _metric(value: object) -> str:
    if not isinstance(value, str) or value not in METRICS:
        raise ValueError("metric is invalid")
    return value


def _canonical_value(metric: str, value: object) -> dict[str, Any]:
    metric = _metric(metric)
    if metric == "index_original":
        setting = _object(value, {"mode"}, "setting")
        if setting.get("mode") != "stored" or set(setting) != {"mode"}:
            raise ValueError("NormRSF setting must use stored mode")
        return {"mode": "stored"}

    if metric == "index_t50":
        setting = _object(value, {"mode", "alpha"}, "setting")
        mode = setting.get("mode")
        if not isinstance(mode, str):
            raise ValueError("T50 setting mode must be text")
        if mode in {"off", "stored"}:
            if set(setting) != {"mode"}:
                raise ValueError(f"T50 {mode} mode does not accept alpha")
            return {"mode": mode}
        if mode != "manual" or set(setting) != {"mode", "alpha"}:
            raise ValueError("T50 setting must use off, stored, or manual mode")
        alpha = _finite_number(setting["alpha"], "alpha")
        if alpha <= 0.0:
            raise ValueError("alpha must be a positive finite number")
        return {"mode": "manual", "alpha": alpha}

    if metric == "index_k_adjusted":
        setting = _object(value, {"gamma"}, "setting")
        if set(setting) != {"gamma"}:
            raise ValueError("K-adjusted setting requires gamma")
        return {"gamma": _bounded_number(setting["gamma"], "gamma", 0.0, 1.0)}

    setting = _object(value, {"soft_lambda"}, "setting")
    if set(setting) != {"soft_lambda"}:
        raise ValueError("Soft-K setting requires soft_lambda")
    return {
        "soft_lambda": _bounded_number(
            setting["soft_lambda"], "soft_lambda", 0.0, 10.0
        )
    }


def default_setting(metric: str) -> dict[str, Any]:
    metric = _metric(metric)
    defaults: dict[str, dict[str, Any]] = {
        "index_original": {"mode": "stored"},
        "index_k_adjusted": {"gamma": DEFAULT_GAMMA},
        "index_soft_k": {"soft_lambda": DEFAULT_SOFT_LAMBDA},
        "index_t50": {"mode": "off"},
    }
    return copy.deepcopy(defaults[metric])


def _scope_clause(company_id: int | None):
    if company_id is None:
        return SettingRevision.company_id.is_(None)
    return SettingRevision.company_id == company_id


def current_settings(
    db: Session, company_id: int | None, analyte: str
) -> dict[str, SettingRevision]:
    company_id = _scope_id(company_id)
    analyte = _identifier(analyte, "analyte")
    rows = db.scalars(
        select(SettingRevision)
        .where(
            _scope_clause(company_id),
            SettingRevision.analyte == analyte,
            SettingRevision.metric.in_(METRICS),
        )
        .order_by(SettingRevision.metric, SettingRevision.version.desc())
    ).all()
    latest: dict[str, SettingRevision] = {}
    for row in rows:
        latest.setdefault(row.metric, row)
    return latest


def serialize_setting(row: SettingRevision) -> dict[str, Any]:
    return {
        "id": row.id,
        "version": row.version,
        "metric": row.metric,
        "value": copy.deepcopy(row.value),
        "actor": row.actor,
        "created_at": row.created_at,
    }


def settings_history(
    db: Session, company_id: int | None, analyte: str
) -> list[dict[str, Any]]:
    company_id = _scope_id(company_id)
    analyte = _identifier(analyte, "analyte")
    rows = db.scalars(
        select(SettingRevision)
        .where(
            _scope_clause(company_id),
            SettingRevision.analyte == analyte,
            SettingRevision.metric.in_(METRICS),
        )
        .order_by(SettingRevision.id.desc())
    ).all()
    return [serialize_setting(row) for row in rows]


def _experimental_snapshot(record: ExperimentalIndex | None) -> dict[str, Any]:
    if record is None:
        return {}
    return {
        column.name: copy.deepcopy(getattr(record, column.name))
        for column in ExperimentalIndex.__table__.columns
    }


def _private_members(
    db: Session, company_id: int, analyte: str, ids: list[int]
) -> list[dict[str, Any]]:
    selected = _load_selected_runs(db, company_id, ids)
    company = db.get(Company, company_id)
    batch_ids = {batch.id for _run, _source, batch in selected}
    revisions: dict[int, NotebookRevision] = {}
    for batch_id in batch_ids:
        revision = db.scalar(
            select(NotebookRevision)
            .where(NotebookRevision.batch_id == batch_id)
            .order_by(NotebookRevision.id.desc())
            .limit(1)
        )
        if revision is None or revision.analyte != analyte:
            raise ValueError("analysis run is not in the current notebook analyte")
        revisions[batch_id] = revision

    records = db.scalars(
        select(ExperimentalIndex).where(
            ExperimentalIndex.run_id.in_(ids),
            ExperimentalIndex.method_version == METHOD_VERSION,
        )
    ).all()
    experimental = {record.run_id: record for record in records}

    members: list[dict[str, Any]] = []
    for run, source, batch in selected:
        if not isinstance(run.result, dict):
            raise ValueError("analysis result is unavailable")
        members.append(
            {
                "id": run.id,
                "company_id": run.company_id,
                "company_name": company.name if company else None,
                "batch_id": batch.id,
                "source_id": source.id,
                "run_id": run.id,
                "copy_id": None,
                "analyte": analyte,
                "filename": source.filename,
                "serial": source.serial,
                "channel": source.channel,
                "concentration": run.concentration,
                "unit": "pg/mL",
                "sha256": source.sha256,
                "version": run.version,
                "alpha": run.alpha,
                "alpha_mode": run.alpha_mode,
                "revision_id": run.revision_id,
                "registered_at": run.created_at,
                "notebook": serialize_revision(revisions[batch.id]),
                "result": copy.deepcopy(run.result),
                "experimental": _experimental_snapshot(experimental.get(run.id)),
            }
        )
    return members


def _shared_member(shared_copy: SharedCopy, analyte: str) -> dict[str, Any]:
    snapshot = shared_copy.snapshot
    if not isinstance(snapshot, dict):
        raise ValueError("shared copy snapshot is unavailable")
    notebook = snapshot.get("notebook")
    result = snapshot.get("result")
    experimental = snapshot.get("experimental", {})
    if (
        not isinstance(notebook, dict)
        or notebook.get("analyte") != analyte
        or not isinstance(result, dict)
        or not isinstance(experimental, dict)
    ):
        raise ValueError("shared copy snapshot is unavailable")
    provenance = {
        "batch_id": shared_copy.batch_id,
        "source_id": shared_copy.source_id,
        "run_id": shared_copy.run_id,
    }
    if any(snapshot.get(key) != value for key, value in provenance.items()):
        raise ValueError("shared copy provenance is invalid")
    if snapshot.get("registered_at") != shared_copy.created_at:
        raise ValueError("shared copy provenance is invalid")
    return {
        "id": shared_copy.id,
        "company_id": shared_copy.company_id,
        "company_name": snapshot.get("company_name"),
        "batch_id": shared_copy.batch_id,
        "source_id": shared_copy.source_id,
        "run_id": shared_copy.run_id,
        "copy_id": shared_copy.id,
        "analyte": analyte,
        "filename": copy.deepcopy(snapshot.get("filename")),
        "serial": copy.deepcopy(snapshot.get("serial")),
        "channel": copy.deepcopy(snapshot.get("channel")),
        "concentration": copy.deepcopy(snapshot.get("concentration")),
        "unit": copy.deepcopy(snapshot.get("unit")),
        "sha256": shared_copy.sha256,
        "version": copy.deepcopy(snapshot.get("version")),
        "alpha": copy.deepcopy(snapshot.get("alpha")),
        "alpha_mode": copy.deepcopy(snapshot.get("alpha_mode")),
        "revision_id": copy.deepcopy(snapshot.get("revision_id")),
        "registered_at": copy.deepcopy(snapshot.get("registered_at")),
        "notebook": copy.deepcopy(notebook),
        "result": copy.deepcopy(result),
        "experimental": copy.deepcopy(experimental),
    }


def load_members(
    db: Session,
    company_id: int | None,
    analyte: str,
    ids: list[int],
) -> list[dict[str, Any]]:
    company_id = _scope_id(company_id)
    analyte = _identifier(analyte, "analyte")
    member_ids = _member_ids(ids)
    if company_id is None:
        members = [
            _shared_member(shared_copy, analyte)
            for shared_copy in shared_copies_for_ids(db, analyte, member_ids)
        ]
    else:
        members = _private_members(db, company_id, analyte, member_ids)
    source_ids = [member["source_id"] for member in members]
    if len(set(source_ids)) != len(source_ids):
        raise ValueError("members must not select the same source more than once")
    return members


def member_identity(member: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(member, dict) or any(
        field not in member for field in _MEMBER_IDENTITY_FIELDS
    ):
        raise ValueError("member is invalid")
    return {
        field: copy.deepcopy(member[field]) for field in _MEMBER_IDENTITY_FIELDS
    }


def _stored_number(result: dict[str, Any], key: str) -> float:
    if key not in result:
        raise ValueError(f"stored analysis result is missing {key}")
    return _finite_number(result[key], f"stored {key}")


def _t50_for_alpha(result: dict[str, Any], alpha: float) -> float:
    fit_ref = result.get("fit_ref")
    if not isinstance(fit_ref, dict):
        raise ValueError("stored analysis result is missing fit_ref")
    norm_rsf_ref = _finite_number(
        fit_ref.get("NormRSF"), "stored fit_ref.NormRSF"
    )
    k_ref = _finite_number(fit_ref.get("K"), "stored fit_ref.K")
    if alpha == 1.0:
        delta = _stored_number(result, "raw_delta_t50")
    else:
        delta = _stored_number(result, "t50_ref") - alpha * _stored_number(
            result, "t50_test"
        )
        if not math.isfinite(delta):
            raise ValueError("corrected T50 calculation produced a non-finite result")
    return _index_from_delta(norm_rsf_ref, k_ref, delta)


def _calculation_error(label: str, exc: Exception) -> str:
    detail = str(exc).strip() or type(exc).__name__
    return f"{label}: {detail}"


def evaluate_member(
    member: dict[str, Any], metric: str, value: object
) -> dict[str, Any]:
    metric = _metric(metric)
    setting = _canonical_value(metric, value)
    result = member.get("result") if isinstance(member, dict) else None
    details: dict[str, Any] = {"setting": copy.deepcopy(setting), "producer_version": PRODUCER_VERSION}
    try:
        if not isinstance(result, dict):
            raise ValueError("stored analysis result is unavailable")
        if metric == "index_original":
            calculated = _stored_number(result, "index_original")
            details.update(mode="stored", input_version=member.get("version"))
        elif metric == "index_t50":
            mode = setting["mode"]
            details.update(
                mode=mode,
                stored_alpha=member.get("alpha"),
                stored_alpha_mode=member.get("alpha_mode"),
                stored_revision_id=member.get("revision_id"),
                input_version=member.get("version"),
            )
            if mode == "stored":
                calculated = _stored_number(result, "index_t50")
                details["alpha"] = member.get("alpha")
            else:
                alpha = 1.0 if mode == "off" else setting["alpha"]
                calculated = _t50_for_alpha(result, alpha)
                details["alpha"] = alpha
        elif metric == "index_k_adjusted":
            gamma = setting["gamma"]
            calculated = k_adjusted_index(
                result["fit_test"], result["fit_ref"], gamma
            )
            details.update(gamma=gamma, method_version=METHOD_VERSION)
        else:
            soft_lambda = setting["soft_lambda"]
            soft = soft_k_fit(*wells_from_snapshot(result), soft_lambda)
            calculated = soft.index
            details.update(
                soft_lambda=soft_lambda,
                soft_k_test=soft.k_test,
                soft_k_ref=soft.k_ref,
                soft_min_r2=soft.min_r2,
                method_version=METHOD_VERSION,
            )
        calculated = _finite_number(calculated, "calculated value")
    except Exception as exc:
        return {
            "value": None,
            "error": _calculation_error(METRICS[metric], exc),
            "details": details,
        }
    return {"value": calculated, "error": None, "details": details}


def _comparison_name(value: object, metric: str) -> str:
    if value is None:
        return f"{METRICS[metric]} comparison"
    if not isinstance(value, str):
        raise ValueError("name must be text")
    name = value.strip()
    if not name:
        return f"{METRICS[metric]} comparison"
    if len(name) > _MAX_NAME_LENGTH:
        raise ValueError(f"name must be at most {_MAX_NAME_LENGTH} characters")
    if any(ord(character) < 32 or ord(character) == 127 for character in name):
        raise ValueError("name cannot contain control characters")
    return name


def _comparison_payload(payload: object) -> dict[str, Any]:
    value = _object(
        payload, {"metric", "member_ids", "candidates", "name", "preview_token", "concentration_range"}, "comparison"
    )
    required = {"metric", "member_ids", "candidates"}
    if not required.issubset(value):
        raise ValueError("comparison requires metric, member_ids, and candidates")
    return value


def _comparison_range(value: object) -> dict[str, float | None] | None:
    if value is None:
        return None
    bounds = _object(value, {"minimum", "maximum"}, "concentration range")
    if set(bounds) != {"minimum", "maximum"}:
        raise ValueError("concentration range requires minimum and maximum")
    minimum, maximum = (_finite_number(bounds[key], key) if bounds[key] is not None else None
                        for key in ("minimum", "maximum"))
    if minimum is not None and maximum is not None and minimum > maximum:
        raise ValueError("minimum concentration exceeds maximum")
    return {"minimum": minimum, "maximum": maximum}


def _results_for(
    members: list[dict[str, Any]], metric: str, value: dict[str, Any]
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for member in members:
        result = evaluate_member(member, metric, value)
        results.append({"member_id": member["id"], **result})
    return results


def build_comparison(
    db: Session,
    company_id: int | None,
    analyte: str,
    payload: object,
) -> dict[str, Any]:
    company_id = _scope_id(company_id)
    analyte = _identifier(analyte, "analyte")
    request = _comparison_payload(payload)
    metric = _metric(request["metric"])
    ids = _member_ids(request["member_ids"])
    candidates_value = request["candidates"]
    if not isinstance(candidates_value, list):
        raise ValueError("candidates must be a list")
    if len(candidates_value) > _MAX_CANDIDATES:
        raise ValueError(f"candidates may contain at most {_MAX_CANDIDATES} values")
    if len(ids) * (len(candidates_value) + 1) > _MAX_CELLS:
        raise ValueError(
            f"member and candidate combinations may contain at most {_MAX_CELLS} cells"
        )
    candidate_values = [
        _canonical_value(metric, candidate) for candidate in candidates_value
    ]
    members = load_members(db, company_id, analyte, ids)
    current = current_settings(db, company_id, analyte).get(metric)
    try:
        baseline_value = _canonical_value(
            metric, current.value if current is not None else default_setting(metric)
        )
    except ValueError as exc:
        raise ValueError("current setting is invalid") from exc
    baseline_results = _results_for(members, metric, baseline_value)
    candidates = [
        {"value": value, "results": _results_for(members, metric, value)}
        for value in candidate_values
    ]
    valid_sets = [
        {
            row["member_id"]
            for row in results
            if row["error"] is None and row["value"] is not None
        }
        for results in [
            baseline_results,
            *(candidate["results"] for candidate in candidates),
        ]
    ]
    common = set.intersection(*valid_sets)
    bounds = _comparison_range(request.get("concentration_range"))
    range_ids = ids
    if bounds is not None:
        range_ids = [member['id'] for member in members
                     if isinstance(member['concentration'], (int, float))
                     and not isinstance(member['concentration'], bool)
                     and math.isfinite(member['concentration'])
                     and (bounds['minimum'] is None or member['concentration'] >= bounds['minimum'])
                     and (bounds['maximum'] is None or member['concentration'] <= bounds['maximum'])]
    snapshot = {
        "name": _comparison_name(request.get("name"), metric),
        "metric": metric,
        "member_ids": ids,
        "baseline": {
            "setting_id": current.id if current is not None else None,
            "version": current.version if current is not None else None,
            "value": baseline_value,
            "results": baseline_results,
        },
        "candidates": candidates,
        "members": [member_identity(member) for member in members],
        "common_ids": [member_id for member_id in ids if member_id in common],
        "concentration_range": bounds,
        "range_ids": range_ids,
        "range_common_ids": [member_id for member_id in range_ids if member_id in common],
        "created_at": utc_now(),
    }
    content = {key: value for key, value in snapshot.items() if key not in {"name", "created_at"}}
    snapshot["preview_token"] = hashlib.sha256(json.dumps(content, sort_keys=True, ensure_ascii=True).encode()).hexdigest()
    expected = request.get("preview_token")
    if expected is not None and expected != snapshot["preview_token"]:
        raise ValueError("comparison preview changed; refresh before saving")
    return snapshot


def _actor_for_save(db: Session, company_id: int | None) -> str:
    from .auth import can_operate, current_company_grant, require_write

    if company_id is not None:
        require_write(db, company_id)
        return f"company:{company_id}"
    if can_operate(db):
        return "operator"
    grant_company_id = current_company_grant(db)
    if grant_company_id is None:
        from flask import abort

        abort(403)
    return f"company:{grant_company_id}"


def _assert_snapshot_current(
    db: Session,
    company_id: int | None,
    analyte: str,
    snapshot: dict[str, Any],
) -> None:
    members = load_members(db, company_id, analyte, snapshot["member_ids"])
    if [member_identity(member) for member in members] != snapshot["members"]:
        raise ValueError("selected member provenance changed before save")
    current = current_settings(db, company_id, analyte).get(snapshot["metric"])
    baseline = snapshot["baseline"]
    if current is None:
        if baseline["setting_id"] is not None or baseline["version"] is not None:
            raise ValueError("current setting changed before save")
        expected_value = default_setting(snapshot["metric"])
    else:
        if (
            baseline["setting_id"] != current.id
            or baseline["version"] != current.version
        ):
            raise ValueError("current setting changed before save")
        expected_value = _canonical_value(current.metric, current.value)
    if baseline["value"] != expected_value:
        raise ValueError("current setting changed before save")


def _serialize_comparison(record: ComparisonRecord) -> dict[str, Any]:
    return {
        "id": record.id,
        "actor": record.actor,
        "created_at": record.created_at,
        "payload": copy.deepcopy(record.payload),
    }


def save_comparison(
    company_id: int | None, analyte: str, payload: object
) -> dict[str, Any]:
    company_id = _scope_id(company_id)
    analyte = _identifier(analyte, "analyte")
    with db_session() as db:
        actor = _actor_for_save(db, company_id)
        snapshot = build_comparison(db, company_id, analyte, payload)
    with write_session() as db:
        _assert_snapshot_current(db, company_id, analyte, snapshot)
        if _actor_for_save(db, company_id) != actor:
            raise ValueError("authorization changed before save")
        record = ComparisonRecord(
            company_id=company_id,
            analyte=analyte,
            actor=actor,
            payload=copy.deepcopy(snapshot),
            created_at=snapshot["created_at"],
        )
        db.add(record)
        db.flush()
        return _serialize_comparison(record)


def _stored_comparison_visible(
    db: Session,
    record: ComparisonRecord,
    company_id: int | None,
    analyte: str,
) -> bool:
    if record.company_id != company_id or record.analyte != analyte:
        return False
    payload = record.payload
    if not isinstance(payload, dict):
        return False
    try:
        ids = _member_ids(payload.get("member_ids"))
        stored_members = payload.get("members")
        if not isinstance(stored_members, list):
            return False
        identities = [member_identity(member) for member in stored_members]
        if [member["id"] for member in identities] != ids:
            return False
        if company_id is None:
            visible = shared_copies_for_ids(db, analyte, ids)
            visible_sources = [shared_copy.source_id for shared_copy in visible]
        else:
            visible = _load_selected_runs(db, company_id, ids)
            visible_sources = [source.id for _run, source, _batch in visible]
        return visible_sources == [member["source_id"] for member in identities]
    except (KeyError, TypeError, ValueError):
        return False


def list_comparisons(
    db: Session, company_id: int | None, analyte: str
) -> list[dict[str, Any]]:
    company_id = _scope_id(company_id)
    analyte = _identifier(analyte, "analyte")
    scope = (
        ComparisonRecord.company_id.is_(None)
        if company_id is None
        else ComparisonRecord.company_id == company_id
    )
    visible: list[dict[str, Any]] = []
    before_id: int | None = None
    while len(visible) < _MAX_COMPARISONS:
        query = select(ComparisonRecord).where(
            scope, ComparisonRecord.analyte == analyte
        )
        if before_id is not None:
            query = query.where(ComparisonRecord.id < before_id)
        page = db.scalars(
            query.order_by(ComparisonRecord.id.desc()).limit(_MAX_COMPARISONS)
        ).all()
        if not page:
            break
        for record in page:
            if _stored_comparison_visible(db, record, company_id, analyte):
                visible.append(_serialize_comparison(record))
                if len(visible) == _MAX_COMPARISONS:
                    break
        before_id = page[-1].id
    return visible


def load_comparison(
    db: Session,
    company_id: int | None,
    analyte: str,
    comparison_id: int,
) -> dict[str, Any] | None:
    company_id = _scope_id(company_id)
    analyte = _identifier(analyte, "analyte")
    comparison_id = _positive_id(comparison_id, "comparison_id")
    record = db.get(ComparisonRecord, comparison_id)
    if record is None or not _stored_comparison_visible(
        db, record, company_id, analyte
    ):
        return None
    return _serialize_comparison(record)


def _confirmation_payload(payload: object) -> tuple[int, int, int | None]:
    value = _object(
        payload,
        {"comparison_id", "candidate_index", "expected_setting_id", "confirm"},
        "confirmation",
    )
    if set(value) != {
        "comparison_id",
        "candidate_index",
        "expected_setting_id",
        "confirm",
    }:
        raise ValueError(
            "confirmation requires comparison_id, candidate_index, expected_setting_id, and confirm"
        )
    if value["confirm"] is not True:
        raise ValueError("confirm must be true")
    comparison_id = _positive_id(value["comparison_id"], "comparison_id")
    candidate_index = value["candidate_index"]
    if (
        isinstance(candidate_index, bool)
        or not isinstance(candidate_index, int)
        or candidate_index < 0
    ):
        raise ValueError("candidate_index must be a non-negative integer")
    expected_value = value["expected_setting_id"]
    expected_setting_id = (
        None
        if expected_value is None
        else _positive_id(expected_value, "expected_setting_id")
    )
    return comparison_id, candidate_index, expected_setting_id


def confirm_setting(
    company_id: int | None, analyte: str, payload: object
) -> dict[str, Any]:
    company_id = _scope_id(company_id)
    analyte = _identifier(analyte, "analyte")
    comparison_id, candidate_index, expected_setting_id = _confirmation_payload(
        payload
    )
    with write_session() as db:
        if company_id is None:
            from .auth import require_operator

            require_operator(db)
            actor = "operator"
        else:
            from .auth import require_write

            require_write(db, company_id)
            actor = f"company:{company_id}"
        record = db.get(ComparisonRecord, comparison_id)
        if record is None or not _stored_comparison_visible(
            db, record, company_id, analyte
        ):
            raise ValueError("comparison is unavailable")
        snapshot = record.payload
        metric = _metric(snapshot.get("metric"))
        if metric == "index_original":
            raise ValueError("NormRSF stored calculation cannot be modified")
        candidates = snapshot.get("candidates")
        if not isinstance(candidates, list) or candidate_index >= len(candidates):
            raise ValueError("candidate_index is out of range")
        candidate = candidates[candidate_index]
        if not isinstance(candidate, dict):
            raise ValueError("comparison candidate is invalid")
        candidate_value = _canonical_value(metric, candidate.get("value"))
        if (
            company_id is None
            and metric == "index_t50"
            and candidate_value.get("mode") == "stored"
        ):
            raise ValueError("shared T50 setting must use off or manual mode")

        current = current_settings(db, company_id, analyte).get(metric)
        current_id = current.id if current is not None else None
        baseline = snapshot.get("baseline")
        if not isinstance(baseline, dict):
            raise ValueError("comparison baseline is invalid")
        if expected_setting_id != current_id or baseline.get("setting_id") != current_id:
            raise ValueError("current setting changed; create a new comparison")
        current_version = current.version if current is not None else None
        if baseline.get("version") != current_version:
            raise ValueError("current setting changed; create a new comparison")
        expected_value = (
            _canonical_value(metric, current.value)
            if current is not None
            else default_setting(metric)
        )
        if baseline.get("value") != expected_value:
            raise ValueError("current setting changed; create a new comparison")

        setting = SettingRevision(
            company_id=company_id,
            analyte=analyte,
            metric=metric,
            value=candidate_value,
            version=1 if current is None else current.version + 1,
            actor=actor,
        )
        db.add(setting)
        db.flush()
        return serialize_setting(setting)


__all__ = [
    "METRICS",
    "build_comparison",
    "confirm_setting",
    "current_settings",
    "default_setting",
    "evaluate_member",
    "list_comparisons",
    "load_comparison",
    "load_members",
    "member_identity",
    "save_comparison",
    "serialize_setting",
    "settings_history",
]
