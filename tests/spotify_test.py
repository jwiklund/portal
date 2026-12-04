import asyncio
import time

import pytest

from born_portal.utils import spotify
from born_portal.utils.spotify import SpotifyError, _error_message, _is_close_name


def test_identical_names_match_regardless_of_case():
    assert _is_close_name("Evertwo", "EverTwo")
    assert _is_close_name("Skyvibes", "SkyVibes")


def test_containment_matches_multi_artist_strings():
    assert _is_close_name("Aphex Twin", "Aphex Twin, Someone Else")


def test_punctuation_and_spacing_ignored():
    assert _is_close_name("Infected Mushroom", "InfectedMushroom")
    assert _is_close_name("SH;IFT", "shift")


def test_unrelated_top_hits_are_rejected():
    assert not _is_close_name("Vigx", "BigXthaPlug")
    assert not _is_close_name("Papi Chulo", "Papi Santana")
    assert not _is_close_name("Nick Psarros", "Nicky Pulse")
    assert not _is_close_name("Jenny With a View", "Terra")


def test_blank_names_never_match():
    assert not _is_close_name("", "Phaxe")
    assert not _is_close_name("Phaxe", "")


class _FakeResponse:
    def __init__(self, *, json_body=None, text="", status_code=403):
        self._json = json_body
        self.text = text
        self.status_code = status_code

    def json(self):
        if self._json is None:
            raise ValueError("not json")
        return self._json


def test_error_message_reads_plain_text_body():
    resp = _FakeResponse(text="Active premium subscription required for the owner.")
    assert _error_message(resp) == "Active premium subscription required for the owner."


def test_error_message_reads_nested_json_error():
    resp = _FakeResponse(
        json_body={"error": {"status": 403, "message": "Forbidden"}},
        text="ignored",
    )
    assert _error_message(resp) == "Forbidden"


def test_error_message_falls_back_without_body():
    resp = _FakeResponse()
    assert _error_message(resp) == "Spotify request failed (403)"


def test_is_connected_false_for_empty_session():
    assert not spotify.is_connected({})


def test_is_connected_true_with_refresh_or_access_token():
    assert spotify.is_connected({"spotify_refresh_token": "r"})
    assert spotify.is_connected({"spotify_access_token": "a"})


def test_require_user_token_raises_when_not_connected():
    with pytest.raises(SpotifyError):
        asyncio.run(spotify.require_user_token({}))


def test_require_user_token_returns_valid_token():
    session = {
        "spotify_access_token": "fresh",
        "spotify_expires_at": time.time() + 3600,
    }
    assert asyncio.run(spotify.require_user_token(session)) == "fresh"


def test_rejected_refresh_clears_credentials(monkeypatch):
    async def reject(refresh_token):
        raise SpotifyError("invalid_grant")

    monkeypatch.setattr(spotify, "refresh_access_token", reject)

    session = {
        "spotify_access_token": "stale",
        "spotify_refresh_token": "revoked",
        "spotify_expires_at": time.time() - 10,
    }
    assert asyncio.run(spotify.user_access_token(session)) is None
    assert not spotify.is_connected(session)
    assert "spotify_access_token" not in session
    assert "spotify_expires_at" not in session


def test_expired_token_refreshes(monkeypatch):
    async def refresh(refresh_token):
        return {"access_token": "fresh", "expires_in": 3600}

    monkeypatch.setattr(spotify, "refresh_access_token", refresh)

    session = {
        "spotify_access_token": "stale",
        "spotify_refresh_token": "ok",
        "spotify_expires_at": time.time() - 10,
    }
    assert asyncio.run(spotify.user_access_token(session)) == "fresh"
    assert session["spotify_access_token"] == "fresh"


def test_clear_user_tokens_removes_all():
    session = {
        "spotify_access_token": "a",
        "spotify_refresh_token": "r",
        "spotify_expires_at": 123.0,
        "other": "keep",
    }
    spotify.clear_user_tokens(session)
    assert session == {"other": "keep"}


def test_create_playlist_returns_a_web_url(monkeypatch):
    async def fake_create(path, access_token, body):
        return {
            "id": "pl1",
            "name": body["name"],
            "external_urls": {"spotify": "https://open.spotify.com/playlist/pl1"},
        }

    monkeypatch.setattr(spotify, "_api_post", fake_create)

    created = asyncio.run(spotify.create_playlist("token", "Party", []))
    assert created["url"] == "https://open.spotify.com/playlist/pl1"


def test_create_playlist_builds_a_web_url_when_spotify_omits_it(monkeypatch):
    async def fake_create(path, access_token, body):
        return {"id": "pl2", "name": body["name"]}

    monkeypatch.setattr(spotify, "_api_post", fake_create)

    created = asyncio.run(spotify.create_playlist("token", "Party", []))
    assert created["url"] == "https://open.spotify.com/playlist/pl2"


def test_quota_error_reports_the_retry_window(monkeypatch):
    monkeypatch.setattr(spotify, "_quota_blocked_until", 0.0)
    monkeypatch.setattr(spotify, "_quota_message", "")

    class _Response:
        headers = {"retry-after": "7200"}

    error = spotify._quota_error(_Response())
    assert "2 hours" in str(error)
    assert spotify._quota_blocked_until > time.monotonic()

    with pytest.raises(spotify.SpotifyError, match="quota is exhausted"):
        spotify._raise_if_quota_blocked()


def test_session_search_uses_the_user_token(monkeypatch):
    async def user_token(session):
        return "user-token"

    async def search(token, query, limit):
        assert token == "user-token"
        return [{"name": "ok"}]

    monkeypatch.setattr(spotify, "require_user_token", user_token)
    monkeypatch.setattr(spotify, "search_artists", search)

    assert asyncio.run(spotify.search_artists_for_session({}, "q")) == [{"name": "ok"}]


def test_session_search_requires_a_logged_in_user(monkeypatch):
    async def user_token(session):
        raise SpotifyError("Spotify is not connected")

    async def search(token, query, limit):
        raise AssertionError("search must not run without a user token")

    monkeypatch.setattr(spotify, "require_user_token", user_token)
    monkeypatch.setattr(spotify, "search_artists", search)

    with pytest.raises(SpotifyError, match="not connected"):
        asyncio.run(spotify.search_artists_for_session({}, "q"))


def test_session_track_search_uses_the_user_token(monkeypatch):
    async def user_token(session):
        return "user-token"

    async def search(token, query, limit):
        assert token == "user-token"
        return [{"name": "track"}]

    monkeypatch.setattr(spotify, "require_user_token", user_token)
    monkeypatch.setattr(spotify, "search_tracks", search)

    assert asyncio.run(spotify.search_tracks_for_session({}, "q")) == [{"name": "track"}]
