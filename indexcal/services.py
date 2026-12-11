from __future__ import annotations

import copy
import hashlib
import math
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from flask import current_app
from sqlalchemy import and_, func, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session
from werkzeug.exceptions import Forbidden

from .auth import require_write
from .calc.calibration import calibration_member, group_calibration
from .calc.experimental import (
    DEFAULT_GAMMA,
    DEFAULT_SOFT_LAMBDA,
    METHOD_VERSION,
)
from .calc.indices import analyze
from .calc.logio import ParsedLog, parse_log
from .db import db_session, write_session
from .index_comparison import compute_experimental_candidate
from .models import (
    AnalysisRun,
    Batch,
    BatchItem,
    BatchSettingPin,
    CalibrationMember,
    CalibrationRevision,
    Company,
    DerivedResult,
    ExperimentalIndex,
    NotebookRevision,
    Profile,
    SettingRevision,
    SharedCopy,
    SharedEvent,
    SourceLog,
    utc_now,
)
from .notebook import append_batch_notebook

PRODUCER_VERSION = "0.1.1"
_INTERRUPTED_ERROR = "processing was interrupted by an application restart"
_AUTHORIZATION_INTERRUPTED_ERROR = (
    "processing was interrupted because write authorization changed"
)
_FILENAME_RE = re.compile(
    r"\ALOG_(?P<serial>\d+)_(?P<channel>CH\d+)_"
    r"(?P<date>\d{8})_(?P<time>\d{6})\.csv\Z"
)
_ALLOWED_ANALYSIS_MODES = {"off", "latest", "history", "manual"}
_ALLOWED_REANALYSIS_MODES = _ALLOWED_ANALYSIS_MODES | {"previous"}
_BATCH_VISIBILITIES = {"public", "hidden", "deleted"}
_EXPERIMENTAL_BACKFILL_BATCH_SIZE = 100


@dataclass(slots=True)
class _PreparedEntry:
    filename: str
    raw: bytes
    retry_item_id: int | None
    concentration: float | None
    alpha_mode: str
    revision_id: int | None
    alpha: float | None
    serial: str | None
    channel: str | None
    parsed: ParsedLog | None
    error: str | None
    options_valid: bool = True


@dataclass(slots=True)
class _AnalysisWork:
    run_id: int
    item_id: int | None
    log: ParsedLog
    alpha: float
    calibrated: bool | None
    settings: tuple[_SettingSnapshot, ...]
    member: dict[str, object]


@dataclass(frozen=True, slots=True)
class _SettingSnapshot:
    id: int
    metric: str
    value: object


@dataclass(frozen=True, slots=True)
class _DerivedSnapshot:
    setting_id: int
    value: float | None
    error: str | None
    details: dict[str, object]


def _positive_id(value: object, name: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a positive integer")
    try:
        converted = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a positive integer") from exc
    if converted <= 0 or converted > (1 << 63) - 1 or (not isinstance(value, str) and converted != value):
        raise ValueError(f"{name} must be a positive integer")
    return converted


def _optional_positive_id(value: object, name: str) -> int | None:
    if value is None:
        return None
    return _positive_id(value, name)


def _positive_number(value: object, name: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a positive finite number")
    try:
        converted = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a positive finite number") from exc
    if not math.isfinite(converted) or converted <= 0.0:
        raise ValueError(f"{name} must be a positive finite number")
    return converted


def _concentration(value: object) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError("concentration must be a finite non-negative number")
    try:
        converted = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            "concentration must be a finite non-negative number"
        ) from exc
    if not math.isfinite(converted) or converted < 0.0:
        raise ValueError("concentration must be a finite non-negative number")
    return converted


def _bounded_entries(entries: object) -> list[dict[str, Any]]:
    if not isinstance(entries, list) or not entries:
        raise ValueError("at least one upload entry is required")

    max_files = int(current_app.config["MAX_FILES"])
    max_file_bytes = int(current_app.config["MAX_FILE_BYTES"])
    max_batch_bytes = int(current_app.config["MAX_BATCH_BYTES"])
    if len(entries) > max_files:
        raise ValueError(f"a batch may contain at most {max_files} files")

    checked: list[dict[str, Any]] = []
    total_bytes = 0
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("each upload entry must be an object")
        filename = entry.get("filename")
        raw = entry.get("raw")
        if not isinstance(filename, str) or not filename:
            raise ValueError("each upload entry requires a filename")
        if not isinstance(raw, bytes):
            raise ValueError("uploaded log data must be bytes")
        if len(raw) > max_file_bytes:
            raise ValueError(
                f"{_display_filename(filename)} exceeds the per-file upload limit"
            )
        total_bytes += len(raw)
        if total_bytes > max_batch_bytes:
            raise ValueError("the upload batch exceeds the total size limit")
        checked.append(entry)
    return checked


def _display_filename(filename: str) -> str:
    basename = filename.replace("\\", "/").rsplit("/", 1)[-1]
    return basename[:255] or "invalid-upload"


def _filename_identity(filename: str) -> tuple[str, str, str]:
    basename = filename.replace("\\", "/").rsplit("/", 1)[-1]
    if len(basename) > 255:
        raise ValueError("filename is too long")
    match = _FILENAME_RE.fullmatch(basename)
    if match is None:
        raise ValueError(
            "invalid filename; expected LOG_<serial>_CH<channel>_YYYYMMDD_HHMMSS.csv"
        )
    return basename, match.group("serial"), match.group("channel")


def _safe_error(exc: Exception) -> str:
    if isinstance(exc, ValueError):
        message = str(exc).strip()
        if message:
            return message[:500]
    return "analysis failed for this log"


def _prepare_analysis_entries(entries: object) -> list[_PreparedEntry]:
    checked = _bounded_entries(entries)
    max_rows = int(current_app.config["MAX_ROWS"])
    prepared: list[_PreparedEntry] = []
    retry_item_ids: list[int | None] = []
    seen_retry_item_ids: set[int] = set()

    for entry in checked:
        retry_item_id = _optional_positive_id(
            entry.get("retry_item_id"), "retry_item_id"
        )
        if retry_item_id is not None:
            if retry_item_id in seen_retry_item_ids:
                raise ValueError("retry_item_id values must not be duplicated")
            seen_retry_item_ids.add(retry_item_id)
        retry_item_ids.append(retry_item_id)

    for entry, retry_item_id in zip(checked, retry_item_ids, strict=True):
        filename = entry["filename"]
        raw = entry["raw"]
        concentration = revision_id = alpha = None
        alpha_mode = entry.get("alpha_mode", "off")
        option_error = None
        try:
            concentration = _concentration(entry.get("concentration"))
            if not isinstance(alpha_mode, str) or alpha_mode not in _ALLOWED_ANALYSIS_MODES:
                raise ValueError("alpha_mode must be off, latest, history, or manual")
            revision_id = _optional_positive_id(entry.get("revision_id") or None, "revision_id")
            alpha = _positive_number(entry.get("alpha"), "alpha") if entry.get("alpha") is not None else None
            if alpha_mode == "history" and revision_id is None:
                raise ValueError("history mode requires revision_id")
            if alpha_mode == "manual" and alpha is None:
                raise ValueError("manual mode requires alpha")
            if alpha_mode != "history" and revision_id is not None:
                raise ValueError("revision_id is only valid in history mode")
            if alpha_mode != "manual" and alpha is not None:
                raise ValueError("alpha is only valid in manual mode")
        except ValueError as exc:
            option_error = str(exc)

        try:
            basename, serial, channel = _filename_identity(filename)
        except ValueError as exc:
            prepared.append(
                _PreparedEntry(
                    filename=_display_filename(filename),
                    raw=raw,
                    retry_item_id=retry_item_id,
                    concentration=concentration,
                    alpha_mode=alpha_mode,
                    revision_id=revision_id,
                    alpha=alpha,
                    serial=None,
                    channel=None,
                    parsed=None,
                    error=str(exc),
                )
            )
            continue

        try:
            parsed = parse_log(basename, raw, max_rows=max_rows)
            error = None
        except Exception as exc:
            parsed = None
            error = _safe_error(exc)
        prepared.append(
            _PreparedEntry(
                filename=basename,
                raw=raw,
                retry_item_id=retry_item_id,
                concentration=concentration,
                alpha_mode=alpha_mode,
                revision_id=revision_id,
                alpha=alpha,
                serial=serial,
                channel=channel,
                parsed=parsed,
                error=option_error or error,
                options_valid=option_error is None,
            )
        )
    return prepared


def _validate_company_profile(
    db: Session, company_id: int, profile_id: int | None
) -> str | None:
    if db.get(Company, company_id) is None:
        raise ValueError("company not found")
    if profile_id is None:
        return None
    profile = db.get(Profile, profile_id)
    if profile is None or profile.company_id != company_id:
        raise ValueError("profile does not belong to the company")
    return profile.name


def _resolve_calibration(
    db: Session,
    *,
    company_id: int,
    serial: str,
    channel: str,
    alpha_mode: str,
    revision_id: int | None,
    alpha: float | None,
    previous: AnalysisRun | None = None,
) -> tuple[float, int | None, bool | None]:
    if alpha_mode == "off":
        return 1.0, None, None
    if alpha_mode == "previous":
        if previous is None:
            raise ValueError("previous mode requires an existing analysis run")
        if previous.alpha_mode == "off" or (isinstance(previous.result, dict) and previous.result.get("calibration_enabled") is False):
            return previous.alpha, previous.revision_id, None
        calibrated = None
        if isinstance(previous.result, dict):
            result_calibrated = previous.result.get("calibrated")
            if isinstance(result_calibrated, bool):
                calibrated = result_calibrated
        origin = previous
        while (
            calibrated is None
            and origin.alpha_mode == "previous"
            and origin.parent_id is not None
        ):
            parent = db.get(AnalysisRun, origin.parent_id)
            if parent is None:
                break
            origin = parent
        if calibrated is None:
            if origin.alpha_mode == "off":
                return previous.alpha, previous.revision_id, None
            calibrated = (
                origin.revision_id is not None or origin.alpha_mode == "manual"
            )
        return previous.alpha, previous.revision_id, calibrated
    if alpha_mode == "manual":
        if alpha is None:
            raise ValueError("manual mode requires alpha")
        return alpha, None, True
    if alpha_mode == "history":
        if revision_id is None:
            raise ValueError("history mode requires revision_id")
        revision = db.get(CalibrationRevision, revision_id)
        if (
            revision is None
            or revision.company_id != company_id
            or revision.serial != serial
            or revision.channel != channel
        ):
            raise ValueError(
                "calibration revision does not match the company and device channel"
            )
        return revision.alpha, revision.id, True
    if alpha_mode != "latest":
        raise ValueError("invalid alpha mode")

    revision = db.scalar(
        select(CalibrationRevision)
        .where(
            CalibrationRevision.company_id == company_id,
            CalibrationRevision.serial == serial,
            CalibrationRevision.channel == channel,
        )
        .order_by(CalibrationRevision.revision.desc())
        .limit(1)
    )
    if revision is None:
        return 1.0, None, False
    return revision.alpha, revision.id, True


def _new_source(
    *,
    company_id: int,
    batch_id: int | None,
    profile_id: int | None,
    entry: _PreparedEntry,
) -> SourceLog:
    parsed = entry.parsed
    return SourceLog(
        company_id=company_id,
        batch_id=batch_id,
        filename=entry.filename,
        serial=entry.serial,
        channel=entry.channel,
        raw_bytes=entry.raw,
        sha256=hashlib.sha256(entry.raw).hexdigest(),
        observed_start=parsed.observed_start if parsed is not None else None,
        observed_end=parsed.observed_end if parsed is not None else None,
        concentration=entry.concentration,
        profile_id=profile_id,
    )


def _default_experimental_candidate(result: object) -> dict[str, object]:
    try:
        return compute_experimental_candidate(
            result, DEFAULT_GAMMA, DEFAULT_SOFT_LAMBDA
        )
    except Exception as exc:
        detail = str(exc).strip() or type(exc).__name__
        return {
            "gamma": DEFAULT_GAMMA,
            "soft_lambda": DEFAULT_SOFT_LAMBDA,
            "index_k_adjusted": None,
            "index_soft_k": None,
            "soft_k_test": None,
            "soft_k_ref": None,
            "soft_min_r2": None,
            "error": f"Experimental index: {detail}",
        }


def get_default_experimental(
    db: Session, run_id: int
) -> ExperimentalIndex | None:
    """Return the current default candidate record for an analysis run."""
    return db.get(ExperimentalIndex, (run_id, METHOD_VERSION))


def shared_copies_for_ids(
    db: Session, analyte: str, ids: list[int]
) -> list[SharedCopy]:
    """Return visible shared copies in caller order, rejecting partial scopes."""
    if (
        not isinstance(analyte, str)
        or not analyte
        or len(analyte) > 120
        or analyte != analyte.strip()
    ):
        raise ValueError("analyte is invalid")
    if not isinstance(ids, list) or not ids:
        raise ValueError("shared copy IDs must be a non-empty list")
    copy_ids = [_positive_id(value, "copy_id") for value in ids]
    if len(set(copy_ids)) != len(copy_ids):
        raise ValueError("shared copy IDs must be unique")

    from .shared_records import shared_visible_predicate

    copies = db.scalars(
        select(SharedCopy).where(
            SharedCopy.id.in_(copy_ids),
            SharedCopy.analyte == analyte,
            shared_visible_predicate(),
        )
    ).all()
    by_id = {shared_copy.id: shared_copy for shared_copy in copies}
    if len(by_id) != len(copy_ids):
        raise ValueError("shared copies are unavailable")
    return [by_id[copy_id] for copy_id in copy_ids]


def _current_setting_snapshots(
    db: Session, company_id: int, analyte: str
) -> tuple[_SettingSnapshot, ...]:
    from .validation import current_settings

    settings = current_settings(db, company_id, analyte)
    return tuple(
        _SettingSnapshot(
            id=setting.id,
            metric=setting.metric,
            value=copy.deepcopy(setting.value),
        )
        for setting in sorted(settings.values(), key=lambda item: item.metric)
    )


def _pinned_setting_snapshots(
    db: Session, pin: BatchSettingPin
) -> tuple[_SettingSnapshot, ...]:
    setting_ids = pin.setting_ids
    if (
        not isinstance(setting_ids, list)
        or any(
            isinstance(setting_id, bool)
            or not isinstance(setting_id, int)
            or setting_id <= 0
            for setting_id in setting_ids
        )
        or len(set(setting_ids)) != len(setting_ids)
    ):
        raise RuntimeError("batch setting pin is invalid")
    if not setting_ids:
        return ()
    settings = db.scalars(
        select(SettingRevision).where(SettingRevision.id.in_(setting_ids))
    ).all()
    by_id = {setting.id: setting for setting in settings}
    if len(by_id) != len(setting_ids):
        raise RuntimeError("batch setting pin references a missing setting")
    return tuple(
        _SettingSnapshot(
            id=by_id[setting_id].id,
            metric=by_id[setting_id].metric,
            value=copy.deepcopy(by_id[setting_id].value),
        )
        for setting_id in setting_ids
    )


def _pin_batch_settings(
    db: Session, batch: Batch, analyte: str | None
) -> tuple[BatchSettingPin, tuple[_SettingSnapshot, ...]]:
    pin = db.get(BatchSettingPin, batch.id)
    if pin is not None:
        return pin, _pinned_setting_snapshots(db, pin)

    snapshots = (
        _current_setting_snapshots(db, batch.company_id, analyte)
        if analyte is not None
        else ()
    )
    pin = BatchSettingPin(
        batch_id=batch.id,
        analyte=analyte,
        setting_ids=[setting.id for setting in snapshots],
    )
    db.add(pin)
    db.flush()
    return pin, snapshots


def _notebook_snapshot(db: Session, batch_id: int | None) -> dict[str, object]:
    if batch_id is None:
        return {"id": None, "analyte": None, "profile_id": None, "record": {}}
    revision = db.scalar(
        select(NotebookRevision)
        .where(NotebookRevision.batch_id == batch_id)
        .order_by(NotebookRevision.id.desc())
        .limit(1)
    )
    if revision is None:
        return {"id": None, "analyte": None, "profile_id": None, "record": {}}
    return {
        "id": revision.id,
        "analyte": revision.analyte,
        "profile_id": revision.profile_id,
        "record": copy.deepcopy(revision.record),
    }


def _analysis_member(
    run: AnalysisRun,
    source: SourceLog,
    *,
    batch_id: int | None,
    analyte: str | None,
    notebook: dict[str, object],
) -> dict[str, object]:
    return {
        "id": run.id,
        "company_id": run.company_id,
        "batch_id": batch_id,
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
        "notebook": copy.deepcopy(notebook),
        "result": None,
        "experimental": None,
    }


def _derived_details(
    work: _AnalysisWork,
    setting: _SettingSnapshot,
    *,
    value: float | None,
    details: dict[str, object],
) -> dict[str, object]:
    member = work.member
    return {
        **copy.deepcopy(details),
        "producer_version": member["version"],
        "actual_value": value,
        "setting_id": setting.id,
        "setting_metric": setting.metric,
        "setting_value": copy.deepcopy(setting.value),
        "provenance": {
            "company_id": member["company_id"],
            "batch_id": member["batch_id"],
            "source_id": member["source_id"],
            "run_id": work.run_id,
            "analyte": member["analyte"],
            "notebook_revision_id": member["notebook"]["id"],
            "notebook_analyte": member["notebook"]["analyte"],
            "filename": member["filename"],
            "sha256": member["sha256"],
            "analysis_version": member["version"],
            "alpha": member["alpha"],
            "alpha_mode": member["alpha_mode"],
            "revision_id": member["revision_id"],
        },
    }


def _evaluate_pinned_settings(
    work: _AnalysisWork,
    result: dict[str, object],
    experimental: dict[str, object],
) -> tuple[_DerivedSnapshot, ...]:
    from .validation import evaluate_member

    member = {
        **work.member,
        "result": result,
        "experimental": {
            "run_id": work.run_id,
            "method_version": METHOD_VERSION,
            **experimental,
        },
    }
    derived: list[_DerivedSnapshot] = []
    for setting in work.settings:
        try:
            evaluated = evaluate_member(member, setting.metric, setting.value)
            value = evaluated["value"]
            error = evaluated["error"]
            details = evaluated["details"]
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, (int, float))
            ):
                raise ValueError("derived setting returned an invalid value")
            if error is not None and not isinstance(error, str):
                raise ValueError("derived setting returned an invalid error")
            if not isinstance(details, dict):
                raise ValueError("derived setting returned invalid details")
            if error is not None:
                value = None
        except Exception as exc:
            value = None
            detail = str(exc).strip() or type(exc).__name__
            error = f"Derived setting: {detail}"[:500]
            details = {}
        derived.append(
            _DerivedSnapshot(
                setting_id=setting.id,
                value=float(value) if value is not None else None,
                error=error,
                details=_derived_details(
                    work,
                    setting,
                    value=float(value) if value is not None else None,
                    details=details,
                ),
            )
        )
    return tuple(derived)


def _complete_analysis(
    work: _AnalysisWork,
    *,
    result: dict[str, object] | None,
    error: str | None,
    experimental: dict[str, object] | None,
    derived: tuple[_DerivedSnapshot, ...],
) -> None:
    with write_session() as db:
        run = db.get(AnalysisRun, work.run_id)
        if run is None:
            raise RuntimeError("analysis run disappeared during processing")
        require_write(db, run.company_id)
        if run.status not in {"pending", "running"}:
            raise RuntimeError("analysis run is no longer pending")
        run.status = "succeeded" if error is None else "failed"
        run.result = result
        run.error = error
        if error is None:
            if experimental is None:
                raise RuntimeError("successful analysis has no experimental index")
            db.add(
                ExperimentalIndex(
                    run_id=run.id,
                    method_version=METHOD_VERSION,
                    **experimental,
                )
            )
            for calculated in derived:
                db.add(
                    DerivedResult(
                        setting_id=calculated.setting_id,
                        run_id=run.id,
                        copy_id=None,
                        value=calculated.value,
                        error=calculated.error,
                        details=calculated.details,
                    )
                )

        if work.item_id is not None:
            item = db.get(BatchItem, work.item_id)
            if item is None or item.run_id != run.id:
                raise RuntimeError("batch item disappeared during processing")
            item.status = run.status
            item.error = error


def _interrupt_analysis(run_id: int, item_id: int | None) -> None:
    """Finish internal lifecycle bookkeeping after a grant is revoked."""
    with write_session() as db:
        run = db.get(AnalysisRun, run_id)
        if run is None:
            raise RuntimeError("analysis run disappeared during processing")
        if run.status in {"pending", "running"}:
            run.status = "interrupted"
            run.result = None
            run.error = _AUTHORIZATION_INTERRUPTED_ERROR

        if item_id is not None:
            item = db.get(BatchItem, item_id)
            if item is None or item.run_id != run.id:
                raise RuntimeError("batch item disappeared during processing")
            if item.status in {"pending", "running"}:
                item.status = "interrupted"
                item.error = _AUTHORIZATION_INTERRUPTED_ERROR


def _execute_analysis(work: _AnalysisWork) -> None:
    try:
        try:
            result = analyze(
                work.log, alpha=work.alpha, calibrated=work.calibrated
            )
        except Exception as exc:
            _complete_analysis(
                work,
                result=None,
                error=_safe_error(exc),
                experimental=None,
                derived=(),
            )
        else:
            experimental = _default_experimental_candidate(result)
            derived = _evaluate_pinned_settings(work, result, experimental)
            _complete_analysis(
                work,
                result=result,
                error=None,
                experimental=experimental,
                derived=derived,
            )
    except Forbidden:
        _interrupt_analysis(work.run_id, work.item_id)


def _batch_memo(value: str) -> str:
    if not isinstance(value, str) or len(value) > 4000:
        raise ValueError("배치 메모는 4000자 이하여야 합니다.")
    if any(
        (ord(character) < 0x20 and character not in "\t\n\r")
        or ord(character) in {0xFFFE, 0xFFFF}
        or 0xD800 <= ord(character) <= 0xDFFF
        for character in value
    ):
        raise ValueError("배치 메모에 허용되지 않는 문자가 포함되어 있습니다.")
    return value


def _batch_has_active_work(db: Session, batch_id: int) -> bool:
    active_statuses = ("pending", "running")
    active_item_id = db.scalar(
        select(BatchItem.id)
        .where(
            BatchItem.batch_id == batch_id,
            BatchItem.status.in_(active_statuses),
        )
        .limit(1)
    )
    if active_item_id is not None:
        return True
    active_run_id = db.scalar(
        select(AnalysisRun.id)
        .join(SourceLog, SourceLog.id == AnalysisRun.source_id)
        .where(
            SourceLog.batch_id == batch_id,
            AnalysisRun.status.in_(active_statuses),
        )
        .limit(1)
    )
    return active_run_id is not None


def create_analysis_batch(
    company_id: int,
    memo: str = "",
    notebook: object | None = None,
) -> int:
    """Create an empty analysis batch for bounded chunked uploads."""
    company_id = _positive_id(company_id, "company_id")
    with write_session() as db:
        require_write(db, company_id)
        batch = Batch(company_id=company_id, memo=_batch_memo(memo))
        db.add(batch)
        db.flush()
        analyte = None
        if notebook is not None:
            revision = append_batch_notebook(db, batch, notebook)
            analyte = revision.analyte
        _pin_batch_settings(db, batch, analyte)
        return batch.id


def set_batch_memo(batch_id: int, memo: str) -> None:
    batch_id = _positive_id(batch_id, "batch_id")
    with write_session() as db:
        batch = db.get(Batch, batch_id)
        if batch is None or batch.visibility == "deleted":
            raise ValueError("배치를 찾을 수 없습니다.")
        require_write(db, batch.company_id)
        batch.memo = _batch_memo(memo)


def set_batch_visibility(batch_id: int, visibility: str) -> None:
    batch_id = _positive_id(batch_id, "batch_id")
    if not isinstance(visibility, str) or visibility not in _BATCH_VISIBILITIES:
        raise ValueError("visibility must be public, hidden, or deleted")
    with write_session() as db:
        batch = db.get(Batch, batch_id)
        if batch is None:
            raise ValueError("batch not found")
        require_write(db, batch.company_id)
        if batch.visibility == visibility:
            return
        if batch.visibility == "deleted":
            raise ValueError("deleted batch visibility cannot be changed")
        if visibility in {"hidden", "deleted"} and _batch_has_active_work(
            db, batch.id
        ):
            raise ValueError(
                "batch visibility cannot change while work is pending or running"
            )
        if visibility in {"hidden", "deleted"}:
            company = db.get(Company, batch.company_id)
            copies = db.scalars(
                select(SharedCopy).where(
                    SharedCopy.batch_id == batch.id,
                    SharedCopy.active.is_(True),
                )
            ).all()
            for shared_copy in copies:
                shared_copy.active = False
                db.add(
                    SharedEvent(
                        copy_id=shared_copy.id,
                        action="deactivated",
                        actor=company.name if company is not None else f"company:{batch.company_id}",
                        reason=f"batch visibility changed to {visibility}",
                    )
                )
        batch.visibility = visibility


def _store_batch_item(
    db: Session,
    *,
    batch_id: int,
    retry_item: BatchItem | None,
    filename: str,
    source_id: int | None,
    run_id: int | None,
    status: str,
    error: str | None,
) -> BatchItem:
    if retry_item is None:
        item = BatchItem(
            batch_id=batch_id,
            filename=filename,
            source_id=source_id,
            run_id=run_id,
            status=status,
            error=error,
        )
        db.add(item)
    else:
        item = retry_item
        item.filename = filename
        item.source_id = source_id
        item.run_id = run_id
        item.status = status
        item.error = error
    db.flush()
    return item


def upload_analysis(
    company_id: int,
    profile_id: int | None,
    entries: list[dict[str, Any]],
    *,
    batch_id: int | None = None,
    return_items: bool = False,
) -> int | tuple[int, list[int]]:
    """Admit a bounded chunk, freeze calibration inputs, and analyze each log."""
    company_id = _positive_id(company_id, "company_id")
    profile_id = _optional_positive_id(profile_id, "profile_id")
    batch_id = _optional_positive_id(batch_id, "batch_id")
    prepared = _prepare_analysis_entries(entries)
    if batch_id is None and any(
        entry.retry_item_id is not None for entry in prepared
    ):
        raise ValueError("retry_item_id requires an existing batch_id")
    work_items: list[_AnalysisWork] = []
    admitted_item_ids: list[int] = []

    with write_session() as db:
        require_write(db, company_id)
        profile_name = _validate_company_profile(db, company_id, profile_id)
        if batch_id is None:
            batch = Batch(company_id=company_id)
            db.add(batch)
            db.flush()
            batch_id = batch.id
        else:
            batch = db.get(Batch, batch_id)
            if batch is None or batch.company_id != company_id:
                raise ValueError("batch does not belong to the company")
            if batch.visibility == "deleted":
                raise ValueError("batch not found")

        notebook_snapshot = _notebook_snapshot(db, batch.id)
        setting_pin, pinned_settings = _pin_batch_settings(db, batch, notebook_snapshot["analyte"])

        retry_items: dict[int, BatchItem] = {}
        for entry in prepared:
            if entry.retry_item_id is None:
                continue
            item = db.get(BatchItem, entry.retry_item_id)
            if item is None or item.batch_id != batch_id:
                raise ValueError("retry item does not belong to the batch")
            if item.status not in {"failed", "interrupted"}:
                raise ValueError("retry item must be failed or interrupted")
            retry_items[item.id] = item

        max_batch_items = int(
            current_app.config.get("MAX_BATCH_ITEMS", 500)
        )
        if max_batch_items <= 0:
            raise RuntimeError("MAX_BATCH_ITEMS must be a positive integer")
        existing_items = db.scalar(
            select(func.count(BatchItem.id)).where(
                BatchItem.batch_id == batch_id
            )
        )
        added_items = sum(
            entry.retry_item_id is None for entry in prepared
        )
        if int(existing_items or 0) + added_items > max_batch_items:
            raise ValueError(
                "a logical batch may contain at most "
                f"{max_batch_items} items"
            )

        for entry in prepared:
            retry_item = (
                retry_items.get(entry.retry_item_id)
                if entry.retry_item_id is not None
                else None
            )
            if entry.serial is None or entry.channel is None:
                item = _store_batch_item(
                    db,
                    batch_id=batch_id,
                    retry_item=retry_item,
                    filename=entry.filename,
                    source_id=None,
                    run_id=None,
                    status="failed",
                    error=entry.error,
                )
                admitted_item_ids.append(item.id)
                continue

            source = _new_source(
                company_id=company_id,
                batch_id=batch_id,
                profile_id=profile_id,
                entry=entry,
            )
            db.add(source)
            db.flush()
            option_error = entry.error if not entry.options_valid else None
            try:
                if option_error is not None:
                    raise ValueError(option_error)
                effective_alpha, effective_revision_id, calibrated = _resolve_calibration(
                    db,
                    company_id=company_id,
                    serial=entry.serial,
                    channel=entry.channel,
                    alpha_mode=entry.alpha_mode,
                    revision_id=entry.revision_id,
                    alpha=entry.alpha,
                )
            except ValueError as exc:
                item = _store_batch_item(
                    db,
                    batch_id=batch_id,
                    retry_item=retry_item,
                    filename=entry.filename,
                    source_id=source.id,
                    run_id=None,
                    status="failed",
                    error=str(exc),
                )
                admitted_item_ids.append(item.id)
                continue
            initial_status = "failed" if entry.error is not None else "pending"
            run = AnalysisRun(
                source_id=source.id,
                company_id=company_id,
                parent_id=None,
                profile_id=profile_id,
                profile_name=profile_name,
                alpha=effective_alpha,
                alpha_mode=entry.alpha_mode,
                revision_id=effective_revision_id,
                concentration=entry.concentration,
                version=PRODUCER_VERSION,
                repairs=entry.parsed.repairs if entry.parsed is not None else [],
                result=None,
                status=initial_status,
                error=entry.error,
            )
            db.add(run)
            db.flush()
            item = _store_batch_item(
                db,
                batch_id=batch_id,
                retry_item=retry_item,
                filename=entry.filename,
                source_id=source.id,
                run_id=run.id,
                status=initial_status,
                error=entry.error,
            )
            admitted_item_ids.append(item.id)
            if entry.parsed is not None:
                work_items.append(
                    _AnalysisWork(
                        run_id=run.id,
                        item_id=item.id,
                        log=entry.parsed,
                        alpha=effective_alpha,
                        calibrated=calibrated,
                        settings=pinned_settings,
                        member=_analysis_member(
                            run,
                            source,
                            batch_id=batch.id,
                            analyte=setting_pin.analyte,
                            notebook=notebook_snapshot,
                        ),
                    )
                )

    for work in work_items:
        _execute_analysis(work)
    if return_items:
        return batch_id, admitted_item_ids
    return batch_id


def reanalyze(
    run_id: int,
    profile_id: int | None,
    alpha_mode: str = "off",
    revision_id: int | None = None,
    alpha: float | None = None,
) -> int:
    """Create an immutable child run from the same stored source bytes."""
    run_id = _positive_id(run_id, "run_id")
    profile_id = _optional_positive_id(profile_id, "profile_id")
    if alpha_mode not in _ALLOWED_REANALYSIS_MODES:
        raise ValueError("alpha_mode must be off, latest, history, manual, or previous")
    revision_id = _optional_positive_id(revision_id, "revision_id")
    effective_manual_alpha = (
        _positive_number(alpha, "alpha") if alpha is not None else None
    )
    if alpha_mode == "history" and revision_id is None:
        raise ValueError("history mode requires revision_id")
    if alpha_mode == "manual" and effective_manual_alpha is None:
        raise ValueError("manual mode requires alpha")
    if alpha_mode != "history" and revision_id is not None:
        raise ValueError("revision_id is only valid in history mode")
    if alpha_mode != "manual" and effective_manual_alpha is not None:
        raise ValueError("alpha is only valid in manual mode")

    with write_session() as db:
        parent = db.get(AnalysisRun, run_id)
        if parent is None:
            raise ValueError("analysis run not found")
        require_write(db, parent.company_id)
        source = db.get(SourceLog, parent.source_id)
        if source is None or source.company_id != parent.company_id:
            raise ValueError("analysis source is unavailable")
        if source.batch_id is not None:
            batch = db.get(Batch, source.batch_id)
            if (
                batch is None
                or batch.company_id != source.company_id
                or batch.visibility == "deleted"
            ):
                raise ValueError("analysis source is unavailable")
        notebook_snapshot = _notebook_snapshot(db, source.batch_id)
        analyte = notebook_snapshot["analyte"]
        pinned_settings = (
            _current_setting_snapshots(db, parent.company_id, analyte)
            if analyte is not None
            else ()
        )
        profile_name = _validate_company_profile(
            db, parent.company_id, profile_id
        )
        effective_alpha, effective_revision_id, calibrated = _resolve_calibration(
            db,
            company_id=parent.company_id,
            serial=source.serial,
            channel=source.channel,
            alpha_mode=alpha_mode,
            revision_id=revision_id,
            alpha=effective_manual_alpha,
            previous=parent,
        )
        child = AnalysisRun(
            source_id=source.id,
            company_id=parent.company_id,
            parent_id=parent.id,
            profile_id=profile_id,
            profile_name=profile_name,
            alpha=effective_alpha,
            alpha_mode=alpha_mode,
            revision_id=effective_revision_id,
            concentration=source.concentration,
            version=PRODUCER_VERSION,
            repairs=[],
            result=None,
            status="pending",
            error=None,
        )
        db.add(child)
        db.flush()
        child_id = child.id
        filename = source.filename
        raw = source.raw_bytes
        member_snapshot = _analysis_member(
            child,
            source,
            batch_id=source.batch_id,
            analyte=analyte,
            notebook=notebook_snapshot,
        )

    try:
        parsed = parse_log(
            filename, raw, max_rows=int(current_app.config["MAX_ROWS"])
        )
    except Exception as exc:
        try:
            with write_session() as db:
                child = db.get(AnalysisRun, child_id)
                if child is None:
                    raise RuntimeError(
                        "analysis run disappeared during processing"
                    )
                require_write(db, child.company_id)
                child.status = "failed"
                child.error = _safe_error(exc)
        except Forbidden:
            _interrupt_analysis(child_id, None)
        return child_id

    try:
        with write_session() as db:
            child = db.get(AnalysisRun, child_id)
            if child is None:
                raise RuntimeError("analysis run disappeared during processing")
            require_write(db, child.company_id)
            child.repairs = parsed.repairs
    except Forbidden:
        _interrupt_analysis(child_id, None)
        return child_id

    _execute_analysis(
        _AnalysisWork(
            run_id=child_id,
            item_id=None,
            log=parsed,
            alpha=effective_alpha,
            calibrated=calibrated,
            settings=pinned_settings,
            member=member_snapshot,
        )
    )
    return child_id


def _validate_device_key(serial: object, channel: object) -> tuple[str, str]:
    if (
        not isinstance(serial, str)
        or len(serial) > 120
        or re.fullmatch(r"\d+", serial) is None
    ):
        raise ValueError("serial must contain digits only")
    if (
        not isinstance(channel, str)
        or len(channel) > 120
        or re.fullmatch(r"CH\d+", channel) is None
    ):
        raise ValueError("channel must use the CH<number> format")
    return serial, channel


def _next_revision(
    db: Session, *, company_id: int, serial: str, channel: str
) -> int:
    current = db.scalar(
        select(func.max(CalibrationRevision.revision)).where(
            CalibrationRevision.company_id == company_id,
            CalibrationRevision.serial == serial,
            CalibrationRevision.channel == channel,
        )
    )
    return int(current or 0) + 1


def publish_manual(
    company_id: int,
    profile_id: int | None,
    serial: str,
    channel: str,
    alpha: float,
    reason: str = "",
) -> int:
    """Append a manual calibration revision for one device channel."""
    company_id = _positive_id(company_id, "company_id")
    profile_id = _optional_positive_id(profile_id, "profile_id")
    serial, channel = _validate_device_key(serial, channel)
    alpha = _positive_number(alpha, "alpha")
    if not isinstance(reason, str):
        raise ValueError("reason must be text")
    reason = reason.strip()

    with write_session() as db:
        require_write(db, company_id)
        _validate_company_profile(db, company_id, profile_id)
        record = CalibrationRevision(
            company_id=company_id,
            serial=serial,
            channel=channel,
            revision=_next_revision(
                db, company_id=company_id, serial=serial, channel=channel
            ),
            alpha=alpha,
            mode="manual",
            n=0,
            sd=None,
            reason=reason,
            producer_version=PRODUCER_VERSION,
            profile_id=profile_id,
        )
        db.add(record)
        db.flush()
        return record.id


def publish_blank(
    company_id: int,
    profile_id: int | None,
    entries: list[dict[str, Any]],
) -> list[int]:
    """Publish one calibration revision per device channel from blank logs."""
    company_id = _positive_id(company_id, "company_id")
    profile_id = _optional_positive_id(profile_id, "profile_id")
    checked = _bounded_entries(entries)
    max_rows = int(current_app.config["MAX_ROWS"])
    grouped: dict[tuple[str, str], list[tuple[_PreparedEntry, dict[str, float]]]] = {}

    for entry in checked:
        filename, serial, channel = _filename_identity(entry["filename"])
        try:
            parsed = parse_log(filename, entry["raw"], max_rows=max_rows)
            member_result = calibration_member(parsed)
        except Exception as exc:
            raise ValueError(
                f"{filename} cannot be used for blank calibration: {_safe_error(exc)}"
            ) from exc
        prepared = _PreparedEntry(
            filename=filename,
            raw=entry["raw"],
            retry_item_id=None,
            concentration=None,
            alpha_mode="latest",
            revision_id=None,
            alpha=None,
            serial=serial,
            channel=channel,
            parsed=parsed,
            error=None,
        )
        grouped.setdefault((serial, channel), []).append(
            (prepared, member_result)
        )

    aggregates: dict[tuple[str, str], dict[str, float | int]] = {}
    for key, members in grouped.items():
        aggregates[key] = group_calibration([result for _, result in members])

    revision_ids: list[int] = []
    with write_session() as db:
        require_write(db, company_id)
        _validate_company_profile(db, company_id, profile_id)
        for (serial, channel), members in grouped.items():
            aggregate = aggregates[(serial, channel)]
            revision = CalibrationRevision(
                company_id=company_id,
                serial=serial,
                channel=channel,
                revision=_next_revision(
                    db,
                    company_id=company_id,
                    serial=serial,
                    channel=channel,
                ),
                alpha=float(aggregate["alpha"]),
                mode="blank",
                n=int(aggregate["n"]),
                sd=float(aggregate["sd"]),
                reason="",
                producer_version=PRODUCER_VERSION,
                profile_id=profile_id,
            )
            db.add(revision)
            db.flush()
            revision_ids.append(revision.id)

            for entry, result in members:
                source = _new_source(
                    company_id=company_id,
                    batch_id=None,
                    profile_id=profile_id,
                    entry=entry,
                )
                db.add(source)
                db.flush()
                provenance: dict[str, object] = dict(result)
                provenance["repairs"] = entry.parsed.repairs
                db.add(
                    CalibrationMember(
                        revision_id=revision.id,
                        source_id=source.id,
                        result=provenance,
                    )
                )
    return revision_ids


def set_concentration(source_id: int, value: float | None) -> None:
    """Update only the source annotation; existing run snapshots stay immutable."""
    source_id = _positive_id(source_id, "source_id")
    concentration = _concentration(value)
    with write_session() as db:
        source = db.get(SourceLog, source_id)
        if source is None:
            raise ValueError("source log not found")
        require_write(db, source.company_id)
        if source.batch_id is not None:
            batch = db.get(Batch, source.batch_id)
            if (
                batch is None
                or batch.company_id != source.company_id
                or batch.visibility == "deleted"
            ):
                raise ValueError("source log not found")
        source.concentration = concentration


def backfill_experimental_indices() -> None:
    """Add the default versioned candidate to historical successful runs."""
    last_run_id = 0
    while True:
        with db_session() as db:
            rows = db.execute(
                select(AnalysisRun.id, AnalysisRun.result)
                .outerjoin(
                    ExperimentalIndex,
                    and_(
                        ExperimentalIndex.run_id == AnalysisRun.id,
                        ExperimentalIndex.method_version == METHOD_VERSION,
                    ),
                )
                .where(
                    AnalysisRun.id > last_run_id,
                    AnalysisRun.status == "succeeded",
                    ExperimentalIndex.run_id.is_(None),
                )
                .order_by(AnalysisRun.id)
                .limit(_EXPERIMENTAL_BACKFILL_BATCH_SIZE)
            ).all()
            snapshots = [(int(row[0]), row[1]) for row in rows]

        if not snapshots:
            return

        records = []
        for run_id, result in snapshots:
            records.append(
                {
                    "run_id": run_id,
                    "method_version": METHOD_VERSION,
                    **_default_experimental_candidate(result),
                    "created_at": utc_now(),
                }
            )

        statement = sqlite_insert(ExperimentalIndex).on_conflict_do_nothing(
            index_elements=["run_id", "method_version"]
        )
        with write_session() as db:
            db.execute(statement, records)
        last_run_id = snapshots[-1][0]


def recover_interrupted() -> None:
    """Mark incomplete work interrupted without attempting it a second time."""
    # Startup recovery is an internal operation: no request session exists from
    # which require_write could obtain a company grant.
    with write_session() as db:
        runs = db.scalars(
            select(AnalysisRun).where(
                AnalysisRun.status.in_(("pending", "running"))
            )
        ).all()
        for run in runs:
            run.status = "interrupted"
            run.result = None
            run.error = _INTERRUPTED_ERROR

        items = db.scalars(
            select(BatchItem).where(
                BatchItem.status.in_(("pending", "running"))
            )
        ).all()
        for item in items:
            item.status = "interrupted"
            item.error = _INTERRUPTED_ERROR


__all__ = [
    "backfill_experimental_indices",
    "create_analysis_batch",
    "get_default_experimental",
    "publish_blank",
    "publish_manual",
    "reanalyze",
    "recover_interrupted",
    "set_batch_memo",
    "set_batch_visibility",
    "set_concentration",
    "upload_analysis",
]
