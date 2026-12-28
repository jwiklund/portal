"""Byte-range parsing for video streaming."""

import pytest
from fastapi import HTTPException

from born_portal.show.routes import _parse_byte_range


def test_range_unit_is_case_insensitive():
    assert _parse_byte_range("BYTES=0-1", 10) == (0, 1)
    assert _parse_byte_range("Bytes=2-", 10) == (2, 9)


def test_suffix_range():
    assert _parse_byte_range("bytes=-3", 10) == (7, 9)


def test_unsatisfiable_range():
    with pytest.raises(HTTPException) as exc_info:
        _parse_byte_range("bytes=10-", 10)
    assert exc_info.value.status_code == 416
