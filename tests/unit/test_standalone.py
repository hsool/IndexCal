import csv
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from datetime import datetime, timedelta

import numpy as np
import pytest

from indexcal.calc.indices import analyze
from indexcal.calc.logio import parse_log
from indexcal.calc.calibration import calibration_member, group_calibration

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / 'standalone' / 'indexcal.py'


def test_generated_script_is_current():
    spec = importlib.util.spec_from_file_location('build_standalone', ROOT / 'tools' / 'build_standalone.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert SCRIPT.read_text(encoding='utf-8') == module.build()


def make_log(test_mid=170, ref_mid=180):
    start = datetime(2026, 12, 8, 17)
    lines = ['DATE,TIME,SEQ_NUM,TEST,RET']
    for i in range(405):
        dt = start + timedelta(seconds=i-32400 if i == 100 else i)
        test = 2000+48000/(1+np.exp(-.03*(i-test_mid)))
        ref = 2000+48000/(1+np.exp(-.03*(i-ref_mid)))
        lines.append(f'{dt:%Y-%m-%d},{dt:%H:%M:%S},1,{test:.8f},{ref:.8f}')
    return ('\n'.join(lines)+'\n').encode()


def test_isolated_script_matches_production_and_reports_failed_files(tmp_path):
    script = tmp_path / 'calculator.py'
    shutil.copyfile(SCRIPT, script)
    filename = 'LOG_0001_CH1_20261208_170000.csv'
    raw = make_log()
    path = tmp_path / filename
    path.write_bytes(raw)
    bad = tmp_path / 'bad.csv'
    bad.write_bytes(b'invalid')
    completed = subprocess.run([sys.executable, '-I', str(script), filename, bad.name, '--alpha', '1.025'], cwd=tmp_path, capture_output=True, text=True, check=False)
    assert completed.returncode == 1, completed.stderr
    good, failed = list(csv.DictReader(io.StringIO(completed.stdout)))
    assert good['status'] == 'succeeded' and failed['status'] == 'failed'
    assert good['alpha_mode'] == 'manual' and not good['calibration_n']
    assert not failed['index_t50'] and failed['error']
    log = parse_log(filename, raw)
    expected = analyze(log, alpha=1.025, calibrated=True)
    for key in ('index_original','index_t50','index_auc','t50_test','t50_ref','net_delta_t50','net_delta_auc'):
        assert float(good[key]) == pytest.approx(expected[key], rel=1e-12)
    assert json.loads(good['timestamp_repairs']) == log.repairs
    assert path.read_bytes() == raw


def test_no_tip_groups_by_device_and_channel(tmp_path):
    script = tmp_path / 'calculator.py'
    shutil.copyfile(SCRIPT, script)
    blank_paths = []
    expected_groups = {}
    for serial, channel, second, midpoint in [('0001','CH1',0,165), ('0001','CH1',1,175), ('0001','CH2',2,185), ('0002','CH1',3,155)]:
        path = tmp_path / f'LOG_{serial}_{channel}_20261208_1700{second:02}.csv'
        path.write_bytes(make_log(midpoint))
        blank_paths.append(path)
        expected_groups.setdefault((serial, channel), []).append(calibration_member(parse_log(path.name, path.read_bytes())))
    sample_paths = []
    for serial, channel in [('0001','CH1'), ('0001','CH2'), ('0002','CH1'), ('0002','CH2')]:
        path = tmp_path / f'LOG_{serial}_{channel}_20261208_180000.csv'
        path.write_bytes(make_log())
        sample_paths.append(path)
    before = {p:p.read_bytes() for p in blank_paths+sample_paths}
    result = subprocess.run([sys.executable,'-I',str(script),*map(str,sample_paths),'--no-tip',*map(str,blank_paths)], cwd=tmp_path, capture_output=True,text=True,check=True)
    rows = list(csv.DictReader(io.StringIO(result.stdout)))
    assert len(rows)==4
    assert 'No-Tip 0001/CH1:' in result.stderr and 'n=2' in result.stderr
    for path,row in zip(sample_paths,rows,strict=True):
        log = parse_log(path.name, path.read_bytes())
        members = expected_groups.get((log.serial,log.channel))
        group = group_calibration(members) if members else None
        assert row['alpha_mode'] == ('no_tip' if group else 'unregistered')
        assert ('CALIBRATION_MISSING' in row['warnings']) == (group is None)
        alpha = group['alpha'] if group else 1.0
        assert float(row['alpha']) == alpha
        if group:
            assert int(row['calibration_n']) == group['n']
            assert float(row['calibration_sd']) == group['sd']
        else:
            assert not row['calibration_n'] and not row['calibration_sd']
        expected = analyze(log,alpha=alpha,calibrated=group is not None)
        for key in ('index_original','index_t50','index_auc'):
            assert float(row[key]) == pytest.approx(expected[key],rel=1e-12)
    assert all(path.read_bytes()==raw for path,raw in before.items())


def test_invalid_no_tip_never_silently_falls_back(tmp_path):
    path = tmp_path / 'LOG_0001_CH1_20261208_170000.csv'
    path.write_bytes(make_log())
    bad = tmp_path / 'LOG_0001_CH1_20261208_170001.csv'
    bad.write_bytes(b'invalid')
    args = [sys.executable,'-I',str(SCRIPT),str(path),'--no-tip',str(path),str(bad)]
    result = subprocess.run(args,capture_output=True,text=True)
    assert result.returncode == 2 and not result.stdout
    assert 'No-Tip calibration failed' in result.stderr and bad.name in result.stderr
    result = subprocess.run([*args,'--alpha','1.025'],capture_output=True,text=True)
    assert result.returncode == 2 and not result.stdout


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
