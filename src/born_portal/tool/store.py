from __future__ import annotations

import hashlib
import secrets
import time

from sqlalchemy import Engine
from sqlmodel import Session, col, select

from born_portal.tool.model import EventInfo, ToolToken, now_iso

TOOL_TOKEN_TTL_SECONDS = 60 * 60


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def is_expired(token: ToolToken) -> bool:
    return bool(token.expires_at) and token.expires_at < time.time()


class ToolTokenStore:
    """SQLite storage for tool access tokens."""

    def __init__(self, engine: Engine):
        self._engine = engine

    def create(
        self,
        user: str,
        session_id: str,
        ttl: float = TOOL_TOKEN_TTL_SECONDS,
    ) -> tuple[ToolToken, str]:
        """Create a token for ``user``, revoking that user's previous tokens.

        The token references the admin's server-side session by id; the session
        data itself is not copied. Returns the stored row and the raw token. The
        raw value is never stored and cannot be recovered later.
        """
        raw = secrets.token_urlsafe(32)
        with Session(self._engine) as session:
            existing = session.exec(
                select(ToolToken).where(
                    ToolToken.user == user,
                    col(ToolToken.event_url).is_(None),
                )
            ).all()
            for row in existing:
                session.delete(row)

            row = ToolToken(
                token_hash=_hash_token(raw),
                user=user,
                session_id=session_id,
                caps=["general"],
                event_url=None,
                expires_at=time.time() + ttl,
            )
            session.add(row)
            session.commit()
            session.refresh(row)
            return row, raw

    def create_store(
        self,
        user: str,
        session_id: str,
        event_url: str,
        ttl: float = TOOL_TOKEN_TTL_SECONDS,
    ) -> tuple[ToolToken, str]:
        """Create a store token bound to ``event_url``.

        Replaces any earlier token for the same user and event URL so there is
        only one active store token per event. Returns the stored row and the
        raw token (which is never stored).
        """
        ttl = min(ttl, TOOL_TOKEN_TTL_SECONDS)
        raw = secrets.token_urlsafe(32)
        with Session(self._engine) as session:
            existing = session.exec(
                select(ToolToken).where(
                    ToolToken.user == user,
                    ToolToken.event_url == event_url,
                )
            ).all()
            for row in existing:
                session.delete(row)

            row = ToolToken(
                token_hash=_hash_token(raw),
                user=user,
                session_id=session_id,
                caps=["store"],
                event_url=event_url,
                expires_at=time.time() + ttl,
            )
            session.add(row)
            session.commit()
            session.refresh(row)
            return row, raw

    def find_by_token(self, token: str) -> ToolToken | None:
        """Look up a token by its raw value."""
        if not token:
            return None
        digest = _hash_token(token)
        with Session(self._engine) as session:
            row = session.exec(
                select(ToolToken).where(ToolToken.token_hash == digest)
            ).first()
            if row is None:
                return None
            if is_expired(row):
                session.delete(row)
                session.commit()
                return None
            return row

    def list_for_user(self, user: str) -> list[ToolToken]:
        with Session(self._engine) as session:
            rows = list(
                session.exec(
                    select(ToolToken).where(
                        ToolToken.user == user,
                        col(ToolToken.event_url).is_(None),
                    )
                )
            )
            active = [row for row in rows if not is_expired(row)]
            changed = False
            for row in rows:
                if is_expired(row):
                    session.delete(row)
                    changed = True
            if changed:
                session.commit()
            active.sort(key=lambda row: (row.created_at, row.id or 0), reverse=True)
            return active

    def revoke(self, token: ToolToken) -> None:
        """Delete a single token row, effectively disabling that token.

        The row is matched by its unique ``token_hash`` rather than ``id``:
        SQLite can reuse a deleted rowid, so a revoke for a detached, rotated
        token could otherwise delete whichever token now owns that id.
        """
        with Session(self._engine) as session:
            row = session.exec(
                select(ToolToken).where(ToolToken.token_hash == token.token_hash)
            ).first()
            if row is not None:
                session.delete(row)
                session.commit()

    def disable(self, user: str) -> int:
        """Revoke all of ``user``'s tokens."""
        with Session(self._engine) as session:
            rows = session.exec(select(ToolToken).where(ToolToken.user == user)).all()
            for row in rows:
                session.delete(row)
            session.commit()
            return len(rows)


class EventInfoStore:
    """SQLite storage for information stored about event URLs."""

    _FIELDS = ("location", "store_location", "ticket_link", "description")

    def __init__(self, engine: Engine):
        self._engine = engine

    def save(self, event_url: str, fields: dict[str, str | None]) -> EventInfo:
        """Insert or update event info, changing only the supplied fields."""
        with Session(self._engine) as session:
            row = session.exec(
                select(EventInfo).where(EventInfo.event_url == event_url)
            ).first()
            if row is None:
                row = EventInfo(event_url=event_url)
            for name in self._FIELDS:
                if name in fields:
                    setattr(row, name, (fields[name] or "").strip())
            row.updated_at = now_iso()
            session.add(row)
            session.commit()
            session.refresh(row)
            return row

    def get(self, event_url: str) -> EventInfo | None:
        if not event_url:
            return None
        with Session(self._engine) as session:
            return session.exec(
                select(EventInfo).where(EventInfo.event_url == event_url)
            ).first()

    def find_any(self, urls: list[str]) -> EventInfo | None:
        """Return the first stored info row matching any of ``urls``."""
        candidates = [url for url in urls if url]
        if not candidates:
            return None
        with Session(self._engine) as session:
            rows = session.exec(
                select(EventInfo).where(col(EventInfo.event_url).in_(candidates))
            ).all()
        by_url = {row.event_url: row for row in rows}
        for url in candidates:
            row = by_url.get(url)
            if row is not None:
                return row
        return None
