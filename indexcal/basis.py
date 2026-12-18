from __future__ import annotations

from dataclasses import dataclass
from math import isfinite

from sqlalchemy import select
from sqlalchemy.orm import Session

from .calc.experimental import DEFAULT_GAMMA, DEFAULT_SOFT_LAMBDA, METHOD_VERSION
from .models import (
    BasisRevision,
    CalibrationRevision,
    Company,
    CompanyBasisState,
)


@dataclass(frozen=True, slots=True)
class EffectiveCalibration:
    serial: str
    channel: str
    revision_id: int
    revision: int
    alpha: float
    mode: str
    producer_version: str
    created_at: str


@dataclass(frozen=True, slots=True)
class ConfirmedBasis:
    basis_id: int
    company_id: int
    revision: int
    calibrations: tuple[EffectiveCalibration, ...]
    gamma: float
    soft_lambda: float
    method_version: str
    comparison_ready: bool
    created_at: str

    def calibration_for(
        self, serial: str, channel: str
    ) -> EffectiveCalibration | None:
        """Return the registered effective calibration, or None for α=1 unregistered."""
        return next(
            (
                calibration
                for calibration in self.calibrations
                if calibration.serial == serial and calibration.channel == channel
            ),
            None,
        )


def _current_calibrations(db: Session, company_id: int) -> list[dict[str, object]]:
    rows = db.scalars(
        select(CalibrationRevision)
        .where(CalibrationRevision.company_id == company_id)
        .order_by(
            CalibrationRevision.serial,
            CalibrationRevision.channel,
            CalibrationRevision.revision.desc(),
            CalibrationRevision.id.desc(),
        )
    ).all()
    selected: dict[tuple[str, str], CalibrationRevision] = {}
    for row in rows:
        selected.setdefault((row.serial, row.channel), row)
    return [
        {
            "serial": row.serial,
            "channel": row.channel,
            "revision_id": row.id,
            "revision": row.revision,
            "alpha": row.alpha,
            "mode": row.mode,
            "producer_version": row.producer_version,
            "created_at": row.created_at,
        }
        for row in selected.values()
    ]


def current_calibration_snapshot(
    db: Session, company_id: int
) -> list[dict[str, object]]:
    """Capture and validate the effective calibration set in the caller's transaction."""
    calibrations = _current_calibrations(db, company_id)
    _deserialize_calibrations(calibrations)
    return calibrations


def validate_basis_parameters(
    *,
    calibrations: object,
    gamma: object,
    soft_lambda: object,
    method_version: object,
) -> None:
    """Validate values before an immutable basis revision is persisted."""
    _deserialize_calibrations(calibrations)
    if isinstance(gamma, bool) or not isinstance(gamma, (int, float)):
        raise ValueError("gamma must be a finite number from 0 to 1")
    if not isfinite(float(gamma)) or not 0 <= float(gamma) <= 1:
        raise ValueError("gamma must be a finite number from 0 to 1")
    if isinstance(soft_lambda, bool) or not isinstance(
        soft_lambda, (int, float)
    ):
        raise ValueError("soft_lambda must be a finite number from 0 to 10")
    if not isfinite(float(soft_lambda)) or not 0 <= float(soft_lambda) <= 10:
        raise ValueError("soft_lambda must be a finite number from 0 to 10")
    if (
        not isinstance(method_version, str)
        or not method_version
        or len(method_version) > 64
    ):
        raise ValueError("method_version must be 1 to 64 characters")


def create_initial_basis(
    db: Session, *, company_id: int, comparison_ready: bool
) -> BasisRevision:
    """Create the sole initial confirmed basis inside the caller's transaction."""
    if db.get(Company, company_id) is None:
        raise RuntimeError(f"Cannot initialize basis for missing company {company_id}")
    if db.get(CompanyBasisState, company_id) is not None:
        raise RuntimeError(f"Company {company_id} basis is already initialized")
    existing_basis = db.scalar(
        select(BasisRevision.id)
        .where(BasisRevision.company_id == company_id)
        .limit(1)
    )
    if existing_basis is not None:
        raise RuntimeError(
            f"Company {company_id} has a basis revision without pointer state"
        )

    calibrations = current_calibration_snapshot(db, company_id)
    basis = BasisRevision(
        company_id=company_id,
        revision=1,
        calibrations=calibrations,
        gamma=DEFAULT_GAMMA,
        soft_lambda=DEFAULT_SOFT_LAMBDA,
        method_version=METHOD_VERSION,
    )
    db.add(basis)
    db.flush()
    db.add(
        CompanyBasisState(
            company_id=company_id,
            confirmed_basis_id=basis.id,
            candidate_basis_id=None,
            comparison_ready=int(comparison_ready),
        )
    )
    db.flush()
    return basis


def _required_text(item: dict[str, object], key: str) -> str:
    value = item.get(key)
    if not isinstance(value, str) or not value:
        raise RuntimeError(f"Confirmed basis calibration has invalid {key}")
    return value


def _required_positive_int(item: dict[str, object], key: str) -> int:
    value = item.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise RuntimeError(f"Confirmed basis calibration has invalid {key}")
    return value


def _required_alpha(item: dict[str, object]) -> float:
    value = item.get("alpha")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RuntimeError("Confirmed basis calibration has invalid alpha")
    alpha = float(value)
    if not isfinite(alpha) or alpha <= 0:
        raise RuntimeError("Confirmed basis calibration has invalid alpha")
    return alpha


def _deserialize_calibrations(value: object) -> tuple[EffectiveCalibration, ...]:
    if not isinstance(value, list):
        raise RuntimeError("Confirmed basis calibrations must be a list")
    calibrations: list[EffectiveCalibration] = []
    identities: set[tuple[str, str]] = set()
    for item in value:
        if not isinstance(item, dict):
            raise RuntimeError("Confirmed basis calibration must be an object")
        calibration = EffectiveCalibration(
            serial=_required_text(item, "serial"),
            channel=_required_text(item, "channel"),
            revision_id=_required_positive_int(item, "revision_id"),
            revision=_required_positive_int(item, "revision"),
            alpha=_required_alpha(item),
            mode=_required_text(item, "mode"),
            producer_version=_required_text(item, "producer_version"),
            created_at=_required_text(item, "created_at"),
        )
        identity = (calibration.serial, calibration.channel)
        if identity in identities:
            raise RuntimeError("Confirmed basis has duplicate device-channel calibration")
        identities.add(identity)
        calibrations.append(calibration)
    return tuple(calibrations)


def get_confirmed_basis(db: Session, company_id: int) -> ConfirmedBasis:
    """Read a company's confirmed basis without creating or repairing missing state."""
    state = db.get(CompanyBasisState, company_id)
    if state is None:
        raise RuntimeError(f"Company {company_id} basis state is missing")
    if type(state.comparison_ready) is not int or state.comparison_ready not in (0, 1):
        raise RuntimeError(f"Company {company_id} comparison readiness is invalid")
    return get_basis_revision(
        db,
        company_id=company_id,
        basis_id=state.confirmed_basis_id,
        comparison_ready=bool(state.comparison_ready),
    )


def get_basis_revision(
    db: Session,
    *,
    company_id: int,
    basis_id: int,
    comparison_ready: bool | None = None,
) -> ConfirmedBasis:
    """Read and validate one immutable basis revision pinned by stored work."""
    basis = db.get(BasisRevision, basis_id)
    if basis is None or basis.company_id != company_id:
        raise RuntimeError(f"Company {company_id} basis revision is invalid")
    if type(basis.revision) is not int or basis.revision < 1:
        raise RuntimeError(f"Company {company_id} basis revision number is invalid")
    if not isfinite(basis.gamma) or not 0 <= basis.gamma <= 1:
        raise RuntimeError(f"Company {company_id} basis gamma is invalid")
    if not isfinite(basis.soft_lambda) or not 0 <= basis.soft_lambda <= 10:
        raise RuntimeError(f"Company {company_id} basis soft lambda is invalid")
    if not basis.method_version:
        raise RuntimeError(f"Company {company_id} basis method version is missing")
    if comparison_ready is None:
        state = db.get(CompanyBasisState, company_id)
        if state is None:
            raise RuntimeError(f"Company {company_id} basis state is missing")
        if type(state.comparison_ready) is not int or state.comparison_ready not in (
            0,
            1,
        ):
            raise RuntimeError(
                f"Company {company_id} comparison readiness is invalid"
            )
        comparison_ready = bool(state.comparison_ready)
    return ConfirmedBasis(
        basis_id=basis.id,
        company_id=basis.company_id,
        revision=basis.revision,
        calibrations=_deserialize_calibrations(basis.calibrations),
        gamma=basis.gamma,
        soft_lambda=basis.soft_lambda,
        method_version=basis.method_version,
        comparison_ready=comparison_ready,
        created_at=basis.created_at,
    )
