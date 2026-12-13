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
from .models import AnalysisRun, Batch, Company, ComparisonRecord, ExperimentalIndex, NotebookRevision, SharedCopy, SourceLog
from .notebook import _identifier, sample_label
from .routes import _calibration_rows, _company_context, _shared_navigation_context, _summary_columns, _visible_batches, instrument_time
from .scenarios import _load_selected_runs, _run_ids, uncorrected_view
from .calc.experimental import METHOD_VERSION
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


def _selected_file_rows(db, company_id, ids=None):
    r, s = AnalysisRun, SourceLog
    statement = (select(Batch.id.label('batch_id'), Batch.visibility.label('batch_visibility'), s.filename, *_summary_columns())
                 .select_from(r).join(s, s.id == r.source_id).join(Batch, Batch.id == s.batch_id)
                 .outerjoin(ExperimentalIndex, (ExperimentalIndex.run_id == r.id) & (ExperimentalIndex.method_version == METHOD_VERSION))
                 .where(r.company_id == company_id, s.company_id == company_id, r.status == 'succeeded',
                        *_visible_batches(db, company_id)))
    if ids is not None:
        statement = statement.where(r.id.in_(ids))
    rows = {}
    for result in db.execute(statement.order_by(Batch.id.desc(), r.id.desc())).mappings():
        row = dict(result)
        row['measurement_time'] = instrument_time(row['observed_start'])
        row['fit_ref'] = {'NormRSF': row.pop('ref_norm_rsf'), 'K': row.pop('ref_k')}
        try:
            raw = uncorrected_view(row)
        except (ValueError, TypeError, KeyError, OverflowError):
            raw = {}
        row['uncorrected_t50'] = raw.get('index_t50')
        row['uncorrected_auc'] = raw.get('index_auc')
        rows[row['run_id']] = row
    return list(rows.values()) if ids is None else [rows[id_] for id_ in ids]


@bp.route('/validation', methods=['GET', 'POST'])
def page():
    company_id = _scope()
    with db_session() as db:
        if company_id is None:
            if request.method == 'POST':
                abort(400)
            return render_template('validation.html', active_tab='shared_validation', **_shared_navigation_context(db))
        context = _company_context(db, company_id)
        selected_rows, member_ids, analyte, handoff_error = [], [], None, None
        if request.method == 'POST':
            try:
                ids = _run_ids({'run_ids': json.loads(request.form.get('run_ids', 'null'))})
                runs = _load_selected_runs(db, company_id, ids)
                selected_rows = _selected_file_rows(db, company_id, ids)
                batch_ids = {batch.id for _, _, batch in runs}
                latest = (select(func.max(NotebookRevision.id))
                          .where(NotebookRevision.batch_id.in_(batch_ids))
                          .group_by(NotebookRevision.batch_id))
                categories = list(db.scalars(select(NotebookRevision.analyte).where(NotebookRevision.id.in_(latest))))
                if len(categories) == len(batch_ids) and len(set(categories)) == 1 and categories[0]:
                    analyte, member_ids = categories[0], ids
            except ValueError:
                handoff_error = '선택한 파일 중 확인할 수 없는 결과가 있거나 500개를 넘었습니다. 같은 원본은 한 결과만 선택해 다시 열어 주세요.'
        return render_template('validation_company.html', active_tab='validation', **context,
                               calibration_rows=_calibration_rows(db, company_id),
                               selected_file_rows=selected_rows, handed_member_ids=member_ids,
                               handed_analyte=analyte, handoff_error=handoff_error), 400 if handoff_error else 200


@bp.get('/validation/selected-files')
def selected_files():
    company_id = _scope()
    if company_id is None:
        abort(400)
    with db_session() as db:
        if db.get(Company, company_id) is None:
            abort(404)
        return jsonify(rows=_selected_file_rows(db, company_id))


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
                    NotebookRevision.record['sample'].as_string().label('sample'),
                    *(NotebookRevision.record[key].as_string().label(key) for key in ('sample_type', 'sample_id', 'sample_lot')))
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
    return analytes, [dict(row, sample_label=sample_label(dict(row)), analyte=analyte, unit='pg/mL')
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
                    *(func.json_extract(SharedCopy.snapshot, f'$.notebook.record.{key}').label(key)
                      for key in ('sample', 'sample_type', 'sample_id', 'sample_lot')))
             .where(shared_visible_predicate(), SharedCopy.analyte == analyte)
             .order_by(SharedCopy.company_id, SharedCopy.batch_id.desc(), SharedCopy.id))
    return analytes, [dict(row, sample_label=sample_label(dict(row)), analyte=analyte) for row in db.execute(query).mappings()]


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


@bp.get('/operator/status')
def operator_status():
    with db_session() as db:
        return jsonify(operator=can_operate(db))


@bp.post('/operator/lock')
def operator_lock():
    lock_operator()
    return jsonify(operator=False)
