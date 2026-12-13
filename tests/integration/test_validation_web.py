import csv
import io
import json
import re
from datetime import datetime, timedelta
from urllib.parse import urlencode

import numpy as np
from openpyxl import load_workbook
import pytest
from werkzeug.security import generate_password_hash

from indexcal import create_app
from indexcal.db import write_session
from indexcal.models import AnalysisRun, Batch, DerivedResult, RecalculationJob, SettingRevision, OperatorCredential, SourceLog


@pytest.fixture
def app(tmp_path):
    return create_app({'DATA_DIR': tmp_path, 'SECRET_KEY': 'validation-web-test',
                       'SESSION_COOKIE_SECURE': False, 'TESTING': True})


def token(client):
    return re.search(rb'name="csrf_token" value="([^"]+)"', client.get('/').data).group(1).decode()


def post(client, path, payload):
    return client.post(path, json=payload, headers={'X-CSRFToken': token(client)})


def form(client, path, payload):
    return client.post(path, data={'csrf_token': token(client), **payload})


def initialize(client):
    assert form(client, '/companies', {'name': 'Version tests', 'password': 'test-password'}).status_code == 302
    batch = form(client, '/companies/1/batches', {'notebook': json.dumps({'analyte': 'TnI', 'profile_id': None, 'record': {'sample': 'sample'}})}).json['batch_id']
    lines = ['DATE,TIME,SEQ_NUM,TEST,RET']
    start = datetime(2026, 12, 8, 17)
    for i in range(405):
        t = start + timedelta(seconds=i)
        y1 = 2000 + 48000 / (1 + np.exp(-.03 * (i - 170)))
        y2 = 2000 + 48000 / (1 + np.exp(-.03 * (i - 180)))
        lines.append(f'{t:%Y-%m-%d},{t:%H:%M:%S},1,{y1:.8f},{y2:.8f}')
    raw = ('\n'.join(lines) + '\n').encode()
    uploaded = form(client, f'/batches/{batch}/items', {'files': (io.BytesIO(raw), 'LOG_1_CH1_20261208_170000.csv'), 'concentration_0': '1'})
    assert uploaded.status_code == 200
    row = uploaded.json['rows'][0]
    review = client.get(f'/batches/{batch}/review').json
    approved = post(client, f'/batches/{batch}/review', {'excluded': [], 'review_token': review['review_token']})
    assert approved.status_code == 200
    shared = post(client, f'/batches/{batch}/share', {'review_id': approved.json['review_id'], 'item_ids': [row['item_id']]})
    assert shared.status_code == 201
    return row['run_id'], shared.json['copy_ids'][0]


def scope(path, company=None, **query):
    return path + '?' + urlencode({'analyte': 'TnI', **({'company_id': company} if company else {}), **query})


def test_validation_handoff_keeps_exact_runs_and_separate_tool_limits(app):
    owner, visitor, other = app.test_client(), app.test_client(), app.test_client()
    initial_id, _ = initialize(owner)
    assert form(other, '/companies', {'name': 'Other scope', 'password': 'test-password'}).status_code == 302
    with app.app_context(), write_session() as db:
        reference = db.get(AnalysisRun, initial_id)
        original = db.get(SourceLog, reference.source_id)
        unclassified = Batch(company_id=1)
        hidden = Batch(company_id=1, visibility='hidden')
        foreign = Batch(company_id=2)
        db.add_all([unclassified, hidden, foreign])
        db.flush()

        def add_run(batch_id, *, source_id=None, company_id=1, status='succeeded'):
            source = None
            if source_id is None:
                source = SourceLog(company_id=company_id, batch_id=batch_id, filename=original.filename,
                                   serial=original.serial, channel=original.channel, raw_bytes=original.raw_bytes,
                                   sha256=original.sha256)
                db.add(source)
                db.flush()
            run = AnalysisRun(company_id=company_id, source_id=source_id or source.id, alpha=1, alpha_mode='unregistered',
                              concentration=reference.concentration, version=reference.version, result=reference.result,
                              status=status)
            db.add(run)
            db.flush()
            return run.id

        ids = [initial_id] + [add_run(original.batch_id) for _ in range(500)]
        alternate = add_run(original.batch_id, source_id=original.id)
        mixed = add_run(unclassified.id)
        hidden_id = add_run(hidden.id)
        foreign_id = add_run(foreign.id, company_id=2)
        failed = add_run(original.batch_id, status='failed')

    path = '/validation?company_id=1'

    def handoff(client, selected):
        return form(client, path, {'run_ids': json.dumps(selected)})

    def payload(response, element):
        return json.loads(re.search(fr'id="{element}">(.*?)</script>'.encode(), response.data).group(1))

    assert visitor.post(path, data={'run_ids': json.dumps(ids[:1])}).status_code == 400
    exact = ids[:500][::-1]
    accepted = handoff(visitor, exact)
    assert accepted.status_code == 200
    assert payload(accepted, 'validation-handoff-data') == {'analyte': 'TnI', 'member_ids': exact}
    assert [row['run_id'] for row in payload(accepted, 'validation-selected-data')] == exact
    for denied in ([], ids, [initial_id, initial_id], [initial_id, alternate], [initial_id, foreign_id],
                   [initial_id, hidden_id], [initial_id, failed], [initial_id, 2**32]):
        response = handoff(visitor, denied)
        assert response.status_code == 400
        assert payload(response, 'validation-selected-data') == []
        assert payload(response, 'validation-handoff-data')['member_ids'] == []
    mixed_selection = handoff(visitor, [mixed, alternate])
    assert payload(mixed_selection, 'validation-handoff-data') == {'analyte': None, 'member_ids': []}
    assert [row['run_id'] for row in payload(mixed_selection, 'validation-selected-data')] == [mixed, alternate]
    assert handoff(owner, [hidden_id]).status_code == 200
    visible_ids = {row['run_id'] for row in visitor.get('/validation/selected-files?company_id=1').json['rows']}
    assert {initial_id, alternate, mixed} <= visible_ids
    assert not {hidden_id, foreign_id, failed} & visible_ids

    selected = exact[:101]
    result = post(visitor, '/companies/1/index-comparison', {'run_ids': selected})
    assert result.status_code == 400 and '100' in result.json['error']
    result = post(visitor, scope('/validation/preview', 1), {'member_ids': selected, 'metric': 'index_original', 'candidates': []})
    assert result.status_code == 400 and '100' in result.json['error']
    scenario = post(visitor, '/companies/1/scenarios', {'run_ids': selected, 'mode': 'unregistered', 'preview': True})
    assert scenario.status_code == 200
    assert [row['run_id'] for row in scenario.json['results']] == selected


def test_validation_scope_saved_exports_and_operator(app):
    owner, visitor = app.test_client(), app.test_client()
    run_id, copy_id = initialize(owner)
    assert visitor.get(scope('/validation/data', 1)).json['members'][0]['id'] == run_id
    assert visitor.get(scope('/validation/data')).json['members'][0]['id'] == copy_id
    request = {'metric': 'index_k_adjusted', 'member_ids': [copy_id], 'candidates': [{'gamma': .5}], 'name': 'Historical display'}
    preview = post(visitor, scope('/validation/preview'), request)
    assert preview.status_code == 200
    assert preview.json['common_ids'] == [copy_id]
    assert post(owner, scope('/validation/records'), request).status_code == 400
    for invalid_token in (None, 'invalid', '0' * 64):
        assert post(owner, scope('/validation/records'), dict(request, preview_token=invalid_token)).status_code == 400
    request = {**request, 'preview_token': preview.json['preview_token']}
    malformed = dict(request, metric='index_t50', candidates=[{'mode': []}])
    assert post(owner, scope('/validation/preview'), malformed).status_code == 400
    assert post(visitor, scope('/validation/records'), request).status_code == 403
    saved = post(owner, scope('/validation/records'), request)
    assert saved.status_code == 201
    record_id = saved.json['id']
    path = scope(f'/validation/records/{record_id}')
    assert visitor.get(path).json['payload'] == saved.json['payload']
    export = visitor.get(scope(f'/validation/records/{record_id}/export', format='csv'))
    assert export.status_code == 200
    rows = list(csv.DictReader(io.StringIO(export.data.decode('utf-8-sig'))))
    assert len(rows) == 2 and all(row['member_id'] == str(copy_id) for row in rows)
    assert all(row['sha256'] for row in rows)
    payload = saved.json['payload']
    for row, candidate in zip(rows, [payload['baseline'], *payload['candidates']]):
        expected = candidate['results'][0]
        assert float(row['value']) == expected['value']
        assert json.loads(row['details']) == expected['details']
        assert json.loads(row['member_provenance']) == payload['members'][0]
        assert json.loads(row['setting']) == candidate['value']
    xlsx = visitor.get(scope(f'/validation/records/{record_id}/export', format='xlsx'))
    assert xlsx.status_code == 200
    wb = load_workbook(io.BytesIO(xlsx.data), read_only=True)
    columns, *spreadsheet_rows = list(wb['Comparison'].values)
    assert len(spreadsheet_rows) == 2
    for row, candidate in zip(spreadsheet_rows, [payload['baseline'], *payload['candidates']]):
        values = dict(zip(columns, row))
        assert values['value'] == pytest.approx(candidate['results'][0]['value'])
        assert json.loads(values['member_provenance']) == payload['members'][0]
    assert json.loads(''.join(row[1] for row in list(wb['Snapshot JSON'].values)[1:])) == saved.json
    wb.close()
    confirm = {'comparison_id': record_id, 'candidate_index': 0, 'expected_setting_id': None, 'confirm': True}
    assert post(owner, scope('/validation/settings'), confirm).status_code == 403
    with app.app_context(), write_session() as db:
        db.add(OperatorCredential(id=1, password_hash=generate_password_hash('operator-password'), credential_epoch=1))
    assert post(visitor, '/operator/unlock', {'password': 'operator-password'}).status_code == 200
    assert visitor.get(scope('/validation/data', 1)).json['writable'] is False
    confirmed = post(visitor, scope('/validation/settings'), confirm)
    assert confirmed.status_code == 201
    setting_id = confirmed.json['id']
    job = post(visitor, scope('/validation/jobs'), {'setting_id': setting_id, 'member_ids': [copy_id]})
    assert job.status_code == 201
    assert job.json['status'] == 'succeeded'
    assert visitor.get(scope(f'/validation/jobs/{job.json["id"]}')).status_code == 200
    assert post(visitor, '/operator/lock', {}).status_code == 200
    assert post(owner, f'/shared/copies/{copy_id}/withdraw', {'reason': 'archived correction'}).status_code == 200
    assert visitor.get(path).status_code in (400, 404)
    assert visitor.get(scope(f'/validation/records/{record_id}/export')).status_code in (400, 404)
    assert visitor.get(scope('/validation/data')).json['comparisons'] == []


def test_derived_focus_detail_and_exports_use_one_projection(app):
    owner, visitor = app.test_client(), app.test_client()
    run_id, _copy_id = initialize(owner)
    candidate = {
        'metric': 'index_t50',
        'member_ids': [run_id],
        'candidates': [{'mode': 'manual', 'alpha': 1.2}],
        'name': 'T50 result view',
    }
    preview = post(owner, scope('/validation/preview', 1), candidate)
    assert preview.status_code == 200
    saved = post(owner, scope('/validation/records', 1), {
        **candidate,
        'preview_token': preview.json['preview_token'],
    })
    assert saved.status_code == 201
    confirmed = post(owner, scope('/validation/settings', 1), {
        'comparison_id': saved.json['id'],
        'candidate_index': 0,
        'expected_setting_id': None,
        'confirm': True,
    })
    assert confirmed.status_code == 201
    setting_id = confirmed.json['id']
    job = post(owner, scope('/validation/jobs', 1), {
        'setting_id': setting_id,
        'member_ids': [run_id],
    })
    assert job.status_code == 201
    assert job.json['status'] == 'succeeded'

    row = owner.get('/batches/1/items').json['rows'][0]
    assert len(row['derived_versions']) == 1
    derived = row['derived_versions'][0]
    assert set(derived) == {
        'id', 'setting_id', 'metric', 'analyte', 'version', 'setting',
        'value', 'error', 'details', 'created_at',
    }
    assert derived['setting_id'] == setting_id
    assert derived['metric'] == 'index_t50'
    assert derived['setting'] == {'mode': 'manual', 'alpha': 1.2}
    assert derived['value'] is not None and derived['error'] is None

    raw = owner.get(f'/runs/{run_id}/focus?view=raw').json
    stored = owner.get(f'/runs/{run_id}/focus?view=stored').json
    focused = owner.get(f'/runs/{run_id}/focus?view=derived:{setting_id}')
    assert focused.status_code == 200
    focused = focused.json
    assert set(focused) == {
        'run_id', 'filename', 'result', 'repairs', 'experimental',
        'derived', 'alpha', 'alpha_mode', 'revision_id', 'view', 'error',
        'base_experimental', 'display_warnings',
    }
    assert focused['derived'] == derived
    assert focused['view'] == f'derived:{setting_id}'
    assert focused['alpha'] == pytest.approx(1.2)
    assert focused['alpha_mode'] == 'manual'
    assert focused['revision_id'] is None
    assert focused['error'] is None
    assert focused['result']['index_t50'] == pytest.approx(derived['value'])
    assert focused['result']['index_auc'] == pytest.approx(raw['result']['index_auc'])
    assert focused['result']['index_original'] == pytest.approx(raw['result']['index_original'])
    assert stored['result']['index_t50'] != pytest.approx(focused['result']['index_t50'])

    detail = owner.get(f'/runs/{run_id}?view=derived:{setting_id}')
    assert detail.status_code == 200
    assert f'설정 #{setting_id}'.encode() in detail.data
    assert b'raw' in detail.data
    assert 'raw 참고값'.encode() in detail.data

    csv_response = owner.get(f'/exports?run_id={run_id}&format=csv&view=derived:{setting_id}')
    exported = next(csv.DictReader(io.StringIO(csv_response.data.decode('utf-8-sig'))))
    assert exported['result_view'] == f'derived:{setting_id}'
    assert exported['derived_setting_id'] == str(setting_id)
    assert exported['derived_metric'] == 'index_t50'
    assert float(exported['derived_value']) == pytest.approx(derived['value'])
    assert float(exported['index_t50']) == pytest.approx(focused['result']['index_t50'])
    assert float(exported['index_auc']) == pytest.approx(focused['result']['index_auc'])
    assert float(exported['alpha']) == pytest.approx(focused['alpha'])
    provenance = json.loads(exported['derived_details'])
    assert provenance['setting'] == derived['setting']
    assert provenance['base_view'] == 'raw'

    workbook = load_workbook(io.BytesIO(owner.get(
        f'/exports?run_id={run_id}&format=xlsx&view=derived:{setting_id}'
    ).data), read_only=True)
    columns, values = list(workbook['Results'].values)
    spreadsheet = dict(zip(columns, values))
    assert spreadsheet['index_t50'] == pytest.approx(focused['result']['index_t50'])
    assert spreadsheet['index_auc'] == pytest.approx(focused['result']['index_auc'])
    assert spreadsheet['derived_setting_id'] == setting_id
    assert json.loads(spreadsheet['derived_details'])['setting'] == derived['setting']
    workbook.close()

    selected = form(owner, '/exports', {
        'company_id': '1',
        'run_ids': str(run_id),
        'format': 'csv',
        'view': f'derived:{setting_id}',
    })
    selected_row = next(csv.DictReader(io.StringIO(selected.data.decode('utf-8-sig'))))
    assert float(selected_row['index_t50']) == pytest.approx(float(exported['index_t50']))
    assert selected_row['derived_details'] == exported['derived_details']

    replacement = {
        'metric': 'index_t50',
        'member_ids': [run_id],
        'candidates': [{'mode': 'manual', 'alpha': 1.3}],
        'name': 'Missing recalculation',
    }
    replacement_preview = post(owner, scope('/validation/preview', 1), replacement)
    replacement_saved = post(owner, scope('/validation/records', 1), {
        **replacement,
        'preview_token': replacement_preview.json['preview_token'],
    })
    missing_setting = post(owner, scope('/validation/settings', 1), {
        'comparison_id': replacement_saved.json['id'],
        'candidate_index': 0,
        'expected_setting_id': setting_id,
        'confirm': True,
    }).json['id']
    missing = owner.get(f'/runs/{run_id}/focus?view=derived:{missing_setting}')
    assert missing.status_code == 200
    assert missing.json['result']['index_t50'] is None
    assert missing.json['derived']['id'] is None
    assert missing.json['derived']['setting'] == {'mode': 'manual', 'alpha': 1.3}
    assert 'unavailable' in missing.json['error']
    assert [item['setting_id'] for item in owner.get('/batches/1/items').json['rows'][0]['derived_versions']] == [setting_id]

    assert form(visitor, '/companies', {
        'name': 'Other result scope',
        'password': 'other-result-password',
    }).status_code == 302
    with app.app_context(), write_session() as db:
        other_setting = SettingRevision(
            company_id=2,
            analyte='TnI',
            metric='index_t50',
            value={'mode': 'off'},
            version=1,
            actor='other company',
        )
        db.add(other_setting)
        db.flush()
        other_setting_id = other_setting.id
    assert visitor.get(f'/runs/{run_id}/focus?view=derived:{setting_id}').status_code == 200
    assert visitor.get(f'/runs/{run_id}/focus?view=derived:{other_setting_id}').status_code == 404
    assert visitor.get(f'/exports?run_id={run_id}&view=derived:{other_setting_id}').status_code == 404

    with app.app_context(), write_session() as db:
        run = db.get(AnalysisRun, run_id)
        run.result = None
        run.status = 'failed'
        run.error = 'stored result was removed'
    unavailable = owner.get(f'/runs/{run_id}/focus?view=stored')
    assert unavailable.status_code == 200
    assert unavailable.json['result'] is None
    assert unavailable.json['error'] == 'stored result was removed'

    assert form(owner, '/batches/1/visibility', {'visibility': 'hidden'}).status_code in (200, 302)
    assert visitor.get(f'/runs/{run_id}/focus?view=stored').status_code == 404
    assert owner.get(f'/runs/{run_id}/focus?view=stored').status_code == 200
    assert form(owner, '/batches/1/visibility', {'visibility': 'deleted'}).status_code in (200, 302)
    assert owner.get(f'/runs/{run_id}/focus?view=stored').status_code == 404


def test_archived_derived_metadata_matches_each_selected_version(app):
    owner = app.test_client()
    run_id, _copy_id = initialize(owner)
    with app.app_context(), write_session() as db:
        run = db.get(AnalysisRun, run_id)
        stored = run.result
        definitions = (
            (
                'index_k_adjusted',
                {'gamma': .9},
                11.25,
                {'gamma': .21, 'method_version': 'k-method-7'},
                '2026-12-10T01:02:03+00:00',
            ),
            (
                'index_soft_k',
                {'soft_lambda': 99},
                12.5,
                {
                    'soft_lambda': 2.75,
                    'soft_k_test': .031,
                    'soft_k_ref': .029,
                    'soft_min_r2': .987,
                    'method_version': 'soft-method-8',
                },
                '2026-12-10T02:03:04+00:00',
            ),
            (
                'index_t50',
                {'mode': 'manual', 'alpha': 9},
                13.75,
                {
                    'alpha': 1.25,
                    'mode': 'stored',
                    'stored_revision_id': 812,
                    'net_delta_t50': 4.125,
                    'input_version': 'archived-input',
                },
                '2026-12-10T03:04:05+00:00',
            ),
        )
        selected = {}
        for metric, requested, value, details, created_at in definitions:
            setting = SettingRevision(
                company_id=1,
                analyte='TnI',
                metric=metric,
                value=requested,
                version=1,
                actor='metadata fixture',
            )
            db.add(setting)
            db.flush()
            db.add(DerivedResult(
                setting_id=setting.id,
                run_id=run_id,
                copy_id=None,
                value=value,
                error=None,
                details=details,
                created_at=created_at,
            ))
            selected[metric] = (setting.id, value, details, created_at)

    raw_focus = owner.get(f'/runs/{run_id}/focus?view=raw').json
    for metric, (setting_id, value, details, created_at) in selected.items():
        focused = owner.get(f'/runs/{run_id}/focus?view=derived:{setting_id}').json
        assert focused['error'] is None
        assert focused['derived']['details'] == details
        assert focused['derived']['created_at'] == created_at
        assert focused['result'][metric] == pytest.approx(value)
        assert focused['display_warnings'] == raw_focus['display_warnings']

        exported = next(csv.DictReader(io.StringIO(owner.get(
            f'/exports?run_id={run_id}&format=csv&view=derived:{setting_id}'
        ).data.decode('utf-8-sig'))))
        assert float(exported[metric]) == pytest.approx(value)
        assert json.loads(exported['derived_details'])['details'] == details
        assert json.loads(exported['derived_details'])['qc_basis'] == 'raw'
        assert exported['quality_flags'] == '; '.join(raw_focus['display_warnings'])

        workbook = load_workbook(io.BytesIO(owner.get(
            f'/exports?run_id={run_id}&format=xlsx&view=derived:{setting_id}'
        ).data), read_only=True)
        columns, values = list(workbook['Results'].values)
        spreadsheet = dict(zip(columns, values))
        assert spreadsheet[metric] == pytest.approx(value)
        assert json.loads(spreadsheet['derived_details'])['details'] == details
        if metric == 'index_k_adjusted':
            assert float(exported['index_soft_k']) == pytest.approx(raw_focus['experimental']['index_soft_k'])
            assert spreadsheet['soft_min_r2'] == pytest.approx(raw_focus['experimental']['soft_min_r2'])
            assert float(exported['experimental_gamma']) == pytest.approx(details['gamma'])
            assert exported['experimental_method_version'] == details['method_version']
            assert exported['experimental_created_at'] == created_at
            assert exported['experimental_error'] == ''
            assert spreadsheet['experimental_gamma'] == pytest.approx(details['gamma'])
            assert spreadsheet['experimental_method_version'] == details['method_version']
            assert spreadsheet['experimental_created_at'] == created_at
            assert spreadsheet['experimental_error'] is None
        elif metric == 'index_soft_k':
            assert float(exported['index_k_adjusted']) == pytest.approx(raw_focus['experimental']['index_k_adjusted'])
            assert spreadsheet['experimental_gamma'] == pytest.approx(raw_focus['experimental']['gamma'])
            for key in ('soft_lambda', 'soft_k_test', 'soft_k_ref', 'soft_min_r2'):
                csv_key = f'experimental_{key}' if key == 'soft_lambda' else key
                assert float(exported[csv_key]) == pytest.approx(details[key])
                assert spreadsheet[csv_key] == pytest.approx(details[key])
            assert exported['experimental_method_version'] == details['method_version']
            assert exported['experimental_created_at'] == created_at
            assert exported['experimental_error'] == ''
            assert spreadsheet['experimental_method_version'] == details['method_version']
            assert spreadsheet['experimental_created_at'] == created_at
            assert spreadsheet['experimental_error'] is None
        else:
            assert float(exported['alpha']) == pytest.approx(details['alpha'])
            assert exported['alpha_mode'] == details['mode']
            assert int(exported['calibration_revision_id']) == details['stored_revision_id']
            assert float(exported['net_delta_t50']) == pytest.approx(details['net_delta_t50'])
            assert spreadsheet['alpha'] == pytest.approx(details['alpha'])
            assert spreadsheet['alpha_mode'] == details['mode']
            assert spreadsheet['calibration_revision_id'] == details['stored_revision_id']
            assert spreadsheet['net_delta_t50'] == pytest.approx(details['net_delta_t50'])
        workbook.close()

        detail = owner.get(f'/runs/{run_id}?view=derived:{setting_id}')
        assert detail.status_code == 200
        assert created_at.encode() in detail.data

    k_id, _value, k_details, k_created = selected['index_k_adjusted']
    k_focus = owner.get(f'/runs/{run_id}/focus?view=derived:{k_id}').json
    assert k_focus['experimental']['gamma'] == pytest.approx(k_details['gamma'])
    assert k_focus['experimental']['method_version'] == k_details['method_version']
    assert k_focus['experimental']['created_at'] == k_created
    assert k_focus['experimental']['soft_lambda'] == raw_focus['experimental']['soft_lambda']
    assert k_focus['experimental']['index_soft_k'] == raw_focus['experimental']['index_soft_k']
    assert k_focus['base_experimental'] == raw_focus['experimental']

    soft_id, _value, soft_details, soft_created = selected['index_soft_k']
    soft_focus = owner.get(f'/runs/{run_id}/focus?view=derived:{soft_id}').json
    assert soft_focus['experimental']['soft_lambda'] == pytest.approx(soft_details['soft_lambda'])
    assert soft_focus['experimental']['soft_k_test'] == pytest.approx(soft_details['soft_k_test'])
    assert soft_focus['experimental']['soft_k_ref'] == pytest.approx(soft_details['soft_k_ref'])
    assert soft_focus['experimental']['soft_min_r2'] == pytest.approx(soft_details['soft_min_r2'])
    assert soft_focus['experimental']['method_version'] == soft_details['method_version']
    assert soft_focus['experimental']['created_at'] == soft_created
    assert soft_focus['experimental']['gamma'] == raw_focus['experimental']['gamma']
    assert soft_focus['experimental']['index_k_adjusted'] == raw_focus['experimental']['index_k_adjusted']

    t50_id, _value, _details, _created = selected['index_t50']
    t50_focus = owner.get(f'/runs/{run_id}/focus?view=derived:{t50_id}').json
    assert t50_focus['alpha'] == pytest.approx(1.25)
    assert t50_focus['alpha_mode'] == 'stored'
    assert t50_focus['revision_id'] == 812
    assert t50_focus['result']['net_delta_t50'] == pytest.approx(4.125)
    assert t50_focus['result']['index_auc'] is not None
    detail = owner.get(f'/runs/{run_id}?view=derived:{t50_id}')
    assert '선택 계산과 무관한 raw 참고값'.encode() in detail.data


def test_failed_derived_attempt_is_selectable_and_never_attempted_is_distinct(app):
    owner = app.test_client()
    run_id, _copy_id = initialize(owner)
    with app.app_context(), write_session() as db:
        run = db.get(AnalysisRun, run_id)
        failed = SettingRevision(
            company_id=1,
            analyte='TnI',
            metric='index_t50',
            value={'mode': 'manual', 'alpha': 7},
            version=1,
            actor='failure fixture',
        )
        never = SettingRevision(
            company_id=1,
            analyte='TnI',
            metric='index_t50',
            value={'mode': 'manual', 'alpha': 8},
            version=2,
            actor='never fixture',
        )
        db.add_all((failed, never))
        db.flush()
        identity = {
            'id': run_id,
            'company_id': 1,
            'company_name': 'Version tests',
            'batch_id': 1,
            'source_id': run.source_id,
            'run_id': run_id,
            'copy_id': None,
            'analyte': 'TnI',
            'filename': 'LOG_1_CH1_20261208_170000.csv',
            'serial': '1',
            'channel': 'CH1',
            'concentration': 1,
            'unit': 'pg/mL',
            'sha256': 'failure-provenance',
            'version': run.version,
            'alpha': run.alpha,
            'alpha_mode': run.alpha_mode,
            'revision_id': run.revision_id,
            'registered_at': '2026-12-09T00:00:00+00:00',
            'notebook': {'private_marker': 'must-not-leak'},
        }
        for error, created_at in (
            ('older calculation failure', '2026-12-10T01:00:00+00:00'),
            ('latest exact calculation failure', '2026-12-10T02:00:00+00:00'),
        ):
            db.add(RecalculationJob(
                setting_id=failed.id,
                actor='private operator identity',
                status='failed',
                created_at=created_at,
                items=[
                    {
                        'member_id': run_id,
                        'identity': identity,
                        'status': 'failed',
                        'error': error,
                        'derived_id': None,
                    },
                    {
                        'member_id': 999999,
                        'identity': {**identity, 'id': 999999, 'run_id': 999999, 'source_id': 999999},
                        'status': 'failed',
                        'error': 'other member secret',
                        'derived_id': None,
                    },
                ],
            ))
        failed_id, never_id = failed.id, never.id

    versions_response = owner.get('/batches/1/items')
    versions = versions_response.json['rows'][0]['derived_versions']
    assert [item['setting_id'] for item in versions] == [failed_id]
    assert versions[0]['id'] is None
    assert versions[0]['value'] is None
    assert versions[0]['error'] == 'latest exact calculation failure'
    assert versions[0]['created_at'] == '2026-12-10T02:00:00+00:00'
    assert versions[0]['details']['failure']['status'] == 'failed'
    assert versions[0]['details']['provenance']['run_id'] == run_id
    serialized_versions = json.dumps(versions, ensure_ascii=False)
    assert 'other member secret' not in serialized_versions
    assert 'must-not-leak' not in serialized_versions
    assert 'private operator identity' not in serialized_versions

    failed_focus = owner.get(f'/runs/{run_id}/focus?view=derived:{failed_id}').json
    assert failed_focus['error'] == 'latest exact calculation failure'
    assert failed_focus['result']['index_t50'] is None
    assert failed_focus['alpha'] is None
    assert failed_focus['alpha_mode'] is None
    assert failed_focus['revision_id'] is None
    assert failed_focus['derived'] == versions[0]

    never_focus = owner.get(f'/runs/{run_id}/focus?view=derived:{never_id}').json
    assert never_focus['derived']['details'] is None
    assert never_focus['derived']['created_at'] is None
    assert never_focus['error'] == 'Derived result is unavailable for this run.'
    assert never_focus['alpha'] is None

    with app.app_context(), write_session() as db:
        db.get(AnalysisRun, run_id).error = 'base historical error'
    combined = owner.get(f'/runs/{run_id}/focus?view=derived:{failed_id}').json
    assert combined['error'] == 'base historical error; latest exact calculation failure'
    assert combined['derived']['error'] == 'latest exact calculation failure'

    exported = next(csv.DictReader(io.StringIO(owner.get(
        f'/exports?run_id={run_id}&format=csv&view=derived:{failed_id}'
    ).data.decode('utf-8-sig'))))
    assert exported['error'] == 'base historical error'
    assert exported['derived_error'] == 'latest exact calculation failure'
    assert json.loads(exported['derived_details'])['details'] == versions[0]['details']

    never_exported = next(csv.DictReader(io.StringIO(owner.get(
        f'/exports?run_id={run_id}&format=csv&view=derived:{never_id}'
    ).data.decode('utf-8-sig'))))
    assert never_exported['error'] == 'base historical error'
    assert never_exported['derived_error'] == 'Derived result is unavailable for this run.'
    assert never_exported['alpha'] == ''

    workbook = load_workbook(io.BytesIO(owner.get(
        f'/exports?run_id={run_id}&format=xlsx&view=derived:{failed_id}'
    ).data), read_only=True)
    columns, values = list(workbook['Results'].values)
    spreadsheet = dict(zip(columns, values))
    assert spreadsheet['error'] == 'base historical error'
    assert spreadsheet['derived_error'] == 'latest exact calculation failure'
    assert json.loads(spreadsheet['derived_details'])['details'] == versions[0]['details']
    workbook.close()
    never_workbook = load_workbook(io.BytesIO(owner.get(
        f'/exports?run_id={run_id}&format=xlsx&view=derived:{never_id}'
    ).data), read_only=True)
    columns, values = list(never_workbook['Results'].values)
    never_spreadsheet = dict(zip(columns, values))
    assert never_spreadsheet['error'] == 'base historical error'
    assert never_spreadsheet['derived_error'] == 'Derived result is unavailable for this run.'
    assert never_spreadsheet['alpha'] is None
    never_workbook.close()
    detail = owner.get(f'/runs/{run_id}?view=derived:{failed_id}')
    assert detail.status_code == 200
    assert b'latest exact calculation failure' in detail.data


def test_malformed_historical_results_remain_readable_without_invented_detail(app):
    owner = app.test_client()
    run_id, _copy_id = initialize(owner)
    with app.app_context(), write_session() as db:
        run = db.get(AnalysisRun, run_id)
        run.result = {}

    empty = owner.get(f'/runs/{run_id}/focus?view=raw')
    assert empty.status_code == 200
    assert empty.json['result'] is None
    assert empty.json['error'] == 'Analysis result is unavailable.'
    empty_detail = owner.get(f'/runs/{run_id}?view=raw')
    assert empty_detail.status_code == 200
    assert b'id="plot-data"' not in empty_detail.data

    with app.app_context(), write_session() as db:
        db.get(AnalysisRun, run_id).result = {'index_original': 4.5}

    raw = owner.get(f'/runs/{run_id}/focus?view=raw')
    assert raw.status_code == 200
    assert raw.json['result'] is None
    assert raw.json['error'].startswith('Raw view is unavailable:')
    stored_detail = owner.get(f'/runs/{run_id}?view=stored')
    assert stored_detail.status_code == 200
    assert '곡선 기록을 사용할 수 없습니다.'.encode() in stored_detail.data
    assert '4PL 파라미터 기록을 사용할 수 없습니다.'.encode() in stored_detail.data
    assert b'id="plot-data"' not in stored_detail.data
