from __future__ import annotations

import csv
import io
import json

from flask import Blueprint, abort, jsonify, request, send_file
from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell

from .auth import can_operate, lock_operator, unlock_operator
from .db import db_session
from .exports import excel_memo, safe_text
from .notebook import _identifier
from .recalculation import get_recalculation
from .validation import load_comparison

bp = Blueprint('validation_web', __name__)


def _scope():
    company_id = request.args.get('company_id')
    if company_id in (None, ''):
        return None
    try:
        company_id = int(company_id)
    except (ValueError, TypeError):
        raise ValueError('invalid company ID') from None
    if not 0 < company_id <= (1 << 63) - 1:
        raise ValueError('invalid company ID')
    return company_id


def _analyte(required=True):
    value = request.args.get('analyte')
    return _identifier(value, 'analyte') if required or value else None


def _json():
    try:
        payload = request.get_json(silent=True)
    except RecursionError:
        raise ValueError('JSON nesting is too deep') from None
    if not isinstance(payload, dict):
        raise ValueError('request requires a JSON object')
    return payload


@bp.errorhandler(ValueError)
def invalid_request(error):
    return jsonify(error=str(error)), 400


@bp.after_request
def no_cache(response):
    response.headers['Cache-Control'] = 'no-store'
    return response


@bp.get('/validation/records/<int:record_id>')
def record(record_id):
    with db_session() as db:
        result = load_comparison(db, _scope(), _analyte(), record_id)
        if result is None:
            abort(404)
        return jsonify(result)


def _comparison_rows(record):
    payload = record['payload']
    members = {member['id']: member for member in payload['members']}
    common = set(payload['common_ids'])
    range_ids = set(payload.get('range_ids', payload['member_ids']))
    range_common = set(payload.get('range_common_ids', payload['common_ids']))
    candidates = [('baseline', payload['baseline']), *[(f'candidate {i}', candidate)
                  for i, candidate in enumerate(payload['candidates'], 1)]]
    for label, candidate in candidates:
        for result in candidate['results']:
            member = members[result['member_id']]
            yield {
                'comparison_id': record['id'], 'actor': record['actor'], 'created_at': record['created_at'],
                'name': payload['name'], 'metric': payload['metric'], 'candidate': label,
                'setting_id': candidate.get('setting_id'), 'setting_version': candidate.get('version'),
                'setting': json.dumps(candidate['value'], ensure_ascii=False, sort_keys=True),
                'member_id': result['member_id'], 'company_id': member.get('company_id'),
                'analyte': member.get('analyte'),
                'batch_id': member.get('batch_id'), 'source_id': member.get('source_id'),
                'run_id': member.get('run_id'), 'copy_id': member.get('copy_id'),
                'filename': member.get('filename'), 'sha256': member.get('sha256'),
                'concentration': member.get('concentration'), 'unit': member.get('unit'),
                'registered_at': member.get('registered_at'), 'input_version': member.get('version'),
                'value': result['value'], 'error': result['error'], 'common_valid': result['member_id'] in common,
                'concentration_range': json.dumps(payload.get('concentration_range'), ensure_ascii=False, sort_keys=True),
                'in_range': result['member_id'] in range_ids,
                'range_common_valid': result['member_id'] in range_common,
                'details': json.dumps(result['details'], ensure_ascii=False, sort_keys=True),
                'member_provenance': json.dumps(member, ensure_ascii=False, sort_keys=True),
            }


@bp.get('/validation/records/<int:record_id>/export')
def export_record(record_id):
    fmt = request.args.get('format', 'csv')
    if fmt not in ('csv', 'xlsx'):
        raise ValueError('unsupported export format')
    with db_session() as db:
        result = load_comparison(db, _scope(), _analyte(), record_id)
        if result is None:
            abort(404)
        rows = list(_comparison_rows(result))
        if not rows:
            raise ValueError('comparison has no rows')
        columns = list(rows[0])
        if fmt == 'csv':
            buffer = io.StringIO(newline='')
            writer = csv.writer(buffer)
            writer.writerow(columns)
            for row in rows:
                writer.writerow([safe_text(row[key]) for key in columns])
            return send_file(io.BytesIO(buffer.getvalue().encode('utf-8-sig')), mimetype='text/csv',
                             download_name=f'comparison-{record_id}.csv', as_attachment=True)
        wb = Workbook(write_only=True)
        sheet = wb.create_sheet('Comparison')
        sheet.append(columns)
        for row in rows:
            sheet.append([safe_text(excel_memo(row[key])) if not isinstance(row[key], str) or len(row[key]) <= 30000
                          else 'See Snapshot JSON worksheet' for key in columns])
        provenance = wb.create_sheet('Snapshot JSON')
        provenance.append(['Part', 'Snapshot JSON (concatenate in order)'])
        snapshot = json.dumps(result, ensure_ascii=True, sort_keys=True)
        for i in range(0, len(snapshot), 30000):
            cell = WriteOnlyCell(provenance, value=snapshot[i:i + 30000])
            cell.data_type = 's'
            provenance.append([i // 30000 + 1, cell])
        buffer = io.BytesIO()
        wb.save(buffer)
        buffer.seek(0)
        return send_file(buffer, mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                         download_name=f'comparison-{record_id}.xlsx', as_attachment=True)


@bp.get('/validation/jobs/<int:job_id>')
def job(job_id):
    with db_session() as db:
        result = get_recalculation(db, _scope(), _analyte(), job_id)
        if result is None:
            abort(404)
        return jsonify(result)


@bp.post('/operator/unlock')
def operator_unlock():
    payload = _json()
    if not unlock_operator(payload.get('password', '')):
        abort(403)
    return jsonify(operator=True)


@bp.get('/operator/status')
def operator_status():
    with db_session() as db:
        return jsonify(operator=can_operate(db))


@bp.post('/operator/lock')
def operator_lock():
    lock_operator()
    return jsonify(operator=False)
