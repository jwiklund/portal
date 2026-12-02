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
signing and cookie behavior on top of it.
"""

from __future__ import annotations

import secrets
import time

from blacksheep.cookies import Cookie, CookieSameSiteMode
from blacksheep.messages import Request, Response
from blacksheep.sessions import Session, SessionStore
from blacksheep.sessions.json import JSONSerializer
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from sqlmodel import Field, SQLModel, select
from sqlmodel import Session as DbSession

__all__ = ["SessionModel", "SessionRecord", "SqliteSessionStore"]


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
        self._serializer = JSONSerializer()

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
            return self._serializer.read(record.data)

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
        payload = self._serializer.write(session)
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


class SqliteSessionStore(SessionStore):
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
        response.set_cookie(self._prepare_cookie(self._signer.dumps(session_id)))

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

    def _prepare_cookie(self, value: str) -> Cookie:
        cookie = Cookie(
            self._session_cookie,
            value,
            path="/",
            http_only=True,
            max_age=self.session_max_age or -1,
        )
        cookie.secure = self._secure
        cookie.same_site = CookieSameSiteMode.LAX
        return cookie

    def _clear_cookie(self, response: Response) -> None:
        cookie = Cookie(self._session_cookie, "", path="/", http_only=True, max_age=0)
        cookie.secure = self._secure
        cookie.same_site = CookieSameSiteMode.LAX
        response.set_cookie(cookie)
