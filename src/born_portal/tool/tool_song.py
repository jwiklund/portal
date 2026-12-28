"""Token-authenticated Spotify song/artist search tool."""

from __future__ import annotations

from fastapi import Request
from fastapi.responses import JSONResponse

from born_portal.auth.guard import allow_anonymous
from born_portal.errors import record_error
from born_portal.tool.common import (
    ToolAuthError,
    head_aware,
    json_error,
    parse_positive_int,
    query_params,
)
from born_portal.utils import spotify


def tool_spec(base: str) -> dict:
    """The API reference entry for this tool."""
    return {
        "name": "song",
        "method": "GET",
        "path": "/tools/api/song",
        "capability": "general",
        "description": (
            "Search Spotify for songs and/or artists. ``type`` is "
            "``artist``, ``track`` or ``both`` (the default)."
        ),
        "params": {"q": "radiohead", "type": "both", "limit": 8},
        "example": (
            f'curl "{base}/tools/api/song' '?token=YOUR_TOKEN&q=radiohead&type=both"'
        ),
    }


def register_routes(app, authorize, persist_session):
    @app.api_route("/tools/api/song", methods=["GET", "HEAD"])
    @allow_anonymous()
    @head_aware
    async def tool_api_song(request: Request):
        try:
            row, session = authorize(request, "general")
        except ToolAuthError as e:
            return json_error(str(e), status=401)

        data = query_params(request)
        query = str(data.get("q") or data.get("query") or "").strip()
        kind = str(data.get("type") or "both").strip().lower()
        if kind not in {"artist", "track", "song", "both"}:
            return json_error("type must be artist, track or both")
        if not query:
            return json_error("q is required")

        limit = parse_positive_int(data.get("limit")) or 8

        if not spotify.is_connected(session):
            return json_error(
                "Spotify is not connected for this tool token. "
                "Connect Spotify on /tools and create a new token.",
                status=503,
            )

        if request.method == "HEAD":
            return JSONResponse({})

        result: dict = {"query": query, "type": kind}
        try:
            if kind in {"artist", "both"}:
                result["artists"] = await spotify.search_artists_for_session(
                    session, query, limit
                )
            if kind in {"track", "song", "both"}:
                result["tracks"] = await spotify.search_tracks_for_session(
                    session, query, limit
                )
        except spotify.SpotifyError as e:
            return json_error(str(e), status=502)
        except Exception as e:  # noqa: BLE001
            await record_error(request, e, context={"tool": "song", "query": query})
            return json_error("Spotify search failed.", status=502)
        finally:
            # Spotify may have refreshed the access token while searching.
            try:
                persist_session(row, session)
            except Exception as e:  # noqa: BLE001
                await record_error(
                    request,
                    e,
                    context={"tool": "song", "stage": "persist_session"},
                )
        return JSONResponse(result)
