import csv
import io
import json

from openpyxl import Workbook
from .scenarios import uncorrected_view

METRICS = ('index_original', 'index_t50', 'index_auc', 't50_test', 't50_ref', 'raw_delta_t50', 'net_delta_t50', 'raw_delta_auc', 'net_delta_auc', 'k_diff_percent', 'min_r2', 'peak_test', 'peak_ref')
FIT = ('Bottom', 'AR', 'RSF', 'K', 'NormRSF', 'R2')
EXPERIMENTAL_FIELDS = ('index_k_adjusted', 'index_soft_k', 'soft_k_test', 'soft_k_ref', 'soft_min_r2')
EXPERIMENTAL_METADATA = ('gamma', 'soft_lambda', 'method_version', 'error', 'created_at')
COLUMNS = ('company', 'batch_id', 'batch_memo', 'profile', 'source_id', 'run_id', 'parent_id', 'filename', 'sha256', 'serial', 'channel', 'observed_start', 'observed_end', 'concentration_pg_ml', 'alpha', 'alpha_mode', 'calibration_revision_id', 'result_view', 'stored_alpha', 'stored_alpha_mode', 'stored_calibration_revision_id', 'calculation_version', 'status', 'error', 'timestamp_repair_count', 'timestamp_repairs', 'quality_flags', *METRICS, *EXPERIMENTAL_FIELDS, *(f'experimental_{key}' for key in EXPERIMENTAL_METADATA), *(f'{well}_{k}' for well in ('test', 'ref') for k in FIT))
REPAIR_COLUMNS = ('run_id', 'source_id', 'filename', 'row', 'original', 'corrected', 'offset_seconds', 'reason')
EXCEL_MAX_ROWS = 1_048_576


def record(run, source, company, item=None, *, batch=None, view='stored', experimental=None):
    result = run.result or {} if run else {}
    repairs = run.repairs or [] if run else []
    row = dict(company=company.name, batch_id=batch.id if batch else None, batch_memo=batch.memo if batch else None, profile=run.profile_name if run else None,
               source_id=source.id if source else None, run_id=run.id if run else None,
               parent_id=run.parent_id if run else None, filename=source.filename if source else item.filename,
               sha256=source.sha256 if source else None, serial=source.serial if source else None,
               channel=source.channel if source else None, observed_start=source.observed_start if source else None,
               observed_end=source.observed_end if source else None, concentration_pg_ml=run.concentration if run else None,
               alpha=run.alpha if run else None, alpha_mode=run.alpha_mode if run else None,
               calibration_revision_id=run.revision_id if run else None, calculation_version=run.version if run else None,
               status=run.status if run else item.status, error=(run.error if run else item.error),
               timestamp_repair_count=len(repairs), timestamp_repairs=json.dumps(repairs, ensure_ascii=False, separators=(',', ':')),
               quality_flags='; '.join(result.get('warnings', [])))
    for k in METRICS:
        row[k] = result.get(k)
    for well in ('test', 'ref'):
        for k in FIT:
            row[f'{well}_{k}'] = result.get(f'fit_{well}', {}).get(k)
    row.update(result_view=view, stored_alpha=row['alpha'], stored_alpha_mode=row['alpha_mode'], stored_calibration_revision_id=row['calibration_revision_id'])
    if view == 'raw' and run and run.status == 'succeeded':
        row.update(alpha=1.0, alpha_mode='off', calibration_revision_id=None)
        try:
            raw = uncorrected_view(result)
            row.update({key: raw.get(key) for key in METRICS})
            row['quality_flags'] = '; '.join(raw['warnings'])
        except (ValueError, TypeError, KeyError, OverflowError):
            row.update(index_t50=None, index_auc=None, net_delta_t50=None, net_delta_auc=None, quality_flags='RAW_VIEW_UNAVAILABLE')
    if experimental is not None:
        row.update({key: getattr(experimental, key) for key in EXPERIMENTAL_FIELDS})
        row.update({f'experimental_{key}': getattr(experimental, key) for key in EXPERIMENTAL_METADATA})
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


def export(rows, format):
    if format == 'csv':
        target = io.StringIO(newline='')
        writer = csv.writer(target)
        writer.writerow(COLUMNS)
        for row in rows:
            writer.writerow([safe_text(row.get(key)) for key in COLUMNS])
        return target.getvalue().encode('utf-8-sig'), 'text/csv'
    if format == 'xlsx':
        wb = Workbook(write_only=True)
        ws = wb.create_sheet('Results')
        ws.append(COLUMNS)
        repair_sheet = wb.create_sheet('Timestamp Repairs')
        repair_sheet.append(REPAIR_COLUMNS)
        repair_page, repair_count = 1, 1
        result_page, result_count = 1, 1
        for row in rows:
            repairs = json.loads(row.get('timestamp_repairs') or '[]')
            if result_count == EXCEL_MAX_ROWS:
                result_page += 1
                ws = wb.create_sheet(f'Results {result_page}')
                ws.append(COLUMNS)
                result_count = 1
            summary = dict(row, timestamp_repairs='See Timestamp Repairs worksheets' if repairs else '', batch_memo=excel_memo(row.get('batch_memo')))
            ws.append([safe_text(summary.get(key)) for key in COLUMNS])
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
