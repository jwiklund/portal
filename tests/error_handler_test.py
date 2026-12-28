import asyncio

import httpx2
from fastapi import FastAPI, Request
from sqlmodel import SQLModel, create_engine

from born_portal.errors import USER_ERROR_MESSAGE, register_routes
from born_portal.errors.store import ErrorStore
from born_portal.main import SecurityHeadersMiddleware
from born_portal.utils.headers import HeaderProvider


def test_unhandled_exception_is_recorded_and_shown(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'test.db'}")
    SQLModel.metadata.create_all(engine)

    app = FastAPI()
    security_headers = {
        "X-Frame-Options": "DENY",
        "Content-Security-Policy": "default-src 'self'",
    }
    app.state.security_headers = security_headers
    app.add_middleware(SecurityHeadersMiddleware, headers=security_headers)

    @app.get("/boom")
    async def boom(request: Request):
        raise ValueError("kaboom")

    register_routes(app, engine, HeaderProvider())

    async def run():
        transport = httpx2.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx2.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            missing = await client.get("/does-not-exist")
            response = await client.get("/boom")
            return missing, response

    missing, response = asyncio.run(run())
    body = response.text

    # A missing route must not be logged as an application error.
    assert missing.status_code == 404
    # The user sees a generic message, never the traceback.
    assert response.status_code == 500
    assert USER_ERROR_MESSAGE in body
    assert "kaboom" not in body
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["content-security-policy"] == "default-src 'self'"

    records = ErrorStore(engine).list_recent()
    assert len(records) == 1
    record = records[0]
    assert record.path == "/boom"
    assert record.exception_type == "ValueError"
    assert "kaboom" in record.message
