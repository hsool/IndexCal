import json
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from io import BytesIO

from flask import Blueprint, Response, abort, current_app, flash, jsonify, redirect, render_template, request, send_file, url_for, session
from sqlalchemy import case, func, select

from .db import db_session
from .models import Company, SourceLog, Batch, BatchItem, CalibrationRevision, CalibrationMember, AnalysisRun, ExperimentalIndex, SharedCopy, DerivedResult, RecalculationJob, SettingRevision
from .auth import create_company, unlock, lock, rotate_password, can_write
from .services import create_analysis_batch, set_batch_memo, set_batch_visibility, upload_analysis, reanalyze, publish_manual, publish_blank, set_concentration, get_default_experimental
from .exports import export, project, record
from .scenarios import build_scenario, save_scenario, list_scenarios, load_scenario, uncorrected_view, review_warnings
from .index_comparison import build_index_comparison
from .notebook import (
    classify_notebook_batches,
    get_batch_notebook,
    get_company_notebook,
    sample_label,
    save_batch_notebook,
    save_notebook_profile,
)
from .shared_records import (
    create_review,
    get_shared_download,
    get_shared_snapshot,
    list_shared_records,
    register_shared_copies,
    review_state,
    withdraw_shared_copy,
)
from .calc.experimental import METHOD_VERSION

bp = Blueprint('web', __name__)


@bp.app_template_filter('batch_time')
def batch_time(value):
    return datetime.fromisoformat(value).astimezone(timezone(timedelta(hours=9))).strftime('%Y-%m-%d %H:%M')


def instrument_time(value):
    if not value:
        return None
    return datetime.fromisoformat(value).strftime('%Y-%m-%d %H:%M')


def get_or_404(db, model, item_id):
    item = db.get(model, item_id)
    if item is None:
        abort(404)
    return item


def _int(value):
    if value in (None, ''):
        return None
    try:
        n = int(value)
        if not 0 < n <= (1 << 63) - 1:
            raise ValueError
        return n
    except (TypeError, ValueError):
        raise ValueError('잘못된 식별자') from None


def _company_context(db, company_id):
    company = get_or_404(db, Company, company_id)
    companies = db.scalars(select(Company).order_by(Company.name)).all()
    if session.get('navigation_company_id') != company.id:
        session['navigation_company_id'] = company.id
    return dict(company=company, companies=companies, writable=can_write(db, company_id))


def _shared_navigation_context(db):
    companies = db.scalars(select(Company).order_by(Company.name)).all()
    recent_id = session.get('navigation_company_id')
    company = next((item for item in companies if item.id == recent_id), None)
    if company is None and companies:
        company = companies[0]
    return dict(navigation_company=company, navigation_companies=companies,
                navigation_writable=company is not None and can_write(db, company.id))


def _check_write(company_id):
    with db_session() as db:
        if not can_write(db, company_id):
            abort(403)


def _visible_batches(db, company_id):
    states = ('public', 'hidden') if can_write(db, company_id) else ('public',)
    return (Batch.company_id == company_id, Batch.visibility.in_(states))


def _read_batch(db, batch_id):
    batch = get_or_404(db, Batch, batch_id)
    if batch.visibility != 'public' and (batch.visibility != 'hidden' or not can_write(db, batch.company_id)):
        abort(404)
    return batch


def _read_source_batch(db, source):
    # Older superseded retry sources without a recoverable batch relation
    # must not be exposed as unconditionally public results.
    if source.batch_id is None:
        abort(404)
    batch = _read_batch(db, source.batch_id)
    if batch.company_id != source.company_id:
        abort(404)
    return batch


@bp.after_request
def prevent_result_caching(response):
    if request.endpoint != 'web.plotly_js':
        response.headers['Cache-Control'] = 'no-store'
    return response


def _uploads(with_options=True):
    files = request.files.getlist('files')
    if not files or len(files) > current_app.config['MAX_FILES']:
        raise ValueError('업로드 파일 수가 제한 범위를 벗어났습니다.')
    entries = []
    total_bytes = 0
    for i, file in enumerate(files):
        raw = file.stream.read(current_app.config['MAX_FILE_BYTES'] + 1)
        total_bytes += len(raw)
        if len(raw) > current_app.config['MAX_FILE_BYTES'] or total_bytes > current_app.config['MAX_BATCH_BYTES']:
            raise ValueError('업로드 파일 용량 제한을 초과했습니다.')
        entry = dict(filename=file.filename, raw=raw)
        if with_options:
            entry.update(concentration=request.form.get(f'concentration_{i}') or None,
                         alpha_mode=request.form.get(f'alpha_mode_{i}', 'off'),
                         revision_id=request.form.get(f'revision_id_{i}') or None,
                         alpha=request.form.get(f'alpha_{i}') or None)
            retry_id = _int(request.form.get(f'retry_item_id_{i}'))
            if retry_id is not None:
                entry['retry_item_id'] = retry_id
        entries.append(entry)
    return entries


@bp.app_errorhandler(ValueError)
def invalid_request(error):
    return render_template('error.html', message=str(error)), 400


@bp.get('/')
def home():
    with db_session() as db:
        companies = db.scalars(select(Company).order_by(Company.name)).all()
        return render_template('home.html', companies=companies)


@bp.get('/shared')
def shared():
    with db_session() as db:
        return render_template('shared.html', active_tab='shared', **_shared_navigation_context(db))


@bp.get('/shared/records')
def shared_records():
    try:
        with db_session() as db:
            return jsonify(list_shared_records(db, request.args.get('analyte')))
    except ValueError as exc:
        return jsonify(error=str(exc)), 400


@bp.get('/shared/copies/<int:copy_id>')
def shared_copy(copy_id):
    with db_session() as db:
        snapshot = get_shared_snapshot(db, copy_id)
        if snapshot is None:
            abort(404)
        return jsonify(snapshot)


@bp.get('/shared/copies/<int:copy_id>/download')
def shared_copy_download(copy_id):
    with db_session() as db:
        download = get_shared_download(db, copy_id)
        if download is None:
            abort(404)
        raw_bytes, filename = download
        return send_file(
            BytesIO(raw_bytes),
            download_name=filename,
            as_attachment=True,
            mimetype='text/csv',
        )


@bp.post('/shared/copies/<int:copy_id>/withdraw')
def shared_copy_withdraw(copy_id):
    _int(copy_id)
    with db_session() as db:
        shared_copy = get_or_404(db, SharedCopy, copy_id)
        if not can_write(db, shared_copy.company_id):
            abort(403)
    try:
        withdraw_shared_copy(copy_id, request.get_json(silent=True))
    except RecursionError:
        return jsonify(error='JSON nesting is too deep'), 400
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(id=copy_id, active=False)


@bp.post('/companies')
def company_create():
    password = request.form.get('password', '')
    cid = create_company(request.form.get('name', ''), password)
    unlock(cid, password)
    session.pop('profile_id', None)
    return redirect(url_for('web.analysis', company_id=cid))


@bp.get('/companies/<int:company_id>')
def company(company_id):
    with db_session() as db:
        return render_template('company.html', **_company_context(db, company_id), active_tab='settings')


@bp.post('/companies/<int:company_id>/unlock')
def company_unlock(company_id):
    if not unlock(company_id, request.form.get('password', '')):
        flash('잠금 해제 실패 또는 시도 제한', 'error')
        return redirect(url_for('web.company', company_id=company_id))
    return redirect(url_for('web.analysis', company_id=company_id))


@bp.post('/companies/<int:company_id>/lock')
def company_lock(company_id):
    lock()
    return redirect(url_for('web.analysis', company_id=company_id))


@bp.post('/companies/<int:company_id>/password')
def company_password(company_id):
    rotate_password(company_id, request.form.get('current_password', ''), request.form.get('new_password', ''))
    flash('수정 비밀번호가 변경되었습니다.')
    return redirect(url_for('web.company', company_id=company_id))


def _recent_batches(db, company_id):
    return db.scalars(select(Batch).where(*_visible_batches(db, company_id)).order_by(Batch.id.desc())).all()


def _summary_columns():
    r, s = AnalysisRun, SourceLog
    e = ExperimentalIndex
    return (r.id.label('run_id'), s.id.label('source_id'), s.serial.label('serial'), s.channel.label('channel'), s.observed_start.label('observed_start'),
            case((r.id.is_(None), s.concentration), else_=r.concentration).label('concentration'), r.alpha.label('alpha'), r.created_at.label('created_at'),
            r.alpha_mode.label('alpha_mode'), r.revision_id.label('revision_id'), r.version.label('version'),
            r.result['index_original'].as_float().label('index_original'),
            r.result['index_t50'].as_float().label('index_t50'), r.result['index_auc'].as_float().label('index_auc'),
            e.index_k_adjusted, e.index_soft_k, e.soft_min_r2, e.error.label('experimental_error'),
            e.gamma.label('experimental_gamma'), e.soft_lambda.label('experimental_soft_lambda'), e.method_version.label('experimental_method_version'),
            r.result['raw_delta_t50'].as_float().label('raw_delta_t50'),
            r.result['raw_delta_auc'].as_float().label('raw_delta_auc'),
            r.result['fit_ref']['NormRSF'].as_float().label('ref_norm_rsf'), r.result['fit_ref']['K'].as_float().label('ref_k'),
            r.result['k_diff_percent'].as_float().label('k_diff_percent'), r.result['min_r2'].as_float().label('min_r2'),
            r.result['peak_test'].as_boolean().label('peak_test'), r.result['peak_ref'].as_boolean().label('peak_ref'),
            r.result['warnings'].label('warnings'), func.coalesce(func.json_array_length(r.repairs), 0).label('repair_count'))


def _serialize_derived(row):
    return {
        'id': row['id'],
        'setting_id': row['setting_id'],
        'metric': row['metric'],
        'analyte': row['analyte'],
        'version': row['version'],
        'setting': row['setting'],
        'value': row['value'],
        'error': row['error'],
        'details': row['details'],
        'created_at': row['created_at'],
    }


_FAILURE_PROVENANCE_FIELDS = (
    'company_id', 'batch_id', 'source_id', 'run_id', 'analyte', 'filename',
    'serial', 'channel', 'concentration', 'unit', 'sha256', 'version', 'alpha',
    'alpha_mode', 'revision_id', 'registered_at',
)


def _failed_derived_by_run(db, run_scope, setting_id, successful):
    grouped = {run_id: [] for run_id in run_scope}
    if not run_scope:
        return grouped
    company_ids = sorted({scope['company_id'] for scope in run_scope.values()})
    stmt = (
        select(
            RecalculationJob.id.label('job_id'),
            RecalculationJob.setting_id,
            RecalculationJob.items,
            RecalculationJob.created_at,
            SettingRevision.company_id,
            SettingRevision.metric,
            SettingRevision.analyte,
            SettingRevision.version,
            SettingRevision.value.label('setting'),
        )
        .join(SettingRevision, SettingRevision.id == RecalculationJob.setting_id)
        .where(SettingRevision.company_id.in_(company_ids))
        .order_by(RecalculationJob.id.desc())
    )
    if setting_id is not None:
        stmt = stmt.where(RecalculationJob.setting_id == setting_id)
    selected = set()
    for row in db.execute(stmt).mappings():
        items = row['items']
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict) or item.get('status') != 'failed' or not isinstance(item.get('error'), str):
                continue
            identity = item.get('identity')
            run_id = identity.get('run_id') if isinstance(identity, dict) else None
            scope = run_scope.get(run_id)
            key = (run_id, row['setting_id'])
            if (
                scope is None
                or key in successful
                or key in selected
                or item.get('member_id') != run_id
                or item.get('derived_id') is not None
                or identity.get('company_id') != scope['company_id']
                or identity.get('source_id') != scope['source_id']
                or identity.get('analyte') != row['analyte']
                or row['company_id'] != scope['company_id']
            ):
                continue
            selected.add(key)
            grouped[run_id].append({
                'id': None,
                'setting_id': row['setting_id'],
                'metric': row['metric'],
                'analyte': row['analyte'],
                'version': row['version'],
                'setting': row['setting'],
                'value': None,
                'error': item['error'],
                'details': {
                    'failure': {
                        'job_id': row['job_id'],
                        'member_id': item['member_id'],
                        'status': item['status'],
                        'error': item['error'],
                        'created_at': row['created_at'],
                    },
                    'provenance': {
                        key: identity.get(key) for key in _FAILURE_PROVENANCE_FIELDS
                        if key in identity
                    },
                },
                'created_at': row['created_at'],
            })
    return grouped


def _derived_by_run(db, run_ids, setting_id=None):
    ids = sorted(set(run_id for run_id in run_ids if run_id is not None))
    grouped = {run_id: [] for run_id in ids}
    for offset in range(0, len(ids), 500):
        chunk = ids[offset:offset + 500]
        stmt = (
            select(
                DerivedResult.run_id,
                DerivedResult.id,
                DerivedResult.setting_id,
                SettingRevision.metric,
                SettingRevision.analyte,
                SettingRevision.version,
                SettingRevision.value.label('setting'),
                DerivedResult.value,
                DerivedResult.error,
                DerivedResult.details,
                DerivedResult.created_at,
            )
            .join(SettingRevision, SettingRevision.id == DerivedResult.setting_id)
            .join(AnalysisRun, AnalysisRun.id == DerivedResult.run_id)
            .where(
                DerivedResult.run_id.in_(chunk),
                SettingRevision.company_id == AnalysisRun.company_id,
            )
            .order_by(DerivedResult.run_id, SettingRevision.metric, SettingRevision.version, DerivedResult.id)
        )
        if setting_id is not None:
            stmt = stmt.where(DerivedResult.setting_id == setting_id)
        for row in db.execute(stmt).mappings():
            grouped[row['run_id']].append(_serialize_derived(row))
        scope = {
            row['id']: {'company_id': row['company_id'], 'source_id': row['source_id']}
            for row in db.execute(
                select(AnalysisRun.id, AnalysisRun.company_id, AnalysisRun.source_id)
                .where(AnalysisRun.id.in_(chunk))
            ).mappings()
        }
        successful = {
            (run_id, value['setting_id'])
            for run_id in chunk
            for value in grouped[run_id]
            if value['id'] is not None and value['error'] is None and value['value'] is not None
        }
        failed = _failed_derived_by_run(db, scope, setting_id, successful)
        for run_id, values in failed.items():
            failed_settings = {value['setting_id'] for value in values}
            grouped[run_id] = [
                value for value in grouped[run_id]
                if value['setting_id'] not in failed_settings
            ]
            grouped[run_id].extend(values)
    for values in grouped.values():
        values.sort(key=lambda value: (value['metric'], value['version'], value['setting_id']))
    return grouped


def _missing_derived(setting):
    return {
        'id': None,
        'setting_id': setting.id,
        'metric': setting.metric,
        'analyte': setting.analyte,
        'version': setting.version,
        'setting': setting.value,
        'value': None,
        'error': 'Derived result is unavailable for this run.',
        'details': None,
        'created_at': None,
    }


def _view(value):
    if value in ('raw', 'stored'):
        return value, None
    if isinstance(value, str) and value.startswith('derived:'):
        try:
            setting_id = _int(value.removeprefix('derived:'))
        except ValueError:
            abort(400)
        if setting_id is not None:
            return f'derived:{setting_id}', setting_id
    abort(400)


def _derived_selection(db, run, setting_id, versions=None):
    setting = db.scalar(
        select(SettingRevision).where(
            SettingRevision.id == setting_id,
            SettingRevision.company_id == run.company_id,
        )
    )
    if setting is None:
        abort(404)
    candidates = versions
    if candidates is None:
        candidates = _derived_by_run(db, [run.id], setting_id)[run.id]
    return next((value for value in candidates if value['setting_id'] == setting_id), _missing_derived(setting))


def _serialize_rows(db, query):
    rows = []
    for result in db.execute(query).mappings():
        row = dict(result)
        numeric = dict(row, fit_ref={'NormRSF': row.pop('ref_norm_rsf'), 'K': row.pop('ref_k')})
        row.pop('raw_delta_t50'); row.pop('raw_delta_auc')
        row['uncorrected_t50'] = row['uncorrected_auc'] = None
        row['raw_warnings'] = []
        if row['status'] == 'succeeded':
            try:
                uncorrected = uncorrected_view(numeric)
                row['uncorrected_t50'] = uncorrected['index_t50']
                row['uncorrected_auc'] = uncorrected['index_auc']
                row['raw_warnings'] = review_warnings(uncorrected)
            except (ValueError, TypeError, KeyError, OverflowError):
                # Old/incomplete snapshots remain readable; do not invent values.
                pass
        row['warnings'] = row.get('warnings') or []
        row['display_warnings'] = review_warnings(row)
        row['measurement_time'] = instrument_time(row['observed_start'])
        row['detail_url'] = url_for('web.run', run_id=row['run_id']) if row['run_id'] else None
        row['raw_url'] = url_for('web.raw_download', source_id=row['source_id']) if row['source_id'] else None
        rows.append(row)
    derived = _derived_by_run(db, [row['run_id'] for row in rows])
    for row in rows:
        row['derived_versions'] = derived.get(row['run_id'], [])
    return rows


def _batch_rows(db, batch_id):
    item, r, s = BatchItem, AnalysisRun, SourceLog
    stmt = (select(item.id.label('item_id'), item.batch_id, Batch.visibility.label('batch_visibility'), item.filename, item.status, item.error, *_summary_columns())
            .select_from(item).join(Batch, Batch.id == item.batch_id).outerjoin(r, r.id == item.run_id).outerjoin(s, s.id == item.source_id)
            .outerjoin(ExperimentalIndex, (ExperimentalIndex.run_id == r.id) & (ExperimentalIndex.method_version == METHOD_VERSION))
            .where(item.batch_id == batch_id).order_by(item.id))
    return _serialize_rows(db, stmt)


def _analysis_view(db, company_id, current_batch=None):
    ctx = _company_context(db, company_id)
    revisions = db.scalars(select(CalibrationRevision).where(CalibrationRevision.company_id == company_id).order_by(CalibrationRevision.id.desc())).all()
    return render_template('analysis.html', **ctx, active_tab='analysis', batch=current_batch, batches=_recent_batches(db, company_id),
                           revisions=revisions, dashboard_rows=_batch_rows(db, current_batch.id) if current_batch else [])


@bp.route('/companies/<int:company_id>/analysis', methods=['GET', 'POST'])
def analysis(company_id):
    if request.method == 'POST':
        _check_write(company_id)
        bid = upload_analysis(company_id, None, _uploads())
        return redirect(url_for('web.batch', batch_id=bid))
    with db_session() as db:
        get_or_404(db, Company, company_id)
        latest = db.scalar(select(Batch).where(*_visible_batches(db, company_id)).order_by(Batch.id.desc()).limit(1))
        return _analysis_view(db, company_id, latest)


@bp.post('/companies/<int:company_id>/batches')
def create_batch(company_id):
    try:
        _int(company_id)
        _check_write(company_id)
        notebook_text = request.form.get('notebook')
        notebook = json.loads(notebook_text) if notebook_text is not None else None
        if notebook_text is not None and notebook is None:
            raise ValueError('notebook must be an object')
        encoded_memos = request.form.getlist('memo_json')
        if 'memo' in request.form or len(encoded_memos) > 1:
            raise ValueError('submit at most one memo_json field')
        memo = json.loads(encoded_memos[0]) if encoded_memos else ''
        if not isinstance(memo, str):
            raise ValueError('memo must be text')
        bid = create_analysis_batch(company_id, memo, notebook=notebook)
    except RecursionError:
        return jsonify(error='JSON nesting is too deep'), 400
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    with db_session() as db:
        batch = get_or_404(db, Batch, bid)
        return jsonify(batch_id=bid, url=url_for('web.batch', batch_id=bid), memo=batch.memo, display_time=batch_time(batch.created_at)), 201


@bp.get('/companies/<int:company_id>/notebook')
def company_notebook(company_id):
    _int(company_id)
    with db_session() as db:
        get_or_404(db, Company, company_id)
        try:
            result = get_company_notebook(
                db, company_id, request.args.get('analyte')
            )
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        return jsonify(result)


@bp.post('/companies/<int:company_id>/notebook/profiles')
def notebook_profile(company_id):
    try:
        result = save_notebook_profile(
            company_id, request.get_json(silent=True)
        )
    except RecursionError:
        return jsonify(error='JSON nesting is too deep'), 400
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(result)


@bp.post('/companies/<int:company_id>/notebook/classify')
def notebook_classify(company_id):
    try:
        results = classify_notebook_batches(
            company_id, request.get_json(silent=True)
        )
    except RecursionError:
        return jsonify(error='JSON nesting is too deep'), 400
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(notebooks=results)


@bp.route('/batches/<int:batch_id>/notebook', methods=['GET', 'POST'])
def batch_notebook(batch_id):
    _int(batch_id)
    if request.method == 'POST':
        with db_session() as db:
            _read_batch(db, batch_id)
        try:
            return jsonify(
                save_batch_notebook(batch_id, request.get_json(silent=True))
            )
        except RecursionError:
            return jsonify(error='JSON nesting is too deep'), 400
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
    with db_session() as db:
        batch = _read_batch(db, batch_id)
        data = get_batch_notebook(db, batch.id)
        if request.args.get('view') == 'summary':
            return render_template('notebook_read.html', notebook=data, sample_label=sample_label)
        return jsonify(data)


@bp.route('/batches/<int:batch_id>/review', methods=['GET', 'POST'])
def batch_review(batch_id):
    _int(batch_id)
    with db_session() as db:
        batch = _read_batch(db, batch_id)
        if not can_write(db, batch.company_id):
            abort(403)
    if request.method == 'POST':
        try:
            create_review(batch_id, request.get_json(silent=True))
        except RecursionError:
            return jsonify(error='JSON nesting is too deep'), 400
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
    with db_session() as db:
        batch = _read_batch(db, batch_id)
        if not can_write(db, batch.company_id):
            abort(403)
        return jsonify(review_state(db, batch))


@bp.post('/batches/<int:batch_id>/share')
def batch_share(batch_id):
    _int(batch_id)
    with db_session() as db:
        batch = _read_batch(db, batch_id)
        if not can_write(db, batch.company_id):
            abort(403)
    try:
        copy_ids = register_shared_copies(batch_id, request.get_json(silent=True))
    except RecursionError:
        return jsonify(error='JSON nesting is too deep'), 400
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(copy_ids=copy_ids), 201


@bp.post('/batches/<int:batch_id>/memo')
def batch_memo(batch_id):
    with db_session() as db:
        _read_batch(db, batch_id)
    try:
        memo = request.form.get('memo', '')
        set_batch_memo(batch_id, memo)
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(batch_id=batch_id, memo=memo)


@bp.post('/batches/<int:batch_id>/visibility')
def batch_visibility(batch_id):
    with db_session() as db:
        company_id = _read_batch(db, batch_id).company_id
    visibility = request.form.get('visibility', '')
    try:
        set_batch_visibility(batch_id, visibility)
    except ValueError as exc:
        flash(str(exc), 'error')
        return redirect(url_for('web.batch', batch_id=batch_id))
    flash({'public':'배치를 공개했습니다.', 'hidden':'배치를 숨겼습니다.', 'deleted':'배치를 작업 이력에서 삭제했습니다.'}[visibility])
    return redirect(url_for('web.analysis', company_id=company_id) if visibility == 'deleted' else url_for('web.batch', batch_id=batch_id))


@bp.route('/batches/<int:batch_id>/items', methods=['GET', 'POST'])
def batch_items(batch_id):
    with db_session() as db:
        cid = _read_batch(db, batch_id).company_id
    item_ids = []
    if request.method == 'POST':
        _check_write(cid)
        try:
            _, item_ids = upload_analysis(cid, None, _uploads(), batch_id=batch_id, return_items=True)
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
    with db_session() as db:
        _read_batch(db, batch_id)
        rows = _batch_rows(db, batch_id)
    return jsonify(batch_id=batch_id, item_ids=item_ids, rows=rows)


@bp.get('/batches/<int:batch_id>')
def batch(batch_id):
    with db_session() as db:
        b = _read_batch(db, batch_id)
        return _analysis_view(db, b.company_id, b)


@bp.get('/runs/<int:run_id>')
def run(run_id):
    with db_session() as db:
        item = get_or_404(db, AnalysisRun, run_id)
        source = get_or_404(db, SourceLog, item.source_id)
        _read_source_batch(db, source)
        ctx = _company_context(db, item.company_id)
        revisions = db.scalars(select(CalibrationRevision).where(CalibrationRevision.company_id == item.company_id, CalibrationRevision.serial == source.serial, CalibrationRevision.channel == source.channel).order_by(CalibrationRevision.id.desc())).all()
        history = db.scalars(select(AnalysisRun).where(AnalysisRun.source_id == source.id).order_by(AnalysisRun.id.desc())).all()
        view, setting_id = _view(request.args.get('view', 'raw'))
        derived_versions = _derived_by_run(db, [item.id])[item.id]
        selected_derived = _derived_selection(db, item, setting_id, derived_versions) if setting_id else None
        projection = project(item, get_default_experimental(db, item.id), view, selected_derived)
        result = projection['result']
        raw_unavailable = bool(projection['error'] and 'Raw view is unavailable:' in projection['error'])
        return render_template('run.html', **ctx, active_tab='analysis', run=item, source=source, revisions=revisions, history=history,
                               result=result, result_view=view, raw_unavailable=raw_unavailable, display_warnings=projection['display_warnings'],
                               experimental=projection['experimental'], base_experimental=projection['base_experimental'], derived_versions=derived_versions,
                               selected_derived=selected_derived, display_alpha=projection['alpha'],
                               display_alpha_mode=projection['alpha_mode'], display_revision_id=projection['revision_id'],
                               projection_error=projection['error'])


@bp.get('/runs/<int:run_id>/focus')
def run_focus(run_id):
    with db_session() as db:
        item = get_or_404(db, AnalysisRun, run_id)
        source = get_or_404(db, SourceLog, item.source_id)
        _read_source_batch(db, source)
        view, setting_id = _view(request.args.get('view', 'raw'))
        selected_derived = _derived_selection(db, item, setting_id) if setting_id else None
        projection = project(item, get_default_experimental(db, item.id), view, selected_derived)
        return jsonify(
            run_id=item.id,
            filename=source.filename,
            result=projection['result'],
            repairs=item.repairs or [],
            experimental=projection['experimental'],
            base_experimental=projection['base_experimental'],
            display_warnings=projection['display_warnings'],
            derived=selected_derived,
            alpha=projection['alpha'],
            alpha_mode=projection['alpha_mode'],
            revision_id=projection['revision_id'],
            view=view,
            error=projection['error'],
        )


@bp.post('/runs/<int:run_id>/reanalyze')
def run_reanalyze(run_id):
    with db_session() as db:
        previous = get_or_404(db, AnalysisRun, run_id)
        _read_source_batch(db, get_or_404(db, SourceLog, previous.source_id))
    rid = reanalyze(run_id, None, alpha_mode=request.form.get('alpha_mode', 'off'),
                    revision_id=_int(request.form.get('revision_id')), alpha=request.form.get('alpha') or None)
    return redirect(url_for('web.run', run_id=rid))


@bp.post('/logs/<int:source_id>/concentration')
def concentration(source_id):
    with db_session() as db:
        _read_source_batch(db, get_or_404(db, SourceLog, source_id))
    set_concentration(source_id, request.form.get('concentration') or None)
    rid = _int(request.form.get('run_id'))
    return redirect(url_for('web.run', run_id=rid) if rid else url_for('web.home'))


def _calibration_rows(db, company_id):
    revisions = db.scalars(select(CalibrationRevision).where(CalibrationRevision.company_id == company_id).order_by(CalibrationRevision.id.desc())).all()
    return [(revision, db.scalars(select(CalibrationMember).where(CalibrationMember.revision_id == revision.id)).all())
            for revision in revisions]


@bp.route('/companies/<int:company_id>/calibrations', methods=['GET', 'POST'])
def calibrations(company_id):
    if request.method == 'POST':
        _check_write(company_id)
        if request.form.get('kind') == 'manual':
            publish_manual(company_id, None, request.form.get('serial', ''), request.form.get('channel', ''), request.form.get('alpha'), request.form.get('reason', ''))
        else:
            publish_blank(company_id, None, _uploads(False))
    return redirect(url_for('validation_web.page', company_id=company_id, _anchor='channel-calibrations'))


@bp.get('/companies/<int:company_id>/comparison')
def comparison(company_id):
    with db_session() as db:
        ctx = _company_context(db, company_id)
        r, s = AnalysisRun, SourceLog
        batch_key = s.batch_id
        filters = {k:request.args.get(k, '') for k in ('batch_id','serial','channel','period','version')}
        filters['version'] = filters['version'] or 'latest'
        if filters['version'] not in ('latest','all') or filters['period'] not in ('','all','7','30','90'):
            abort(400)
        stmt = (select(batch_key.label('batch_id'), Batch.visibility.label('batch_visibility'), s.filename, r.status, r.error, *_summary_columns())
                .select_from(r).join(s, s.id == r.source_id).join(Batch, Batch.id == s.batch_id)
                .outerjoin(ExperimentalIndex, (ExperimentalIndex.run_id == r.id) & (ExperimentalIndex.method_version == METHOD_VERSION))
                .where(r.company_id == company_id, s.company_id == company_id, *_visible_batches(db, company_id)))
        if filters['version'] == 'latest':
            latest = select(func.max(r.id)).where(r.company_id == company_id).group_by(r.source_id)
            stmt = stmt.where(r.id.in_(latest), r.status == 'succeeded')
        if filters['batch_id']:
            stmt = stmt.where(batch_key == _int(filters['batch_id']))
        if filters['serial']:
            stmt = stmt.where(s.serial == filters['serial'])
        if filters['channel']:
            stmt = stmt.where(s.channel == filters['channel'])
        if filters['period'] not in ('','all'):
            since = datetime.now(timezone.utc) - timedelta(days=int(filters['period']))
            stmt = stmt.where(r.created_at >= since.isoformat())
        rows = _serialize_rows(db, stmt.order_by(r.id.desc()))
        for row in rows:
            row['item_id'] = None
        serials = db.scalars(select(s.serial).join(Batch, Batch.id == s.batch_id).where(s.company_id == company_id, *_visible_batches(db, company_id)).distinct().order_by(s.serial)).all()
        channels = db.scalars(select(s.channel).join(Batch, Batch.id == s.batch_id).where(s.company_id == company_id, *_visible_batches(db, company_id)).distinct().order_by(s.channel)).all()
        return render_template('comparison.html', **ctx, active_tab='comparison', dashboard_rows=rows, filter_values=filters,
                               batches=_recent_batches(db, company_id), serials=serials, channels=channels)


@bp.route('/companies/<int:company_id>/scenarios', methods=['GET', 'POST'])
def scenarios(company_id):
    if request.method == 'POST':
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict) or type(payload.get('save', False)) is not bool:
            return jsonify(error='비교 조건을 확인하세요.'), 400
        try:
            if payload.get('save', False):
                result = save_scenario(company_id, payload)
            else:
                with db_session() as db:
                    get_or_404(db, Company, company_id)
                    result = build_scenario(db, company_id, payload)
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        return jsonify(result), 201 if payload.get('save', False) else 200
    with db_session() as db:
        get_or_404(db, Company, company_id)
        revisions = db.scalars(select(CalibrationRevision).where(CalibrationRevision.company_id == company_id)
                               .order_by(CalibrationRevision.serial, CalibrationRevision.channel, CalibrationRevision.revision.desc())).all()
        saved = [{key: scenario[key] for key in ('id', 'name', 'mode', 'created_at')}
                 for scenario in list_scenarios(db, company_id)]
        return jsonify(scenarios=saved, revisions=[{key: getattr(revision, key) for key in ('id', 'serial', 'channel', 'revision', 'alpha')} for revision in revisions])


@bp.post('/companies/<int:company_id>/index-comparison')
def index_comparison(company_id):
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error='비교 조건을 확인하세요.'), 400
    try:
        with db_session() as db:
            get_or_404(db, Company, company_id)
            result = build_index_comparison(db, company_id, payload)
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(result)


@bp.get('/companies/<int:company_id>/scenarios/<int:scenario_id>')
def scenario(company_id, scenario_id):
    with db_session() as db:
        found = load_scenario(db, company_id, scenario_id)
        if found is None:
            abort(404)
        return jsonify(found)


@bp.get('/logs/<int:source_id>/download')
def raw_download(source_id):
    with db_session() as db:
        source = get_or_404(db, SourceLog, source_id)
        if source.batch_id is not None:
            _read_source_batch(db, source)
        elif db.scalar(select(CalibrationMember.id).join(CalibrationRevision, CalibrationRevision.id == CalibrationMember.revision_id).where(CalibrationMember.source_id == source.id, CalibrationRevision.company_id == source.company_id).limit(1)) is None:
            abort(404)
        return send_file(BytesIO(source.raw_bytes), download_name=source.filename, as_attachment=True, mimetype='text/csv')


@bp.get('/assets/plotly.js')
def plotly_js():
    return Response(_plotly(), mimetype='application/javascript', headers={'Cache-Control': 'public, max-age=86400'})


@lru_cache(maxsize=1)
def _plotly():
    from plotly.offline import get_plotlyjs
    return get_plotlyjs()


def _export_pairs(db, args):
    selectors = [(name, _int(args.get(name))) for name in ('batch_id', 'run_id', 'company_id') if args.get(name)]
    if len(selectors) != 1:
        abort(400)
    key, ident = selectors[0]
    if key == 'batch_id':
        b = _read_batch(db, ident)
        items = db.scalars(select(BatchItem).where(BatchItem.batch_id == ident).order_by(BatchItem.id)).all()
        return b.company_id, [(db.get(AnalysisRun, i.run_id) if i.run_id else None, i) for i in items], f'{key}-{ident}'
    if key == 'run_id':
        run = get_or_404(db, AnalysisRun, ident)
        _read_source_batch(db, get_or_404(db, SourceLog, run.source_id))
        return run.company_id, [(run, None)], f'{key}-{ident}'
    runs = db.scalars(select(AnalysisRun).join(SourceLog, SourceLog.id == AnalysisRun.source_id).join(Batch, Batch.id == SourceLog.batch_id)
                      .where(AnalysisRun.company_id == ident, SourceLog.company_id == ident, *_visible_batches(db, ident)).order_by(AnalysisRun.id)).all()
    return ident, [(r, None) for r in runs], f'{key}-{ident}'


def _selected_export_pairs(db, args):
    cid = _int(args.get('company_id'))
    if cid is None:
        abort(400)
    get_or_404(db, Company, cid)
    item_ids = list(dict.fromkeys(_int(i) for i in args.getlist('item_ids')))
    run_ids = list(dict.fromkeys(_int(i) for i in args.getlist('run_ids')))
    if not (item_ids or run_ids) or (item_ids and run_ids) or len(item_ids)+len(run_ids)>2000:
        abort(400)
    pairs = []
    for ident in item_ids:
        item = get_or_404(db, BatchItem, ident)
        if _read_batch(db, item.batch_id).company_id != cid:
            abort(400)
        pairs.append((db.get(AnalysisRun, item.run_id) if item.run_id else None, item))
    for ident in run_ids:
        run = get_or_404(db, AnalysisRun, ident)
        if run.company_id != cid:
            abort(400)
        _read_source_batch(db, get_or_404(db, SourceLog, run.source_id))
        pairs.append((run, None))
    return cid, pairs, f'selected-{cid}'


@bp.route('/exports', methods=['GET', 'POST'])
def export_results():
    args = request.form if request.method == 'POST' else request.args
    fmt = args.get('format', 'csv')
    view, setting_id = _view(args.get('view', 'stored'))
    if fmt not in ('csv', 'xlsx'):
        abort(400)
    with db_session() as db:
        cid, pairs, label = _selected_export_pairs(db, args) if request.method == 'POST' else _export_pairs(db, args)
        company = get_or_404(db, Company, cid)
        setting = None
        derived = {}
        if setting_id is not None:
            setting = db.scalar(
                select(SettingRevision).where(
                    SettingRevision.id == setting_id,
                    SettingRevision.company_id == cid,
                )
            )
            if setting is None:
                abort(404)
            derived = _derived_by_run(
                db,
                [run.id for run, _item in pairs if run is not None],
                setting_id,
            )
        rows = []
        for run, item in pairs:
            source_id = run.source_id if run else item.source_id
            source = db.get(SourceLog, source_id) if source_id else None
            batch = _read_batch(db, item.batch_id) if item else _read_source_batch(db, source)
            experimental = get_default_experimental(db, run.id) if run else None
            selected_derived = None
            if setting is not None:
                selected_derived = next(iter(derived.get(run.id, [])), _missing_derived(setting)) if run else _missing_derived(setting)
            rows.append(record(run, source, company, item, batch=batch, view=view, experimental=experimental, derived=selected_derived))
        payload, mime = export(rows, fmt, include_derived=setting_id is not None)
        return send_file(BytesIO(payload), mimetype=mime, as_attachment=True, download_name=f'indexcal-{label}.{fmt}')
