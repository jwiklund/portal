"""Authentication and authorization for the portal app.

This package provides ``@auth`` and ``@allow_anonymous`` decorators along with a
fail-closed FastAPI ``APIRoute`` subclass so every registered route must declare
its access requirements explicitly.
"""

from born_portal.auth.guard import (
    AuthorizationError,
    AuthRoute,
    UnauthorizedError,
    allow_anonymous,
    auth,
    authenticate_failed_redirect,
    configure,
    resolve_roles,
)
from born_portal.auth.login import register_routes

__all__ = [
    "AuthRoute",
    "AuthorizationError",
    "UnauthorizedError",
    "allow_anonymous",
    "auth",
    "authenticate_failed_redirect",
    "configure",
    "register_routes",
    "resolve_roles",
]
