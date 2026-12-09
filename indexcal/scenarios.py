from __future__ import annotations

import math
from typing import Any

import numpy as np
from sqlalchemy import select, tuple_
from sqlalchemy.orm import Load, Session

from .auth import can_write, require_write
from .calc.indices import _index_from_delta
from .calc.qc import quality_flags, comparison_review_flags
from .db import write_session
from .models import (
    AnalysisRun,
    Batch,
    CalibrationRevision,
    Company,
    Scenario,
    SourceLog,
    utc_now,
)

_ALLOWED_MODES = {"latest", "history", "manual", "per_channel", "unregistered"}
_MAX_RUNS = 500
_MAX_SCENARIOS = 50


def _positive_id(value: object, name: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a positive integer")
    try:
        converted = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{name} must be a positive integer") from exc
    if (
        converted <= 0
        or converted > (1 << 63) - 1
        or (not isinstance(value, str) and converted != value)
    ):
        raise ValueError(f"{name} must be a positive integer")
    return converted


def _positive_number(value: object, name: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a positive finite number")
    try:
        converted = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{name} must be a positive finite number") from exc
    if not math.isfinite(converted) or converted <= 0.0:
        raise ValueError(f"{name} must be a positive finite number")
    return converted


def _finite_number(value: object, name: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"stored {name} must be finite")
    try:
        converted = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"stored {name} must be finite") from exc
    if not math.isfinite(converted):
        raise ValueError(f"stored {name} must be finite")
    return converted


def _result_number(result: dict[str, Any], name: str) -> float:
    if name not in result:
        raise ValueError(f"stored analysis result is missing {name}")
    return _finite_number(result[name], name)


def _fit_values(result: dict[str, Any]) -> tuple[float, float]:
    fit_ref = result.get("fit_ref")
    if not isinstance(fit_ref, dict):
        raise ValueError("stored analysis result is missing fit_ref")
    return (
        _finite_number(fit_ref.get("NormRSF"), "fit_ref.NormRSF"),
        _finite_number(fit_ref.get("K"), "fit_ref.K"),
    )


def uncorrected_indices(result: dict[str, Any]) -> dict[str, float]:
    """Recreate alpha=1 indices from the immutable raw deltas and reference fit."""
    if not isinstance(result, dict):
        raise ValueError("stored analysis result must be an object")
    norm_rsf_ref, k_ref = _fit_values(result)
    return {
        "index_t50": _index_from_delta(
            norm_rsf_ref, k_ref, _result_number(result, "raw_delta_t50")
        ),
        "index_auc": _index_from_delta(
            norm_rsf_ref, k_ref, _result_number(result, "raw_delta_auc")
        ),
    }


def review_warnings(result):
    warnings = list(result.get('warnings') or [])
    if all(isinstance(result.get(key), (int, float)) for key in ('index_original', 'index_t50')):
        for flag in comparison_review_flags(result['index_original'], result['index_t50'], result.get('k_diff_percent')):
            if flag not in warnings:
                warnings.append(flag)
    return warnings


def uncorrected_view(result):
    """Project historical results to alpha=1 without updating any snapshot."""
    view = dict(result, alpha=1.0, calibrated=False, calibration_enabled=False)
    view.update(uncorrected_indices(result))
    view['net_delta_t50'] = result['raw_delta_t50']
    view['net_delta_auc'] = result['raw_delta_auc']
    view['warnings'] = quality_flags(view['index_original'], view['index_t50'], view.get('min_r2'),
                                     view.get('peak_test'), view.get('peak_ref'), None, view.get('k_diff_percent'))
    if 'NONMONOTONIC_SIGNAL' in (result.get('warnings') or []):
        view['warnings'].append('NONMONOTONIC_SIGNAL')
    return view


def _processed_curve(
    result: dict[str, Any], name: str
) -> tuple[np.ndarray, np.ndarray]:
    curves = result.get("curves")
    curve = curves.get(name) if isinstance(curves, dict) else None
    if not isinstance(curve, dict):
        raise ValueError(f"stored analysis result is missing curves.{name}")
    try:
        times = np.asarray(curve.get("t"), dtype=float)
        values = np.asarray(curve.get("y"), dtype=float)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"stored curves.{name} is invalid") from exc
    if (
        times.ndim != 1
        or values.ndim != 1
        or times.size < 2
        or times.size != values.size
        or not np.all(np.isfinite(times))
        or not np.all(np.isfinite(values))
        or np.any(np.diff(times) <= 0.0)
    ):
        raise ValueError(f"stored curves.{name} is invalid")
    return times, values


def _indices_for_alpha(
    result: dict[str, Any], alpha: float
) -> tuple[float, float, float]:
    index_original = _result_number(result, "index_original")
    if alpha == 1.0:
        indices = uncorrected_indices(result)
        return index_original, indices["index_t50"], indices["index_auc"]

    t50_test = _result_number(result, "t50_test")
    t50_ref = _result_number(result, "t50_ref")
    net_delta_t50 = t50_ref - alpha * t50_test
    if not math.isfinite(net_delta_t50):
        raise ValueError("corrected T50 calculation produced a non-finite result")

    test_t, test_y = _processed_curve(result, "test_processed")
    ref_t, ref_y = _processed_curve(result, "ref_processed")
    with np.errstate(over="ignore", under="ignore", invalid="ignore"):
        scaled_test_t = test_t * alpha
    if not np.all(np.isfinite(scaled_test_t)) or np.any(
        np.diff(scaled_test_t) <= 0.0
    ):
        raise ValueError("corrected test time is invalid")
    corrected_end = min(float(scaled_test_t[-1]), float(ref_t[-1]))
    if not math.isfinite(corrected_end) or corrected_end <= 0.0:
        raise ValueError("AUC common interval must have positive duration")
    corrected_grid = np.linspace(0.0, corrected_end, 500)
    corrected_test_auc = np.trapezoid(
        np.interp(corrected_grid, scaled_test_t, test_y), corrected_grid
    )
    corrected_ref_auc = np.trapezoid(
        np.interp(corrected_grid, ref_t, ref_y), corrected_grid
    )
    net_delta_auc = float(corrected_test_auc - corrected_ref_auc)
    if not math.isfinite(net_delta_auc):
        raise ValueError("AUC calculation produced a non-finite result")

    norm_rsf_ref, k_ref = _fit_values(result)
    return (
        index_original,
        _index_from_delta(norm_rsf_ref, k_ref, net_delta_t50),
        _index_from_delta(norm_rsf_ref, k_ref, net_delta_auc),
    )


def _scenario_name(payload: dict[str, Any], mode: str) -> str:
    value = payload.get("name")
    if value is None or (isinstance(value, str) and not value.strip()):
        return f"{mode.replace('_', ' ')} scenario"
    if not isinstance(value, str):
        raise ValueError("name must be text")
    name = value.strip()
    if len(name) > 120:
        raise ValueError("name must be at most 120 characters")
    return name


def _run_ids(payload: dict[str, Any]) -> list[int]:
    values = payload.get("run_ids")
    if not isinstance(values, list) or not values:
        raise ValueError("run_ids must be a non-empty list")
    if len(values) > _MAX_RUNS:
        raise ValueError(f"run_ids may contain at most {_MAX_RUNS} values")
    run_ids = [_positive_id(value, "run_id") for value in values]
    if len(set(run_ids)) != len(run_ids):
        raise ValueError("run_ids must not contain duplicates")
    return run_ids


def _channel_choices(
    payload: dict[str, Any],
    selected_channels: set[tuple[str, str]],
    value_name: str,
) -> dict[tuple[str, str], object]:
    values = payload.get("channels")
    if not isinstance(values, list):
        raise ValueError("channels must be a list")
    choices: dict[tuple[str, str], object] = {}
    expected_fields = {"serial", "channel", value_name}
    for value in values:
        if not isinstance(value, dict) or set(value) != expected_fields:
            raise ValueError(
                f"each channel choice must contain serial, channel, and {value_name}"
            )
        serial = value["serial"]
        channel = value["channel"]
        if (
            not isinstance(serial, str)
            or not serial
            or not isinstance(channel, str)
            or not channel
        ):
            raise ValueError(
                "channel choice serial and channel must be non-empty strings"
            )
        key = (serial, channel)
        if key in choices:
            raise ValueError("channel choices must not contain duplicates")
        if key not in selected_channels:
            raise ValueError("channel choice does not match a selected run")
        choices[key] = value[value_name]
    if choices.keys() != selected_channels:
        raise ValueError("every selected device channel requires exactly one choice")
    return choices


def _validate_mode_options(payload: dict[str, Any], mode: str) -> None:
    if mode != "manual" and payload.get("alpha") is not None:
        raise ValueError("alpha is only valid in manual mode")
    if mode not in {"history", "per_channel"} and payload.get("channels") not in (
        None,
        [],
    ):
        raise ValueError("channels are only valid in history or per_channel mode")


def _load_selected_runs(
    db: Session, company_id: int, run_ids: list[int]
) -> list[tuple[AnalysisRun, SourceLog, Batch]]:
    rows = db.execute(
        select(AnalysisRun, SourceLog, Batch)
        .outerjoin(SourceLog, SourceLog.id == AnalysisRun.source_id)
        .outerjoin(Batch, Batch.id == SourceLog.batch_id)
        .where(AnalysisRun.id.in_(run_ids))
        .options(
            Load(AnalysisRun).defer(AnalysisRun.result),
            Load(SourceLog).load_only(
                SourceLog.id,
                SourceLog.company_id,
                SourceLog.batch_id,
                SourceLog.filename,
                SourceLog.serial,
                SourceLog.channel,
            )
        )
    ).all()
    by_id = {run.id: (run, source, batch) for run, source, batch in rows}
    if len(by_id) != len(run_ids):
        raise ValueError("one or more analysis runs were not found")

    writable = can_write(db, company_id)
    selected: list[tuple[AnalysisRun, SourceLog, Batch]] = []
    source_ids: set[int] = set()
    for run_id in run_ids:
        run, source, batch = by_id[run_id]
        if (
            run.company_id != company_id
            or source is None
            or source.company_id != company_id
            or batch is None
            or source.batch_id != batch.id
            or batch.company_id != company_id
        ):
            raise ValueError("analysis run does not belong to the company")
        if run.status != "succeeded":
            raise ValueError("all analysis runs must have succeeded")
        if batch.visibility == "deleted" or (
            batch.visibility == "hidden" and not writable
        ):
            raise ValueError("analysis run is not visible")
        if batch.visibility not in {"public", "hidden"}:
            raise ValueError("analysis run is not visible")
        if run.source_id in source_ids:
            raise ValueError("run_ids must not select the same source more than once")
        source_ids.add(run.source_id)
        selected.append((run, source, batch))
    return selected


def _calibrations_for_mode(
    db: Session,
    company_id: int,
    payload: dict[str, Any],
    mode: str,
    selected_channels: set[tuple[str, str]],
) -> dict[tuple[str, str], tuple[float, int | None, str]]:
    if mode == "manual":
        alpha = _positive_number(payload.get("alpha"), "alpha")
        return {key: (alpha, None, "manual") for key in selected_channels}
    if mode == "unregistered":
        return {key: (1.0, None, "unregistered") for key in selected_channels}
    if mode == "per_channel":
        choices = _channel_choices(payload, selected_channels, "alpha")
        return {
            key: (_positive_number(value, "channel alpha"), None, "per_channel")
            for key, value in choices.items()
        }
    if mode == "history":
        choices = _channel_choices(payload, selected_channels, "revision_id")
        resolved: dict[tuple[str, str], tuple[float, int | None, str]] = {}
        for key, value in choices.items():
            revision_id = _positive_id(value, "revision_id")
            revision = db.get(CalibrationRevision, revision_id)
            if (
                revision is None
                or revision.company_id != company_id
                or (revision.serial, revision.channel) != key
            ):
                raise ValueError(
                    "calibration revision does not match the company and device channel"
                )
            resolved[key] = (
                _positive_number(revision.alpha, "calibration alpha"),
                revision.id,
                "history",
            )
        return resolved

    revisions = db.scalars(
        select(CalibrationRevision)
        .where(
            CalibrationRevision.company_id == company_id,
            tuple_(CalibrationRevision.serial, CalibrationRevision.channel).in_(
                list(selected_channels)
            ),
        )
        .order_by(
            CalibrationRevision.revision.desc(), CalibrationRevision.id.desc()
        )
    ).all()
    latest: dict[tuple[str, str], CalibrationRevision] = {}
    for revision in revisions:
        latest.setdefault((revision.serial, revision.channel), revision)
    return {
        key: (
            (
                _positive_number(latest[key].alpha, "calibration alpha"),
                latest[key].id,
                "latest",
            )
            if key in latest
            else (1.0, None, "unregistered")
        )
        for key in selected_channels
    }


def build_scenario(
    db: Session, company_id: int, payload: dict[str, Any]
) -> dict[str, Any]:
    """Build an immutable scenario snapshot without changing persisted data."""
    company_id = _positive_id(company_id, "company_id")
    if db.get(Company, company_id) is None:
        raise ValueError("company not found")
    if not isinstance(payload, dict):
        raise ValueError("scenario payload must be an object")
    mode = payload.get("mode")
    if not isinstance(mode, str) or mode not in _ALLOWED_MODES:
        raise ValueError(
            "mode must be latest, history, manual, per_channel, or unregistered"
        )
    name = _scenario_name(payload, mode)
    _validate_mode_options(payload, mode)

    selected = _load_selected_runs(db, company_id, _run_ids(payload))
    selected_channels = {
        (source.serial, source.channel) for _, source, _ in selected
    }
    calibrations = _calibrations_for_mode(
        db, company_id, payload, mode, selected_channels
    )

    results: list[dict[str, Any]] = []
    for run, source, batch in selected:
        alpha, revision_id, alpha_mode = calibrations[
            (source.serial, source.channel)
        ]
        stored_result = run.result
        if not isinstance(stored_result, dict):
            db.expire(run, ["result"])
            raise ValueError("all analysis runs must have succeeded")
        try:
            index_original, index_t50, index_auc = _indices_for_alpha(
                stored_result, alpha
            )
        finally:
            db.expire(run, ["result"])
        concentration = run.concentration
        if concentration is not None:
            concentration = _finite_number(concentration, "concentration")
        if not isinstance(run.version, str) or not run.version:
            raise ValueError("stored analysis version is invalid")
        results.append(
            {
                "run_id": run.id,
                "source_id": source.id,
                "batch_id": batch.id,
                "filename": source.filename,
                "serial": source.serial,
                "channel": source.channel,
                "concentration": concentration,
                "alpha": alpha,
                "revision_id": revision_id,
                "index_original": index_original,
                "index_t50": index_t50,
                "index_auc": index_auc,
                "alpha_mode": alpha_mode,
                "version": run.version,
            }
        )
    return {
        "id": None,
        "name": name,
        "mode": mode,
        "created_at": utc_now(),
        "results": results,
    }


def save_scenario(company_id: int, payload: dict[str, Any]) -> dict[str, Any]:
    """Build and persist a scenario while holding the company write grant."""
    with write_session() as db:
        require_write(db, company_id)
        built = build_scenario(db, company_id, payload)
        scenario = Scenario(
            company_id=company_id,
            name=built["name"],
            mode=built["mode"],
            created_at=built["created_at"],
            results=built["results"],
        )
        db.add(scenario)
        db.flush()
        built["id"] = scenario.id
        return built


def _stored_scenario_visible(
    db: Session, scenario: Scenario, company_id: int, writable: bool
) -> bool:
    if scenario.company_id != company_id or not isinstance(scenario.results, list):
        return False
    batch_ids: set[int] = set()
    if not scenario.results:
        return False
    for result in scenario.results:
        if not isinstance(result, dict):
            return False
        value = result.get("batch_id")
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            return False
        batch_ids.add(value)
    batches = db.scalars(select(Batch).where(Batch.id.in_(batch_ids))).all()
    if len(batches) != len(batch_ids):
        return False
    return all(
        batch.company_id == company_id
        and (
            batch.visibility == "public"
            or (batch.visibility == "hidden" and writable)
        )
        for batch in batches
    )


def _scenario_payload(scenario: Scenario) -> dict[str, Any]:
    return {
        "id": scenario.id,
        "name": scenario.name,
        "mode": scenario.mode,
        "created_at": scenario.created_at,
        "results": scenario.results,
    }


def list_scenarios(db: Session, company_id: int) -> list[dict[str, Any]]:
    """Return the newest 50 scenarios whose complete snapshots remain visible."""
    company_id = _positive_id(company_id, "company_id")
    if db.get(Company, company_id) is None:
        return []
    writable = can_write(db, company_id)
    visible: list[dict[str, Any]] = []
    before_id: int | None = None
    while len(visible) < _MAX_SCENARIOS:
        query = select(Scenario).where(Scenario.company_id == company_id)
        if before_id is not None:
            query = query.where(Scenario.id < before_id)
        page = db.scalars(
            query.order_by(Scenario.id.desc()).limit(_MAX_SCENARIOS)
        ).all()
        if not page:
            break
        for scenario in page:
            if _stored_scenario_visible(db, scenario, company_id, writable):
                visible.append(_scenario_payload(scenario))
                if len(visible) == _MAX_SCENARIOS:
                    break
        before_id = page[-1].id
    return visible


def load_scenario(
    db: Session, company_id: int, scenario_id: int
) -> dict[str, Any] | None:
    """Load one stored scenario only when every referenced batch is visible."""
    company_id = _positive_id(company_id, "company_id")
    scenario_id = _positive_id(scenario_id, "scenario_id")
    scenario = db.get(Scenario, scenario_id)
    if scenario is None or scenario.company_id != company_id:
        return None
    if not _stored_scenario_visible(
        db, scenario, company_id, can_write(db, company_id)
    ):
        return None
    return _scenario_payload(scenario)


__all__ = [
    "build_scenario",
    "list_scenarios",
    "load_scenario",
    "save_scenario",
    "uncorrected_indices",
]
