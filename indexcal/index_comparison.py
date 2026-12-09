"""Experimental index preview for existing, visible analysis snapshots."""

import math
from types import SimpleNamespace

import numpy as np

from .calc.experimental import (
    DEFAULT_GAMMA, DEFAULT_SOFT_LAMBDA, METHOD_VERSION, k_adjusted_index, soft_k_fit,
)
from .calc.preprocess import preprocess
from .scenarios import _load_selected_runs, _run_ids, uncorrected_indices


MAX_COMPARISON_RUNS = 100


def _parameter(payload, name, default, maximum):
    value = payload.get(name, default)
    if isinstance(value, bool):
        raise ValueError(f"{name} must be between 0 and {maximum}")
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{name} must be between 0 and {maximum}") from None
    if not math.isfinite(value) or not 0 <= value <= maximum:
        raise ValueError(f"{name} must be between 0 and {maximum}")
    return value


def _wells(result):
    test, ref = (result['curves'][key] for key in ('test_raw', 'ref_raw'))
    if not np.array_equal(test['t'], ref['t']):
        raise ValueError('stored raw curve timestamps differ')
    return preprocess(SimpleNamespace(t=test['t'], test=test['y'], ref=ref['y']))


def _calculation_error(label, exc):
    detail = str(exc).strip() or type(exc).__name__
    return f'{label}: {detail}'


def compute_experimental_candidate(
    result, gamma=DEFAULT_GAMMA, soft_lambda=DEFAULT_SOFT_LAMBDA
):
    """Compute versioned candidates from one immutable stored result snapshot."""
    candidate = dict(
        gamma=gamma,
        soft_lambda=soft_lambda,
        index_k_adjusted=None,
        index_soft_k=None,
        soft_k_test=None,
        soft_k_ref=None,
        soft_min_r2=None,
        error=None,
    )
    errors = []
    try:
        candidate['index_k_adjusted'] = k_adjusted_index(
            result['fit_test'], result['fit_ref'], gamma
        )
    except Exception as exc:
        errors.append(_calculation_error('K-adjusted RSF', exc))
    try:
        soft = soft_k_fit(*_wells(result), soft_lambda)
        candidate.update(
            index_soft_k=soft.index,
            soft_k_test=soft.k_test,
            soft_k_ref=soft.k_ref,
            soft_min_r2=soft.min_r2,
        )
    except Exception as exc:
        errors.append(_calculation_error('Soft-K', exc))
    candidate['error'] = '; '.join(errors) or None
    return candidate


def build_index_comparison(db, company_id, payload):
    gamma = _parameter(payload, 'gamma', DEFAULT_GAMMA, 1)
    strength = _parameter(payload, 'soft_lambda', DEFAULT_SOFT_LAMBDA, 10)
    run_ids = _run_ids(payload)
    if len(run_ids) > MAX_COMPARISON_RUNS:
        raise ValueError(f'최대 {MAX_COMPARISON_RUNS}개 분석 결과를 선택하세요.')
    rows = []
    for run, source, batch in _load_selected_runs(db, company_id, run_ids):
        result = run.result
        row = dict(run_id=run.id, source_id=source.id, batch_id=batch.id,
                   filename=source.filename, serial=source.serial, channel=source.channel,
                   concentration=run.concentration, index_original=result.get('index_original'),
                   index_k_adjusted=None, index_soft_k=None, index_t50=None,
                   raw_delta_t50=result.get('raw_delta_t50'), soft_k_test=None,
                   soft_k_ref=None, soft_min_r2=None, error=None)
        errors = []
        try:
            row['index_t50'] = uncorrected_indices(result)['index_t50']
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            errors.append(f'ΔT50: {exc}')
        candidate = compute_experimental_candidate(result, gamma, strength)
        row.update(
            index_k_adjusted=candidate['index_k_adjusted'],
            index_soft_k=candidate['index_soft_k'],
            soft_k_test=candidate['soft_k_test'],
            soft_k_ref=candidate['soft_k_ref'],
            soft_min_r2=candidate['soft_min_r2'],
        )
        if candidate['error'] is not None:
            errors.append(candidate['error'])
        row['error'] = '; '.join(errors) or None
        rows.append(row)
    return dict(gamma=gamma, soft_lambda=strength, method_version=METHOD_VERSION, results=rows)
