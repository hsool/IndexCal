import csv
import hashlib
import io
import re
import sqlite3
from datetime import datetime, timedelta

import numpy as np
import pytest
from openpyxl import load_workbook
from indexcal.db import db_session
from indexcal.models import AnalysisRun, BatchItem, Batch
from sqlalchemy import select

from indexcal import create_app


FILENAME = 'LOG_00000002_CH1_20261208_170000.csv'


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
    assert b.get(f'/logs/{sid}/download').data == raw
    workbook = load_workbook(io.BytesIO(a.get(f'/exports?batch_id={batch_id}&format=xlsx').data), read_only=True)
    values = list(workbook.active.values)
    assert len(values) == 3
    data = dict(zip(values[0], values[1]))
    assert isinstance(data['index_t50'], (int, float))
    assert post(b, f'/runs/{rid}/reanalyze', {'alpha_mode': 'latest'}).status_code == 403
    assert post(a, f'/companies/{aid}/calibrations', {'kind':'manual','serial':'00000002','channel':'CH1','alpha':'1.025'}).status_code == 302
    assert a.get(f'/companies/{aid}/calibrations').status_code == 200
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
    created = post(a, f'/companies/{cid}/batches', {'memo': '실험 특이사항\n<literal>'})
    bid = created.json['batch_id']
    assert created.json['memo'] == '실험 특이사항\n<literal>'
    assert re.fullmatch(r'\d{4}-\d{2}-\d{2} \d{2}:\d{2}', created.json['display_time'])
    url = f'/batches/{bid}'
    assert b'&lt;literal&gt;' in b.get(url).data
    assert post(b, url+'/memo', {'memo':'no'}).status_code == 403
    assert a.post(url+'/memo', data={'memo':'csrf'}).status_code == 400
    assert post(a, url+'/memo', {'memo':'x'*4001}).status_code == 400
    assert post(a, url+'/memo', {'memo':'changed'}).json['memo'] == 'changed'
    assert b'changed' in b.get(url).data
    result = post(a, url+'/items', {'files':(io.BytesIO(make_log()), FILENAME)})
    assert result.json['rows'][0]['measurement_time'] == '2026-12-08 17:00'


def test_existing_v1_database_upgrades_without_losing_results(app):
    client = app.test_client()
    cid = create(client, 'migration-company')
    bid = post(client, f'/companies/{cid}/batches').json['batch_id']
    path = f'/batches/{bid}/items'
    raw = make_log()
    before = post(client,path,{'files':(io.BytesIO(raw),FILENAME)}).json['rows']
    app.extensions['indexcal_engine'].dispose()
    with sqlite3.connect(app.config['DATA_DIR'] / 'indexcal.sqlite3') as db:
        db.execute('ALTER TABLE batches DROP COLUMN memo')
        db.execute('UPDATE indexcal_schema_version SET version=1')
    upgraded = create_app(dict(DATA_DIR=app.config['DATA_DIR'], SECRET_KEY='test-key', TESTING=True, SESSION_COOKIE_SECURE=False))
    with upgraded.app_context(), db_session() as db:
        assert db.get(Batch,bid).memo == ''
    reader = upgraded.test_client()
    assert reader.get(path).json['rows'] == before
    assert reader.get(before[0]['raw_url']).data == raw
    with sqlite3.connect(app.config['DATA_DIR'] / 'indexcal.sqlite3') as db:
        assert db.execute('SELECT version FROM indexcal_schema_version').fetchone() == (2,)
