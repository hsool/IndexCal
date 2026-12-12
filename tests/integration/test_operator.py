import sqlite3

import pytest
from flask import session
from werkzeug.exceptions import Forbidden
from werkzeug.security import check_password_hash, generate_password_hash

from indexcal import admin, auth
from indexcal import create_app
from indexcal.auth import (
    can_operate,
    can_write,
    create_company,
    current_company_grant,
    lock,
    lock_operator,
    require_operator,
    unlock,
    unlock_operator,
)
from indexcal.db import db_session, write_session
from indexcal.models import OperatorCredential


def make_app(tmp_path):
    return create_app(
        {
            "TESTING": True,
            "SECRET_KEY": "operator-test-secret",
            "COOKIE_SECURE": False,
            "DATA_DIR": tmp_path,
            "DATABASE_PATH": tmp_path / "indexcal.sqlite3",
        }
    )


def enable_operator(password):
    with write_session() as db:
        db.add(
            OperatorCredential(
                id=1,
                password_hash=generate_password_hash(password),
            )
        )


def test_operator_and_company_grants_are_separate(tmp_path):
    app = make_app(tmp_path)
    with app.app_context():
        company_id = create_company("Grant separation", "company-password")
        enable_operator("operator-password")

        with app.test_request_context():
            assert unlock(company_id, "company-password")
            with db_session() as db:
                assert can_write(db, company_id)
                assert current_company_grant(db) == company_id
                assert not can_operate(db)

            assert unlock_operator("operator-password")
            with db_session() as db:
                assert can_write(db, company_id)
                assert can_operate(db)

            lock_operator()
            with db_session() as db:
                assert can_write(db, company_id)
                assert not can_operate(db)

            assert unlock_operator("operator-password")
            lock()
            with db_session() as db:
                assert current_company_grant(db) is None
                assert can_operate(db)


def test_operator_is_disabled_when_unset_and_epoch_revokes_grant(tmp_path):
    app = make_app(tmp_path)
    with app.app_context(), app.test_request_context():
        assert not unlock_operator("not-configured")
        with db_session() as db:
            assert not can_operate(db)
            with pytest.raises(Forbidden):
                require_operator(db)

        enable_operator("operator-password")
        assert unlock_operator("operator-password")
        with db_session() as db:
            assert can_operate(db)

        with write_session() as db:
            credential = db.get(OperatorCredential, 1)
            credential.credential_epoch += 1

        with db_session() as db:
            assert not can_operate(db)
        assert "indexcal_operator_grant" not in session


def test_admin_sets_and_disables_operator_password(tmp_path, monkeypatch):
    app = make_app(tmp_path)
    database = tmp_path / "indexcal.sqlite3"
    monkeypatch.setattr(admin, "database_path", lambda: database)
    answers = iter(("local-operator-password", "local-operator-password"))
    monkeypatch.setattr(admin, "getpass", lambda _prompt: next(answers))

    admin.set_operator_password()

    with sqlite3.connect(database) as db:
        password_hash, first_epoch = db.execute(
            "SELECT password_hash, credential_epoch "
            "FROM operator_credentials WHERE id=1"
        ).fetchone()
    assert check_password_hash(password_hash, "local-operator-password")

    with app.app_context(), app.test_request_context():
        assert unlock_operator("local-operator-password")
        admin.disable_operator()
        with db_session() as db:
            assert not can_operate(db)

    with sqlite3.connect(database) as db:
        password_hash, second_epoch = db.execute(
            "SELECT password_hash, credential_epoch "
            "FROM operator_credentials WHERE id=1"
        ).fetchone()
    assert password_hash is None
    assert second_epoch == first_epoch + 1


def test_operator_failure_budget_is_separate_and_expires(tmp_path, monkeypatch):
    app = make_app(tmp_path)
    now = [100.0]
    monkeypatch.setattr(auth, 'monotonic', lambda: now[0])
    monkeypatch.setattr(auth, '_operator_attempts', {})
    with app.app_context(), app.test_request_context():
        enable_operator('operator-password')
        company_id = create_company('Independent grant', 'company-password')
        for _ in range(auth._MAX_FAILURES):
            assert not unlock_operator('incorrect')
        assert not unlock_operator('operator-password')
        assert unlock(company_id, 'company-password')
        now[0] += auth._LOCKOUT_SECONDS + 1
        assert unlock_operator('operator-password')


def test_environment_operator_password_lifecycle(tmp_path, monkeypatch):
    monkeypatch.setattr(auth, '_operator_attempts', {})
    monkeypatch.setenv('OPERATOR_PASSWORD', 'initial-operator-password')
    app = make_app(tmp_path)

    def credential_state(application):
        with application.app_context(), db_session() as db:
            row = db.get(OperatorCredential, 1)
            return row.password_hash, row.credential_epoch

    first_hash, first_epoch = credential_state(app)
    assert first_hash != 'initial-operator-password'
    assert check_password_hash(first_hash, 'initial-operator-password')

    with app.app_context(), app.test_request_context():
        company_id = create_company('Independent workspace', 'company-password')
        assert unlock(company_id, 'company-password')
        assert unlock_operator('initial-operator-password')

        unchanged = make_app(tmp_path)
        assert credential_state(unchanged) == (first_hash, first_epoch)
        with db_session() as db:
            assert can_operate(db)

        monkeypatch.delenv('OPERATOR_PASSWORD')
        assert credential_state(make_app(tmp_path)) == (first_hash, first_epoch)

        monkeypatch.setenv('OPERATOR_PASSWORD', 'changed-operator-password')
        changed = make_app(tmp_path)
        new_hash, new_epoch = credential_state(changed)
        assert new_epoch == first_epoch + 1
        assert check_password_hash(new_hash, 'changed-operator-password')
        assert not check_password_hash(new_hash, 'initial-operator-password')
        with db_session() as db:
            assert not can_operate(db)
            assert can_write(db, company_id)
        assert unlock_operator('changed-operator-password')

        monkeypatch.setenv('OPERATOR_PASSWORD', '')
        disabled = make_app(tmp_path)
        assert credential_state(disabled) == (None, new_epoch + 1)
        assert credential_state(make_app(tmp_path)) == (None, new_epoch + 1)
        with db_session() as db:
            assert not can_operate(db)
            assert can_write(db, company_id)
        assert not unlock_operator('changed-operator-password')


@pytest.mark.parametrize('invalid_password', ['short', ' ' * 12, 'a' * 257])
def test_invalid_environment_operator_password_does_not_replace_existing(tmp_path, monkeypatch, invalid_password):
    monkeypatch.setenv('OPERATOR_PASSWORD', 'existing-operator-password')
    app = make_app(tmp_path)
    with app.app_context(), db_session() as db:
        credential = db.get(OperatorCredential, 1)
        previous = (credential.password_hash, credential.credential_epoch)

    monkeypatch.setenv('OPERATOR_PASSWORD', invalid_password)
    with pytest.raises(RuntimeError, match='Invalid OPERATOR_PASSWORD') as error:
        make_app(tmp_path)
    assert invalid_password not in str(error.value)
    with app.app_context(), db_session() as db:
        credential = db.get(OperatorCredential, 1)
        assert (credential.password_hash, credential.credential_epoch) == previous
