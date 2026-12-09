from dataclasses import dataclass

import numpy as np
from numpy.typing import NDArray


@dataclass(frozen=True, slots=True)
class Well:
    t: NDArray[np.float64]
    y: NDArray[np.float64]
    normalized: NDArray[np.float64]
    peak_ok: bool


def _as_vector(value: object, name: str) -> NDArray[np.float64]:
    try:
        array = np.asarray(value, dtype=float)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"log.{name} must be a numeric array") from exc
    if array.ndim != 1:
        raise ValueError(f"log.{name} must be one-dimensional")
    if not np.all(np.isfinite(array)):
        raise ValueError(f"log.{name} must contain only finite values")
    return array


def _clean_cut(t: NDArray[np.float64], y: NDArray[np.float64], name: str) -> Well:
    keep = np.concatenate(([True], y[1:] != y[:-1]))
    deduplicated_t = t[keep]
    deduplicated_y = y[keep]
    if np.any(np.diff(deduplicated_t) <= 0.0):
        raise ValueError(f"{name} time must increase after duplicate removal")
    if deduplicated_y.size < 2:
        raise ValueError(f"{name} has too few distinct signal values")

    peak_index = int(np.argmax(deduplicated_y))
    peak_ok = peak_index < deduplicated_y.size - 2 or (
        deduplicated_y.size > 5
        and (deduplicated_y[-1] - deduplicated_y[-3])
        / max(float(deduplicated_y.max()), 1.0)
        < 0.005
    )

    cut_t = deduplicated_t[: peak_index + 1] - deduplicated_t[0]
    cut_y = deduplicated_y[: peak_index + 1]
    if cut_y.size < 2:
        raise ValueError(f"{name} does not rise above its initial value")
    scale = float(cut_y.max() - cut_y[0])
    if not np.isfinite(scale) or scale <= 0.0:
        raise ValueError(f"{name} cannot be normalized from its initial value")
    normalized = (cut_y - cut_y[0]) / scale

    return Well(
        t=cut_t.astype(float, copy=False),
        y=cut_y.astype(float, copy=False),
        normalized=normalized.astype(float, copy=False),
        peak_ok=bool(peak_ok),
    )


def preprocess(log: object) -> tuple[Well, Well]:
    """Filter, de-duplicate, peak-cut, and normalize the test and reference wells."""
    try:
        t_value = log.t
        test_value = log.test
        ref_value = log.ref
    except AttributeError as exc:
        raise ValueError("log must provide t, test, and ref arrays") from exc

    t = _as_vector(t_value, "t")
    test = _as_vector(test_value, "test")
    ref = _as_vector(ref_value, "ref")
    if t.size != test.size or t.size != ref.size:
        raise ValueError("log.t, log.test, and log.ref must have equal lengths")
    if t.size < 2:
        raise ValueError("log must contain at least two observations")
    if np.any(np.diff(t) < 0.0):
        raise ValueError("log.t must be non-decreasing")

    valid = test > 0.0
    if np.count_nonzero(valid) < 2:
        raise ValueError("log must contain at least two observations with test > 0")
    filtered_t = t[valid]
    return (
        _clean_cut(filtered_t, test[valid], "test"),
        _clean_cut(filtered_t, ref[valid], "ref"),
    )
