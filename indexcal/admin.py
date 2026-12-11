"""Local container administration; never exposed as HTTP routes."""
import argparse
from getpass import getpass
import os
from pathlib import Path
import sqlite3

from werkzeug.security import generate_password_hash


def _read_new_password(label):
    first = getpass(f'New {label} password: ')
    second = getpass('Repeat password: ')
    if first != second or not 8 <= len(first) <= 256 or first.isspace() or '\x00' in first:
        raise ValueError('Passwords must match and contain 8–256 characters')
    return first


def database_path():
    path = Path(os.environ.get('DATA_DIR', './data')) / 'indexcal.sqlite3'
    if not path.is_file():
        raise ValueError(f'Existing database not found: {path}')
    return path.resolve()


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
            if dst.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                raise RuntimeError('Backup integrity check failed')
    except BaseException:
        destination.unlink(missing_ok=True)
        raise
    print(f'Backup created: {destination}')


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
    b = sub.add_parser('backup')
    b.add_argument('destination')
    r = sub.add_parser('reset-password')
    r.add_argument('company_id', type=int)
    sub.add_parser('set-operator-password')
    sub.add_parser('disable-operator')
    args = parser.parse_args()
    if args.command == 'backup':
        backup(args.destination)
    elif args.command == 'reset-password':
        reset_password(args.company_id)
    elif args.command == 'set-operator-password':
        set_operator_password()
    else:
        disable_operator()


if __name__ == '__main__':
    main()
