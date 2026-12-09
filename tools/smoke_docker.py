"""Verify a locally built IndexCal image against isolated throwaway volumes."""
import argparse
import csv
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('sample', type=Path)
    parser.add_argument('--image', default='indexcal:local')
    args = parser.parse_args()
    sample = args.sample.resolve()
    expected_hash = hashlib.sha256(sample.read_bytes()).hexdigest()
    tag = 'indexcal-smoke-' + uuid4().hex[:12]
    volume, restored = tag + '-data', tag + '-restored'
    secret = secrets.token_hex(32)
    containers = set()
    volumes = set()

    def start(name, data):
        docker('run', '-d', '--name', name, '-p', '127.0.0.1::8000', '-e', f'SECRET_KEY={secret}', '-e', 'COOKIE_SECURE=0', '-v', f'{data}:/data', args.image)
        containers.add(name)
        return wait_ready(name)

    def remove(name):
        docker('rm', '-f', name)
        containers.discard(name)

    try:
        for selected in (volume, restored):
            docker('volume', 'create', selected)
            volumes.add(selected)
        url = start(tag, volume)
        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page(accept_downloads=True)
            page.goto(url)
            page.get_by_label('회사 이름').fill('Docker-test')
            page.get_by_label('공용 수정 비밀번호').fill('docker-test-password')
            page.get_by_role('button', name='워크스페이스 만들기').click()
            expect(page.locator('#upload-form')).to_have_attribute('data-ready','true')
            page.locator('#log-files').set_input_files(str(sample))
            page.locator('#file-options [data-option=concentration]').fill('0')
            page.locator('#analysis-submit').click()
            expect(page.locator('#upload-status')).to_contain_text('성공 1개')
            expect(page.locator('#bar-chart .plotly')).to_be_visible()
            assert page.locator('#bar-chart').evaluate('el => el.data.length') == 4
            page.locator('#open-scenarios').click()
            page.locator('#scenario-mode').select_option('manual')
            page.locator('#scenario-alpha').fill('1.025')
            page.locator('#scenario-name').fill('Docker scenario')
            page.locator('#scenario-save').click()
            expect(page.locator('#scenario-condition-count')).to_have_text('3 / 5')
            catalog = page.request.get(url+'/companies/1/scenarios').json()
            scenario_path = f"/companies/1/scenarios/{catalog['scenarios'][0]['id']}"
            scenario_snapshot = page.request.get(url+scenario_path).json()
            page.get_by_role('link', name=sample.name,exact=True).click()
            run_path = page.url.removeprefix(url)
            raw_path = page.get_by_role('link', name='원본 CSV').get_attribute('href')
            export_path = page.get_by_role('link', name='결과 CSV').get_attribute('href')
            initial = page.request.get(url + export_path).body()
            record = next(csv.DictReader(io.StringIO(initial.decode('utf-8-sig'))))
            assert all(math.isfinite(float(record[key])) for key in ('index_k_adjusted', 'index_soft_k', 'index_auc'))
            assert float(record['experimental_gamma']) == 0.86 and float(record['experimental_soft_lambda']) == 1
            assert record['experimental_method_version'] and record['experimental_created_at']
            assert hashlib.sha256(page.request.get(url + raw_path).body()).hexdigest() == expected_hash
            expect(page.locator('#raw-plot .plotly')).to_be_visible(timeout=15000)
            docker('exec', tag, 'python', '-m', 'indexcal.admin', 'backup', '/data/smoke-backup.sqlite3')
            docker('restart', tag)
            url = wait_ready(tag)
            assert page.request.get(url + export_path).body() == initial
            assert page.request.get(url + scenario_path).json() == scenario_snapshot
            remove(tag)
            url = start(tag, volume)
            assert page.request.get(url + export_path).body() == initial
            assert page.request.get(url + scenario_path).json() == scenario_snapshot
            docker('run', '--rm', '--user', '0:0', '-v', f'{volume}:/source:ro', '-v', f'{restored}:/data', '--entrypoint', 'sh', args.image, '-c', 'cp /source/smoke-backup.sqlite3 /data/indexcal.sqlite3 && chown 99:100 /data/indexcal.sqlite3')
            restored_url = start(tag + '-restore', restored)
            assert page.request.get(restored_url + export_path).body() == initial
            assert page.request.get(restored_url + scenario_path).json() == scenario_snapshot
            assert hashlib.sha256(page.request.get(restored_url + raw_path).body()).hexdigest() == expected_hash
            page.goto(restored_url + run_path)
            expect(page.locator('#raw-plot .plotly')).to_be_visible(timeout=15000)
            browser.close()
        print('PASS: Docker image, actual LOG upload, four-index chart, derived record, raw hash, scenario snapshot, restart, recreate, online backup and new-volume restore')
    finally:
        for name in containers.copy():
            remove(name)
        for selected in volumes:
            docker('volume', 'rm', selected)


if __name__ == '__main__':
    main()
