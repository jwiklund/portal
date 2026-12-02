"""Helpers for the tool endpoints' query parameters."""

from typing import Any, cast

import born_portal.tool.routes as routes


class _Request:
    def __init__(self, query: dict):
        self.query = query


def _params(query: dict) -> dict:
    return routes._query_params(cast(Any, _Request(query)))


def test_single_values_are_unwrapped():
    assert _params({"q": ["radiohead"], "type": ["both"]}) == {
        "q": "radiohead",
        "type": "both",
    }


def test_repeated_values_stay_a_list():
    assert _params({"artists": ["Artist One", "Artist Two"]}) == {
        "artists": ["Artist One", "Artist Two"],
    }


def test_empty_values_are_ignored():
    assert _params({"q": [], "artists": ["", "Artist"]}) == {"artists": ["", "Artist"]}
