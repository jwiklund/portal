"""Helpers for the tool endpoints' query parameters."""

from typing import Any, cast

from starlette.datastructures import QueryParams

import born_portal.tool.common as common


class _Request:
    def __init__(self, pairs: list[tuple[str, str]]):
        self.query_params = QueryParams(pairs)


def _params(pairs: list[tuple[str, str]]) -> dict:
    return common.query_params(cast(Any, _Request(pairs)))


def test_single_values_are_unwrapped():
    assert _params([("q", "radiohead"), ("type", "both")]) == {
        "q": "radiohead",
        "type": "both",
    }


def test_repeated_values_stay_a_list():
    assert _params([("artists", "Artist One"), ("artists", "Artist Two")]) == {
        "artists": ["Artist One", "Artist Two"],
    }


def test_empty_values_are_ignored():
    assert _params([("artists", ""), ("artists", "Artist")]) == {"artists": "Artist"}
