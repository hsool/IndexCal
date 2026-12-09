import math

import numpy as np

from .fit import fit_4pl
from .preprocess import Well, preprocess
from .qc import quality_flags


def _t50(well: Well, name: str) -> float:
    value = float(np.interp(0.5, well.normalized, well.t))
    if not math.isfinite(value):
        raise ValueError(f"{name} T50 is undefined")
    return value


def _delta_auc(
    test: Well, ref: Well, alpha: float
) -> tuple[float, float]:
    raw_end = min(float(test.t[-1]), float(ref.t[-1]))
    corrected_end = min(float(test.t[-1]) * alpha, float(ref.t[-1]))
    if raw_end <= 0.0 or corrected_end <= 0.0:
        raise ValueError("AUC common interval must have positive duration")

    raw_grid = np.linspace(0.0, raw_end, 500)
    raw_test_auc = np.trapezoid(
        np.interp(raw_grid, test.t, test.normalized), raw_grid
    )
    raw_ref_auc = np.trapezoid(
        np.interp(raw_grid, ref.t, ref.normalized), raw_grid
    )
    raw_delta = float(raw_test_auc - raw_ref_auc)

    corrected_grid = np.linspace(0.0, corrected_end, 500)
    corrected_test_auc = np.trapezoid(
        np.interp(corrected_grid, test.t * alpha, test.normalized),
        corrected_grid,
    )
    corrected_ref_auc = np.trapezoid(
        np.interp(corrected_grid, ref.t, ref.normalized), corrected_grid
    )
    corrected_delta = float(corrected_test_auc - corrected_ref_auc)
    if not math.isfinite(raw_delta) or not math.isfinite(corrected_delta):
        raise ValueError("AUC calculation produced a non-finite result")
    return raw_delta, corrected_delta


def _index_from_delta(norm_rsf_ref: float, k_ref: float, delta: float) -> float:
    try:
        with np.errstate(over="raise", invalid="raise"):
            exponential = float(np.exp(k_ref * delta))
    except FloatingPointError as exc:
        raise ValueError("index calculation overflowed") from exc
    value = (norm_rsf_ref * 1000.0 * (exponential - 1.0) + 5.0) / 5.0
    if not math.isfinite(value):
        raise ValueError("index calculation produced a non-finite result")
    return value


def _raw_curves(log: object) -> dict[str, dict[str, list[float]]]:
    time = np.asarray(log.t, dtype=float).tolist()
    return {
        "test_raw": {
            "t": time,
            "y": np.asarray(log.test, dtype=float).tolist(),
        },
        "ref_raw": {
            "t": time.copy(),
            "y": np.asarray(log.ref, dtype=float).tolist(),
        },
    }


def analyze(
    log: object, alpha: float = 1.0, calibrated: bool | None = None
) -> dict[str, object]:
    """Calculate the three report-v6 indices and their numeric QC inputs."""
    if isinstance(alpha, bool):
        raise ValueError("alpha must be a positive finite number")
    try:
        effective_alpha = float(alpha)
    except (TypeError, ValueError) as exc:
        raise ValueError("alpha must be a positive finite number") from exc
    if not math.isfinite(effective_alpha) or effective_alpha <= 0.0:
        raise ValueError("alpha must be a positive finite number")

    test, ref = preprocess(log)
    t50_test = _t50(test, "test")
    t50_ref = _t50(ref, "ref")
    raw_delta_t50 = t50_ref - t50_test
    net_delta_t50 = t50_ref - effective_alpha * t50_test
    raw_delta_auc, net_delta_auc = _delta_auc(test, ref, effective_alpha)

    fit_ref = fit_4pl(ref.t, ref.y)
    fit_test = fit_4pl(test.t, test.y)
    norm_rsf_ref = fit_ref["NormRSF"]
    index_original = (
        (fit_test["NormRSF"] - norm_rsf_ref) * 1000.0 + 5.0
    ) / 5.0
    index_t50 = _index_from_delta(
        norm_rsf_ref, fit_ref["K"], net_delta_t50
    )
    index_auc = _index_from_delta(
        norm_rsf_ref, fit_ref["K"], net_delta_auc
    )
    k_diff_percent = (fit_test["K"] / fit_ref["K"] - 1.0) * 100.0
    min_r2 = min(fit_test["R2"], fit_ref["R2"])
    metrics = (
        index_original,
        t50_test,
        t50_ref,
        raw_delta_t50,
        net_delta_t50,
        raw_delta_auc,
        net_delta_auc,
        k_diff_percent,
        min_r2,
    )
    if not all(math.isfinite(value) for value in metrics):
        raise ValueError("analysis produced a non-finite metric")

    warning_values = quality_flags(
        index_original,
        index_t50,
        min_r2,
        test.peak_ok,
        ref.peak_ok,
        calibrated,
        k_diff_percent,
    )
    if not isinstance(warning_values, list) or not all(
        isinstance(value, str) for value in warning_values
    ):
        raise TypeError("quality_flags must return a list of strings")
    if any(np.any(np.diff(well.normalized) < 0.0) for well in (test, ref)):
        warning_values.append("NONMONOTONIC_SIGNAL")

    curves = _raw_curves(log)
    curves.update(
        {
            "test_processed": {
                "t": test.t.tolist(),
                "y": test.normalized.tolist(),
            },
            "ref_processed": {
                "t": ref.t.tolist(),
                "y": ref.normalized.tolist(),
            },
        }
    )
    return {
        "alpha": effective_alpha,
        "calibrated": bool(calibrated),
        "calibration_enabled": calibrated is not None,
        "index_original": index_original,
        "index_t50": index_t50,
        "index_auc": index_auc,
        "t50_test": t50_test,
        "t50_ref": t50_ref,
        "raw_delta_t50": raw_delta_t50,
        "net_delta_t50": net_delta_t50,
        "raw_delta_auc": raw_delta_auc,
        "net_delta_auc": net_delta_auc,
        "fit_test": fit_test,
        "fit_ref": fit_ref,
        "peak_test": test.peak_ok,
        "peak_ref": ref.peak_ok,
        "k_diff_percent": k_diff_percent,
        "min_r2": min_r2,
        "warnings": warning_values,
        "curves": curves,
    }
