"""Conservative repair of the instrument's known nine-hour timestamp anomaly."""

from __future__ import annotations

import math
from datetime import datetime, timedelta
from statistics import median
from typing import Sequence

_NINE_HOURS_SECONDS = 9 * 60 * 60
_OFFSETS = (-_NINE_HOURS_SECONDS, 0, _NINE_HOURS_SECONDS)
_SCORE_TOLERANCE = 1e-12
_LOCAL_CONTINUITY_RATIO = 4.0


def _iso(value: datetime) -> str:
    return value.isoformat(timespec="seconds")


def _score_equal(left: float, right: float) -> bool:
    scale = max(1.0, abs(left), abs(right))
    return abs(left - right) <= _SCORE_TOLERANCE * scale


def _folded_nominal_interval(deltas: Sequence[float]) -> float:
    """Estimate cadence after allowing only differences of nine-hour offsets."""
    folded: list[float] = []
    for delta in deltas:
        if delta == 0.0:
            continue
        possible = [
            delta + multiple * _NINE_HOURS_SECONDS
            for multiple in range(-2, 3)
            if delta + multiple * _NINE_HOURS_SECONDS > 0.0
        ]
        if possible:
            folded.append(min(possible))
    if not folded:
        raise ValueError("timestamps are out of order and cannot be repaired by a 9-hour offset")
    return float(median(folded))


def _interval_cost(interval: float, nominal: float) -> float:
    return abs(math.log(interval / nominal))


def _repair_ordered_endpoints(deltas: Sequence[float]) -> list[int]:
    """Repair endpoint rows only when the surrounding cadence is decisive."""
    row_count = len(deltas) + 1
    if row_count < 5:
        return [0] * row_count

    nominal = float(median(deltas[1:-1]))
    candidates: list[tuple[float, int, int, int]] = []
    for first_offset in _OFFSETS:
        for last_offset in _OFFSETS:
            corrected_deltas = list(deltas)
            corrected_deltas[0] -= first_offset
            corrected_deltas[-1] += last_offset
            if any(delta <= 0.0 for delta in corrected_deltas):
                continue
            if first_offset and max(corrected_deltas[0], nominal) / min(corrected_deltas[0], nominal) > _LOCAL_CONTINUITY_RATIO:
                continue
            if last_offset and max(corrected_deltas[-1], nominal) / min(corrected_deltas[-1], nominal) > _LOCAL_CONTINUITY_RATIO:
                continue
            score = sum(
                _interval_cost(delta, nominal) for delta in corrected_deltas
            )
            repairs = int(first_offset != 0) + int(last_offset != 0)
            candidates.append((score, repairs, first_offset, last_offset))

    best = candidates[0]
    ways = 1
    for candidate in candidates[1:]:
        if (
            not _score_equal(candidate[0], best[0])
            and candidate[0] < best[0]
        ) or (
            _score_equal(candidate[0], best[0])
            and candidate[1] < best[1]
        ):
            best = candidate
            ways = 1
        elif (
            _score_equal(candidate[0], best[0])
            and candidate[1] == best[1]
        ):
            ways += 1

    if ways != 1:
        return [0] * row_count
    offsets = [0] * row_count
    offsets[0] = best[2]
    offsets[-1] = best[3]
    return offsets


def _repair_order_violation(deltas: Sequence[float]) -> list[int]:
    """Find the unique, sparsest ±9-hour assignment with best local continuity."""
    if not any(delta > 0.0 for delta in deltas):
        raise ValueError(
            "timestamps are out of order without enough local continuity for a unique repair"
        )

    nominal = _folded_nominal_interval(deltas)
    # Each state is (continuity score, repaired row count, number of equally
    # optimal paths, predecessor state). Path counts are capped at two because
    # only uniqueness matters.
    states: list[tuple[float, int, int, int | None] | None] = [
        (0.0, int(offset != 0), 1, None) for offset in _OFFSETS
    ]
    history: list[list[tuple[float, int, int, int | None] | None]] = [states]

    for raw_delta in deltas:
        next_states: list[tuple[float, int, int, int | None] | None] = [None, None, None]
        for current_index, current_offset in enumerate(_OFFSETS):
            for previous_index, previous_offset in enumerate(_OFFSETS):
                previous = states[previous_index]
                if previous is None:
                    continue
                corrected_delta = raw_delta + current_offset - previous_offset
                if corrected_delta == 0.0 and raw_delta == 0.0:
                    # An existing tie provides no evidence for changing offsets.
                    candidate_score = previous[0]
                elif corrected_delta <= 0.0 or raw_delta == 0.0:
                    continue
                else:
                    candidate_score = previous[0] + _interval_cost(corrected_delta, nominal)
                candidate_repairs = previous[1] + int(current_offset != 0)
                incumbent = next_states[current_index]
                if incumbent is None or (
                    not _score_equal(candidate_score, incumbent[0])
                    and candidate_score < incumbent[0]
                ) or (
                    _score_equal(candidate_score, incumbent[0])
                    and candidate_repairs < incumbent[1]
                ):
                    next_states[current_index] = (
                        candidate_score,
                        candidate_repairs,
                        previous[2],
                        previous_index,
                    )
                elif (
                    _score_equal(candidate_score, incumbent[0])
                    and candidate_repairs == incumbent[1]
                ):
                    next_states[current_index] = (
                        incumbent[0],
                        incumbent[1],
                        min(2, incumbent[2] + previous[2]),
                        incumbent[3],
                    )
        if not any(state is not None for state in next_states):
            raise ValueError("timestamps are out of order and cannot be repaired by a 9-hour offset")
        states = next_states
        history.append(states)

    finalists = [
        (state[0], state[1], index, state[2])
        for index, state in enumerate(states)
        if state is not None
    ]
    best_score, best_repairs, best_index, best_ways = finalists[0]
    for score, repairs, index, ways in finalists[1:]:
        if (
            not _score_equal(score, best_score)
            and score < best_score
        ) or (
            _score_equal(score, best_score)
            and repairs < best_repairs
        ):
            best_score = score
            best_repairs = repairs
            best_index = index
            best_ways = ways
            continue
        if _score_equal(score, best_score) and repairs == best_repairs:
            best_ways = min(2, best_ways + ways)
    if best_ways != 1:
        raise ValueError(
            "timestamps are out of order and the 9-hour repair is ambiguous"
        )

    offsets = [0] * (len(deltas) + 1)
    state_index = best_index
    for row_index in range(len(deltas), -1, -1):
        offsets[row_index] = _OFFSETS[state_index]
        predecessor = history[row_index][state_index]
        if predecessor is None:
            raise RuntimeError("timestamp repair path is incomplete")
        if row_index:
            previous_index = predecessor[3]
            if previous_index is None:
                raise RuntimeError("timestamp repair path is incomplete")
            state_index = previous_index

    # Every correction run must be adjacent to an actual ordering violation.
    # This prevents an unrelated long, valid gap from being normalized merely
    # because another part of the file needs repair.
    start = 0
    while start < len(offsets):
        if offsets[start] == 0:
            start += 1
            continue
        end = start
        while end + 1 < len(offsets) and offsets[end + 1] == offsets[start]:
            end += 1
        supported = (
            start > 0 and deltas[start - 1] < 0.0
        ) or (
            end < len(deltas) and deltas[end] < 0.0
        )
        if not supported:
            raise ValueError(
                "timestamps are out of order but the 9-hour repair is not supported by local continuity"
            )
        start = end + 1

    return offsets


def repair_timestamps(
    timestamps: Sequence[datetime],
    *,
    row_numbers: Sequence[int] | None = None,
) -> tuple[list[datetime], list[dict[str, object]]]:
    """Repair supported ±9-hour offsets and isolated one-second clock slips.

    Values are never sorted or removed. ``row_numbers`` identifies source-file
    rows for the repair audit; when omitted, data starts on CSV line 2.
    """
    original = list(timestamps)
    if not original:
        raise ValueError("timestamp data is empty")
    if any(not isinstance(value, datetime) for value in original):
        raise ValueError("timestamps must contain datetime values")

    if row_numbers is None:
        rows = list(range(2, len(original) + 2))
    else:
        rows = list(row_numbers)
        if len(rows) != len(original):
            raise ValueError("row_numbers must match the timestamp count")

    if len(original) == 1:
        return original.copy(), []

    deltas = [
        (current - previous).total_seconds()
        for previous, current in zip(original[:-1], original[1:], strict=True)
    ]

    if all(delta > 0.0 for delta in deltas):
        offsets = _repair_ordered_endpoints(deltas)
    elif all(delta >= 0.0 for delta in deltas):
        offsets = [0] * len(original)
    else:
        offsets = _repair_order_violation(deltas)

    corrected = [
        value + timedelta(seconds=offset)
        for value, offset in zip(original, offsets, strict=True)
    ]
    corrected_deltas = [
        (current - previous).total_seconds()
        for previous, current in zip(corrected[:-1], corrected[1:], strict=True)
    ]
    if any(delta < 0.0 for delta in corrected_deltas):
        raise ValueError("timestamps remain out of order after 9-hour repair")
    # A changed interval must agree with independent raw positive intervals
    # whose endpoints share an offset. Two fabricated intervals must never
    # serve as evidence for each other.
    for index, repaired_delta in enumerate(corrected_deltas):
        if offsets[index] == offsets[index + 1]:
            continue
        nearby = [deltas[i] for i in range(max(0, index - 5), min(len(deltas), index + 6))
                  if deltas[i] > 0.0 and offsets[i] == offsets[i + 1]]
        nominal = float(median(nearby)) if nearby else 0.0
        if nominal <= 0.0 or max(repaired_delta, nominal) / min(repaired_delta, nominal) > _LOCAL_CONTINUITY_RATIO:
            raise ValueError(
                "timestamps are out of order but no unique 9-hour repair "
                "matches local continuity"
            )

    reasons = [""] * len(original)
    start = 0
    while start < len(offsets):
        if offsets[start] == 0:
            start += 1
            continue
        end = start
        while end + 1 < len(offsets) and offsets[end + 1] == offsets[start]:
            end += 1
        if start == 0 or end == len(offsets) - 1:
            reason = "endpoint 9-hour timestamp offset"
        elif start == end:
            reason = "isolated 9-hour timestamp offset"
        else:
            reason = "contiguous 9-hour timestamp offset"
        for index in range(start, end + 1):
            reasons[index] = reason
        start = end + 1

    # Restore the one-second grid only when a single adjacent empty second
    # explains the pair and independent one-second intervals bracket it.
    for index in range(2, len(corrected_deltas) - 2):
        window = corrected_deltas[index - 2:index + 3]
        if window == [1, 2, 0, 1, 1]:
            row_index, shift = index, -1
        elif window == [1, 1, 0, 2, 1]:
            row_index, shift = index + 1, 1
        else:
            continue
        corrected[row_index] += timedelta(seconds=shift)
        offsets[row_index] += shift
        reason = "isolated 1-second timestamp slip inferred from local cadence"
        reasons[row_index] = f"{reasons[row_index]}; {reason}" if reasons[row_index] else reason

    repairs = [
        {
            "row": rows[index],
            "original": _iso(original[index]),
            "corrected": _iso(corrected[index]),
            "offset_seconds": offsets[index],
            "reason": reasons[index],
        }
        for index in range(len(original))
        if offsets[index] != 0
    ]
    return corrected, repairs


__all__ = ["repair_timestamps"]
