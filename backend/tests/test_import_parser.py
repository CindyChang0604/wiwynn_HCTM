"""Unit tests for seat-file parsing and row-level validation (no database)."""

import json

import pytest

from app.imports.parser import FileError, RowError, SeatRow, detect_format, parse_rows

ZONES = {"A", "B"}


def rows(content: bytes | str, fmt="csv", max_rows=100_000):
    if isinstance(content, str):
        content = content.encode()
    return list(parse_rows(content, fmt, ZONES, max_rows))


def test_csv_row_numbers_are_physical_line_numbers():
    out = rows("zone_code,row_label,seat_number\nA,1,1\n\nA,1,2\n")
    assert [(r.row_number, r.seat_number) for r in out] == [(2, 1), (4, 2)]


def test_csv_header_may_be_reordered_has_extra_columns_and_bom():
    out = rows("﻿seat_number,Zone_Code,row_label,note\n7,B,C,x\n")
    assert out == [SeatRow(2, "B", "C", 7)]


def test_row_errors_carry_reason_and_raw_text():
    out = rows("zone_code,row_label,seat_number\nZ,1,1\nA,,1\nA,1,abc\nA,1,0\nA,1\n")
    assert all(isinstance(r, RowError) for r in out)
    reasons = {r.row_number: r.reason for r in out}
    assert "unknown zone_code 'Z'" in reasons[2]
    assert "row_label is required" in reasons[3]
    assert "positive integer" in reasons[4]
    assert "between 1 and" in reasons[5]
    assert "fewer columns" in reasons[6]
    assert out[0].raw == "Z,1,1"


def test_duplicates_inside_the_file_point_to_the_first_occurrence():
    out = rows("zone_code,row_label,seat_number\nA,1,1\nB,1,1\nA,1,1\n")
    assert isinstance(out[2], RowError)
    assert out[2].reason == "duplicate of row 2 in this file"


def test_json_array_and_wrapped_object_are_accepted():
    items = [{"zone_code": "A", "row_label": "1", "seat_number": 1},
             {"zone_code": "A", "row_label": 2, "seat_number": "2"}]  # fmt: skip
    for doc in (items, {"seats": items}):
        out = rows(json.dumps(doc), fmt="json")
        assert [(r.row_number, r.row_label, r.seat_number) for r in out] == [
            (1, "1", 1),
            (2, "2", 2),
        ]


def test_json_row_numbers_are_array_positions():
    doc = [{"zone_code": "A", "row_label": "1", "seat_number": 1}, "oops", {"zone_code": "Q"}]
    out = rows(json.dumps(doc), fmt="json")
    assert isinstance(out[1], RowError) and out[1].row_number == 2
    assert isinstance(out[2], RowError) and out[2].row_number == 3


@pytest.mark.parametrize(
    "content,fmt,message",
    [
        ("", "csv", "empty"),
        ("zone_code,seat_number\nA,1\n", "csv", "missing required column(s): row_label"),
        ("zone_code,row_label,seat_number\n", "csv", "no seats"),
        ("{not json", "json", "invalid JSON"),
        ('{"a": 1}', "json", "must be an array"),
        (b"\xff\xfe", "csv", "not valid UTF-8"),
    ],
)
def test_whole_file_errors(content, fmt, message):
    with pytest.raises(FileError, match=message.replace("(", r"\(").replace(")", r"\)")):
        rows(content, fmt=fmt)


def test_row_limit_is_enforced():
    content = "zone_code,row_label,seat_number\n" + "".join(f"A,1,{i}\n" for i in range(1, 5))
    with pytest.raises(FileError, match="more than 3 rows"):
        rows(content, max_rows=3)


def test_csv_row_count_ignores_header_and_blank_lines():
    from app.imports.parser import count_csv_rows

    assert count_csv_rows(b"zone_code,row_label,seat_number\nA,1,1\n\n  \nA,1,2") == 2
    assert count_csv_rows(b"zone_code,row_label,seat_number\n") == 0


def test_format_detection():
    assert detect_format("seats.CSV", None, b"") == "csv"
    assert detect_format("x", "application/json", b"") == "json"
    assert detect_format("upload", None, b"  [{") == "json"
    assert detect_format("upload", None, b"zone_code") == "csv"
