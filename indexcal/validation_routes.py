from __future__ import annotations

import csv
import io
import json
import re
from collections import OrderedDict, deque
from threading import Lock
from time import monotonic

from flask import Blueprint, abort, jsonify, render_template, request, send_file
from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from sqlalchemy import func, literal, select

from .auth import can_operate, can_write, current_company_grant, lock_operator, unlock_operator
from .db import db_session
from .exports import excel_memo, safe_text
from .models import AnalysisRun, Batch, Company, ComparisonRecord, NotebookRevision, SharedCopy, SourceLog
from .notebook import _identifier
from .shared_records import shared_visible_predicate
from .validation import (build_comparison, confirm_setting, list_comparisons, load_comparison,
                         save_comparison, settings_history)
from .recalculation import (get_recalculation, list_recalculations, retry_recalculation,
                            start_recalculation)

bp = Blueprint('validation_web', __name__)
_preview_attempts = OrderedDict()
_preview_lock = Lock()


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


@bp.get('/validation')
def page():
    company_id = _scope()
    if company_id is None:
        return render_template('validation.html', active_tab='shared_validation')
    with db_session() as db:
        company = db.get(Company, company_id)
        if company is None:
            abort(404)
        companies = db.scalars(select(Company).order_by(Company.name)).all()
        return render_template('validation.html', active_tab='validation', company=company,
                               companies=companies, writable=can_write(db, company_id))


def _company_members(db, company_id, analyte):
    if db.get(Company, company_id) is None:
        abort(404)
    states = ('public', 'hidden') if can_write(db, company_id) else ('public',)
    latest = (select(NotebookRevision.batch_id, func.max(NotebookRevision.id).label('revision_id'))
              .group_by(NotebookRevision.batch_id).subquery())
    categories = (select(NotebookRevision.analyte).join(latest, latest.c.revision_id == NotebookRevision.id)
                  .join(Batch, Batch.id == NotebookRevision.batch_id)
                  .where(Batch.company_id == company_id, Batch.visibility.in_(states),
                         NotebookRevision.analyte.is_not(None)).distinct().order_by(NotebookRevision.analyte))
    analytes = list(db.scalars(categories))
    if analyte is None:
        return analytes, []
    query = (select(AnalysisRun.id, AnalysisRun.company_id,
                    SourceLog.id.label('source_id'), AnalysisRun.id.label('run_id'),
                    literal(None).label('copy_id'), Batch.id.label('batch_id'),
                    Company.name.label('company_name'), SourceLog.filename, SourceLog.serial,
                    SourceLog.channel, SourceLog.sha256, AnalysisRun.concentration,
                    AnalysisRun.version, AnalysisRun.revision_id,
                    AnalysisRun.created_at, AnalysisRun.created_at.label('registered_at'),
                    NotebookRevision.record['sample'].as_string().label('sample'))
             .select_from(AnalysisRun)
             .join(SourceLog, SourceLog.id == AnalysisRun.source_id)
             .join(Batch, Batch.id == SourceLog.batch_id)
             .join(Company, Company.id == Batch.company_id)
             .join(latest, latest.c.batch_id == Batch.id)
             .join(NotebookRevision, NotebookRevision.id == latest.c.revision_id)
             .where(AnalysisRun.company_id == company_id, SourceLog.company_id == company_id,
                    Batch.company_id == company_id, Batch.visibility.in_(states),
                    NotebookRevision.analyte == analyte, AnalysisRun.status == 'succeeded')
             .order_by(Batch.id.desc(), AnalysisRun.id.desc()))
    return analytes, [dict(row, analyte=analyte, unit='pg/mL')
                      for row in db.execute(query).mappings()]


def _shared_members(db, analyte):
    analytes = list(db.scalars(select(SharedCopy.analyte).where(shared_visible_predicate())
                               .distinct().order_by(SharedCopy.analyte)))
    if analyte is None:
        return analytes, []
    fields = ('company_name', 'filename', 'serial', 'channel', 'concentration', 'unit',
              'version', 'revision_id', 'registered_at')
    query = (select(SharedCopy.id, SharedCopy.company_id, SharedCopy.source_id, SharedCopy.run_id,
                    SharedCopy.id.label('copy_id'), SharedCopy.batch_id, SharedCopy.sha256,
                    SharedCopy.created_at,
                    *(func.json_extract(SharedCopy.snapshot, f'$.{key}').label(key) for key in fields),
                    func.json_extract(SharedCopy.snapshot, '$.notebook.record.sample').label('sample'))
             .where(shared_visible_predicate(), SharedCopy.analyte == analyte)
             .order_by(SharedCopy.company_id, SharedCopy.batch_id.desc(), SharedCopy.id))
    return analytes, [dict(row, analyte=analyte) for row in db.execute(query).mappings()]


def _check_preview_rate(db):
    if can_operate(db) or current_company_grant(db) is not None:
        return
    key = request.remote_addr or '<unknown>'
    now = monotonic()
    with _preview_lock:
        attempts = _preview_attempts.setdefault(key, deque())
        _preview_attempts.move_to_end(key)
        while attempts and now - attempts[0] >= 60:
            attempts.popleft()
        if len(attempts) >= 8:
            abort(429)
        attempts.append(now)
        while len(_preview_attempts) > 4096:
            _preview_attempts.popitem(last=False)


@bp.get('/validation/data')
def data():
    company_id = _scope()
    analyte = _analyte(required=False)
    with db_session() as db:
        analytes, members = (_shared_members(db, analyte) if company_id is None
                             else _company_members(db, company_id, analyte))
        record_scope = ComparisonRecord.company_id.is_(None) if company_id is None else ComparisonRecord.company_id == company_id
        archived_categories = db.scalars(select(ComparisonRecord.analyte).where(record_scope).distinct()).all()
        for category in archived_categories:
            if category not in analytes and list_comparisons(db, company_id, category):
                analytes.append(category)
        analytes.sort()
        operator = can_operate(db)
        company_grant = current_company_grant(db)
        writable = (operator or company_grant is not None) if company_id is None else can_write(db, company_id)
        confirmable = operator if company_id is None else writable
        visible_category = analyte in analytes or confirmable
        return jsonify(analytes=analytes, members=members, writable=writable, confirmable=confirmable,
                       operator=operator, settings=settings_history(db, company_id, analyte) if analyte and visible_category else [],
                       comparisons=list_comparisons(db, company_id, analyte) if analyte else [],
                       jobs=list_recalculations(db, company_id, analyte) if analyte else [])


@bp.post('/validation/preview')
def preview():
    company_id, analyte, payload = _scope(), _analyte(), _json()
    with db_session() as db:
        _check_preview_rate(db)
        return jsonify(build_comparison(db, company_id, analyte, payload))


@bp.post('/validation/records')
def save():
    payload = _json()
    preview_token = payload.get('preview_token')
    if not isinstance(preview_token, str) or re.fullmatch(r'[0-9a-f]{64}', preview_token) is None:
        raise ValueError('preview_token must be a SHA-256 hexadecimal string')
    return jsonify(save_comparison(_scope(), _analyte(), payload)), 201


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


@bp.post('/validation/settings')
def confirm():
    return jsonify(confirm_setting(_scope(), _analyte(), _json())), 201


@bp.post('/validation/jobs')
def start_job():
    return jsonify(start_recalculation(_scope(), _analyte(), _json())), 201


@bp.get('/validation/jobs/<int:job_id>')
def job(job_id):
    with db_session() as db:
        result = get_recalculation(db, _scope(), _analyte(), job_id)
        if result is None:
            abort(404)
        return jsonify(result)


@bp.post('/validation/jobs/<int:job_id>/retry')
def retry(job_id):
    return jsonify(retry_recalculation(_scope(), _analyte(), job_id))


@bp.post('/operator/unlock')
def operator_unlock():
    payload = _json()
    if not unlock_operator(payload.get('password', '')):
        abort(403)
    return jsonify(operator=True)


@bp.post('/operator/lock')
def operator_lock():
    lock_operator()
    return jsonify(operator=False)
