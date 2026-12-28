"""Admin error log: the global exception handler and its browsing pages."""

from __future__ import annotations

from fastapi import Request
from fastapi.responses import PlainTextResponse

from born_portal.auth.guard import auth
from born_portal.core import ADMIN_ROLE, redirect, render
from born_portal.errors.report import configure, record_error
from born_portal.errors.store import ErrorStore
from born_portal.utils import headers

# Shown to the user; the technical details are kept in the error log instead.
USER_ERROR_MESSAGE = (
    "Something went wrong while handling this request. "
    "The problem has been logged for review."
)


def register_routes(app, engine, header):
    store = ErrorStore(engine)

    async def attention():
        count = store.count()
        if count <= 0:
            return None
        label = "recorded error" if count == 1 else "recorded errors"
        return headers.Attention(headers.ERROR, label)

    header.register(
        "/errors",
        "Errors",
        section="menu",
        attention=attention,
        admin_only=True,
        order=70,
    )
    # Make record_error() usable from route modules without threading the
    # engine through every handler.
    configure(engine)

    @app.exception_handler(Exception)
    async def handle_unexpected_error(request: Request, exc: Exception):
        # Starlette's ServerErrorMiddleware re-raises after calling this handler,
        # so the ASGI server logs the traceback; avoid duplicate logging here.
        await record_error(request, exc)
        try:
            response = await render(
                "error.html",
                request,
                status_code=500,
                message=USER_ERROR_MESSAGE,
            )
        except Exception:  # noqa: BLE001 - never mask the original error
            response = PlainTextResponse(USER_ERROR_MESSAGE, status_code=500)
        # Starlette's ServerErrorMiddleware sits outside user middlewares, so
        # apply security headers explicitly on unhandled 500 responses.
        sec_headers = getattr(app.state, "security_headers", None)
        if isinstance(sec_headers, dict):
            for name, value in sec_headers.items():
                response.headers[name] = value
        return response

    @app.get("/errors")
    @auth(roles=[ADMIN_ROLE])
    async def errors_list(request: Request):
        return await render(
            "errors.html",
            request,
            errors=store.list_recent(),
            total=store.count(),
        )

    @app.get("/errors/{error_id}")
    @auth(roles=[ADMIN_ROLE])
    async def error_detail(request: Request, error_id: int):
        record = store.get_by_id(error_id)
        if record is None:
            return await render("error.html", request, message="Error record not found")
        return await render("error_detail.html", request, error=record)

    @app.post("/errors/clear")
    @auth(roles=[ADMIN_ROLE])
    async def errors_clear(request: Request):
        store.clear()
        return redirect("/errors")
