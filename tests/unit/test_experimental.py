import math

import numpy as np
import pytest
from scipy.special import expit

from indexcal.calc.experimental import k_adjusted_index, soft_k_fit
from indexcal.calc.preprocess import Well


def fit_at(rate, midpoint, amplitude=0.96):
    p = float(expit(-rate * midpoint))
    return {'NormRSF': p, 'RSF': amplitude * p, 'AR': amplitude * (1 - p), 'K': rate / amplitude}


def test_k_adjustment_endpoints_and_physical_rate():
    ref = fit_at(0.020, 300)
    test = fit_at(0.021, 290, amplitude=0.8)
    original = 1 + 200 * (test['NormRSF'] - ref['NormRSF'])
    assert original < 1
    assert k_adjusted_index(test, ref, 0) == pytest.approx(original)
    expected = 1 + 200 * (expit(-0.020 * 290) - ref['NormRSF'])
    assert expected > 1
    assert k_adjusted_index(test, ref, 1) == pytest.approx(expected)
    halfway = k_adjusted_index(test, ref, 0.86)
    assert original < halfway < expected
    # Different K with equal K*(AR+RSF) must not alter the result.
    equal_rate = fit_at(0.020, 290, amplitude=1.1)
    assert k_adjusted_index(equal_rate, ref, 0.86) == pytest.approx(expected)
    with pytest.raises(ValueError):
        k_adjusted_index(test, ref, math.nan)


def synthetic_well(epsilon, k, baseline, amplitude):
    t = np.arange(0., 1001.)
    # The middle of the first three observations is the zero anchor.
    u = (1 + epsilon) * expit(math.log(epsilon) + k * (1 + epsilon) * (t - t[1])) - epsilon
    return Well(t, baseline + amplitude * u, (u-u[0])/(u.max()-u[0]), True)


def test_soft_k_free_fit_recovers_two_parameters_and_regularizes_rate():
    test = synthetic_well(0.0042, 0.03, 1200, 42000)
    ref = synthetic_well(0.0039, 0.026, 3000, 57000)
    free = soft_k_fit(test, ref, 0)
    assert free.k_test == pytest.approx(0.03, rel=1e-6)
    assert free.k_ref == pytest.approx(0.026, rel=1e-6)
    assert free.norm_rsf_test == pytest.approx(0.0042/1.0042, rel=1e-6)
    assert free.norm_rsf_ref == pytest.approx(0.0039/1.0039, rel=1e-6)
    assert free.min_r2 > 0.999999
    penalized = soft_k_fit(test, ref, 1)
    assert 0 < abs(math.log(penalized.k_test/penalized.k_ref)) < abs(math.log(free.k_test/free.k_ref))
    assert penalized.min_r2 > 0.99
    assert soft_k_fit(test, test, 1).index == pytest.approx(1)
    with pytest.raises(ValueError):
        soft_k_fit(test, ref, 11)
