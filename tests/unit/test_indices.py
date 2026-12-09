import json
from types import SimpleNamespace

import numpy as np
import pytest

from indexcal.calc.fit import fit_4pl
from indexcal.calc.indices import analyze
from indexcal.calc.preprocess import preprocess


def _curve(
    t: np.ndarray,
    bottom: float = 0.04,
    ar: float = 0.96,
    rsf: float = 0.006,
    k: float = 0.03,
) -> np.ndarray:
    z = np.clip(-k * (ar + rsf) * t, -500.0, 500.0)
    return bottom + (ar + rsf) / (1.0 + (ar / rsf) * np.exp(z))


def _log(test_shift: float = 0.0) -> SimpleNamespace:
    t = np.linspace(0.0, 400.0, 201)
    ref = _curve(t)
    test = _curve(t + test_shift)
    # Two post-peak readings exercise the report's peak cut and positive peak flag.
    t = np.concatenate((t, [402.0, 404.0]))
    ref = np.concatenate((ref, [ref[-1] - 0.001, ref[-1] - 0.002]))
    test = np.concatenate((test, [test[-1] - 0.001, test[-1] - 0.002]))
    return SimpleNamespace(t=t, test=test, ref=ref)


def test_preprocess_removes_consecutive_duplicates_and_normalizes():
    log = SimpleNamespace(
        t=np.arange(8.0),
        test=np.array([0.0, 1.0, 1.0, 2.0, 3.0, 4.0, 3.9, 3.8]),
        ref=np.array([0.0, 2.0, 2.0, 3.0, 5.0, 6.0, 5.9, 5.8]),
    )

    test, ref = preprocess(log)

    assert test.t.tolist() == [0.0, 2.0, 3.0, 4.0]
    assert test.y.tolist() == [1.0, 2.0, 3.0, 4.0]
    assert test.normalized.tolist() == pytest.approx([0.0, 1 / 3, 2 / 3, 1.0])
    assert ref.normalized.tolist() == pytest.approx([0.0, 0.25, 0.75, 1.0])
    assert test.peak_ok is True
    assert ref.peak_ok is True


def test_fit_4pl_matches_reference_curve():
    t = np.linspace(0.0, 400.0, 201)
    result = fit_4pl(t, _curve(t))

    assert set(result) == {"Bottom", "AR", "RSF", "K", "NormRSF", "R2"}
    assert result["NormRSF"] == pytest.approx(
        result["RSF"] / (result["AR"] + result["RSF"]), rel=1e-14
    )
    assert result["R2"] > 0.999999


def test_identical_wells_have_baseline_indices_and_json_safe_curves():
    result = analyze(_log(), calibrated=True)

    assert result["raw_delta_t50"] == pytest.approx(0.0, abs=1e-12)
    assert result["net_delta_t50"] == pytest.approx(0.0, abs=1e-12)
    assert result["raw_delta_auc"] == pytest.approx(0.0, abs=1e-12)
    assert result["net_delta_auc"] == pytest.approx(0.0, abs=1e-12)
    assert result["index_original"] == pytest.approx(1.0, abs=1e-12)
    assert result["index_t50"] == pytest.approx(1.0, abs=1e-12)
    assert result["index_auc"] == pytest.approx(1.0, abs=1e-12)
    assert result["peak_test"] is True
    assert result["peak_ref"] is True
    json.dumps(result, allow_nan=False)


def test_default_analysis_is_explicitly_uncorrected():
    result = analyze(_log(test_shift=8.0))
    assert result['alpha'] == 1
    assert not result['calibration_enabled'] and not result['calibrated']
    assert 'CALIBRATION_MISSING' not in result['warnings']


def test_analyze_preserves_report_v6_calculation_order():
    alpha = 1.03
    result = analyze(_log(test_shift=8.0), alpha=alpha, calibrated=True)

    test, ref = preprocess(_log(test_shift=8.0))
    expected_t50_test = float(np.interp(0.5, test.normalized, test.t))
    expected_t50_ref = float(np.interp(0.5, ref.normalized, ref.t))
    expected_raw_delta = expected_t50_ref - expected_t50_test
    expected_net_delta = expected_t50_ref - alpha * expected_t50_test
    raw_end = min(test.t[-1], ref.t[-1])
    raw_grid = np.linspace(0.0, raw_end, 500)
    expected_raw_auc = float(
        np.trapezoid(np.interp(raw_grid, test.t, test.normalized), raw_grid)
        - np.trapezoid(np.interp(raw_grid, ref.t, ref.normalized), raw_grid)
    )
    corrected_end = min(test.t[-1] * alpha, ref.t[-1])
    grid = np.linspace(0.0, corrected_end, 500)
    expected_net_auc = float(
        np.trapezoid(
            np.interp(grid, test.t * alpha, test.normalized), grid
        )
        - np.trapezoid(np.interp(grid, ref.t, ref.normalized), grid)
    )
    fit_ref = fit_4pl(ref.t, ref.y)
    fit_test = fit_4pl(test.t, test.y)
    expected_original_index = (
        (fit_test["NormRSF"] - fit_ref["NormRSF"]) * 1000.0 + 5.0
    ) / 5.0
    expected_t50_index = (
        fit_ref["NormRSF"]
        * 1000.0
        * (np.exp(fit_ref["K"] * expected_net_delta) - 1.0)
        + 5.0
    ) / 5.0
    expected_auc_index = (
        fit_ref["NormRSF"]
        * 1000.0
        * (np.exp(fit_ref["K"] * expected_net_auc) - 1.0)
        + 5.0
    ) / 5.0

    assert result["t50_test"] == expected_t50_test
    assert result["t50_ref"] == expected_t50_ref
    assert result["raw_delta_t50"] == expected_raw_delta
    assert result["net_delta_t50"] == expected_net_delta
    assert result["raw_delta_auc"] == expected_raw_auc
    assert result["net_delta_auc"] == expected_net_auc
    assert result["index_original"] == expected_original_index
    assert result["index_t50"] == pytest.approx(expected_t50_index, rel=1e-14)
    assert result["index_auc"] == pytest.approx(expected_auc_index, rel=1e-14)
    assert result["k_diff_percent"] == (
        fit_test["K"] / fit_ref["K"] - 1.0
    ) * 100.0
    assert result["min_r2"] == min(fit_test["R2"], fit_ref["R2"])
    assert result["alpha"] == alpha


@pytest.mark.parametrize("alpha", [0.0, -1.0, np.inf, np.nan])
def test_analyze_rejects_invalid_alpha(alpha):
    with pytest.raises(ValueError, match="alpha"):
        analyze(_log(), alpha=alpha)


def test_duplicate_timestamp_only_allowed_when_well_duplicates_collapse():
    log = SimpleNamespace(t=np.array([0., 1., 1., 2., 3.]), test=np.array([1., 2., 2., 3., 4.]), ref=np.array([1., 2., 2., 3., 4.]))
    assert preprocess(log)[0].t.tolist() == [0., 1., 2., 3.]
    log.test[2] = 2.5
    with pytest.raises(ValueError, match='duplicate removal'):
        preprocess(log)


def test_noisy_prepeak_signal_retains_v6_interpolation_and_warning():
    log = _log()
    log.test[180] = log.test[179] - .00001
    result = analyze(log, calibrated=True)
    test, _ = preprocess(log)
    assert result['t50_test'] == float(np.interp(.5, test.normalized, test.t))
    assert 'NONMONOTONIC_SIGNAL' in result['warnings']
