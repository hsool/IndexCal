import csv
import copy
import io
import json
import math

from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from .scenarios import review_warnings, uncorrected_view

METRICS = ('index_original', 'index_t50', 'index_auc', 't50_test', 't50_ref', 'raw_delta_t50', 'net_delta_t50', 'raw_delta_auc', 'net_delta_auc', 'k_diff_percent', 'min_r2', 'peak_test', 'peak_ref')
FIT = ('Bottom', 'AR', 'RSF', 'K', 'NormRSF', 'R2')
EXPERIMENTAL_FIELDS = ('index_k_adjusted', 'index_soft_k', 'soft_k_test', 'soft_k_ref', 'soft_min_r2')
EXPERIMENTAL_METADATA = ('gamma', 'soft_lambda', 'method_version', 'error', 'created_at')
DERIVED_COLUMNS = ('derived_setting_id', 'derived_metric', 'derived_version', 'derived_value', 'derived_error', 'derived_details')
BASE_COLUMNS = ('company', 'batch_id', 'batch_memo', 'profile', 'source_id', 'run_id', 'parent_id', 'filename', 'sha256', 'serial', 'channel', 'observed_start', 'observed_end', 'concentration_pg_ml', 'alpha', 'alpha_mode', 'calibration_revision_id', 'result_view', 'stored_alpha', 'stored_alpha_mode', 'stored_calibration_revision_id', 'calculation_version', 'status', 'error', 'timestamp_repair_count', 'timestamp_repairs', 'quality_flags', *METRICS, *EXPERIMENTAL_FIELDS, *(f'experimental_{key}' for key in EXPERIMENTAL_METADATA), *(f'{well}_{k}' for well in ('test', 'ref') for k in FIT))
_DERIVED_COLUMN_OFFSET = BASE_COLUMNS.index('error') + 1
COLUMNS = BASE_COLUMNS[:_DERIVED_COLUMN_OFFSET] + DERIVED_COLUMNS + BASE_COLUMNS[_DERIVED_COLUMN_OFFSET:]
ANALYSIS_BASE_COLUMNS = (
    *BASE_COLUMNS[:BASE_COLUMNS.index('concentration_pg_ml')],
    'concentration',
    'concentration_unit',
    *BASE_COLUMNS[BASE_COLUMNS.index('concentration_pg_ml') + 1:],
)
_ANALYSIS_DERIVED_COLUMN_OFFSET = ANALYSIS_BASE_COLUMNS.index('error') + 1
ANALYSIS_COLUMNS = (
    ANALYSIS_BASE_COLUMNS[:_ANALYSIS_DERIVED_COLUMN_OFFSET]
    + DERIVED_COLUMNS
    + ANALYSIS_BASE_COLUMNS[_ANALYSIS_DERIVED_COLUMN_OFFSET:]
)
COMPARISON_COLUMNS = (
    'company', 'company_id', 'batch_id', 'batch_visibility',
    'analyte', 'calculation_analyte', 'basis_id', 'basis_revision',
    'evidence_kind', 'evidence_id',
    'representative_generation', 'slot_id', 'attempt_id', 'item_id',
    'source_id', 'run_id', 'filename', 'sha256', 'serial', 'channel',
    'observed_start', 'observed_end', 'concentration',
    'concentration_unit', 'result_state', 'result_key', 'input_version',
    'unavailable_reason', 'alpha', 'alpha_mode', 'calibration_revision_id',
    'gamma', 'soft_lambda', 'method_version', 'status', 'error',
    'quality_flags', *METRICS, *EXPERIMENTAL_FIELDS, 'experimental_error',
    *(f'{well}_{key}' for well in ('test', 'ref') for key in FIT),
)
REPAIR_COLUMNS = ('run_id', 'source_id', 'filename', 'row', 'original', 'corrected', 'offset_seconds', 'reason')
EXCEL_MAX_ROWS = 1_048_576
EXCEL_TEXT_CHUNK = 30_000


def _experimental_dict(experimental):
    if experimental is None:
        return None
    keys = ('run_id', *EXPERIMENTAL_FIELDS, *EXPERIMENTAL_METADATA)
    if isinstance(experimental, dict):
        return {key: copy.deepcopy(experimental.get(key)) for key in keys}
    return {key: copy.deepcopy(getattr(experimental, key, None)) for key in keys}


def _derived_alpha(derived):
    details = derived.get('details')
    alpha = details.get('alpha') if isinstance(details, dict) else None
    if isinstance(alpha, (int, float)) and not isinstance(alpha, bool) and math.isfinite(alpha) and alpha > 0:
        return float(alpha)
    return None


def _combine_errors(*values):
    errors = []
    for value in values:
        if value and value not in errors:
            errors.append(value)
    return '; '.join(errors) if errors else None


def _selected_experimental(run, derived, available):
    metric = derived.get('metric')
    details = derived.get('details')
    details = details if isinstance(details, dict) else {}
    selected = {key: None for key in ('run_id', *EXPERIMENTAL_FIELDS, *EXPERIMENTAL_METADATA)}
    selected['run_id'] = run.id if run else None
    selected['created_at'] = derived.get('created_at')
    selected['error'] = derived.get('error')
    selected['method_version'] = details.get('method_version')
    if metric == 'index_k_adjusted':
        selected['index_k_adjusted'] = derived.get('value') if available else None
        selected['gamma'] = details.get('gamma')
    elif metric == 'index_soft_k':
        selected['index_soft_k'] = derived.get('value') if available else None
        selected['soft_lambda'] = details.get('soft_lambda')
        selected['soft_k_test'] = details.get('soft_k_test')
        selected['soft_k_ref'] = details.get('soft_k_ref')
        selected['soft_min_r2'] = details.get('soft_min_r2')
    return selected


def _selected_t50_metadata(stored_result, derived):
    details = derived.get('details')
    details = details if isinstance(details, dict) else {}
    alpha = _derived_alpha(derived)
    mode = details.get('mode') if details.get('mode') in {'off', 'stored', 'manual'} else None
    revision_id = details.get('stored_revision_id') if mode == 'stored' else None
    net_delta = details.get('net_delta_t50')
    if not isinstance(net_delta, (int, float)) or isinstance(net_delta, bool) or not math.isfinite(net_delta):
        net_delta = None
        if alpha is not None and isinstance(stored_result, dict):
            test = stored_result.get('t50_test')
            ref = stored_result.get('t50_ref')
            if all(isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
                   for value in (test, ref)):
                calculated = ref - alpha * test
                if math.isfinite(calculated):
                    net_delta = calculated
    return alpha, mode, revision_id, net_delta


def project(run, experimental, view='stored', derived=None):
    """Return one immutable run projected to the requested display/export view."""
    result = copy.deepcopy(run.result) if run and isinstance(run.result, dict) else None
    if not result:
        result = None
    stored_result = copy.deepcopy(result)
    projected_experimental = _experimental_dict(experimental)
    base_experimental = copy.deepcopy(projected_experimental)
    alpha = run.alpha if run else None
    alpha_mode = run.alpha_mode if run else None
    revision_id = run.revision_id if run else None
    base_error = run.error if run else None
    error = base_error

    if result is None:
        error = base_error or 'Analysis result is unavailable.'
    elif view != 'stored':
        alpha, alpha_mode, revision_id = 1.0, 'off', None
        try:
            result = uncorrected_view(result)
        except (ValueError, TypeError, KeyError, OverflowError) as exc:
            detail = str(exc).strip() or type(exc).__name__
            error = _combine_errors(base_error, f'Raw view is unavailable: {detail}')
            result = None

    display_warnings = review_warnings(result or {})
    if view.startswith('derived:'):
        if derived is None:
            raise ValueError('derived view requires provenance')
        metric = derived.get('metric')
        if metric not in {'index_original', 'index_k_adjusted', 'index_soft_k', 'index_t50'}:
            raise ValueError('derived metric is invalid')
        derived_error = derived.get('error')
        value = derived.get('value')
        available = derived.get('id') is not None and derived_error is None and value is not None
        if result is not None:
            result[metric] = value if available else None
        if metric in {'index_k_adjusted', 'index_soft_k'}:
            projected_experimental = _selected_experimental(run, derived, available)
            reference_fields = ('index_soft_k', 'soft_lambda', 'soft_k_test', 'soft_k_ref', 'soft_min_r2') if metric == 'index_k_adjusted' else ('index_k_adjusted', 'gamma')
            for key in reference_fields:
                projected_experimental[key] = (base_experimental or {}).get(key)
        if not available:
            error = _combine_errors(error, derived_error or 'Derived result is unavailable for this run.')
        if metric == 'index_t50':
            alpha, alpha_mode, revision_id, net_delta = _selected_t50_metadata(stored_result, derived)
            if result is not None:
                result['net_delta_t50'] = net_delta

    return {
        'result': result,
        'experimental': projected_experimental,
        'base_experimental': base_experimental,
        'display_warnings': display_warnings,
        'alpha': alpha,
        'alpha_mode': alpha_mode,
        'revision_id': revision_id,
        'error': error,
    }


def record(run, source, company, item=None, *, batch=None, view='stored', experimental=None, derived=None,
           concentration=None, concentration_unit=None):
    projection = project(run, experimental, view, derived)
    result = projection['result'] or {}
    experimental = projection['experimental']
    repairs = run.repairs or [] if run else []
    concentration_pg_ml = run.concentration if run else None
    if concentration_unit == 'pg/mL':
        concentration_pg_ml = concentration
    row = dict(company=company.name, batch_id=batch.id if batch else None, batch_memo=batch.memo if batch else None, profile=run.profile_name if run else None,
               source_id=source.id if source else None, run_id=run.id if run else None,
               parent_id=run.parent_id if run else None, filename=source.filename if source else item.filename,
               sha256=source.sha256 if source else None, serial=source.serial if source else None,
               channel=source.channel if source else None, observed_start=source.observed_start if source else None,
               observed_end=source.observed_end if source else None, concentration_pg_ml=concentration_pg_ml,
               concentration=concentration, concentration_unit=concentration_unit,
               alpha=projection['alpha'], alpha_mode=projection['alpha_mode'],
               calibration_revision_id=projection['revision_id'], calculation_version=run.version if run else None,
               status=run.status if run else item.status, error=(run.error if run else item.error),
               timestamp_repair_count=len(repairs), timestamp_repairs=json.dumps(repairs, ensure_ascii=False, separators=(',', ':')),
               quality_flags='; '.join(result.get('warnings', [])))
    for k in METRICS:
        row[k] = result.get(k)
    for well in ('test', 'ref'):
        for k in FIT:
            row[f'{well}_{k}'] = result.get(f'fit_{well}', {}).get(k)
    row.update(result_view=view, stored_alpha=run.alpha if run else None, stored_alpha_mode=run.alpha_mode if run else None,
               stored_calibration_revision_id=run.revision_id if run else None)
    if projection['error'] and view == 'raw':
        row['quality_flags'] = 'RAW_VIEW_UNAVAILABLE'
    if derived is not None:
        row['quality_flags'] = '; '.join(projection['display_warnings'])
        row.update(
            derived_setting_id=derived.get('setting_id'),
            derived_metric=derived.get('metric'),
            derived_version=derived.get('version'),
            derived_value=derived.get('value'),
            derived_error=derived.get('error') or (projection['error'] if derived.get('id') is None else None),
            derived_details=json.dumps({
                'id': derived.get('id'),
                'analyte': derived.get('analyte'),
                'setting': derived.get('setting'),
                'details': derived.get('details'),
                'created_at': derived.get('created_at'),
                'base_view': 'raw',
                'qc_basis': 'raw',
                'base_experimental_reference': projection['base_experimental'],
                'actual_alpha': projection['alpha'],
                'actual_alpha_mode': projection['alpha_mode'],
                'actual_calibration_revision_id': projection['revision_id'],
                'unrelated_raw_references': ['index_auc', 'net_delta_auc'],
                'base_error': run.error if run else (item.error if item else None),
                'projection_error': projection['error'],
                'source': {
                    'run_id': run.id if run else None,
                    'source_id': source.id if source else None,
                    'filename': source.filename if source else (item.filename if item else None),
                    'analysis_version': run.version if run else None,
                },
            }, ensure_ascii=False, separators=(',', ':')),
        )
    if experimental is not None:
        row.update({key: experimental.get(key) for key in EXPERIMENTAL_FIELDS})
        row.update({f'experimental_{key}': experimental.get(key) for key in EXPERIMENTAL_METADATA})
    return row


def safe_text(value):
    if isinstance(value, str) and value.lstrip().startswith(('=', '+', '-', '@')):
        return "'" + value
    if isinstance(value, str) and value.startswith(('\t', '\r', '\n')):
        return "'" + value
    return value


def excel_memo(value):
    if not isinstance(value, str):
        return value
    # Historical memos may contain characters XML cannot represent. Preserve
    # their visible escape notation rather than failing the entire export.
    return ''.join(f'\\u{ord(c):04x}' if (ord(c) < 32 and c not in '\t\n\r') or ord(c) in (0xfffe, 0xffff) or 0xd800 <= ord(c) <= 0xdfff else c for c in value)


def export(
    rows,
    format,
    include_derived=False,
    *,
    columns=None,
    xml_safe_text=False,
):
    columns = columns or (COLUMNS if include_derived else BASE_COLUMNS)
    if format == 'csv':
        target = io.StringIO(newline='')
        writer = csv.writer(target)
        writer.writerow(columns)
        for row in rows:
            writer.writerow([safe_text(row.get(key)) for key in columns])
        return target.getvalue().encode('utf-8-sig'), 'text/csv'
    if format == 'xlsx':
        wb = Workbook(write_only=True)
        ws = wb.create_sheet('Results')
        ws.append(columns)
        repair_sheet = wb.create_sheet('Timestamp Repairs')
        repair_sheet.append(REPAIR_COLUMNS)
        derived_sheet = None
        repair_page, repair_count = 1, 1
        result_page, result_count = 1, 1
        for row in rows:
            repairs = json.loads(row.get('timestamp_repairs') or '[]')
            if result_count == EXCEL_MAX_ROWS:
                result_page += 1
                ws = wb.create_sheet(f'Results {result_page}')
                ws.append(columns)
                result_count = 1
            summary = dict(row, timestamp_repairs='See Timestamp Repairs worksheets' if repairs else '', batch_memo=excel_memo(row.get('batch_memo')))
            details = summary.get('derived_details')
            if include_derived and isinstance(details, str) and len(details) > EXCEL_TEXT_CHUNK:
                if derived_sheet is None:
                    derived_sheet = wb.create_sheet('Derived Provenance')
                    derived_sheet.append(('Results worksheet', 'Results row', 'run_id', 'derived_setting_id', 'Part',
                                          'Derived details JSON (concatenate in Part order)'))
                result_row = result_count + 1
                result_sheet = ws.title
                summary['derived_details'] = (
                    f'See Derived Provenance worksheet: {result_sheet}!{result_row} '
                    f'(run_id={row.get("run_id")}, setting_id={row.get("derived_setting_id")})'
                )
                for offset in range(0, len(details), EXCEL_TEXT_CHUNK):
                    cell = WriteOnlyCell(derived_sheet, value=details[offset:offset + EXCEL_TEXT_CHUNK])
                    cell.data_type = 's'
                    derived_sheet.append((result_sheet, result_row, row.get('run_id'), row.get('derived_setting_id'),
                                          offset // EXCEL_TEXT_CHUNK + 1, cell))
            values = [safe_text(summary.get(key)) for key in columns]
            if xml_safe_text:
                values = [excel_memo(value) for value in values]
            ws.append(values)
            result_count += 1
            for repair in repairs:
                if repair_count == EXCEL_MAX_ROWS:
                    repair_page += 1
                    repair_sheet = wb.create_sheet(f'Timestamp Repairs {repair_page}')
                    repair_sheet.append(REPAIR_COLUMNS)
                    repair_count = 1
                detail = {**repair, 'run_id': row.get('run_id'), 'source_id': row.get('source_id'), 'filename': row.get('filename')}
                repair_sheet.append([safe_text(detail.get(key)) for key in REPAIR_COLUMNS])
                repair_count += 1
        buffer = io.BytesIO()
        wb.save(buffer)
        return buffer.getvalue(), 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    raise ValueError('지원하지 않는 내보내기 형식입니다.')


def export_comparison(rows, format):
    """Export the exact row projection used by the comparison workspace."""
    return export(
        rows,
        format,
        columns=COMPARISON_COLUMNS,
        xml_safe_text=True,
    )
