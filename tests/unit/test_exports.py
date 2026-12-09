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
