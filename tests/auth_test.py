import asyncio
from typing import cast

import httpx2
import pytest
from fastapi import FastAPI, Request, Response
from sqlmodel import SQLModel, create_engine

from born_portal.auth import configure as configure_auth
from born_portal.auth.guard import (
    AuthorizationError,
    UnauthorizedError,
    allow_anonymous,
    auth,
    authenticate_failed_redirect,
    check_access,
    resolve_roles,
)
from born_portal.auth.login import verified_email
from born_portal.core import ADMIN_ROLE, ADMIN_USERS, VIEW_USERS
from born_portal.utils.sessions import (
    Session,
    SqliteSessionMiddleware,
    SqliteSessionStore,
)


class FakeRequest:
    def __init__(self, user: str | None):
        self.session = Session({"user": user} if user else {})
        self.method = "GET"


def run_auth(email, handler):
    request = cast(Request, FakeRequest(email))
    check_access(handler, request, admin_users=ADMIN_USERS, view_users=VIEW_USERS)
    return asyncio.run(handler(request))


def test_admin_role_assignment():
    assert resolve_roles("a@x", {"a@x"}, {"v@x"}) == [ADMIN_ROLE, "viewer"]


def test_viewer_role_assignment():
    assert resolve_roles("v@x", {"a@x"}, {"v@x"}) == ["viewer"]


def test_anonymous_gets_no_identity():
    assert resolve_roles(None, {"a@x"}, {"v@x"}) is None


def test_admin_can_reach_admin_page():
    admin_email = next(iter(ADMIN_USERS))

    @auth(roles=[ADMIN_ROLE])
    async def admin_page(request):
        return Response(status_code=200)

    assert run_auth(admin_email, admin_page).status_code == 200


def test_viewer_denied_admin_page():
    viewer_email = next(iter(VIEW_USERS))

    @auth(roles=[ADMIN_ROLE])
    async def admin_page(request):
        return Response(status_code=200)

    with pytest.raises(AuthorizationError):
        run_auth(viewer_email, admin_page)


def test_viewer_can_reach_view_page():
    viewer_email = next(iter(VIEW_USERS))

    @auth(roles=["viewer"])
    async def view_page(request):
        return Response(status_code=200)

    assert run_auth(viewer_email, view_page).status_code == 200


def test_admin_can_reach_view_page():
    admin_email = next(iter(ADMIN_USERS))

    @auth(roles=["viewer"])
    async def view_page(request):
        return Response(status_code=200)

    assert run_auth(admin_email, view_page).status_code == 200


def test_anonymous_denied_on_view_page():
    @auth(roles=["viewer"])
    async def view_page(request):
        return Response(status_code=200)

    with pytest.raises(UnauthorizedError):
        run_auth(None, view_page)


def test_anonymous_redirects_to_login():
    result = asyncio.run(
        authenticate_failed_redirect(
            cast(Request, FakeRequest(None)), UnauthorizedError("unauthorized")
        )
    )
    assert isinstance(result, Response)
    assert result.status_code == 302
    assert result.headers["location"] == "/login"


def test_verified_email_accepts_verified_claim():
    assert verified_email({"email": "a@x", "email_verified": True}) == "a@x"


def test_verified_email_rejects_unverified_claim():
    assert verified_email({"email": "a@x", "email_verified": False}) is None
    assert verified_email({"email": "a@x"}) is None


def test_verified_email_rejects_non_boolean_verified_claim():
    assert verified_email({"email": "a@x", "email_verified": "true"}) is None


def test_verified_email_rejects_missing_email():
    assert verified_email({"email_verified": True}) is None


def _make_route_auth_app(tmp_path, monkeypatch):
    from born_portal.auth import guard

    monkeypatch.setattr(guard, "ADMIN_USERS", {"admin@example.com"})
    monkeypatch.setattr(guard, "VIEW_USERS", {"viewer@example.com"})

    engine = create_engine(f"sqlite:///{tmp_path / 'auth-routes.db'}")
    SQLModel.metadata.create_all(engine)
    store = SqliteSessionStore(engine, "test-secret", session_max_age=3600)

    app = FastAPI()
    app.add_middleware(SqliteSessionMiddleware, store=store)
    configure_auth(app)

    @app.get("/test-login/{email}")
    @allow_anonymous()
    async def test_login(request: Request, email: str):
        request.session["user"] = email
        return Response(status_code=200)

    @app.get("/admin/{item_id}")
    @auth(roles=[ADMIN_ROLE])
    async def admin_item(request: Request, item_id: int):
        return Response(status_code=200)

    return app


def test_anonymous_redirects_before_parameter_validation(tmp_path, monkeypatch):
    app = _make_route_auth_app(tmp_path, monkeypatch)

    async def run():
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            follow_redirects=False,
        ) as client:
            return await client.get("/admin/not-an-int")

    response = asyncio.run(run())
    assert response.status_code == 302
    assert response.headers["location"] == "/login"


def test_viewer_gets_403_before_parameter_validation(tmp_path, monkeypatch):
    app = _make_route_auth_app(tmp_path, monkeypatch)

    async def run():
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            follow_redirects=False,
        ) as client:
            login = await client.get("/test-login/viewer@example.com")
            assert login.status_code == 200
            return await client.get("/admin/not-an-int")

    response = asyncio.run(run())
    assert response.status_code == 403


def test_admin_can_reach_protected_route_through_middleware(tmp_path, monkeypatch):
    app = _make_route_auth_app(tmp_path, monkeypatch)

    async def run():
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            follow_redirects=False,
        ) as client:
            login = await client.get("/test-login/admin@example.com")
            assert login.status_code == 200
            return await client.get("/admin/42")

    response = asyncio.run(run())
    assert response.status_code == 200
