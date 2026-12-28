from pathlib import Path

import aiofiles
from fastapi import Request, Response
from fastapi.responses import JSONResponse

from born_portal.auth.guard import allow_anonymous

HERE = Path(__file__).parent


def register_routes(app):
    @app.get("/manifest.json")
    @allow_anonymous()
    async def manifest(request: Request):
        return JSONResponse(
            {
                "name": "Portal",
                "short_name": "Portal",
                "start_url": "/",
                "display": "standalone",
                "orientation": "portrait",
                "icons": [
                    {
                        "src": "/icon.svg",
                        "sizes": "512x512",
                        "type": "image/svg+xml",
                    },
                ],
            }
        )

    @app.get("/icon.svg")
    @allow_anonymous()
    async def icon_svg(request: Request):
        async with aiofiles.open(HERE / "icon.svg", "rb") as f:
            return Response(content=await f.read(), media_type="image/svg+xml")

    @app.get("/icon-180.png")
    @allow_anonymous()
    async def icon_180(request: Request):
        async with aiofiles.open(HERE / "icon-180.png", "rb") as f:
            return Response(content=await f.read(), media_type="image/png")
