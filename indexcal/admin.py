"""Local container administration; never exposed as HTTP routes."""
import argparse
from getpass import getpass
import os
from pathlib import Path
import sqlite3
import sys
import urllib.request

from werkzeug.security import generate_password_hash


def _read_new_password(label):
    first = getpass(f'New {label} password: ')
    second = getpass('Repeat password: ')
    if first != second or not 8 <= len(first) <= 256 or first.isspace() or '\x00' in first:
        raise ValueError('Passwords must match and contain 8–256 characters')
    return first


def _configured_database_path():
    return (Path(os.environ.get('DATA_DIR', './data')) / 'indexcal.sqlite3').resolve()


def database_path():
    path = _configured_database_path()
    if not path.is_file():
        raise ValueError(f'Existing database not found: {path}')
    return path


def backup(destination):
    source = database_path()
    destination = Path(destination).resolve()
    if source == destination:
        raise ValueError('The backup destination must differ from the database')
    fd = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    try:
        with sqlite3.connect(source.as_uri() + '?mode=ro', uri=True) as src, sqlite3.connect(destination) as dst:
            src.backup(dst)
            # A restored, read-only volume cannot create WAL sidecar files.
            if dst.execute('PRAGMA journal_mode=DELETE').fetchone()[0] != 'delete':
                raise RuntimeError('Backup could not leave WAL mode')
            if dst.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                raise RuntimeError('Backup integrity check failed')
    except BaseException:
        destination.unlink(missing_ok=True)
        raise
    print(f'Backup created: {destination}')


def check_database(*, quiet=False, integrity=True):
    from .db import SCHEMA_VERSION

    source = database_path()
    with sqlite3.connect(source.as_uri() + '?mode=ro', uri=True, timeout=10) as db:
        db.execute('PRAGMA query_only = ON')
        if integrity:
            rows = db.execute('PRAGMA quick_check').fetchall()
            if rows != [('ok',)]:
                details = '; '.join(str(row[0]) for row in rows)
                raise RuntimeError(f'Database quick check failed: {details}')
        version = db.execute(
            'SELECT version FROM indexcal_schema_version WHERE singleton=1'
        ).fetchone()
    found = version[0] if version is not None else None
    if found != SCHEMA_VERSION:
        raise RuntimeError(
            f'IndexCal schema version {found!r} is not the required '
            f'version {SCHEMA_VERSION}; stop writers, back up, and run upgrade'
        )
    if not quiet:
        detail = ', quick_check ok' if integrity else ''
        print(f'Database OK: {source} (schema {found}{detail})')


def upgrade_database():
    from flask import Flask

    from .db import SCHEMA_VERSION, init_db

    source = database_path()
    app = Flask('indexcal-upgrade')
    app.config.update(DATA_DIR=str(source.parent), DATABASE_PATH=str(source))
    engine = init_db(app, upgrade=True)
    engine.dispose()
    check_database(quiet=True)
    print(f'Database upgraded: {source} (schema {SCHEMA_VERSION})')


def run_web():
    source = _configured_database_path()
    if source.exists():
        check_database(quiet=True)
    command = [
        sys.executable,
        '-m',
        'gunicorn',
        '--bind=0.0.0.0:8000',
        '--workers=1',
        '--threads=4',
        '--timeout=120',
        '--access-logfile=-',
        '--error-logfile=-',
        'indexcal:create_app()',
    ]
    os.execv(command[0], command)


def healthcheck():
    arguments = Path('/proc/1/cmdline').read_bytes().split(b'\0')
    if b'basis-worker' in arguments:
        check_database(quiet=True, integrity=False)
        return
    with urllib.request.urlopen(
        'http://127.0.0.1:8000/healthz', timeout=3
    ) as response:
        if response.status != 200:
            raise RuntimeError(f'Web health check returned HTTP {response.status}')


def reset_password(company_id):
    hashed = generate_password_hash(_read_new_password('company edit'))
    with sqlite3.connect(database_path(), timeout=10) as db:
        db.execute('BEGIN IMMEDIATE')
        cursor = db.execute('UPDATE companies SET password_hash=?, credential_epoch=credential_epoch+1 WHERE id=?', (hashed, company_id))
        if cursor.rowcount != 1:
            raise ValueError('Company not found')
    print('Company password reset; existing edit grants revoked.')


def set_operator_password():
    hashed = generate_password_hash(_read_new_password('operator'))
    with sqlite3.connect(database_path(), timeout=10) as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute(
            '''
            INSERT INTO operator_credentials (id, password_hash, credential_epoch)
            VALUES (1, ?, 1)
            ON CONFLICT(id) DO UPDATE SET
                password_hash=excluded.password_hash,
                credential_epoch=operator_credentials.credential_epoch+1
            ''',
            (hashed,),
        )
    print('Operator password set; existing operator grants revoked.')


def disable_operator():
    with sqlite3.connect(database_path(), timeout=10) as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute(
            '''
            INSERT INTO operator_credentials (id, password_hash, credential_epoch)
            VALUES (1, NULL, 1)
            ON CONFLICT(id) DO UPDATE SET
                password_hash=NULL,
                credential_epoch=operator_credentials.credential_epoch+1
            '''
        )
    print('Operator web access disabled; existing operator grants revoked.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('web')
    sub.add_parser('upgrade')
    sub.add_parser('check')
    sub.add_parser('healthcheck')
    b = sub.add_parser('backup')
    b.add_argument('destination')
    r = sub.add_parser('reset-password')
    r.add_argument('company_id', type=int)
    sub.add_parser('set-operator-password')
    sub.add_parser('disable-operator')
    w = sub.add_parser('basis-worker')
    w.add_argument('--owner')
    w.add_argument('--company-id', type=int)
    w.add_argument('--once', action='store_true')
    w.add_argument('--lease-seconds', type=float, default=60)
    w.add_argument('--heartbeat-seconds', type=float, default=15)
    w.add_argument('--retry-after-seconds', type=float, default=5)
    w.add_argument('--idle-seconds', type=float, default=2)
    w.add_argument('--enumeration-limit', type=int, default=100)
    w.add_argument('--recovery-limit', type=int, default=100)
    w.add_argument('--max-rollouts', type=int, default=16)
    w.add_argument('--max-rows', type=int, default=20_000)
    args = parser.parse_args()
    if args.command == 'web':
        run_web()
    elif args.command == 'upgrade':
        upgrade_database()
    elif args.command == 'check':
        check_database()
    elif args.command == 'healthcheck':
        healthcheck()
    elif args.command == 'backup':
        backup(args.destination)
    elif args.command == 'reset-password':
        reset_password(args.company_id)
    elif args.command == 'set-operator-password':
        set_operator_password()
    elif args.command == 'disable-operator':
        disable_operator()
    elif args.command == 'basis-worker':
        from .basis_worker import print_cycle_result, run_basis_worker

        run_basis_worker(
            database_path(),
            owner=args.owner,
            company_id=args.company_id,
            once=args.once,
            idle_seconds=args.idle_seconds,
            reporter=print_cycle_result,
            lease_seconds=args.lease_seconds,
            heartbeat_seconds=args.heartbeat_seconds,
            retry_after_seconds=args.retry_after_seconds,
            enumeration_limit=args.enumeration_limit,
            recovery_limit=args.recovery_limit,
            max_rollouts=args.max_rollouts,
            max_rows=args.max_rows,
        )


if __name__ == '__main__':
    main()
