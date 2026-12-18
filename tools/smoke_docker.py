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
IDLE_WORKER_CYCLE = {
    'claimed': False,
    'cutovers': 0,
    'enumerated': 0,
    'expired_attempts': 0,
    'expired_lease_takeovers': 0,
    'oldest_pending_seconds': None,
    'rollout_pages': 0,
    'work_outcome': None,
}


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


def docker(*args):
    return subprocess.check_output(['docker', *args], text=True).strip()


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


def parse_worker_cycle(output):
    lines = [line for line in output.splitlines() if line.strip()]
    if not lines:
        raise AssertionError('basis-worker --once produced no status')
    return json.loads(lines[-1])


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
    worker = tag + '-worker'
    secret = secrets.token_hex(32)
    containers = set()
    volumes = set()

    def start_web(name, data):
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
            '-v',
            f'{data}:/data',
            args.image,
            'web',
        )
        containers.add(name)
        url = wait_ready(name)
        wait_healthy(name)
        return url

    def start_worker(name, data):
        docker(
            'run',
            '-d',
            '--name',
            name,
            '-v',
            f'{data}:/data',
            args.image,
            'basis-worker',
            '--owner',
            name,
            '--idle-seconds',
            '0.25',
        )
        containers.add(name)
        wait_healthy(name)

    def remove(name):
        docker('rm', '-f', name)
        containers.discard(name)

    def run_worker_once(data, owner):
        output = docker(
            'run',
            '--rm',
            '-v',
            f'{data}:/data',
            args.image,
            'basis-worker',
            '--once',
            '--owner',
            owner,
        )
        return parse_worker_cycle(output)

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

            page.get_by_role('link', name=sample_name, exact=True).click()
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
            worker_cycle = run_worker_once(volume, tag + '-once')
            oldest_pending_seconds = worker_cycle.get('oldest_pending_seconds')
            assert (
                isinstance(oldest_pending_seconds, (int, float))
                and not isinstance(oldest_pending_seconds, bool)
                and math.isfinite(oldest_pending_seconds)
                and oldest_pending_seconds >= 0
            ), worker_cycle
            assert worker_cycle == {
                **IDLE_WORKER_CYCLE,
                'claimed': True,
                'oldest_pending_seconds': oldest_pending_seconds,
                'work_outcome': 'succeeded',
            }, worker_cycle
            assert run_worker_once(volume, tag + '-idle') == IDLE_WORKER_CYCLE
            start_worker(worker, volume)
            docker('restart', worker)
            wait_healthy(worker)
            page.goto(url + analysis_path)
            submit_sample('1')
            assert page.url.removeprefix(url) != batch_path
            deadline = time.monotonic() + 30
            while True:
                logs = docker('logs', worker)
                if any(parse_worker_cycle(line)['work_outcome'] == 'succeeded'
                       for line in logs.splitlines() if line.startswith('{')):
                    break
                if time.monotonic() >= deadline:
                    raise AssertionError(f'Worker did not finish new work after restart: {logs}')
                time.sleep(.5)
            remove(worker)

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
            assert run_worker_once(restored, tag + '-restored-once') == IDLE_WORKER_CYCLE
            restored_url = start_web(tag + '-restore', restored)
            verify_no_loss(restored_url)
            page.goto(restored_url + run_path)
            expect(page.locator('#raw-plot svg.main-svg').first).to_be_visible(timeout=15000)
            browser.close()
        print(
            'PASS: isolated manifest intake, worker one-shot and post-restart progress/health, '
            'database check/backup, web restart/health, and no-loss '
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
