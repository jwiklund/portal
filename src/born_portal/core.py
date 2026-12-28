"""
FastAPI + Google OAuth portal configuration and shared rendering helpers.

All routes are protected except:
  GET /login   – renders the login page
  GET /auth/callback – Google OAuth redirect URI

Set these environment variables (or create a .env file):
  GOOGLE_CLIENT_ID     – your Google OAuth 2.0 client ID
  GOOGLE_CLIENT_SECRET – your Google OAuth 2.0 client secret
  SECRET_KEY           – a long random string for session signing
  BASE_URL             – e.g. http://localhost:8000
"""

import os
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from jinja2 import Environment, FileSystemLoader

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
GOOGLE_CLIENT_ID = os.environ["GOOGLE_CLIENT_ID"]
GOOGLE_CLIENT_SECRET = os.environ["GOOGLE_CLIENT_SECRET"]
BASE_URL = os.environ.get("BASE_URL", "http://localhost:8080")
# Production by default; set ENV=development locally for insecure cookies.
ENV = os.environ.get("ENV", "production")
ADMIN_USERS = {
    u.strip() for u in os.environ.get("ADMIN_USERS", "").split(",") if u.strip()
}
VIEW_USERS = {
    u.strip() for u in os.environ.get("VIEW_USERS", "").split(",") if u.strip()
}
DB_URL = os.environ.get("DB_URL", "sqlite:///portal.db")
# Browser User-Agent used for all public page/API fetches.
USER_AGENT = os.environ.get(
    "USER_AGENT",
    "Mozilla/5.0 (X11; Linux x86_64; rv:159.0) Gecko/20100101 Firefox/159.0",
)
MODEL = os.environ.get("MODEL")
API_KEY = os.environ.get("API_KEY")
API_URL = os.environ.get("API_URL", "https://openrouter.ai/api/v1")
# Kagi subscriber search (see born_portal.utils.search). Optional: a session
# link (https://kagi.com/search?token=...) or the raw session token.
KAGI_SESSION_TOKEN = os.environ.get("KAGI_SESSION_TOKEN", "")

# Role names used by the @auth authorization policies.
ADMIN_ROLE = "admin"
VIEWER_ROLE = "viewer"
SPOTIFY_CLIENT_ID = os.environ.get("SPOTIFY_CLIENT_ID", "")
SPOTIFY_CLIENT_SECRET = os.environ.get("SPOTIFY_CLIENT_SECRET", "")
SHOWS_DIR = Path(os.environ.get("SHOWS_DIR", "shows"))
SHOWS_CACHE_DIR = Path(os.environ.get("SHOWS_CACHE_DIR", "shows_cache"))
SECRET_KEY = os.environ["SECRET_KEY"]

# Web Push (PWA notifications). Optional: read from VAPID_PUBLIC_KEY /
# VAPID_PRIVATE_KEY, or from a read-only VAPID_KEY_FILE; when neither is set,
# push is disabled and nothing is written (see born_portal.push.keys).
VAPID_PUBLIC_KEY = os.environ.get("VAPID_PUBLIC_KEY", "")
VAPID_PRIVATE_KEY = os.environ.get("VAPID_PRIVATE_KEY", "")
VAPID_SUBJECT = os.environ.get("VAPID_SUBJECT", "")
VAPID_KEY_FILE = Path(os.environ.get("VAPID_KEY_FILE", "vapid_keys.json"))

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://www.googleapis.com/oauth2/v3/userinfo"

REDIRECT_URI = f"{BASE_URL}/auth/callback"
# Spotify redirect must be registered in the Spotify developer dashboard as
# <host>/spotify/callback.
SPOTIFY_REDIRECT_URI = f"{BASE_URL}/spotify/callback"

# Jinja2 templates
jinja = Environment(loader=FileSystemLoader("templates"), autoescape=True)


def user(request) -> dict | None:
    email = request.session.get("user")
    if not email:
        return None
    return {"name": email.split("@")[0], "email": email}


def form_value(form: Mapping[str, Any] | None, key: str) -> str | None:
    """Extract a single string value from a parsed form body."""
    if not form:
        return None
    value = form.get(key)
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        for item in value:
            if isinstance(item, str):
                return item
    return None


def is_admin(request) -> bool:
    return request.session.get("user") in ADMIN_USERS


def is_viewer(request) -> bool:
    return request.session.get("user") in VIEW_USERS


def current_year() -> int:
    """The current local year (timezone-aware, for playlist naming)."""
    return datetime.now(UTC).astimezone().year


def redirect(url: str, status_code: int = 302) -> RedirectResponse:
    """Return a 302 redirect (Starlette defaults to 307)."""
    return RedirectResponse(url=url, status_code=status_code)


async def render(
    template_name: str,
    request: Request | None = None,
    *,
    status_code: int = 200,
    **ctx,
) -> Response:
    if request is not None:
        ctx.setdefault("user", user(request))
        ctx.setdefault("is_admin", is_admin(request))
        ctx.setdefault("current_path", request.url.path)
        ctx.setdefault("header_main", [])
        ctx.setdefault("header_menu", [])
        state = getattr(request, "state", None)
        provider = (
            getattr(state, "header_provider", None) if state is not None else None
        )
        if provider is None:
            provider = getattr(request, "header_provider", None)
        if provider is not None:
            ctx.update(
                await provider.context(
                    is_admin=ctx["is_admin"],
                    current_path=ctx["current_path"],
                    request=request,
                )
            )
    else:
        ctx.setdefault("current_path", "/")
        ctx.setdefault("header_main", [])
        ctx.setdefault("header_menu", [])
    return HTMLResponse(
        content=jinja.get_template(template_name).render(**ctx),
        status_code=status_code,
    )
