from fastapi import Request

from born_portal.auth.guard import auth
from born_portal.core import is_viewer, redirect
from born_portal.upcoming import biletto, model, store

__all__ = ["biletto", "model", "store"]


def register_routes(app):
    @app.get("/")
    @auth()
    async def index(request: Request):
        if is_viewer(request):
            return redirect("/upcoming/view")
        return redirect("/upcoming")
