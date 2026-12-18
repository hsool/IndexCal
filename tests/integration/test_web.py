import csv
import hashlib
import io
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pytest
from openpyxl import load_workbook
from indexcal import admin, basis_worker, services
from indexcal.auth import unlock
from indexcal.db import db_session, write_session
from indexcal.models import (
    AnalysisRun,
    BatchItem,
    Batch,
    CalibrationMember,
    CalibrationRevision,
    SourceLog,
    ExperimentalIndex,
    RecalculationJob,
    Scenario,
    SettingRevision,
)
from indexcal.scenarios import build_scenario
from sqlalchemy import select

from indexcal import create_app
from indexcal.basis import get_confirmed_basis
from indexcal.calc.experimental import DEFAULT_GAMMA, DEFAULT_SOFT_LAMBDA, METHOD_VERSION
from indexcal.calc.indices import analyze
from indexcal.calc.logio import parse_log


FILENAME = 'LOG_00000002_CH1_20261208_170000.csv'
V6_TABLES = {
    'batch_reviews',
    'comparison_records',
    'derived_results',
    'notebook_profiles',
    'notebook_revisions',
    'operator_credentials',
    'recalculation_jobs',
    'setting_revisions',
    'shared_copies',
    'shared_events',
}
V7_TABLES = {'batch_setting_pins'}
POST_V8_TABLES = ('batch_reflections', 'basis_work_results', 'basis_work_items', 'basis_rollouts',
                  'batch_slot_attempts', 'batch_manifest_slots', 'batch_manifests',
                  'company_basis_states', 'basis_revisions')


def drop_post_v8_schema(db):
    for table_name in POST_V8_TABLES:
        db.execute(f'DROP TABLE {table_name}')
    db.execute('DROP INDEX ux_batches_company_id_id')
    db.execute('DROP INDEX ux_batch_items_batch_id_id')


def make_log():
    t = np.arange(0., 405.)
    y = 2000 + 48000 / (1 + np.exp(-.03*(t-180)))
    now = datetime(2026, 12, 8, 17)
    rows = ['DATE,TIME,SEQ_NUM,TEST,RET']
    for i, value in enumerate(y):
        dt = now + timedelta(seconds=i - 32400 if i == 100 else i)
        rows.append(f'{dt:%Y-%m-%d},{dt:%H:%M:%S},1,{value:.8f},{value:.8f}')
    return ('\n'.join(rows)+'\n').encode()


@pytest.fixture
def app(tmp_path):
    return create_app({'DATA_DIR': tmp_path, 'SECRET_KEY': 'test-key', 'TESTING': True, 'SESSION_COOKIE_SECURE': False})


def token(client):
    return re.search(rb'name="csrf_token" value="([^"]+)"', client.get('/').data).group(1).decode()


def post(client, path, data=None, **options):
    return client.post(path, data={'csrf_token': token(client), **(data or {})}, **options)


def create(client, name):
    response = post(client, '/companies', {'name': name, 'password': 'passphrase-' + name})
    assert response.status_code == 302
    return int(response.location.split('/')[2])


def confirm_candidate_basis(app, company_id):
    for _ in range(100):
        cycle = basis_worker.run_basis_worker_cycle(
            app.extensions['indexcal_engine'],
            owner=f'web-test-{company_id}',
            company_id=company_id,
        )
        if cycle.cutovers == 1:
            return
    raise AssertionError('candidate basis did not become confirmed')


def post_json(client, path, payload):
    return client.post(
        path,
        json=payload,
        headers={'X-CSRFToken': token(client)},
    )


def manifest_batch(client, company_id, request_key, entries, *, memo='', notebook=None):
    slots = [
        {
            'slot_key': f'slot-{index}',
            'filename': entry['filename'],
            'size': len(entry['raw']),
            'sha256': hashlib.sha256(entry['raw']).hexdigest(),
            'concentration': entry.get('concentration', 0),
            'unit': 'pg/mL',
        }
        for index, entry in enumerate(entries)
    ]
    accepted = post_json(client, f'/companies/{company_id}/batch-manifests', {
        'request_key': request_key,
        'analyte': notebook['analyte'] if notebook is not None else 'Archive',
        'memo': memo,
        'notebook': notebook,
        'slots': slots,
    })
    assert accepted.status_code == 201
    return accepted.json


def fill_manifest_slot(client, batch_id, slot, raw):
    return post(
        client,
        f'/batches/{batch_id}/manifest/slots/fill',
        {
            'slot_key': slot['slot_key'],
            'attempt_id': str(slot['current_attempt_id']),
            'file': (io.BytesIO(raw), slot['filename']),
        },
    )


def retry_manifest_slot(client, batch_id, slot, request_key):
    return post_json(client, f'/batches/{batch_id}/manifest/slots/retry', {
        'slot_key': slot['slot_key'],
        'request_key': request_key,
        'expected_attempt_id': slot['current_attempt_id'],
    })


@contextmanager
def legacy_services(app, company_id, name):
    with app.test_request_context('/'):
        assert unlock(company_id, 'passphrase-' + name)
        yield


def test_retired_experimental_comparison_does_not_mutate_stored_exports(app):
    owner, visitor = app.test_client(), app.test_client()
    cid = create(owner, 'experimental')
    raw = make_log()
    accepted = manifest_batch(owner, cid, 'experimental-comparison', [
        {'filename': FILENAME, 'raw': raw, 'concentration': 1},
    ])
    batch_id = accepted['batch_id']
    response = fill_manifest_slot(owner, batch_id, accepted['slots'][0], raw)
    assert response.status_code == 201
    original = owner.get(f'/exports?batch_id={batch_id}').data
    run_id = int(next(csv.DictReader(io.StringIO(original.decode('utf-8-sig'))))['run_id'])
    retired = post_json(
        visitor,
        f'/companies/{cid}/index-comparison',
        {'run_ids': [run_id], 'gamma': 0.5, 'soft_lambda': 2},
    )
    assert retired.status_code == 404
    exported = next(csv.DictReader(io.StringIO(original.decode('utf-8-sig'))))
    for metric in ('index_original', 'index_k_adjusted', 'index_soft_k', 'index_t50'):
        assert float(exported[metric]) == pytest.approx(1)
    assert float(exported['experimental_gamma']) == 0.86
    assert float(exported['experimental_soft_lambda']) == 1
    assert exported['experimental_method_version'] == METHOD_VERSION
    assert float(exported['index_auc']) == pytest.approx(1)
    raw_export = next(csv.DictReader(io.StringIO(owner.get(f'/exports?batch_id={batch_id}&view=raw').data.decode('utf-8-sig'))))
    for key in ('index_k_adjusted', 'index_soft_k', 'experimental_method_version'):
        assert raw_export[key] == exported[key]
    assert owner.get(f'/exports?batch_id={batch_id}').data == original


def test_missing_experimental_record_backfilled_on_restart_without_mutating_base(app):
    client = app.test_client()
    cid = create(client, 'missing-experimental')
    raw = make_log()
    accepted = manifest_batch(client, cid, 'missing-experimental', [
        {'filename': FILENAME, 'raw': raw},
    ])
    batch_id = accepted['batch_id']
    assert fill_manifest_slot(
        client, batch_id, accepted['slots'][0], raw
    ).status_code == 201
    with app.app_context(), write_session() as db:
        run = db.scalar(select(AnalysisRun).where(AnalysisRun.company_id == cid))
        run_id = run.id
        # Simulate an incomplete old snapshot: RSF parameters survive, raw curves do not.
        original = dict(run.result)
        original.pop('curves')
        run.result = original
        db.delete(db.scalar(select(ExperimentalIndex).where(ExperimentalIndex.run_id == run_id)))
    app.extensions['indexcal_engine'].dispose()
    config = dict(DATA_DIR=app.config['DATA_DIR'], SECRET_KEY='test-key', TESTING=True, SESSION_COOKIE_SECURE=False)
    upgraded = create_app(config)
    with upgraded.app_context(), db_session() as db:
        assert db.get(AnalysisRun, run_id).result == original
        derived = db.scalar(select(ExperimentalIndex).where(ExperimentalIndex.run_id == run_id))
        assert derived.index_k_adjusted == pytest.approx(1)
        assert derived.index_soft_k is None and derived.error
        created = derived.created_at
    row = upgraded.test_client().get(f'/batches/{batch_id}/items').json['rows'][0]
    assert row['status'] == 'succeeded' and row['index_soft_k'] is None and row['experimental_error']
    upgraded.extensions['indexcal_engine'].dispose()
    restarted = create_app(config)
    with restarted.app_context(), db_session() as db:
        derived = db.scalar(select(ExperimentalIndex).where(ExperimentalIndex.run_id == run_id))
        assert derived.created_at == created and derived.error


def test_company_access_raw_batch_exports_and_history(app):
    a, b = app.test_client(), app.test_client()
    aid, bid = create(a, 'a-company'), create(b, 'b-company')
    assert b.get(f'/companies/{aid}').status_code == 200
    assert post(b, f'/companies/{aid}/batches').status_code == 403
    assert a.post(f'/companies/{aid}/batches').status_code == 400
    assert post(a, f'/companies/{aid}/profiles', {'name': 'removed'}).status_code == 404
    raw = make_log()
    assert post(a, f'/companies/{aid}/analysis', {
        'files': (io.BytesIO(raw), FILENAME),
    }).status_code == 405
    with legacy_services(app, aid, 'a-company'):
        batch_id = services.upload_analysis(aid, None, [
            {'filename': FILENAME, 'raw': raw, 'concentration': 0},
            {'filename': 'bad.csv', 'raw': b'bad'},
        ])
    batch_url = f'/batches/{batch_id}'
    batch = a.get(batch_url)
    assert batch.status_code == 200
    assert b.get(batch_url).status_code == 200
    csv_response = a.get(f'/exports?batch_id={batch_id}&format=csv')
    rows = list(csv.DictReader(io.StringIO(csv_response.data.decode('utf-8-sig'))))
    assert len(rows) == 2
    ok = next(r for r in rows if r['status'] == 'succeeded')
    assert ok['timestamp_repair_count'] == '1'
    assert float(ok['index_t50']) == pytest.approx(1)
    assert float(ok['concentration_pg_ml']) == 0
    assert ok['sha256'] == hashlib.sha256(raw).hexdigest()
    rid, sid = int(ok['run_id']), int(ok['source_id'])
    assert a.get(f'/runs/{rid}').status_code == 200
    stored_focus = a.get(f'/runs/{rid}/focus?view=stored')
    raw_focus = a.get(f'/runs/{rid}/focus?view=raw')
    assert stored_focus.status_code == raw_focus.status_code == 200
    assert stored_focus.json['run_id'] == raw_focus.json['run_id'] == rid
    assert stored_focus.json['result']['index_t50'] == pytest.approx(float(ok['index_t50']))
    assert raw_focus.json['result']['index_auc'] == pytest.approx(1)
    assert raw_focus.json['alpha'] == 1
    assert raw_focus.json['derived'] is None and raw_focus.json['error'] is None
    assert a.get(f'/runs/{rid}/focus?view=derived:not-an-id').status_code == 400
    assert b.get(f'/logs/{sid}/download').data == raw
    workbook = load_workbook(io.BytesIO(a.get(f'/exports?batch_id={batch_id}&format=xlsx').data), read_only=True)
    values = list(workbook.active.values)
    assert len(values) == 3
    data = dict(zip(values[0], values[1]))
    assert isinstance(data['index_t50'], (int, float))
    assert data['index_k_adjusted'] == pytest.approx(1)
    assert data['index_soft_k'] == pytest.approx(1)
    assert post(b, f'/runs/{rid}/reanalyze', {'alpha_mode': 'latest'}).status_code == 403
    with legacy_services(app, aid, 'a-company'):
        revision_id = services.publish_manual(
            aid, None, '00000002', 'CH1', 1.025
        )
        before_cutover_id = services.reanalyze(
            rid, None, alpha_mode='latest'
        )
        confirm_candidate_basis(app, aid)
    calibration = a.get(f'/companies/{aid}/calibrations')
    assert calibration.location.endswith(f'/companies/{aid}#channel-calibrations')
    assert a.get(calibration.location).status_code == 200
    result = post(a, f'/runs/{rid}/reanalyze', {'alpha_mode':'latest'})
    assert result.status_code == 405
    with legacy_services(app, aid, 'a-company'):
        new_id = services.reanalyze(rid, None, alpha_mode='latest')
    new_row = next(csv.DictReader(io.StringIO(a.get(f'/exports?run_id={new_id}').data.decode('utf-8-sig'))))
    before_cutover_row = next(csv.DictReader(io.StringIO(a.get(f'/exports?run_id={before_cutover_id}').data.decode('utf-8-sig'))))
    old_row = next(csv.DictReader(io.StringIO(a.get(f'/exports?run_id={rid}').data.decode('utf-8-sig'))))
    assert float(old_row['alpha']) == 1
    assert float(before_cutover_row['alpha']) == 1
    assert before_cutover_row['calibration_revision_id'] == ''
    assert float(new_row['alpha']) == 1.025
    assert int(new_row['calibration_revision_id']) == revision_id
    assert int(new_row['parent_id']) == rid
    assert a.get(f'/companies/{aid}/comparison').status_code == 200
    assert post(a, f'/logs/{sid}/concentration', {
        'concentration': '1', 'run_id': rid,
    }).status_code == 405
    assert post(a, f'/companies/{aid}/lock').status_code == 302
    assert post(a, f'/logs/{sid}/concentration', {'concentration':'1', 'run_id':rid}).status_code == 403


def test_chunked_batch_receipts_retry_and_selected_export(app):
    a, b = app.test_client(), app.test_client()
    aid, bid = create(a, 'batch-company'), create(b, 'other-company')
    raw = make_log()
    bad = b'bad'
    accepted = manifest_batch(a, aid, 'chunked-batch', [
        {'filename': FILENAME, 'raw': raw, 'concentration': 0},
        {'filename': FILENAME, 'raw': bad, 'concentration': 2},
        {
            'filename': 'LOG_00000002_CH1_20261208_170001.csv',
            'raw': raw,
            'concentration': 1,
        },
    ])
    batch_id = accepted['batch_id']
    path = f'/batches/{batch_id}/items'
    assert fill_manifest_slot(
        b, batch_id, accepted['slots'][0], raw
    ).status_code == 403
    first_fill = fill_manifest_slot(a, batch_id, accepted['slots'][0], raw)
    failed_fill = fill_manifest_slot(a, batch_id, accepted['slots'][1], bad)
    assert first_fill.status_code == failed_fill.status_code == 201
    first_rows = a.get(path).json['rows']
    assert [row['status'] for row in first_rows] == [
        'succeeded', 'failed', 'reserved',
    ]
    assert first_rows[0]['index_t50'] == pytest.approx(1)
    assert first_rows[0]['repair_count'] == 1
    assert first_rows[0]['concentration'] == 0
    assert 'curves' not in first_rows[0]
    first_row = first_rows[0]
    failed_run_id = first_rows[1]['run_id']
    failed_slot = failed_fill.json['slots'][1]
    failed_item_id = failed_slot['batch_item_id']

    second_fill = fill_manifest_slot(a, batch_id, accepted['slots'][2], raw)
    assert second_fill.status_code == 201
    retry = retry_manifest_slot(
        a, batch_id, failed_slot, 'chunked-failed-retry'
    )
    assert retry.status_code == 201
    replacement_slot = {
        **failed_slot,
        'current_attempt_id': retry.json['attempt_id'],
    }
    replacement = fill_manifest_slot(a, batch_id, replacement_slot, raw)
    assert replacement.status_code == 201
    rows = a.get(path).json['rows']
    assert len(rows) == 3 and all(row['status'] == 'succeeded' for row in rows)
    assert rows[0] == first_row
    assert replacement.json['slots'][1]['batch_item_id'] == failed_item_id
    result = post(b, '/exports', {'company_id':str(aid), 'format':'csv','item_ids':[str(failed_item_id)]})
    assert result.status_code == 200
    exported = list(csv.DictReader(io.StringIO(result.data.decode('utf-8-sig'))))
    assert len(exported) == 1
    assert float(exported[0]['concentration']) == 2
    assert exported[0]['concentration_unit'] == 'pg/mL'
    historical = next(csv.DictReader(io.StringIO(
        a.get(f'/exports?run_id={failed_run_id}').data.decode('utf-8-sig')
    )))
    assert float(historical['concentration']) == 2
    assert historical['concentration_unit'] == 'pg/mL'
    current = replacement.json['slots'][1]
    invalid = retry_manifest_slot(a, batch_id, current, 'retry-success')
    assert invalid.status_code == 400
    with app.app_context(), db_session() as db:
        assert len(db.scalars(select(BatchItem).where(BatchItem.batch_id==batch_id)).all()) == 3
        assert all(run.profile_id is None for run in db.scalars(select(AnalysisRun)).all())


def test_failed_manifest_slot_preserves_concentration_for_reload(app):
    client=app.test_client()
    cid=create(client,'source-failure')
    raw = b'not,a,valid,instrument,log\n'
    accepted = manifest_batch(client, cid, 'source-failure', [
        {'filename': FILENAME, 'raw': raw, 'concentration': 0.5},
    ])
    batch_id=accepted['batch_id']
    path=f'/batches/{batch_id}/items'
    result = fill_manifest_slot(client, batch_id, accepted['slots'][0], raw)
    assert result.status_code == 201
    row=client.get(path).json['rows'][0]
    assert row['status']=='failed' and row['run_id'] is not None and row['source_id'] is not None
    assert row['concentration']==0.5 and row['alpha_mode']=='off'
    assert client.get(path).json['rows'][0]==row


def test_batch_memo_and_timezone_display(app):
    a, b = app.test_client(), app.test_client()
    cid = create(a, 'memo-company')
    create(b, 'other-memo-company')
    raw = make_log()
    created = manifest_batch(a, cid, 'memo-company-batch', [
        {'filename': FILENAME, 'raw': raw},
    ], memo='실험 특이사항\n<literal>')
    bid = created['batch_id']
    assert created['initial_memo'] == '실험 특이사항\n<literal>'
    assert re.fullmatch(r'\d{4}-\d{2}-\d{2} \d{2}:\d{2}', created['display_time'])
    url = f'/batches/{bid}'
    assert b'&lt;literal&gt;' in b.get(url+'/notebook?view=summary').data
    assert post(b, url+'/memo', {'memo':'no'}).status_code == 403
    assert a.post(url+'/memo', data={'memo':'csrf'}).status_code == 400
    def save_memo(value):
        baseline = a.get(url+'/notebook').json
        return post(a, url+'/memo', {
            'memo': value,
            'notebook_version': baseline['notebook_version'] or '',
            'memo_version': baseline['memo_version'],
        })

    assert save_memo('x'*8003).status_code == 400
    memo = 'changed\n2차 실험 메모'
    assert save_memo(memo).json['memo'] == memo
    assert b.get(url+'/notebook').json['memo'] == memo
    result = fill_manifest_slot(a, bid, created['slots'][0], raw)
    assert result.status_code == 201
    assert a.get(url+'/items').json['rows'][0]['measurement_time'] == '2026-12-08 17:00'
    for fmt in ('csv','xlsx'):
        response=b.get(f'/exports?batch_id={bid}&format={fmt}')
        if fmt=='csv':
            row=next(csv.DictReader(io.StringIO(response.data.decode('utf-8-sig'))))
            assert row['batch_id']==str(bid)
        else:
            wb=load_workbook(io.BytesIO(response.data),read_only=True)
            columns,values=list(wb['Results'].values)
            row=dict(zip(columns,values));wb.close()
            assert row['batch_id']==bid
        assert row['batch_memo']==memo
    assert save_memo('=1+1').status_code==200
    response=b.get(f'/exports?batch_id={bid}&format=xlsx')
    wb=load_workbook(io.BytesIO(response.data),read_only=True)
    header,values=list(wb['Results'].rows)
    cell=values[[item.value for item in header].index('batch_memo')]
    assert cell.data_type=='s' and cell.value=="'=1+1"
    wb.close()


def test_hidden_and_deleted_batches_are_excluded_from_every_read(app):
    owner, reader = app.test_client(), app.test_client()
    cid = create(owner, 'visibility-company')
    create(reader, 'other-visibility-company')
    hidden_filename = 'LOG_9999_CH8_20261208_170000.csv'
    with legacy_services(app, cid, 'visibility-company'):
        public = services.create_analysis_batch(cid, memo='public memo')
        services.upload_analysis(
            cid, None, [{'filename': FILENAME, 'raw': make_log()}],
            batch_id=public,
        )
        hidden = services.create_analysis_batch(cid, memo='hidden memo')
        _, hidden_items = services.upload_analysis(
            cid, None, [{'filename': hidden_filename, 'raw': make_log()}],
            batch_id=hidden, return_items=True,
        )
        _, failed_items = services.upload_analysis(
            cid, None, [{'filename': hidden_filename, 'raw': b'invalid'}],
            batch_id=hidden, return_items=True,
        )
    path = f'/batches/{hidden}'
    public_row = owner.get(f'/batches/{public}/items').json['rows'][0]
    hidden_row = next(
        row for row in owner.get(path+'/items').json['rows']
        if row['item_id'] == hidden_items[0]
    )
    # A retry retains the original failed source and run under the same batch.
    failed = next(
        row for row in owner.get(path+'/items').json['rows']
        if row['item_id'] == failed_items[0]
    )
    assert failed['status']=='failed'
    with legacy_services(app, cid, 'visibility-company'):
        services.upload_analysis(
            cid, None, [{
                'filename': hidden_filename,
                'raw': make_log(),
                'retry_item_id': failed['item_id'],
            }],
            batch_id=hidden,
        )
        reanalysis_id = services.reanalyze(
            hidden_row['run_id'], None, alpha_mode='previous'
        )
    assert post(owner, path+'/items', {
        'files': (io.BytesIO(make_log()), hidden_filename),
    }).status_code == 405
    assert post(owner, f"/runs/{hidden_row['run_id']}/reanalyze", {
        'alpha_mode': 'previous',
    }).status_code == 405
    private_urls=[path,path+'/items',hidden_row['detail_url'],hidden_row['raw_url'],failed['detail_url'],failed['raw_url'],f'/runs/{reanalysis_id}',
                  f'/exports?batch_id={hidden}',f"/exports?run_id={hidden_row['run_id']}"]
    assert all(reader.get(url).status_code==200 for url in private_urls)
    assert post(reader,path+'/visibility',{'visibility':'hidden'}).status_code==403
    assert owner.post(path+'/visibility',data={'visibility':'hidden'}).status_code==400
    assert post(owner,path+'/visibility',{'visibility':'hidden'}).status_code==302
    assert all(reader.get(url).status_code==404 for url in private_urls)
    assert all(owner.get(url).status_code==200 for url in private_urls)
    assert reader.get(public_row['raw_url']).status_code==200
    assert hidden_filename.encode() not in reader.get(f'/companies/{cid}/comparison?version=all').data
    assert b'hidden memo' not in reader.get(f'/companies/{cid}/analysis').data
    assert b'hidden memo' not in reader.get(f'/exports?company_id={cid}').data
    assert b'hidden memo' in owner.get(f'/exports?company_id={cid}').data
    assert post(reader,'/exports',{'company_id':str(cid),'run_ids':[str(hidden_row['run_id'])]}).status_code==404
    assert post(reader,'/exports',{'company_id':str(cid),'item_ids':[str(hidden_row['item_id'])]}).status_code==404
    assert post(owner,path+'/visibility',{'visibility':'public'}).status_code==302
    assert reader.get(hidden_row['raw_url']).status_code==200
    assert post(owner,path+'/visibility',{'visibility':'deleted'}).status_code==302
    assert all(owner.get(url).status_code==404 for url in private_urls)
    assert b'hidden memo' not in owner.get(f'/exports?company_id={cid}').data
    assert post(owner,path+'/memo',{'memo':'no'}).status_code==404
    with app.app_context(), db_session() as db:
        assert db.get(Batch,hidden).visibility=='deleted'
        assert db.get(SourceLog,hidden_row['source_id']).raw_bytes==make_log()


def test_read_session_keeps_consistent_batch_snapshot(app):
    client=app.test_client()
    cid=create(client,'snapshot-company')
    with legacy_services(app, cid, 'snapshot-company'):
        bid=services.create_analysis_batch(cid, memo='before')
    with app.app_context(), db_session() as reader:
        assert reader.scalar(select(Batch.visibility).where(Batch.id==bid))=='public'
        with write_session() as writer:
            batch=writer.get(Batch,bid)
            batch.visibility='hidden'
            batch.memo='after'
        assert reader.scalar(select(Batch.memo).where(Batch.id==bid))=='before'
    with app.app_context(), db_session() as reader:
        assert reader.scalar(select(Batch.visibility).where(Batch.id==bid))=='hidden'
        assert reader.scalar(select(Batch.memo).where(Batch.id==bid))=='after'


def test_saved_scenario_detail_survives_without_collection_routes(app):
    owner, reader = app.test_client(), app.test_client()
    cid = create(owner, 'scenario-company')
    other = create(reader, 'scenario-reader')
    with legacy_services(app, cid, 'scenario-company'):
        bid = services.upload_analysis(cid, None, [{
            'filename': FILENAME,
            'raw': make_log(),
            'alpha_mode': 'manual',
            'alpha': 1.025,
            'concentration': 0,
        }])
    path=f'/batches/{bid}/items'
    original = owner.get(path).json['rows'][0]
    assert original['uncorrected_t50'] == pytest.approx(1)
    assert original['uncorrected_auc'] == pytest.approx(1)
    before = owner.get(f'/exports?run_id={original["run_id"]}').data
    url=f'/companies/{cid}/scenarios'
    payload={'name':'미보정 확인','mode':'manual','run_ids':[original['run_id']],'alpha':1.0}
    assert reader.get(url).status_code == 404
    assert post_json(owner, url, payload).status_code == 404
    with legacy_services(app, cid, 'scenario-company'):
        with write_session() as db:
            saved = build_scenario(db, cid, payload)
            scenario = Scenario(
                company_id=cid,
                name=saved['name'],
                mode=saved['mode'],
                created_at=saved['created_at'],
                results=saved['results'],
            )
            db.add(scenario)
            db.flush()
            scenario_id = scenario.id
            saved['id'] = scenario_id
    assert saved['results'][0]['index_t50'] == pytest.approx(original['uncorrected_t50'])
    detail=f'{url}/{scenario_id}'
    assert reader.get(detail).json == saved
    assert post_json(owner, detail, {}).status_code == 405
    assert reader.get(f'/companies/{other}/scenarios/{scenario_id}').status_code==404
    assert owner.get(f'/exports?run_id={original["run_id"]}').data == before
    assert owner.get(path).json['rows'][0] == original
    post(owner,f'/batches/{bid}/visibility',{'visibility':'hidden'})
    assert reader.get(detail).status_code==404
    assert owner.get(detail).json==saved
    post(owner,f'/batches/{bid}/visibility',{'visibility':'deleted'})
    assert owner.get(detail).status_code==404


def test_scenario_actual_samples_match_full_analysis(app):
    sample_dir = os.getenv('INDEXCAL_SAMPLE_DIR')
    if not sample_dir:
        pytest.skip('Set INDEXCAL_SAMPLE_DIR to approved local fixtures')
    logs = sorted(Path(sample_dir).glob('LOG_*.csv'))
    assert len(logs)==4
    client=app.test_client()
    cid=create(client,'sample-scenarios')
    entries = [
        {'filename': path.name, 'raw': path.read_bytes()}
        for path in logs
    ]
    accepted = manifest_batch(
        client, cid, 'sample-scenarios', entries
    )
    bid = accepted['batch_id']
    for slot, entry in zip(accepted['slots'], entries, strict=True):
        assert fill_manifest_slot(
            client, bid, slot, entry['raw']
        ).status_code == 201
    ids=[row['run_id'] for row in client.get(f'/batches/{bid}/items').json['rows']]
    with legacy_services(app, cid, 'sample-scenarios'):
        for alpha in (1, 1.025, .975):
            with db_session() as db:
                preview = build_scenario(
                    db,
                    cid,
                    {
                        'name': f'alpha {alpha}',
                        'mode': 'manual',
                        'alpha': alpha,
                        'run_ids': ids,
                    },
                )
            for path,row in zip(logs,preview['results'],strict=True):
                expected=analyze(parse_log(path.name,path.read_bytes()),alpha=alpha,calibrated=True)
                assert row['filename']==path.name
                for key in ('index_original','index_t50','index_auc'):
                    assert row[key]==pytest.approx(expected[key],rel=1e-12)


def test_default_off_ignores_registered_calibration_and_preserves_history(app):
    client=app.test_client()
    cid=create(client,'off-default')
    with legacy_services(app, cid, 'off-default'):
        revision_id = services.publish_manual(
            cid, None, '00000002', 'CH1', 1.2
        )
        bid=services.create_analysis_batch(cid)
        services.upload_analysis(
            cid, None, [{'filename': FILENAME, 'raw': make_log()}],
            batch_id=bid,
        )
        services.upload_analysis(
            cid, None, [{
                'filename': FILENAME,
                'raw': make_log(),
                'alpha_mode': 'latest',
            }],
            batch_id=bid,
        )
        confirm_candidate_basis(app, cid)
        services.upload_analysis(
            cid, None, [{
                'filename': FILENAME,
                'raw': make_log(),
                'alpha_mode': 'latest',
            }],
            batch_id=bid,
        )
    path=f'/batches/{bid}/items'
    rows = client.get(path).json['rows']
    default=rows[0]
    assert default['alpha']==1 and default['alpha_mode']=='off' and default['revision_id'] is None
    assert 'CALIBRATION_MISSING' not in default['warnings']
    before_cutover=rows[1]
    assert before_cutover['alpha']==1
    assert before_cutover['alpha_mode']=='latest'
    assert before_cutover['revision_id'] is None
    latest=rows[-1]
    assert latest['alpha']==1.2 and latest['revision_id']==revision_id
    old=client.get(f'/exports?run_id={latest["run_id"]}').data
    assert '표시 α 1 · 저장 α 1.2'.encode() in client.get(latest['detail_url']).data
    assert '표시 α 1.2 · 저장 α 1.2'.encode() in client.get(latest['detail_url']+'?view=stored').data
    raw=next(csv.DictReader(io.StringIO(client.get(f'/exports?run_id={latest["run_id"]}&view=raw').data.decode('utf-8-sig'))))
    assert float(raw['alpha'])==1 and float(raw['stored_alpha'])==1.2
    assert float(raw['index_t50'])==pytest.approx(latest['uncorrected_t50'])
    assert float(raw['net_delta_t50'])==float(raw['raw_delta_t50'])
    assert client.get(f'/exports?run_id={latest["run_id"]}').data==old
    result=post(client,f'/runs/{latest["run_id"]}/reanalyze')
    assert result.status_code==405
    with legacy_services(app, cid, 'off-default'):
        new_id=services.reanalyze(latest['run_id'], None)
        continued_id=services.reanalyze(
            new_id, None, alpha_mode='previous'
        )
    with app.app_context(),db_session() as db:
        assert db.get(AnalysisRun,new_id).alpha_mode=='off'
        continued=db.get(AnalysisRun,continued_id)
        assert continued.alpha==1 and continued.result['calibration_enabled'] is False
        assert 'CALIBRATION_MISSING' not in continued.result['warnings']


@pytest.mark.parametrize('tableless_sqlite', [False, True])
def test_admin_upgrade_rejects_uninitialized_database(
    tmp_path, monkeypatch, tableless_sqlite
):
    database = tmp_path / 'indexcal.sqlite3'
    if tableless_sqlite:
        with sqlite3.connect(database) as db:
            db.execute('PRAGMA user_version = 1')
    else:
        database.touch()
    monkeypatch.setenv('DATA_DIR', str(tmp_path))

    with pytest.raises(RuntimeError, match='uninitialized'):
        admin.upgrade_database()

    with sqlite3.connect(database) as db:
        assert db.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall() == []


def test_upgrade_interrupts_legacy_recalculation_but_restart_does_not(
    app, monkeypatch
):
    company_id = create(app.test_client(), 'upgrade-recalculation')
    with app.app_context(), write_session() as db:
        setting = SettingRevision(
            company_id=company_id,
            analyte='Synthetic',
            metric='stored_numeric',
            value={'factor': 2},
            version=1,
            actor='upgrade-recalculation',
        )
        db.add(setting)
        db.flush()
        job = RecalculationJob(
            setting_id=setting.id,
            actor='upgrade-recalculation',
            status='running',
            items=[
                {
                    'member_id': 1,
                    'identity': {},
                    'status': 'running',
                    'error': None,
                    'derived_id': None,
                },
                {
                    'member_id': 2,
                    'identity': {},
                    'status': 'pending',
                    'error': None,
                    'derived_id': None,
                },
                {
                    'member_id': 3,
                    'identity': {},
                    'status': 'failed',
                    'error': 'preserved failure',
                    'derived_id': None,
                },
            ],
        )
        db.add(job)
        db.flush()
        setting_id, job_id = setting.id, job.id

    config = {
        'DATA_DIR': app.config['DATA_DIR'],
        'SECRET_KEY': 'test-key',
        'TESTING': True,
        'SESSION_COOKIE_SECURE': False,
    }
    app.extensions['indexcal_engine'].dispose()
    restarted = create_app(config)
    with restarted.app_context(), db_session() as db:
        assert db.get(RecalculationJob, job_id).status == 'running'
    restarted.extensions['indexcal_engine'].dispose()

    database = app.config['DATA_DIR'] / 'indexcal.sqlite3'
    with sqlite3.connect(database) as db:
        db.execute('DROP TABLE batch_reflections')
        db.execute('UPDATE indexcal_schema_version SET version=11')
    monkeypatch.setenv('DATA_DIR', str(app.config['DATA_DIR']))
    admin.upgrade_database()

    upgraded = create_app(config)
    with upgraded.app_context(), db_session() as db:
        assert db.get(SettingRevision, setting_id).value == {'factor': 2}
        upgraded_job = db.get(RecalculationJob, job_id)
        assert upgraded_job.status == 'interrupted'
        assert [item['status'] for item in upgraded_job.items] == [
            'interrupted',
            'interrupted',
            'failed',
        ]
        assert all(
            'schema upgrade' in upgraded_job.items[index]['error']
            for index in (0, 1)
        )
        assert upgraded_job.items[2]['error'] == 'preserved failure'
    upgraded.extensions['indexcal_engine'].dispose()
    with sqlite3.connect(database) as db:
        assert db.execute(
            'SELECT name FROM companies WHERE id=?', (company_id,)
        ).fetchone() == ('upgrade-recalculation',)
        assert db.execute(
            'SELECT version FROM indexcal_schema_version'
        ).fetchone() == (12,)


@pytest.mark.parametrize('old_version',[1,2,3,4,5,6])
def test_existing_database_upgrades_without_losing_results(app, old_version):
    client = app.test_client()
    cid = create(client, 'migration-company')
    raw = make_log()
    with legacy_services(app, cid, 'migration-company'):
        bid = services.create_analysis_batch(cid)
        services.upload_analysis(
            cid, None, [{'filename': FILENAME, 'raw': raw}],
            batch_id=bid,
        )
        _, failed_ids = services.upload_analysis(
            cid, None, [{'filename': FILENAME, 'raw': b'invalid'}],
            batch_id=bid, return_items=True,
        )
        with db_session() as db:
            failed_item = db.get(BatchItem, failed_ids[0])
            old_attempt = {
                'raw_url': f'/logs/{failed_item.source_id}/download',
                'detail_url': f'/runs/{failed_item.run_id}',
            }
        services.upload_analysis(
            cid, None, [{
                'filename': FILENAME,
                'raw': raw,
                'retry_item_id': failed_ids[0],
            }],
            batch_id=bid,
        )
        services.publish_blank(
            cid, None, [{'filename': FILENAME, 'raw': raw}]
        )
    path = f'/batches/{bid}/items'
    before = client.get(path).json['rows']
    with app.app_context(), db_session() as db:
        calibration_source = db.scalar(select(CalibrationMember.source_id))
        original_results = dict(db.execute(select(AnalysisRun.id, AnalysisRun.result)).all())
        assert len(db.scalars(select(ExperimentalIndex)).all()) == 2
    app.extensions['indexcal_engine'].dispose()
    with sqlite3.connect(app.config['DATA_DIR'] / 'indexcal.sqlite3') as db:
        drop_post_v8_schema(db)
        for table_name in V7_TABLES:
            db.execute(f'DROP TABLE {table_name}')
        if old_version < 6:
            for table_name in V6_TABLES:
                db.execute(f'DROP TABLE {table_name}')
        if old_version < 5:
            db.execute('DROP TABLE experimental_indices')
        if old_version < 4:
            db.execute('DROP TABLE calibration_scenarios')
        if old_version >= 3:
            db.execute('UPDATE indexcal_schema_version SET version=?', (old_version,))
        else:
        # Recreate the old tables without v3 columns or their constraints.
            memo_column = ', memo TEXT NOT NULL DEFAULT \'\'' if old_version == 2 else ''
            memo_select = ', memo' if old_version == 2 else ''
            db.execute(f'CREATE TABLE legacy_batches (id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL REFERENCES companies(id), created_at VARCHAR(40) NOT NULL{memo_column})')
            db.execute(f'INSERT INTO legacy_batches SELECT id, company_id, created_at{memo_select} FROM batches')
            db.execute('DROP TABLE batches')
            db.execute('ALTER TABLE legacy_batches RENAME TO batches')
            db.execute('''CREATE TABLE legacy_sources (id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL REFERENCES companies(id), filename VARCHAR(255) NOT NULL, serial VARCHAR(120) NOT NULL, channel VARCHAR(120) NOT NULL, raw_bytes BLOB NOT NULL, sha256 VARCHAR(64) NOT NULL, observed_start VARCHAR(40), observed_end VARCHAR(40), concentration FLOAT, profile_id INTEGER REFERENCES profiles(id), created_at VARCHAR(40) NOT NULL)''')
            columns='id,company_id,filename,serial,channel,raw_bytes,sha256,observed_start,observed_end,concentration,profile_id,created_at'
            db.execute(f'INSERT INTO legacy_sources SELECT {columns} FROM source_logs')
            db.execute('DROP TABLE source_logs')
            db.execute('ALTER TABLE legacy_sources RENAME TO source_logs')
            db.execute('UPDATE indexcal_schema_version SET version=?',(old_version,))
    upgraded = create_app(dict(DATA_DIR=app.config['DATA_DIR'], SECRET_KEY='test-key', TESTING=True, SESSION_COOKIE_SECURE=False))
    with upgraded.app_context(), db_session() as db:
        assert db.get(Batch,bid).memo == ''
        assert dict(db.execute(select(AnalysisRun.id, AnalysisRun.result)).all()) == original_results
        derived = db.scalars(select(ExperimentalIndex).order_by(ExperimentalIndex.run_id)).all()
        assert len(derived) == 2
        assert all(row.index_k_adjusted == pytest.approx(1) and row.index_soft_k == pytest.approx(1) for row in derived)
        created = [row.created_at for row in derived]
    reader = upgraded.test_client()
    assert reader.get(path).json['rows'] == before
    assert reader.get(before[0]['raw_url']).data == raw
    assert reader.get(old_attempt['raw_url']).status_code==(200 if old_version >= 3 else 404)
    assert reader.get(old_attempt['detail_url']).status_code==(200 if old_version >= 3 else 404)
    assert reader.get(f'/logs/{calibration_source}/download').data == raw
    with sqlite3.connect(app.config['DATA_DIR'] / 'indexcal.sqlite3') as db:
        assert db.execute('SELECT version FROM indexcal_schema_version').fetchone() == (12,)
        tables = {
            row[0]
            for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        assert V6_TABLES | V7_TABLES <= tables
    upgraded.extensions['indexcal_engine'].dispose()
    restarted = create_app(dict(DATA_DIR=app.config['DATA_DIR'], SECRET_KEY='test-key', TESTING=True, SESSION_COOKIE_SECURE=False))
    with restarted.app_context(), db_session() as db:
        assert [row.created_at for row in db.scalars(select(ExperimentalIndex).order_by(ExperimentalIndex.run_id))] == created


def test_initial_basis_preserves_registered_one_and_company_boundary(app):
    client = app.test_client()
    first = create(client, 'basis-first')
    with legacy_services(app, first, 'basis-first'):
        with write_session() as db:
            db.add_all([
                CalibrationRevision(
                    company_id=first,
                    serial='00000002',
                    channel='CH1',
                    revision=1,
                    alpha=1.2,
                    mode='manual',
                    n=0,
                    sd=None,
                    reason='legacy calibration',
                    producer_version=services.PRODUCER_VERSION,
                    profile_id=None,
                ),
                CalibrationRevision(
                    company_id=first,
                    serial='00000002',
                    channel='CH1',
                    revision=2,
                    alpha=1,
                    mode='manual',
                    n=0,
                    sd=None,
                    reason='legacy calibration',
                    producer_version=services.PRODUCER_VERSION,
                    profile_id=None,
                ),
                CalibrationRevision(
                    company_id=first,
                    serial='00000002',
                    channel='CH2',
                    revision=1,
                    alpha=1.4,
                    mode='manual',
                    n=0,
                    sd=None,
                    reason='legacy calibration',
                    producer_version=services.PRODUCER_VERSION,
                    profile_id=None,
                ),
            ])
    second = create(client, 'basis-second')
    with app.app_context(), db_session() as db:
        initial = get_confirmed_basis(db, first)
        assert initial.comparison_ready
        assert (initial.revision, initial.gamma, initial.soft_lambda, initial.method_version) == (
            1, DEFAULT_GAMMA, DEFAULT_SOFT_LAMBDA, METHOD_VERSION,
        )
    path = app.config['DATA_DIR'] / 'indexcal.sqlite3'
    app.extensions['indexcal_engine'].dispose()
    with sqlite3.connect(path) as db:
        drop_post_v8_schema(db)
        db.execute('UPDATE indexcal_schema_version SET version=8')
    ids = None
    for _ in range(2):
        restarted = create_app(app.config)
        with restarted.app_context(), db_session() as db:
            a, b = (get_confirmed_basis(db, cid) for cid in (first, second))
            assert not a.comparison_ready and not b.comparison_ready
            assert a.calibration_for('00000002', 'CH1').alpha == 1
            assert a.calibration_for('00000002', 'CH1').revision == 2
            assert a.calibration_for('00000002', 'CH2').alpha == 1.4
            assert a.calibration_for('00000002', 'CH3') is None
            assert b.calibration_for('00000002', 'CH1') is None
            pair = (a.basis_id, b.basis_id)
            assert pair[0] != pair[1]
            assert ids is None or ids == pair
            ids = pair
        restarted.extensions['indexcal_engine'].dispose()
    with sqlite3.connect(path) as db:
        db.execute('PRAGMA foreign_keys = ON')
        for column in ('confirmed_basis_id', 'candidate_basis_id'):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(f'UPDATE company_basis_states SET {column}=? WHERE company_id=?', (ids[1], first))
        with pytest.raises(sqlite3.IntegrityError):
            db.execute('UPDATE company_basis_states SET comparison_ready=2')
        with pytest.raises(sqlite3.IntegrityError):
            db.execute('UPDATE basis_revisions SET revision=1.5')
        db.execute('PRAGMA ignore_check_constraints = ON')
        db.execute('UPDATE company_basis_states SET comparison_ready=2 WHERE company_id=?', (first,))
        db.execute('UPDATE basis_revisions SET revision=1.5 WHERE id=?', (ids[1],))
    restarted = create_app(app.config)
    with restarted.app_context(), db_session() as db:
        with pytest.raises(RuntimeError, match='readiness is invalid'):
            get_confirmed_basis(db, first)
        with pytest.raises(RuntimeError, match='revision number is invalid'):
            get_confirmed_basis(db, second)
    restarted.extensions['indexcal_engine'].dispose()


def test_invalid_calibration_rolls_back_basis_upgrade(app):
    client = app.test_client()
    create(client, 'first-valid-company')
    invalid = create(client, 'invalid-calibration-company')
    with legacy_services(app, invalid, 'invalid-calibration-company'):
        services.publish_manual(
            invalid, None, '00000002', 'CH1', 1.1
        )
    path = app.config['DATA_DIR'] / 'indexcal.sqlite3'
    app.extensions['indexcal_engine'].dispose()
    with sqlite3.connect(path) as db:
        drop_post_v8_schema(db)
        db.execute('UPDATE indexcal_schema_version SET version=8')
        db.execute('UPDATE calibration_revisions SET alpha=1e999 WHERE company_id=?', (invalid,))
    with pytest.raises(RuntimeError, match='invalid alpha'):
        create_app(app.config)
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT version FROM indexcal_schema_version').fetchone() == (8,)
        assert db.execute("SELECT count(*) FROM sqlite_master WHERE name IN ('basis_revisions', 'company_basis_states')").fetchone() == (0,)
        assert db.execute('SELECT count(*) FROM companies').fetchone() == (2,)
