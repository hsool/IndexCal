import csv
import hashlib
import io
import json
import os
import re
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pytest
from openpyxl import load_workbook
from indexcal.db import db_session, write_session
from indexcal.models import AnalysisRun, BatchItem, Batch, CalibrationMember, SourceLog, ExperimentalIndex
from sqlalchemy import select

from indexcal import create_app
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


def test_experimental_comparison_is_read_only_and_respects_visibility(app):
    owner, visitor = app.test_client(), app.test_client()
    cid, other = create(owner, 'experimental'), create(visitor, 'other-experimental')
    raw = make_log()
    response = post(owner, f'/companies/{cid}/analysis', {
        'files': (io.BytesIO(raw), FILENAME), 'concentration_0': '1', 'alpha_mode': 'off',
    })
    assert response.status_code == 302
    batch_id = int(response.location.rsplit('/', 1)[-1])
    original = owner.get(f'/exports?batch_id={batch_id}').data
    run_id = int(next(csv.DictReader(io.StringIO(original.decode('utf-8-sig'))))['run_id'])

    def preview(client, company=cid, **params):
        return client.post(f'/companies/{company}/index-comparison',
                           json={'run_ids': [run_id], **params},
                           headers={'X-CSRFToken': token(client)})

    response = preview(visitor)
    assert response.status_code == 200
    result = response.json
    assert result['gamma'] == 0.86 and result['soft_lambda'] == 1
    row = result['results'][0]
    assert row['error'] is None and row['concentration'] == 1
    for metric in ('index_original', 'index_k_adjusted', 'index_soft_k', 'index_t50'):
        assert row[metric] == pytest.approx(1)
    assert row['soft_min_r2'] > 0.99
    exported = next(csv.DictReader(io.StringIO(original.decode('utf-8-sig'))))
    assert float(exported['index_k_adjusted']) == pytest.approx(row['index_k_adjusted'])
    assert float(exported['index_soft_k']) == pytest.approx(row['index_soft_k'])
    assert float(exported['experimental_gamma']) == 0.86
    assert float(exported['experimental_soft_lambda']) == 1
    assert exported['experimental_method_version'] == result['method_version']
    assert float(exported['index_auc']) == pytest.approx(1)
    raw_export = next(csv.DictReader(io.StringIO(owner.get(f'/exports?batch_id={batch_id}&view=raw').data.decode('utf-8-sig'))))
    for key in ('index_k_adjusted', 'index_soft_k', 'experimental_method_version'):
        assert raw_export[key] == exported[key]
    assert preview(visitor, gamma=0, soft_lambda=0).status_code == 200
    assert preview(visitor, gamma=1.1).status_code == 400
    assert preview(visitor, gamma=True).status_code == 400
    assert preview(visitor, soft_lambda='nan').status_code == 400
    assert preview(visitor, run_ids=[run_id, run_id]).status_code == 400
    assert preview(visitor, company=other).status_code == 400
    assert owner.get(f'/exports?batch_id={batch_id}').data == original
    assert visitor.post(f'/companies/{cid}/index-comparison', json={'run_ids': [run_id]}).status_code == 400

    assert post(owner, f'/batches/{batch_id}/visibility', {'visibility': 'hidden'}).status_code in (200, 302)
    assert preview(visitor).status_code == 400
    assert preview(owner).status_code == 200
    assert post(owner, f'/batches/{batch_id}/visibility', {'visibility': 'deleted'}).status_code in (200, 302)
    assert preview(owner).status_code == 400


def test_missing_experimental_record_backfilled_on_restart_without_mutating_base(app):
    client = app.test_client()
    cid = create(client, 'missing-experimental')
    response = post(client, f'/companies/{cid}/analysis', {'files': (io.BytesIO(make_log()), FILENAME)})
    batch_id = int(response.location.rsplit('/', 1)[-1])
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
    response = post(a, f'/companies/{aid}/analysis', {'files': [(io.BytesIO(raw), FILENAME), (io.BytesIO(b'bad'), 'bad.csv')], 'concentration_0': '0'})
    assert response.status_code == 302
    batch_id = int(response.location.rsplit('/', 1)[-1])
    batch = a.get(response.location)
    assert batch.status_code == 200
    assert b.get(response.location).status_code == 200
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
    assert post(a, f'/companies/{aid}/calibrations', {'kind':'manual','serial':'00000002','channel':'CH1','alpha':'1.025'}).status_code == 302
    calibration = a.get(f'/companies/{aid}/calibrations')
    assert calibration.location.endswith(f'/validation?company_id={aid}#channel-calibrations')
    assert a.get(calibration.location).status_code == 200
    result = post(a, f'/runs/{rid}/reanalyze', {'alpha_mode':'latest'})
    assert result.status_code == 302
    new_id = int(result.location.rsplit('/',1)[-1])
    new_row = next(csv.DictReader(io.StringIO(a.get(f'/exports?run_id={new_id}').data.decode('utf-8-sig'))))
    old_row = next(csv.DictReader(io.StringIO(a.get(f'/exports?run_id={rid}').data.decode('utf-8-sig'))))
    assert float(old_row['alpha']) == 1
    assert float(new_row['alpha']) == 1.025
    assert int(new_row['parent_id']) == rid
    assert a.get(f'/companies/{aid}/comparison').status_code == 200
    assert post(a, f'/companies/{aid}/lock').status_code == 302
    assert post(a, f'/logs/{sid}/concentration', {'concentration':'1', 'run_id':rid}).status_code == 403


def test_chunked_batch_receipts_retry_and_selected_export(app):
    a, b = app.test_client(), app.test_client()
    aid, bid = create(a, 'batch-company'), create(b, 'other-company')
    created = post(a, f'/companies/{aid}/batches')
    assert created.status_code == 201
    batch_id = created.json['batch_id']
    path = f'/batches/{batch_id}/items'
    assert b.get(path).json['rows'] == []
    assert post(b, path, {'files': (io.BytesIO(make_log()), FILENAME)}).status_code == 403
    first = post(a, path, {'files': [(io.BytesIO(make_log()), FILENAME), (io.BytesIO(b'bad'), 'bad.csv')], 'concentration_0':'0'})
    assert first.status_code == 200
    ids = first.json['item_ids']
    assert len(ids) == 2
    assert [r['status'] for r in first.json['rows']] == ['succeeded','failed']
    assert first.json['rows'][0]['index_t50'] == pytest.approx(1)
    assert first.json['rows'][0]['repair_count'] == 1
    assert first.json['rows'][0]['concentration'] == 0
    assert 'curves' not in first.json['rows'][0]
    second = post(a, path, {'files': (io.BytesIO(make_log()), FILENAME), 'concentration_0':'1'})
    assert second.status_code == 200 and len(second.json['rows']) == 3
    retry = post(a, path, {'files': (io.BytesIO(make_log()), FILENAME), 'retry_item_id_0':str(ids[1]), 'concentration_0':'2'})
    assert retry.status_code == 200 and retry.json['item_ids'] == [ids[1]]
    assert len(retry.json['rows']) == 3 and all(r['status']=='succeeded' for r in retry.json['rows'])
    assert retry.json['rows'][0] == first.json['rows'][0]
    result = post(b, '/exports', {'company_id':str(aid), 'format':'csv','item_ids':[str(ids[1])]})
    assert result.status_code == 200
    exported = list(csv.DictReader(io.StringIO(result.data.decode('utf-8-sig'))))
    assert len(exported) == 1 and float(exported[0]['concentration_pg_ml']) == 2
    invalid = post(a, path, {'files':(io.BytesIO(make_log()), FILENAME),'retry_item_id_0':str(ids[0])})
    assert invalid.status_code == 400
    with app.app_context(), db_session() as db:
        assert len(db.scalars(select(BatchItem).where(BatchItem.batch_id==batch_id)).all()) == 3
        assert all(run.profile_id is None for run in db.scalars(select(AnalysisRun)).all())


def test_source_only_failure_preserves_concentration_for_reload(app):
    client=app.test_client()
    cid=create(client,'source-failure')
    batch_id=post(client,f'/companies/{cid}/batches').json['batch_id']
    path=f'/batches/{batch_id}/items'
    result=post(client,path,{'files':(io.BytesIO(make_log()),FILENAME),'concentration_0':'0.5','alpha_mode_0':'history','revision_id_0':'999'})
    row=result.json['rows'][0]
    assert row['status']=='failed' and row['run_id'] is None and row['source_id'] is not None
    assert row['concentration']==0.5 and row['alpha_mode'] is None
    assert client.get(path).json['rows'][0]==row


def test_batch_memo_and_timezone_display(app):
    a, b = app.test_client(), app.test_client()
    cid = create(a, 'memo-company')
    create(b, 'other-memo-company')
    created = post(a, f'/companies/{cid}/batches', {'memo_json': json.dumps('실험 특이사항\n<literal>')})
    bid = created.json['batch_id']
    assert created.json['memo'] == '실험 특이사항\n<literal>'
    assert re.fullmatch(r'\d{4}-\d{2}-\d{2} \d{2}:\d{2}', created.json['display_time'])
    url = f'/batches/{bid}'
    assert b'&lt;literal&gt;' in b.get(url+'/notebook?view=summary').data
    assert post(b, url+'/memo', {'memo':'no'}).status_code == 403
    assert a.post(url+'/memo', data={'memo':'csrf'}).status_code == 400
    assert post(a, url+'/memo', {'memo':'x'*8003}).status_code == 400
    memo = 'changed\n2차 실험 메모'
    assert post(a, url+'/memo', {'memo':memo}).json['memo'] == memo
    assert b.get(url+'/notebook').json['memo'] == memo
    result = post(a, url+'/items', {'files':(io.BytesIO(make_log()), FILENAME)})
    assert result.json['rows'][0]['measurement_time'] == '2026-12-08 17:00'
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
    assert post(a,url+'/memo',{'memo':'=1+1'}).status_code==200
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
    public = post(owner,f'/companies/{cid}/batches',{'memo_json':json.dumps('public memo')}).json['batch_id']
    hidden = post(owner,f'/companies/{cid}/batches',{'memo_json':json.dumps('hidden memo')}).json['batch_id']
    path = f'/batches/{hidden}'
    public_row = post(owner,f'/batches/{public}/items',{'files':(io.BytesIO(make_log()),FILENAME)}).json['rows'][0]
    hidden_filename = 'LOG_9999_CH8_20261208_170000.csv'
    hidden_row = post(owner,path+'/items',{'files':(io.BytesIO(make_log()),hidden_filename)}).json['rows'][0]
    # A retry retains the original failed source and run under the same batch.
    failed = post(owner,path+'/items',{'files':(io.BytesIO(b'invalid'),hidden_filename)}).json['rows'][-1]
    assert failed['status']=='failed'
    post(owner,path+'/items',{'files':(io.BytesIO(make_log()),hidden_filename),'retry_item_id_0':str(failed['item_id'])})
    reanalysis=post(owner,f"/runs/{hidden_row['run_id']}/reanalyze",{'alpha_mode':'previous'})
    assert reanalysis.status_code==302
    private_urls=[path,path+'/items',hidden_row['detail_url'],hidden_row['raw_url'],failed['detail_url'],failed['raw_url'],reanalysis.location,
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
    bid=post(client,f'/companies/{cid}/batches',{'memo_json':json.dumps('before')}).json['batch_id']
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


def test_scenario_routes_preview_save_and_visibility(app):
    owner, reader = app.test_client(), app.test_client()
    cid = create(owner, 'scenario-company')
    other = create(reader, 'scenario-reader')
    bid = post(owner,f'/companies/{cid}/batches').json['batch_id']
    path=f'/batches/{bid}/items'
    original = post(owner,path,{'files':(io.BytesIO(make_log()),FILENAME),'alpha_mode_0':'manual','alpha_0':'1.025','concentration_0':'0'}).json['rows'][0]
    assert original['uncorrected_t50'] == pytest.approx(1)
    assert original['uncorrected_auc'] == pytest.approx(1)
    before = owner.get(f'/exports?run_id={original["run_id"]}').data
    url=f'/companies/{cid}/scenarios'
    payload={'name':'미보정 확인','mode':'manual','run_ids':[original['run_id']],'alpha':1.0}
    assert owner.post(url,json=payload).status_code == 400
    preview=reader.post(url,json=payload,headers={'X-CSRFToken':token(reader)})
    assert preview.status_code == 200 and preview.json['id'] is None
    assert preview.json['results'][0]['index_t50'] == pytest.approx(original['uncorrected_t50'])
    assert reader.post(url,json={**payload,'save':True},headers={'X-CSRFToken':token(reader)}).status_code == 403
    assert reader.get(url).json['scenarios'] == []
    saved=owner.post(url,json={**payload,'save':True},headers={'X-CSRFToken':token(owner)})
    assert saved.status_code == 201
    scenario_id=saved.json['id']
    detail=f'{url}/{scenario_id}'
    assert reader.get(detail).json == saved.json
    assert reader.get(url).json['scenarios'][0]['id']==scenario_id
    assert reader.get(f'/companies/{other}/scenarios/{scenario_id}').status_code==404
    assert owner.get(f'/exports?run_id={original["run_id"]}').data == before
    assert owner.get(path).json['rows'][0] == original
    post(owner,f'/batches/{bid}/visibility',{'visibility':'hidden'})
    assert reader.get(detail).status_code==404 and reader.get(url).json['scenarios']==[]
    assert owner.get(detail).json==saved.json
    post(owner,f'/batches/{bid}/visibility',{'visibility':'deleted'})
    assert owner.get(detail).status_code==404 and owner.get(url).json['scenarios']==[]


def test_scenario_actual_samples_match_full_analysis(app):
    sample_dir = os.getenv('INDEXCAL_SAMPLE_DIR')
    if not sample_dir:
        pytest.skip('Set INDEXCAL_SAMPLE_DIR to approved local fixtures')
    logs = sorted(Path(sample_dir).glob('LOG_*.csv'))
    assert len(logs)==4
    client=app.test_client()
    cid=create(client,'sample-scenarios')
    bid=post(client,f'/companies/{cid}/batches').json['batch_id']
    batch=post(client,f'/batches/{bid}/items',{'files':[(io.BytesIO(path.read_bytes()),path.name) for path in logs]}).json
    ids=[row['run_id'] for row in batch['rows']]
    url=f'/companies/{cid}/scenarios'
    for alpha in (1, 1.025, .975):
        preview=client.post(url,json={'name':f'alpha {alpha}','mode':'manual','alpha':alpha,'run_ids':ids},headers={'X-CSRFToken':token(client)})
        assert preview.status_code==200
        for path,row in zip(logs,preview.json['results'],strict=True):
            expected=analyze(parse_log(path.name,path.read_bytes()),alpha=alpha,calibrated=True)
            assert row['filename']==path.name
            for key in ('index_original','index_t50','index_auc'):
                assert row[key]==pytest.approx(expected[key],rel=1e-12)


def test_default_off_ignores_registered_calibration_and_preserves_history(app):
    client=app.test_client()
    cid=create(client,'off-default')
    assert post(client,f'/companies/{cid}/calibrations',{'kind':'manual','serial':'00000002','channel':'CH1','alpha':'1.2'}).status_code==302
    bid=post(client,f'/companies/{cid}/batches').json['batch_id']
    path=f'/batches/{bid}/items'
    default=post(client,path,{'files':(io.BytesIO(make_log()),FILENAME)}).json['rows'][0]
    assert default['alpha']==1 and default['alpha_mode']=='off' and default['revision_id'] is None
    assert 'CALIBRATION_MISSING' not in default['warnings']
    latest=post(client,path,{'files':(io.BytesIO(make_log()),FILENAME),'alpha_mode_0':'latest'}).json['rows'][-1]
    assert latest['alpha']==1.2 and latest['revision_id'] is not None
    old=client.get(f'/exports?run_id={latest["run_id"]}').data
    assert '표시 α 1 · 저장 α 1.2'.encode() in client.get(latest['detail_url']).data
    assert '표시 α 1.2 · 저장 α 1.2'.encode() in client.get(latest['detail_url']+'?view=stored').data
    raw=next(csv.DictReader(io.StringIO(client.get(f'/exports?run_id={latest["run_id"]}&view=raw').data.decode('utf-8-sig'))))
    assert float(raw['alpha'])==1 and float(raw['stored_alpha'])==1.2
    assert float(raw['index_t50'])==pytest.approx(latest['uncorrected_t50'])
    assert float(raw['net_delta_t50'])==float(raw['raw_delta_t50'])
    assert client.get(f'/exports?run_id={latest["run_id"]}').data==old
    result=post(client,f'/runs/{latest["run_id"]}/reanalyze')
    assert result.status_code==302
    new_id=int(result.location.rsplit('/',1)[-1])
    previous=post(client,f'/runs/{new_id}/reanalyze',{'alpha_mode':'previous'})
    with app.app_context(),db_session() as db:
        assert db.get(AnalysisRun,new_id).alpha_mode=='off'
        continued=db.get(AnalysisRun,int(previous.location.rsplit('/',1)[-1]))
        assert continued.alpha==1 and continued.result['calibration_enabled'] is False
        assert 'CALIBRATION_MISSING' not in continued.result['warnings']


@pytest.mark.parametrize('old_version',[1,2,3,4,5,6])
def test_existing_database_upgrades_without_losing_results(app, old_version):
    client = app.test_client()
    cid = create(client, 'migration-company')
    bid = post(client, f'/companies/{cid}/batches').json['batch_id']
    path = f'/batches/{bid}/items'
    raw = make_log()
    post(client,path,{'files':(io.BytesIO(raw),FILENAME)})
    old_attempt = post(client,path,{'files':(io.BytesIO(b'invalid'),FILENAME)}).json['rows'][-1]
    before = post(client,path,{'files':(io.BytesIO(raw),FILENAME),'retry_item_id_0':str(old_attempt['item_id'])}).json['rows']
    assert post(client,f'/companies/{cid}/calibrations',{'kind':'blank','files':(io.BytesIO(raw),FILENAME)}).status_code==302
    with app.app_context(), db_session() as db:
        calibration_source = db.scalar(select(CalibrationMember.source_id))
        original_results = dict(db.execute(select(AnalysisRun.id, AnalysisRun.result)).all())
        assert len(db.scalars(select(ExperimentalIndex)).all()) == 2
    app.extensions['indexcal_engine'].dispose()
    with sqlite3.connect(app.config['DATA_DIR'] / 'indexcal.sqlite3') as db:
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
        assert db.execute('SELECT version FROM indexcal_schema_version').fetchone() == (8,)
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
