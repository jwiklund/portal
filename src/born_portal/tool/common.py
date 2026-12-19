"""Shared parsing and response helpers for the tool JSON endpoints."""

from __future__ import annotations

import functools
import json
from urllib.parse import urlsplit

from blacksheep import Request, Response
from blacksheep.server.responses import json as json_response


class ToolAuthError(Exception):
    """A tool request did not present a valid access token."""


def is_http_url(value: str) -> bool:
    """Return whether ``value`` is an absolute http(s) URL with a host."""
    try:
        parts = urlsplit(value)
    except ValueError:
        return False
    return parts.scheme.lower() in {"http", "https"} and bool(parts.netloc)


def query_params(request: Request) -> dict:
    """Read query parameters, keeping repeated keys as a list.

    A key that appears once is returned as a plain string; a key that appears
    more than once (e.g. ``artists``) is returned as a list of strings.
    """
    params: dict = {}
    for key, values in request.query.items():
        items = [value for value in values if value is not None]
        if not items:
            continue
        params[key] = items[0] if len(items) == 1 else items
    return params


def parse_year(value) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        year = value
    else:
        try:
            year = int(str(value or "").strip())
        except (TypeError, ValueError):
            return None
    return year if 1990 <= year <= 2100 else None


def parse_positive_int(value) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if 1 <= number <= 50 else None


def parse_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def artist_names(raw) -> list[str]:
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, list):
            raw = parsed
        else:
            raw = [part for part in raw.split(",")]
    if not isinstance(raw, list):
        return []

    names: list[str] = []
    for item in raw:
        if isinstance(item, str):
            name = item.strip()
        elif isinstance(item, dict):
            name = str(item.get("name") or "").strip()
        else:
            name = ""
        if name:
            names.append(name)
    return names


def json_error(message: str, status: int = 400) -> object:
    return json_response({"error": message}, status=status)


def head_aware(handler):
    """Strip the response body from HEAD requests while keeping status/headers."""

    @functools.wraps(handler)
    async def wrapped(request: Request):
        response = await handler(request)
        if request.method != "HEAD":
            return response
        headers = list(response.headers)
        if not response.has_header(b"content-type"):
            headers.append((b"Content-Type", b"application/json"))
        return Response(response.status, headers, None)

    return wrapped
