"""Guard against unprotected routes.

Authorization relies on per-handler ``@auth``/``@allow_anonymous`` decorators
enforced by :class:`born_portal.auth.guard.AuthRoute`. These tests assert that
every registered route is explicitly decorated and that the anonymous-accessible
surface matches expectations, so a route added without a decorator (or an
over-broad ``@allow_anonymous``) fails the suite.
"""

from fastapi.routing import APIRoute

from born_portal.auth.guard import AuthRoute
from born_portal.main import app

# Handler names that are intentionally reachable by anonymous users.
_PUBLIC_HANDLERS = {
    "login_page",
    "auth_google",
    "auth_callback",
    "logout",
    "spotify_callback",
    "podcast_audio",
    "shows_video",
    "manifest",
    "icon_svg",
    "icon_180",
    "service_worker",
    "tool_api_index",
    "tool_api_song",
    "tool_api_playlist",
    "tool_api_store",
}


def _routes() -> list[APIRoute]:
    return [route for route in app.routes if isinstance(route, APIRoute)]


def test_every_route_is_explicitly_protected():
    unprotected = []
    for route in _routes():
        handler = route.endpoint
        if not (
            getattr(handler, "auth", False)
            or getattr(handler, "allow_anonymous", False)
        ):
            unprotected.append(route.path)

    assert unprotected == [], (
        "Routes lack an explicit @auth(...) or @allow_anonymous() decorator:\n"
        + "\n".join(sorted(unprotected))
    )


def test_anonymous_surface_matches_expectations():
    anonymous = {
        getattr(route.endpoint, "__name__", "")
        for route in _routes()
        if getattr(route.endpoint, "allow_anonymous", False)
        and not getattr(route.endpoint, "auth", False)
    }
    assert anonymous == _PUBLIC_HANDLERS


def test_every_route_uses_fail_closed_auth_route():
    non_auth_routes = [
        route.path for route in _routes() if not isinstance(route, AuthRoute)
    ]
    assert non_auth_routes == []
