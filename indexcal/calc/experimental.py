"""Read-only research candidates; the report-v6 indices remain unchanged."""

import math
from dataclasses import dataclass
from types import SimpleNamespace

import numpy as np
from scipy.optimize import least_squares
from scipy.special import expit, logit

from .preprocess import Well, preprocess

METHOD_VERSION = "experimental-1"
DEFAULT_GAMMA = 0.86
DEFAULT_SOFT_LAMBDA = 1.0
_DETERMINISTIC_NUMERIC_ERRORS = (
    ArithmeticError,
    IndexError,
    KeyError,
    TypeError,
    ValueError,
)


def _fit_terms(fit: dict) -> tuple[float, float, float]:
    p = float(fit["NormRSF"])
    rate = float(fit["K"]) * (float(fit["AR"]) + float(fit["RSF"]))
    if not math.isfinite(p) or not 0 < p < 1 or not math.isfinite(rate) or rate <= 0:
        raise ValueError("invalid stored NormRSF or effective rate")
    return p, rate, -float(logit(p)) / rate


def k_adjusted_index(test: dict, ref: dict, gamma: float) -> float:
    """Interpolate in log-odds towards evaluation at the reference effective rate."""
    if not math.isfinite(gamma) or not 0 <= gamma <= 1:
        raise ValueError("gamma must be between 0 and 1")
    p_test, rate_test, t50_test = _fit_terms(test)
    p_ref, rate_ref, _ = _fit_terms(ref)
    adjusted = float(expit(float(logit(p_test)) + gamma * (rate_test - rate_ref) * t50_test))
    return 1.0 + 200.0 * (adjusted - p_ref)


def _zero_anchored(t: np.ndarray, log_epsilon: float, log_k: float) -> np.ndarray:
    epsilon, k = np.exp([log_epsilon, log_k])
    return (1.0 + epsilon) * expit(log_epsilon + k * (1.0 + epsilon) * t) - epsilon


def _normalize(well: Well) -> tuple[np.ndarray, np.ndarray]:
    if len(well.y) < 5:
        raise ValueError("too few distinct points for Soft-K")
    baseline = float(np.median(well.y[:3]))
    amplitude = float(np.max(well.y) - baseline)
    if not math.isfinite(amplitude) or amplitude <= 0:
        raise ValueError("invalid Soft-K normalization amplitude")
    # Associate the three-point median with the middle timestamp, not t=0.
    return well.t - well.t[1], (well.y - baseline) / amplitude


@dataclass(frozen=True)
class SoftFit:
    norm_rsf_test: float
    norm_rsf_ref: float
    k_test: float
    k_ref: float
    min_r2: float

    @property
    def index(self) -> float:
        return 1.0 + 200.0 * (self.norm_rsf_test - self.norm_rsf_ref)


def soft_k_fit(test: Well, ref: Well, strength: float) -> SoftFit:
    """Fit two zero-anchored curves, penalizing only their log-K separation."""
    if not math.isfinite(strength) or not 0 <= strength <= 10:
        raise ValueError("Soft-K lambda must be between 0 and 10")
    t_test, y_test = _normalize(test)
    t_ref, y_ref = _normalize(ref)

    def residual(params):
        e_test, e_ref, k_test, k_ref = params
        return np.concatenate((
            _zero_anchored(t_test, e_test, k_test) - y_test,
            _zero_anchored(t_ref, e_ref, k_ref) - y_ref,
            [strength * (k_test - k_ref)],
        ))

    def initial(t, y):
        midpoint = float(t[np.argmin(np.abs(y - 0.5))])
        # A starting guess only; both parameters remain free in the fit.
        return np.clip(-0.03 * midpoint, math.log(1e-7), math.log(0.5))

    lower = np.log([1e-8, 1e-8, 1e-5, 1e-5])
    upper = np.log([1.0, 1.0, 1.0, 1.0])
    params = [initial(t_test, y_test), initial(t_ref, y_ref), math.log(0.03), math.log(0.03)]
    fit = least_squares(residual, params, bounds=(lower, upper), max_nfev=1000)
    if not fit.success or not np.all(np.isfinite(fit.x)):
        raise ValueError("Soft-K fit did not converge")
    if np.any(fit.active_mask):
        raise ValueError("Soft-K fit reached a parameter bound")

    def r2(t, y, e, k):
        total = float(np.sum((y - y.mean()) ** 2))
        if total <= 0:
            raise ValueError("Soft-K R² is undefined")
        return 1.0 - float(np.sum((_zero_anchored(t, e, k) - y) ** 2)) / total

    e_test, e_ref, k_test, k_ref = np.exp(fit.x)
    min_r2 = min(r2(t_test, y_test, fit.x[0], fit.x[2]), r2(t_ref, y_ref, fit.x[1], fit.x[3]))
    return SoftFit(float(e_test / (1 + e_test)), float(e_ref / (1 + e_ref)), float(k_test), float(k_ref), min_r2)


def wells_from_snapshot(result):
    test, ref = (result['curves'][key] for key in ('test_raw', 'ref_raw'))
    if not np.array_equal(test['t'], ref['t']):
        raise ValueError('stored raw curve timestamps differ')
    return preprocess(SimpleNamespace(t=test['t'], test=test['y'], ref=ref['y']))


def _calculation_error(label, exc):
    detail = str(exc).strip() or type(exc).__name__
    return f'{label}: {detail}'


def compute_experimental_candidate(result, gamma=DEFAULT_GAMMA, soft_lambda=DEFAULT_SOFT_LAMBDA):
    """Compute independent candidates from one report-v6 result snapshot."""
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
    except _DETERMINISTIC_NUMERIC_ERRORS as exc:
        errors.append(_calculation_error('K-adjusted RSF', exc))
    try:
        soft = soft_k_fit(*wells_from_snapshot(result), soft_lambda)
        candidate.update(
            index_soft_k=soft.index,
            soft_k_test=soft.k_test,
            soft_k_ref=soft.k_ref,
            soft_min_r2=soft.min_r2,
        )
    except _DETERMINISTIC_NUMERIC_ERRORS as exc:
        errors.append(_calculation_error('Soft-K', exc))
    candidate['error'] = '; '.join(errors) or None
    return candidate
