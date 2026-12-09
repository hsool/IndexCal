"""Compare local product results with independently transcribed v6 and device FIT files."""
from pathlib import Path
import argparse
import hashlib
import json
import csv
import platform

import numpy as np
import pandas as pd
import scipy

from indexcal.calc.logio import parse_log
from indexcal.calc.indices import analyze
from indexcal.calc.calibration import calibration_member, group_calibration
from v6 import analyze as reference_analyze


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def reference_frame(path):
    frame = pd.read_csv(path, dtype={'DATE': str, 'TIME': str})
    # Independent fixture correction: observed isolated UTC shift at CSV row 250.
    if path.name == 'LOG_23003560002_CH1_20261208_172511.csv':
        i = 248
        assert frame.loc[i, 'TIME'] == '08:20:56'
        assert frame.loc[i - 1, 'TIME'] == '17:20:55'
        assert frame.loc[i + 1, 'TIME'] == '17:20:57'
        frame.loc[i, 'TIME'] = '17:20:56'
    return frame


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    logs = sorted(args.source.glob('LOG_*.csv'))
    if len(logs) != 4:
        raise ValueError('Expected the four supplied LOG files')
    document = args.source / 'TnI_Biosensor_Fitting_Improvement_Report-v6.docx'
    report = {'python': platform.python_version(), 'numpy': np.__version__, 'pandas': pd.__version__, 'scipy': scipy.__version__,
              'reference_sha256': digest(Path(__file__).with_name('v6.py')),
              'dependency_lock_sha256': digest(Path(__file__).resolve().parents[2] / 'requirements.lock'),
              'document_sha256': digest(document) if document.is_file() else None, 'samples': []}
    for path in logs:
        log = parse_log(path.name, path.read_bytes())
        frame = reference_frame(path)
        fit_file = args.source / f'FIT_{log.serial}_{log.channel}.csv'
        with fit_file.open(newline='') as stream:
            device = {r[0]: [float(r[1]), float(r[2])] for r in csv.reader(stream)}
        record = {'file': path.name, 'raw_sha256': digest(path), 'fit_sha256': digest(fit_file),
                  'timestamp_repairs': log.repairs, 'variants': []}
        for alpha in (1.0, 1.025):
            expected = reference_analyze(frame, alpha)
            actual = analyze(log, alpha, calibrated=True)
            for key, value in expected.items():
                if isinstance(value, dict):
                    for param, target in value.items():
                        np.testing.assert_allclose(actual[key][param], target, rtol=1e-6, atol=1e-8, err_msg=f'{path.name}:{key}.{param}')
                elif isinstance(value, bool):
                    assert actual[key] == value, (path.name, key)
                else:
                    fit_dependent = key.startswith('index_') or key in ('min_r2', 'k_diff_percent')
                    np.testing.assert_allclose(actual[key], value, rtol=1e-6 if fit_dependent else 1e-9,
                                               atol=1e-8 if fit_dependent else 1e-9, err_msg=f'{path.name}:{key}')
            record['variants'].append({'alpha': alpha, 'reference': expected,
                                       'actual': {k: actual[k] for k in expected}})
        member = calibration_member(log)
        expected_member = {'t50_test': round(expected['t50_test'], 2), 't50_ref': round(expected['t50_ref'], 2),
                           'alpha': round(expected['t50_ref'] / expected['t50_test'], 5)}
        assert member == expected_member
        assert group_calibration([member]) == {'alpha': expected_member['alpha'], 'sd': 0.0, 'n': 1}
        record['calibration_math_only'] = member  # Does not designate the input as a No-Tip sample.
        mapping = {'Bottom': 'Bottom', 'AR': 'AR', 'RSF': 'RSF', 'K': 'K', 'NormRSF': 'Norm. RSF', 'R2': 'R-Squared'}
        record['device_difference'] = {well: {param: {'recalculated': expected[well][param], 'device': device[dev][i],
                                                        'delta': expected[well][param] - device[dev][i]}
                                                  for param, dev in mapping.items()}
                                       for i, well in enumerate(('fit_test', 'fit_ref'))}
        record['device_noncomparable'] = ['Adj. TMax', 'Adj. T50']
        report['samples'].append(record)
        print(f'{path.name}: two reference variants matched; repairs={len(log.repairs)}')
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False), encoding='utf-8')


if __name__ == '__main__':
    main()
