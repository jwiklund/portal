"""Admin-managed access tokens for the JSON tool endpoints.

``/tools`` and ``/tools/view`` are the human-facing pages (an index and an API
reference). An admin enables access on ``/tools``, which mints a random token.
Requests to ``/tools/api``, ``/tools/api/song`` and ``/tools/api/playlist`` are
anonymous at the HTTP layer and authenticate by presenting that token
(``?token=...`` or an ``Authorization: Bearer ...`` header). Tool calls run with
the admin's server-side session, referenced by id from the token, so they can use
the Spotify credentials the admin connected. When that session expires or is
logged out, the token stops working; session data is never copied into the token.
"""

from __future__ import annotations

import json
from urllib.parse import urlsplit

from blacksheep import Request
from blacksheep.server.responses import json as json_response
from blacksheep.server.responses import redirect, text

from born_portal import playlist
from born_portal.auth.guard import allow_anonymous, auth
from born_portal.core import (
    ADMIN_ROLE,
    BASE_URL,
    VIEWER_ROLE,
    current_year,
    form_value,
    render,
)
from born_portal.errors import record_error
from born_portal.tool.store import ToolTokenStore, ensure_schema
from born_portal.utils import spotify

_FLASH_KEY = "tool_token_flash"


class ToolAuthError(Exception):
    """A tool request did not present a valid access token."""


def _tool_specs() -> list[dict]:
    base = BASE_URL.rstrip("/")
    return [
        {
            "name": "view",
            "method": "GET",
            "path": "/tools/api",
            "description": (
                "List the available tools. Useful as a discovery request before "
                "calling anything else."
            ),
            "body": None,
            "example": f'curl "{base}/tools/api?token=YOUR_TOKEN"',
        },
        {
            "name": "song",
            "method": "POST",
            "path": "/tools/api/song",
            "description": (
                "Search Spotify for songs and/or artists. ``type`` is "
                "``artist``, ``track`` or ``both`` (the default)."
            ),
            "body": {"q": "radiohead", "type": "both", "limit": 8},
            "example": (
                f'curl -X POST "{base}/tools/api/song?token=YOUR_TOKEN" \\\n'
                '  -H "Content-Type: application/json" \\\n'
                '  -d \'{"q": "radiohead", "type": "both"}\''
            ),
        },
        {
            "name": "playlist",
            "method": "POST",
            "path": "/tools/api/playlist",
            "description": (
                "Create a Spotify playlist from artist names, using their top "
                "tracks. ``name`` defaults to ``event_name`` plus the current "
                "year. ``per_artist`` optionally overrides the track count."
            ),
            "body": {
                "event_name": "Alive Festival",
                "year": 2026,
                "artists": ["Artist One", "Artist Two"],
                "per_artist": 4,
                "public": False,
            },
            "example": (
                f'curl -X POST "{base}/tools/api/playlist?token=YOUR_TOKEN" \\\n'
                '  -H "Content-Type: application/json" \\\n'
                '  -d \'{"event_name": "Alive Festival", "year": 2026, '
                '"artists": ["Artist One", "Artist Two"]}\''
            ),
        },
    ]


def _presented_token(request: Request) -> str | None:
    header = request.get_first_header(b"authorization")
    if header:
        value = header.decode("utf-8", "replace").strip()
        if value.lower().startswith("bearer "):
            token = value[7:].strip()
            if token:
                return token

    params = dict(request.query)
    token = params.get("token", [None])[0]
    if isinstance(token, str) and token.strip():
        return token.strip()
    return None


def _normalized_origin(value: str) -> str | None:
    """Return ``scheme://host[:port]`` for a URL, or ``None`` if it has no origin."""
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    if not parts.scheme or not parts.netloc:
        return None
    return f"{parts.scheme}://{parts.netloc}".lower()


def _is_same_origin(request: Request) -> bool:
    """Check that a state-changing form POST came from this site.

    The session cookie is ``SameSite=Lax``, which blocks most cross-site POSTs,
    but that is defense in depth rather than a guarantee. Browsers send an
    ``Origin`` header on POSTs; fall back to ``Referer`` when it is missing.
    A request with neither, or with an origin that does not match ``BASE_URL``,
    is rejected.
    """
    expected = _normalized_origin(BASE_URL)
    if expected is None:
        return False

    raw = request.get_first_header(b"origin") or request.get_first_header(b"referer")
    if not raw:
        return False
    supplied = _normalized_origin(raw.decode("utf-8", "replace").strip())
    return supplied is not None and supplied == expected


async def _read_payload(request: Request) -> dict:
    """Read a JSON object body, falling back to a form-encoded body."""
    content_type = (
        (request.get_first_header(b"content-type") or b"")
        .decode("utf-8", "replace")
        .lower()
    )

    if "application/json" in content_type:
        try:
            data = await request.json()
        except Exception:  # noqa: BLE001 - malformed JSON is a client error
            return {}
        return data if isinstance(data, dict) else {}

    try:
        form = await request.form()
    except Exception:  # noqa: BLE001
        form = None
    if form:
        return {key: form_value(form, key) for key in form}

    try:
        data = await request.json()
    except Exception:  # noqa: BLE001
        return {}
    return data if isinstance(data, dict) else {}


def _parse_year(value) -> int | None:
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


def _parse_positive_int(value) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if 1 <= number <= 50 else None


def _parse_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _artist_names(raw) -> list[str]:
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


def _json_error(message: str, status: int = 400) -> object:
    return json_response({"error": message}, status=status)


def register_routes(app, engine, header, session_store):
    ensure_schema(engine)
    store = ToolTokenStore(engine)

    header.register("/tools", "Tools", section="menu", order=70)

    def _authorize(request: Request):
        token = _presented_token(request)
        if not token:
            raise ToolAuthError(
                "Missing token. Pass ?token=... or an Authorization: Bearer header."
            )
        row = store.find_by_token(token)
        if row is None:
            raise ToolAuthError("Invalid or disabled token.")

        # The token only references the admin's session. When that session
        # expires or is logged out, the token stops working too; nothing is
        # copied into the token row and usage is not recorded.
        session = session_store.load_by_id(row.session_id) if row.session_id else None
        if session is None:
            raise ToolAuthError(
                "The session behind this token has expired. Create a new token on "
                "/tools."
            )
        return row, session

    def _persist_session(row, session) -> None:
        if session.modified:
            session_store.save_by_id(row.session_id, session)

    async def _access_token(session):
        try:
            return await spotify.user_access_token(session)
        except Exception as e:
            raise spotify.SpotifyError(f"Could not refresh Spotify login: {e}") from e

    @app.router.get("/tools")
    @auth(roles=[VIEWER_ROLE])
    async def tool_page(request: Request):
        user = request.session.get("user") or ""
        flash = _take_flash(request.session)
        return await render(
            "tool.html",
            request,
            tokens=store.list_for_user(user),
            new_api_url=flash.get("api_url"),
            error=flash.get("error"),
            tools=_tool_specs(),
            spotify_connected=spotify.is_connected(request.session),
        )

    @app.router.post("/tools/enable")
    @auth(roles=[ADMIN_ROLE])
    async def tool_enable(request: Request):
        if not _is_same_origin(request):
            return text("Cross-origin request rejected.", status=403)
        user = request.session.get("user") or ""
        _, token = store.create(
            user,
            session_store.read_session_id(request) or "",
        )
        api_url = f"{BASE_URL.rstrip('/')}/tools/api?token={token}"
        _flash(request.session, api_url=api_url)
        return redirect("/tools")

    @app.router.post("/tools/disable")
    @auth(roles=[ADMIN_ROLE])
    async def tool_disable(request: Request):
        if not _is_same_origin(request):
            return text("Cross-origin request rejected.", status=403)
        store.disable(request.session.get("user") or "")
        return redirect("/tools")

    @app.router.get("/tools/view")
    @auth(roles=[VIEWER_ROLE])
    async def tool_view(request: Request):
        return await render(
            "tool_view.html",
            request,
            tools=_tool_specs(),
        )

    @app.router.get("/tools/api")
    @allow_anonymous()
    async def tool_api_index(request: Request):
        try:
            row, _session = _authorize(request)
        except ToolAuthError as e:
            return _json_error(str(e), status=401)

        return json_response(
            {
                "description": (
                    "The token used to call this endpoint is required for every "
                    "tool call. Pass it as ?token=... or an Authorization: Bearer "
                    "header. Tokens expire after 1 hour."
                ),
                "token_created_at": row.created_at,
                "token_expires_at": row.expires_at_iso,
                "tools": [
                    {
                        "name": tool["name"],
                        "method": tool["method"],
                        "path": tool["path"],
                        "description": tool["description"],
                        "body": tool["body"],
                    }
                    for tool in _tool_specs()
                ],
            }
        )

    @app.router.post("/tools/api/song")
    @allow_anonymous()
    async def tool_api_song(request: Request):
        try:
            row, session = _authorize(request)
        except ToolAuthError as e:
            return _json_error(str(e), status=401)

        data = await _read_payload(request)
        query = str(data.get("q") or data.get("query") or "").strip()
        kind = str(data.get("type") or "both").strip().lower()
        if kind not in {"artist", "track", "song", "both"}:
            return _json_error("type must be artist, track or both")
        if not query:
            return _json_error("q is required")

        limit = _parse_positive_int(data.get("limit")) or 8

        try:
            try:
                access_token = await _access_token(session)
            except spotify.SpotifyError as e:
                return _json_error(str(e), status=503)
            if not access_token:
                return _json_error(
                    "Spotify is not connected for this tool token. "
                    "Connect Spotify on /tools and create a new token.",
                    status=503,
                )

            result: dict = {"query": query, "type": kind}
            try:
                if kind in {"artist", "both"}:
                    result["artists"] = await spotify.search_artists(
                        access_token, query, limit
                    )
                if kind in {"track", "song", "both"}:
                    result["tracks"] = await spotify.search_tracks(
                        access_token, query, limit
                    )
            except spotify.SpotifyError as e:
                return _json_error(str(e), status=502)
            except Exception as e:  # noqa: BLE001
                await record_error(request, e, context={"tool": "song", "query": query})
                return _json_error("Spotify search failed.", status=502)
            return json_response(result)
        finally:
            _persist_session(row, session)

    @app.router.post("/tools/api/playlist")
    @allow_anonymous()
    async def tool_api_playlist(request: Request):
        try:
            row, session = _authorize(request)
        except ToolAuthError as e:
            return _json_error(str(e), status=401)

        data = await _read_payload(request)
        artist_names = _artist_names(data.get("artists"))
        if not artist_names:
            return _json_error("artists is required (a list of artist names)")

        event_name = str(data.get("event_name") or data.get("event") or "").strip()
        year = _parse_year(data.get("year")) or current_year()
        name = str(data.get("name") or "").strip() or playlist.playlist_name(
            event_name, year
        )
        per_artist = _parse_positive_int(data.get("per_artist"))
        public = _parse_bool(data.get("public"))

        try:
            try:
                access_token = await _access_token(session)
            except spotify.SpotifyError as e:
                return _json_error(str(e), status=503)
            if not access_token:
                return _json_error(
                    "Spotify is not connected for this tool token. "
                    "Connect Spotify on /tools and create a new token.",
                    status=503,
                )

            try:
                created = await playlist.build_playlist(
                    access_token,
                    artist_names,
                    name,
                    per_artist=per_artist,
                    public=public,
                )
            except spotify.SpotifyError as e:
                return _json_error(str(e), status=502)
            except Exception as e:  # noqa: BLE001
                await record_error(
                    request, e, context={"tool": "playlist", "name": name}
                )
                return _json_error("Could not create the playlist.", status=502)
            return json_response({"playlist": created})
        finally:
            _persist_session(row, session)


def _flash(session, *, api_url=None, error=None) -> None:
    session[_FLASH_KEY] = {"api_url": api_url, "error": error}


def _take_flash(session):
    flash = session.get(_FLASH_KEY) or {}
    if _FLASH_KEY in session:
        del session[_FLASH_KEY]
    return flash
