"""Strict parser for cardiac troponin instrument numeric CSV logs."""

from __future__ import annotations

import csv
import io
import math
import re
from dataclasses import dataclass
from datetime import datetime

import numpy as np

from .timestamps import repair_timestamps

_HEADER = ("DATE", "TIME", "SEQ_NUM", "TEST", "RET")
_BASENAME_RE = re.compile(
    r"\ALOG_(?P<serial>\d+)_(?P<channel>CH\d+)_"
    r"(?P<date>\d{8})_(?P<time>\d{6})\.csv\Z"
)
_DATE_RE = re.compile(r"\A\d{4}-\d{2}-\d{2}\Z")
_TIME_RE = re.compile(r"\A\d{1,2}:\d{2}:\d{2}\Z")


@dataclass(slots=True)
class ParsedLog:
    filename: str
    serial: str
    channel: str
    observed_start: str
    observed_end: str
    t: np.ndarray
    test: np.ndarray
    ref: np.ndarray
    repairs: list[dict[str, object]]


def _basename(filename: str) -> str:
    if not isinstance(filename, str) or not filename:
        raise ValueError("filename must be a non-empty string")
    # Browsers may submit either POSIX or Windows path separators. Only the
    # original final component is retained and exposed.
    basename = filename.replace("\\", "/").rsplit("/", 1)[-1]
    match = _BASENAME_RE.fullmatch(basename)
    if match is None:
        raise ValueError(
            "invalid filename; expected LOG_<serial>_CH<channel>_YYYYMMDD_HHMMSS.csv"
        )
    try:
        datetime.strptime(
            f"{match.group('date')}{match.group('time')}", "%Y%m%d%H%M%S"
        )
    except ValueError as exc:
        raise ValueError("filename contains an invalid date or time") from exc
    return basename


def _parse_timestamp(date_text: str, time_text: str, row_number: int) -> datetime:
    if _DATE_RE.fullmatch(date_text) is None or _TIME_RE.fullmatch(time_text) is None:
        raise ValueError(
            f"row {row_number} has an invalid DATE or TIME format; "
            "expected YYYY-MM-DD and H:MM:SS or HH:MM:SS"
        )
    try:
        return datetime.strptime(f"{date_text} {time_text}", "%Y-%m-%d %H:%M:%S")
    except ValueError as exc:
        raise ValueError(f"row {row_number} has an invalid date or time") from exc


def _finite_number(text: str, column: str, row_number: int) -> float:
    try:
        value = float(text)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"row {row_number} column {column} is not numeric") from exc
    if not math.isfinite(value):
        raise ValueError(f"row {row_number} column {column} must be finite")
    return value


def parse_log(filename: str, raw: bytes, max_rows: int = 20_000) -> ParsedLog:
    """Parse and validate one instrument CSV without dropping or sorting rows."""
    basename = _basename(filename)
    match = _BASENAME_RE.fullmatch(basename)
    if match is None:  # Kept local for type narrowing; _basename already validates.
        raise ValueError("invalid filename")

    if not isinstance(raw, bytes):
        raise ValueError("raw log data must be bytes")
    if isinstance(max_rows, bool) or not isinstance(max_rows, int) or max_rows <= 0:
        raise ValueError("max_rows must be a positive integer")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("log must be valid UTF-8 CSV data") from exc

    reader = csv.reader(io.StringIO(text, newline=""))
    try:
        header = next(reader)
    except StopIteration as exc:
        raise ValueError("log is empty; expected a CSV header") from exc
    if tuple(header) != _HEADER:
        raise ValueError(
            "invalid CSV header; expected DATE,TIME,SEQ_NUM,TEST,RET"
        )

    timestamps: list[datetime] = []
    row_numbers: list[int] = []
    test_values: list[float] = []
    ref_values: list[float] = []

    for fields in reader:
        row_number = reader.line_num
        if len(timestamps) >= max_rows:
            raise ValueError(f"log exceeds the maximum of {max_rows} data rows")
        if len(fields) != len(_HEADER):
            raise ValueError(
                f"row {row_number} has {len(fields)} columns; expected {len(_HEADER)}"
            )
        date_text, time_text, seq_text, test_text, ref_text = fields
        timestamp = _parse_timestamp(date_text, time_text, row_number)
        _finite_number(seq_text, "SEQ_NUM", row_number)
        test_value = _finite_number(test_text, "TEST", row_number)
        ref_value = _finite_number(ref_text, "RET", row_number)

        timestamps.append(timestamp)
        row_numbers.append(row_number)
        test_values.append(test_value)
        ref_values.append(ref_value)

    if not timestamps:
        raise ValueError("log contains no data rows")

    corrected, repairs = repair_timestamps(timestamps, row_numbers=row_numbers)
    elapsed = np.asarray(
        [(value - corrected[0]).total_seconds() for value in corrected],
        dtype=float,
    )
    test = np.asarray(test_values, dtype=float)
    ref = np.asarray(ref_values, dtype=float)

    return ParsedLog(
        filename=basename,
        serial=match.group("serial"),
        channel=match.group("channel"),
        observed_start=corrected[0].isoformat(timespec="seconds"),
        observed_end=corrected[-1].isoformat(timespec="seconds"),
        t=elapsed,
        test=test,
        ref=ref,
        repairs=repairs,
    )


__all__ = ["ParsedLog", "parse_log"]
