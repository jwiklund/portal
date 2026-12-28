"""The song tool persists the session when Spotify refreshes its token."""

import asyncio

import httpx2
from fastapi import FastAPI
from sqlmodel import SQLModel, create_engine

from born_portal import tool
from born_portal.tool.store import ToolTokenStore
from born_portal.utils import spotify
from born_portal.utils.headers import HeaderProvider
from born_portal.utils.sessions import Session


class _FakeSessions:
    def __init__(self):
        self.saved = []

    def load_by_id(self, session_id):
        if session_id != "sid":
            return None
        return Session({"spotify_access_token": "old", "spotify_expires_at": 0})

    def save_by_id(self, session_id, session):
        self.saved.append((session_id, session.to_dict()))


def test_song_search_persists_a_refreshed_session(tmp_path, monkeypatch):
    async def search_artists_for_session(session, query, limit):
        session["spotify_access_token"] = "refreshed"
        return [{"name": "Radiohead", "id": "a1"}]

    monkeypatch.setattr(
        spotify, "search_artists_for_session", search_artists_for_session
    )

    engine = create_engine(f"sqlite:///{tmp_path / 'portal.db'}")
    SQLModel.metadata.create_all(engine)
    _, token = ToolTokenStore(engine).create("me@example.com", "sid")

    sessions = _FakeSessions()
    app = FastAPI()
    tool.register_routes(app, engine, HeaderProvider(), sessions)

    async def main():
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            response = await client.get(
                f"/tools/api/song?token={token}&q=radiohead&type=artist"
            )
            assert response.status_code == 200
            body = response.json()
            assert body["artists"] == [{"name": "Radiohead", "id": "a1"}]

            # The refreshed access token was written back to the session.
            assert len(sessions.saved) == 1
            session_id, values = sessions.saved[0]
            assert session_id == "sid"
            assert values["spotify_access_token"] == "refreshed"

    asyncio.run(main())
