"""Server-side sessions backed by SQLite.

Only an opaque, signed session id travels in the browser cookie; the session
payload itself lives in the ``sessions`` table. This replaces the previous
signed-cookie store, where the whole payload -- including Spotify access and
refresh tokens -- was base64-encoded in the cookie. Signing protects against
modification but not disclosure, so anyone holding a copy of that cookie could
read the OAuth tokens. Keeping the data server-side fixes that: the cookie now
reveals nothing but a random identifier.

:class:`SessionModel` contains the database access shared by the normal request
path and token-based access. :class:`SqliteSessionStore` adds the request,
signing and cookie behavior on top of it. :class:`SqliteSessionMiddleware`
wires the store into FastAPI/Starlette as an ASGI middleware.
"""

from __future__ import annotations

import json
import secrets
import time
from typing import Any

from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from sqlmodel import Field, SQLModel, select
from sqlmodel import Session as DbSession
from starlette.datastructures import MutableHeaders
from starlette.requests import Request
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

__all__ = [
    "Session",
    "SessionModel",
    "SessionRecord",
    "SqliteSessionMiddleware",
    "SqliteSessionStore",
]


class Session(dict):
    """Dict-like session container that tracks whether it has been modified."""

    def __init__(self, values: dict[str, Any] | None = None) -> None:
        super().__init__(values or {})
        self.modified = False

    def __setitem__(self, key: Any, value: Any) -> None:
        super().__setitem__(key, value)
        self.modified = True

    def __delitem__(self, key: Any) -> None:
        super().__delitem__(key)
        self.modified = True

    def clear(self) -> None:
        super().clear()
        self.modified = True

    def pop(self, key: Any, *args: Any) -> Any:
        if key in self:
            self.modified = True
        return super().pop(key, *args)

    def popitem(self) -> tuple[Any, Any]:
        self.modified = True
        return super().popitem()

    def setdefault(self, key: Any, default: Any = None) -> Any:
        if key not in self:
            self.modified = True
        return super().setdefault(key, default)

    def update(self, *args: Any, **kwargs: Any) -> None:
        super().update(*args, **kwargs)
        self.modified = True

    def to_dict(self) -> dict[str, Any]:
        return dict(self)


class SessionRecord(SQLModel, table=True):
    """One server-side session row.

    ``id`` is the random, signed value carried in the browser cookie; ``data``
    is the JSON-serialized session payload (user identity, OAuth state, Spotify
    tokens, ...).
    """

    __tablename__ = "sessions"  # type: ignore[assignment]

    id: str = Field(primary_key=True)
    data: str = ""
    # Unix timestamp after which the session is invalid; 0 means "no expiry".
    expires_at: float = 0.0

    def is_expired(self, now: float | None = None) -> bool:
        return bool(self.expires_at) and self.expires_at < (now or time.time())


class SessionModel:
    """Read and write :class:`SessionRecord` rows."""

    def __init__(self, engine) -> None:
        self._engine = engine

    def get(self, session_id: str | None) -> Session | None:
        """Return a session by id, or ``None`` if missing/expired."""
        if not session_id:
            return None

        with DbSession(self._engine) as db:
            record = db.get(SessionRecord, session_id)
            if record is None:
                return None
            if record.is_expired():
                db.delete(record)
                db.commit()
                return None
            try:
                loaded = json.loads(record.data) if record.data else {}
            except ValueError:
                loaded = {}
            return Session(loaded if isinstance(loaded, dict) else {})

    def save(
        self,
        session_id: str | None,
        session: Session,
        *,
        expires_at: float | None = None,
        create: bool = True,
        update_expiry: bool = True,
    ) -> str | None:
        """Persist a session, minting an id when ``create`` is true.

        With ``create=False`` a missing row is left alone (a logged-out session
        must not be resurrected) and ``None`` is returned. ``update_expiry`` is
        false for in-place token refreshes, which must not extend the session's
        lifetime.
        """
        payload = json.dumps(session.to_dict(), ensure_ascii=False)
        now = time.time()

        with DbSession(self._engine) as db:
            self._prune_expired(db, now)
            record = db.get(SessionRecord, session_id) if session_id else None
            if record is None:
                if not create:
                    return None
                session_id = secrets.token_urlsafe(32)
                record = SessionRecord(
                    id=session_id,
                    data=payload,
                    expires_at=expires_at or 0.0,
                )
            else:
                record.data = payload
                if update_expiry:
                    record.expires_at = expires_at or 0.0
            db.add(record)
            db.commit()
            return session_id

    def delete(self, session_id: str | None) -> None:
        if not session_id:
            return
        with DbSession(self._engine) as db:
            record = db.get(SessionRecord, session_id)
            if record is not None:
                db.delete(record)
                db.commit()

    def _prune_expired(self, db: DbSession, now: float) -> None:
        """Remove rows whose expiry has passed (best-effort housekeeping)."""
        expired = db.exec(
            select(SessionRecord).where(
                SessionRecord.expires_at != 0, SessionRecord.expires_at < now
            )
        ).all()
        for record in expired:
            db.delete(record)


class SqliteSessionStore:
    """Persist sessions in SQLite, exposing only a signed session id.

    The session id is signed with ``secret_key`` so a client cannot forge or
    probe ids: an unsigned or tampered cookie is rejected before any database
    lookup. The signing also carries the session's max age, so expired cookies
    fail verification on their own.
    """

    def __init__(
        self,
        engine,
        secret_key: str,
        *,
        session_cookie: str = "session",
        session_max_age: int | None = None,
        secure: bool = False,
    ) -> None:
        if session_max_age is not None and session_max_age < 1:
            raise ValueError("session_max_age must be a positive number greater than 0")
        self._model = SessionModel(engine)
        self._signer = URLSafeTimedSerializer(secret_key)
        self._session_cookie = session_cookie
        self.session_max_age = session_max_age
        self._secure = secure

    async def load(self, request: Request) -> Session:
        return self._model.get(self._read_session_id(request)) or Session()

    async def save(
        self, request: Request, response: Response, session: Session
    ) -> None:
        session_id = self._read_session_id(request)

        # An emptied session (e.g. logout) drops the row and clears the cookie
        # rather than leaving an empty record behind.
        if not session.to_dict():
            self._model.delete(session_id)
            self._clear_cookie(response)
            return

        expires_at = time.time() + self.session_max_age if self.session_max_age else 0.0
        session_id = self._model.save(
            session_id,
            session,
            expires_at=expires_at,
        )
        assert session_id is not None
        response.set_cookie(
            key=self._session_cookie,
            value=self._signer.dumps(session_id),
            path="/",
            httponly=True,
            max_age=self.session_max_age,
            secure=self._secure,
            samesite="lax",
        )

    def read_session_id(self, request: Request) -> str | None:
        """Return the verified session id carried by the request, if any."""
        return self._read_session_id(request)

    def load_by_id(self, session_id: str) -> Session | None:
        """Load a session row directly by id (used by token-based access)."""
        return self._model.get(session_id)

    def save_by_id(self, session_id: str, session: Session) -> None:
        """Persist session changes without refreshing its expiry.

        A missing row is ignored: logging out deletes it, and a stale tool token
        must not resurrect a session.
        """
        self._model.save(
            session_id,
            session,
            create=False,
            update_expiry=False,
        )

    def _read_session_id(self, request: Request) -> str | None:
        raw = request.cookies.get(self._session_cookie)
        if not raw:
            return None
        try:
            if self.session_max_age:
                value = self._signer.loads(raw, max_age=self.session_max_age)
            else:
                value = self._signer.loads(raw)
        except (BadSignature, SignatureExpired):
            return None
        return value if isinstance(value, str) and value else None

    def _clear_cookie(self, response: Response) -> None:
        response.set_cookie(
            key=self._session_cookie,
            value="",
            path="/",
            httponly=True,
            max_age=0,
            secure=self._secure,
            samesite="lax",
        )


class SqliteSessionMiddleware:
    """ASGI middleware that populates ``request.session`` from SQLite."""

    def __init__(self, app: ASGIApp, store: SqliteSessionStore) -> None:
        self.app = app
        self.store = store

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope, receive=receive)
        session = await self.store.load(request)
        scope["session"] = session

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start" and session.modified:
                cookie_response = Response()
                await self.store.save(request, cookie_response, session)
                headers = MutableHeaders(scope=message)
                for key, value in cookie_response.raw_headers:
                    if key.lower() == b"set-cookie":
                        headers.append(key.decode("latin-1"), value.decode("latin-1"))
            await send(message)

        await self.app(scope, receive, send_wrapper)
