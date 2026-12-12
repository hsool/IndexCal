"""Generate a readable standalone calculator from the production numeric code."""
import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODULES = ('timestamps', 'logio', 'preprocess', 'fit', 'qc', 'calibration', 'indices', 'experimental')
OUTPUT = ROOT / 'standalone' / 'indexcal.py'

CLI = '''
# Command-line interface (no web server, database or graph output).
FIELDS = (
    'filename', 'serial', 'channel', 'observed_start', 'alpha',
    'alpha_mode', 'calibration_n', 'calibration_sd',
    'index_original', 'index_t50', 'index_auc', 't50_test', 't50_ref',
    'raw_delta_t50', 'net_delta_t50', 'raw_delta_auc', 'net_delta_auc',
    'k_diff_percent', 'min_r2', 'timestamp_repairs', 'warnings', 'status', 'error',
    'index_k_adjusted', 'index_soft_k', 'soft_k_test', 'soft_k_ref', 'soft_min_r2',
    'experimental_gamma', 'experimental_soft_lambda', 'experimental_method_version', 'experimental_error',
)


def load_no_tip_calibrations(paths):
    """Use exactly the production per-device/channel calibration calculation."""
    members = {}
    for path in paths:
        try:
            log = parse_log(path.name, path.read_bytes())
            member = calibration_member(log)
        except (OSError, ValueError) as exc:
            raise ValueError(f'No-Tip calibration failed for {path}: {exc}') from exc
        members.setdefault((log.serial, log.channel), []).append(member)
    return {key: group_calibration(group) for key, group in members.items()}


def main():
    parser = argparse.ArgumentParser(description='Calculate IndexCal indices from LOG CSV files.')
    parser.add_argument('files', nargs='+', type=Path, help='One or more original LOG CSV files')
    calibration = parser.add_mutually_exclusive_group()
    calibration.add_argument('--alpha', type=float, default=None, help='Explicit time calibration multiplier; defaults to calibration OFF (alpha=1)')
    calibration.add_argument('--no-tip', nargs='+', action='extend', type=Path, default=[],
                             help='No-Tip LOG CSV files; calibrate each device/channel separately. Place after measurement filenames.')
    parser.add_argument('--gamma', type=float, default=DEFAULT_GAMMA,
                        help='K-adjusted RSF gamma (0–1, default: %(default)s)')
    parser.add_argument('--soft-lambda', type=float, default=DEFAULT_SOFT_LAMBDA,
                        help='Soft-K regularization lambda (0–10, default: %(default)s)')
    args = parser.parse_args()
    if args.alpha is not None and (not math.isfinite(args.alpha) or args.alpha <= 0):
        parser.error('--alpha must be a positive finite number')
    if not 0 <= args.gamma <= 1:
        parser.error('--gamma must be between 0 and 1')
    if not 0 <= args.soft_lambda <= 10:
        parser.error('--soft-lambda must be between 0 and 10')
    try:
        calibrations = load_no_tip_calibrations(args.no_tip)
    except ValueError as exc:
        parser.error(str(exc))
    for (serial, channel), group in sorted(calibrations.items()):
        print(f'No-Tip {serial}/{channel}: alpha={group["alpha"]}, n={group["n"]}, SD={group["sd"]}', file=sys.stderr)
    writer = csv.DictWriter(sys.stdout, fieldnames=FIELDS)
    writer.writeheader()
    errors = False
    for path in args.files:
        row = {'filename': path.name}
        try:
            log = parse_log(path.name, path.read_bytes())
            row.update(serial=log.serial, channel=log.channel, observed_start=log.observed_start,
                       timestamp_repairs=json.dumps(log.repairs, ensure_ascii=False, allow_nan=False))
            group = calibrations.get((log.serial, log.channel))
            if group is not None:
                alpha = group['alpha']
                row.update(alpha=alpha, alpha_mode='no_tip', calibration_n=group['n'], calibration_sd=group['sd'])
            elif args.alpha is not None:
                alpha = args.alpha
                row.update(alpha=alpha, alpha_mode='manual')
            else:
                alpha = 1.0
                row.update(alpha=alpha, alpha_mode='unregistered' if args.no_tip else 'off')
            calibrated = None if row['alpha_mode'] == 'off' else row['alpha_mode'] != 'unregistered'
            result = analyze(log, alpha=alpha, calibrated=calibrated)
            row.update({key: result[key] for key in FIELDS if key in result})
            candidate = compute_experimental_candidate(result, args.gamma, args.soft_lambda)
            row.update({key: candidate[key] for key in FIELDS if key in candidate and key != 'error'})
            row.update(experimental_gamma=candidate['gamma'], experimental_soft_lambda=candidate['soft_lambda'],
                       experimental_method_version=METHOD_VERSION, experimental_error=candidate['error'])
            row['warnings'] = '; '.join(result['warnings'])
            row['status'] = 'succeeded'
        except (OSError, ValueError) as exc:
            row.update(status='failed', error=str(exc))
            errors = True
        writer.writerow(row)
    return int(errors)


if __name__ == '__main__':
    raise SystemExit(main())
'''


def build():
    imports = ['from __future__ import annotations', 'import argparse', 'import json', 'import sys', 'from pathlib import Path']
    sections = []
    for name in MODULES:
        source = (ROOT / 'indexcal' / 'calc' / f'{name}.py').read_text(encoding='utf-8')
        lines = source.splitlines(keepends=True)
        body = []
        for node in ast.parse(source).body:
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                if isinstance(node, ast.ImportFrom) and node.level:
                    continue
                statement = ast.unparse(node)
                if statement not in imports:
                    imports.append(statement)
            elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                continue  # module docstring; section label supplies context
            else:
                first = min([node.lineno] + [decorator.lineno for decorator in getattr(node, 'decorator_list', [])])
                body.append(''.join(lines[first-1:node.end_lineno]).rstrip())
        sections.append(f'# --- {name}.py ---\n\n' + '\n\n'.join(body))
    return ('"""IndexCal standalone numerical calculator. Requires numpy and scipy.\n'
            'Generated by tools/build_standalone.py from the production calculation modules.\n'
            'Exports the report-v6 metrics and experimental K-adjusted/Soft-K RSF.\n'
            'Experimental instrument comparison only; no clinical interpretation.\n"""\n\n'
            + '\n'.join(imports) + '\n\n' + '\n\n\n'.join(sections) + '\n\n' + CLI)


if __name__ == '__main__':
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(build(), encoding='utf-8')
    print(OUTPUT)
