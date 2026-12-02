from __future__ import annotations

import hashlib
import secrets
import time

from sqlalchemy import Engine, inspect, text
from sqlmodel import Session, select

from born_portal.tool.model import ToolToken

TOOL_TOKEN_TTL_SECONDS = 60 * 60


def ensure_schema(engine: Engine) -> None:
    """Apply the small schema changes ``create_all`` cannot make in place.

    SQLite ``CREATE TABLE IF NOT EXISTS`` leaves an existing ``tool_tokens``
    table untouched, so databases created before token expiry was introduced
    need an ``ALTER TABLE``. Existing tokens get a fresh one-hour window.
    """
    inspector = inspect(engine)
    if "tool_tokens" not in inspector.get_table_names():
        return

    columns = {column["name"] for column in inspector.get_columns("tool_tokens")}
    if "expires_at" in columns:
        return

    with engine.begin() as connection:
        connection.execute(
            text(
                "ALTER TABLE tool_tokens "
                "ADD COLUMN expires_at FLOAT NOT NULL DEFAULT 0"
            )
        )
        connection.execute(
            text("UPDATE tool_tokens SET expires_at = :expires_at"),
            {"expires_at": time.time() + TOOL_TOKEN_TTL_SECONDS},
        )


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
                select(ToolToken).where(ToolToken.user == user)
            ).all()
            for row in existing:
                session.delete(row)

            row = ToolToken(
                token_hash=_hash_token(raw),
                user=user,
                session_id=session_id,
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
            rows = list(session.exec(select(ToolToken).where(ToolToken.user == user)))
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

    def disable(self, user: str) -> int:
        """Revoke all of ``user``'s tokens. Returns how many were removed."""
        with Session(self._engine) as session:
            rows = session.exec(select(ToolToken).where(ToolToken.user == user)).all()
            for row in rows:
                session.delete(row)
            session.commit()
            return len(rows)
