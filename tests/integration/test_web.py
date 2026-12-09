import csv
import hashlib
import io
import re
from datetime import datetime, timedelta

import numpy as np
import pytest
from openpyxl import load_workbook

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
    return int(response.location.rsplit('/', 1)[-1])


def test_company_access_raw_batch_exports_and_history(app):
    a, b = app.test_client(), app.test_client()
    aid, bid = create(a, 'a-company'), create(b, 'b-company')
    assert b.get(f'/companies/{aid}').status_code == 200
    assert post(b, f'/companies/{aid}/profiles', {'name': 'blocked'}).status_code == 403
    assert a.post(f'/companies/{aid}/profiles', data={'name': 'csrf blocked'}).status_code == 400
    assert post(a, f'/companies/{aid}/profiles', {'name': 'tester'}).status_code == 302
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
