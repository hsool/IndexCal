import hashlib
import json
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from io import BytesIO

from flask import Blueprint, Response, abort, current_app, flash, jsonify, redirect, render_template, request, send_file, url_for, session
from sqlalchemy import case, func, select, update

from .db import db_session, write_session
from .models import Company, SourceLog, Batch, BatchItem, BatchManifest, BatchManifestSlot, BatchSlotAttempt, BatchReflection, CalibrationRevision, CalibrationMember, AnalysisRun, ExperimentalIndex, SharedCopy, DerivedResult, RecalculationJob, SettingRevision, BasisRevision, CompanyBasisState, utc_now
from .auth import create_company, unlock, lock, rotate_password, can_write
from .services import fill_batch_slot, set_batch_visibility, publish_manual, publish_blank, publish_basis_parameters, get_default_experimental
from .basis_rollout import (
    BasisRolloutConflict,
    get_basis_progress_snapshot,
)
from .comparison import (
    COMPARISON_REFRESH_MESSAGE,
    ComparisonSelectionChanged,
    build_comparison_workspace,
    comparison_detail as build_comparison_detail,
    select_comparison_rows,
)
from .batch_manifest import (
    ManifestConflict,
    ManifestRequestNotFound,
    SlotAttemptConflict,
    accept_batch_manifest,
    get_batch_manifest,
    get_batch_slot_attempt,
    retry_batch_slot,
)
from .exports import ANALYSIS_BASE_COLUMNS, ANALYSIS_COLUMNS, export, export_comparison, project, record
from .scenarios import load_scenario, uncorrected_view, review_warnings
from .notebook import (
    NotebookEditConflict,
    classify_notebook_batches,
    get_batch_notebook,
    get_company_notebook,
    sample_label,
    save_batch_notebook,
    save_notebook_profile,
)
from .shared_records import (
    SharedRegistrationConflict,
    create_review,
    get_shared_download,
    get_shared_snapshot,
    list_shared_records,
    preview_comparison_shared_copies,
    register_comparison_shared_copies,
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


_FAILURE_CATEGORY_LABELS = {
    'analysis_failed': '원 분석 실패',
    'calculation_failed': '계산 실패',
    'infrastructure': '인프라 재시도',
    'invalid_input': '입력 처리 불가',
    'legacy_failure': '레거시 실패',
    'source_only_failure': '원본만 남은 실패',
    'source_missing': '원본 없음',
    'superseded': '대표 시도 대체',
    'upload_expired': '업로드 기한 만료',
    'upload_failed': '업로드 실패',
    'upload_interrupted': '업로드 중단',
}


def _basis_context(db, company_id, *, include_settings=False):
    state = db.get(CompanyBasisState, company_id)
    if state is None:
        raise RuntimeError('연구실 계산 기준 상태가 없습니다.')
    initializing = state.comparison_ready != 1
    if initializing:
        lock_reason = (
            '초기 비교 백필이 진행 중이므로 γ·λ 및 α 등록이 잠겨 있습니다.'
        )
    elif state.candidate_basis_id is not None:
        lock_reason = (
            '후보 판본 재계산과 원자 전환이 진행 중이므로 '
            '추가 설정 등록이 잠겨 있습니다.'
        )
    else:
        lock_reason = None
    context = {
        'confirmed': {'id': state.confirmed_basis_id},
        'candidate': (
            {'id': state.candidate_basis_id}
            if state.candidate_basis_id is not None
            else None
        ),
        'initializing': initializing,
        'comparison_ready': not initializing,
        'settings_change_allowed': (
            not initializing and state.candidate_basis_id is None
        ),
        'lock_reason': lock_reason,
    }
    if not include_settings:
        return context

    confirmed = db.get(BasisRevision, state.confirmed_basis_id)
    candidate = (
        db.get(BasisRevision, state.candidate_basis_id)
        if state.candidate_basis_id is not None
        else None
    )
    if confirmed is None or (
        state.candidate_basis_id is not None and candidate is None
    ):
        raise RuntimeError('연구실 계산 기준 판본이 없습니다.')
    confirmed_calibration_ids = {
        item['revision_id'] for item in confirmed.calibrations
    }
    candidate_calibration_ids = (
        {item['revision_id'] for item in candidate.calibrations}
        if candidate is not None
        else set()
    )
    context.update({
        'confirmed': confirmed,
        'candidate': candidate,
        'confirmed_calibration_ids': confirmed_calibration_ids,
        'candidate_calibration_ids': candidate_calibration_ids,
        'candidate_calibration_changes': (
            candidate_calibration_ids - confirmed_calibration_ids
        ),
    })
    return context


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


def _manifest_payload(receipt):
    with db_session() as db:
        batch = get_or_404(db, Batch, receipt.batch_id)
        rows = _batch_rows(db, receipt.batch_id)
    row_by_item = {row['item_id']: row for row in rows}
    return {
        'batch_id': receipt.batch_id,
        'company_id': receipt.company_id,
        'request_key': receipt.request_key,
        'fingerprint': receipt.fingerprint,
        'basis_id': receipt.basis_id,
        'analyte': receipt.analyte,
        'initial_memo': receipt.initial_memo,
        'initial_notebook': receipt.initial_notebook,
        'created': receipt.created,
        'url': url_for('web.batch', batch_id=receipt.batch_id),
        'manifest_url': url_for(
            'web.batch_manifest', batch_id=receipt.batch_id
        ),
        'fill_url': url_for(
            'web.fill_manifest_slot', batch_id=receipt.batch_id
        ),
        'retry_url': url_for(
            'web.retry_manifest_slot', batch_id=receipt.batch_id
        ),
        'display_time': batch_time(batch.created_at),
        'slots': [
            {
                'slot_id': slot.slot_id,
                'batch_item_id': slot.batch_item_id,
                'ordinal': slot.ordinal,
                'slot_key': slot.slot_key,
                'filename': slot.filename,
                'size': slot.expected_size,
                'sha256': slot.expected_sha256,
                'concentration': slot.concentration,
                'unit': slot.concentration_unit,
                'current_attempt_id': slot.current_attempt_id,
                'attempt_generation': slot.attempt_generation,
                'status': slot.attempt_status,
                'attempt_request_key': slot.attempt_request_key,
                'previous_attempt_id': slot.previous_attempt_id,
                'receive_expires_at': slot.receive_expires_at,
                'lease_expires_at': slot.lease_expires_at,
                'deadline_kind': slot.deadline_kind,
                'deadline_expires_at': slot.deadline_expires_at,
                'deadline_expired': slot.deadline_expired,
                'fill_permitted': slot.fill_permitted,
                'retry_permitted': slot.retry_permitted,
                'error': row_by_item.get(slot.batch_item_id, {}).get('error'),
            }
            for slot in receipt.slots
        ],
        'rows': rows,
    }


def _manifest_company(batch_id):
    with db_session() as db:
        batch = _read_batch(db, batch_id)
        if not can_write(db, batch.company_id):
            abort(403)
        return batch.company_id


def _manifest_not_found(error):
    return str(error) in {
        'batch manifest not found',
        'batch manifest slot not found',
    }


@bp.get('/')
def home():
    with db_session() as db:
        companies = db.scalars(select(Company).order_by(Company.name)).all()
        return render_template('home.html', companies=companies)


@bp.get('/shared')
def shared():
    with db_session() as db:
        navigation = _shared_navigation_context(db)
        navigation_company = navigation['navigation_company']
        basis = (
            _basis_context(db, navigation_company.id)
            if navigation_company is not None
            else None
        )
        return render_template(
            'shared.html',
            active_tab='shared',
            basis=basis,
            **navigation,
        )


@bp.get('/shared/records')
def shared_records():
    try:
        with db_session() as db:
            return jsonify(list_shared_records(
                db,
                request.args.get('analyte'),
                request.args.get('concentration'),
                request.args.get('unit'),
                request.args.get('company_id'),
            ))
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
        return render_template(
            'company.html',
            **_company_context(db, company_id),
            active_tab='settings',
            basis=_basis_context(db, company_id, include_settings=True),
            calibration_rows=_calibration_rows(db, company_id),
        )


@bp.get('/companies/<int:company_id>/basis-progress')
def basis_progress(company_id):
    with db_session() as db:
        get_or_404(db, Company, company_id)
        include_hidden = can_write(db, company_id)
        progress = get_basis_progress_snapshot(
            db,
            company_id=company_id,
            include_hidden=include_hidden,
        )
        failure_order = tuple(_FAILURE_CATEGORY_LABELS)
        failure_codes = failure_order + tuple(
            sorted(set(progress.failure_counts) - set(failure_order))
        )
        return jsonify(
            company_id=progress.company_id,
            confirmed_basis_id=progress.confirmed_basis_id,
            comparison_ready=progress.comparison_ready,
            scope='editable' if include_hidden else 'public',
            kind=progress.kind,
            target_basis_id=progress.target_basis_id,
            phase=progress.phase,
            discovered=progress.discovered,
            total=progress.total,
            completed=progress.completed,
            remaining=progress.remaining,
            failed=progress.failed,
            retrying=progress.retrying,
            failure_counts=[
                {
                    'code': code,
                    'label': _FAILURE_CATEGORY_LABELS.get(code, code),
                    'count': progress.failure_counts[code],
                }
                for code in failure_codes
                if progress.failure_counts.get(code)
            ],
            cutover_at=progress.cutover_at,
        )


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


@bp.post('/companies/<int:company_id>/basis-parameters')
def basis_parameters(company_id):
    _check_write(company_id)
    try:
        gamma = float(request.form.get('gamma', ''))
        soft_lambda = float(request.form.get('soft_lambda', ''))
    except (TypeError, ValueError) as exc:
        raise ValueError('γ와 λ 값을 확인하세요.') from exc
    try:
        publish_basis_parameters(
            company_id,
            gamma=gamma,
            soft_lambda=soft_lambda,
        )
    except BasisRolloutConflict as exc:
        return render_template('error.html', message=str(exc)), 409
    flash('γ·λ 후보 판본을 등록했습니다. 재계산 진행을 확인하세요.')
    return redirect(
        url_for('web.company', company_id=company_id, _anchor='basis-rollout')
    )


def _recent_batches(db, company_id):
    return db.scalars(select(Batch).where(*_visible_batches(db, company_id)).order_by(Batch.id.desc())).all()


def _summary_columns(*, concentration=None):
    r, s = AnalysisRun, SourceLog
    e = ExperimentalIndex
    if concentration is None:
        concentration = case((r.id.is_(None), s.concentration), else_=r.concentration)
    return (r.id.label('run_id'), s.id.label('source_id'), s.serial.label('serial'), s.channel.label('channel'), s.observed_start.label('observed_start'),
            concentration.label('concentration'),
            r.alpha.label('alpha'), r.created_at.label('created_at'),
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
    manifest, slot = BatchManifest, BatchManifestSlot
    concentration = case((manifest.batch_id.is_not(None), slot.concentration),
                         (r.id.is_(None), s.concentration), else_=r.concentration)
    unit = case((manifest.batch_id.is_not(None), slot.concentration_unit), else_='pg/mL')
    stmt = (select(item.id.label('item_id'), item.batch_id, Batch.visibility.label('batch_visibility'), item.filename, item.status, item.error,
                   manifest.analyte, manifest.basis_id, unit.label('concentration_unit'),
                   *_summary_columns(concentration=concentration))
            .select_from(item).join(Batch, Batch.id == item.batch_id).outerjoin(r, r.id == item.run_id).outerjoin(s, s.id == item.source_id)
            .outerjoin(manifest, manifest.batch_id == item.batch_id)
            .outerjoin(slot, (slot.batch_id == item.batch_id) & (slot.batch_item_id == item.id))
            .outerjoin(ExperimentalIndex, (ExperimentalIndex.run_id == r.id) & (ExperimentalIndex.method_version == METHOD_VERSION))
            .where(item.batch_id == batch_id).order_by(item.id))
    return _serialize_rows(db, stmt)


_MAX_REFLECTION_LENGTH = 20_000


def _reflection_payload(db, batch_id):
    reflection = db.get(BatchReflection, batch_id)
    if reflection is None:
        return {'text': '', 'version': 0}
    return {'text': reflection.text, 'version': reflection.version}


def _reflection_submission():
    if request.is_json:
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            raise ValueError('고찰 요청은 JSON 객체여야 합니다.')
        if set(data) != {'text', 'version'}:
            raise ValueError('고찰 요청에는 text와 version만 필요합니다.')
    else:
        if set(request.form) - {'csrf_token', 'text', 'version'}:
            raise ValueError('고찰 요청에 지원하지 않는 필드가 있습니다.')
        if 'text' not in request.form or 'version' not in request.form:
            raise ValueError('고찰 요청에는 text와 version이 필요합니다.')
        data = {
            'text': request.form['text'],
            'version': request.form['version'],
        }

    text = data['text']
    if not isinstance(text, str):
        raise ValueError('고찰은 텍스트여야 합니다.')
    if len(text) > _MAX_REFLECTION_LENGTH:
        raise ValueError(
            f'고찰은 {_MAX_REFLECTION_LENGTH:,}자 이하여야 합니다.'
        )
    if any(
        character == '\x00'
        or ord(character) in {0xFFFE, 0xFFFF}
        or 0xD800 <= ord(character) <= 0xDFFF
        for character in text
    ):
        raise ValueError('고찰에 지원하지 않는 문자가 있습니다.')

    raw_version = data['version']
    if request.is_json:
        if isinstance(raw_version, bool) or not isinstance(raw_version, int):
            raise ValueError('고찰 판본이 올바르지 않습니다.')
        version = raw_version
    else:
        try:
            version = int(raw_version)
        except (TypeError, ValueError, OverflowError):
            raise ValueError('고찰 판본이 올바르지 않습니다.') from None
    if not 0 <= version <= (1 << 63) - 2:
        raise ValueError('고찰 판본이 올바르지 않습니다.')
    return text, version


def _analysis_view(db, company_id, current_batch=None):
    ctx = _company_context(db, company_id)
    dashboard_rows = _batch_rows(db, current_batch.id) if current_batch else []
    reflection = (
        _reflection_payload(db, current_batch.id)
        if current_batch is not None
        else None
    )
    manifest = None
    if current_batch is not None and ctx['writable']:
        try:
            manifest = get_batch_manifest(
                company_id, batch_id=current_batch.id
            )
        except ValueError as exc:
            if not _manifest_not_found(exc):
                raise
    return render_template('analysis.html', **ctx, active_tab='analysis', batch=current_batch, batches=_recent_batches(db, company_id),
                           manifest=manifest,
                           manifest_errors={
                               row['item_id']: row['error']
                               for row in dashboard_rows if row['error']
                           },
                           basis=_basis_context(db, company_id),
                           reflection=reflection,
                           dashboard_rows=dashboard_rows)


@bp.route('/companies/<int:company_id>/analysis', methods=['GET', 'POST'])
def analysis(company_id):
    if request.method == 'POST':
        _check_write(company_id)
        abort(405)
    with db_session() as db:
        get_or_404(db, Company, company_id)
        return _analysis_view(db, company_id)


@bp.post('/companies/<int:company_id>/batches')
def create_batch(company_id):
    _check_write(company_id)
    abort(405)


@bp.route('/companies/<int:company_id>/batch-manifests',
          methods=['GET', 'POST'])
def batch_manifests(company_id):
    _int(company_id)
    _check_write(company_id)
    if request.method != 'POST':
        request_key = request.args.get('request_key')
        if not request_key:
            return jsonify(error='request_key is required'), 400
        try:
            receipt = get_batch_manifest(
                company_id, request_key=request_key
            )
        except ManifestRequestNotFound as exc:
            return jsonify(error=str(exc), code='request_key_not_found'), 404
        except ValueError as exc:
            status = 404 if _manifest_not_found(exc) else 400
            return jsonify(error=str(exc)), status
        return jsonify(_manifest_payload(receipt))

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error='batch manifest must be an object'), 400
    allowed = {'request_key', 'analyte', 'memo', 'notebook', 'slots'}
    if set(payload) - allowed:
        return jsonify(error='batch manifest contains unsupported fields'), 400
    if allowed - set(payload):
        return jsonify(error='batch manifest metadata is incomplete'), 400
    try:
        receipt = accept_batch_manifest(
            company_id,
            payload['request_key'],
            analyte=payload['analyte'],
            memo=payload['memo'],
            slots=payload['slots'],
            notebook=payload['notebook'],
        )
    except RecursionError:
        return jsonify(error='JSON nesting is too deep'), 400
    except ManifestConflict as exc:
        return jsonify(error=str(exc)), 409
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(_manifest_payload(receipt)), 201 if receipt.created else 200


@bp.get('/batches/<int:batch_id>/manifest')
def batch_manifest(batch_id):
    company_id = _manifest_company(batch_id)
    try:
        receipt = get_batch_manifest(company_id, batch_id=batch_id)
    except ValueError as exc:
        status = 404 if _manifest_not_found(exc) else 400
        return jsonify(error=str(exc)), status
    return jsonify(_manifest_payload(receipt))


@bp.post('/batches/<int:batch_id>/manifest/slots/fill')
def fill_manifest_slot(batch_id):
    company_id = _manifest_company(batch_id)
    try:
        if set(request.form) - {'csrf_token', 'slot_key', 'attempt_id'}:
            raise ValueError('slot fill contains unsupported fields')
        if set(request.files) != {'file'}:
            raise ValueError('slot fill requires exactly one file field')
        slot_key = request.form.get('slot_key')
        attempt_id = _int(request.form.get('attempt_id'))
        if not slot_key or attempt_id is None:
            raise ValueError('slot_key and attempt_id are required')
        uploads = request.files.getlist('file')
        if len(uploads) != 1 or not uploads[0].filename:
            raise ValueError('exactly one slot file is required')
        raw = uploads[0].stream.read(
            min(
                current_app.config['MAX_FILE_BYTES'],
                current_app.config['MAX_BATCH_BYTES'],
            ) + 1
        )
        limit = min(
            current_app.config['MAX_FILE_BYTES'],
            current_app.config['MAX_BATCH_BYTES'],
        )
        if len(raw) > limit:
            raise ValueError('업로드 파일 용량 제한을 초과했습니다.')
        manifest = get_batch_manifest(company_id, batch_id=batch_id)
        slot = next(
            (value for value in manifest.slots if value.slot_key == slot_key),
            None,
        )
        if slot is None:
            raise ValueError('batch manifest slot not found')
        result = fill_batch_slot(
            company_id,
            batch_id,
            slot.slot_key,
            attempt_id,
            filename=(
                uploads[0].filename
                if slot.attempt_generation == 1
                else slot.filename
            ),
            sha256=hashlib.sha256(raw).hexdigest(),
            raw=raw,
            worker_id='web',
        )
    except SlotAttemptConflict as exc:
        return jsonify(error=str(exc)), 409
    except ValueError as exc:
        response = {'error': str(exc)}
        try:
            response['manifest'] = _manifest_payload(
                get_batch_manifest(company_id, batch_id=batch_id)
            )
        except ValueError:
            pass
        return jsonify(response), 404 if _manifest_not_found(exc) else 400
    receipt = get_batch_manifest(company_id, batch_id=batch_id)
    response = _manifest_payload(receipt)
    response['result'] = {
        'batch_id': result.batch_id,
        'slot_id': result.slot_id,
        'slot_key': result.slot_key,
        'attempt_id': result.attempt_id,
        'source_id': result.source_id,
        'run_id': result.run_id,
        'status': result.status,
        'created': result.created,
    }
    return jsonify(response), 201 if result.created else 200


def _slot_attempt_payload(result):
    return {
        'batch_id': result.batch_id,
        'slot_id': result.slot_id,
        'slot_key': result.slot_key,
        'batch_item_id': result.batch_item_id,
        'attempt_id': result.attempt_id,
        'previous_attempt_id': result.previous_attempt_id,
        'generation': result.generation,
        'status': result.status,
        'request_key': result.request_key,
        'receive_expires_at': result.receive_expires_at,
        'lease_expires_at': result.lease_expires_at,
        'deadline_kind': result.deadline_kind,
        'deadline_expires_at': result.deadline_expires_at,
        'deadline_expired': result.deadline_expired,
        'is_current': result.is_current,
        'fill_permitted': result.fill_permitted,
        'retry_permitted': result.retry_permitted,
        'created': result.created,
    }


@bp.route('/batches/<int:batch_id>/manifest/slots/retry',
          methods=['GET', 'POST'])
def retry_manifest_slot(batch_id):
    company_id = _manifest_company(batch_id)
    if request.method != 'POST':
        slot_key = request.args.get('slot_key')
        request_key = request.args.get('request_key')
        if not slot_key or not request_key:
            return jsonify(
                error='slot_key and request_key are required'
            ), 400
        try:
            result = get_batch_slot_attempt(
                company_id,
                batch_id,
                slot_key,
                request_key=request_key,
            )
        except ManifestRequestNotFound as exc:
            return jsonify(error=str(exc), code='request_key_not_found'), 404
        except ValueError as exc:
            missing = _manifest_not_found(exc)
            return jsonify(error=str(exc)), 404 if missing else 400
        return jsonify(_slot_attempt_payload(result))
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or set(payload) != {
        'slot_key', 'request_key', 'expected_attempt_id'
    }:
        return jsonify(error='slot retry metadata is incomplete'), 400
    try:
        result = retry_batch_slot(
            company_id,
            batch_id,
            payload['slot_key'],
            request_key=payload['request_key'],
            expected_attempt_id=payload['expected_attempt_id'],
        )
    except SlotAttemptConflict as exc:
        return jsonify(error=str(exc)), 409
    except ValueError as exc:
        return jsonify(error=str(exc)), 404 if _manifest_not_found(exc) else 400
    return jsonify(_slot_attempt_payload(result)), 201 if result.created else 200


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
        except NotebookEditConflict as exc:
            return jsonify(
                error=str(exc), code='notebook_edit_conflict'
            ), 409
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
    with db_session() as db:
        batch = _read_batch(db, batch_id)
        data = get_batch_notebook(db, batch.id)
        if request.args.get('view') == 'summary':
            return render_template('notebook_read.html', notebook=data, sample_label=sample_label)
        return jsonify(data)


@bp.route('/batches/<int:batch_id>/reflection', methods=['GET', 'POST'])
def batch_reflection(batch_id):
    _int(batch_id)
    if request.method != 'POST':
        with db_session() as db:
            batch = _read_batch(db, batch_id)
            return jsonify(_reflection_payload(db, batch.id))

    with db_session() as db:
        batch = _read_batch(db, batch_id)
        if not can_write(db, batch.company_id):
            abort(403)

    try:
        text, expected_version = _reflection_submission()
    except RecursionError:
        error = 'JSON nesting is too deep'
        if request.is_json:
            return jsonify(error=error), 400
        return render_template('error.html', message=error), 400
    except ValueError as exc:
        if request.is_json:
            return jsonify(error=str(exc)), 400
        return render_template('error.html', message=str(exc)), 400

    conflict = None
    with write_session() as db:
        batch = _read_batch(db, batch_id)
        if not can_write(db, batch.company_id):
            abort(403)
        current = db.get(BatchReflection, batch.id)
        current_version = current.version if current is not None else 0
        if current_version != expected_version:
            conflict = _reflection_payload(db, batch.id)
        elif current is None:
            current = BatchReflection(
                batch_id=batch.id,
                text=text,
                version=1,
                created_at=utc_now(),
                updated_at=utc_now(),
            )
            db.add(current)
        else:
            updated = db.execute(
                update(BatchReflection)
                .where(
                    BatchReflection.batch_id == batch.id,
                    BatchReflection.version == expected_version,
                )
                .values(
                    text=text,
                    version=expected_version + 1,
                    updated_at=utc_now(),
                )
            )
            if updated.rowcount != 1:
                conflict = _reflection_payload(db, batch.id)

    if conflict is not None:
        message = (
            '다른 사용자가 먼저 고찰을 저장했습니다. '
            '현재 내용을 확인한 뒤 다시 편집하세요.'
        )
        if request.is_json:
            return jsonify(error=message, **conflict), 409
        flash(message, 'error')
        with db_session() as db:
            batch = _read_batch(db, batch_id)
            return _analysis_view(db, batch.company_id, batch), 409

    result = {'text': text, 'version': expected_version + 1}
    if request.is_json:
        return jsonify(result)
    flash('배치 고찰을 저장했습니다.')
    return redirect(url_for('web.batch', batch_id=batch_id), code=303)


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
        batch = _read_batch(db, batch_id)
        if not can_write(db, batch.company_id):
            abort(403)
    try:
        if request.is_json:
            payload = request.get_json(silent=True)
        else:
            required = ('memo', 'notebook_version', 'memo_version')
            if any(len(request.form.getlist(key)) != 1 for key in required):
                raise ValueError(
                    'memo requires memo, notebook_version, and memo_version'
                )
            notebook_version = request.form['notebook_version']
            payload = {
                'memo': request.form['memo'],
                'notebook_version': (
                    None if notebook_version == '' else _int(notebook_version)
                ),
                'memo_version': request.form['memo_version'],
            }
        result = save_batch_notebook(batch_id, payload)
    except RecursionError:
        return jsonify(error='JSON nesting is too deep'), 400
    except NotebookEditConflict as exc:
        return jsonify(error=str(exc), code='notebook_edit_conflict'), 409
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(result)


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
        company_id = _read_batch(db, batch_id).company_id
    if request.method == 'POST':
        _check_write(company_id)
        abort(405)
    with db_session() as db:
        _read_batch(db, batch_id)
        rows = _batch_rows(db, batch_id)
    return jsonify(batch_id=batch_id, item_ids=[], rows=rows)


@bp.get('/batches/<int:batch_id>')
def batch(batch_id):
    with db_session() as db:
        b = _read_batch(db, batch_id)
        return _analysis_view(db, b.company_id, b)


def _run_measurement(db, run, source, batch):
    slot = db.scalar(
        select(BatchManifestSlot)
        .join(BatchSlotAttempt, BatchSlotAttempt.slot_id == BatchManifestSlot.id)
        .where(
            BatchSlotAttempt.run_id == run.id,
            BatchSlotAttempt.source_id == source.id,
            BatchManifestSlot.batch_id == batch.id,
        )
    )
    if slot is not None:
        return slot.concentration, slot.concentration_unit
    if db.get(BatchManifest, batch.id) is not None:
        return None, None
    return run.concentration, 'pg/mL'


@bp.get('/runs/<int:run_id>')
def run(run_id):
    with db_session() as db:
        item = get_or_404(db, AnalysisRun, run_id)
        source = get_or_404(db, SourceLog, item.source_id)
        source_batch = _read_source_batch(db, source)
        analysis_concentration, analysis_concentration_unit = _run_measurement(
            db, item, source, source_batch
        )
        ctx = _company_context(db, item.company_id)
        revisions = db.scalars(select(CalibrationRevision).where(CalibrationRevision.company_id == item.company_id, CalibrationRevision.serial == source.serial, CalibrationRevision.channel == source.channel).order_by(CalibrationRevision.id.desc())).all()
        history = db.scalars(select(AnalysisRun).where(AnalysisRun.source_id == source.id).order_by(AnalysisRun.id.desc())).all()
        view, setting_id = _view(request.args.get('view', 'raw'))
        derived_versions = _derived_by_run(db, [item.id])[item.id]
        selected_derived = _derived_selection(db, item, setting_id, derived_versions) if setting_id else None
        projection = project(item, get_default_experimental(db, item.id), view, selected_derived)
        result = projection['result']
        raw_unavailable = projection['error'] is not None and view == 'raw'
        basis = _basis_context(db, item.company_id)
        result_export_ready = basis['comparison_ready']
        stored_result = item.result if isinstance(item.result, dict) else {}
        return render_template('run.html', **ctx, active_tab='analysis', basis=basis, run=item, source=source, revisions=revisions, history=history,
                               result=result, result_view=view, raw_unavailable=raw_unavailable, display_warnings=projection['display_warnings'],
                               experimental=projection['experimental'], base_experimental=projection['base_experimental'], derived_versions=derived_versions,
                               selected_derived=selected_derived, display_alpha=projection['alpha'],
                               display_alpha_mode=projection['alpha_mode'], display_revision_id=projection['revision_id'],
                               projection_error=projection['error'],
                               result_export_ready=result_export_ready,
                               analysis_concentration=analysis_concentration,
                               analysis_concentration_unit=analysis_concentration_unit,
                               stored_alpha=item.alpha,
                               stored_curves=stored_result.get('curves'))


@bp.get('/runs/<int:run_id>/focus')
def run_focus(run_id):
    with db_session() as db:
        item = get_or_404(db, AnalysisRun, run_id)
        source = get_or_404(db, SourceLog, item.source_id)
        _read_source_batch(db, source)
        view, setting_id = _view(request.args.get('view', 'raw'))
        selected_derived = _derived_selection(db, item, setting_id) if setting_id else None
        projection = project(item, get_default_experimental(db, item.id), view, selected_derived)
        stored_result = item.result if isinstance(item.result, dict) else {}
        return jsonify(
            run_id=item.id,
            filename=source.filename,
            result=projection['result'],
            stored_alpha=item.alpha,
            stored_curves=stored_result.get('curves'),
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
        company_id = previous.company_id
    _check_write(company_id)
    abort(405)


@bp.post('/logs/<int:source_id>/concentration')
def concentration(source_id):
    with db_session() as db:
        source = get_or_404(db, SourceLog, source_id)
        _read_source_batch(db, source)
        company_id = source.company_id
    _check_write(company_id)
    abort(405)


def _calibration_rows(db, company_id):
    revisions = db.scalars(select(CalibrationRevision).where(CalibrationRevision.company_id == company_id).order_by(CalibrationRevision.id.desc())).all()
    return [(revision, db.scalars(select(CalibrationMember).where(CalibrationMember.revision_id == revision.id)).all())
            for revision in revisions]


@bp.route('/companies/<int:company_id>/calibrations', methods=['GET', 'POST'])
def calibrations(company_id):
    if request.method != 'POST':
        return redirect(
            url_for(
                'web.company',
                company_id=company_id,
                _anchor='channel-calibrations',
            )
        )
    _check_write(company_id)
    try:
        kind = request.form.get('kind')
        if kind == 'manual':
            publish_manual(company_id, None, request.form.get('serial', ''), request.form.get('channel', ''), request.form.get('alpha'), request.form.get('reason', ''))
        elif kind == 'blank':
            publish_blank(company_id, None, _uploads(False))
        else:
            raise ValueError('지원하지 않는 보정 등록 방식입니다.')
    except BasisRolloutConflict as exc:
        return render_template('error.html', message=str(exc)), 409
    flash('α 후보 변경을 등록했습니다. 재계산 진행을 확인하세요.')
    return redirect(
        url_for('web.company', company_id=company_id, _anchor='basis-rollout')
    )


@bp.get('/companies/<int:company_id>/comparison')
def comparison(company_id):
    with db_session() as db:
        ctx = _company_context(db, company_id)
        filters = {
            key: request.args.get(key, '')
            for key in ('batch_id', 'serial', 'channel', 'period', 'analyte')
        }
        if filters['period'] not in ('', 'all', '7', '30', '90'):
            abort(400)
        if filters['batch_id']:
            filters['batch_id'] = _int(filters['batch_id'])
        workspace = build_comparison_workspace(
            db,
            company_id=company_id,
            include_hidden=ctx['writable'],
            filters=filters,
        )
        options = workspace['filter_options']
        return render_template(
            'comparison.html',
            **ctx,
            active_tab='comparison',
            comparison_workspace=workspace,
            comparison_export_url=url_for(
                'web.comparison_export', company_id=company_id
            ),
            dashboard_rows=workspace['rows'],
            filter_values=filters,
            batches=_recent_batches(db, company_id),
            serials=options['serials'],
            channels=options['channels'],
            analyte_options=options['analytes'],
            has_unassigned_analyte=options['has_unassigned_analyte'],
            basis=_basis_context(db, company_id),
        )


@bp.get('/companies/<int:company_id>/comparison/detail')
def comparison_detail(company_id):
    try:
        selection = json.loads(request.args.get('selection', ''))
    except (TypeError, ValueError, RecursionError):
        abort(400)
    try:
        with db_session() as db:
            get_or_404(db, Company, company_id)
            detail = build_comparison_detail(
                db,
                company_id=company_id,
                include_hidden=can_write(db, company_id),
                selection=selection,
            )
    except ComparisonSelectionChanged:
        return jsonify(error=COMPARISON_REFRESH_MESSAGE), 409
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(detail)


def _comparison_share_selections():
    payload = request.get_json(silent=True) if request.is_json else None
    if not isinstance(payload, dict) or set(payload) != {'selections'}:
        raise ValueError('공동 등록 요청을 확인하세요.')
    return payload['selections']


def _comparison_share_review_urls(preview):
    for batch in preview.get('batches', []):
        batch['review_url'] = url_for(
            'web.batch',
            batch_id=batch['batch_id'],
            _anchor='batch-review-panel',
        )
    return preview


@bp.post('/companies/<int:company_id>/comparison/share/preview')
def comparison_share_preview(company_id):
    try:
        selections = _comparison_share_selections()
        with db_session() as db:
            get_or_404(db, Company, company_id)
            preview = preview_comparison_shared_copies(
                db,
                company_id=company_id,
                selections=selections,
            )
    except RecursionError:
        return jsonify(
            code='invalid_request',
            error='JSON nesting is too deep',
        ), 400
    except PermissionError:
        return jsonify(
            code='write_permission_required',
            error='연구실 수정 권한이 필요합니다.',
        ), 403
    except ComparisonSelectionChanged:
        return jsonify(
            code='comparison_selection_changed',
            error=COMPARISON_REFRESH_MESSAGE,
        ), 409
    except ValueError as exc:
        return jsonify(code='invalid_request', error=str(exc)), 400
    return jsonify(_comparison_share_review_urls(preview))


@bp.post('/companies/<int:company_id>/comparison/share')
def comparison_share(company_id):
    try:
        selections = _comparison_share_selections()
        with db_session() as db:
            get_or_404(db, Company, company_id)
        result = register_comparison_shared_copies(
            company_id=company_id,
            selections=selections,
        )
    except RecursionError:
        return jsonify(
            code='invalid_request',
            error='JSON nesting is too deep',
        ), 400
    except PermissionError:
        return jsonify(
            code='write_permission_required',
            error='연구실 수정 권한이 필요합니다.',
        ), 403
    except ComparisonSelectionChanged:
        return jsonify(
            code='comparison_selection_changed',
            error=COMPARISON_REFRESH_MESSAGE,
        ), 409
    except SharedRegistrationConflict as exc:
        return jsonify(
            code='shared_registration_unavailable',
            error=str(exc),
            preview=_comparison_share_review_urls(exc.preview),
        ), 409
    except ValueError as exc:
        return jsonify(code='invalid_request', error=str(exc)), 400
    return jsonify(result), 201


@bp.post('/companies/<int:company_id>/comparison/export')
def comparison_export(company_id):
    payload = request.get_json(silent=True) if request.is_json else None
    if payload is not None:
        if not isinstance(payload, dict):
            abort(400)
        fmt = payload.get('format')
        selections = payload.get('selections')
    else:
        fmt = request.form.get('format')
        try:
            selections = json.loads(request.form.get('selections', ''))
        except (TypeError, ValueError, RecursionError):
            selections = None
    if fmt not in ('csv', 'xlsx'):
        abort(400)
    try:
        with db_session() as db:
            get_or_404(db, Company, company_id)
            rows = select_comparison_rows(
                db,
                company_id=company_id,
                include_hidden=can_write(db, company_id),
                selections=selections,
            )
            exported, mime = export_comparison(rows, fmt)
    except ComparisonSelectionChanged:
        return jsonify(error=COMPARISON_REFRESH_MESSAGE), 409
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    return send_file(
        BytesIO(exported),
        mimetype=mime,
        as_attachment=True,
        download_name=f'indexcal-comparison-{company_id}.{fmt}',
    )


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


def _analysis_batch_selector():
    values = (
        request.args.getlist('analysis_batch_id')
        + request.form.getlist('analysis_batch_id')
    )
    if not values:
        return None
    identifiers = {_int(value) for value in values}
    if len(identifiers) != 1:
        abort(400)
    return identifiers.pop()


def _analysis_run_selector():
    values = (
        request.args.getlist('analysis_run_id')
        + request.form.getlist('analysis_run_id')
    )
    if not values:
        return None
    identifiers = {_int(value) for value in values}
    if len(identifiers) != 1:
        abort(400)
    return identifiers.pop()


def _analysis_export_pairs(db, args, batch_id):
    batch = _read_batch(db, batch_id)
    company_id = _int(args.get('company_id'))
    if company_id is not None and company_id != batch.company_id:
        abort(400)
    if any(args.getlist(key) for key in ('batch_id', 'run_id', 'run_ids')):
        abort(400)
    if request.method in ('GET', 'HEAD'):
        if set(args) - {'analysis_batch_id', 'format', 'view'}:
            abort(400)
        items = db.scalars(
            select(BatchItem)
            .where(BatchItem.batch_id == batch.id)
            .order_by(BatchItem.id)
        ).all()
        return (
            batch.company_id,
            [
                (
                    db.get(AnalysisRun, item.run_id)
                    if item.run_id is not None
                    else None,
                    item,
                )
                for item in items
            ],
            f'analysis-batch-{batch.id}',
        )
    item_ids = list(dict.fromkeys(_int(value) for value in args.getlist('item_ids')))
    if not item_ids or len(item_ids) > 2000:
        abort(400)
    pairs = []
    for item_id in item_ids:
        item = get_or_404(db, BatchItem, item_id)
        if item.batch_id != batch.id:
            abort(400)
        run = db.get(AnalysisRun, item.run_id) if item.run_id else None
        if run is not None and (
            run.company_id != batch.company_id
            or item.source_id != run.source_id
        ):
            abort(404)
        pairs.append((run, item))
    return batch.company_id, pairs, f'analysis-batch-{batch.id}'


def _analysis_run_export_pair(db, args, run_id):
    if request.method not in ('GET', 'HEAD'):
        abort(400)
    if set(args) - {'analysis_run_id', 'format', 'view'}:
        abort(400)
    run = get_or_404(db, AnalysisRun, run_id)
    source = get_or_404(db, SourceLog, run.source_id)
    batch = _read_source_batch(db, source)
    if run.company_id != batch.company_id:
        abort(404)
    return run.company_id, [(run, None)], f'analysis-run-{run.id}'


def _export_measurement(db, batch, item, run, source):
    if db.get(BatchManifest, batch.id) is None:
        concentration = run.concentration if run is not None else (
            source.concentration if source is not None else None
        )
        return concentration, 'pg/mL', False

    item_slot = None
    if item is not None:
        item_slot = db.scalar(
            select(BatchManifestSlot).where(
                BatchManifestSlot.batch_id == batch.id,
                BatchManifestSlot.batch_item_id == item.id,
            )
        )

    attempt_slot = None
    if run is not None and source is not None:
        attempt_slot = db.scalar(
            select(BatchManifestSlot)
            .join(
                BatchSlotAttempt,
                BatchSlotAttempt.slot_id == BatchManifestSlot.id,
            )
            .where(
                BatchManifestSlot.batch_id == batch.id,
                BatchSlotAttempt.run_id == run.id,
                BatchSlotAttempt.source_id == source.id,
            )
        )
    elif source is not None:
        attempt_slot = db.scalar(
            select(BatchManifestSlot)
            .join(
                BatchSlotAttempt,
                BatchSlotAttempt.slot_id == BatchManifestSlot.id,
            )
            .where(
                BatchManifestSlot.batch_id == batch.id,
                BatchSlotAttempt.source_id == source.id,
            )
        )

    slot = item_slot if item is not None else attempt_slot
    if (
        slot is None
        or (source is not None and attempt_slot is None)
        or (
            item_slot is not None
            and attempt_slot is not None
            and item_slot.id != attempt_slot.id
        )
    ):
        abort(409, description='분석 배치 슬롯 정보를 사용할 수 없습니다.')
    return slot.concentration, slot.concentration_unit, True


def _require_result_export_ready(db, company_id):
    state = db.get(CompanyBasisState, company_id)
    if state is None:
        abort(404)
    if state.comparison_ready != 1:
        abort(
            409,
            description=(
                '초기 비교 백필 중에는 현재 결과를 내보낼 수 없습니다. '
                '당시 상세와 원본을 이용하세요.'
            ),
        )


@bp.route('/exports', methods=['GET', 'POST'])
def export_results():
    args = request.form if request.method == 'POST' else request.args
    analysis_batch_id = _analysis_batch_selector()
    analysis_run_id = _analysis_run_selector()
    if analysis_batch_id is not None and analysis_run_id is not None:
        abort(400)
    analysis_export = (
        analysis_batch_id is not None or analysis_run_id is not None
    )
    fmt = args.get('format', 'csv')
    view, setting_id = _view(args.get('view', 'stored'))
    if fmt not in ('csv', 'xlsx'):
        abort(400)
    with db_session() as db:
        if analysis_batch_id is not None:
            cid, pairs, label = _analysis_export_pairs(
                db, args, analysis_batch_id
            )
            _require_result_export_ready(db, cid)
        elif analysis_run_id is not None:
            cid, pairs, label = _analysis_run_export_pair(
                db, args, analysis_run_id
            )
            _require_result_export_ready(db, cid)
        elif request.method == 'POST':
            requested_company_id = _int(args.get('company_id'))
            if requested_company_id is None:
                abort(400)
            get_or_404(db, Company, requested_company_id)
            _require_result_export_ready(db, requested_company_id)
            cid, pairs, label = _selected_export_pairs(db, args)
        else:
            cid, pairs, label = _export_pairs(db, args)
            _require_result_export_ready(db, cid)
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
        unit_aware = analysis_export
        for run, item in pairs:
            if item is not None and run is not None and (
                item.run_id != run.id
                or item.source_id != run.source_id
                or run.company_id != cid
            ):
                abort(404)
            source_id = run.source_id if run else item.source_id
            source = db.get(SourceLog, source_id) if source_id else None
            if run is not None and (
                source is None or run.company_id != cid
            ):
                abort(404)
            batch = _read_batch(db, item.batch_id) if item else _read_source_batch(db, source)
            if source is not None and (
                source.company_id != cid
                or source.batch_id != batch.id
            ):
                abort(404)
            concentration, concentration_unit, manifest_measurement = (
                _export_measurement(db, batch, item, run, source)
            )
            unit_aware = unit_aware or manifest_measurement
            experimental = get_default_experimental(db, run.id) if run else None
            selected_derived = None
            if setting is not None:
                selected_derived = next(iter(derived.get(run.id, [])), _missing_derived(setting)) if run else _missing_derived(setting)
            rows.append(record(
                run, source, company, item, batch=batch, view=view,
                experimental=experimental, derived=selected_derived,
                concentration=concentration,
                concentration_unit=concentration_unit,
            ))
        columns = None
        if unit_aware:
            columns = (
                ANALYSIS_COLUMNS
                if setting_id is not None
                else ANALYSIS_BASE_COLUMNS
            )
        payload, mime = export(
            rows,
            fmt,
            include_derived=setting_id is not None,
            columns=columns,
            xml_safe_text=unit_aware,
        )
        return send_file(BytesIO(payload), mimetype=mime, as_attachment=True, download_name=f'indexcal-{label}.{fmt}')
