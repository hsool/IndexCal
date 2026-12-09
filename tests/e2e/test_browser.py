from pathlib import Path
from threading import Thread
import os

import pytest
from playwright.sync_api import sync_playwright, expect
from werkzeug.serving import make_server

from indexcal import create_app


@pytest.fixture
def server(tmp_path):
    app = create_app({'DATA_DIR': tmp_path, 'SECRET_KEY': 'browser-test-key', 'SESSION_COOKIE_SECURE': False, 'TESTING': True})
    httpd = make_server('127.0.0.1', 0, app, threaded=True)
    worker = Thread(target=httpd.serve_forever, daemon=True)
    worker.start()
    try:
        yield f'http://127.0.0.1:{httpd.server_port}'
    finally:
        httpd.shutdown()
        worker.join()


def test_browser_actual_samples(server):
    directory = os.getenv('INDEXCAL_SAMPLE_DIR')
    if not directory:
        pytest.skip('Set INDEXCAL_SAMPLE_DIR to the approved local measurement fixtures')
    logs = sorted(Path(directory).glob('LOG_*.csv'))
    assert len(logs) == 4
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(accept_downloads=True)
        js_errors = []
        page.on('pageerror', lambda error: js_errors.append(str(error)))
        page.goto(server)
        page.get_by_label('회사 이름').fill('E2E 회사')
        page.get_by_label('공용 수정 비밀번호').fill('e2e-password')
        page.get_by_role('button', name='워크스페이스 만들기').click()
        expect(page.get_by_text('수정 가능')).to_be_visible()
        page.get_by_label('새 프로필').fill('연구자')
        page.get_by_role('button', name='등록', exact=True).click()
        page.get_by_role('link', name='LOG 분석').click()
        page.locator('#log-files').set_input_files([str(f) for f in logs])
        expect(page.locator('.file-option')).to_have_count(4)
        page.locator('[name=concentration_0]').fill('0')
        page.locator('[name=concentration_1]').fill('1.5')
        page.get_by_role('button', name='분석 실행').click()
        expect(page.locator('tbody tr')).to_have_count(4)
        expect(page.get_by_text('succeeded', exact=True)).to_have_count(4)
        with page.expect_download() as csv:
            page.get_by_role('link', name='CSV', exact=True).click()
        assert csv.value.suggested_filename.endswith('.csv')
        with page.expect_download() as excel:
            page.get_by_role('link', name='Excel', exact=True).click()
        assert excel.value.suggested_filename.endswith('.xlsx')
        page.get_by_role('link', name=logs[0].name).click()
        expect(page.locator('#raw-plot .plotly')).to_be_visible(timeout=15000)
        expect(page.locator('#normalized-plot .plotly')).to_be_visible(timeout=15000)
        expect(page.get_by_text('타임스탬프 복구 건수: 1')).to_be_visible()
        with page.expect_download() as original:
            page.get_by_role('link', name='원본 CSV').click()
        assert original.value.suggested_filename == logs[0].name
        page.get_by_role('link', name='캘리브레이션', exact=True).click()
        page.get_by_label('기기 일련번호').fill('23003560002')
        page.get_by_label('채널', exact=True).fill('CH1')
        page.get_by_label('α', exact=True).fill('1.025')
        page.get_by_role('button', name='새 이력 저장').click()
        expect(page.get_by_text('1.02500')).to_be_visible()
        page.get_by_role('link', name='비교', exact=True).click()
        expect(page.locator('#comparison-plot .plotly')).to_be_visible(timeout=15000)
        assert page.locator('#comparison-data').evaluate('el=>JSON.parse(el.textContent).length') == 2
        assert js_errors == []
        browser.close()
