from datetime import datetime, timedelta
from pathlib import Path
from threading import Thread
import csv
import json
import math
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
    expect(page.locator('#bar-chart .plotly')).to_be_visible(timeout=15000)
    expect(page.locator('#linearity-chart .plotly')).to_be_visible(timeout=15000)


def open_batch_visibility(page):
    details = page.locator('#batch-visibility-panel details')
    if details.count() and details.get_attribute('open') is None:
        details.locator('summary').click()


def open_file_tool(page, mode, *, handoff=True):
    if handoff:
        page.locator('#validation-handoff button').click()
    tools = page.locator('#validation-selected-tools')
    if tools.get_attribute('open') is None:
        tools.locator(':scope > summary').click()
    tools.locator(f'[data-file-mode="{mode}"]').click()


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
        page.locator('#log-files').set_input_files([str(f) for f in logs])
        expect(page.locator('#file-options tr')).to_have_count(4)
        concentration(page,0,0);concentration(page,1,1);concentration(page,2,2)
        page.locator('[data-notebook-upload-panel] > summary').click()
        page.locator('[data-notebook-editor="upload"] [data-batch-memo]').fill('첫 실험 메모')
        page.locator('#analysis-submit').click()
        expect(page.locator('#result-rows tr[data-item-id]')).to_have_count(4,timeout=30000)
        expect(page.locator('.result-batch-header')).to_have_text('배치 #1 · 4개 결과')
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
        expect(page.locator('#regression-n')).to_have_text('3')
        expect(page.locator('#regression-levels')).to_have_text('3')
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
        gamma = page.locator('#index-comparison-gamma')
        calculate = page.locator('#index-comparison-calculate')
        experiment_export = page.locator('#index-comparison-export-csv')
        batch_url = page.url
        open_file_tool(page, 'index')
        expect(gamma).to_have_value('0.86')
        expect(page.locator('#index-comparison-soft-lambda')).to_have_value('1')
        with page.expect_response(lambda response: response.url.endswith('/index-comparison')) as preview:
            calculate.click()
        experimental = preview.value.json()
        assert experimental['gamma'] == 0.86
        assert len(experimental['results']) == 4
        assert all(row['error'] is None for row in experimental['results'])
        assert any(row['index_k_adjusted'] != pytest.approx(row['index_original']) for row in experimental['results'])
        expect(page.locator('#index-comparison-result-rows tr[data-run-id]')).to_have_count(4)
        expect(page.locator('#index-comparison-result-rows .comparison-batch-header')).to_have_text('배치 #1 · 4개 결과')
        expect(page.locator('#index-comparison-bar-chart .plotly')).to_be_visible(timeout=15000)
        regression_cells = page.locator('#index-comparison-regression-rows td').all_inner_texts()
        assert len(regression_cells) == 5 and regression_cells[0] == '농도별 평균 회귀 R²'
        assert all(0 <= float(value) <= 1 for value in regression_cells[1:])
        expect(experiment_export).to_be_enabled()
        gamma.fill('0')
        page.locator('#index-comparison-soft-lambda').fill('0')
        expect(experiment_export).to_be_disabled()
        with page.expect_response(lambda response: response.url.endswith('/index-comparison')) as preview:
            calculate.click()
        recalculated = preview.value.json()
        assert recalculated['soft_lambda'] == 0
        assert all(row['index_k_adjusted'] == pytest.approx(row['index_original']) for row in recalculated['results'])
        assert any(row['index_soft_k'] != pytest.approx(old['index_soft_k']) for row, old in zip(recalculated['results'], experimental['results']))
        expect(experiment_export).to_be_enabled()
        with page.expect_download() as comparison_csv:
            experiment_export.click()
        with open(comparison_csv.value.path(), encoding='utf-8-sig', newline='') as file:
            experimental_rows = list(csv.DictReader(file))
        assert len(experimental_rows) == 4
        assert all(float(row['gamma']) == 0 for row in experimental_rows)
        assert all(float(row['soft_lambda']) == 0 for row in experimental_rows)
        assert all(float(row['index_k_adjusted']) == pytest.approx(float(row['index_original'])) for row in experimental_rows)
        page.goto(batch_url)
        with page.expect_download() as csv_download:
            page.locator('#export-selected-csv').click()
        assert csv_download.value.suggested_filename.endswith('.csv')
        with page.expect_download() as excel:
            page.locator('#export-selected-xlsx').click()
        assert excel.value.suggested_filename.endswith('.xlsx')
        page.get_by_role('link', name=logs[0].name,exact=True).click()
        expect(page.locator('#raw-plot .plotly')).to_be_visible(timeout=15000)
        expect(page.locator('#normalized-plot .plotly')).to_be_visible(timeout=15000)
        for width in (1280, 400):
            page.set_viewport_size({'width':width,'height':900})
            page.wait_for_function('''() => {const chart=document.getElementById('normalized-plot');const legend=chart.querySelector('.legend');const title=chart.querySelector('.g-xtitle');if(!legend||!title)return false;const l=legend.getBoundingClientRect(),t=title.getBoundingClientRect(),p=chart.getBoundingClientRect();return l.top>=t.bottom+4 && l.bottom<=p.bottom+1;}''', timeout=5000)
        page.set_viewport_size({'width':1280,'height':900})
        expect(page.get_by_text('타임스탬프 복구 건수: 1')).to_be_visible()
        with page.expect_download() as original:
            page.get_by_role('link', name='원본 CSV').click()
        assert original.value.suggested_filename == logs[0].name
        page.goto(server+'/companies/1/calibrations')
        page.get_by_label('기기 일련번호').fill('23003560002')
        page.get_by_label('채널',exact=True).fill('CH1')
        page.get_by_label('α',exact=True).fill('1.025')
        page.locator('#channel-calibrations').get_by_role('button',name='보정 등록',exact=True).last.click()
        expect(page.get_by_text('1.02500')).to_be_visible()
        page.goto(server+'/companies/1/comparison')
        assert_charts(page)
        expect(page.locator('#result-rows .measurement-time')).to_have_count(4)
        expect(page.locator('#result-rows [data-blank]')).to_have_count(0)
        expect(page.locator('#lod-note')).to_contain_text('Negative n=1')
        page.get_by_role('link',name=logs[1].name,exact=True).click()
        expect(page.locator('#signal-dip-summary')).to_contain_text('TEST: 7회')
        expect(page.locator('#signal-dip-summary')).to_contain_text('482→484 s')
        expect(page.locator('#signal-dip-summary')).to_contain_text('Ref: 0회')
        expect(page.locator('#normalized-plot .plotly')).to_be_visible()
        assert page.locator('#normalized-plot').evaluate("el => el.data.some(t => t.name === 'TEST 최대 감소' && t.x[0]===482 && t.x[1]===484)")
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
        queue = page.locator('#file-options tr')
        names = page.locator('#file-options [data-filename]')
        page.locator('#log-files').set_input_files(file(first))
        concentration(page, 0, 9)
        queue.first.locator('[data-option=alpha_mode]').select_option('manual')
        queue.first.locator('[data-option=alpha]').fill('1.025')
        transfer = page.evaluate_handle('''files => {
          const transfer = new DataTransfer();
          for (const [name, content] of files) transfer.items.add(new File([content], name, {type:'text/csv'}));
          return transfer;
        }''', [[late, data.decode()], [middle, synthetic_log(start_minute=1).decode()], [early, data.decode()]])
        page.locator('#drop-zone').dispatch_event('drop', {'dataTransfer': transfer})
        expect(names).to_have_text([first, early, middle, late])
        concentration(page, 1, 0)
        concentration(page, 2, 3)
        page.locator('#log-files').set_input_files(file(single))
        expect(names).to_have_text([first, early, middle, late, single])
        concentration(page, 4, 2)
        page.locator('#sort-queue').click()
        expect(names).to_have_text([single, early, middle, late, first])
        assert queue.last.locator('[data-option=concentration]').input_value() == '9'
        assert queue.last.locator('[data-option=alpha_mode]').input_value() == 'manual'
        assert queue.last.locator('[data-option=alpha]').input_value() == '1.025'
        page.locator('#analysis-submit').click()
        expect(page.locator('#upload-status')).to_contain_text('성공 5개')
        results = page.locator('#result-rows tr[data-item-id]')
        result_names = results.locator('td:nth-child(2) a')
        expect(result_names).to_have_text([single, early, middle, late, first])
        page.locator('#clear-results').click()
        results.filter(has_text=early).locator('[data-select]').check()
        sort = page.locator('#result-sort')
        orders = {
            'serial:desc': [first, early, middle, late, single],
            'serial:asc': [single, early, middle, late, first],
            'channel:desc': [late, early, middle, first, single],
            'channel:asc': [single, early, middle, first, late],
            'concentration:asc': [early, single, middle, first, late],
            'concentration:desc': [first, middle, single, early, late],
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
            assert float(rows[0]['concentration_pg_ml']) == 0
        page.goto(server+'/companies/1/comparison')
        expect(results).to_have_count(5)
        sort.select_option('concentration:asc')
        expect(result_names).to_have_text(orders['concentration:asc'])
        page.goto(server+'/companies/1/analysis')
        expect(page.locator('#upload-form')).to_have_attribute('data-ready','true')
        expect(page.locator('#upload-panel')).not_to_have_attribute('open', '')
        page.locator('#new-upload').click()
        new_three = 'LOG_3_CH10_20261208_180000.csv'
        new_ten = 'LOG_10_CH2_20261208_180000.csv'
        page.locator('#log-files').set_input_files([file(new_ten), file(new_three)])
        expect(names).to_have_text([new_three, new_ten])
        concentration(page, 0, 5)
        concentration(page, 1, 1)
        page.locator('#analysis-submit').click()
        expect(page.locator('#upload-status')).to_contain_text('성공 2개')
        page.goto(server+'/companies/1/comparison')
        expect(results).to_have_count(7)
        selected = page.evaluate('IndexCalDashboard.selectedRows().map(r=>r.run_id)')
        open_file_tool(page, 'index')
        page.locator('#index-comparison-calculate').click()
        expect(page.locator('#index-comparison-export-csv')).to_be_enabled()
        for prefix, device_col, channel_col, concentration_col in (
            ('scenario', 2, 3, 4), ('index-comparison', 3, 4, 5),
        ):
            open_file_tool(page, 'scenario' if prefix == 'scenario' else 'index', handoff=False)
            body = page.locator(f'#{prefix}-result-rows')
            head = page.locator(f'#{prefix}-result-head')
            rows = body.locator('tr[data-run-id]')
            expect(body.locator('.comparison-batch-header')).to_have_text(['배치 #2 · 2개 결과','배치 #1 · 5개 결과'])
            expect(rows).to_have_count(7)
            before = rows.evaluate_all('rows=>Object.fromEntries(rows.map(row=>[row.dataset.runId,row.textContent]))')
            checks = [
                ('serial', device_col, ['3','10','1','2','2','2','20'], ['10','3','20','2','2','2','1']),
                ('channel', channel_col, ['CH2','CH10','CH1','CH2','CH2','CH2','CH10'], ['CH10','CH2','CH10','CH2','CH2','CH2','CH1']),
                ('concentration', concentration_col, ['1','5','0','2','3','9',None], ['5','1','9','3','2','0',None]),
            ]
            for field, col, ascending, descending in checks:
                th = head.locator(f'th[data-sort-field={field}]')
                button = th.locator('button')
                if th.get_attribute('aria-sort') != 'ascending':
                    button.click()
                expect(th).to_have_attribute('aria-sort', 'ascending')
                values = rows.locator(f'td:nth-child({col + 1})').all_inner_texts()
                assert [None if value in ('미입력','사용 불가','—') else value for value in values] == ascending
                button.click()
                expect(th).to_have_attribute('aria-sort', 'descending')
                values = rows.locator(f'td:nth-child({col + 1})').all_inner_texts()
                assert [None if value in ('미입력','사용 불가','—') else value for value in values] == descending
                assert rows.evaluate_all('rows=>rows.map(row=>row.dataset.batchId)') == ['2','2'] + ['1']*5
                if prefix == 'scenario' and field == 'serial':
                    same_channel = rows.locator('td:first-child').filter(has_text='LOG_2_CH2_')
                    expect(same_channel).to_have_text([early, middle])
            assert rows.evaluate_all('rows=>Object.fromEntries(rows.map(row=>[row.dataset.runId,row.textContent]))') == before
        assert page.evaluate('IndexCalSelectedFiles.selectedRows().map(r=>r.run_id)') == selected
        expect(page.locator('#index-comparison-export-csv')).to_be_enabled()
        browser.close()


def test_browser_calibration_scenarios(server):
    files = [{'name':f'LOG_{i+1:04d}_CH1_20261208_170000.csv', 'mimeType':'text/csv', 'buffer':synthetic_log(170-i*4)} for i in range(3)]
    with sync_playwright() as p:
        browser=p.chromium.launch()
        page=browser.new_page(accept_downloads=True)
        errors=[]
        page.on('pageerror',lambda error:errors.append(str(error)))
        register(page,server,'조건 비교 테스트')
        page.locator('#log-files').set_input_files(files)
        for i in range(3):
            concentration(page,i,i)
            row=page.locator('#file-options tr').nth(i)
            row.locator('[data-option=alpha_mode]').select_option('manual')
            row.locator('[data-option=alpha]').fill('1.025')
        page.locator('#analysis-submit').click()
        expect(page.locator('#upload-status')).to_contain_text('성공 3개')
        batch_url=page.url
        original=page.request.get(batch_url+'/items').json()['rows']
        expect(page.locator('#result-view')).to_have_value('raw')
        result_rows=page.locator('#result-rows tr[data-item-id]')
        expect(result_rows.first.locator('td:nth-child(5)')).to_contain_text('보정 OFF')
        raw_values=page.locator('#bar-chart').evaluate('el=>el.data.find(trace=>trace.name==="ΔT50").y.slice()')
        page.locator('#result-view').select_option('stored')
        expect(result_rows.first.locator('td:nth-child(5)')).to_contain_text('1.025')
        page.wait_for_function('(raw)=>JSON.stringify(document.getElementById("bar-chart").data.find(trace=>trace.name==="ΔT50").y)!==JSON.stringify(raw)',arg=raw_values)
        page.locator('#result-view').select_option('raw')
        page.wait_for_function('(raw)=>JSON.stringify(document.getElementById("bar-chart").data.find(trace=>trace.name==="ΔT50").y)===JSON.stringify(raw)',arg=raw_values)
        with page.expect_download() as raw_download:
            page.locator('#export-selected-csv').click()
        with open(raw_download.value.path(),encoding='utf-8-sig',newline='') as stream:
            exported=list(csv.DictReader(stream))
        assert all(float(row['alpha'])==1 and float(row['stored_alpha'])==1.025 and row['result_view']=='raw' for row in exported)
        assert abs(float(exported[0]['index_t50'])-original[0]['uncorrected_t50'])<1e-12
        page.locator('#result-view').select_option('stored')
        with page.expect_download() as stored_download:
            page.locator('#export-selected-csv').click()
        with open(stored_download.value.path(),encoding='utf-8-sig',newline='') as stream:
            assert all(float(row['alpha'])==1.025 and row['result_view']=='stored' for row in csv.DictReader(stream))
        page.locator('#result-view').select_option('raw')
        csrf=page.locator('#dashboard-csrf').input_value()
        for serial,alpha in (('0001','1.02'),('0001','1.03'),('0002','0.99')):
            result=page.request.post(server+'/companies/1/calibrations',form={'csrf_token':csrf,'kind':'manual','serial':serial,'channel':'CH1','alpha':alpha})
            assert result.ok
        open_file_tool(page, 'scenario')
        expect(page.locator('#scenario-result-rows tr[data-run-id]')).to_have_count(3)
        expect(page.locator('#scenario-bar-chart .plotly')).to_be_visible()
        expect(page.locator('#scenario-line-chart .plotly')).to_be_visible()
        expect(page.locator('#scenario-condition-count')).to_have_text('2 / 5')
        page.locator('#scenario-name').fill('최신값 확인')
        page.locator('#scenario-preview').click()
        expect(page.locator('#scenario-condition-count')).to_have_text('3 / 5')
        expect(page.locator('#scenario-result-rows tr').last).to_contain_text('1 (미등록)')
        page.get_by_role('button',name='최신값 확인 조건 제거').click()
        page.locator('#scenario-mode').select_option('unregistered')
        page.locator('#scenario-name').fill('보정 미적용 확인')
        with page.expect_response(lambda response: response.url.endswith('/companies/1/scenarios') and response.request.method == 'POST') as plain:
            page.locator('#scenario-preview').click()
        assert plain.value.json()['mode'] == 'unregistered'
        assert [row['run_id'] for row in plain.value.json()['results']] == [row['run_id'] for row in original]
        assert all(row['alpha'] == 1 for row in plain.value.json()['results'])
        explicit_alpha = page.locator('#scenario-result-rows tr[data-run-id]').first.locator('.scenario-alpha-cell').last
        expect(explicit_alpha).to_have_text('1 (보정 미적용)')
        expect(explicit_alpha).to_have_attribute('title', '등록 여부와 관계없이 보정을 적용하지 않았습니다.')
        page.get_by_role('button', name='보정 미적용 확인 조건 제거').click()
        page.locator('[data-file-picker] > summary').click()
        choices_by_run = page.locator('[data-file-rows] input')
        choices_by_run.first.uncheck()
        page.locator('#scenario-mode').select_option('history')
        choices=page.locator('#scenario-channel-fields select')
        expect(choices).to_have_count(2)
        expect(choices.first.locator('option')).to_have_count(3)
        choices.first.select_option(index=2)
        choices.last.select_option(index=1)
        page.locator('#scenario-name').fill('과거값 확인')
        page.locator('#scenario-preview').click()
        expect(page.locator('#scenario-condition-count')).to_have_text('3 / 5')
        expect(page.locator('#scenario-result-rows')).to_contain_text('1.02 · 보정 #')
        choices_by_run.first.check()
        expect(page.locator('#scenario-common-count')).to_contain_text('제외 1개')
        page.get_by_role('button',name='과거값 확인 조건 제거').click()
        page.locator('#scenario-mode').select_option('per_channel')
        for i,value in enumerate(('1.01','1.02','0.98')):
            page.locator('#scenario-channel-fields input').nth(i).fill(value)
        page.locator('#scenario-name').fill('채널별 확인')
        page.locator('#scenario-preview').click()
        expect(page.locator('#scenario-condition-count')).to_have_text('3 / 5')
        expect(page.locator('#scenario-result-rows tr').last).to_contain_text('0.98')
        page.get_by_role('button',name='채널별 확인 조건 제거').click()
        page.locator('#scenario-mode').select_option('manual')
        page.locator('#scenario-alpha').fill('1.01')
        page.locator('#scenario-name').fill('비교용 1.01')
        page.locator('#scenario-save').click()
        expect(page.locator('#scenario-condition-count')).to_have_text('3 / 5')
        expect(page.locator('#scenario-result-head')).to_contain_text('비교용 1.01')
        assert page.request.get(batch_url+'/items').json()['rows']==original
        choices_by_run.last.uncheck()
        expect(page.locator('#scenario-result-rows tr[data-run-id]')).to_have_count(2)
        with page.expect_download() as download:
            page.locator('#scenario-export-csv').click()
        with open(download.value.path(),encoding='utf-8-sig',newline='') as stream:
            rows=list(csv.DictReader(stream))
            assert len(rows)==6 and all(row['included_in_common_set']=='yes' for row in rows)
            assert {row['alpha_mode'] for row in rows} >= {'manual','uncorrected'}
        page.goto(batch_url)
        open_file_tool(page, 'scenario')
        expect(page.locator('#scenario-saved option')).to_have_count(2)
        page.locator('#scenario-saved').select_option(index=1)
        page.locator('#scenario-load').click()
        expect(page.locator('#scenario-condition-count')).to_have_text('3 / 5')
        page.goto(server+'/companies/1/comparison')
        open_file_tool(page, 'scenario')
        expect(page.locator('#scenario-result-rows tr[data-run-id]')).to_have_count(3)
        expect(page.locator('#scenario-saved option')).to_have_count(2)
        csrf=page.locator('#validation-csrf').input_value()
        reanalyzed=page.request.post(server+f"/runs/{original[0]['run_id']}/reanalyze",form={'csrf_token':csrf,'alpha_mode':'previous'})
        assert reanalyzed.ok
        page.goto(server+'/companies/1/comparison?version=all')
        page.locator('#validation-handoff button').click()
        expect(page.get_by_text('같은 원본은 한 결과만 선택해', exact=False)).to_be_visible()
        page.goto(server+'/companies/1/comparison?version=all')
        page.locator('#result-rows tr[data-run-id]').filter(has_text=files[0]['name']).locator('[data-select]').first.uncheck()
        open_file_tool(page, 'scenario')
        expect(page.locator('#scenario-common-count')).to_have_text('공통 3개 · 제외 0개')
        assert not errors,errors

        visitor = browser.new_page()
        visitor.goto(batch_url)
        open_file_tool(visitor, 'scenario')
        expect(visitor.locator('[data-selected-count]')).to_contain_text('3개 파일 선택')
        assert page.request.post(batch_url+'/visibility', form={'csrf_token': csrf, 'visibility': 'hidden'}).ok
        visitor.locator('[data-file-picker] > summary').click()
        expect(visitor.locator('[data-file-status]')).to_contain_text('현재 볼 수 없는 선택')
        expect(visitor.locator('[data-file-rows] button')).to_have_count(3)
        expect(visitor.locator('[data-selected-count]')).to_contain_text('3개 파일 선택')
        visitor.locator('[data-file-rows] button').first.click()
        expect(visitor.locator('[data-selected-count]')).to_contain_text('2개 파일 선택')
        visitor.close()
        browser.close()


def test_browser_bulk_64_retry_and_selected_stats(server):
    data=[synthetic_log(170-(i%4)*4+(i//4)%3) for i in range(64)]
    files=[{'name':f'LOG_{i+1:011d}_CH1_20261208_170000.csv','mimeType':'text/csv','buffer': b'invalid CSV' if i in (22,47) else data[i]} for i in range(64)]
    with sync_playwright() as p:
        browser=p.chromium.launch();page=browser.new_page(accept_downloads=True);errors=[];page.on('pageerror',lambda e: errors.append(str(e)))
        register(page,server,'대량 테스트')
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
        expect(page.locator('#upload-status')).to_contain_text('성공 64개',timeout=30000)
        expect(page.locator('#result-rows tr[data-item-id]')).to_have_count(64)
        batch_url=page.url
        response=page.request.get(batch_url+'/items').json()
        assert len(response['rows'])==64 and all(r['status']=='succeeded' for r in response['rows'])
        expect(page.locator('#stats-rows tr')).to_have_count(4)
        assert page.locator('#stats-rows').inner_text().count('16')>=4
        expect(page.locator('#regression-n')).to_have_text('64')
        expect(page.locator('#regression-replicates')).to_have_text('16')
        expect(page.locator('#lod-note')).to_contain_text('Negative n=16')
        assert page.locator('#lod').inner_text() != '—'
        page.locator('#result-rows [data-select]').nth(0).uncheck()
        expect(page.locator('#lod-note')).to_contain_text('Negative n=15')
        page.locator('#clear-results').click()
        for index in (0,4,8):page.locator('#result-rows [data-select]').nth(index).check()
        expect(page.locator('#stats-rows tr')).to_have_count(1)
        assert page.locator('#r2').inner_text()=='—'
        with page.expect_download() as dl:page.locator('#export-selected-csv').click()
        with open(dl.value.path(),encoding='utf-8-sig',newline='') as f:assert len(list(csv.DictReader(f)))==3
        page.reload();expect(page.locator('#result-rows tr[data-item-id]')).to_have_count(64)
        assert_charts(page)
        page.goto(server+'/companies/1/comparison?version=latest');expect(page.locator('#result-rows tr[data-item-id]')).to_have_count(64)
        expect(page.locator('.result-batch-header .batch-result-label')).to_have_text('배치 #1 · 64개 결과')
        page.goto(server+'/companies/1/analysis')
        expect(page.locator('#upload-form')).to_have_attribute('data-ready','true')
        page.locator('#new-upload').click()
        page.locator('#log-files').set_input_files([dict(files[0],name='LOG_999_CH1_20261208_180000.csv')])
        concentration(page,0,1)
        page.locator('#analysis-submit').click()
        expect(page.locator('.result-batch-header')).to_have_text('배치 #2 · 1개 결과')
        csrf=page.locator('#dashboard-csrf').input_value()
        old_run=response['rows'][0]['run_id']
        reanalyzed=page.request.post(server+f'/runs/{old_run}/reanalyze',form={'csrf_token':csrf,'alpha_mode':'previous'})
        assert reanalyzed.ok
        page.goto(server+'/companies/1/comparison?version=latest')
        expect(page.locator('.result-batch-header .batch-result-label')).to_have_text(['배치 #2 · 1개 결과','배치 #1 · 64개 결과'])
        assert page.locator('#result-rows tr[data-batch-id]').evaluate_all('rows=>rows.map(row=>row.dataset.batchId)') == ['2']+['1']*64
        page.locator('#result-sort').select_option('concentration:desc')
        assert page.locator('#result-rows tr[data-batch-id]').evaluate_all('rows=>rows.map(row=>row.dataset.batchId)') == ['2']+['1']*64
        page.locator('#clear-results').click()
        page.locator('#result-rows tr[data-batch-id="2"] [data-select]').check()
        expect(page.locator('#selected-count')).to_have_text('1개 선택')
        assert page.evaluate('IndexCalDashboard.selectedRows()[0].batch_id')==2
        page.goto(server+'/batches/2')
        expect(page.locator('#upload-form')).to_have_attribute('data-ready','true')
        open_batch_visibility(page)
        page.once('dialog',lambda dialog:dialog.dismiss())
        page.get_by_role('button',name='배치 삭제').click()
        assert page.url.endswith('/batches/2')
        page.once('dialog',lambda dialog:dialog.accept())
        page.get_by_role('button',name='배치 삭제').click()
        expect(page.locator('.result-batch-header')).to_have_text('배치 #1 · 64개 결과')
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

        page.locator('#log-files').set_input_files(file)
        concentration(page, 0, 1)
        page.locator('#analysis-submit').click()
        expect(page.locator('.result-batch-header')).to_have_text('배치 #1 · 1개 결과', timeout=30000)
        assert page.request.get(server + '/batches/1/notebook').json()['id'] is None
        expect(upload_controls).to_have_attribute('disabled', '')
        expect(upload.locator('[data-notebook-status]')).to_contain_text('새 분석을 눌러')

        page.locator('#new-upload').click()
        expect(upload_controls).not_to_have_attribute('disabled', '')
        page.locator('[data-notebook-upload-panel] > summary').click()
        upload.locator('[data-record-field="sample_type"]').fill('분석 대상 없는 기록')
        page.locator('#log-files').set_input_files(file)
        concentration(page, 0, 2)
        page.locator('#analysis-submit').click()
        expect(upload.locator('[data-notebook-status]')).to_contain_text('분석 대상을 선택')
        expect(page.locator('#batch-history option')).to_have_count(2)

        upload.locator('[data-notebook-analyte]').select_option('TnI')
        expect(upload.locator('[data-notebook-status]')).to_contain_text('입력한 연구노트 기록을 유지했습니다')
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
            if (String(input).endsWith('/companies/1/batches') && options.method === 'POST') {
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
        expect(page.locator('.result-batch-header')).to_have_text('배치 #2 · 1개 결과', timeout=30000)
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
            'wells': [{'well': '7', 'unit': 'archived unit', 'notes': 'archived well note'}],
            'steps': [{'well': 'tip', 'notes': 'legacy tip'}, {'well': '7', 'notes': 'first'},
                      {'well': '7', 'notes': 'second'}, {'well': '8', 'notes': 'legacy ref'}],
        }
        note_url = server + '/batches/2/notebook'
        saved_legacy = page.request.post(note_url, data={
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
        rows = reader.locator('#result-rows tr[data-run-id]')
        expect(rows).to_have_count(2)
        rows.first.locator('[data-select]').uncheck()
        before = rows.evaluate_all('rows => rows.map(row => [row.dataset.runId, row.querySelector("[data-select]").checked])')
        reader.locator('summary[aria-label="배치 #2 연구노트 보기"]').click()
        disclosure = reader.locator('.batch-notebook-disclosure[open]')
        expect(disclosure).to_contain_text('종류: 보관할 시료 기록 · ID: 0004')
        expect(disclosure).to_contain_text('legacy 007')
        expect(disclosure).to_contain_text('archived well note')
        assert disclosure.locator('input, textarea, select, button').count() == 0
        assert rows.evaluate_all('rows => rows.map(row => [row.dataset.runId, row.querySelector("[data-select]").checked])') == before
        assert reader.evaluate('document.documentElement.scrollWidth <= window.innerWidth + 1')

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

        assert page.request.post(note_url, data={'memo': 'authorized hidden archive'}, headers={'X-CSRFToken': csrf}).ok
        assert page.request.post(server + '/batches/2/visibility', form={'csrf_token': csrf, 'visibility': 'hidden'}).ok
        page.goto(server + '/companies/1/comparison')
        page.locator('summary[aria-label="배치 #2 연구노트 보기"]').click()
        hidden = page.locator('.batch-notebook-disclosure[open]')
        expect(hidden).to_contain_text('authorized hidden archive')
        assert page.request.post(server + '/companies/1/lock', form={'csrf_token': csrf}).ok
        with page.expect_response(lambda response: response.url == note_url + '?view=summary') as denied:
            page.evaluate('window.dispatchEvent(new Event("focus"))')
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
        page.locator('#log-files').set_input_files([
            {'name': f'LOG_{i}_CH1_20261208_170000.csv', 'mimeType': 'text/csv', 'buffer': synthetic_log(166 + i)}
            for i in (1, 2, 3)
        ])
        for i in range(3):
            concentration(page, i, i)
        page.locator('#analysis-submit').click()
        rows = page.locator('#result-rows tr[data-item-id]')
        expect(rows).to_have_count(3, timeout=30000)
        second_id = int(rows.nth(1).get_attribute('data-run-id'))
        rows.nth(1).locator('[data-select]').uncheck()
        rows.nth(1).locator('td').nth(2).click()
        expect(page.locator('#focus-run')).to_contain_text(f'결과 #{second_id}')
        expect(page.locator('#focus-raw-plot .plotly')).to_be_visible()
        expect(page.locator('#focus-normalized-plot .plotly')).to_be_visible()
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

        csrf = page.locator('#dashboard-csrf').input_value()
        headers = {'X-CSRFToken': csrf}
        note = page.request.post(server + '/batches/1/notebook', data={'analyte': 'TnI', 'profile_id': None, 'record': notebook_test_record('sample')}, headers=headers)
        assert note.ok
        scope = '?company_id=1&analyte=TnI'
        payload = {'metric': 'index_k_adjusted', 'member_ids': [second_id], 'candidates': [{'gamma': .4}], 'name': 'Display version'}
        preview = page.request.post(server + '/validation/preview' + scope, data=payload, headers=headers)
        assert preview.ok
        expected = preview.json()['candidates'][0]['results'][0]['value']
        record = page.request.post(server + '/validation/records' + scope, data={**payload, 'preview_token': preview.json()['preview_token']}, headers=headers)
        assert record.ok
        confirmed = page.request.post(server + '/validation/settings' + scope,
                                      data={'comparison_id': record.json()['id'], 'candidate_index': 0, 'expected_setting_id': None, 'confirm': True}, headers=headers)
        assert confirmed.ok
        setting_id = confirmed.json()['id']
        job = page.request.post(server + '/validation/jobs' + scope, data={'setting_id': setting_id, 'member_ids': [second_id]}, headers=headers)
        assert job.ok and job.json()['status'] == 'succeeded'
        page.reload()
        expect(page.locator('#upload-panel')).not_to_have_attribute('open', '')
        page.locator('#result-view').select_option(f'derived:{setting_id}')
        rows.nth(1).locator('td').nth(2).click()
        expect(page.locator('#focus-run')).to_contain_text(f'결과 #{second_id}')
        value = page.request.get(server + f'/runs/{second_id}/focus?view=derived:{setting_id}').json()
        assert value['derived']['value'] == pytest.approx(expected)
        assert float(rows.nth(1).locator('td').nth(6).inner_text().split()[0]) == pytest.approx(expected, abs=0.0001)
        expect(rows.first.locator('td').nth(6)).to_contain_text('계산값이 없습니다')
        with page.expect_download() as downloaded:
            page.locator('#export-selected-csv').click()
        with open(downloaded.value.path(), encoding='utf-8-sig', newline='') as stream:
            exported = list(csv.DictReader(stream))
        chosen = next(row for row in exported if row['run_id'] == str(second_id))
        assert float(chosen['index_k_adjusted']) == pytest.approx(expected)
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
        page.locator('[data-notebook-upload-panel] > summary').click()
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
        expect(upload.locator('[data-record-field="sample_type"]')).to_have_value('새 분석 대상 기록')
        upload.locator('[data-record-field="sample_type"]').fill('응답 뒤 사용자 수정')
        page.evaluate(
            """() => window.__companyNotebookRequests[0].resolve(new Response(JSON.stringify({
              recent: {sample_type: '늦게 도착한 이전 기록'},
              profiles: [{id: 11, name: '이전 프로파일', revision: 1, record: {sample_type: '이전 값'}}]
            }), {status: 200, headers: {'Content-Type': 'application/json'}}))"""
        )
        page.evaluate('new Promise(resolve => setTimeout(resolve, 0))')
        expect(upload.locator('[data-record-field="sample_type"]')).to_have_value('응답 뒤 사용자 수정')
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
        for sample in ('첫 배치 기록', '둘째 배치 기록'):
            created = page.request.post(
                server + '/companies/1/batches',
                form={'csrf_token': csrf},
            )
            assert created.ok
            batch_id = created.json()['batch_id']
            batch_ids.append(batch_id)
            saved = page.request.post(
                server + f'/batches/{batch_id}/notebook',
                data={'analyte': 'TnI', 'profile_id': None, 'record': notebook_test_record(sample)},
                headers={'X-CSRFToken': csrf},
            )
            assert saved.ok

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
        page.locator('#log-files').set_input_files([
            {'name': f'LOG_{i}_CH1_20261208_170000.csv', 'mimeType': 'text/csv', 'buffer': data}
            for i in (1, 2)
        ])
        page.locator('#analysis-submit').click()
        expect(page.locator('#result-rows tr[data-item-id]')).to_have_count(2, timeout=30000)
        csrf = page.locator('#notebook-csrf').input_value()
        response = page.request.post(server + '/batches/1/notebook',
                                     data={'analyte': 'TnI', 'profile_id': None, 'record': notebook_test_record('보관 자료')},
                                     headers={'X-CSRFToken': csrf})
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


def test_browser_shared_comparison_and_validation_workspace(server, tmp_path):
    import sqlite3
    from werkzeug.security import generate_password_hash
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(accept_downloads=True)
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        register(page, server, '비교 저장 테스트')
        page.locator('#log-files').set_input_files([
            {'name': f'LOG_{i}_CH1_20261208_170000.csv', 'mimeType': 'text/csv', 'buffer': synthetic_log(160 + i)}
            for i in (1, 2)
        ])
        for i in range(2):
            concentration(page, i, i)
        page.locator('#analysis-submit').click()
        expect(page.locator('#result-rows tr[data-item-id]')).to_have_count(2)
        csrf = page.locator('#notebook-csrf').input_value()
        headers = {'X-CSRFToken': csrf}
        assert page.request.post(server + '/batches/1/notebook', data={'analyte': 'TnI', 'profile_id': None, 'record': notebook_test_record('보존 기록')}, headers=headers).ok
        state = page.request.get(server + '/batches/1/review').json()
        review = page.request.post(server + '/batches/1/review', data={'excluded': [], 'review_token': state['review_token']}, headers=headers).json()
        share = page.request.post(server + '/batches/1/share', data={'review_id': review['review_id'], 'item_ids': [item['item_id'] for item in review['items']]}, headers=headers)
        assert share.ok
        copy_ids = share.json()['copy_ids']
        page.goto(server + '/shared')
        page.locator('#shared-analyte-filter').select_option('TnI')
        expect(page.locator('[data-shared-select]')).to_have_count(2)
        page.locator('[data-shared-select-all]').check()
        page.locator('[data-comparison-metric]').select_option('index_original')
        page.locator('[data-comparison-min]').fill('1')
        page.locator('[data-comparison-preview]').click()
        expect(page.locator('[data-comparison-results]')).to_be_visible()
        expect(page.locator('[data-comparison-common]')).to_contain_text('1')
        expect(page.locator('[data-comparison-members] tr')).to_have_count(2)
        expect(page.locator('[data-comparison-save]')).to_be_enabled()
        page.locator('[data-comparison-save]').click()
        expect(page.locator('[data-comparison-saved]')).to_be_visible()
        with page.expect_download() as download:
            page.locator('[data-comparison-csv]').click()
        with open(download.value.path(), encoding='utf-8-sig', newline='') as stream:
            rows = list(csv.DictReader(stream))
        assert len(rows) == 2
        assert [row['in_range'] for row in rows].count('True') == 1
        assert [row['range_common_valid'] for row in rows].count('True') == 1
        page.locator('[data-comparison-workspace]').click()
        assert 'record_id=' in page.url
        expect(page.locator('[data-preview-panel]')).to_be_visible()
        expect(page.locator('[data-preview-origin]')).to_contain_text('저장')
        expect(page.locator('[data-result-rows] tr')).to_have_count(2)
        expect(page.locator('[data-preview-common]')).to_contain_text('1')
        record_id = page.url.split('record_id=')[1].split('&')[0]
        page.goto(server + f'/validation?analyte=%20TnI%20&record_id={record_id}')
        expect(page.locator('[data-analyte]')).to_have_value('TnI')
        expect(page.locator('[data-preview-origin]')).to_contain_text('저장')
        with sqlite3.connect(tmp_path / 'indexcal.sqlite3') as db:
            db.execute('INSERT INTO operator_credentials (id,password_hash,credential_epoch) VALUES (1,?,1)',
                       (generate_password_hash('browser-operator-password'),))
        page.locator('[data-operator-menu] > summary').click()
        page.locator('[data-operator-password]').fill('browser-operator-password')
        page.locator('[data-operator-unlock]').click()
        expect(page.locator('[data-operator-lock]')).to_be_enabled()
        expect(page.locator('[data-preview-origin]')).to_contain_text('저장')
        assert f'record_id={record_id}' in page.url
        page.locator('[data-operator-lock]').click()
        expect(page.locator('[data-operator-password]')).to_be_enabled()
        expect(page.locator('[data-preview-origin]')).to_contain_text('저장')
        assert f'record_id={record_id}' in page.url
        page.goto(server + '/validation?company_id=1&analyte=TnI')
        expect(page.locator('[data-member-rows] input[type=checkbox]')).to_have_count(2)
        page.locator('[data-member-rows] input[type=checkbox]').first.check()
        page.locator('[data-metric]').select_option('index_k_adjusted')
        page.locator('[data-add-candidate]').click()
        page.locator('[data-candidate-number]').fill('0.5')
        page.locator('[data-comparison-name]').fill('저장 판본')
        page.locator('[data-preview]').click()
        expect(page.locator('[data-preview-panel]')).to_be_visible()
        page.locator('[data-save]').click()
        expect(page.locator('[data-preview-origin]')).to_contain_text('저장')
        confirm = page.locator('[data-confirmations] button').first
        expect(confirm).to_be_enabled()
        page.once('dialog', lambda dialog: dialog.accept())
        confirm.click()
        expect(page.locator('[data-setting-count]')).to_have_text('1건')
        page.locator('[data-member-rows] input[type=checkbox]').first.check()
        page.locator('.validation-jobs-panel > summary').click()
        recalc = page.locator('[data-recalculate-setting]')
        expect(recalc).to_be_enabled()
        page.once('dialog', lambda dialog: dialog.accept())
        recalc.click()
        expect(page.locator('[data-job-count]')).to_have_text('1건')
        page.set_viewport_size({'width': 400, 'height': 900})
        page.wait_for_function('document.documentElement.scrollWidth <= window.innerWidth + 1')
        expect(page.locator('[data-analyte]')).to_be_visible()
        expect(page.locator('[data-preview]')).to_be_visible()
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
            expect(tabs.locator('a')).to_have_count(5)
            expect(tabs.get_by_text('분석', exact=True)).to_have_attribute('href', f'/companies/{company_id}/analysis')
            expect(tabs.get_by_text('비교', exact=True)).to_have_attribute('href', f'/companies/{company_id}/comparison')
            expect(tabs.get_by_text('Index 검증', exact=True)).to_have_attribute('href', f'/validation?company_id={company_id}')
            expect(page.locator('#company-select')).to_have_value(str(company_id))

        page.locator('#log-files').set_input_files([{
            'name': 'LOG_12345678901234_CH1_20261208_170000.csv', 'mimeType': 'text/csv',
            'buffer': synthetic_log(),
        }])
        concentration(page, 0, 1)
        page.locator('#analysis-submit').click()
        row = page.locator('#result-rows tr[data-item-id]')
        expect(row).to_have_count(1)
        expect(row.locator('td').nth(6).locator('small')).to_contain_text('γ')
        expect(row.locator('td').nth(7).locator('small')).to_contain_text('λ')
        assert '방법' in row.locator('td').nth(6).get_attribute('title')
        assert row.evaluate('''r => r.getBoundingClientRect().height <= 65 &&
          r.cells[6].getBoundingClientRect().width <= 105 && r.cells[7].getBoundingClientRect().width <= 105 &&
          r.cells[9].getBoundingClientRect().width >= 230 && r.cells[10].getBoundingClientRect().width >= 90 &&
          r.closest('.table-wrap').scrollWidth <= r.closest('.table-wrap').clientWidth + 1''')
        expect(row.locator('.result-actions a')).to_have_count(2)
        expect(row.locator('.result-device small')).to_have_text('CH1')
        csrf = page.locator('#notebook-csrf').input_value()
        headers = {'X-CSRFToken': csrf}
        assert page.request.post(server + '/batches/1/notebook', data={'analyte': 'Archive', 'profile_id': None, 'record': {'sample': 'Long archived label ' * 100}}, headers=headers).ok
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
        tabs.get_by_text('공동 검증', exact=True).click()
        assert_workspace_links(2)
        expect(page.locator('#validation-workspace')).to_have_attribute('data-company-id', '')
        tabs.get_by_text('Index 검증', exact=True).click()
        expect(page.locator('#validation-workspace')).to_have_attribute('data-company-id', '2')
        tabs.get_by_text('공동 자료', exact=True).click()
        page.locator('#company-select').select_option('1')
        expect(page).to_have_url(server + '/companies/1/analysis')
        tabs.get_by_text('공동 검증', exact=True).click()
        assert_workspace_links(1)
        page.set_viewport_size({'width': 400, 'height': 900})
        page.wait_for_function('document.documentElement.scrollWidth <= window.innerWidth + 1')
        tabs.get_by_text('비교', exact=True).click()
        expect(page).to_have_url(server + '/companies/1/comparison')
        reader = browser.new_page()
        reader.goto(server + '/shared')
        expect(reader.locator('.main-tabs a')).to_have_count(5)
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
            created = page.request.post(server + '/companies/1/batches', form={
                'csrf_token': csrf, 'notebook': json.dumps(notebook),
            })
            assert created.status == 201
            batch_url = server + f"/batches/{created.json()['batch_id']}"
            uploaded = page.request.post(batch_url + '/items', multipart={
                'csrf_token': csrf, 'concentration_0': str(index),
                'files': {'name': f'LOG_{index}_CH1_20261208_170000.csv', 'mimeType': 'text/csv', 'buffer': synthetic_log()},
            })
            assert uploaded.ok
            row = uploaded.json()['rows'][0]
            review = page.request.get(batch_url + '/review').json()
            approved = page.request.post(batch_url + '/review', headers=headers, data={
                'excluded': [], 'review_token': review['review_token'],
            })
            assert approved.ok
            registered = page.request.post(batch_url + '/share', headers=headers, data={
                'review_id': approved.json()['review_id'], 'item_ids': [row['item_id']],
            })
            assert registered.status == 201
            members.append((row['run_id'], registered.json()['copy_ids'][0], label))

        def check_validation_rows(shared):
            query = '/validation?analyte=Archive' + ('' if shared else '&company_id=1')
            page.goto(server + query)
            for run_id, copy_id, label in members:
                member_id = copy_id if shared else run_id
                row = page.locator(f'[data-member-rows] tr:has(input[value="{member_id}"])')
                expect(row.locator('td:nth-child(6)')).to_have_text(label)
            combined_id = members[-1][1 if shared else 0]
            combined = page.locator(f'[data-member-rows] tr:has(input[value="{combined_id}"]) details')
            combined.locator('summary').click()
            detail = combined.locator('.validation-legacy-sample')
            expect(detail).to_be_visible()
            assert detail.text_content() == f'이전 시료 기록: {legacy}'

        check_validation_rows(shared=False)
        assert page.request.post(batch_url + '/notebook', headers=headers, data={
            'analyte': 'Archive', 'profile_id': None, 'record': {'sample': 'Updated live sample'},
        }).ok
        page.goto(server + '/shared?analyte=Archive')
        for _, copy_id, label in members:
            row = page.locator(f'[data-shared-rows] tr[data-copy-id="{copy_id}"]')
            expect(row.locator('td:nth-child(5) small').last).to_have_text(label)
        page.locator(f'[data-shared-rows] tr[data-copy-id="{members[-1][1]}"] button').click()
        archived = page.locator('[data-detail-notebook]')
        expect(archived).to_contain_text('이전 시료 기록')
        assert archived.get_by_text('Original sample', exact=False).text_content() == legacy
        expect(archived).not_to_contain_text('Updated live sample')
        check_validation_rows(shared=True)
        browser.close()
