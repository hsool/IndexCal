import numpy as np
from numpy.typing import NDArray
from scipy.optimize import curve_fit


def _autocatalytic_4pl(
    t: NDArray[np.float64] | float,
    bottom: float,
    ar: float,
    rsf: float,
    k: float,
) -> NDArray[np.float64]:
    time = np.asarray(t, dtype=float)
    z = np.clip(-k * (ar + rsf) * time, -500.0, 500.0)
    return bottom + (ar + rsf) / (1.0 + (ar / rsf) * np.exp(z))


def _validated_vectors(
    t: object, y: object
) -> tuple[NDArray[np.float64], NDArray[np.float64]]:
    try:
        time = np.asarray(t, dtype=float)
        signal = np.asarray(y, dtype=float)
    except (TypeError, ValueError) as exc:
        raise ValueError("t and y must be numeric arrays") from exc
    if time.ndim != 1 or signal.ndim != 1:
        raise ValueError("t and y must be one-dimensional")
    if time.size != signal.size:
        raise ValueError("t and y must have equal lengths")
    if time.size < 5:
        raise ValueError("at least five observations are required for a 4PL fit")
    if not np.all(np.isfinite(time)) or not np.all(np.isfinite(signal)):
        raise ValueError("t and y must contain only finite values")
    if np.any(np.diff(time) <= 0.0):
        raise ValueError("t must be strictly increasing")
    maximum = float(signal.max())
    if maximum <= 0.0:
        raise ValueError("y must have a positive maximum")
    with np.errstate(over="ignore", invalid="ignore", divide="ignore"):
        normalized = signal / maximum
    if not np.all(np.isfinite(normalized)):
        raise ValueError("y cannot be normalized to finite values")
    if float(np.ptp(normalized)) == 0.0:
        raise ValueError("y must vary for a 4PL fit")
    return time, normalized


def fit_4pl(t: object, y: object) -> dict[str, float]:
    """Fit the report's autocatalytic 4PL model and return full-precision metrics."""
    time, normalized = _validated_vectors(t, y)
    bounds = (
        [0.0, 0.1, 1e-5, 0.001],
        [0.5, 1.5, 0.5, 0.2],
    )
    try:
        parameters, _ = curve_fit(
            _autocatalytic_4pl,
            time,
            normalized,
            p0=[0.04, 0.96, 0.006, 0.03],
            bounds=bounds,
            maxfev=30_000,
        )
    except (RuntimeError, TypeError, ValueError, FloatingPointError) as exc:
        raise ValueError("4PL fit did not converge") from exc

    predicted = _autocatalytic_4pl(time, *parameters)
    residual_sum = float(np.sum((normalized - predicted) ** 2))
    total_sum = float(np.sum((normalized - np.mean(normalized)) ** 2))
    if total_sum <= 0.0:
        raise ValueError("R2 is undefined for a constant signal")
    r2 = 1.0 - residual_sum / total_sum

    bottom, ar, rsf, k = (float(value) for value in parameters)
    norm_rsf = rsf / (ar + rsf)
    values = (bottom, ar, rsf, k, norm_rsf, r2)
    if not all(np.isfinite(value) for value in values):
        raise ValueError("4PL fit produced non-finite metrics")
    return {
        "Bottom": bottom,
        "AR": ar,
        "RSF": rsf,
        "K": k,
        "NormRSF": norm_rsf,
        "R2": r2,
    }
