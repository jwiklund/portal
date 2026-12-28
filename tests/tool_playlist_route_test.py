"""Idempotent playlist API: the same request returns progress, then the result."""

import asyncio

import httpx2
from fastapi import FastAPI
from sqlmodel import SQLModel, create_engine

from born_portal import tool
from born_portal.tool.store import ToolTokenStore
from born_portal.tool.tool_playlist import _normalize_artists
from born_portal.utils import spotify
from born_portal.utils.headers import HeaderProvider
from born_portal.utils.sessions import Session


class _FakeSessions:
    def load_by_id(self, session_id):
        if not session_id:
            return None
        return Session(
            {
                "spotify_access_token": "access",
                "spotify_expires_at": 9999999999,
            }
        )

    def save_by_id(self, session_id, session):
        pass

    def read_session_id(self, request):
        return "sid"


def test_artists_are_deduped_and_sorted():
    assert _normalize_artists(["Beta", "alpha", "BETA", "Gamma", "alpha"]) == [
        "alpha",
        "Beta",
        "Gamma",
    ]


def test_playlist_request_is_idempotent_until_access_is_disabled(tmp_path, monkeypatch):
    release = asyncio.Event()
    created_playlists = []

    async def top_tracks_for_artist(access_token, name, limit):
        await release.wait()
        return [{"spotify_uri": f"spotify:track:{name}"}]

    async def create_playlist(access_token, name, uris, public=False):
        created_playlists.append(name)
        return {
            "id": "pl1",
            "name": name,
            "url": "https://open.spotify.com/playlist/pl1",
            "track_count": len(uris),
        }

    async def user_access_token(session):
        return "access"

    monkeypatch.setattr(spotify, "top_tracks_for_artist", top_tracks_for_artist)
    monkeypatch.setattr(spotify, "create_playlist", create_playlist)
    monkeypatch.setattr(spotify, "user_access_token", user_access_token)

    engine = create_engine(f"sqlite:///{tmp_path / 'portal.db'}")
    SQLModel.metadata.create_all(engine)
    _, token = ToolTokenStore(engine).create("me@example.com", "sid")

    app = FastAPI()
    tool.register_routes(app, engine, HeaderProvider(), _FakeSessions())

    query = f"token={token}&event_name=Party&artists=A&artists=B"

    async def main():
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            started = await client.get(f"/tools/api/playlist?{query}")
            assert started.status_code == 202
            body = started.json()
            assert body["status"] == "running"
            assert body["poll"] == f"/tools/api/playlist?job={body['job_id']}"
            job_id = body["job_id"]

            # Repeating the same parameters returns the same in-progress job.
            repeated = await client.get(f"/tools/api/playlist?{query}")
            assert repeated.status_code == 202
            repeated_body = repeated.json()
            assert repeated_body["job_id"] == job_id
            assert repeated_body["status"] == "running"

            # Polling by job id returns it too.
            polled = await client.get(f"/tools/api/playlist?token={token}&job={job_id}")
            assert polled.status_code == 202
            assert polled.json()["job_id"] == job_id

            release.set()

            result = None
            for _ in range(100):
                polled = await client.get(
                    f"/tools/api/playlist?token={token}&job={job_id}"
                )
                result = polled.json()
                if result["status"] != "running":
                    break
                await asyncio.sleep(0.01)

            assert result is not None
            assert result["status"] == "done"
            assert result["playlist"]["url"] == "https://open.spotify.com/playlist/pl1"
            assert result["playlist"]["track_count"] == 2

            # The result is not consumed: both the job id and the same parameters
            # keep returning it.
            again = await client.get(f"/tools/api/playlist?token={token}&job={job_id}")
            assert again.status_code == 200
            assert again.json()["playlist"]["url"] == result["playlist"]["url"]

            same_request = await client.get(f"/tools/api/playlist?{query}")
            assert same_request.status_code == 200
            same_body = same_request.json()
            assert same_body["job_id"] == job_id
            assert same_body["playlist"]["url"] == result["playlist"]["url"]

            # Reordered and duplicate artist names are the same normalized request.
            reordered = await client.get(
                f"/tools/api/playlist?token={token}&event_name=Party"
                "&artists=B&artists=A&artists=A&artists=B"
            )
            assert reordered.status_code == 200
            reordered_body = reordered.json()
            assert reordered_body["job_id"] == job_id
            assert reordered_body["playlist"]["url"] == result["playlist"]["url"]

            # Only one playlist was ever created.
            assert created_playlists == ["Party 2026"]

    asyncio.run(main())


def test_playlist_job_is_only_visible_to_its_owner(tmp_path, monkeypatch):
    async def top_tracks_for_artist(access_token, name, limit):
        return [{"spotify_uri": f"spotify:track:{name}"}]

    async def create_playlist(access_token, name, uris, public=False):
        return {"id": "pl1", "name": name, "url": "url", "track_count": len(uris)}

    async def user_access_token(session):
        return "access"

    monkeypatch.setattr(spotify, "top_tracks_for_artist", top_tracks_for_artist)
    monkeypatch.setattr(spotify, "create_playlist", create_playlist)
    monkeypatch.setattr(spotify, "user_access_token", user_access_token)

    engine = create_engine(f"sqlite:///{tmp_path / 'portal.db'}")
    SQLModel.metadata.create_all(engine)
    store = ToolTokenStore(engine)
    _, token = store.create("me@example.com", "sid")
    _, other_token = store.create("other@example.com", "other-sid")

    app = FastAPI()
    tool.register_routes(app, engine, HeaderProvider(), _FakeSessions())

    async def main():
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            started = await client.get(
                f"/tools/api/playlist?token={token}&event_name=Party&artists=A"
            )
            job_id = started.json()["job_id"]

            for _ in range(100):
                done = await client.get(
                    f"/tools/api/playlist?token={token}&job={job_id}"
                )
                if done.json()["status"] == "done":
                    break
                await asyncio.sleep(0.01)

            # Another user's token cannot read the job.
            hidden = await client.get(
                f"/tools/api/playlist?token={other_token}&job={job_id}"
            )
            assert hidden.status_code == 404

    asyncio.run(main())
