import math

import numpy as np

from .preprocess import Well, preprocess


def _calibration_t50(well: Well, name: str) -> float:
    value = float(np.interp(0.5, well.normalized, well.t))
    if not math.isfinite(value) or value <= 0.0:
        raise ValueError(f"{name} T50 must be a positive finite number")
    return value


def calibration_member(log: object) -> dict[str, float]:
    """Calculate one report-v6 no-tip calibration record."""
    test, ref = preprocess(log)
    t50_test = _calibration_t50(test, "test")
    t50_ref = _calibration_t50(ref, "ref")
    alpha = t50_ref / t50_test
    if not math.isfinite(alpha) or alpha <= 0.0:
        raise ValueError("calibration ratio must be a positive finite number")
    rounded_alpha = round(alpha, 5)
    if rounded_alpha <= 0.0:
        raise ValueError("rounded calibration ratio must remain positive")
    return {
        "t50_test": round(t50_test, 2),
        "t50_ref": round(t50_ref, 2),
        "alpha": rounded_alpha,
    }


def group_calibration(
    members: list[dict[str, float]],
) -> dict[str, float | int]:
    """Aggregate already-rounded member ratios in report-v6 order."""
    if not members:
        raise ValueError("calibration group must contain at least one member")

    alphas: list[float] = []
    for member in members:
        try:
            raw_alpha = member["alpha"]
        except (KeyError, TypeError) as exc:
            raise ValueError("each calibration member must contain alpha") from exc
        if isinstance(raw_alpha, bool):
            raise ValueError("member alpha must be a positive finite number")
        try:
            alpha = float(raw_alpha)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                "member alpha must be a positive finite number"
            ) from exc
        if not math.isfinite(alpha) or alpha <= 0.0:
            raise ValueError("member alpha must be a positive finite number")
        rounded_alpha = round(alpha, 5)
        if rounded_alpha <= 0.0:
            raise ValueError("rounded member alpha must remain positive")
        alphas.append(rounded_alpha)

    mean = float(np.mean(alphas))
    if not math.isfinite(mean) or mean <= 0.0:
        raise ValueError("calibration mean must be a positive finite number")
    sd = float(np.std(alphas, ddof=1)) if len(alphas) > 1 else 0.0
    if not math.isfinite(sd):
        raise ValueError("calibration standard deviation must be finite")
    return {"alpha": round(mean, 5), "sd": round(sd, 5), "n": len(alphas)}
