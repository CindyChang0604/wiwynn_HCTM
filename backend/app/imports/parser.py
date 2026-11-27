"""Parse and validate a seat file (CSV or JSON) row by row (F2-09, F2-14, F2-16).

Row numbers in error reports refer to the ORIGINAL file:
  * CSV  - the physical line number (the header is line 1, so the first seat
           is usually line 2). Blank lines are skipped but still counted.
  * JSON - the 1-based position in the array.

Whole-file problems (bad encoding, missing columns, too many rows, not an
array) raise FileError; per-row problems are collected as RowError so that
``skip_invalid`` can import the rest.
"""

import csv
import io
import json
from collections.abc import Iterator
from dataclasses import dataclass

REQUIRED_COLUMNS = ("zone_code", "row_label", "seat_number")
MAX_SEAT_NUMBER = 100_000
MAX_LABEL_LEN = 20


class FileError(Exception):
    """The file as a whole cannot be imported."""


@dataclass(slots=True)
class SeatRow:
    row_number: int
    zone_code: str
    row_label: str
    seat_number: int


@dataclass(slots=True)
class RowError:
    row_number: int
    reason: str
    raw: str


def detect_format(filename: str, content_type: str | None, head: bytes) -> str:
    name = filename.lower()
    if name.endswith(".csv"):
        return "csv"
    if name.endswith(".json"):
        return "json"
    if content_type and "json" in content_type:
        return "json"
    if content_type and "csv" in content_type:
        return "csv"
    return "json" if head.lstrip()[:1] in (b"[", b"{") else "csv"


def count_csv_rows(content: bytes) -> int:
    """Data rows in a CSV without parsing it: non-blank lines minus the header.

    Exact unless a quoted field spans several lines (then it over-counts,
    which can only make the upload-time limit check stricter, never looser).
    Takes ~10 ms for 100,000 rows.
    """
    lines = sum(1 for line in content.splitlines() if line.strip())
    return max(lines - 1, 0)


def estimate_rows(content: bytes, fmt: str) -> int | None:
    """Total for progress reporting. JSON is only counted by the worker."""
    return count_csv_rows(content) if fmt == "csv" else None


def _decode(content: bytes) -> str:
    try:
        return content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise FileError(f"file is not valid UTF-8 (byte {exc.start})") from exc


def _iter_csv(content: bytes) -> Iterator[tuple[int, dict, str]]:
    text = _decode(content)
    reader = csv.reader(io.StringIO(text, newline=""))
    try:
        header = next(reader)
    except StopIteration:
        raise FileError("file is empty") from None
    cols = [h.strip().lower() for h in header]
    missing = [c for c in REQUIRED_COLUMNS if c not in cols]
    if missing:
        raise FileError(f"missing required column(s): {', '.join(missing)}")
    idx = {c: cols.index(c) for c in REQUIRED_COLUMNS}
    for fields in reader:
        if not fields or all(not f.strip() for f in fields):
            continue  # blank line
        line = reader.line_num
        raw = ",".join(fields)
        if len(fields) < len(cols):
            yield line, {"_short": True}, raw
            continue
        yield line, {c: fields[i] for c, i in idx.items()}, raw


def _iter_json(content: bytes) -> Iterator[tuple[int, dict, str]]:
    try:
        data = json.loads(_decode(content))
    except json.JSONDecodeError as exc:
        raise FileError(f"invalid JSON at line {exc.lineno} column {exc.colno}") from exc
    if isinstance(data, dict) and isinstance(data.get("seats"), list):
        data = data["seats"]
    if not isinstance(data, list):
        raise FileError('JSON must be an array of seats (or {"seats": [...]})')
    for i, item in enumerate(data, start=1):
        raw = json.dumps(item, ensure_ascii=False)[:500]
        if not isinstance(item, dict):
            yield i, {"_not_object": True}, raw
        else:
            yield i, item, raw


def _clean_text(value) -> str | None:
    if value is None or isinstance(value, dict | list | bool):
        return None
    s = str(value).strip()
    return s or None


def _clean_number(value) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def parse_rows(
    content: bytes, fmt: str, zone_codes: set[str], max_rows: int
) -> Iterator[SeatRow | RowError]:
    """Yield one SeatRow or RowError per data row, in file order."""
    source = _iter_csv(content) if fmt == "csv" else _iter_json(content)
    first_seen: dict[tuple[str, str, int], int] = {}
    count = 0
    for row_number, rec, raw in source:
        count += 1
        if count > max_rows:
            raise FileError(f"file has more than {max_rows} rows")
        if rec.get("_short"):
            yield RowError(row_number, "missing values (fewer columns than the header)", raw)
            continue
        if rec.get("_not_object"):
            yield RowError(row_number, "each item must be an object", raw)
            continue

        zone = _clean_text(rec.get("zone_code"))
        label = _clean_text(rec.get("row_label"))
        number = _clean_number(rec.get("seat_number"))
        problems = []
        if zone is None:
            problems.append("zone_code is required")
        elif zone not in zone_codes:
            problems.append(f"unknown zone_code '{zone}'")
        if label is None:
            problems.append("row_label is required")
        elif len(label) > MAX_LABEL_LEN:
            problems.append(f"row_label longer than {MAX_LABEL_LEN} characters")
        if number is None:
            problems.append("seat_number must be a positive integer")
        elif not 1 <= number <= MAX_SEAT_NUMBER:
            problems.append(f"seat_number must be between 1 and {MAX_SEAT_NUMBER}")
        if problems:
            yield RowError(row_number, "; ".join(problems), raw)
            continue

        key = (zone, label, number)
        if key in first_seen:
            yield RowError(row_number, f"duplicate of row {first_seen[key]} in this file", raw)
            continue
        first_seen[key] = row_number
        yield SeatRow(row_number, zone, label, number)
    if count == 0:
        raise FileError("file contains no seats")
