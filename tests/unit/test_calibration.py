from types import SimpleNamespace

import numpy as np
import pytest

from indexcal.calc.calibration import calibration_member, group_calibration
from indexcal.calc.preprocess import preprocess
from indexcal.calc.qc import quality_flags


def _log(
    test: list[float], ref: list[float], step: float = 10.0
) -> SimpleNamespace:
    return SimpleNamespace(
        t=np.arange(len(test), dtype=float) * step,
        test=np.asarray(test, dtype=float),
        ref=np.asarray(ref, dtype=float),
    )


def test_preprocess_returns_normalized_peak_cut_wells():
    test, ref = preprocess(
        _log(
            [0.0, 1.0, 1.0, 3.0, 5.0, 4.0, 3.0],
            [0.0, 2.0, 2.0, 4.0, 6.0, 5.0, 4.0],
        )
    )

    assert test.t.tolist() == [0.0, 20.0, 30.0]
    assert test.y.tolist() == [1.0, 3.0, 5.0]
    assert test.normalized.tolist() == [0.0, 0.5, 1.0]
    assert test.peak_ok is True
    assert ref.t.tolist() == [0.0, 20.0, 30.0]
    assert ref.normalized.tolist() == [0.0, 0.5, 1.0]
    assert ref.peak_ok is True


def test_calibration_member_rounds_ratio_from_unrounded_t50_values():
    member = calibration_member(
        _log(
            [1.0, 5.5, 9.5, 11.0, 10.5, 10.0, 9.0],
            [1.0, 3.0, 5.0, 8.5, 11.0, 10.0, 9.0],
        )
    )

    assert member == {
        "t50_test": 11.25,
        "t50_ref": 22.86,
        "alpha": 2.03175,
    }


def test_group_calibration_uses_rounded_member_ratios_and_sample_sd():
    result = group_calibration(
        [
            {"alpha": 1.1111149},
            {"alpha": 1.2222249},
            {"alpha": 1.3333349},
        ]
    )

    assert result == {"alpha": 1.22222, "sd": 0.11111, "n": 3}


def test_group_calibration_single_member_has_zero_sd():
    assert group_calibration([{"alpha": 1.23456}]) == {
        "alpha": 1.23456,
        "sd": 0.0,
        "n": 1,
    }


@pytest.mark.parametrize("alpha", [0.0, -1.0, float("nan"), float("inf")])
def test_group_calibration_rejects_non_positive_or_non_finite_alpha(alpha):
    with pytest.raises(ValueError, match="positive finite"):
        group_calibration([{"alpha": alpha}])


@pytest.mark.parametrize(
    ("index_original", "index_t50", "expected"),
    [
        (0.97, 0.949999, "REF_VOLUME_CHECK"),
        (0.989999, 1.05, "INDEX_DIRECTION_MISMATCH"),
        (1.05, 1.10, "HIGH_SIGNAL_AGREEMENT"),
        (0.99, 1.12, "TEST_VOLUME_OR_SIGNAL_CHECK"),
        (0.96, 0.95, "BASELINE_RANGE"),
        (1.05, 1.049999, "BASELINE_RANGE"),
        (1.00, 1.05, "REVIEW_RANGE"),
    ],
)
def test_quality_flags_preserve_v6_boundaries(
    index_original, index_t50, expected
):
    assert quality_flags(
        index_original, index_t50, 1.0, True, True, True
    ) == [expected]


def test_quality_flags_preserve_v6_branch_priority():
    assert quality_flags(1.00, 1.12, 1.0, True, True, True) == [
        "TEST_VOLUME_OR_SIGNAL_CHECK"
    ]


def test_quality_flags_append_independent_warnings():
    assert quality_flags(1.0, 1.0, float("nan"), False, True, False) == [
        "BASELINE_RANGE",
        "PEAK_NOT_REACHED",
        "FIT_R2_LOW",
        "CALIBRATION_MISSING",
    ]


@pytest.mark.parametrize('difference, expected', [(5, False), (-5, False), (5.01, True), (-7, True)])
def test_provisional_kinetic_warning(difference, expected):
    flags = quality_flags(1.0, 1.0, 1.0, True, True, None, difference)
    assert ('K_DIFF_HIGH' in flags) == expected
    assert 'CALIBRATION_MISSING' not in flags


def test_reverse_direction_mismatch():
    assert 'INDEX_DIRECTION_MISMATCH' in quality_flags(1.05, .98, 1, True, True, None)
