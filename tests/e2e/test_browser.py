from datetime import datetime, timedelta
from pathlib import Path
from threading import Thread
import csv
import hashlib
import json
import math
import os
import re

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


def register(page, server, name):
    page.goto(server)
    page.get_by_label('회사 이름').fill(name)
    password=page.get_by_label('공용 수정 비밀번호')
    assert password.get_attribute('minlength')=='8'
    password.fill('e2e-password')
    page.get_by_role('button',name='워크스페이스 만들기').click()
    expect(page.locator('#upload-form')).to_be_visible()
    expect(page.locator('#upload-form')).to_have_attribute('data-ready','true')
    assert page.locator('select[name=profile_id]').count()==0


def concentration(page, number, value):
    page.locator('#file-options tr').nth(number).locator('[data-option=concentration]').fill(str(value))


def assert_charts(page):
    expect(page.locator('#linearity-chart svg.main-svg').first).to_be_visible(timeout=15000)


def open_upload_notebook(page):
    panel = page.locator('[data-notebook-upload-panel]')
    if panel.get_attribute('open') is None:
        panel.locator(':scope > summary').click()


def open_batch_visibility(page):
    details = page.locator('#batch-visibility-panel details')
    if details.count() and details.get_attribute('open') is None:
        details.locator('summary').click()


@pytest.mark.parametrize('width', [1280, 390])
def test_browser_manifest_confirms_committed_response_loss(server, width):
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={'width': width, 'height': 900})
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.add_init_script("Object.defineProperty(crypto, 'subtle', {value: undefined});")
        register(page, server, f'접수 복구 {width}')
        upload = page.locator('[data-notebook-editor="upload"]')
        upload.locator('[data-notebook-analyte]').select_option('TnI')
        if width == 1280:
            upload.locator('[data-record-field="detector_unit"]').fill('ng/mL')
        page.locator('#log-files').set_input_files({
            'name': 'LOG_2_CH1_20261208_170000.csv',
            'mimeType': 'text/csv',
            'buffer': synthetic_log(),
        })
        concentration(page, 0, 0)
        observed = []

        def after_commit(route):
            method = route.request.method
            observed.append(method)
            if method == 'POST':
                upstream = route.fetch()
                assert upstream.status == 201
                route.fulfill(status=503, content_type='application/json', body='{}')
            else:
                route.continue_()

        page.route('**/companies/*/batch-manifests*', after_commit)
        page.locator('#analysis-submit').click()
        expect(page.locator('#upload-status')).to_contain_text('성공 1개', timeout=20000)
        assert observed == ['POST', 'GET']
        assert page.url.endswith('/batches/1')
        receipt = page.request.get(page.url + '/manifest').json()
        assert receipt['slots'][0]['concentration'] == 0
        if width == 1280:
            assert receipt['initial_notebook']['record']['detector_unit'] == 'ng/mL'
        else:
            assert receipt['initial_notebook'] is None
        assert page.evaluate('IndexCalSHA256.selfTest()') is True
        assert errors == []
        browser.close()


def test_browser_manifest_reload_preserves_unconfirmed_key_on_404(server):
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        register(page, server, '미확정 접수 유지')
        page.locator('#upload-notebook-analyte').select_option('TnI')
        page.locator('#log-files').set_input_files({
            'name': 'LOG_2_CH1_20261208_170000.csv', 'mimeType': 'text/csv',
            'buffer': synthetic_log(),
        })
        concentration(page, 0, 0)
        posts = []

        def keep_first_command_unconfirmed(route):
            if route.request.method == 'POST':
                posts.append(route.request.post_data_json)
            route.fulfill(status=503, content_type='application/json', body='{}')

        pattern = '**/companies/*/batch-manifests*'
        page.route(pattern, keep_first_command_unconfirmed)
        page.locator('#analysis-submit').click()
        expect(page.locator('#upload-status')).to_contain_text('페이지를 다시 열어')
        page.unroute(pattern)
        def generic_missing_page(route):
            if route.request.method == 'POST':
                posts.append(route.request.post_data_json)
            route.fulfill(status=404, content_type='text/html', body='<h1>Not found</h1>')

        pending_key = "JSON.parse(sessionStorage.getItem('indexcal:manifest-acceptance:1')).payload.request_key"
        page.route(pattern, generic_missing_page)
        page.reload()
        expect(page.locator('#upload-status')).to_contain_text('새 요청을 전송하지 않습니다')
        expect(page.locator('#analysis-submit')).to_be_disabled()
        assert page.evaluate(pending_key) == posts[0]['request_key']
        assert len(posts) == 1
        page.unroute(pattern)
        page.reload()
        expect(page.locator('#analysis-submit')).to_have_text('기존 접수 다시 확인·전송')
        expect(page.locator('#log-files')).to_be_disabled()
        assert page.evaluate(pending_key) == posts[0]['request_key']

        def observe_replayed_definition(route):
            if route.request.method == 'POST':
                posts.append(route.request.post_data_json)
            route.continue_()

        page.route(pattern, observe_replayed_definition)
        page.locator('#analysis-submit').click()
        page.wait_for_url('**/batches/1')
        assert len(posts) == 2 and posts[0] == posts[1]
        browser.close()


def test_browser_basis_candidate_keeps_current_analysis_available(server):
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={'width': 390, 'height': 844})
        register(page, server, '판본 전환 브라우저')
        page.goto(server + '/companies/1')
        section = page.locator('#basis-rollout')
        expect(section).to_contain_text('r1')
        section.locator('[name=gamma]').fill('0.35')
        section.locator('[name=soft_lambda]').fill('2.1')
        section.get_by_role('button', name='후보 등록').click()
        expect(section).to_contain_text('r1')
        expect(section).to_contain_text('r2')
        expect(section.get_by_role('button', name='후보 등록')).to_have_count(0)
        expect(section).to_contain_text('전환이 끝날 때까지 활성 확정 판본은 바뀌지 않습니다.')
        page.goto(server + '/companies/1/analysis')
        expect(page.locator('#upload-form')).to_be_visible()
        expect(page.locator('#log-files')).to_be_enabled()
        expect(page.locator('[data-basis-progress-summary]')).to_have_text('새 기준으로 계산 중')
        browser.close()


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
        register(page,server,'E2E 회사')
        page.locator('#upload-notebook-analyte').select_option('TnI')
        page.locator('#log-files').set_input_files([str(f) for f in logs])
        expect(page.locator('#file-options tr')).to_have_count(4)
        for index, value in enumerate((0, 1, 2, 3)):
            concentration(page, index, value)
        open_upload_notebook(page)
        page.locator('[data-notebook-editor="upload"] [data-batch-memo]').fill('첫 실험 메모')
        page.locator('#analysis-submit').click()
        expect(page.locator('#upload-status')).to_contain_text(
            '성공 4개 · 실패/중단 0개',
            timeout=30000,
        )
        expect(page.locator('#result-rows tr[data-item-id]')).to_have_count(4,timeout=30000)
        expect(page.locator('.result-batch-header .batch-result-label')).to_have_text(
            '배치 #1 · 4개 결과'
        )
        current = page.locator('[data-notebook-editor="current"]')
        memo = current.locator('[data-batch-memo]')
        expect(memo).to_have_value('첫 실험 메모')
        expect(page.locator('#batch-history option:checked')).to_contain_text(' · ')
        assert len(page.locator('#batch-history option:checked').inner_text().split(' · ')[1].strip()) == 16
        expect(page.locator('#result-rows .measurement-time')).to_have_count(4)
        expect(page.locator('#result-rows .measurement-time').first).to_have_text('2026-12-08 17:16')
        page.locator('#batch-notebook-panel > summary').click()
        memo.fill('추가 메모')
        current.locator('[data-notebook-save-record]').click()
        expect(current.locator('[data-notebook-status]')).to_contain_text('저장했습니다')
        page.reload()
        expect(memo).to_have_value('추가 메모')
        open_batch_visibility(page)
        page.get_by_role('button',name='배치 숨기기').click()
        expect(page.locator('#batch-visibility-status')).to_contain_text('숨김')
        expect(page.locator('.result-batch-header')).to_contain_text('숨김')
        open_batch_visibility(page)
        page.get_by_role('button',name='다시 공개').click()
        expect(page.locator('#batch-visibility-status')).to_have_text('공개')
        expect(memo).to_have_value('추가 메모')
        assert_charts(page)
        r2 = page.locator('#r2').inner_text()
        assert r2 not in ('—','')
        expect(page.locator('#regression-n')).to_have_text('4')
        expect(page.locator('#regression-levels')).to_have_text('4')
        expect(page.locator('#regression-replicates')).to_have_text('1')
        expect(page.locator('#result-rows [data-blank]')).to_have_count(0)
        expect(page.locator('#lod-note')).to_contain_text('Negative n=1')
        assert page.locator('#result-rows tr[data-item-id]').first.locator('td').count() == 11
        assert page.locator('#bar-chart').evaluate('el => el.data.length') == 4
        assert page.locator('#metric-picker [data-metric]').evaluate_all('els => els.map(el=>el.dataset.metric)') == ['index_original', 'index_k_adjusted', 'index_soft_k', 'index_t50']
        assert page.locator('#result-rows tr[data-item-id]').first.locator('td').nth(6).inner_text() not in ('—', '미산출')
        assert page.locator('#result-rows tr[data-item-id]').first.locator('td').nth(7).inner_text() not in ('—', '미산출')
        for metric in ('index_k_adjusted', 'index_soft_k'):
            page.locator(f'#metric-picker [data-metric={metric}]').click()
            expect(page.locator(f'#metric-picker [data-metric={metric}]')).to_have_attribute('aria-pressed','true')
            assert page.locator('#r2').inner_text() not in ('—', '')
        page.locator('#metric-picker [data-metric=index_t50]').click()
        expect(page.locator('#result-rows tr[data-item-id]').first.locator('td').nth(3)).to_have_text('0')
        assert page.locator('#result-rows .qc-help').count() > 0
        assert page.locator('#result-rows .qc-help').first.get_attribute('title')
        for heading in page.locator('.statistics-table .metric-heading, .statistics-table th.num, .statistics-table tbody td').all():
            assert heading.evaluate("el => getComputedStyle(el).textAlign") == 'center'
        assert page.locator('.results-panel').evaluate('el => {const p=el.getBoundingClientRect(), h=el.querySelector(".panel-head").getBoundingClientRect(), t=el.querySelector(".table-wrap").getBoundingClientRect();return h.top>=p.top && t.top>=h.bottom && t.bottom<=p.bottom+1;}')
        page.locator('#concentration-scale').select_option('log')
        expect(page.locator('#axis-note')).to_contain_text('0 이하 농도 1개')
        page.wait_for_function("document.getElementById('linearity-chart')._fullLayout?.xaxis.type === 'log'")
        assert page.locator('#linearity-chart').evaluate('el => el.data.every(trace=>trace.x.every(x=>x>0))')
        assert page.locator('#r2').inner_text() == r2
        page.locator('#concentration-scale').select_option('linear')
        page.wait_for_function("document.getElementById('linearity-chart')._fullLayout?.xaxis.type === 'linear'")
        assert page.locator('#linearity-chart').evaluate('el => el.data[0].x.includes(0)')
        batch_url = page.url
        page.goto(batch_url)
        with page.expect_download() as csv_download:
            page.locator('#export-selected-csv').click()
        assert csv_download.value.suggested_filename.endswith('.csv')
        with page.expect_download() as excel:
            page.locator('#export-selected-xlsx').click()
        assert excel.value.suggested_filename.endswith('.xlsx')
        page.get_by_role('link', name=logs[0].name,exact=True).click()
        expect(page.locator('#raw-plot svg.main-svg').first).to_be_visible(timeout=15000)
        expect(page.locator('#normalized-plot svg.main-svg').first).to_be_visible(timeout=15000)
        for width in (1280, 400):
            page.set_viewport_size({'width':width,'height':900})
            page.wait_for_function('''() => {const chart=document.getElementById('normalized-plot');const legend=chart.querySelector('.legend');const title=chart.querySelector('.g-xtitle');if(!legend||!title)return false;const l=legend.getBoundingClientRect(),t=title.getBoundingClientRect(),p=chart.getBoundingClientRect();return l.top>=t.bottom+4 && l.bottom<=p.bottom+1;}''', timeout=5000)
        page.set_viewport_size({'width':1280,'height':900})
        expect(page.get_by_text('타임스탬프 복구 건수: 1')).to_be_visible()
        with page.expect_download() as original:
            page.get_by_role('link', name='원본 CSV').click()
        assert original.value.suggested_filename == logs[0].name
        page.goto(batch_url)
        page.get_by_role('link', name=logs[1].name, exact=True).click()
        expect(page.locator('#signal-dip-summary')).to_contain_text('TEST: 7회')
        expect(page.locator('#signal-dip-summary')).to_contain_text('482→484 s')
        expect(page.locator('#signal-dip-summary')).to_contain_text('Ref: 0회')
        expect(page.locator('#normalized-plot svg.main-svg').first).to_be_visible()
        assert page.locator('#normalized-plot').evaluate(
            "el => el.data.some(t => t.name === 'TEST 최대 감소' "
            "&& t.x[0] === 482 && t.x[1] === 484)"
        )
        page.goto(server+'/companies/1/comparison')
        expect(page.locator('.comparison-batch-group')).to_have_count(1)
        expect(page.locator('tr[data-selection-key]')).to_have_count(4)
        expect(page.locator('#comparison-selected-count')).to_have_text('4개 선택')
        expect(page.locator('#comparison-statistics')).not_to_be_empty()
        expect(
            page.locator('#comparison-linearity-plots svg.main-svg').first
        ).to_be_visible()
        workspace = json.loads(page.locator('#dashboard-data').text_content())
        assert {row['filename'] for row in workspace} == {log.name for log in logs}
        assert all(
            row['result_state'] == 'succeeded'
            and math.isfinite(row['index_original'])
            and row['raw_url']
            for row in workspace
        )
        assert all(
            row['comparison_contract_version'] == 3
            and row['selection']['contract_version'] == 3
            and len(row['selection']['projection_key']) == 64
            for row in workspace
        )
        assert js_errors == []
        browser.close()


def synthetic_log(test_mid=170, start_minute=0):
    start=datetime(2026,12,8,17,start_minute)
    lines=['DATE,TIME,SEQ_NUM,TEST,RET']
    for i in range(405):
        t=start+timedelta(seconds=i); a=2000+48000/(1+math.exp(-.03*(i-test_mid))); b=2000+48000/(1+math.exp(-.03*(i-180)))
        lines.append(f'{t:%Y-%m-%d},{t:%H:%M:%S},1,{a:.8f},{b:.8f}')
    return ('\n'.join(lines)+'\n').encode()


def test_browser_upload_and_result_sorting(server):
    data = synthetic_log()
    first = 'LOG_20_CH2_20261208_170002.csv'
    late = 'LOG_2_CH10_20261208_170001.csv'
    early = 'LOG_2_CH2_20261208_170000.csv'
    middle = 'LOG_2_CH2_20261208_170001.csv'
    single = 'LOG_1_CH1_20261208_170000.csv'
    def file(name):
        return {'name': name, 'mimeType': 'text/csv', 'buffer': data}

    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(accept_downloads=True)
        register(page, server, '정렬 테스트')
        page.locator('#upload-notebook-analyte').select_option('TnI')
        queue = page.locator('#file-options tr')
        names = page.locator('#file-options [data-filename]')
        page.locator('#log-files').set_input_files(file(first))
        concentration(page, 0, 9)
        transfer = page.evaluate_handle('''files => {
          const transfer = new DataTransfer();
          for (const [name, content] of files) transfer.items.add(new File([content], name, {type:'text/csv'}));
          return transfer;
        }''', [[late, data.decode()], [middle, synthetic_log(start_minute=1).decode()], [early, data.decode()]])
        page.locator('#drop-zone').dispatch_event('drop', {'dataTransfer': transfer})
        expect(names).to_have_text([first, early, middle, late])
        concentration(page, 1, 0)
        concentration(page, 2, 3)
        concentration(page, 3, 4)
        page.locator('#log-files').set_input_files(file(single))
        expect(names).to_have_text([first, early, middle, late, single])
        concentration(page, 4, 2)
        page.locator('#sort-queue').click()
        expect(names).to_have_text([single, early, middle, late, first])
        assert queue.last.locator('[data-option=concentration]').input_value() == '9'
        page.locator('#analysis-submit').click()
        expect(page.locator('#upload-status')).to_contain_text('성공 5개')
        results = page.locator('#result-rows tr[data-item-id]')
        result_names = results.locator('.result-detail-filename')
        expect(result_names).to_have_text([single, early, middle, late, first])
        page.locator('#clear-results').click()
        results.filter(has_text=early).locator('[data-select]').check()
        sort = page.locator('#result-sort')
        orders = {
            'serial:desc': [first, early, middle, late, single],
            'serial:asc': [single, early, middle, late, first],
            'channel:desc': [late, early, middle, first, single],
            'channel:asc': [single, early, middle, first, late],
            'concentration:asc': [early, single, middle, late, first],
            'concentration:desc': [first, late, middle, single, early],
            'original': [single, early, middle, late, first],
        }
        for mode, expected in orders.items():
            sort.select_option(mode)
            expect(result_names).to_have_text(expected)
            assert page.evaluate('IndexCalDashboard.selectedRows().map(r=>r.filename)') == [early]
        page.locator('#result-sort').select_option('concentration:desc')
        with page.expect_download() as download:
            page.locator('#export-selected-csv').click()
        with open(download.value.path(), encoding='utf-8-sig', newline='') as f:
            rows = list(csv.DictReader(f))
            assert len(rows) == 1 and rows[0]['filename'] == early
            assert float(rows[0]['concentration']) == 0
            assert rows[0]['concentration_unit'] == 'pg/mL'
        page.goto(server+'/companies/1/comparison')
        expect(page.locator('tr[data-selection-key]')).to_have_count(5)
        first_snapshot = json.loads(page.locator('#dashboard-data').text_content())
        assert sorted(row['filename'] for row in first_snapshot) == sorted(orders['original'])
        assert all(row['selection']['contract_version'] == 3 for row in first_snapshot)
        page.goto(server+'/companies/1/analysis')
        expect(page.locator('#upload-form')).to_have_attribute('data-ready','true')
        expect(page.locator('#upload-panel')).to_have_attribute('open', '')
        page.locator('#upload-notebook-analyte').select_option('TnI')
        new_three = 'LOG_3_CH10_20261208_180000.csv'
        new_ten = 'LOG_10_CH2_20261208_180000.csv'
        page.locator('#log-files').set_input_files([file(new_ten), file(new_three)])
        expect(names).to_have_text([new_three, new_ten])
        concentration(page, 0, 5)
        concentration(page, 1, 1)
        page.locator('#analysis-submit').click()
        expect(page.locator('#upload-status')).to_contain_text('성공 2개')
        page.goto(server+'/companies/1/comparison')
        expect(page.locator('.comparison-batch-group')).to_have_count(2)
        expect(page.locator('tr[data-selection-key]')).to_have_count(7)
        expect(page.locator('#comparison-selected-count')).to_have_text('7개 선택')
        snapshot = json.loads(page.locator('#dashboard-data').text_content())
        assert sorted(row['batch_id'] for row in snapshot) == [1, 1, 1, 1, 1, 2, 2]
        assert [row['filename'] for row in snapshot if row['batch_id'] == 2] == [new_three, new_ten]
        assert all(
            len(row['selection']['projection_key']) == 64
            for row in snapshot
        )
        browser.close()


def test_browser_retired_scenario_workspace_uses_confirmed_comparison(server):
    files = [
        {
            'name': f'LOG_{i + 1:04d}_CH1_20261208_170000.csv',
            'mimeType': 'text/csv',
            'buffer': synthetic_log(170 - i * 4),
        }
        for i in range(3)
    ]
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        register(page, server, '폐지 조건 비교 경로')
        page.locator('#upload-notebook-analyte').select_option('TnI')
        page.locator('#log-files').set_input_files(files)
        for index in range(3):
            concentration(page, index, index)
        page.locator('#analysis-submit').click()
        expect(page.locator('#upload-status')).to_contain_text('성공 3개')

        assert page.request.get(server + '/validation').status == 404
        assert page.request.post(
            server + '/companies/1/scenarios',
            data={'name': '폐지 호출', 'mode': 'manual', 'alpha': 1.025, 'run_ids': []},
            headers={'X-CSRFToken': page.locator('#dashboard-csrf').input_value()},
        ).status == 404

        page.goto(server + '/companies/1/comparison')
        expect(page.locator('#comparison-workspace')).to_be_visible()
        expect(page.locator('tr[data-selection-key]')).to_have_count(3)
        expect(page.locator('#comparison-selected-count')).to_have_text('3개 선택')
        expect(page.locator('#validation-selected-tools')).to_have_count(0)
        expect(page.locator('#scenario-panel')).to_have_count(0)
        expect(page.locator('#index-comparison-panel')).to_have_count(0)
        snapshot = json.loads(page.locator('#dashboard-data').text_content())
        assert all(
            row['comparison_contract_version'] == 3
            and row['selection']['contract_version'] == 3
            and row['selection']['basis_id'] is not None
            for row in snapshot
        )
        assert not errors, errors
        browser.close()


def test_browser_bulk_64_retry_and_selected_stats(server):
    data=[synthetic_log(170-(i%4)*4+(i//4)%3) for i in range(64)]
    files=[{'name':f'LOG_{i+1:011d}_CH1_20261208_170000.csv','mimeType':'text/csv','buffer': b'invalid CSV' if i in (22,47) else data[i]} for i in range(64)]
    with sync_playwright() as p:
        browser=p.chromium.launch();page=browser.new_page(accept_downloads=True);errors=[];page.on('pageerror',lambda e: errors.append(str(e)))
        register(page,server,'대량 테스트')
        page.locator('#upload-notebook-analyte').select_option('TnI')
        page.locator('#log-files').set_input_files(files)
        expect(page.locator('#file-options tr')).to_have_count(64)
        for i in range(64):concentration(page,i,i%4)
        page.locator('#analysis-submit').click()
        expect(page.locator('#result-rows tr[data-item-id]')).to_have_count(64,timeout=60000)
        expect(page.locator('#upload-status')).to_contain_text('성공 62개',timeout=60000)
        assert_charts(page)
        for i in (22,47):
            with page.expect_file_chooser() as chooser:
                page.locator('#file-options tr').nth(i).locator('[data-remove]').click()
            chooser.value.set_files(dict(files[i],buffer=data[i]))
        page.locator('#retry-failed').click()
        expect(page.locator('#upload-status')).to_contain_text('재시도를 완료했습니다',timeout=30000)
        expect(page.locator('#result-rows tr[data-item-id]')).to_have_count(64)
        batch_url=page.url
        response=page.request.get(batch_url+'/items').json()
        assert len(response['rows'])==64 and all(r['status']=='succeeded' for r in response['rows'])
        expect(page.locator('#stats-rows tr:not(.statistics-unit-row)')).to_have_count(4)
        assert page.locator('#stats-rows').inner_text().count('16')>=4
        expect(page.locator('#regression-n')).to_have_text('64')
        expect(page.locator('#regression-replicates')).to_have_text('16')
        expect(page.locator('#lod-note')).to_contain_text('Negative n=16')
        assert page.locator('#lod').inner_text() != '—'
        page.locator('#result-rows [data-select]').nth(0).uncheck()
        expect(page.locator('#lod-note')).to_contain_text('Negative n=15')
        page.locator('#clear-results').click()
        for index in (0,4,8):page.locator('#result-rows [data-select]').nth(index).check()
        expect(page.locator('#stats-rows tr:not(.statistics-unit-row)')).to_have_count(4)
        assert page.locator('#r2').inner_text()=='—'
        with page.expect_download() as dl:page.locator('#export-selected-csv').click()
        with open(dl.value.path(),encoding='utf-8-sig',newline='') as f:assert len(list(csv.DictReader(f)))==3
        page.reload();expect(page.locator('#result-rows tr[data-item-id]')).to_have_count(64)
        assert_charts(page)
        page.goto(server+'/companies/1/comparison')
        expect(page.locator('tr[data-selection-key]')).to_have_count(64)
        expect(page.locator('#comparison-selected-count')).to_have_text('64개 선택')
        expect(page.locator('.comparison-batch-group[data-batch-id="1"]')).to_be_visible()
        page.goto(server+'/companies/1/analysis')
        expect(page.locator('#upload-form')).to_have_attribute('data-ready','true')
        page.locator('#new-upload').click()
        page.locator('#upload-notebook-analyte').select_option('TnI')
        page.locator('#log-files').set_input_files([dict(files[0],name='LOG_999_CH1_20261208_180000.csv')])
        concentration(page,0,1)
        page.locator('#analysis-submit').click()
        expect(page.locator('.result-batch-header .batch-result-label')).to_contain_text(
            re.compile('배치 #2 .*1개 결과')
        )
        page.goto(server+'/companies/1/comparison')
        expect(page.locator('tr[data-selection-key]')).to_have_count(65)
        expect(page.locator('#comparison-selected-count')).to_have_text('65개 선택')
        snapshot = json.loads(page.locator('#dashboard-data').text_content())
        assert sorted(row['batch_id'] for row in snapshot) == [1] * 64 + [2]
        assert all(row['comparison_contract_version'] == 3 for row in snapshot)
        page.goto(server+'/batches/2')
        expect(page.locator('#upload-form')).to_have_attribute('data-ready','true')
        open_batch_visibility(page)
        page.once('dialog',lambda dialog:dialog.dismiss())
        page.get_by_role('button',name='배치 삭제').click()
        assert page.url.endswith('/batches/2')
        page.once('dialog',lambda dialog:dialog.accept())
        page.get_by_role('button',name='배치 삭제').click()
        expect(page.locator('#upload-panel')).to_have_attribute('open', '')
        assert page.request.get(server+'/batches/2').status==404
        assert not errors,errors
        browser.close()


def notebook_test_record(sample):
    return {
        'sample_type': sample,
        'detector': '',
        'detector_concentration': None,
        'detector_unit': 'µg/mL',
        'notes': '',
        'program': '',
        'wells': [],
        'steps': [],
    }


def save_notebook(page, url, payload, headers):
    current = page.request.get(url)
    assert current.ok
    baseline = current.json()
    return page.request.post(url, data={
        **payload,
        'notebook_version': baseline['notebook_version'],
        'memo_version': baseline['memo_version'],
    }, headers=headers)


def create_manifest_batch(
    page,
    server,
    csrf,
    *,
    request_key,
    filename,
    raw,
    concentration_value,
    analyte='TnI',
    notebook=None,
):
    accepted = page.request.post(
        server + '/companies/1/batch-manifests',
        data={
            'request_key': request_key,
            'analyte': analyte,
            'memo': '',
            'notebook': notebook,
            'slots': [{
                'slot_key': request_key + '-slot',
                'filename': filename,
                'size': len(raw),
                'sha256': hashlib.sha256(raw).hexdigest(),
                'concentration': concentration_value,
                'unit': 'pg/mL',
            }],
        },
        headers={'X-CSRFToken': csrf},
    )
    assert accepted.status == 201
    receipt = accepted.json()
    slot = receipt['slots'][0]
    filled = page.request.post(
        server + f"/batches/{receipt['batch_id']}/manifest/slots/fill",
        multipart={
            'slot_key': slot['slot_key'],
            'attempt_id': str(slot['current_attempt_id']),
            'file': {
                'name': filename,
                'mimeType': 'text/csv',
                'buffer': raw,
            },
        },
        headers={'X-CSRFToken': csrf},
    )
    assert filled.status == 201
    rows = page.request.get(
        server + f"/batches/{receipt['batch_id']}/items"
    ).json()['rows']
    assert len(rows) == 1
    return receipt['batch_id'], rows[0]


def test_browser_notebook_upload_validation_lock_and_history(server, tmp_path):
    import sqlite3

    data = synthetic_log()
    file = {
        'name': 'LOG_1_CH1_20261208_170000.csv',
        'mimeType': 'text/csv',
        'buffer': data,
    }
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        register(page, server, '연구노트 수명주기')
        upload = page.locator('[data-notebook-editor="upload"]')
        upload_controls = upload.locator('[data-notebook-controls]')

        upload.locator('[data-notebook-analyte]').select_option('TnI')
        page.locator('#log-files').set_input_files(file)
        concentration(page, 0, 1)
        page.locator('#analysis-submit').click()
        expect(page.locator('#upload-status')).to_contain_text(
            '성공 1개 · 실패/중단 0개',
            timeout=30000,
        )
        expect(
            page.locator('.result-batch-header .batch-result-label')
        ).to_contain_text(re.compile('배치 #1 .*1개 결과'), timeout=30000)
        expect(page.locator('.result-batch-header')).to_contain_text(
            'TnI · 농도 단위 pg/mL · 당시 기준 #1'
        )
        assert page.request.get(server + '/batches/1/notebook').json()['id'] is None
        expect(upload_controls).to_have_attribute('disabled', '')
        expect(upload.locator('[data-notebook-status]')).to_contain_text('새 분석을 눌러')

        page.locator('#new-upload').click()
        expect(upload_controls).not_to_have_attribute('disabled', '')
        open_upload_notebook(page)
        upload.locator('[data-record-field="sample_type"]').fill('분석 대상 없는 기록')
        page.locator('#log-files').set_input_files(file)
        concentration(page, 0, 2)
        page.locator('#analysis-submit').click()
        expect(upload.locator('[data-notebook-status]')).to_contain_text('분석 대상을 선택')
        expect(page.locator('#batch-history option')).to_have_count(2)

        upload.locator('[data-notebook-analyte]').select_option('TnI')
        expect(upload.locator('[data-notebook-status]')).to_contain_text('입력한 연구노트 초안을 유지했습니다')
        expect(upload.locator('[data-record-field="sample_type"]')).to_have_value('분석 대상 없는 기록')
        upload.locator('[data-record-field="sample_type"]').fill('보관할 시료 기록')
        upload_memo = '𐀀' * 4000 + '\n\n' + 'b' * 4000
        upload.locator('[data-batch-memo]').fill(upload_memo)
        upload.locator('[data-notebook-profile-name]').fill('기준 프로파일')
        upload.locator('[data-notebook-save-profile]').click()
        expect(upload.locator('[data-notebook-status]')).to_contain_text('새 프로파일 판본')
        profile_id = int(upload.locator('[data-notebook-profile]').input_value())

        page.evaluate('''() => {
          const original = window.fetch.bind(window);
          window.fetch = (input, options = {}) => {
            if (String(input).endsWith('/companies/1/batch-manifests') && options.method === 'POST') {
              return new Promise((resolve, reject) => {
                window.releaseCreate = () => original(input, options).then(resolve, reject);
              });
            }
            return original(input, options);
          };
        }''')
        page.locator('#analysis-submit').click()
        page.wait_for_function('typeof window.releaseCreate === "function"')
        expect(upload_controls).to_have_attribute('disabled', '')
        page.evaluate('window.releaseCreate(); void 0')
        expect(page.locator('#upload-status')).to_contain_text(
            '성공 1개 · 실패/중단 0개',
            timeout=30000,
        )
        expect(
            page.locator('.result-batch-header .batch-result-label')
        ).to_contain_text(re.compile('배치 #2 .*1개 결과'), timeout=30000)
        expect(upload_controls).to_have_attribute('disabled', '')
        stored = page.request.get(server + '/batches/2/notebook').json()
        assert stored['analyte'] == 'TnI'
        assert stored['profile_id'] == profile_id
        assert stored['record']['sample_type'] == '보관할 시료 기록'
        assert stored['memo'] == upload_memo
        current = page.locator('[data-notebook-editor="current"]')
        page.locator('#batch-notebook-panel').evaluate('panel => { panel.open = true; }')
        expect(current.locator('[data-record-field="sample_type"]')).to_have_value('보관할 시료 기록')
        toolbar = current.locator('.notebook-archive__toolbar')
        save_record = toolbar.get_by_role('button', name='변경 내용 저장')
        expect(current.locator('[data-notebook-save-record]')).to_have_count(1)
        expect(save_record).to_be_enabled()
        toolbar.locator('[data-notebook-save-profile]').focus()
        page.keyboard.press('Tab')
        expect(save_record).to_be_focused()

        csrf = page.locator('#notebook-csrf').input_value()
        newer = page.request.post(
            server + '/companies/1/notebook/profiles',
            data={
                'analyte': 'TnI',
                'name': '기준 프로파일',
                'record': notebook_test_record('새 프로파일 판본'),
            },
            headers={'X-CSRFToken': csrf},
        )
        assert newer.ok
        assert page.evaluate('IndexCalNotebook.reloadBatch(2)') is True
        historical = current.locator('[data-notebook-profile] option[data-historical-profile]')
        expect(historical).to_have_count(1)
        expect(historical).to_be_disabled()
        assert historical.evaluate('option => option.selected')
        assert historical.get_attribute('value') == f'historical:{profile_id}'

        long_record = '긴' * 4000 + '\n\n' + '𐀀' * 4000
        current.locator('[data-batch-memo]').fill(long_record)
        current.locator('[data-notebook-save-record]').click()
        expect(current.locator('[data-notebook-status]')).to_contain_text('저장했습니다')
        updated = page.request.get(server + '/batches/2/notebook').json()
        assert updated['profile_id'] == profile_id and updated['id'] == stored['id']
        assert updated['memo'] == long_record

        reader = browser.new_page()
        reader.goto(server + '/batches/2')
        readonly_sample = reader.locator('[data-notebook-editor="current"] [data-batch-memo]')
        expect(readonly_sample).to_have_attribute('readonly', '')
        expect(readonly_sample).to_have_value(long_record)
        expect(reader.locator('[data-notebook-save-record]')).to_have_count(0)
        assert readonly_sample.evaluate(
            "el => {const style=getComputedStyle(el); return style.whiteSpace==='pre-wrap' && style.userSelect==='text';}"
        )

        legacy_memo = '첫 줄\r\n둘째 줄\r마지막 줄'
        legacy = {
            **updated['record'], 'sample': 'legacy 007', 'program': 'recorded version',
            'wells': [{'well': '7', 'unit': 'archived unit', 'notes': 'archived well note'},
                      {'well': '1', 'volume': 12}],
            'steps': [{'well': 'tip', 'notes': 'legacy tip'}, {'well': '7', 'notes': 'first'},
                      {'well': '7', 'notes': 'second'}, {'well': '8', 'notes': 'legacy ref'}],
        }
        note_url = server + '/batches/2/notebook'
        saved_legacy = save_notebook(page, note_url, {
            'memo': legacy_memo, 'analyte': 'TnI', 'profile_id': profile_id, 'record': legacy,
        }, headers={'X-CSRFToken': csrf})
        assert saved_legacy.ok
        legacy_id = saved_legacy.json()['id']
        with sqlite3.connect(tmp_path / 'indexcal.sqlite3') as db:
            db.execute("UPDATE notebook_revisions SET record=json_set(record, '$.notes', ?) WHERE id=?",
                       ('retired text from an old version', legacy_id))
        assert page.evaluate('IndexCalNotebook.reloadBatch(2)') is True
        memo = current.locator('[data-batch-memo]')
        expect(memo).to_have_value(legacy_memo.replace('\r\n', '\n').replace('\r', '\n'))
        historical_well = current.locator('[data-well-row="1"]')
        historical_volume = historical_well.locator('[data-well-field="volume"]')
        historical_volume.fill('13')
        historical_volume.fill('12')
        expect(historical_well.locator('[data-well-readonly="unit"]')).to_have_text('단위 기록 없음')
        current.locator('[data-notebook-save-record]').click()
        expect(current.locator('[data-notebook-status]')).to_have_text('변경된 내용이 없습니다.')
        unchanged = page.request.get(note_url).json()
        assert unchanged['id'] == legacy_id
        assert not next(w for w in unchanged['record']['wells'] if w['well'] == '1')['unit']
        current.locator('[data-notebook-profile]').select_option(str(newer.json()['id']))
        current.locator('[data-record-field="sample_type"]').fill('보관할 시료 기록')
        wells = current.locator('[data-well-row]')
        expect(wells).to_have_count(9)
        assert all(well.locator('[data-well-field]').count() == 4 for well in wells.all())
        expect(current.locator('[data-notebook-append-step="tip"], [data-notebook-append-step="8"]')).to_have_count(0)
        current.locator('[data-notebook-append-step="7"]').click()
        current.get_by_role('button', name='2번째 수행 기록 삭제').click()
        current.locator('[data-record-field="sample_id"]').fill('0004')
        with page.expect_request(lambda request: request.url == note_url and request.method == 'POST') as saving:
            current.locator('[data-notebook-save-record]').click()
        assert 'memo' not in saving.value.post_data_json and 'notes' not in saving.value.post_data_json['record']
        expect(current.locator('[data-notebook-status]')).to_contain_text('저장했습니다')
        rec = page.request.get(note_url).json()
        assert rec['memo'] == legacy_memo
        assert rec['record']['notes'] == ''
        with sqlite3.connect(tmp_path / 'indexcal.sqlite3') as db:
            assert db.execute("SELECT json_extract(record, '$.notes') FROM notebook_revisions WHERE id=?", (legacy_id,)).fetchone() == ('retired text from an old version',)
        assert rec['record']['steps'] == [legacy['steps'][0], *legacy['steps'][2:], {'well': '7', 'notes': ''}]
        assert rec['record']['sample'] == legacy['sample'] and rec['record']['program'] == legacy['program']
        check_well = next(well for well in rec['record']['wells'] if well['well'] == '7')
        assert check_well['notes'] == 'archived well note' and check_well['unit'] == 'archived unit'

        reader.set_viewport_size({'width': 400, 'height': 900})
        reader.goto(server + '/companies/1/comparison')
        rows = reader.locator('tr[data-selection-key]')
        expect(rows).to_have_count(2)
        rows.first.locator('[data-row-select]').uncheck()
        before = rows.evaluate_all(
            'rows => rows.map(row => [row.dataset.selectionKey, '
            'row.querySelector("[data-row-select]").checked])'
        )
        reader.locator(
            '.comparison-batch-group[data-batch-id="2"] '
            '.comparison-notebook summary'
        ).click()
        disclosure = reader.locator(
            '.comparison-batch-group[data-batch-id="2"] '
            '.comparison-notebook[open]'
        )
        expect(disclosure).to_contain_text('종류: 보관할 시료 기록 · ID: 0004')
        expect(disclosure).to_contain_text('legacy 007')
        expect(disclosure).to_contain_text('archived well note')
        assert disclosure.locator('input, textarea, select, button').count() == 0
        assert rows.evaluate_all(
            'rows => rows.map(row => [row.dataset.selectionKey, '
            'row.querySelector("[data-row-select]").checked])'
        ) == before
        overflow = reader.evaluate('''() => ({
            page: document.documentElement.scrollWidth,
            viewport: window.innerWidth,
            elements: [...document.querySelectorAll('main *')]
                .filter(el => el.getBoundingClientRect().right > window.innerWidth + 1)
                .slice(0, 12).map(el => `${el.tagName}#${el.id}.${el.className}`)
        })''')
        assert overflow['page'] <= overflow['viewport'] + 1, overflow

        page.reload()
        page.locator('#batch-notebook-panel > summary').click()
        classification = page.locator('.notebook-archive-panel--classify')
        classification.locator(':scope > summary').click()
        for analyte, draft in [('Aβ42 oligomer', 'unsaved draft\nline two'), ('TnI', '')]:
            memo.fill(draft)
            classification.locator('[data-classify-batch][value="2"]').check()
            classification.locator('[data-notebook-analyte]').select_option(analyte)
            classification.locator('[data-classify-save]').click()
            expect(current.locator('[data-notebook-analyte]')).to_have_value(analyte)
            expect(current.locator('[data-notebook-controls]')).to_be_enabled()
            expect(memo).to_have_value(draft)
            revision = page.request.get(note_url).json()['id']
            current.locator('[data-notebook-save-record]').click()
            expect(current.locator('[data-notebook-status]')).to_contain_text('저장했습니다')
            saved = page.request.get(note_url).json()
            assert (saved['memo'], saved['id']) == (draft, revision)

        assert save_notebook(
            page,
            note_url,
            {'memo': 'authorized hidden archive'},
            {'X-CSRFToken': csrf},
        ).ok
        assert page.request.post(server + '/batches/2/visibility', form={'csrf_token': csrf, 'visibility': 'hidden'}).ok
        page.goto(server + '/companies/1/comparison')
        hidden = page.locator(
            '.comparison-batch-group[data-batch-id="2"] '
            '.comparison-notebook'
        )
        hidden.locator('summary').click()
        expect(hidden).to_contain_text('authorized hidden archive')
        assert page.request.post(server + '/companies/1/lock', form={'csrf_token': csrf}).ok
        with page.expect_response(lambda response: response.url == note_url + '?view=summary') as denied:
            hidden.locator('summary').click()
            hidden.locator('summary').click()
        assert denied.value.status == 404
        expect(hidden).to_contain_text('현재 이 연구노트를 볼 수 없습니다.')
        expect(hidden).not_to_contain_text('authorized hidden archive')
        reader.close()
        browser.close()


def test_browser_dashboard_focus_range_and_version_view(server):
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(accept_downloads=True)
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        register(page, server, '결과 판독 테스트')
        page.locator('#upload-notebook-analyte').select_option('TnI')
        page.locator('#log-files').set_input_files([
            {'name': f'LOG_{i}_CH1_20261208_170000.csv', 'mimeType': 'text/csv', 'buffer': synthetic_log(166 + i)}
            for i in (1, 2, 3)
        ])
        for i in range(3):
            concentration(page, i, i)
        page.locator('#analysis-submit').click()
        expect(page.locator('#upload-status')).to_contain_text(
            '성공 3개 · 실패/중단 0개',
            timeout=30000,
        )
        rows = page.locator('#result-rows tr[data-item-id]')
        expect(rows).to_have_count(3, timeout=30000)
        page.wait_for_function(
            "() => [...document.querySelectorAll("
            "'#result-rows tr[data-item-id]'"
            ")].every(row => row.dataset.runId)"
        )
        second_id = int(rows.nth(1).get_attribute('data-run-id'))
        rows.nth(1).locator('[data-select]').uncheck()
        rows.nth(1).locator('td').nth(2).click()
        expect(page.locator('#focus-run')).to_contain_text(f'결과 #{second_id}')
        expect(page.locator('#focus-raw-plot svg.main-svg').first).to_be_visible()
        expect(page.locator('#focus-normalized-plot')).to_be_hidden()
        expect(page.locator('#selected-count')).to_have_text('2개 선택')
        rows.nth(1).locator('[data-select]').check()
        page.locator('#regression-min').fill('1')
        page.locator('#regression-max').fill('2')
        expect(page.locator('#regression-levels')).to_have_text('2')
        expect(page.locator('#regression-n')).to_have_text('2')
        expect(page.locator('#r2')).to_have_text('—')
        page.locator('#regression-min').fill('3')
        expect(page.locator('#regression-min')).to_have_attribute('aria-invalid', 'true')
        page.locator('#regression-min').fill('')
        page.locator('#regression-max').fill('')
        expect(page.locator('#regression-levels')).to_have_text('3')
        page.locator('#regression-min').fill('10')
        expect(page.locator('#regression-n')).to_have_text('0')
        page.wait_for_function("document.querySelector('#linearity-chart').data?.some(trace => trace.name === '회귀 범위 밖' && trace.customdata.length === 3)")
        page.evaluate("document.querySelector('#linearity-chart').emit('plotly_click', {points: [{customdata: Number(document.querySelector('#result-rows tr[data-item-id]').dataset.runId)}]})")
        first_id = rows.first.get_attribute('data-run-id')
        expect(page.locator('#focus-run')).to_contain_text(f'결과 #{first_id}')
        expect(page.locator('#selected-count')).to_have_text('3개 선택')
        page.locator('#regression-min').fill('')

        page.reload()
        expect(page.locator('#upload-panel')).not_to_have_attribute('open', '')
        expect(page.locator('#batch-history option:checked')).to_contain_text('배치 #1')
        expect(page.locator('#result-view option')).to_have_count(2)
        page.locator('#result-view').select_option('stored')
        rows.nth(1).locator('td').nth(2).click()
        expect(page.locator('#focus-run')).to_contain_text(f'결과 #{second_id}')
        value = page.request.get(
            server + f'/runs/{second_id}/focus?view=stored'
        ).json()
        assert value['view'] == 'stored'
        assert value['alpha'] == value['stored_alpha']
        assert value['derived'] is None
        with page.expect_download() as downloaded:
            page.locator('#export-selected-csv').click()
        with open(downloaded.value.path(), encoding='utf-8-sig', newline='') as stream:
            exported = list(csv.DictReader(stream))
        assert len(exported) == 3
        assert all(row['result_view'] == 'stored' for row in exported)
        assert all(float(row['alpha']) == float(row['stored_alpha']) for row in exported)
        page.set_viewport_size({'width': 400, 'height': 900})
        page.wait_for_function('document.documentElement.scrollWidth <= window.innerWidth + 1')
        expect(page.locator('#focus-run')).to_be_visible()
        expect(page.locator('#result-view')).to_be_visible()
        assert not errors, errors
        browser.close()


def test_browser_notebook_late_failed_and_cross_batch_responses(server):
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        register(page, server, '연구노트 응답 순서')
        upload = page.locator('[data-notebook-editor="upload"]')
        open_upload_notebook(page)
        page.evaluate(
            """() => {
              const original = window.fetch.bind(window);
              window.__holdCompanyNotebook = true;
              window.__holdBatchNotebook = false;
              window.__holdNotebookSave = false;
              window.__companyNotebookRequests = [];
              window.__batchNotebookRequests = [];
              window.__notebookSaveRequests = [];
              window.fetch = (input, options = {}) => {
                const url = String(input);
                const method = String(options.method || 'GET').toUpperCase();
                if (window.__holdCompanyNotebook && method === 'GET' && url.includes('/companies/1/notebook?')) {
                  return new Promise(resolve => window.__companyNotebookRequests.push({url, resolve}));
                }
                if (window.__holdBatchNotebook && method === 'GET' && /\\/batches\\/\\d+\\/notebook$/.test(url)) {
                  return new Promise(resolve => window.__batchNotebookRequests.push({url, resolve}));
                }
                if (window.__holdNotebookSave && method === 'POST' && /\\/batches\\/\\d+\\/notebook$/.test(url)) {
                  return new Promise(resolve => window.__notebookSaveRequests.push({url, resolve}));
                }
                return original(input, options);
              };
            }"""
        )

        upload.locator('[data-notebook-analyte]').select_option('TnI')
        page.wait_for_function('window.__companyNotebookRequests.length === 1')
        expect(upload.locator('[data-record-field="sample_type"]')).to_be_disabled()
        upload.locator('[data-notebook-analyte]').select_option('Aβ42 oligomer')
        page.wait_for_function('window.__companyNotebookRequests.length === 2')
        page.evaluate(
            """() => window.__companyNotebookRequests[1].resolve(new Response(JSON.stringify({
              recent: {sample_type: '새 분석 대상 기록'},
              profiles: [{id: 22, name: '새 프로파일', revision: 1, record: {sample_type: '새 프로파일 기록'}}]
            }), {status: 200, headers: {'Content-Type': 'application/json'}}))"""
        )
        expect(upload.locator('[data-notebook-recent-preview]')).to_contain_text('새 분석 대상 기록')
        expect(upload.locator('[data-record-field="sample_type"]')).to_have_value('')
        upload.locator('[data-record-field="sample_type"]').fill('응답 뒤 사용자 수정')
        page.evaluate(
            """() => window.__companyNotebookRequests[0].resolve(new Response(JSON.stringify({
              recent: {sample_type: '늦게 도착한 이전 기록'},
              profiles: [{id: 11, name: '이전 프로파일', revision: 1, record: {sample_type: '이전 값'}}]
            }), {status: 200, headers: {'Content-Type': 'application/json'}}))"""
        )
        page.evaluate('new Promise(resolve => setTimeout(resolve, 0))')
        expect(upload.locator('[data-record-field="sample_type"]')).to_have_value('응답 뒤 사용자 수정')
        expect(upload.locator('[data-notebook-recent-preview]')).not_to_contain_text('늦게 도착한 이전 기록')
        expect(upload.locator('[data-notebook-profile] option')).to_have_count(2)
        expect(upload.locator('[data-notebook-profile] option').nth(1)).to_contain_text('새 프로파일')

        upload.locator('[data-notebook-analyte]').select_option('TnI')
        page.wait_for_function('window.__companyNotebookRequests.length === 3')
        expect(upload.locator('[data-record-field="sample_type"]')).to_be_disabled()
        page.evaluate(
            """() => window.__companyNotebookRequests[2].resolve(new Response(
              JSON.stringify({error: '불러오기 실패'}),
              {status: 503, headers: {'Content-Type': 'application/json'}}
            ))"""
        )
        expect(upload.locator('[data-notebook-status]')).to_contain_text('불러오기 실패')
        expect(upload.locator('[data-notebook-save-profile]')).to_be_disabled()
        error = page.evaluate(
            """async () => {
              try {
                await IndexCalNotebook.serializeUpload();
                return '';
              } catch (caught) {
                return caught.message;
              }
            }"""
        )
        assert '불러오지 못했습니다' in error

        csrf = page.locator('#notebook-csrf').input_value()
        batch_ids = []
        for index, sample in enumerate(('첫 배치 기록', '둘째 배치 기록'), 1):
            batch_id, _ = create_manifest_batch(
                page,
                server,
                csrf,
                request_key=f'notebook-response-{index}',
                filename=f'LOG_{index}_CH1_20261208_17000{index}.csv',
                raw=synthetic_log(170 + index, index),
                concentration_value=index,
                notebook={
                    'analyte': 'TnI',
                    'profile_id': None,
                    'record': notebook_test_record(sample),
                },
            )
            batch_ids.append(batch_id)

        page.evaluate('window.__holdBatchNotebook = true')
        page.evaluate(f'void IndexCalNotebook.reloadBatch({batch_ids[0]})')
        page.evaluate(f'void IndexCalNotebook.reloadBatch({batch_ids[1]})')
        page.wait_for_function('window.__batchNotebookRequests.length === 2')
        page.evaluate(
            """() => window.__batchNotebookRequests[1].resolve(new Response(JSON.stringify({
              id: 202, analyte: '', profile_id: null, record: {sample_type: '둘째 응답'}
            }), {status: 200, headers: {'Content-Type': 'application/json'}}))"""
        )
        current = page.locator('[data-notebook-editor="current"]')
        expect(current.locator('[data-record-field="sample_type"]')).to_have_value('둘째 응답')
        page.evaluate(
            """() => window.__batchNotebookRequests[0].resolve(new Response(JSON.stringify({
              id: 101, analyte: '', profile_id: null, record: {sample_type: '늦은 첫째 응답'}
            }), {status: 200, headers: {'Content-Type': 'application/json'}}))"""
        )
        page.evaluate('new Promise(resolve => setTimeout(resolve, 0))')
        expect(current).to_have_attribute('data-batch-id', str(batch_ids[1]))
        expect(current.locator('[data-record-field="sample_type"]')).to_have_value('둘째 응답')

        page.evaluate(f'void IndexCalNotebook.reloadBatch({batch_ids[0]})')
        page.wait_for_function('window.__batchNotebookRequests.length === 3')
        page.evaluate(
            """() => window.__batchNotebookRequests[2].resolve(new Response(
              JSON.stringify({error: '배치 불러오기 실패'}),
              {status: 503, headers: {'Content-Type': 'application/json'}}
            ))"""
        )
        expect(current.locator('[data-notebook-controls]')).to_have_attribute('disabled', '')
        expect(current.locator('[data-notebook-status]')).to_contain_text('저장할 수 없습니다')

        page.evaluate(
            """() => {
              window.__holdCompanyNotebook = false;
              window.__holdBatchNotebook = false;
            }"""
        )
        assert page.evaluate(f'IndexCalNotebook.reloadBatch({batch_ids[1]})') is True
        page.locator('#batch-notebook-panel').evaluate('panel => { panel.open = true; }')
        current.locator('[data-record-field="sample_type"]').fill('저장 응답 대기 중')
        page.evaluate('window.__holdNotebookSave = true')
        current.locator('[data-notebook-save-record]').click()
        page.wait_for_function('window.__notebookSaveRequests.length === 1')
        assert page.evaluate(f'IndexCalNotebook.reloadBatch({batch_ids[0]})') is True
        page.evaluate(
            """() => window.__notebookSaveRequests[0].resolve(new Response(
              JSON.stringify({id: 999}),
              {status: 200, headers: {'Content-Type': 'application/json'}}
            ))"""
        )
        expect(current.locator('[data-notebook-controls]')).not_to_have_attribute('disabled', '')
        expect(current).to_have_attribute('data-batch-id', str(batch_ids[0]))
        expect(current.locator('[data-record-field="sample_type"]')).to_have_value('첫 배치 기록')
        page.evaluate('''() => {
          const original = window.fetch.bind(window);
          window.fetch = (input, options = {}) => {
            if (String(input).endsWith('/notebook/profiles') && options.method === 'POST') {
              return new Promise(resolve => { window.releaseProfile = resolve; });
            }
            return original(input, options);
          };
        }''')
        current.locator('[data-notebook-profile-name]').fill('이전 배치 프로파일')
        current.locator('[data-notebook-save-profile]').click()
        page.wait_for_function('typeof window.releaseProfile === "function"')
        expect(current.locator('[data-notebook-controls]')).to_have_attribute('disabled', '')
        assert page.evaluate(f'IndexCalNotebook.reloadBatch({batch_ids[1]})') is True
        page.evaluate('''() => window.releaseProfile(new Response(JSON.stringify({
          id: 999, name: '이전 배치 프로파일', revision: 1, record: {sample: '이전 값'}
        }), {status: 200, headers: {'Content-Type': 'application/json'}}))''')
        expect(current.locator('[data-notebook-profile]')).to_have_value('')
        expect(current.locator('[data-record-field="sample_type"]')).to_have_value('둘째 배치 기록')
        browser.close()


def test_browser_shared_archive_review_and_withdrawal(server):
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        register(page, server, '공동 보관함 테스트')
        data = synthetic_log()
        page.locator('#upload-notebook-analyte').select_option('TnI')
        page.locator('#log-files').set_input_files([
            {'name': f'LOG_{i}_CH1_20261208_170000.csv', 'mimeType': 'text/csv', 'buffer': data}
            for i in (1, 2)
        ])
        concentration(page, 0, 0)
        concentration(page, 1, 1)
        page.locator('#analysis-submit').click()
        expect(page.locator('#upload-status')).to_contain_text(
            '성공 2개 · 실패/중단 0개',
            timeout=30000,
        )
        expect(page.locator('#result-rows tr[data-item-id]')).to_have_count(2, timeout=30000)
        csrf = page.locator('#notebook-csrf').input_value()
        response = save_notebook(
            page,
            server + '/batches/1/notebook',
            {'analyte': 'TnI', 'profile_id': None, 'record': notebook_test_record('보관 자료')},
            {'X-CSRFToken': csrf},
        )
        assert response.ok
        review = page.locator('#batch-review-panel')
        review.locator('summary').click()
        review.locator('[data-review-refresh]').click()
        expect(review.locator('[data-review-analyte]')).to_contain_text('TnI')
        expect(review.locator('[data-review-include]')).to_have_count(2)
        review.locator('[data-review-include]').last.uncheck()
        review.locator('[data-review-reason]').last.fill('사용자 제외')
        review.locator('[data-review-submit]').click()
        expect(review.locator('[data-review-status]')).to_contain_text('검토를 완료')
        review.locator('[data-share-item]').first.check()
        expect(review.locator('[data-share-submit]')).to_be_enabled()
        review.locator('[data-review-include]').first.uncheck()
        expect(review.locator('[data-share-submit]')).to_be_disabled()
        review.locator('[data-review-include]').first.check()
        review.locator('[data-review-submit]').click()
        expect(review.locator('[data-review-status]')).to_contain_text('검토를 완료')
        review.locator('[data-share-item]').first.check()
        review.locator('[data-share-submit]').click()
        expect(review.locator('[data-withdraw-submit]')).to_have_count(1)
        expect(review.locator('[data-share-item]').first).to_be_disabled()
        reader = browser.new_page()
        reader.goto(server + '/shared')
        expect(reader.locator('[data-shared-rows] tr[data-copy-id]')).to_have_count(1)
        reader.locator('#shared-analyte-filter').select_option('TnI')
        reader.locator('[data-shared-rows] tr button').click()
        expect(reader.locator('[data-detail-notebook]')).to_contain_text('보관 자료')
        with reader.expect_download() as download:
            reader.locator('[data-detail-download]').click()
        assert download.value.path().read_bytes() == data
        page.evaluate('''() => {
          const original = window.fetch.bind(window);
          window.fetch = (input, options = {}) => {
            if (String(input).endsWith('/withdraw') && options.method === 'POST') {
              return new Promise((resolve, reject) => {
                window.releaseWithdraw = () => original(input, options).then(resolve, reject);
              });
            }
            return original(input, options);
          };
        }''')
        review.locator('[data-active-copies] input').fill('등록 철회 테스트')
        review.locator('[data-withdraw-submit]').click()
        page.wait_for_function('typeof window.releaseWithdraw === "function"')
        page.evaluate('''() => {
          for (const pending of [true, false]) document.dispatchEvent(new CustomEvent('indexcal:review-change', {detail: {batchId: 1, pending}}));
        }''')
        expect(review.locator('[data-withdraw-submit]')).to_have_count(1)
        page.evaluate('window.releaseWithdraw(); void 0')
        expect(review.locator('[data-withdraw-submit]')).to_have_count(0)
        reader.reload()
        expect(reader.locator('[data-shared-rows] tr[data-copy-id]')).to_have_count(0)
        expect(reader.locator('[data-shared-empty]')).to_be_visible()
        reader.close()
        browser.close()


def test_browser_shared_frozen_snapshot_workspace(server):
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        register(page, server, '공동 동결 비교 테스트')
        page.locator('#upload-notebook-analyte').select_option('TnI')
        page.locator('#log-files').set_input_files([
            {'name': f'LOG_{i}_CH1_20261208_170000.csv', 'mimeType': 'text/csv', 'buffer': synthetic_log(160 + i)}
            for i in (1, 2)
        ])
        for i in range(2):
            concentration(page, i, i)
        page.locator('#analysis-submit').click()
        expect(page.locator('#upload-status')).to_contain_text(
            '성공 2개 · 실패/중단 0개',
            timeout=30000,
        )
        expect(page.locator('#result-rows tr[data-item-id]')).to_have_count(2)
        csrf = page.locator('#notebook-csrf').input_value()
        headers = {'X-CSRFToken': csrf}
        assert save_notebook(
            page,
            server + '/batches/1/notebook',
            {'analyte': 'TnI', 'profile_id': None, 'record': notebook_test_record('보존 기록')},
            headers,
        ).ok
        state = page.request.get(server + '/batches/1/review').json()
        review = page.request.post(server + '/batches/1/review', data={'excluded': [], 'review_token': state['review_token']}, headers=headers).json()
        share = page.request.post(server + '/batches/1/share', data={'review_id': review['review_id'], 'item_ids': [item['item_id'] for item in review['items']]}, headers=headers)
        assert share.ok
        copy_ids = share.json()['copy_ids']

        records = page.request.get(
            server + '/shared/records?analyte=TnI'
        ).json()['rows']
        assert [row['id'] for row in records] == copy_ids
        assert all(
            row['snapshot']['shared_snapshot_version'] == 2
            and row['snapshot']['basis_id'] is not None
            and row['snapshot']['method_version']
            and isinstance(row['snapshot']['alpha'], (int, float))
            and isinstance(row['snapshot']['gamma'], (int, float))
            and isinstance(row['snapshot']['soft_lambda'], (int, float))
            for row in records
        )
        assert save_notebook(
            page,
            server + '/batches/1/notebook',
            {
                'analyte': 'TnI',
                'profile_id': None,
                'record': notebook_test_record('등록 뒤 변경 기록'),
            },
            headers,
        ).ok

        page.goto(server + '/shared')
        page.locator('#shared-analyte-filter').select_option('TnI')
        expect(page.locator('[data-shared-rows] tr[data-copy-id]')).to_have_count(2)
        expect(page.locator('[data-comparison-count]')).to_have_text('2개 사본')
        expect(page.locator('[data-unit-chart]')).to_have_count(1)
        expect(
            page.locator('[data-unit-chart] svg.main-svg').first
        ).to_be_visible()
        expect(page.locator('[data-comparison-results]')).to_be_visible()
        assert page.locator(
            '[data-comparison-save], [data-comparison-preview], '
            '[data-comparison-workspace]'
        ).count() == 0
        first = page.locator(
            f'[data-shared-rows] tr[data-copy-id="{copy_ids[0]}"]'
        )
        first.get_by_role('button', name='상세 · 원본').click()
        expect(page.locator('[data-detail-summary]')).to_contain_text('등록 계산 기준')
        expect(page.locator('[data-detail-notebook]')).to_contain_text('보존 기록')
        expect(page.locator('[data-detail-notebook]')).not_to_contain_text('등록 뒤 변경 기록')
        expect(page.locator('[data-detail-provenance]')).to_contain_text(
            '"shared_snapshot_version": 2'
        )
        page.set_viewport_size({'width': 400, 'height': 900})
        page.wait_for_function('document.documentElement.scrollWidth <= window.innerWidth + 1')
        expect(page.locator('[data-shared-detail]')).to_be_visible()
        assert not errors, errors
        browser.close()


def test_browser_shared_navigation_and_compact_result_layout(server):
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={'width': 1280, 'height': 900})
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        register(page, server, 'A workspace')
        register(page, server, 'B workspace')
        tabs = page.locator('.main-tabs')
        def assert_workspace_links(company_id):
            expect(tabs.locator('a')).to_have_count(3)
            expect(tabs.get_by_text('분석', exact=True)).to_have_attribute('href', f'/companies/{company_id}/analysis')
            expect(tabs.get_by_text('비교', exact=True)).to_have_attribute('href', f'/companies/{company_id}/comparison')
            expect(tabs.get_by_text('공동 자료', exact=True)).to_have_attribute('href', '/shared')
            expect(tabs.get_by_text('Index 검증', exact=True)).to_have_count(0)
            expect(tabs.get_by_text('공동 검증', exact=True)).to_have_count(0)
            expect(page.locator('#company-select')).to_have_value(str(company_id))

        assert_workspace_links(2)
        page.locator('[data-operator-menu] > summary').click()
        expect(page.get_by_role('link', name='α 관리')).to_have_attribute(
            'href', '/companies/2#channel-calibrations'
        )
        page.locator('[data-operator-menu] > summary').click()
        page.locator('#upload-notebook-analyte').select_option('__other__')
        page.locator('#upload-notebook-analyte-other').fill('Archive')
        page.locator('#log-files').set_input_files([{
            'name': 'LOG_12345678901234_CH1_20261208_170000.csv', 'mimeType': 'text/csv',
            'buffer': synthetic_log(),
        }])
        concentration(page, 0, 1)
        page.locator('#analysis-submit').click()
        expect(page.locator('#upload-status')).to_contain_text(
            '성공 1개 · 실패/중단 0개',
            timeout=30000,
        )
        row = page.locator('#result-rows tr[data-item-id]')
        expect(row).to_have_count(1)
        expect(page.locator('.batch-coefficient-summary')).to_contain_text(re.compile('α.*γ.*λ'))
        expect(row.locator('td')).to_have_count(7)
        assert row.evaluate('r => r.getBoundingClientRect().height <= 85 && document.documentElement.scrollWidth <= innerWidth + 1')
        row.locator('.result-row-details summary').click()
        expect(row.locator('.result-coefficient-trace')).to_contain_text(re.compile('α.*γ.*λ'))
        expect(row.locator('.result-detail-links a')).to_have_count(2)
        expect(row.locator('.result-device .result-subtext')).to_have_text('CH1')
        csrf = page.locator('#notebook-csrf').input_value()
        headers = {'X-CSRFToken': csrf}
        assert save_notebook(
            page,
            server + '/batches/1/notebook',
            {'analyte': 'Archive', 'profile_id': None, 'record': {'sample': 'Long archived label ' * 100}},
            headers,
        ).ok
        state = page.request.get(server + '/batches/1/review').json()
        approved = page.request.post(server + '/batches/1/review', data={'excluded': [], 'review_token': state['review_token']}, headers=headers).json()
        assert page.request.post(server + '/batches/1/share', data={'review_id': approved['review_id'], 'item_ids': [approved['items'][0]['item_id']]}, headers=headers).ok
        page.reload()
        for selector in ['#upload-panel', '#batch-review-panel']:
            assert page.locator(selector).evaluate('el => el.querySelector("summary").getBoundingClientRect().top >= el.getBoundingClientRect().top')
        tabs.get_by_text('공동 자료', exact=True).click()
        assert_workspace_links(2)
        expect(page.locator('[data-shared-rows] tr[data-copy-id]')).to_have_count(1)
        assert page.locator('.shared-list-panel').evaluate('''el => el.querySelector('.panel-head').getBoundingClientRect().top >= el.getBoundingClientRect().top &&
          el.querySelector('.table-wrap').scrollWidth <= el.querySelector('.table-wrap').clientWidth + 1''')
        page.locator('[data-shared-rows] tr button').click()
        expect(page.locator('[data-shared-detail]')).to_be_visible()
        expect(page.locator('[data-detail-notebook]')).to_contain_text('Long archived label')
        assert page.locator('[data-shared-detail]').evaluate('el => el.querySelector(".panel-head").getBoundingClientRect().top >= el.getBoundingClientRect().top')
        page.set_viewport_size({'width': 400, 'height': 900})
        page.wait_for_function('document.documentElement.scrollWidth <= window.innerWidth + 1')
        page.set_viewport_size({'width': 1280, 'height': 900})
        page.locator('#company-select').select_option('1')
        expect(page).to_have_url(server + '/companies/1/analysis')
        assert_workspace_links(1)
        page.locator('[data-operator-menu] > summary').click()
        expect(page.get_by_role('link', name='α 관리')).to_have_attribute(
            'href', '/companies/1#channel-calibrations'
        )
        page.locator('[data-operator-menu] > summary').click()
        page.set_viewport_size({'width': 400, 'height': 900})
        page.wait_for_function('document.documentElement.scrollWidth <= window.innerWidth + 1')
        tabs.get_by_text('비교', exact=True).click()
        expect(page).to_have_url(server + '/companies/1/comparison')
        expect(page.locator('#comparison-workspace')).to_be_visible()
        assert page.request.get(server + '/validation?company_id=1').status == 404
        reader = browser.new_page()
        reader.goto(server + '/shared')
        expect(reader.locator('.main-tabs a')).to_have_count(3)
        expect(reader.locator('#company-select')).to_have_value('1')
        expect(reader.locator('.app-header .badge')).to_have_text('읽기 전용')
        reader.close()
        assert not errors, errors
        browser.close()


def test_browser_sample_labels_and_frozen_legacy_details(server):
    legacy = '  Original sample\nleading and trailing spaces  '
    cases = [
        ({'sample_id': '0007', 'sample_lot': '02'}, 'ID: 0007 · 로트: 02'),
        ({'sample': 'Original only'}, 'Original only'),
        ({}, '기록 없음'),
        ({'sample_type': 'Archived specimen', 'sample_id': '0004', 'sample': legacy}, '종류: Archived specimen · ID: 0004'),
    ]
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        register(page, server, '시료 표시 테스트')
        csrf = page.locator('#notebook-csrf').input_value()
        headers = {'X-CSRFToken': csrf}
        members = []
        for index, (record, label) in enumerate(cases, start=1):
            notebook = {'analyte': 'Archive', 'profile_id': None, 'record': record}
            batch_id, row = create_manifest_batch(
                page,
                server,
                csrf,
                request_key=f'frozen-label-{index}',
                filename=f'LOG_{index}_CH1_20261208_170000.csv',
                raw=synthetic_log(),
                concentration_value=index,
                analyte='Archive',
                notebook=notebook,
            )
            batch_url = server + f'/batches/{batch_id}'
            review = page.request.get(batch_url + '/review').json()
            approved = page.request.post(batch_url + '/review', headers=headers, data={
                'excluded': [], 'review_token': review['review_token'],
            })
            assert approved.ok
            registered = page.request.post(batch_url + '/share', headers=headers, data={
                'review_id': approved.json()['review_id'], 'item_ids': [row['item_id']],
            })
            assert registered.status == 201
            members.append((batch_id, registered.json()['copy_ids'][0], label))

        assert save_notebook(page, batch_url + '/notebook', {
            'analyte': 'Archive', 'profile_id': None, 'record': {'sample': 'Updated live sample'},
        }, headers).ok
        page.goto(server + '/shared?analyte=Archive')
        for _, copy_id, label in members:
            row = page.locator(f'[data-shared-rows] tr[data-copy-id="{copy_id}"]')
            expect(row.locator('td').nth(3).locator('span')).to_have_text(label)
        page.locator(f'[data-shared-rows] tr[data-copy-id="{members[-1][1]}"] button').click()
        archived = page.locator('[data-detail-notebook]')
        expect(archived).to_contain_text('이전 시료 기록')
        assert archived.get_by_text('Original sample', exact=False).text_content() == legacy
        expect(archived).not_to_contain_text('Updated live sample')
        browser.close()
