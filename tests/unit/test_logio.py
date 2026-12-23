from __future__ import annotations

from datetime import datetime, timedelta

import numpy as np
import pytest

from indexcal.calc.indices import analyze
from indexcal.calc.logio import ParsedLog, parse_log


FILENAME = "LOG_00023003560002_CH1_20261208_172511.csv"
HEADER = "DATE,TIME,SEQ_NUM,TEST,RET\n"


def _csv(
    timestamps: list[datetime],
    *,
    test: list[float] | None = None,
    ref: list[float] | None = None,
) -> bytes:
    test_values = test if test is not None else [1000.0 + i for i in range(len(timestamps))]
    ref_values = ref if ref is not None else [2000.0 + i for i in range(len(timestamps))]
    lines = [HEADER.rstrip("\n")]
    for index, (stamp, test_value, ref_value) in enumerate(
        zip(timestamps, test_values, ref_values, strict=True), start=1
    ):
        lines.append(
            f"{stamp:%Y-%m-%d},{stamp:%H:%M:%S},{index},{test_value},{ref_value}"
        )
    return ("\n".join(lines) + "\n").encode()


def test_parse_normal_long_log_keeps_all_rows_and_full_elapsed_time() -> None:
    start = datetime(2026, 12, 8, 17, 0, 0)
    timestamps = [start + timedelta(seconds=i) for i in range(1_001)]

    parsed = parse_log(f"/upload/path/{FILENAME}", _csv(timestamps))

    assert isinstance(parsed, ParsedLog)
    assert parsed.filename == FILENAME
    assert parsed.serial == "00023003560002"
    assert parsed.channel == "CH1"
    assert parsed.observed_start == "2026-12-08T17:00:00"
    assert parsed.observed_end == "2026-12-08T17:16:40"
    assert parsed.t.dtype == np.dtype(float)
    assert parsed.t.shape == (1_001,)
    assert parsed.t[0] == 0.0
    assert parsed.t[-1] == 1_000.0
    assert parsed.repairs == []


def test_repairs_real_isolated_anomaly_shape_at_physical_row_250() -> None:
    start = datetime(2026, 12, 8, 17, 16, 46)
    correct = [start + timedelta(seconds=i) for i in range(501)]
    observed = correct.copy()
    observed[248] -= timedelta(hours=9)
    test_values = [float(i * 3 + 0.25) for i in range(501)]
    ref_values = [float(i * 7 + 0.5) for i in range(501)]

    parsed = parse_log(
        FILENAME,
        _csv(observed, test=test_values, ref=ref_values),
    )

    assert parsed.repairs == [
        {
            "row": 250,
            "original": "2026-12-08T08:20:54",
            "corrected": "2026-12-08T17:20:54",
            "offset_seconds": 32_400,
            "reason": "isolated 9-hour timestamp offset",
        }
    ]
    np.testing.assert_array_equal(parsed.t, np.arange(501, dtype=float))
    np.testing.assert_array_equal(parsed.test, np.asarray(test_values))
    np.testing.assert_array_equal(parsed.ref, np.asarray(ref_values))


def test_repairs_contiguous_nine_hour_block_without_reordering() -> None:
    start = datetime(2026, 12, 8, 17, 0, 0)
    correct = [start + timedelta(seconds=i) for i in range(8)]
    observed = correct.copy()
    observed[3] -= timedelta(hours=9)
    observed[4] -= timedelta(hours=9)

    parsed = parse_log(FILENAME, _csv(observed))

    assert [repair["row"] for repair in parsed.repairs] == [5, 6]
    assert [repair["offset_seconds"] for repair in parsed.repairs] == [32_400, 32_400]
    assert {repair["reason"] for repair in parsed.repairs} == {
        "contiguous 9-hour timestamp offset"
    }
    np.testing.assert_array_equal(parsed.t, np.arange(8, dtype=float))


@pytest.mark.parametrize(
    ("index", "shift", "expected_original", "expected_corrected"),
    [
        (0, timedelta(hours=-9), "2026-12-08T08:00:00", "2026-12-08T17:00:00"),
        (-1, timedelta(hours=9), "2026-12-09T02:00:05", "2026-12-08T17:00:05"),
    ],
)
def test_repairs_unambiguous_ordered_endpoint(
    index: int,
    shift: timedelta,
    expected_original: str,
    expected_corrected: str,
) -> None:
    start = datetime(2026, 12, 8, 17, 0, 0)
    observed = [start + timedelta(seconds=i) for i in range(6)]
    observed[index] += shift

    parsed = parse_log(FILENAME, _csv(observed))

    assert parsed.repairs == [
        {
            "row": 2 if index == 0 else 7,
            "original": expected_original,
            "corrected": expected_corrected,
            "offset_seconds": 32_400 if index == 0 else -32_400,
            "reason": "endpoint 9-hour timestamp offset",
        }
    ]
    np.testing.assert_array_equal(parsed.t, np.arange(6, dtype=float))


def test_midnight_transition_is_preserved_without_repair() -> None:
    timestamps = [
        datetime(2026, 12, 8, 23, 59, 58) + timedelta(seconds=i)
        for i in range(5)
    ]

    parsed = parse_log(FILENAME, _csv(timestamps))

    assert parsed.observed_start == "2026-12-08T23:59:58"
    assert parsed.observed_end == "2026-12-09T00:00:02"
    assert parsed.repairs == []
    np.testing.assert_array_equal(parsed.t, np.arange(5, dtype=float))


def test_nine_hour_jump_and_repeated_second_recover_without_losing_samples():
    start = datetime(2026, 12, 23, 17, 9, 58)
    elapsed = [i for i in range(505) if i not in {68, 233, 411}]
    expected = [start + timedelta(seconds=i) for i in elapsed]
    observed = expected.copy()
    jump = elapsed.index(97)  # 17:11:35
    slip = elapsed.index(407)  # 17:16:45
    observed[jump] -= timedelta(hours=9)
    observed[slip] += timedelta(seconds=1)
    test = (1 + 50000 / (1 + np.exp(-.03 * (np.asarray(elapsed) - 190)))).tolist()
    ref = (1 + 49000 / (1 + np.exp(-.03 * (np.asarray(elapsed) - 195)))).tolist()
    raw = _csv(observed, test=test, ref=ref).replace(b',08:11:35,', b',8:11:35,')

    parsed = parse_log(FILENAME, raw)
    np.testing.assert_array_equal(parsed.t, elapsed)
    np.testing.assert_array_equal(parsed.test, test)
    np.testing.assert_array_equal(parsed.ref, ref)
    assert [(row['row'], row['offset_seconds']) for row in parsed.repairs] == [(jump + 2, 32400), (slip + 2, -1)]
    assert parsed.repairs[1]['corrected'] == '2026-12-23T17:16:45'
    assert parsed.repairs[1]['original'] == '2026-12-23T17:16:46'
    baseline = analyze(parse_log(FILENAME, _csv(expected, test=test, ref=ref)))
    actual = analyze(parsed)
    for key in ('index_original', 'index_t50', 'index_auc'):
        assert np.isfinite(actual[key])
        assert actual[key] == baseline[key]


def test_repeated_second_before_an_empty_second_moves_only_the_later_row():
    start = datetime(2026, 12, 23, 17)
    parsed = parse_log(FILENAME, _csv([start + timedelta(seconds=i) for i in [0, 1, 2, 2, 4, 5]]))
    np.testing.assert_array_equal(parsed.t, np.arange(6))
    assert [(row['row'], row['offset_seconds']) for row in parsed.repairs] == [(5, 1)]


@pytest.mark.parametrize('seconds', [[0, 1, 3, 3, 5, 6], [0, 1, 3, 3, 3, 4, 5]])
def test_ambiguous_duplicate_seconds_are_not_silently_shifted(seconds):
    start = datetime(2026, 12, 23, 17)
    parsed = parse_log(FILENAME, _csv([start + timedelta(seconds=i) for i in seconds]))
    np.testing.assert_array_equal(parsed.t, seconds)
    assert parsed.repairs == []


def test_large_valid_gap_not_changed_to_another_large_gap():
    start = datetime(2026, 12, 8, 6, 0)
    timestamps = [start] + [start + timedelta(hours=10, seconds=i) for i in range(5)]
    parsed = parse_log(FILENAME, _csv(timestamps))
    assert parsed.repairs == []
    assert parsed.t[-1] == 36004


def test_rejects_ambiguous_half_file_nine_hour_assignment() -> None:
    start = datetime(2026, 12, 8, 17, 0, 0)
    observed = [start + timedelta(seconds=i) for i in range(4)]
    observed[1] -= timedelta(hours=9)
    observed[2] -= timedelta(hours=9)

    with pytest.raises(ValueError, match="ambiguous"):
        parse_log(FILENAME, _csv(observed))


def test_rejects_unresolved_non_nine_hour_order_violation() -> None:
    timestamps = [
        datetime(2026, 12, 8, 17, 0, 0),
        datetime(2026, 12, 8, 16, 59, 59),
        datetime(2026, 12, 8, 17, 0, 1),
    ]

    with pytest.raises(ValueError, match="out of order"):
        parse_log(FILENAME, _csv(timestamps))


def test_adjacent_small_reversals_cannot_validate_each_other():
    start = datetime(2026, 12, 8, 17, 0)
    timestamps = [start + timedelta(seconds=i) for i in [0, 1, 0, -1, 0, 1, 2]]
    with pytest.raises(ValueError, match='local continuity'):
        parse_log(FILENAME, _csv(timestamps))


@pytest.mark.parametrize(
    "filename",
    [
        "sample.csv",
        "LOG_23003560002_CHX_20261208_172511.csv",
        "LOG_23003560002_CH1_20260230_172511.csv",
        "LOG_23003560002_CH1_20261208_256199.csv",
    ],
)
def test_rejects_invalid_basename(filename: str) -> None:
    raw = _csv([datetime(2026, 12, 8, 17, 0, 0)])

    with pytest.raises(ValueError, match="filename"):
        parse_log(filename, raw)


def test_rejects_invalid_header() -> None:
    raw = b"DATE,TIME,SEQ_NUM,TEST,REF\n2026-12-08,17:00:00,1,10,20\n"

    with pytest.raises(ValueError, match="header"):
        parse_log(FILENAME, raw)


@pytest.mark.parametrize("value", ["nan", "inf", "-inf", "not-a-number"])
def test_rejects_non_finite_or_non_numeric_signal(value: str) -> None:
    raw = (
        HEADER + f"2026-12-08,17:00:00,1,{value},20\n"
    ).encode()

    with pytest.raises(ValueError, match="TEST"):
        parse_log(FILENAME, raw)


def test_rejects_row_limit_before_returning_partial_data() -> None:
    timestamps = [datetime(2026, 12, 8, 17, 0, i) for i in range(3)]

    with pytest.raises(ValueError, match="maximum of 2"):
        parse_log(FILENAME, _csv(timestamps), max_rows=2)


@pytest.mark.parametrize(
    "date_and_time",
    ["2026-02-30,17:00:00", "2026-12-08,24:00:00", "2026/12/08,17:00:00"],
)
def test_rejects_invalid_row_date_or_time(date_and_time: str) -> None:
    raw = (HEADER + f"{date_and_time},1,10,20\n").encode()

    with pytest.raises(ValueError, match="date|time|DATE|TIME"):
        parse_log(FILENAME, raw)
