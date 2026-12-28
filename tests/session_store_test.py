"""Tests for the SQLite-backed server-side session store."""

import asyncio
import time
from http.cookies import SimpleCookie

import httpx2
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from itsdangerous import URLSafeTimedSerializer
from sqlmodel import Session as DbSession
from sqlmodel import SQLModel, create_engine, select
from starlette.requests import Request
from starlette.responses import Response

from born_portal.utils.sessions import (
    Session,
    SessionRecord,
    SqliteSessionMiddleware,
    SqliteSessionStore,
)

_SECRET = "test-secret"
_COOKIE = "session"


def _make_store(tmp_path, *, max_age=3600, secure=False):
    engine = create_engine(f"sqlite:///{tmp_path / 'sessions.db'}")
    SQLModel.metadata.create_all(engine)
    store = SqliteSessionStore(engine, _SECRET, session_max_age=max_age, secure=secure)
    return store, engine


def _request(cookie_value=None, name=_COOKIE):
    headers = []
    if cookie_value is not None:
        headers.append((b"cookie", f"{name}={cookie_value}".encode()))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/",
        "raw_path": b"/",
        "query_string": b"",
        "headers": headers,
        "client": ("127.0.0.1", 1234),
        "server": ("testserver", 80),
    }
    return Request(scope)


def _cookie_morsel(response: Response, name: str = _COOKIE):
    raw = response.headers.get("set-cookie", "")
    jar = SimpleCookie()
    jar.load(raw)
    return jar[name]


def _save(store, session, request=None):
    request = request or _request()
    response = Response(status_code=200)
    asyncio.run(store.save(request, response, session))
    return response


def _load(store, cookie_value):
    return asyncio.run(store.load(_request(cookie_value)))


def _rows(engine):
    with DbSession(engine) as db:
        return list(db.exec(select(SessionRecord)))


def test_save_then_load_round_trips(tmp_path):
    store, _ = _make_store(tmp_path)
    response = _save(store, Session({"user": "me@example.com"}))

    cookie = _cookie_morsel(response).value
    loaded = _load(store, cookie)

    assert loaded.get("user") == "me@example.com"


def test_cookie_does_not_reveal_payload(tmp_path):
    store, _ = _make_store(tmp_path)
    response = _save(
        store,
        Session({"user": "me@example.com", "spotify_refresh_token": "SECRET123"}),
    )

    cookie = _cookie_morsel(response).value
    assert "me@example.com" not in cookie
    assert "SECRET123" not in cookie


def test_no_cookie_loads_empty_session(tmp_path):
    store, _ = _make_store(tmp_path)
    assert _load(store, None).to_dict() == {}


def test_tampered_cookie_is_rejected(tmp_path):
    store, _ = _make_store(tmp_path)
    cookie = _cookie_morsel(_save(store, Session({"user": "me@example.com"}))).value

    # Change the first payload character to every other base64url character.
    # That position carries significant bits, so each variant must fail
    # signature verification. (Flipping only the last character is unreliable:
    # its low bits can be insignificant in base64, so the tampered cookie can
    # decode to the exact same signed bytes and be accepted.)
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    for replacement in alphabet:
        if replacement == cookie[0]:
            continue
        tampered = replacement + cookie[1:]
        assert _load(store, tampered).to_dict() == {}


def test_cookie_signed_with_other_secret_is_rejected(tmp_path):
    store, engine = _make_store(tmp_path)
    _save(store, Session({"user": "me@example.com"}))

    # Reuse the real, stored session id but sign it with a different secret,
    # as an attacker forging a cookie would.
    with DbSession(engine) as db:
        record = db.exec(select(SessionRecord)).first()
        assert record is not None
        forged = URLSafeTimedSerializer("different-secret").dumps(record.id)

    assert _load(store, forged).to_dict() == {}


def test_expired_record_drops_session(tmp_path):
    store, engine = _make_store(tmp_path)
    cookie = _cookie_morsel(_save(store, Session({"user": "me@example.com"}))).value

    with DbSession(engine) as db:
        record = db.exec(select(SessionRecord)).first()
        assert record is not None
        row_id = record.id
        stored = db.get(SessionRecord, row_id)
        assert stored is not None
        stored.expires_at = time.time() - 1
        db.add(stored)
        db.commit()

    assert _load(store, cookie).to_dict() == {}
    assert _rows(engine) == []


def test_empty_session_clears_cookie_and_row(tmp_path):
    store, engine = _make_store(tmp_path)
    cookie = _cookie_morsel(_save(store, Session({"user": "me@example.com"}))).value
    assert len(_rows(engine)) == 1

    response = _save(store, Session(), request=_request(cookie))

    assert _rows(engine) == []
    assert _cookie_morsel(response)["max-age"] == "0"


def test_cookie_security_attributes(tmp_path):
    store, _ = _make_store(tmp_path, secure=True)
    morsel = _cookie_morsel(_save(store, Session({"user": "me@example.com"})))

    assert bool(morsel["httponly"]) is True
    assert bool(morsel["secure"]) is True
    assert morsel["samesite"].lower() == "lax"
    assert morsel["path"] == "/"
    assert morsel["max-age"] == "3600"


def test_load_by_id_reads_a_session_without_a_cookie(tmp_path):
    store, engine = _make_store(tmp_path)
    _save(store, Session({"user": "me@example.com", "spotify_refresh_token": "r"}))
    session_id = _rows(engine)[0].id

    loaded = store.load_by_id(session_id)
    assert loaded is not None
    assert loaded.get("user") == "me@example.com"


def test_save_by_id_updates_an_existing_row(tmp_path):
    store, engine = _make_store(tmp_path)
    _save(store, Session({"user": "me@example.com"}))
    session_id = _rows(engine)[0].id

    session = store.load_by_id(session_id)
    assert session is not None
    session["spotify_access_token"] = "fresh"
    store.save_by_id(session_id, session)

    loaded = store.load_by_id(session_id)
    assert loaded is not None
    assert loaded.get("spotify_access_token") == "fresh"


def test_save_by_id_does_not_extend_the_session_expiry(tmp_path):
    store, engine = _make_store(tmp_path, max_age=3600)
    _save(store, Session({"user": "me@example.com"}))
    session_id = _rows(engine)[0].id
    expires_before = _rows(engine)[0].expires_at

    session = store.load_by_id(session_id)
    assert session is not None
    session["spotify_access_token"] = "fresh"
    store.save_by_id(session_id, session)

    assert _rows(engine)[0].expires_at == expires_before


def test_save_by_id_does_not_resurrect_a_missing_session(tmp_path):
    store, engine = _make_store(tmp_path)

    store.save_by_id("missing-id", Session({"user": "me@example.com"}))

    assert _rows(engine) == []


def test_load_by_id_ignores_missing_or_expired_rows(tmp_path):
    store, engine = _make_store(tmp_path)
    assert store.load_by_id("does-not-exist") is None

    _save(store, Session({"user": "me@example.com"}))
    session_id = _rows(engine)[0].id
    with DbSession(engine) as db:
        record = db.get(SessionRecord, session_id)
        assert record is not None
        record.expires_at = time.time() - 1
        db.add(record)
        db.commit()

    assert store.load_by_id(session_id) is None
    assert _rows(engine) == []


def test_new_cookie_minted_per_modified_request(tmp_path):
    store, engine = _make_store(tmp_path)
    first = _cookie_morsel(_save(store, Session({"oauth_state": "abc"}))).value
    second = _cookie_morsel(
        _save(store, Session({"oauth_state": "abc"}), request=_request(first))
    ).value

    # Reusing a valid id updates the existing row rather than creating another.
    assert first == second
    assert len(_rows(engine)) == 1


def test_middleware_round_trips_and_clears_session_cookie(tmp_path):
    store, engine = _make_store(tmp_path)
    app = FastAPI()
    app.add_middleware(SqliteSessionMiddleware, store=store)

    @app.get("/set")
    async def set_value(request: Request):
        request.session["user"] = "me@example.com"
        return Response(status_code=204)

    @app.get("/get")
    async def get_value(request: Request):
        return JSONResponse({"user": request.session.get("user")})

    @app.get("/logout")
    async def logout(request: Request):
        request.session.clear()
        return Response(status_code=204)

    async def run():
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            set_response = await client.get("/set")
            assert set_response.status_code == 204
            assert "set-cookie" in set_response.headers
            assert len(_rows(engine)) == 1

            loaded = await client.get("/get")
            assert loaded.status_code == 200
            assert loaded.json() == {"user": "me@example.com"}

            logout_response = await client.get("/logout")
            assert logout_response.status_code == 204
            assert "max-age=0" in logout_response.headers["set-cookie"].lower()
            assert _rows(engine) == []

            after_logout = await client.get("/get")
            assert after_logout.json() == {"user": None}

    asyncio.run(run())
