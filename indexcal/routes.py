from flask import Blueprint, Response, abort, current_app, flash, redirect, render_template, request, send_file, url_for, session
from sqlalchemy import select
from io import BytesIO
from functools import lru_cache

from .db import db_session
from .models import Company, Profile, SourceLog, Batch, BatchItem, CalibrationRevision, CalibrationMember, AnalysisRun
from .auth import create_company, create_profile, rename_profile, unlock, lock, rotate_password, can_write
from .services import upload_analysis, reanalyze, publish_manual, publish_blank, set_concentration
from .exports import export, record

bp = Blueprint('web', __name__)


def get_or_404(db, model, item_id):
    item = db.get(model, item_id)
    if item is None:
        abort(404)
    return item


def _int(value):
    if value in (None, ''):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ValueError('잘못된 식별자') from None


def _company_context(db, company_id):
    company = get_or_404(db, Company, company_id)
    profiles = db.scalars(select(Profile).where(Profile.company_id == company_id).order_by(Profile.name)).all()
    return dict(company=company, profiles=profiles, writable=can_write(db, company_id), selected_profile=session.get('profile_id'))


def _selected_profile():
    return _int(request.form.get('profile_id') if 'profile_id' in request.form else session.get('profile_id'))


def _check_write(company_id):
    with db_session() as db:
        if not can_write(db, company_id):
            abort(403)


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
                         alpha_mode=request.form.get(f'alpha_mode_{i}', 'latest'),
                         revision_id=request.form.get(f'revision_id_{i}') or None,
                         alpha=request.form.get(f'alpha_{i}') or None)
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


@bp.post('/companies')
def company_create():
    password = request.form.get('password', '')
    cid = create_company(request.form.get('name', ''), password)
    unlock(cid, password)
    session.pop('profile_id', None)
    return redirect(url_for('web.company', company_id=cid))


@bp.get('/companies/<int:company_id>')
def company(company_id):
    with db_session() as db:
        ctx = _company_context(db, company_id)
        batches = db.scalars(select(Batch).where(Batch.company_id == company_id).order_by(Batch.id.desc()).limit(50)).all()
        return render_template('company.html', **ctx, batches=batches)


@bp.post('/companies/<int:company_id>/unlock')
def company_unlock(company_id):
    if not unlock(company_id, request.form.get('password', '')):
        flash('잠금 해제 실패 또는 시도 제한', 'error')
    return redirect(url_for('web.company', company_id=company_id))


@bp.post('/companies/<int:company_id>/lock')
def company_lock(company_id):
    lock()
    return redirect(url_for('web.company', company_id=company_id))


@bp.post('/companies/<int:company_id>/password')
def company_password(company_id):
    rotate_password(company_id, request.form.get('current_password', ''), request.form.get('new_password', ''))
    flash('수정 비밀번호가 변경되었습니다.')
    return redirect(url_for('web.company', company_id=company_id))


@bp.post('/companies/<int:company_id>/profiles')
def profile_create(company_id):
    pid = create_profile(company_id, request.form.get('name', ''))
    session['profile_id'] = pid
    return redirect(url_for('web.company', company_id=company_id))


@bp.post('/companies/<int:company_id>/profiles/<int:profile_id>')
def profile_rename(company_id, profile_id):
    rename_profile(company_id, profile_id, request.form.get('name', ''))
    return redirect(url_for('web.company', company_id=company_id))


@bp.post('/companies/<int:company_id>/select-profile')
def profile_select(company_id):
    with db_session() as db:
        profile = get_or_404(db, Profile, _int(request.form.get('profile_id')))
        if profile.company_id != company_id:
            abort(400)
        session['profile_id'] = profile.id
    return redirect(url_for('web.company', company_id=company_id))


@bp.route('/companies/<int:company_id>/analysis', methods=['GET', 'POST'])
def analysis(company_id):
    if request.method == 'POST':
        _check_write(company_id)
        bid = upload_analysis(company_id, _selected_profile(), _uploads())
        return redirect(url_for('web.batch', batch_id=bid))
    with db_session() as db:
        ctx = _company_context(db, company_id)
        revisions = db.scalars(select(CalibrationRevision).where(CalibrationRevision.company_id == company_id).order_by(CalibrationRevision.id.desc())).all()
        return render_template('analysis.html', **ctx, revisions=revisions)


@bp.get('/batches/<int:batch_id>')
def batch(batch_id):
    with db_session() as db:
        b = get_or_404(db, Batch, batch_id)
        ctx = _company_context(db, b.company_id)
        items = db.scalars(select(BatchItem).where(BatchItem.batch_id == batch_id).order_by(BatchItem.id)).all()
        rows = [(item, db.get(AnalysisRun, item.run_id) if item.run_id else None) for item in items]
        return render_template('batch.html', **ctx, batch=b, rows=rows)


@bp.get('/runs/<int:run_id>')
def run(run_id):
    with db_session() as db:
        item = get_or_404(db, AnalysisRun, run_id)
        source = get_or_404(db, SourceLog, item.source_id)
        ctx = _company_context(db, item.company_id)
        revisions = db.scalars(select(CalibrationRevision).where(CalibrationRevision.company_id == item.company_id, CalibrationRevision.serial == source.serial, CalibrationRevision.channel == source.channel).order_by(CalibrationRevision.id.desc())).all()
        history = db.scalars(select(AnalysisRun).where(AnalysisRun.source_id == source.id).order_by(AnalysisRun.id.desc())).all()
        return render_template('run.html', **ctx, run=item, source=source, revisions=revisions, history=history)


@bp.post('/runs/<int:run_id>/reanalyze')
def run_reanalyze(run_id):
    rid = reanalyze(run_id, _selected_profile(), alpha_mode=request.form.get('alpha_mode', 'latest'),
                    revision_id=_int(request.form.get('revision_id')), alpha=request.form.get('alpha') or None)
    return redirect(url_for('web.run', run_id=rid))


@bp.post('/logs/<int:source_id>/concentration')
def concentration(source_id):
    set_concentration(source_id, request.form.get('concentration') or None)
    rid = _int(request.form.get('run_id'))
    return redirect(url_for('web.run', run_id=rid) if rid else url_for('web.home'))


@bp.route('/companies/<int:company_id>/calibrations', methods=['GET', 'POST'])
def calibrations(company_id):
    if request.method == 'POST':
        _check_write(company_id)
        if request.form.get('kind') == 'manual':
            publish_manual(company_id, _selected_profile(), request.form.get('serial', ''), request.form.get('channel', ''), request.form.get('alpha'), request.form.get('reason', ''))
        else:
            publish_blank(company_id, _selected_profile(), _uploads(False))
        return redirect(url_for('web.calibrations', company_id=company_id))
    with db_session() as db:
        ctx = _company_context(db, company_id)
        revisions = db.scalars(select(CalibrationRevision).where(CalibrationRevision.company_id == company_id).order_by(CalibrationRevision.id.desc())).all()
        rows = [(r, db.scalars(select(CalibrationMember).where(CalibrationMember.revision_id == r.id)).all()) for r in revisions]
        return render_template('calibrations.html', **ctx, rows=rows)


@bp.get('/companies/<int:company_id>/comparison')
def comparison(company_id):
    with db_session() as db:
        ctx = _company_context(db, company_id)
        runs = db.scalars(select(AnalysisRun).where(AnalysisRun.company_id == company_id).order_by(AnalysisRun.id.desc())).all()
        rows = [(r, db.get(SourceLog, r.source_id)) for r in runs]
        return render_template('comparison.html', **ctx, rows=rows)


@bp.get('/logs/<int:source_id>/download')
def raw_download(source_id):
    with db_session() as db:
        source = get_or_404(db, SourceLog, source_id)
        return send_file(BytesIO(source.raw_bytes), download_name=source.filename, as_attachment=True, mimetype='text/csv')


@bp.get('/assets/plotly.js')
def plotly_js():
    return Response(_plotly(), mimetype='application/javascript', headers={'Cache-Control': 'public, max-age=86400'})


@lru_cache(maxsize=1)
def _plotly():
    from plotly.offline import get_plotlyjs
    return get_plotlyjs()


@bp.get('/exports')
def export_results():
    fmt = request.args.get('format', 'csv')
    if fmt not in ('csv', 'xlsx'):
        abort(400)
    selectors = [(name, _int(request.args.get(name))) for name in ('batch_id', 'run_id', 'company_id') if request.args.get(name)]
    if len(selectors) != 1:
        abort(400)
    key, ident = selectors[0]
    with db_session() as db:
        items = []
        if key == 'batch_id':
            b = get_or_404(db, Batch, ident)
            cid = b.company_id
            items = db.scalars(select(BatchItem).where(BatchItem.batch_id == ident).order_by(BatchItem.id)).all()
            pairs = [(db.get(AnalysisRun, i.run_id) if i.run_id else None, i) for i in items]
        elif key == 'run_id':
            run = get_or_404(db, AnalysisRun, ident)
            cid, pairs = run.company_id, [(run, None)]
        else:
            cid = ident
            pairs = [(r, None) for r in db.scalars(select(AnalysisRun).where(AnalysisRun.company_id == cid).order_by(AnalysisRun.id)).all()]
        company = get_or_404(db, Company, cid)
        rows = []
        for run, item in pairs:
            source_id = run.source_id if run else item.source_id
            source = db.get(SourceLog, source_id) if source_id else None
            rows.append(record(run, source, company, item))
        payload, mime = export(rows, fmt)
        return send_file(BytesIO(payload), mimetype=mime, as_attachment=True, download_name=f'indexcal-{key}-{ident}.{fmt}')
