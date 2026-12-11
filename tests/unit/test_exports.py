import csv
import io
import json

from openpyxl import load_workbook
from indexcal.exports import export


def test_large_repair_history_is_not_truncated():
    repairs = [{'row': i+2, 'original': '2026-12-08T08:00:00', 'corrected': '2026-12-08T17:00:00', 'offset_seconds': 32400, 'reason': 'isolated 9-hour timestamp offset'} for i in range(500)]
    row = {'run_id':1, 'source_id':2, 'filename':'LOG_1_CH1_20261208_170000.csv', 'timestamp_repair_count':len(repairs), 'timestamp_repairs':json.dumps(repairs), 'profile':'=unsafe-text', 'index_t50':1.0}
    assert len(row['timestamp_repairs']) > 32767
    csv_data, _ = export([row], 'csv')
    csv_row = next(csv.DictReader(io.StringIO(csv_data.decode('utf-8-sig'))))
    assert json.loads(csv_row['timestamp_repairs']) == repairs
    data, _ = export([row], 'xlsx')
    wb = load_workbook(io.BytesIO(data), read_only=True)
    result = list(wb['Results'].values)
    assert dict(zip(*result))['timestamp_repair_count'] == len(repairs)
    assert dict(zip(*result))['profile'] == "'=unsafe-text"
    details = list(wb['Timestamp Repairs'].values)
    assert len(details) == 501
    assert dict(zip(details[0], details[-1]))['row'] == 501
    assert dict(zip(details[0], details[-1]))['offset_seconds'] == 32400
    wb.close()


def test_large_derived_provenance_is_row_keyed_and_lossless_in_xlsx():
    provenance = json.dumps(
        {'setting': {'gamma': .25}, 'details': {'trace': '계산-출처-' * 7000}},
        ensure_ascii=False,
        separators=(',', ':'),
    )
    row = {
        'run_id': 17,
        'source_id': 2,
        'filename': 'LOG_1_CH1_20261208_170000.csv',
        'timestamp_repairs': '[]',
        'derived_setting_id': 23,
        'derived_metric': 'index_k_adjusted',
        'derived_details': provenance,
    }
    assert len(provenance) > 32767

    csv_data, _ = export([row], 'csv', include_derived=True)
    csv_row = next(csv.DictReader(io.StringIO(csv_data.decode('utf-8-sig'))))
    assert csv_row['derived_details'] == provenance

    data, _ = export([row], 'xlsx', include_derived=True)
    wb = load_workbook(io.BytesIO(data), read_only=True)
    columns, values = list(wb['Results'].values)
    result = dict(zip(columns, values))
    assert result['derived_details'] == (
        'See Derived Provenance worksheet: Results!2 (run_id=17, setting_id=23)'
    )
    chunks = list(wb['Derived Provenance'].iter_rows())[1:]
    assert all(chunk[5].data_type == 's' for chunk in chunks)
    assert {(chunk[0].value, chunk[1].value, chunk[2].value, chunk[3].value)
            for chunk in chunks} == {('Results', 2, 17, 23)}
    assert ''.join(chunk[5].value for chunk in sorted(chunks, key=lambda chunk: chunk[4].value)) == provenance
    wb.close()
