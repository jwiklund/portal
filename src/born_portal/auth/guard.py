"""FastAPI authentication and authorization integration.

Provides ``@auth`` / ``@allow_anonymous`` decorators and a fail-closed
``APIRoute`` subclass that validates the signed session cookie before parameter
validation or handler execution.

Anonymous calls that require authentication raise ``UnauthorizedError``, which is
mapped to a redirect to ``/login`` so the app keeps its redirect UX.
Authenticated users lacking a required role raise ``AuthorizationError``, which
is mapped to ``403 Forbidden``.
"""

from __future__ import annotations

import functools
from collections.abc import Callable, Sequence
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.responses import PlainTextResponse
from fastapi.routing import APIRoute

from born_portal.core import ADMIN_ROLE, ADMIN_USERS, VIEW_USERS, VIEWER_ROLE, redirect

__all__ = [
    "AuthRoute",
    "AuthorizationError",
    "UnauthorizedError",
    "allow_anonymous",
    "auth",
    "authenticate_failed_redirect",
    "configure",
    "resolve_roles",
]


class UnauthorizedError(Exception):
    """Raised when an unauthenticated request hits a protected route."""


class AuthorizationError(Exception):
    """Raised when an authenticated user lacks the required role."""


def auth(roles: Sequence[str] | None = None) -> Callable:
    """Mark a route handler as requiring an authenticated session (and roles)."""
    required_roles = tuple(roles) if roles else ()

    def decorator(func: Callable) -> Callable:
        @functools.wraps(func)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            return await func(*args, **kwargs)

        wrapper.auth = True  # type: ignore[attr-defined]
        wrapper.auth_roles = required_roles  # type: ignore[attr-defined]
        wrapper.allow_anonymous = False  # type: ignore[attr-defined]
        return wrapper

    return decorator


def allow_anonymous() -> Callable:
    """Mark a route handler as intentionally reachable without authentication."""

    def decorator(func: Callable) -> Callable:
        @functools.wraps(func)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            return await func(*args, **kwargs)

        wrapper.auth = False  # type: ignore[attr-defined]
        wrapper.auth_roles = ()  # type: ignore[attr-defined]
        wrapper.allow_anonymous = True  # type: ignore[attr-defined]
        return wrapper

    return decorator


def resolve_roles(
    email: str | None,
    admin_users: set[str] | None = None,
    view_users: set[str] | None = None,
) -> list[str] | None:
    """Return the role list for ``email``, or ``None`` when anonymous."""
    if not email:
        return None
    admins = ADMIN_USERS if admin_users is None else admin_users
    viewers = VIEW_USERS if view_users is None else view_users
    if email in admins:
        # Admins may access view-only pages too, so they carry both roles.
        return [ADMIN_ROLE, VIEWER_ROLE]
    if email in viewers:
        return [VIEWER_ROLE]
    return []


def check_access(
    handler: Callable,
    request: Request,
    admin_users: set[str] | None = None,
    view_users: set[str] | None = None,
) -> None:
    """Enforce ``@auth`` / ``@allow_anonymous`` on ``handler`` (fail-closed)."""
    if getattr(handler, "allow_anonymous", False):
        return
    if not getattr(handler, "auth", False):
        raise UnauthorizedError("Authentication required")

    session = getattr(request, "session", {})
    email = session.get("user")
    roles = resolve_roles(email, admin_users=admin_users, view_users=view_users)
    if roles is None:
        raise UnauthorizedError("Authentication required")

    required: tuple[str, ...] = getattr(handler, "auth_roles", ())
    if required and not any(role in roles for role in required):
        raise AuthorizationError("Insufficient permissions")


class AuthRoute(APIRoute):
    """Fail-closed ``APIRoute`` that checks ``@auth`` before param parsing."""

    def get_route_handler(self) -> Callable:
        original_handler = super().get_route_handler()
        endpoint = self.endpoint

        async def custom_handler(request: Request) -> Response:
            check_access(endpoint, request)
            return await original_handler(request)

        return custom_handler


async def authenticate_failed_redirect(
    request: Request, exc: UnauthorizedError
) -> Response:
    """Redirect anonymous users to the login page instead of returning 401."""
    return redirect("/login")


async def authorization_failed_response(
    request: Request, exc: AuthorizationError
) -> Response:
    """Return 403 Forbidden for authenticated users lacking the required role."""
    return PlainTextResponse("Forbidden", status_code=403)


def configure(app: FastAPI) -> None:
    """Wire fail-closed route authorization and exception handlers."""
    app.router.route_class = AuthRoute
    app.add_exception_handler(UnauthorizedError, authenticate_failed_redirect)  # type: ignore[arg-type]
    app.add_exception_handler(AuthorizationError, authorization_failed_response)  # type: ignore[arg-type]
