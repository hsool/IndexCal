import csv
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import numpy as np
import pytest

from indexcal.calc.indices import analyze
from indexcal.calc.logio import parse_log

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / 'standalone' / 'indexcal.py'


def test_generated_script_is_current():
    spec = importlib.util.spec_from_file_location('build_standalone', ROOT / 'tools' / 'build_standalone.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert SCRIPT.read_text(encoding='utf-8') == module.build()


def test_isolated_script_matches_production_and_reports_failed_files(tmp_path):
    script = tmp_path / 'calculator.py'
    shutil.copyfile(SCRIPT, script)
    filename = 'LOG_0001_CH1_20261208_170000.csv'
    from datetime import datetime, timedelta
    start = datetime(2026, 12, 8, 17)
    lines = ['DATE,TIME,SEQ_NUM,TEST,RET']
    for i in range(405):
        dt = start + timedelta(seconds=i-32400 if i == 100 else i)
        test = 2000+48000/(1+np.exp(-.03*(i-170)))
        ref = 2000+48000/(1+np.exp(-.03*(i-180)))
        lines.append(f'{dt:%Y-%m-%d},{dt:%H:%M:%S},1,{test:.8f},{ref:.8f}')
    raw = ('\n'.join(lines)+'\n').encode()
    path = tmp_path / filename
    path.write_bytes(raw)
    bad = tmp_path / 'bad.csv'
    bad.write_bytes(b'invalid')
    completed = subprocess.run([sys.executable, '-I', str(script), filename, bad.name, '--alpha', '1.025'], cwd=tmp_path, capture_output=True, text=True, check=False)
    assert completed.returncode == 1, completed.stderr
    good, failed = list(csv.DictReader(io.StringIO(completed.stdout)))
    assert good['status'] == 'succeeded' and failed['status'] == 'failed'
    assert not failed['index_t50'] and failed['error']
    log = parse_log(filename, raw)
    expected = analyze(log, alpha=1.025, calibrated=True)
    for key in ('index_original','index_t50','index_auc','t50_test','t50_ref','net_delta_t50','net_delta_auc'):
        assert float(good[key]) == pytest.approx(expected[key], rel=1e-12)
    assert json.loads(good['timestamp_repairs']) == log.repairs
    assert path.read_bytes() == raw


@pytest.mark.parametrize('alpha', ['1', '1.025'])
def test_local_real_samples_match(alpha):
    directory = os.getenv('INDEXCAL_SAMPLE_DIR')
    if not directory:
        pytest.skip('Set INDEXCAL_SAMPLE_DIR to approved local fixtures')
    files = sorted(Path(directory).glob('LOG_*.csv'))
    assert len(files) == 4
    result = subprocess.run([sys.executable, '-I', str(SCRIPT), *map(str, files), '--alpha', alpha], capture_output=True, text=True, check=True)
    rows = list(csv.DictReader(io.StringIO(result.stdout)))
    for path, row in zip(files, rows, strict=True):
        log = parse_log(path.name, path.read_bytes())
        expected = analyze(log, alpha=float(alpha), calibrated=True)
        assert row['status'] == 'succeeded'
        for key in ('index_original','index_t50','index_auc'):
            assert float(row[key]) == pytest.approx(expected[key], rel=1e-12)
        assert json.loads(row['timestamp_repairs']) == log.repairs
