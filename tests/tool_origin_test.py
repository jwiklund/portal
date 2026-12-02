"""Origin checks protecting the cookie-authenticated tool form POSTs."""

from typing import Any, cast

import born_portal.tool.routes as routes


class _Request:
    def __init__(self, **headers: str):
        self.headers = {
            name.encode(): value.encode() for name, value in headers.items()
        }

    def get_first_header(self, name: bytes) -> bytes | None:
        return self.headers.get(name)


def _same_origin(monkeypatch, request) -> bool:
    monkeypatch.setattr(routes, "BASE_URL", "https://portal.example.com")
    return routes._is_same_origin(request)


def test_matching_origin_is_accepted(monkeypatch):
    assert _same_origin(monkeypatch, _Request(origin="https://portal.example.com"))


def test_origin_comparison_ignores_case(monkeypatch):
    assert _same_origin(monkeypatch, _Request(origin="HTTPS://Portal.Example.com"))


def test_referer_is_used_when_origin_is_missing(monkeypatch):
    request = _Request(referer="https://portal.example.com/tools")
    assert _same_origin(monkeypatch, request)


def test_foreign_origin_is_rejected(monkeypatch):
    request = _Request(origin="https://evil.example")
    assert not _same_origin(monkeypatch, request)


def test_foreign_referer_is_rejected(monkeypatch):
    request = _Request(referer="https://evil.example/tools")
    assert not _same_origin(monkeypatch, request)


def test_missing_origin_and_referer_is_rejected(monkeypatch):
    assert not _same_origin(monkeypatch, _Request())


def test_null_origin_is_rejected(monkeypatch):
    assert not _same_origin(monkeypatch, _Request(origin="null"))


def test_origin_wins_over_a_foreign_referer(monkeypatch):
    request = _Request(
        origin="https://evil.example",
        referer="https://portal.example.com/tools",
    )
    assert not _same_origin(monkeypatch, request)


def test_invalid_base_url_rejects(monkeypatch):
    monkeypatch.setattr(routes, "BASE_URL", "not-a-url")
    request = cast(Any, _Request(origin="https://portal.example.com"))
    assert not routes._is_same_origin(request)
