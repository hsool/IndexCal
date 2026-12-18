from __future__ import annotations

from collections import OrderedDict, deque
from dataclasses import dataclass, field
from math import isfinite
from threading import Lock
from time import monotonic, time

from flask import abort, current_app, has_request_context, request, session
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from werkzeug.security import check_password_hash, generate_password_hash

from .basis import create_initial_basis
from .db import db_session, write_session
from .models import Company, OperatorCredential, Profile

MAX_NAME_LENGTH = 120
MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 256
MAX_SQLITE_ID = (1 << 63) - 1

_WRITE_GRANT_KEY = "indexcal_write_grant"
_OPERATOR_GRANT_KEY = "indexcal_operator_grant"
_DEFAULT_GRANT_TTL_SECONDS = 30 * 60
_MAX_GRANT_TTL_SECONDS = 24 * 60 * 60
_MAX_FAILURES = 5
_FAILURE_WINDOW_SECONDS = 5 * 60
_LOCKOUT_SECONDS = 5 * 60
_MAX_ATTEMPT_KEYS = 4096
_DUMMY_PASSWORD_HASH = generate_password_hash("indexcal-dummy-password")


@dataclass
class _AttemptState:
    failures: deque[float] = field(default_factory=deque)
    blocked_until: float = 0.0


_attempts: OrderedDict[tuple[int, str], _AttemptState] = OrderedDict()
_attempts_lock = Lock()
_operator_attempts: dict[str, _AttemptState] = {}
_operator_attempts_lock = Lock()


def _positive_int(value: object) -> int | None:
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not 1 <= value <= MAX_SQLITE_ID
    ):
        return None
    return value


def _require_positive_int(value: object, label: str) -> int:
    parsed = _positive_int(value)
    if parsed is None:
        raise ValueError(f"{label} must be a positive integer")
    return parsed


def _validate_name(value: object, label: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{label} must be text")
    name = value.strip()
    if not name:
        raise ValueError(f"{label} is required")
    if len(name) > MAX_NAME_LENGTH:
        raise ValueError(f"{label} must be at most {MAX_NAME_LENGTH} characters")
    if any(ord(character) < 32 or ord(character) == 127 for character in name):
        raise ValueError(f"{label} cannot contain control characters")
    return name


def _validate_new_password(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("password must be text")
    if not MIN_PASSWORD_LENGTH <= len(value) <= MAX_PASSWORD_LENGTH:
        raise ValueError(
            f"password must be {MIN_PASSWORD_LENGTH} to {MAX_PASSWORD_LENGTH} characters"
        )
    if value.isspace() or "\x00" in value:
        raise ValueError("password is not valid")
    return value


def _password_candidate(value: object) -> str | None:
    if not isinstance(value, str) or not 1 <= len(value) <= MAX_PASSWORD_LENGTH:
        return None
    return value


def _client_ip() -> str:
    if not has_request_context():
        return "<no-request>"
    return request.remote_addr or "<unknown>"


def _attempt_key(company_id: int) -> tuple[int, str]:
    return company_id, _client_ip()


def _attempt_allowed(key: tuple[int, str]) -> bool:
    now = monotonic()
    with _attempts_lock:
        state = _attempts.get(key)
        if state is None:
            return True
        _attempts.move_to_end(key)
        if state.blocked_until > now:
            return False
        state.blocked_until = 0.0
        while state.failures and now - state.failures[0] > _FAILURE_WINDOW_SECONDS:
            state.failures.popleft()
        if not state.failures:
            _attempts.pop(key, None)
        return True


def _record_failure(key: tuple[int, str]) -> None:
    now = monotonic()
    with _attempts_lock:
        state = _attempts.setdefault(key, _AttemptState())
        _attempts.move_to_end(key)
        while state.failures and now - state.failures[0] > _FAILURE_WINDOW_SECONDS:
            state.failures.popleft()
        state.failures.append(now)
        if len(state.failures) >= _MAX_FAILURES:
            state.failures.clear()
            state.blocked_until = now + _LOCKOUT_SECONDS
        while len(_attempts) > _MAX_ATTEMPT_KEYS:
            _attempts.popitem(last=False)


def _record_success(key: tuple[int, str]) -> None:
    with _attempts_lock:
        _attempts.pop(key, None)


def _grant_ttl_seconds() -> int:
    ttl = int(
        current_app.config.get(
            "WRITE_GRANT_TTL_SECONDS", _DEFAULT_GRANT_TTL_SECONDS
        )
    )
    if not 1 <= ttl <= _MAX_GRANT_TTL_SECONDS:
        raise RuntimeError(
            f"WRITE_GRANT_TTL_SECONDS must be between 1 and {_MAX_GRANT_TTL_SECONDS}"
        )
    return ttl


def _clear_grant() -> None:
    session.pop(_WRITE_GRANT_KEY, None)


def _clear_operator_grant() -> None:
    session.pop(_OPERATOR_GRANT_KEY, None)


def create_company(name: str, password: str) -> int:
    company_name = _validate_name(name, "company name")
    new_password = _validate_new_password(password)
    password_hash = generate_password_hash(new_password)

    with write_session() as db:
        company = Company(name=company_name, password_hash=password_hash)
        db.add(company)
        try:
            db.flush()
        except IntegrityError as exc:
            if str(exc.orig) == "UNIQUE constraint failed: companies.name":
                raise ValueError("company name already exists") from exc
            raise
        create_initial_basis(db, company_id=company.id, comparison_ready=True)
        return company.id


def unlock(company_id: int, password: str) -> bool:
    """Verify a company password and install a time-limited signed-session grant.

    Failed checks are limited to five per company and remote IP in five minutes,
    followed by a five-minute lockout. The thread-safe limiter is process-local
    and capped at 4096 company/IP keys to bound memory use.
    """
    parsed_company_id = _positive_int(company_id)
    if parsed_company_id is None:
        return False

    key = _attempt_key(parsed_company_id)
    if not _attempt_allowed(key):
        return False

    candidate = _password_candidate(password)
    with db_session() as db:
        company = db.get(Company, parsed_company_id)
        password_hash = (
            company.password_hash if company is not None else _DUMMY_PASSWORD_HASH
        )
        valid = candidate is not None and check_password_hash(
            password_hash, candidate
        )

    if not valid or company is None:
        _record_failure(key)
        return False

    _record_success(key)
    session[_WRITE_GRANT_KEY] = {
        "company_id": company.id,
        "credential_epoch": company.credential_epoch,
        "expires_at": time() + _grant_ttl_seconds(),
    }
    session.modified = True
    return True


def lock() -> None:
    _clear_grant()


def configure_operator_password(password: str | None) -> None:
    """Apply an explicit startup password without rotating unchanged grants."""
    if password is None:
        return
    if password:
        try:
            _validate_new_password(password)
        except ValueError as exc:
            raise RuntimeError(f"Invalid OPERATOR_PASSWORD: {exc}") from None

    with write_session() as db:
        credential = db.get(OperatorCredential, 1)
        if not password:
            if credential is not None and credential.password_hash is not None:
                credential.password_hash = None
                credential.credential_epoch += 1
            return
        if credential is not None and credential.password_hash is not None:
            if check_password_hash(credential.password_hash, password):
                return

        password_hash = generate_password_hash(password)
        if credential is None:
            db.add(OperatorCredential(id=1, password_hash=password_hash))
        else:
            credential.password_hash = password_hash
            credential.credential_epoch += 1


def unlock_operator(password: str) -> bool:
    """Verify the operator credential and install its own session grant."""
    key = _client_ip()
    # Operator logins are infrequent. Serialize verification and accounting so
    # in-flight checks cannot exceed the separate operator failure budget.
    with _operator_attempts_lock:
        now = monotonic()
        for ip, previous in list(_operator_attempts.items()):
            while previous.failures and now - previous.failures[0] > _FAILURE_WINDOW_SECONDS:
                previous.failures.popleft()
            if not previous.failures and previous.blocked_until <= now:
                del _operator_attempts[ip]
        state = _operator_attempts.get(key)
        if state is None:
            if len(_operator_attempts) >= _MAX_ATTEMPT_KEYS:
                return False
            state = _operator_attempts[key] = _AttemptState()
        if state.blocked_until > now:
            return False
        candidate = _password_candidate(password)
        with db_session() as db:
            credential = db.get(OperatorCredential, 1)
            password_hash = (
                credential.password_hash
                if credential is not None and credential.password_hash is not None
                else _DUMMY_PASSWORD_HASH
            )
            valid = candidate is not None and check_password_hash(password_hash, candidate)
        if not valid or credential is None or credential.password_hash is None:
            state.failures.append(monotonic())
            if len(state.failures) >= _MAX_FAILURES:
                state.failures.clear()
                state.blocked_until = monotonic() + _LOCKOUT_SECONDS
            return False
        del _operator_attempts[key]
    session[_OPERATOR_GRANT_KEY] = {
        "credential_epoch": credential.credential_epoch,
        "expires_at": time() + _grant_ttl_seconds(),
    }
    session.modified = True
    return True


def lock_operator() -> None:
    _clear_operator_grant()


def can_write(db: Session, company_id: int) -> bool:
    parsed_company_id = _positive_int(company_id)
    if parsed_company_id is None:
        return False

    grant = session.get(_WRITE_GRANT_KEY)
    if not isinstance(grant, dict):
        if grant is not None:
            _clear_grant()
        return False

    grant_company_id = _positive_int(grant.get("company_id"))
    grant_epoch = _positive_int(grant.get("credential_epoch"))
    expires_at = grant.get("expires_at")
    if (
        grant_company_id is None
        or grant_epoch is None
        or isinstance(expires_at, bool)
        or not isinstance(expires_at, (int, float))
        or not isfinite(expires_at)
    ):
        _clear_grant()
        return False
    if expires_at <= time():
        _clear_grant()
        return False
    if grant_company_id != parsed_company_id:
        return False

    actual_epoch = db.execute(
        select(Company.credential_epoch).where(Company.id == parsed_company_id)
    ).scalar_one_or_none()
    if actual_epoch is None or actual_epoch != grant_epoch:
        _clear_grant()
        return False
    return True


def current_company_grant(db: Session) -> int | None:
    grant = session.get(_WRITE_GRANT_KEY)
    if not isinstance(grant, dict):
        if grant is not None:
            _clear_grant()
        return None

    company_id = _positive_int(grant.get("company_id"))
    if company_id is None:
        _clear_grant()
        return None
    if not can_write(db, company_id):
        return None
    return company_id


def can_operate(db: Session) -> bool:
    grant = session.get(_OPERATOR_GRANT_KEY)
    if not isinstance(grant, dict):
        if grant is not None:
            _clear_operator_grant()
        return False

    grant_epoch = _positive_int(grant.get("credential_epoch"))
    expires_at = grant.get("expires_at")
    if (
        grant_epoch is None
        or isinstance(expires_at, bool)
        or not isinstance(expires_at, (int, float))
        or not isfinite(expires_at)
    ):
        _clear_operator_grant()
        return False
    if expires_at <= time():
        _clear_operator_grant()
        return False

    credential = db.get(OperatorCredential, 1)
    if (
        credential is None
        or credential.password_hash is None
        or credential.credential_epoch != grant_epoch
    ):
        _clear_operator_grant()
        return False
    return True


def require_write(db: Session, company_id: int) -> None:
    if not can_write(db, company_id):
        abort(403)


def require_operator(db: Session) -> None:
    if not can_operate(db):
        abort(403)


def rotate_password(company_id: int, current: str, new: str) -> None:
    parsed_company_id = _require_positive_int(company_id, "company_id")
    new_password = _validate_new_password(new)
    candidate = _password_candidate(current)
    key = _attempt_key(parsed_company_id)
    if candidate is None or not _attempt_allowed(key):
        _record_failure(key)
        abort(403)

    with write_session() as db:
        company = db.get(Company, parsed_company_id)
        password_hash = (
            company.password_hash if company is not None else _DUMMY_PASSWORD_HASH
        )
        if not check_password_hash(password_hash, candidate) or company is None:
            _record_failure(key)
            abort(403)
        _record_success(key)
        company.password_hash = generate_password_hash(new_password)
        company.credential_epoch += 1
        db.flush()
    lock()


def create_profile(company_id: int, name: str) -> int:
    parsed_company_id = _require_positive_int(company_id, "company_id")
    profile_name = _validate_name(name, "profile name")

    try:
        with write_session() as db:
            require_write(db, parsed_company_id)
            profile = Profile(company_id=parsed_company_id, name=profile_name)
            db.add(profile)
            db.flush()
            profile_id = profile.id
    except IntegrityError as exc:
        raise ValueError("profile name already exists for this company") from exc
    return profile_id


def rename_profile(company_id: int, profile_id: int, name: str) -> None:
    parsed_company_id = _require_positive_int(company_id, "company_id")
    parsed_profile_id = _require_positive_int(profile_id, "profile_id")
    profile_name = _validate_name(name, "profile name")

    try:
        with write_session() as db:
            require_write(db, parsed_company_id)
            profile = db.execute(
                select(Profile).where(
                    Profile.id == parsed_profile_id,
                    Profile.company_id == parsed_company_id,
                )
            ).scalar_one_or_none()
            if profile is None:
                abort(404)
            profile.name = profile_name
            db.flush()
    except IntegrityError as exc:
        raise ValueError("profile name already exists for this company") from exc
