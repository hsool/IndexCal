"""Local container administration; never exposed as HTTP routes."""
import argparse
from getpass import getpass
import http.client
import json
import os
from pathlib import Path
import select
import signal
import sqlite3
import subprocess
import sys
import time


_SUPERVISOR_STATE = Path('/tmp/indexcal-supervisor.json')
_WEB_HOST = '127.0.0.1'
_WEB_PORT = 8000
_STARTUP_TIMEOUT_SECONDS = 130
_WORKER_STARTUP_TIMEOUT_SECONDS = 30
_SHUTDOWN_TIMEOUT_SECONDS = 7.5
_FORCE_KILL_SECONDS = 1
_POLL_SECONDS = 0.1
_WORKER_READY = b'READY\n'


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


def _gunicorn_command():
    return [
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


def _log_supervisor(event, **details):
    print(
        json.dumps({'event': event, **details}, sort_keys=True),
        flush=True,
    )


def _start_child(role, command, *, pass_fds=()):
    process = subprocess.Popen(
        command,
        start_new_session=True,
        pass_fds=pass_fds,
    )
    child = {'role': role, 'process': process, 'pgid': process.pid}
    _log_supervisor(
        'supervisor.child_started',
        role=role,
        pid=process.pid,
        command=command,
    )
    return child


def _process_identity(pid):
    stat = Path(f'/proc/{pid}/stat').read_text()
    fields = stat.rsplit(')', 1)[1].split()
    return {
        'ppid': int(fields[1]),
        'start_ticks': int(fields[19]),
        'command': Path(f'/proc/{pid}/cmdline').read_bytes().split(b'\0'),
    }


def _clear_supervisor_state():
    _SUPERVISOR_STATE.unlink(missing_ok=True)


def _write_supervisor_state(gunicorn, worker):
    supervisor_identity = _process_identity(os.getpid())
    gunicorn_identity = _process_identity(gunicorn['process'].pid)
    worker_identity = _process_identity(worker['process'].pid)
    if (
        gunicorn_identity['ppid'] != os.getpid()
        or worker_identity['ppid'] != os.getpid()
    ):
        raise RuntimeError('Supervised children are not direct children')
    state = {
        'ready': True,
        'supervisor_pid': os.getpid(),
        'supervisor_start_ticks': supervisor_identity['start_ticks'],
        'gunicorn_pid': gunicorn['process'].pid,
        'gunicorn_start_ticks': gunicorn_identity['start_ticks'],
        'worker_pid': worker['process'].pid,
        'worker_start_ticks': worker_identity['start_ticks'],
    }
    temporary = _SUPERVISOR_STATE.with_name(
        f'.{_SUPERVISOR_STATE.name}.{os.getpid()}.tmp'
    )
    temporary.write_text(json.dumps(state, sort_keys=True), encoding='utf-8')
    os.replace(temporary, _SUPERVISOR_STATE)


def _signal_process_group(child, signum):
    try:
        os.killpg(child['pgid'], signum)
        return True
    except ProcessLookupError:
        return False


def _process_group_exists(pgid):
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _reap_adopted_children(children):
    known = {child['process'].pid for child in children}
    try:
        adopted = Path(
            f'/proc/{os.getpid()}/task/{os.getpid()}/children'
        ).read_text().split()
    except FileNotFoundError:
        return
    for value in adopted:
        pid = int(value)
        if pid in known:
            continue
        try:
            os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            continue


def _shutdown_children(children):
    deadline = time.monotonic() + _SHUTDOWN_TIMEOUT_SECONDS
    for child in children:
        _signal_process_group(child, signal.SIGTERM)

    force_at = deadline - _FORCE_KILL_SECONDS
    while time.monotonic() < force_at:
        for child in children:
            child['process'].poll()
        _reap_adopted_children(children)
        if not any(
            _process_group_exists(child['pgid']) for child in children
        ):
            return 'graceful'
        time.sleep(
            max(0, min(_POLL_SECONDS, force_at - time.monotonic()))
        )

    forced = [
        child['role']
        for child in children
        if _signal_process_group(child, signal.SIGKILL)
    ]
    if forced:
        _log_supervisor('supervisor.children_killed', roles=forced)

    while time.monotonic() < deadline:
        for child in children:
            child['process'].poll()
        _reap_adopted_children(children)
        if not any(
            _process_group_exists(child['pgid']) for child in children
        ):
            return 'forced'
        time.sleep(
            max(0, min(_POLL_SECONDS, deadline - time.monotonic()))
        )
    return 'unreaped'


def _finish_signal(signum):
    signal.signal(signum, signal.SIG_DFL)
    os.kill(os.getpid(), signum)
    return 128 + signum


def _wait_for_startup_child(child, companions, received_signal):
    while child['process'].poll() is None:
        if received_signal[0] is not None:
            return None
        for companion in companions:
            returncode = companion['process'].poll()
            if returncode is not None:
                raise RuntimeError(
                    f"{companion['role']} exited during startup "
                    f'with status {returncode}'
                )
        time.sleep(_POLL_SECONDS)
    if received_signal[0] is not None:
        return None
    return child['process'].returncode


def _web_status():
    connection = http.client.HTTPConnection(
        _WEB_HOST,
        _WEB_PORT,
        timeout=1,
    )
    try:
        connection.request('GET', '/healthz')
        response = connection.getresponse()
        response.read()
        return response.status
    finally:
        connection.close()


def _wait_for_web(gunicorn, received_signal):
    deadline = time.monotonic() + _STARTUP_TIMEOUT_SECONDS
    last_error = None
    while time.monotonic() < deadline:
        if received_signal[0] is not None:
            return False
        returncode = gunicorn['process'].poll()
        if returncode is not None:
            raise RuntimeError(
                f'gunicorn exited during startup with status {returncode}'
            )
        try:
            status = _web_status()
            if status == 200:
                return True
            last_error = RuntimeError(
                f'HTTP readiness returned {status}'
            )
        except Exception as error:
            last_error = error
        time.sleep(_POLL_SECONDS)
    raise RuntimeError(
        f'Web readiness did not succeed within '
        f'{_STARTUP_TIMEOUT_SECONDS} seconds: {last_error}'
    )


def _wait_for_worker(worker, gunicorn, ready_fd, received_signal):
    deadline = time.monotonic() + _WORKER_STARTUP_TIMEOUT_SECONDS
    received = b''
    while time.monotonic() < deadline:
        if received_signal[0] is not None:
            return False
        for child in (gunicorn, worker):
            returncode = child['process'].poll()
            if returncode is not None:
                raise RuntimeError(
                    f"{child['role']} exited during worker startup "
                    f'with status {returncode}'
                )
        timeout = max(
            0,
            min(_POLL_SECONDS, deadline - time.monotonic()),
        )
        readable, _, _ = select.select([ready_fd], [], [], timeout)
        if not readable:
            continue
        chunk = os.read(ready_fd, len(_WORKER_READY) - len(received))
        if not chunk:
            raise RuntimeError(
                'basis-worker closed its readiness pipe before ready'
            )
        received += chunk
        if received == _WORKER_READY:
            return True
        if not _WORKER_READY.startswith(received):
            raise RuntimeError('basis-worker sent invalid readiness data')
    raise RuntimeError(
        'basis-worker readiness did not succeed within '
        f'{_WORKER_STARTUP_TIMEOUT_SECONDS} seconds'
    )


def run_web():
    received_signal = [None]

    def request_shutdown(signum, _frame):
        if received_signal[0] is None:
            received_signal[0] = signum

    signal.signal(signal.SIGTERM, request_shutdown)
    signal.signal(signal.SIGINT, request_shutdown)

    children = []
    failure = None
    failure_event = 'supervisor.startup_failed'
    cleanup = 'graceful'

    def stop_requested():
        return received_signal[0] is not None

    try:
        if stop_requested():
            raise InterruptedError
        _clear_supervisor_state()
        if stop_requested():
            raise InterruptedError

        source = _configured_database_path()
        is_new_database = not source.exists()
        if stop_requested():
            raise InterruptedError
        if not is_new_database:
            database_check = _start_child(
                'database-check',
                [sys.executable, '-m', 'indexcal.admin', 'check'],
            )
            children.append(database_check)
            returncode = _wait_for_startup_child(
                database_check, [], received_signal
            )
            if returncode is None:
                raise InterruptedError
            children.remove(database_check)
            if stop_requested():
                raise InterruptedError
            if returncode != 0:
                raise RuntimeError(
                    'Existing database validation failed with status '
                    f'{returncode}'
                )

        if stop_requested():
            raise InterruptedError
        gunicorn = _start_child('gunicorn', _gunicorn_command())
        children.append(gunicorn)
        if not _wait_for_web(gunicorn, received_signal):
            raise InterruptedError

        if is_new_database:
            if stop_requested():
                raise InterruptedError
            database_check = _start_child(
                'database-check',
                [sys.executable, '-m', 'indexcal.admin', 'check'],
            )
            children.append(database_check)
            returncode = _wait_for_startup_child(
                database_check, [gunicorn], received_signal
            )
            if returncode is None:
                raise InterruptedError
            children.remove(database_check)
            if returncode != 0:
                raise RuntimeError(
                    'New database validation failed with status '
                    f'{returncode}'
                )

        if stop_requested():
            raise InterruptedError
        ready_read, ready_write = os.pipe()
        worker_command = [
            sys.executable,
            '-m',
            'indexcal.admin',
            'basis-worker',
            '--ready-fd',
            str(ready_write),
        ]
        try:
            try:
                if stop_requested():
                    raise InterruptedError
                worker = _start_child(
                    'basis-worker',
                    worker_command,
                    pass_fds=(ready_write,),
                )
            finally:
                os.close(ready_write)
            children.append(worker)
            if not _wait_for_worker(
                worker,
                gunicorn,
                ready_read,
                received_signal,
            ):
                raise InterruptedError
        finally:
            os.close(ready_read)

        if stop_requested():
            raise InterruptedError
        _write_supervisor_state(gunicorn, worker)
        if stop_requested():
            raise InterruptedError
        _log_supervisor(
            'supervisor.ready',
            gunicorn_pid=gunicorn['process'].pid,
            worker_pid=worker['process'].pid,
        )

        failure_event = 'supervisor.child_exited'
        while not stop_requested():
            for child in (gunicorn, worker):
                returncode = child['process'].poll()
                if returncode is not None:
                    failure = {
                        'role': child['role'],
                        'pid': child['process'].pid,
                        'returncode': returncode,
                    }
                    break
            if stop_requested():
                failure = None
                break
            if failure is not None:
                break
            time.sleep(_POLL_SECONDS)
    except InterruptedError:
        if not stop_requested():
            failure = {'error': 'Supervisor startup was interrupted'}
    except Exception as error:
        failure = {'error': str(error)}
    finally:
        try:
            _clear_supervisor_state()
        except Exception as error:
            if failure is None:
                failure = {
                    'error': f'Could not remove supervisor state: {error}'
                }
        cleanup = _shutdown_children(children)

    _log_supervisor(
        'supervisor.cleanup',
        outcome=cleanup,
        timeout_seconds=_SHUTDOWN_TIMEOUT_SECONDS,
    )
    if cleanup != 'graceful':
        _log_supervisor(
            'supervisor.shutdown_failed',
            outcome=cleanup,
            signal=received_signal[0],
        )
    if failure is not None:
        _log_supervisor(failure_event, **failure)
        return 1
    if cleanup != 'graceful':
        return 1
    _log_supervisor(
        'supervisor.stopped',
        signal=received_signal[0],
        outcome=cleanup,
    )
    return _finish_signal(received_signal[0])


def healthcheck():
    arguments = Path('/proc/1/cmdline').read_bytes().split(b'\0')
    if b'basis-worker' in arguments:
        check_database(quiet=True, integrity=False)
        return
    status = _web_status()
    if status != 200:
        raise RuntimeError(f'Web health check returned HTTP {status}')
    state = json.loads(_SUPERVISOR_STATE.read_text(encoding='utf-8'))
    if state.get('ready') is not True or state.get('supervisor_pid') != 1:
        raise RuntimeError('Supervisor is not ready')
    expected = (
        ('supervisor', 1, 0, b'web'),
        ('gunicorn', state.get('gunicorn_pid'), 1, b'gunicorn'),
        ('worker', state.get('worker_pid'), 1, b'basis-worker'),
    )
    for role, pid, parent_pid, command_part in expected:
        if not isinstance(pid, int):
            raise RuntimeError(f'Invalid {role} process state')
        identity = _process_identity(pid)
        if identity['ppid'] != parent_pid:
            raise RuntimeError(f'{role} is not supervised by PID {parent_pid}')
        if identity['start_ticks'] != state.get(f'{role}_start_ticks'):
            raise RuntimeError(f'Stale {role} process state')
        if command_part not in identity['command']:
            raise RuntimeError(f'Unexpected {role} command')


def reset_password(company_id):
    from werkzeug.security import generate_password_hash

    hashed = generate_password_hash(_read_new_password('company edit'))
    with sqlite3.connect(database_path(), timeout=10) as db:
        db.execute('BEGIN IMMEDIATE')
        cursor = db.execute('UPDATE companies SET password_hash=?, credential_epoch=credential_epoch+1 WHERE id=?', (hashed, company_id))
        if cursor.rowcount != 1:
            raise ValueError('Company not found')
    print('Company password reset; existing edit grants revoked.')


def set_operator_password():
    from werkzeug.security import generate_password_hash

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
    w.add_argument('--ready-fd', type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.command == 'web':
        return run_web()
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
        worker_stop_requested = [False]

        def request_worker_stop(_signum, _frame):
            worker_stop_requested[0] = True

        signal.signal(signal.SIGTERM, request_worker_stop)
        signal.signal(signal.SIGINT, request_worker_stop)

        from .basis_worker import print_cycle_result, run_basis_worker

        ready_fd = [args.ready_fd]

        def report_ready():
            if ready_fd[0] is None:
                return
            try:
                os.write(ready_fd[0], _WORKER_READY)
            finally:
                os.close(ready_fd[0])
                ready_fd[0] = None

        try:
            if worker_stop_requested[0]:
                return 0
            run_basis_worker(
                database_path(),
                owner=args.owner,
                company_id=args.company_id,
                once=args.once,
                idle_seconds=args.idle_seconds,
                stop_requested=lambda: worker_stop_requested[0],
                ready_callback=report_ready,
                reporter=print_cycle_result,
                lease_seconds=args.lease_seconds,
                heartbeat_seconds=args.heartbeat_seconds,
                retry_after_seconds=args.retry_after_seconds,
                enumeration_limit=args.enumeration_limit,
                recovery_limit=args.recovery_limit,
                max_rollouts=args.max_rollouts,
                max_rows=args.max_rows,
            )
        finally:
            if ready_fd[0] is not None:
                os.close(ready_fd[0])
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
