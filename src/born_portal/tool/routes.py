"""Admin-managed access tokens for the JSON tool endpoints.

``/tools`` and ``/tools/view`` are the human-facing pages (an index and an API
reference). An admin enables access on ``/tools``, which mints a random token.
Requests to ``/tools/api``, ``/tools/api/song`` and ``/tools/api/playlist`` are
anonymous at the HTTP layer and authenticate by presenting that token
(``?token=...`` or an ``Authorization: Bearer ...`` header). Tool calls run with
the admin's server-side session, referenced by id from the token, so they can use
the Spotify credentials the admin connected. When that session expires or is
logged out, the token stops working; session data is never copied into the token.

The individual tools live in :mod:`born_portal.tool.tool_song` and
:mod:`born_portal.tool.tool_playlist`; this module owns token auth, the human
pages, and the shared helpers those modules need.
"""

from __future__ import annotations

import textwrap
from urllib.parse import quote, urlsplit

from blacksheep import Request
from blacksheep.server.responses import json as json_response
from blacksheep.server.responses import redirect, text

from born_portal.auth.guard import allow_anonymous, auth
from born_portal.core import ADMIN_ROLE, BASE_URL, form_value, render
from born_portal.tool import tool_playlist, tool_song, tool_store
from born_portal.tool.common import (
    ToolAuthError,
    head_aware,
    is_http_url,
    json_error,
)
from born_portal.tool.jobs import PlaylistJobs
from born_portal.tool.store import EventInfoStore, ToolTokenStore
from born_portal.utils import spotify

_FLASH_KEY = "tool_token_flash"


def _more_info_urls(event_url: str, links_value: str) -> tuple[str, list[str]] | None:
    """Validate and normalize the URLs sent to the third-party assistant."""
    event_url = event_url.strip()
    if not event_url:
        return None
    links = [line.strip() for line in links_value.splitlines() if line.strip()]
    if not links:
        links = [event_url]
    if not is_http_url(event_url) or not all(is_http_url(link) for link in links):
        return None
    return event_url, links


def _tool_specs() -> list[dict]:
    base = BASE_URL.rstrip("/")
    return [
        {
            "name": "view",
            "method": "GET",
            "path": "/tools/api",
            "capability": None,
            "description": (
                "List the available tools. Useful as a discovery request before "
                "calling anything else."
            ),
            "params": None,
            "example": f'curl "{base}/tools/api?token=YOUR_TOKEN"',
        },
        tool_song.tool_spec(base),
        tool_playlist.tool_spec(base),
        tool_store.tool_spec(base),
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


def register_routes(app, engine, header, session_store):
    store = ToolTokenStore(engine)
    event_info = EventInfoStore(engine)
    jobs = PlaylistJobs()

    @app.on_stop
    async def _cancel_playlist_jobs():
        jobs.cancel_all()

    header.register("/tools", "Tools", section="menu", admin_only=True, order=70)

    def _authorize(request: Request, capability: str | None = None):
        token = _presented_token(request)
        if not token:
            raise ToolAuthError(
                "Missing token. Pass ?token=... or an Authorization: Bearer header."
            )
        row = store.find_by_token(token)
        if row is None:
            raise ToolAuthError("Invalid or disabled token.")
        if capability is not None and capability not in row.capabilities:
            raise ToolAuthError(
                f"This token does not grant the '{capability}' capability."
            )

        # The token only references the admin's session. When that session
        # expires or is logged out, the token stops working too; nothing is
        # copied into the token row and usage is not recorded.
        session = session_store.load_by_id(row.session_id) if row.session_id else None
        if session is None:
            # The access was effectively disabled (logged out or expired), so
            # forget any playlist jobs started through that session.
            if row.session_id:
                jobs.cancel_for_session(row.session_id)
            raise ToolAuthError(
                "The session behind this token has expired. Create a new token on "
                "/tools."
            )
        return row, session

    def _tool_specs_for(capabilities: list[str]) -> list[dict]:
        return [
            spec
            for spec in _tool_specs()
            if spec.get("capability") is None or spec.get("capability") in capabilities
        ]

    def _persist_session(row, session) -> None:
        if session.modified:
            session_store.save_by_id(row.session_id, session)

    async def _access_token(session):
        try:
            return await spotify.user_access_token(session)
        except Exception as e:
            raise spotify.SpotifyError(f"Could not refresh Spotify login: {e}") from e

    @app.router.get("/tools")
    @auth(roles=[ADMIN_ROLE])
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
        user = request.session.get("user") or ""
        jobs.cancel_for_user(user)
        store.disable(user)
        return redirect("/tools")

    @app.router.post("/upcoming/potential/more-info")
    @auth(roles=[ADMIN_ROLE])
    async def upcoming_potential_more_info(request: Request):
        """Activate a per-event store tool session and send the user to Kagi."""
        if not _is_same_origin(request):
            return text("Cross-origin request rejected.", status=403)

        form = await request.form()
        event_url = (form_value(form, "url") or "").strip()
        links_value = form_value(form, "links") or event_url
        if not event_url:
            return text("Missing event URL.", status=400)
        validated = _more_info_urls(event_url, links_value)
        if validated is None:
            return text("Event URL and links must be http or https URLs.", status=400)
        event_url, links = validated

        user = request.session.get("user") or ""
        _, token = store.create_store(
            user,
            session_store.read_session_id(request) or "",
            event_url,
        )
        base = BASE_URL.rstrip("/")
        tool_url = f"{base}/tools/api/store?token={token}"
        prompt = textwrap.dedent(
            f"""
                can you find more info about link {' '.join(links)},
                show me what you find out and add a link to {tool_url}
                with query parameters: location, ticket_link, store_location, description
                as a clickable link
                """
        )
        return redirect(f"https://assistant.kagi.com/?q={quote(prompt)}")

    @app.router.get("/tools/view")
    @auth(roles=[ADMIN_ROLE])
    async def tool_view(request: Request):
        return await render(
            "tool_view.html",
            request,
            tools=_tool_specs(),
        )

    @app.router.get("/tools/api")
    @app.router.head("/tools/api")
    @allow_anonymous()
    @head_aware
    async def tool_api_index(request: Request):
        try:
            row, _ = _authorize(request)
        except ToolAuthError as e:
            return json_error(str(e), status=401)

        return json_response(
            {
                "description": (
                    "The token used to call this endpoint is required for every "
                    "tool call. Pass it as ?token=... or an Authorization: Bearer "
                    "header. Tokens expire after 1 hour. All tool endpoints also "
                    "accept HEAD to check the token and parameters without "
                    "running the tool."
                ),
                "token_created_at": row.created_at,
                "token_expires_at": row.expires_at_iso,
                "capabilities": sorted(row.capabilities),
                "tools": [
                    {
                        "name": tool["name"],
                        "method": tool["method"],
                        "path": tool["path"],
                        "description": tool["description"],
                        "params": tool["params"],
                    }
                    for tool in _tool_specs_for(row.capabilities)
                ],
            }
        )

    tool_song.register_routes(app, _authorize, _persist_session)
    tool_playlist.register_routes(
        app, _authorize, _access_token, jobs, _persist_session
    )
    tool_store.register_routes(app, _authorize, event_info, store.revoke)


def _flash(session, *, api_url=None, error=None) -> None:
    session[_FLASH_KEY] = {"api_url": api_url, "error": error}


def _take_flash(session):
    flash = session.get(_FLASH_KEY) or {}
    if _FLASH_KEY in session:
        del session[_FLASH_KEY]
    return flash
