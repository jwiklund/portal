"""Token-authenticated tool for storing information about one event URL.

The store tool is not reachable with a regular global access token. It is
activated per event from the potential events page's More Info button, which
creates a short-lived store-only session bound to the event's URL. The assistant
then calls this endpoint with the event's details and the session token. The
session is single use: the first successful call stores the info and revokes the
token, so call it only once with all fields.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from blacksheep import Request
from blacksheep.server.responses import json as json_response

from born_portal.auth.guard import allow_anonymous
from born_portal.errors import record_error
from born_portal.tool.common import (
    ToolAuthError,
    head_aware,
    json_error,
    query_params,
)

# Query parameter aliases accepted for each stored field.
_FIELD_ALIASES = {
    "location": ("location",),
    "store_location": ("store_location", "store"),
    "ticket_link": ("ticket_link", "ticket_url", "ticket", "tickets"),
    "description": ("description",),
}


def _is_http_url(value: str) -> bool:
    """Return whether ``value`` is an absolute http(s) URL with a host."""
    try:
        parts = urlsplit(value)
    except ValueError:
        return False
    return parts.scheme.lower() in {"http", "https"} and bool(parts.netloc)


def tool_spec(base: str) -> dict:
    """The API reference entry for this tool."""
    event_url = "https://example.com/event"
    return {
        "name": "store",
        "method": "GET",
        "path": "/tools/api/store",
        "capability": "store",
        "description": (
            "Store information about the event bound to this per-event tool "
            "session: location, store_location, ticket_link and description. "
            "This tool cannot be called with a regular access token; activate it "
            "from the More Info button on the potential events page first. "
            "The session is single use: call this tool only once, with all the "
            "fields you want to store, because the token is revoked after the "
            "first successful call. Sessions also expire after 1 hour."
        ),
        "params": {
            "store_location": "Store or box office location",
            "location": "Event venue location",
            "ticket_link": "http(s) URL, e.g. https://tickets.example.com/event",
            "description": "Short description of the event",
        },
        "example": (
            f'curl -G "{base}/tools/api/store" \\\n'
            '  --data-urlencode "token=YOUR_SESSION_TOKEN" \\\n'
            '  --data-urlencode "location=Stockholm" \\\n'
            '  --data-urlencode "ticket_link=https://tickets.example.com/event" \\\n'
            '  --data-urlencode "description=An event"\n'
            f"# Activate a store session from /upcoming/potential (More Info). "
            f"Example event URL: {event_url}"
        ),
    }


def register_routes(app, authorize, event_info, revoke_token):
    @app.router.get("/tools/api/store")
    @app.router.head("/tools/api/store")
    @allow_anonymous()
    @head_aware
    async def tool_api_store(request: Request):
        try:
            row, _ = authorize(request, "store")
        except ToolAuthError as e:
            return json_error(str(e), status=401)
        if not row.event_url:
            return json_error("This token cannot store event information.", status=403)

        data = query_params(request)
        fields: dict[str, str | None] = {}
        for field, aliases in _FIELD_ALIASES.items():
            for alias in aliases:
                if alias in data:
                    value = data[alias]
                    if isinstance(value, list):
                        value = value[-1]
                    fields[field] = str(value)
                    break

        if not fields:
            return json_error(
                "Provide at least one of location, store_location, ticket_link "
                "or description."
            )

        ticket_link = (fields.get("ticket_link") or "").strip()
        if ticket_link and not _is_http_url(ticket_link):
            return json_error("ticket_link must be an http or https URL.")

        if request.method == "HEAD":
            return json_response({})

        try:
            info = event_info.save(row.event_url, fields)
        except Exception as e:  # noqa: BLE001
            await record_error(
                request,
                e,
                context={"tool": "store", "event_url": row.event_url},
            )
            return json_error("Could not store event information.", status=500)

        # The value has been stored, so the one-shot store session is done.
        try:
            revoke_token(row)
        except Exception as e:  # noqa: BLE001
            await record_error(
                request,
                e,
                context={
                    "tool": "store",
                    "stage": "revoke_token",
                    "event_url": row.event_url,
                },
            )

        return json_response(
            {
                "status": "stored",
                "event_url": row.event_url,
                "info": {
                    "location": info.location,
                    "store_location": info.store_location,
                    "ticket_link": info.ticket_link,
                    "description": info.description,
                },
                "session_expires_at": row.expires_at_iso,
            }
        )
