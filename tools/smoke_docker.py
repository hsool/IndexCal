"""Verify a locally built IndexCal image against isolated throwaway volumes."""
import argparse
import csv
from datetime import datetime, timedelta
import hashlib
import io
import json
import math
from pathlib import Path
import secrets
import subprocess
import time
import urllib.request
from uuid import uuid4

from playwright.sync_api import sync_playwright, expect


SYNTHETIC_NAME = 'LOG_999_CH1_20261217_000000.csv'
METRIC_FIELDS = (
    'index_original',
    'index_k_adjusted',
    'index_soft_k',
    'index_t50',
)
WORK_STATUS = """
import sqlite3, sys
with sqlite3.connect('file:/data/indexcal.sqlite3?mode=ro', uri=True) as db:
    row = db.execute('''
        SELECT status FROM basis_work_items
        WHERE basis_id = ? AND slot_id = ? AND representative_generation = ?
    ''', tuple(map(int, sys.argv[1:]))).fetchone()
print(row[0] if row else 'missing')
"""
# Simulate the queue state directly after migration on the restored synthetic copy.
SEED_INITIAL_BACKFILL = '''
import sys
from time import time
from sqlalchemy import delete, select
from sqlalchemy.orm import Session
from indexcal.basis_rollout import claim_basis_work, enumerate_rollout_page, seed_initial_rollout
from indexcal.basis_worker import create_worker_engine
from indexcal.models import BasisRollout, BasisWorkItem, BasisWorkResult, CompanyBasisState

engine = create_worker_engine('/data/indexcal.sqlite3')
with Session(engine) as db, db.begin():
    state = db.get(CompanyBasisState, int(sys.argv[1]))
    assert state.comparison_ready and state.candidate_basis_id is None
    basis_id = state.confirmed_basis_id
    work_ids = select(BasisWorkItem.id).where(BasisWorkItem.basis_id == basis_id)
    db.execute(delete(BasisWorkResult).where(BasisWorkResult.work_item_id.in_(work_ids)))
    db.execute(delete(BasisWorkItem).where(BasisWorkItem.basis_id == basis_id))
    db.execute(delete(BasisRollout).where(BasisRollout.target_basis_id == basis_id))
    state.comparison_ready = 0
    rollout = seed_initial_rollout(db, company_id=state.company_id)
    if len(sys.argv) > 2:
        enumerate_rollout_page(db, company_id=state.company_id, target_basis_id=rollout.target_basis_id)
        lease = claim_basis_work(db, owner='stopped-smoke-worker', company_id=state.company_id,
                                 now=time(), lease_seconds=20)
        assert lease is not None
        print(lease.work_item_id)
'''
COMPARISON_READY = '''
import sqlite3, sys
with sqlite3.connect('file:/data/indexcal.sqlite3?mode=ro', uri=True) as db:
    print(db.execute('SELECT comparison_ready FROM company_basis_states WHERE company_id = ?',
                     (int(sys.argv[1]),)).fetchone()[0])
'''
WORK_LEASE_GENERATION = '''
import json, sqlite3, sys
with sqlite3.connect('file:/data/indexcal.sqlite3?mode=ro', uri=True) as db:
    print(json.dumps(db.execute('SELECT status, lease_generation FROM basis_work_items WHERE id = ?',
                               (int(sys.argv[1]),)).fetchone()))
'''
VERIFY_STALE_HEALTH_STATE = '''
import json, subprocess, sys
from pathlib import Path
from indexcal.admin import _SUPERVISOR_STATE, _web_status

health = [sys.executable, '-m', 'indexcal.admin', 'healthcheck']
original = _SUPERVISOR_STATE.read_bytes()
stale = json.loads(original)
stale['worker_start_ticks'] += 1
try:
    assert _web_status() == 200
    replacement = Path(str(_SUPERVISOR_STATE) + '.smoke')
    replacement.write_text(json.dumps(stale))
    replacement.replace(_SUPERVISOR_STATE)
    failed = subprocess.run(health, capture_output=True, text=True, check=False)
    assert failed.returncode and 'Stale worker process state' in failed.stderr, failed
finally:
    replacement.write_bytes(original)
    replacement.replace(_SUPERVISOR_STATE)
subprocess.run(health, check=True)
'''
ORPHAN_GUNICORN_WORKER = '''
import os, signal, sys
from pathlib import Path

master = int(sys.argv[1])
children = Path(f'/proc/{master}/task/{master}/children').read_text().split()
assert children, 'Gunicorn must have started a web worker'
for pid in children:
    os.kill(int(pid), signal.SIGSTOP)
os.kill(master, signal.SIGKILL)
'''
# Only the isolated probe container uses this interpreter startup hook. It
# pauses the real worker before it can write to the supervisor's ready pipe.
INSTALL_READY_PROBE = '''
from pathlib import Path
directory = Path('/data/smoke-readiness')
directory.mkdir()
(directory / 'sitecustomize.py').write_text("""
import os, signal, sys
if 'basis-worker' in sys.orig_argv and '--ready-fd' in sys.orig_argv:
    os.kill(os.getpid(), signal.SIGSTOP)
""")
'''


def synthetic_log():
    start = datetime(2026, 12, 17, 0, 0)
    lines = ['DATE,TIME,SEQ_NUM,TEST,RET']
    for index in range(405):
        moment = start + timedelta(seconds=index)
        test = 2000 + 48000 / (1 + math.exp(-.03 * (index - 170)))
        reference = 2000 + 48000 / (1 + math.exp(-.03 * (index - 180)))
        lines.append(
            f'{moment:%Y-%m-%d},{moment:%H:%M:%S},1,'
            f'{test:.8f},{reference:.8f}'
        )
    return ('\n'.join(lines) + '\n').encode()


def docker(*args, timeout=None):
    return subprocess.check_output(['docker', *args], text=True, timeout=timeout).strip()


def container_logs(name):
    return subprocess.check_output(
        ['docker', 'logs', name], text=True, stderr=subprocess.STDOUT,
    )


def supervisor_events(name):
    records = (json.loads(line) for line in container_logs(name).splitlines() if line.startswith('{'))
    return [record for record in records if 'event' in record]


def wait_ready(name):
    port = docker('port', name, '8000/tcp').rsplit(':', 1)[1]
    url = f'http://127.0.0.1:{port}'
    for _ in range(60):
        try:
            with urllib.request.urlopen(url + '/healthz', timeout=2) as response:
                if json.load(response)['status'] == 'ok':
                    return url
        except (OSError, ValueError):
            time.sleep(.5)
    raise RuntimeError('Docker container readiness timeout: ' + docker('logs', name))


def wait_healthy(name):
    deadline = time.monotonic() + 65
    while time.monotonic() < deadline:
        state = json.loads(docker('inspect', '--format', '{{json .State}}', name))
        health = state.get('Health')
        if health and health['Status'] == 'healthy':
            return
        if not state['Running'] or not health or health['Status'] == 'unhealthy':
            break
        time.sleep(1)
    raise RuntimeError(f'Docker health check failed for {name}: {state}')


def wait_for_slot_work(name, manifest):
    slot = manifest['slots'][0]
    ids = (manifest['basis_id'], slot['slot_id'], slot['attempt_generation'])
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        status = docker('exec', name, 'python', '-c', WORK_STATUS, *map(str, ids))
        if status == 'succeeded':
            return
        if status in ('terminal', 'superseded'):
            break
        time.sleep(.5)
    raise AssertionError(f'Work {ids} did not succeed in {name}: {status}')


def wait_for_comparison(name, company_id):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if docker('exec', name, 'python', '-c', COMPARISON_READY, company_id) == '1':
            return
        time.sleep(.5)
    raise AssertionError(f'Initial backfill did not publish comparison readiness in {name}')


def retained_lease(name, work_id):
    return json.loads(docker('exec', name, 'python', '-c', WORK_LEASE_GENERATION, work_id))


def signal_child(name, role, signal_name, events):
    ready = next(event for event in reversed(events) if event['event'] == 'supervisor.ready')
    pid = ready['worker_pid' if role == 'basis-worker' else 'gunicorn_pid']
    docker('exec', name, 'python', '-c',
           'import os, signal, sys; os.kill(int(sys.argv[1]), getattr(signal, sys.argv[2]))',
           str(pid), signal_name)


def verify_child_exit(name, role):
    events = supervisor_events(name)
    started = time.monotonic()
    signal_child(name, role, 'SIGTERM', events)
    assert docker('wait', name, timeout=10) == '1', f'{role} exit was not treated as a container failure'
    assert time.monotonic() - started < 10
    new_events = supervisor_events(name)[len(events):]
    assert any(event['event'] == 'supervisor.child_exited' and event['role'] == role
               and event['returncode'] == 0 for event in new_events), new_events
    assert any(event['event'] == 'supervisor.cleanup' and event['outcome'] == 'graceful'
               for event in new_events), new_events


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        'sample',
        nargs='?',
        type=Path,
        help='optional non-production LOG; omit to use the built-in synthetic LOG',
    )
    parser.add_argument('--image', default='indexcal:local')
    args = parser.parse_args()
    if args.sample is None:
        sample_name = SYNTHETIC_NAME
        sample_bytes = synthetic_log()
    else:
        sample = args.sample.resolve(strict=True)
        if not sample.is_file():
            parser.error(f'sample is not a file: {sample}')
        sample_name = sample.name
        sample_bytes = sample.read_bytes()
    expected_hash = hashlib.sha256(sample_bytes).hexdigest()
    tag = 'indexcal-smoke-' + uuid4().hex[:12]
    volume, restored = tag + '-data', tag + '-restored'
    secret = secrets.token_hex(32)
    containers = set()
    volumes = set()

    def launch_web(name, data, *, explicit=False, env=()):
        docker(
            'run',
            '-d',
            '--name',
            name,
            '-p',
            '127.0.0.1::8000',
            '-e',
            f'SECRET_KEY={secret}',
            '-e',
            'COOKIE_SECURE=0',
            *[argument for value in env for argument in ('-e', value)],
            '-v',
            f'{data}:/data',
            args.image,
            *(['web'] if explicit else []),
        )
        containers.add(name)

    def start_web(name, data, *, explicit=False):
        launch_web(name, data, explicit=explicit)
        url = wait_ready(name)
        wait_healthy(name)
        return url

    def remove(name):
        docker('rm', '-f', name)
        containers.discard(name)

    def check_database(data):
        output = docker(
            'run',
            '--rm',
            '-v',
            f'{data}:/data:ro',
            args.image,
            'check',
        )
        assert 'Database OK:' in output and 'quick_check ok' in output, output

    try:
        for selected in (volume, restored):
            docker('volume', 'create', selected)
            volumes.add(selected)
        url = start_web(tag, volume)
        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page(accept_downloads=True)
            page.goto(url)
            page.get_by_label('회사 이름').fill('Docker-test')
            page.get_by_label('공용 수정 비밀번호').fill('docker-test-password')
            page.get_by_role('button', name='워크스페이스 만들기').click()
            expect(page.locator('#upload-form')).to_have_attribute('data-ready', 'true')
            analysis_path = page.url.removeprefix(url)

            def submit_sample(concentration):
                expect(page.locator('#upload-form')).to_have_attribute('data-ready', 'true')
                upload = page.locator('[data-notebook-editor="upload"]')
                upload.locator('[data-notebook-analyte]').select_option('TnI')
                upload.locator('[data-record-field="detector_unit"]').fill('ng/mL')
                page.locator('#log-files').set_input_files({
                    'name': sample_name,
                    'mimeType': 'text/csv',
                    'buffer': sample_bytes,
                })
                page.locator('#concentration-unit').fill('ng/mL')
                page.locator('#file-options [data-option=concentration]').fill(concentration)
                page.locator('#analysis-submit').click()
                expect(page.locator('#upload-status')).to_contain_text('성공 1개', timeout=20000)

            submit_sample('0')
            expect(page.locator('#linearity-chart svg.main-svg').first).to_be_visible()
            assert page.locator('#linearity-chart').evaluate(
                'el => el.data.some(trace => Array.from(trace.x || []).includes(0))'
            )
            batch_path = page.url.removeprefix(url)
            manifest_path = batch_path + '/manifest'
            manifest_snapshot = page.request.get(url + manifest_path).json()
            assert manifest_snapshot['analyte'] == 'TnI'
            assert len(manifest_snapshot['slots']) == 1
            slot = manifest_snapshot['slots'][0]
            assert slot['filename'] == sample_name
            assert slot['size'] == len(sample_bytes)
            assert slot['sha256'] == expected_hash
            assert slot['concentration'] == 0
            assert slot['unit'] == 'ng/mL'
            assert slot['status'] == 'succeeded'
            wait_for_slot_work(tag, manifest_snapshot)

            result_detail = page.locator('.result-row-details').filter(has_text=sample_name)
            result_detail.locator('summary').click()
            result_detail.get_by_role('link', name='실행 상세', exact=True).click()
            run_path = page.url.removeprefix(url)
            raw_path = page.get_by_role('link', name='원본 CSV').get_attribute('href')
            export_path = page.get_by_role('link', name='결과 CSV').get_attribute('href')
            initial = page.request.get(url + export_path).body()
            record = next(csv.DictReader(io.StringIO(initial.decode('utf-8-sig'))))
            metrics = {field: float(record[field]) for field in METRIC_FIELDS}
            assert all(math.isfinite(value) for value in metrics.values())
            assert page.request.get(url + raw_path).body() == sample_bytes
            expect(page.locator('#raw-plot svg.main-svg').first).to_be_visible(timeout=15000)

            def verify_no_loss(base_url):
                raw = page.request.get(base_url + raw_path).body()
                result = page.request.get(base_url + export_path).body()
                restored_record = next(csv.DictReader(
                    io.StringIO(result.decode('utf-8-sig'))
                ))
                restored_metrics = {
                    field: float(restored_record[field])
                    for field in METRIC_FIELDS
                }
                assert raw == sample_bytes
                assert hashlib.sha256(raw).hexdigest() == expected_hash
                assert result == initial
                assert restored_metrics == metrics
                assert (
                    page.request.get(base_url + manifest_path).json()
                    == manifest_snapshot
                )

            verify_no_loss(url)
            before_stop = len(supervisor_events(tag))
            started = time.monotonic()
            docker('stop', tag)
            assert docker('inspect', '--format', '{{.State.ExitCode}}', tag) in ('0', '143')
            assert time.monotonic() - started < 10, 'Normal shutdown exceeded Docker stop timeout'
            assert any(event['event'] == 'supervisor.cleanup' and event['outcome'] == 'graceful'
                       for event in supervisor_events(tag)[before_stop:])
            docker('start', tag)
            url = wait_ready(tag)
            wait_healthy(tag)
            page.goto(url + analysis_path)
            submit_sample('1')
            assert page.url != url + batch_path
            wait_for_slot_work(tag, page.request.get(page.url + '/manifest').json())

            check_database(volume)
            docker('exec', tag, 'python', '-m', 'indexcal.admin', 'backup', '/data/smoke-backup.sqlite3')
            docker('restart', tag)
            url = wait_ready(tag)
            wait_healthy(tag)
            verify_no_loss(url)

            docker(
                'run',
                '--rm',
                '--user',
                '0:0',
                '-v',
                f'{volume}:/source:ro',
                '-v',
                f'{restored}:/data',
                '--entrypoint',
                'sh',
                args.image,
                '-c',
                'cp /source/smoke-backup.sqlite3 /data/indexcal.sqlite3 '
                '&& chown 99:100 /data/indexcal.sqlite3 '
                '&& chmod 600 /data/indexcal.sqlite3',
            )
            check_database(restored)
            # Rehearse retiring a separately deployed worker before the
            # replacement web container takes over this same Appdata.
            standalone = tag + '-old-worker'
            docker('run', '-d', '--name', standalone, '--restart=always', '-v', f'{restored}:/data',
                   args.image, 'basis-worker')
            containers.add(standalone)
            wait_healthy(standalone)
            docker('update', '--restart=no', standalone)
            docker('stop', standalone)
            assert docker('inspect', '--format', '{{.State.Running}}', standalone) == 'false'
            company_id = str(manifest_snapshot['company_id'])
            docker('run', '--rm', '-v', f'{restored}:/data', '--entrypoint', 'python',
                   args.image, '-c', SEED_INITIAL_BACKFILL, company_id)
            restored_url = start_web(tag + '-restore', restored, explicit=True)
            wait_for_slot_work(tag + '-restore', manifest_snapshot)
            wait_for_comparison(tag + '-restore', company_id)
            docker('exec', tag + '-restore', 'python', '-c', VERIFY_STALE_HEALTH_STATE)
            verify_no_loss(restored_url)
            page.goto(restored_url + run_path)
            expect(page.locator('#raw-plot svg.main-svg').first).to_be_visible(timeout=15000)
            for role in ('basis-worker', 'gunicorn'):
                verify_child_exit(tag + '-restore', role)
                docker('start', tag + '-restore')
                restored_url = wait_ready(tag + '-restore')
                wait_healthy(tag + '-restore')
                verify_no_loss(restored_url)
            # Seed an exact, still-valid lease on the disposable copy. The
            # first startup must leave it alone; after restart and expiry the
            # same work row must be claimed at the next lease generation.
            docker('stop', tag + '-restore')
            work_id = docker('run', '--rm', '-v', f'{restored}:/data', '--entrypoint', 'python',
                             args.image, '-c', SEED_INITIAL_BACKFILL, company_id, 'lease')
            docker('start', tag + '-restore')
            wait_ready(tag + '-restore')
            assert retained_lease(tag + '-restore', work_id) == ['leased', 1]
            docker('restart', tag + '-restore')
            restored_url = wait_ready(tag + '-restore')
            assert retained_lease(tag + '-restore', work_id) == ['leased', 1]
            wait_for_comparison(tag + '-restore', company_id)
            assert retained_lease(tag + '-restore', work_id) == ['succeeded', 2]
            verify_no_loss(restored_url)
            browser.close()

        restore_name = tag + '-restore'
        before_orphan = supervisor_events(restore_name)
        ready = next(event for event in reversed(before_orphan) if event['event'] == 'supervisor.ready')
        started = time.monotonic()
        docker('exec', restore_name, 'python', '-c', ORPHAN_GUNICORN_WORKER, str(ready['gunicorn_pid']))
        assert docker('wait', restore_name, timeout=10) == '1'
        assert time.monotonic() - started < 10
        orphan_events = supervisor_events(restore_name)[len(before_orphan):]
        assert any(event['event'] == 'supervisor.children_killed' and 'gunicorn' in event['roles']
                   for event in orphan_events), orphan_events
        assert any(event['event'] == 'supervisor.cleanup' and event['outcome'] == 'forced'
                   for event in orphan_events), orphan_events
        docker('start', restore_name)
        wait_ready(restore_name)
        wait_healthy(restore_name)
        before_stop = supervisor_events(restore_name)
        signal_child(restore_name, 'basis-worker', 'SIGSTOP', before_stop)
        started = time.monotonic()
        docker('stop', restore_name)
        assert time.monotonic() - started < 10
        assert docker('inspect', '--format', '{{.State.ExitCode}}', restore_name) == '1'
        assert any(event['event'] == 'supervisor.children_killed' and 'basis-worker' in event['roles']
                   for event in supervisor_events(restore_name)[len(before_stop):])

        ready_probe = tag + '-ready-probe'
        docker('run', '--rm', '-v', f'{restored}:/data', '--entrypoint', 'python',
               args.image, '-c', INSTALL_READY_PROBE)
        launch_web(ready_probe, restored, explicit=True, env=('PYTHONPATH=/data/smoke-readiness',))
        wait_ready(ready_probe)
        deadline = time.monotonic() + 10
        while True:
            events = supervisor_events(ready_probe)
            worker = next((event for event in events if event['event'] == 'supervisor.child_started'
                           and event['role'] == 'basis-worker'), None)
            if worker is not None and docker(
                'exec', ready_probe, 'python', '-c',
                'import pathlib,sys; print(pathlib.Path(f"/proc/{sys.argv[1]}/stat").read_text().rsplit(")",1)[1].split()[0])',
                str(worker['pid']),
            ) == 'T':
                break
            if time.monotonic() >= deadline:
                raise AssertionError(container_logs(ready_probe))
            time.sleep(.1)
        not_ready = subprocess.run(
            ['docker', 'exec', ready_probe, 'python', '-m', 'indexcal.admin', 'healthcheck'],
            capture_output=True, text=True, timeout=10, check=False,
        )
        assert not_ready.returncode and 'indexcal-supervisor.json' in not_ready.stderr, not_ready
        assert not any(event['event'] == 'supervisor.ready' for event in supervisor_events(ready_probe))
        docker('exec', ready_probe, 'python', '-c',
               'import os, signal, sys; os.kill(int(sys.argv[1]), signal.SIGCONT)', str(worker['pid']))
        wait_healthy(ready_probe)
        docker('stop', ready_probe)
        remove(ready_probe)

        # The HTTP server starts here, but its readiness request deliberately
        # fails the configured host check. Stop while the worker is not ready.
        boot_stop = tag + '-boot-stop'
        launch_web(boot_stop, restored, explicit=True, env=('TRUSTED_HOSTS=smoke.invalid',))
        deadline = time.monotonic() + 15
        while not any(event.get('event') == 'supervisor.child_started' and event.get('role') == 'gunicorn'
                      for event in supervisor_events(boot_stop)):
            if time.monotonic() >= deadline:
                raise AssertionError(container_logs(boot_stop))
            time.sleep(.1)
        started = time.monotonic()
        docker('stop', boot_stop)
        assert time.monotonic() - started < 10
        events = supervisor_events(boot_stop)
        assert not any(event.get('event') == 'supervisor.ready' for event in events), events
        assert docker('inspect', '--format', '{{.State.ExitCode}}', boot_stop) in ('0', '143')
        remove(boot_stop)

        boot_fail = tag + '-boot-fail'
        launch_web(boot_fail, restored, explicit=True, env=('SECRET_KEY=',))
        assert int(docker('wait', boot_fail, timeout=30)) != 0
        events = supervisor_events(boot_fail)
        assert any(event.get('event') == 'supervisor.startup_failed' for event in events), events
        assert not any(event.get('role') == 'basis-worker' for event in events), events
        remove(boot_fail)

        legacy_version = '''
import sqlite3
with sqlite3.connect('/data/indexcal.sqlite3') as db:
    db.execute('UPDATE indexcal_schema_version SET version = 8 WHERE singleton = 1')
'''
        docker('run', '--rm', '-v', f'{restored}:/data', '--entrypoint', 'python',
               args.image, '-c', legacy_version)
        old_events = len(supervisor_events(tag + '-restore'))
        docker('start', tag + '-restore')
        assert int(docker('wait', tag + '-restore', timeout=30)) != 0
        assert 'schema version 8 is not the required version 12' in container_logs(tag + '-restore')
        assert not any(event.get('role') in ('gunicorn', 'basis-worker')
                       for event in supervisor_events(tag + '-restore')[old_events:])
        old_version = docker('run', '--rm', '-v', f'{restored}:/data:ro', '--entrypoint', 'python',
                             args.image, '-c', "import sqlite3; db = sqlite3.connect('file:/data/indexcal.sqlite3?mode=ro', uri=True); print(db.execute('SELECT version FROM indexcal_schema_version').fetchone()[0])")
        assert old_version == '8'
        print(
            'PASS: single-container manifest intake and exact-slot post-restart work, '
            'database check/backup, supervised failures, explicit schema gate, and initial backfill after no-loss '
            f'new-volume restore; sha256={expected_hash} '
            f'metrics={json.dumps(metrics, sort_keys=True)}'
        )
    finally:
        for name in containers.copy():
            remove(name)
        for selected in volumes:
            docker('volume', 'rm', selected)


if __name__ == '__main__':
    main()
