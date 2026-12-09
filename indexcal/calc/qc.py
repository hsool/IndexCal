import math

K_DIFF_REVIEW_PERCENT = 5.0


def comparison_review_flags(index_original, index_t50, k_diff_percent):
    """Exploratory consistency checks, not validated rejection criteria."""
    flags = []
    if (index_original < 0.99 and index_t50 >= 1.05) or (index_t50 < 0.99 and index_original >= 1.05):
        flags.append("INDEX_DIRECTION_MISMATCH")
    if k_diff_percent is not None and math.isfinite(k_diff_percent) and abs(k_diff_percent) > K_DIFF_REVIEW_PERCENT:
        flags.append("K_DIFF_HIGH")
    return flags


def _low_or_missing_r2(value: object) -> bool:
    if isinstance(value, bool):
        return True
    try:
        r2 = float(value)
    except (TypeError, ValueError):
        return True
    return not math.isfinite(r2) or r2 < 0.999


def quality_flags(
    index_original: float,
    index_t50: float,
    min_r2: float,
    peak_test: bool,
    peak_ref: bool,
    calibrated: bool | None,
    k_diff_percent: float | None = None,
) -> list[str]:
    """Return one neutral v6 range label followed by applicable QC warnings."""
    if index_t50 < 0.95 and 0.97 <= index_original <= 1.04:
        status = "REF_VOLUME_CHECK"
    elif index_original < 0.99 and index_t50 >= 1.05:
        status = "INDEX_DIRECTION_MISMATCH"
    elif index_original >= 1.05 and index_t50 >= 1.10:
        status = "HIGH_SIGNAL_AGREEMENT"
    elif 0.99 <= index_original <= 1.04 and index_t50 >= 1.12:
        status = "TEST_VOLUME_OR_SIGNAL_CHECK"
    elif 0.95 <= index_t50 < 1.05 and 0.96 <= index_original <= 1.05:
        status = "BASELINE_RANGE"
    else:
        status = "REVIEW_RANGE"

    flags = [status]
    if not (peak_test and peak_ref):
        flags.append("PEAK_NOT_REACHED")
    if _low_or_missing_r2(min_r2):
        flags.append("FIT_R2_LOW")
    if calibrated is False:
        flags.append("CALIBRATION_MISSING")
    for flag in comparison_review_flags(index_original, index_t50, k_diff_percent):
        if flag not in flags:
            flags.append(flag)
    return flags
