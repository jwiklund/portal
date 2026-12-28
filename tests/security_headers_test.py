import asyncio

import httpx2

from born_portal.main import app


def _get(path: str):
    async def run():
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            return await client.get(path)

    return asyncio.run(run())


def test_security_headers_on_public_page():
    response = _get("/login")

    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["referrer-policy"] == "strict-origin-when-cross-origin"
    assert "default-src 'self'" in response.headers["content-security-policy"]
    # Safari/Chrome apply form-action to redirects, so the Spotify authorize
    # redirect after the create-playlist form POST must be explicitly allowed.
    assert "https://accounts.spotify.com" in response.headers["content-security-policy"]


def test_service_worker_is_not_cached():
    response = _get("/sw.js")

    assert response.headers["content-type"] == "application/javascript"
    # Browsers cache service workers hard, so the script must revalidate.
    assert response.headers["cache-control"] == "no-cache"
